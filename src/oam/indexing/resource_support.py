"""Resolve and publish versioned document dependencies under the source worker fence."""

from __future__ import annotations

from psycopg.types.json import Jsonb

from oam.contracts.evidence import resource_references, resource_user_index
from oam.db.eligibility import ELIGIBLE_PASSAGE_UNITS, ELIGIBLE_UNITS_CANDIDATE_NO_INSIGHTS
from oam.indexing.chunker import published_spans
from oam.indexing.store import StaleResourceSubject, stable_id
from oam.retrieval.fts import query_terms
from oam.retrieval.repository import _tsquery


def wait_for_resources(store, request):
    """Park the existing source claim only after ordinary messages are searchable.

    The original already contains the dependencies. The queue tests their committed
    state on every claim, so completion on either side of this transaction is safe.
    """
    refs = resource_references(request.messages)
    if not refs:
        return False
    with store.transaction() as connection:
        store.guard(connection)
        pending = connection.execute(
            "SELECT DISTINCT w.work_unit_id FROM operations o JOIN work_units w "
            "USING(tenant_id,user_id,operation_id) JOIN jsonb_to_recordset(%s::jsonb) "
            "AS d(source_id text,source_version integer) "
            "ON (o.source_id,o.source_version)=(d.source_id,d.source_version) "
            "WHERE o.tenant_id=%s AND o.user_id=%s AND o.kind='index_resource' "
            "AND o.status IN ('accepted','running') AND w.stage='index_source' "
            "AND w.status IN ('queued','running','retry_wait') ORDER BY w.work_unit_id",
            (Jsonb([ref.model_dump() for ref in refs]), *store.key),
        ).fetchall()
        if not pending:
            return False
        store.summarize_usage(connection)
        store.readiness(connection, resource_verification="waiting")
        connection.execute(
            "UPDATE attempts SET disposition='succeeded', finished_at=clock_timestamp() "
            "WHERE tenant_id=%s AND user_id=%s AND work_unit_id=%s AND attempt_id=%s",
            (*store.key, store.claim.work_unit_id, store.claim.attempt_id),
        )
        connection.execute(
            "UPDATE work_units SET dependency_ids=%s,status='queued',owner_id=NULL,"
            "lease_expires_at=NULL,attempts_remaining=attempts_remaining+1,"
            "updated_at=clock_timestamp() WHERE tenant_id=%s AND user_id=%s AND work_unit_id=%s",
            ([row[0] for row in pending], *store.key, store.claim.work_unit_id),
        )
    return True


def _passages(connection, store, refs, query):
    # Explicit passage IDs precede lexical candidates from the selected uploads.
    params = {
        "refs": Jsonb([r.model_dump() for r in refs]),
        "generation": store.generation_id,
        "limit": store.config.search.fast.max_results,
    }
    tsquery = _tsquery(query_terms(query).candidates, "||", params, "word")
    rows = connection.execute(
        f"WITH eligible AS NOT MATERIALIZED ({ELIGIBLE_PASSAGE_UNITS}), "
        "refs AS (SELECT * FROM jsonb_to_recordset(%(refs)s::jsonb) "
        "AS r(source_id text,source_version int,passage_id text)) "
        "SELECT u.source_id,u.source_version,p.passage_id,p.parse_revision,p.normalized_text,"
        "p.locator,p.evidence_id FROM eligible u JOIN passages p "
        "USING(tenant_id,user_id,passage_id) "
        "WHERE u.kind='resource_passage' AND u.generation_id=%(generation)s "
        "AND COALESCE(p.locator->>'content_kind','')<>'image' "
        "AND EXISTS (SELECT 1 FROM refs r WHERE (u.source_id,u.source_version)="
        "(r.source_id,r.source_version) AND (r.passage_id IS NULL OR r.passage_id=u.passage_id)) "
        "AND EXISTS (SELECT 1 FROM operations o WHERE (o.tenant_id,o.user_id,o.source_id,"
        "o.source_version)=(u.tenant_id,u.user_id,u.source_id,u.source_version) "
        "AND o.kind='index_resource' AND o.status='succeeded') "
        "ORDER BY EXISTS (SELECT 1 FROM refs r WHERE r.passage_id=u.passage_id) DESC,"
        f"ts_rank_cd(u.lexical_bilingual,{tsquery}) DESC,u.ordinal,u.unit_id LIMIT %(limit)s",
        params,
    ).fetchall()
    return {
        pid: (
            evidence_id,
            {
                "source_id": source,
                "source_version": version,
                "passage_id": pid,
                "parse_revision": parse,
                "text": text,
                "locator": locator,
                "page": locator.get("page"),
            },
        )
        for source, version, pid, parse, text, locator, evidence_id in rows
    }


def _subjects(connection, store, sources):
    rows = connection.execute(
        "SELECT p.locator,p.normalized_text,p.evidence_id,p.passage_id,e.accepted_seq "
        "FROM passages p JOIN evidence e USING(tenant_id,user_id,evidence_id) "
        "JOIN sources s USING(tenant_id,user_id,source_id) "
        "JOIN source_versions v USING(tenant_id,user_id,source_id,source_version) "
        "WHERE p.tenant_id=%s AND p.user_id=%s AND p.generation_id=%s "
        "AND p.locator ? 'subject_resource' AND p.locator->>'subject_resource'=ANY(%s) "
        "AND p.visible_to IS NULL AND e.status='active' AND e.learning_eligible "
        "AND s.status='active' AND v.status='active' AND s.active_version=e.source_version "
        "ORDER BY e.accepted_seq,(p.locator->>'message_index')::int",
        (*store.key, store.generation_id, list(sources)),
    ).fetchall()
    return [row for row in rows if sources[row[0]["subject_resource"]] == row[0]["subject_version"]]


def resolve_documents(connection, store, request, index):
    reply = request.messages[index]
    user_index = resource_user_index(request.messages, index)
    user = request.messages[user_index]
    offered = _passages(connection, store, reply.resource_refs, user.content + "\n" + reply.content)
    sources = {p["source_id"]: p["source_version"] for _, p in offered.values()}
    prior = {}
    for loc, text, _, pid, seq in _subjects(connection, store, sources):
        if (seq, loc["message_index"]) >= (store.source["accepted_seq"], user_index):
            continue
        if loc.get("conflict"):
            continue
        prior[loc["subject_resource"]] = {
            "message_id": loc["message_id"],
            "quote": text,
            "scope": loc["subject_scope"],
            "passage_id": pid,
        }
    return user_index, offered, prior


def _evidence_id(store, message):
    return stable_id(
        "evidence",
        store.generation_id,
        store.source["source_id"],
        store.source["source_version"],
        message.message_id,
    )


def published_reply(connection, store, message):
    # A linked reply's evidence is inserted only in the transaction publishing
    # its findings. It survives removal of any or all of those findings.
    row = connection.execute(
        f"WITH eligible AS NOT MATERIALIZED ({ELIGIBLE_UNITS_CANDIDATE_NO_INSIGHTS}) "
        "SELECT ARRAY(SELECT u.memory_id FROM eligible u WHERE "
        "(u.tenant_id,u.user_id,u.evidence_id)=(e.tenant_id,e.user_id,e.evidence_id) "
        "AND u.kind='fact' ORDER BY u.memory_id) FROM evidence e "
        "WHERE (e.tenant_id,e.user_id,e.evidence_id)=(%s,%s,%s)",
        (*store.key, _evidence_id(store, message)),
    ).fetchone()
    return None if row is None else row[0]


def _span(connection, store, message, index, quote, scope, **identifiers):
    source = store.source
    evidence = _evidence_id(store, message)
    pid = stable_id("supported_span", evidence, quote, identifiers)
    loc = {
        "source_id": source["source_id"],
        "source_version": source["source_version"],
        "message_id": message.message_id,
        "message_index": index,
        "role": message.role.value,
        "support_only": True,
        "subject_scope": scope,
        "passage_id": pid,
        "quote": quote,
        **identifiers,
    }
    connection.execute(
        "INSERT INTO evidence(tenant_id,user_id,evidence_id,source_id,source_version,"
        "accepted_seq,event_time,learning_eligible,status) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,true,'active') ON CONFLICT DO NOTHING",
        (
            *store.key,
            evidence,
            source["source_id"],
            source["source_version"],
            source["accepted_seq"],
            message.event_time,
        ),
    )
    connection.execute(
        "INSERT INTO passages(tenant_id,user_id,passage_id,evidence_id,parse_revision,"
        "locator,normalized_text,generation_id,visible_from) "
        "VALUES (%s,%s,%s,%s,1,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
        (*store.key, pid, evidence, Jsonb(loc), quote, store.generation_id, source["accepted_seq"]),
    )
    return evidence, pid, loc


def _isolate_attribution(connection, store, user, quotes):
    """Keep the versioned subject as the only projection of this relationship.

    Ordinary indexing may already have published the user's whole message.
    Preserve independently quoted facts without expanding the whole passage.
    """
    if not quotes:
        return
    rows = connection.execute(
        "SELECT p.passage_id,p.normalized_text, "
        "(SELECT jsonb_object_agg(sp.memory_id,sp.span->>'quote') FROM support sp "
        "WHERE (sp.tenant_id,sp.user_id,sp.passage_id)=(p.tenant_id,p.user_id,p.passage_id) "
        "AND sp.support_kind='source') FROM passages p "
        "WHERE p.tenant_id=%s AND p.user_id=%s AND p.evidence_id=%s "
        "AND p.locator->>'support_only' IS NULL ORDER BY (p.locator->>'passage_index')::int",
        (*store.key, _evidence_id(store, user)),
    ).fetchall()
    # The subject is unique in the message. An ordinary quote need only be
    # unique in its own passage, and the two may have different boundaries.
    subjects = [(user.content.index(q), len(q)) for q in quotes]

    def overlaps(start, end):
        return any(first < end and start < first + length for first, length in subjects)

    passages, dependent = [], []
    offsets = published_spans(user.content, [text for _, text, _ in rows])
    for (pid, text, claims), (start, end) in zip(rows, offsets, strict=True):
        if not overlaps(start, end):
            continue
        passages.append(pid)
        for memory_id, quote in (claims or {}).items():
            first = start + text.index(quote)
            if overlaps(first, first + len(quote)):
                dependent.append(memory_id)
    connection.execute(
        "UPDATE passages SET locator=locator||'{\"has_attribution\":true}' "
        "WHERE tenant_id=%s AND user_id=%s AND passage_id=ANY(%s)",
        (*store.key, passages),
    )
    connection.execute(
        "UPDATE support SET support_kind=CASE WHEN memory_id=ANY(%s) THEN 'attribution' "
        "ELSE 'statement' END WHERE tenant_id=%s AND user_id=%s AND passage_id=ANY(%s) "
        "AND support_kind='source'",
        (dependent, *store.key, passages),
    )


def publish_subjects(connection, store, request, index, result, snapshot):
    """Recheck active originals and resolve each subject while the user row is locked."""
    current = resolve_documents(connection, store, request, index)
    if current[1] != snapshot[1]:
        return {}
    if current[2] != snapshot[2]:
        raise StaleResourceSubject("the user supplied a different subject during verification")
    user_index, offered, prior = current
    _isolate_attribution(
        connection,
        store,
        request.messages[user_index],
        [decision.quote for decision in result.subjects if decision.status != "prior"],
    )
    sources = {p["source_id"]: p["source_version"] for _, p in offered.values()}
    existing = _subjects(connection, store, sources)
    position = (store.source["accepted_seq"], user_index)
    subjects = {}
    for decision in result.subjects:
        key = decision.source_id
        records = [r for r in existing if r[0]["subject_resource"] == key]
        if any((seq, loc["message_index"]) > position for loc, _, _, _, seq in records):
            continue
        if decision.status == "prior":
            for loc, _, evidence, pid, _ in records:
                if pid == prior[key]["passage_id"]:
                    subjects[key] = (evidence, pid, loc)
            continue
        if decision.status in ("correction", "conflict"):
            retired = [
                pid for loc, _, _, pid, seq in records if (seq, loc["message_index"]) < position
            ]
            if retired:
                connection.execute(
                    "UPDATE passages SET visible_to=%s WHERE tenant_id=%s AND user_id=%s "
                    "AND passage_id=ANY(%s)",
                    (position[0], *store.key, retired),
                )
                connection.execute(
                    "UPDATE users SET policy_epoch=policy_epoch+1,"
                    "projection_epoch=projection_epoch+1 "
                    "WHERE tenant_id=%s AND user_id=%s",
                    store.key,
                )
                connection.execute(
                    "UPDATE profiles SET visible_to=%s WHERE tenant_id=%s AND user_id=%s "
                    "AND visible_to IS NULL",
                    (position[0], *store.key),
                )
        subjects[key] = _span(
            connection,
            store,
            request.messages[user_index],
            user_index,
            decision.quote,
            decision.scope,
            subject_resource=key,
            subject_version=sources[key],
            conflict=decision.status == "conflict",
        )
    return subjects


def supporting_spans(connection, store, request, index, fact, subjects, offered):
    if not fact.resource_support:
        user_index = resource_user_index(request.messages, index)
        user_span = _span(
            connection,
            store,
            request.messages[user_index],
            user_index,
            fact.subject_support.quote,
            "nonpersonal",
            independent_action=True,
        )
        reply = _span(
            connection,
            store,
            request.messages[index],
            index,
            fact.quote,
            "nonpersonal",
            independent_action=True,
        )
        return reply, [("request", *user_span)]
    subject = subjects.get(fact.resource_support[0].source_id)
    if not subject:
        return None
    evidence, pid, locator = subject
    reply = _span(
        connection, store, request.messages[index], index, fact.quote, locator["subject_scope"]
    )
    spans = [("subject", evidence, pid, locator)]
    for support in fact.resource_support:
        evidence, original = offered[support.passage_id]
        span = {**original["locator"], **support.model_dump(exclude={"locator"}, exclude_none=True)}
        spans.append(("resource", evidence, support.passage_id, span))
    return reply, spans
