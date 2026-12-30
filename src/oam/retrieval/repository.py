"""User-qualified PostgreSQL reads for the shared recall pipeline."""

from __future__ import annotations

import json
import re
import time
from collections import defaultdict
from collections.abc import Sequence
from contextlib import nullcontext
from datetime import UTC

from psycopg import Pipeline
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from oam.auth.credentials import AuthorizedUser
from oam.config import OAMConfig
from oam.contracts.resources import ResourceMediaType
from oam.contracts.search import SearchRequest
from oam.db.ann import ANN_SETTINGS_SQL, HALFVEC_HNSW_MAX, ann_distance, ann_parameters, owner_scope
from oam.db.context import SET_USER_CONTEXT_SQL
from oam.db.eligibility import (
    _ELIGIBLE_MEMORIES,
    ELIGIBLE_PASSAGE_UNITS,
    ELIGIBLE_SUPPORT,
    ELIGIBLE_UNITS,
    ELIGIBLE_UNITS_CANDIDATE,
    ELIGIBLE_UNITS_CANDIDATE_NO_INSIGHTS,
    SUPPORT_CITATION_FIELDS,
)
from oam.db.entity_eligibility import (
    ELIGIBLE_ENTITY_MEMBERSHIPS,
    ELIGIBLE_ENTITY_NAME_SUPPORT,
    ENTITY_PROJECTIONS_FROM_FILTERED_FACTS,
    ENTITY_PROJECTIONS_FROM_SEED_ENTITIES,
    query_entity_support_ctes,
)
from oam.db.entity_eligibility import fact_only_eligible as _fact_only_eligible
from oam.db.entity_eligibility import scoped_graph_facts as _graph_fact_eligibility
from oam.db.sources import READ_ORIGINAL_SQL
from oam.indexing.chunker import published_spans
from oam.indexing.entity_names import normalize_entity_text, whole_source_mention
from oam.indexing.identity import pdf_layout_enabled
from oam.resources.originals import OriginalDescriptor
from oam.retrieval import resource_sql
from oam.retrieval.algorithms import (
    GraphEdge,
    TemporalEdge,
    TemporalNode,
    ordinary_graph_activation,
    reciprocal_rank_fusion,
)
from oam.retrieval.context import has_exact_support
from oam.retrieval.fts import CJK, HAN, QueryTerms, query_terms, separate_matches


def _causal_ctes() -> str:
    """Existing eligible outgoing links, bounded separately at each of two hops."""
    return (
        "first_edges AS (SELECT s.unit_id AS seed_id,l.* FROM seeds s "
        "CROSS JOIN LATERAL (SELECT l.* FROM unit_links l JOIN filtered u ON "
        "(u.tenant_id,u.user_id,u.unit_id)=(l.tenant_id,l.user_id,l.target_id) "
        "WHERE (l.tenant_id,l.user_id,l.source_id)=(s.tenant_id,s.user_id,s.unit_id) "
        "AND l.kind='caused_by' AND u.kind='fact' "
        "ORDER BY l.weight DESC,l.target_id LIMIT %(links)s) l), "
        "causal_rows AS (SELECT source_id,target_id,weight,"
        "ARRAY[source_id,target_id] AS nodes,weight AS path_score FROM first_edges "
        "UNION ALL SELECT e.source_id,e.target_id,e.weight,"
        "ARRAY[f.seed_id,e.source_id,e.target_id],f.weight*e.weight "
        "FROM first_edges f CROSS JOIN LATERAL (SELECT l.* FROM unit_links l "
        "JOIN filtered u ON "
        "(u.tenant_id,u.user_id,u.unit_id)=(l.tenant_id,l.user_id,l.target_id) "
        "WHERE (l.tenant_id,l.user_id,l.source_id)=(f.tenant_id,f.user_id,f.target_id) "
        "AND l.kind='caused_by' AND u.kind='fact' AND l.target_id<>ALL(%(seeds)s::text[]) "
        "ORDER BY l.weight DESC,l.target_id LIMIT %(links)s) e)"
    )


def _causal_paths(rows):
    paths = defaultdict(list)
    for row in rows:
        paths[row["target_id"]].append(
            {
                "arm": "graph",
                "relation": "caused_by",
                "nodes": row["nodes"],
                "score": row["path_score"],
            }
        )
    return paths


_ANCHOR = re.compile(r'"([^"\n]+)"|\b([A-Za-z][A-Za-z0-9]*-\d+[A-Za-z0-9-]*|[\w]+_[\w-]+)\b')
LEXICAL_DOCUMENT_LENGTH_NORMALIZATION = 2
LEXICAL_WHOLE_QUERY_NORMALIZATION = 0
_QUERY_FUNCTION_WORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "at",
        "be",
        "can",
        "could",
        "did",
        "do",
        "does",
        "for",
        "from",
        "have",
        "how",
        "i",
        "in",
        "is",
        "it",
        "me",
        "my",
        "of",
        "on",
        "or",
        "please",
        "the",
        "to",
        "was",
        "what",
        "when",
        "where",
        "which",
        "who",
        "why",
        "with",
        "would",
        "you",
        "your",
    }
)


def _informative_terms(terms: tuple[tuple[str, str], ...]) -> tuple[tuple[str, str], ...]:
    return tuple(
        (configuration, word)
        for configuration, word in terms
        if configuration != "english" or word not in _QUERY_FUNCTION_WORDS
    )


def separate_shared_terms(*texts: str) -> bool:
    """Require distinct matching runs in every claim and its actual evidence."""
    shared = set.intersection(
        *({word for _, word in _informative_terms(query_terms(t).primary)} for t in texts)
    )
    return len(shared) >= 2 and all(separate_matches(text, shared) for text in texts)


_SHARED_POSTINGS = """
    matched AS MATERIALIZED (
        SELECT b.unit_id
        FROM bm25_postings a CROSS JOIN LATERAL (
            SELECT p.unit_id,p.term_key FROM bm25_postings p
            WHERE (p.tenant_id,p.user_id,p.term_key,p.field) =
                  (a.tenant_id,a.user_id,a.term_key,a.field)
            OFFSET 0
        ) b
        WHERE (a.tenant_id,a.user_id,a.unit_id)=(%(ann_tenant)s,%(ann_user)s,%(seed)s)
        GROUP BY b.unit_id HAVING count(DISTINCT b.term_key)>=2
    )
"""


def _terms_by_language(terms: tuple[tuple[str, str], ...]) -> dict[str, str]:
    return {
        language: " ".join(word for config, word in terms if config == language)
        for language in ("english", "simple")
    }


def _resource_query_parameters(query: str) -> dict[str, str]:
    return _terms_by_language(_informative_terms(query_terms(query).candidates))


def has_literal_anchor(query: str) -> bool:
    return _ANCHOR.search(query) is not None


def _anchor_predicate(query: str) -> tuple[str, dict[str, object]]:
    matches = _ANCHOR.findall(query)
    phrases = [quoted.casefold() for quoted, _ in matches if quoted]
    identifiers = [
        f"(^|[^[:alnum:]_-]){re.escape(identifier)}($|[^[:alnum:]_-])"
        for _, identifier in matches
        if identifier
    ]
    predicates = []
    parameters: dict[str, object] = {"identifiers": identifiers}
    for index, phrase in enumerate(phrases):
        key = f"anchor_phrase_{index}"
        parameters[key] = phrase
        predicates.append(f"strpos(lower(u.content_text),%({key})s)>0")
    if identifiers:
        predicates.append("u.content_text ~* ANY(%(identifiers)s::text[])")
    return " OR ".join(predicates), parameters


def _simple_pairs(terms: tuple[tuple[str, str], ...]) -> bool:
    # Only analyzer-produced letters are safe in a joined tsquery. Keep raw
    # fallback input, English stemming and mixed dictionaries on the plain path.
    return (
        len(terms) > 1
        and any(CJK.search(word) for _, word in terms)
        and all(config == "simple" and word.isalpha() for config, word in terms)
    )


def _tsquery(terms: tuple[tuple[str, str], ...], operator: str, parameters: dict, name: str):
    if _simple_pairs(terms):
        parameters[name] = (" | " if operator == "||" else " & ").join(word for _, word in terms)
        return f"to_tsquery('simple',%({name})s)"
    parts = []
    for index, (configuration, word) in enumerate(terms):
        key = f"{name}_{index}"
        parameters[key] = word
        parts.append(f"plainto_tsquery('{configuration}',%({key})s)")
    return f"({f' {operator} '.join(parts)})" if parts else "''::tsquery"


def _rank_queries(terms: QueryTerms, parameters: dict) -> tuple[str, str, str, str]:
    candidates = _informative_terms(terms.candidates)
    primary_terms = _informative_terms(terms.primary)
    candidate = _tsquery(candidates, "||", parameters, "candidate")
    primary = _tsquery(primary_terms, "&&", parameters, "primary")
    full = _tsquery((*primary_terms, *terms.modifiers), "&&", parameters, "full")
    term_queries = ",".join(
        _tsquery((term,), "||", parameters, f"term_{index}")
        for index, term in enumerate(candidates)
    )
    return candidate, primary, full, term_queries


def _bm25_candidate_ctes(
    candidates: tuple[tuple[str, str], ...], parameters: dict, *, matched_terms: bool
) -> str:
    # Use the same PostgreSQL dictionaries and parameters as the candidate tsquery.
    if _simple_pairs(candidates):
        parameters["simple_terms"] = " ".join(word for _, word in candidates)
        lexemes = "tsvector_to_array(to_tsvector('simple',%(simple_terms)s))"
    else:
        lexemes = " || ".join(
            f"tsvector_to_array(to_tsvector('{configuration}',%(candidate_{index})s))"
            for index, (configuration, _) in enumerate(candidates)
        )
    # For ORs of single simple words, missing alternatives contribute no
    # positions. Use the matching posting terms once per hit across all fields.
    matched = "string_agg(DISTINCT w.lexeme,'|')::tsquery AS matched," if matched_terms else ""
    return f"""
        , requested_lexemes AS MATERIALIZED (
            SELECT q.lexeme,oam_bm25_term_key(q.lexeme) AS term_key
            FROM (SELECT DISTINCT unnest({lexemes}) AS lexeme) q
        ), term_weights AS MATERIALIZED (
            SELECT t.term_key,t.field,q.lexeme,
                (%(weights)s::float8[])[t.field]
                    * ln(1.0 + (s.n - t.df + 0.5) / (t.df + 0.5))::float8 AS weight,
                s.total_length::float8 / s.n AS avgdl
            FROM requested_lexemes q JOIN bm25_term_stats t
              ON t.term_key=q.term_key AND t.lexeme=q.lexeme
            JOIN bm25_corpus_stats s USING (tenant_id,user_id,field)
            WHERE (t.tenant_id,t.user_id)=(%(ann_tenant)s,%(ann_user)s)
        ), bm25_hits AS MATERIALIZED (
            SELECT p.unit_id,{matched}
                -- Keep floating-point accumulation independent of the join plan.
                sum(w.weight * p.tf * 2.2 / (p.tf + 1.2 * (0.25 + 0.75*p.length/w.avgdl))
                    ORDER BY w.term_key, w.field) AS score
            FROM term_weights w JOIN bm25_postings p
              ON (p.tenant_id,p.user_id,p.term_key,p.field)
               = (%(ann_tenant)s,%(ann_user)s,w.term_key,w.field)
            GROUP BY p.unit_id
        )"""


class RecallRepository:
    def __init__(
        self,
        connection,
        authority: AuthorizedUser,
        config: OAMConfig,
        *,
        deadline: float,
        request: SearchRequest | None = None,
        read_committed: bool = False,
    ):
        if not authority.allows("memory:read"):
            raise PermissionError("memory:read is required")
        self.connection = connection
        self.authority = authority
        self.config = config
        self.deadline = deadline
        self.request = request
        self.time_parameters = {}
        # Scoped cardinality depends on current_setting; pooled generic plans can
        # retain another user's small-history estimates for large fact collections.
        with connection.pipeline() if read_committed and Pipeline.is_supported() else nullcontext():
            if read_committed:
                connection.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
            connection.execute(
                SET_USER_CONTEXT_SQL + ", set_config('jit','off',true), "
                "set_config('plan_cache_mode','force_custom_plan',true)",
                (authority.tenant_id, authority.user_id),
            )
        self._has_insights: bool | None = None

    @property
    def has_insights(self) -> bool:
        if self._has_insights is None:
            self._has_insights = bool(
                self.connection.execute(
                    "SELECT EXISTS(SELECT 1 FROM insights WHERE tenant_id=%s AND user_id=%s)",
                    (self.authority.tenant_id, self.authority.user_id),
                ).fetchone()[0]
            )
        return self._has_insights

    @property
    def candidate_units_sql(self) -> str:
        return (
            ELIGIBLE_UNITS_CANDIDATE if self.has_insights else ELIGIBLE_UNITS_CANDIDATE_NO_INSIGHTS
        )

    @property
    def lexical_candidate_predicate(self) -> str:
        return "true"

    def _eligible(self, *, temporal: bool = False, candidate_facts: bool = False) -> str:
        predicate = "true"
        request = self.request
        if temporal and request is not None and request.time_window:
            basis = request.time_basis
            window = request.time_window
            self.time_parameters = {
                "time_start": window.start,
                "time_end": window.end,
                "time_role": "date_reference" if basis == "referenced" else "event",
            }

            def direct(alias):
                if basis in {"event", "referenced"}:
                    return (
                        "EXISTS (SELECT 1 FROM unit_times ut WHERE "
                        "(ut.tenant_id,ut.user_id,ut.unit_id)="
                        f"({alias}.tenant_id,{alias}.user_id,{alias}.unit_id) "
                        "AND ut.role=%(time_role)s AND ut.time_span && "
                        "tstzrange(%(time_start)s,%(time_end)s,'[)'))"
                    )
                column = {
                    "mentioned": "mentioned_at",
                    "created": "source_created_at",
                    "updated": "source_updated_at",
                }[basis]
                return f"{alias}.{column} <@ tstzrange(%(time_start)s,%(time_end)s,'[)')"

            predicate = (
                f"((u.kind<>'insight' AND {direct('u')}) OR (u.kind='insight' AND NOT EXISTS ("
                "SELECT 1 FROM insight_support isp WHERE "
                "(isp.tenant_id,isp.user_id,isp.insight_id,isp.insight_revision)="
                "(u.tenant_id,u.user_id,u.insight_id,u.insight_revision) AND NOT EXISTS ("
                "SELECT 1 FROM eligible child WHERE child.kind='fact' AND "
                "(child.tenant_id,child.user_id,child.memory_id)="
                f"(isp.tenant_id,isp.user_id,isp.memory_id) AND {direct('child')}))))"
            )
        return (
            f"WITH eligible AS NOT MATERIALIZED "
            f"({self.candidate_units_sql if candidate_facts else ELIGIBLE_UNITS}), "
            f"filtered AS NOT MATERIALIZED (SELECT u.* FROM eligible u WHERE {predicate}) "
        )

    def _execute(self, sql: str, parameters=(), *, configure_ann: bool = False):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("recall deadline exhausted")
        cursor = self.connection.cursor(row_factory=dict_row)
        if isinstance(parameters, dict):
            parameters = {
                **self.time_parameters,
                **parameters,
                "ann_tenant": self.authority.tenant_id,
                "ann_user": self.authority.user_id,
            }
        settings = "SELECT set_config('statement_timeout',%s,true)"
        setting_parameters = (str(max(1, int(remaining * 1000))),)
        if configure_ann and self.config.index.embedding_dimensions <= HALFVEC_HNSW_MAX:
            settings += ", " + ANN_SETTINGS_SQL
            setting_parameters += ann_parameters(self.config)
        # Preserve backend command order while sending setup and query together.
        # Exit drains results before fetch or the owning transaction's rollback.
        with self.connection.pipeline() if Pipeline.is_supported() else nullcontext():
            self.connection.execute(settings, setting_parameters)
            cursor.execute(sql, parameters, prepare=True if configure_ann else None)
        return cursor.fetchall()

    def user_generation(self) -> str | None:
        return self.user_state()["index_generation_id"]

    @property
    def causal_graph_enabled(self) -> bool:
        settings = (
            self.request.search_settings(self.config)
            if self.request is not None
            else self.config.search
        )
        return settings.causal_graph

    def record_trace(self, trace_id: str, policy_epoch: int, decisions: dict, result: dict) -> bool:
        # Recheck after rendering in the same statement that admits the trace.
        linked_ids = [
            item["unit_id"] for item in result.get("items", ()) if has_exact_support(item)
        ]
        linked_check = (
            f"AND (SELECT count(*) FROM ({ELIGIBLE_UNITS_CANDIDATE}) u "
            "WHERE u.unit_id=ANY(%s) AND u.generation_id=users.index_generation_id)=%s "
            if linked_ids
            else ""
        )
        reference_ids = decisions.get("ranked_page_unit_ids", ()) or decisions.get("arms", {}).get(
            "source_updated_at_desc", ()
        )
        reference_check = (
            f"AND (SELECT count(*) FROM ({ELIGIBLE_PASSAGE_UNITS}) p "
            "WHERE p.unit_id=ANY(%s) AND p.kind='resource_passage' "
            "AND p.origin='evidence' AND p.generation_id=users.index_generation_id)=%s "
            if reference_ids
            else ""
        )
        rows = self._execute(
            "INSERT INTO traces(tenant_id,user_id,trace_id,read_seq,generation_id,"
            "policy_epoch,decisions,content,expires_at) "
            "SELECT tenant_id,user_id,%s,published_seq,"
            "COALESCE(index_generation_id,%s),policy_epoch,"
            "%s,%s,clock_timestamp()+(%s*interval '1 day') FROM users "
            "WHERE tenant_id=%s AND user_id=%s AND state='active' AND policy_epoch=%s "
            + reference_check
            + linked_check
            + "FOR SHARE RETURNING trace_id",
            (
                trace_id,
                decisions.get("generation_id"),
                Jsonb(decisions),
                Jsonb(result),
                self.config.trace.metadata_retention_days,
                self.authority.tenant_id,
                self.authority.user_id,
                policy_epoch,
                *((reference_ids, len(reference_ids)) if reference_ids else ()),
                *((linked_ids, len(linked_ids)) if linked_ids else ()),
            ),
        )
        return bool(rows)

    def user_state(self, *, resource_labels: Sequence[str] | None = None) -> dict:
        # Readiness includes pending sources that have no eligible passage yet.
        scope = "s.input_role IN ('interaction','evidence_resource')"
        params: tuple = (self.authority.tenant_id, self.authority.user_id)
        if resource_labels is not None:
            scope = "s.input_role='evidence_resource' AND s.labels @> %s::text[]"
            params += (list(resource_labels),)
        rows = self._execute(
            "WITH active_user AS MATERIALIZED ("
            "SELECT tenant_id,user_id,index_generation_id,policy_epoch,accepted_seq FROM users "
            "WHERE tenant_id=%s AND user_id=%s AND state='active'), "
            "current_sources AS MATERIALIZED ("
            "SELECT s.tenant_id,s.user_id,s.source_id,s.active_version "
            "FROM active_user sc JOIN sources s ON "
            "(s.tenant_id,s.user_id)=(sc.tenant_id,sc.user_id) "
            f"WHERE s.status='active' AND {scope}), "
            "current_operations AS MATERIALIZED ("
            "SELECT DISTINCT o.tenant_id,o.user_id,o.operation_id,o.source_id,"
            "o.source_version,o.status,o.stage_state,o.created_at "
            "FROM active_user sc JOIN work_units w ON "
            "(w.tenant_id,w.user_id)=(sc.tenant_id,sc.user_id) "
            "JOIN operations o ON (o.tenant_id,o.user_id,o.operation_id)="
            "(w.tenant_id,w.user_id,w.operation_id) "
            "WHERE o.kind NOT IN ('consolidate','convert_pdf_page')), "
            "latest_operations AS MATERIALIZED ("
            "SELECT DISTINCT ON (o.tenant_id,o.user_id,o.source_id,o.source_version) "
            "o.tenant_id,o.user_id,o.source_id,o.source_version,o.status,o.stage_state "
            "FROM current_sources s JOIN current_operations o ON "
            "(o.tenant_id,o.user_id,o.source_id,o.source_version)="
            "(s.tenant_id,s.user_id,s.source_id,s.active_version) "
            "ORDER BY o.tenant_id,o.user_id,o.source_id,o.source_version,"
            "o.created_at DESC,o.operation_id DESC) "
            "SELECT sc.index_generation_id,sc.policy_epoch,sc.accepted_seq,"
            "EXISTS (SELECT 1 FROM search_units u WHERE "
            "u.tenant_id=current_setting('oam.tenant_id',true) AND "
            "u.user_id=current_setting('oam.user_id',true) "
            "AND u.generation_id=sc.index_generation_id "
            "AND u.kind='fact' AND u.locator ? 'name_change') AS has_name_changes,"
            "COALESCE(bool_or(base.stage_state->>'parse_coverage'='partial'),false) "
            "AS parse_partial,CASE "
            "WHEN bool_or(base.status IN ('partial_failed','failed_terminal','cancelled') "
            "OR base.stage_state->>'extraction_coverage'='partial' "
            "OR base.stage_state ? 'error') "
            "THEN 'partial' WHEN bool_or(s.source_id IS NOT NULL AND "
            "(base.status IS NULL OR base.status IN ('accepted','running'))) "
            "THEN 'pending' ELSE 'ready' END AS readiness FROM active_user sc "
            "LEFT JOIN current_sources s ON (s.tenant_id,s.user_id)=(sc.tenant_id,sc.user_id) "
            "LEFT JOIN latest_operations base ON "
            "(base.tenant_id,base.user_id,base.source_id,base.source_version)="
            "(s.tenant_id,s.user_id,s.source_id,s.active_version) "
            "GROUP BY sc.index_generation_id,sc.policy_epoch,sc.accepted_seq",
            params,
        )
        if not rows:
            raise PermissionError("active user is unavailable")
        return rows[0]

    def name_change_pairs(self, ids: Sequence[str], generation: str) -> list[dict]:
        """Map each matched fact or supporting passage to the latest eligible name and history."""
        return self._execute(
            self._eligible(temporal=True, candidate_facts=True)
            + """
            , changes AS MATERIALIZED (
                SELECT c.unit_id, a.unit_id AS anchor,
                       c.locator->'name_change'->>'entity_id' AS entity_id,
                       c.locator->'name_change'->>'old_name_id' AS old_name,
                       e.accepted_seq, c.locator->'message_index' AS message_index,
                       c.locator->'passage_index' AS passage_index, c.ordinal
                FROM filtered c
                JOIN unit_links l ON (l.tenant_id,l.user_id,l.source_id)=
                                      (c.tenant_id,c.user_id,c.unit_id)
                LEFT JOIN filtered a ON (a.tenant_id,a.user_id,a.unit_id,a.generation_id)=
                                        (l.tenant_id,l.user_id,l.target_id,c.generation_id)
                                    AND a.kind='fact'
                JOIN evidence e ON (e.tenant_id,e.user_id,e.evidence_id)=
                                   (c.tenant_id,c.user_id,c.evidence_id)
                WHERE c.generation_id=%(generation)s AND c.kind='fact'
                  AND c.locator ? 'name_change' AND l.kind='updates'
                  AND c.locator->'name_change'->>'prior_memory_id'=l.target_id
                  AND c.locator->'name_change'->>'kind' IN ('correction','rename')
            ), latest AS (
                SELECT DISTINCT ON (entity_id) entity_id, unit_id FROM changes
                ORDER BY entity_id, accepted_seq DESC, message_index DESC NULLS LAST,
                         passage_index DESC NULLS LAST,
                         ordinal DESC, unit_id DESC
            ), seeds AS MATERIALIZED (
                SELECT tenant_id,user_id,generation_id,unit_id,kind,evidence_id,passage_id
                FROM filtered WHERE unit_id=ANY(%(ids)s) AND generation_id=%(generation)s
            ), facts AS (
                SELECT unit_id AS seed, unit_id FROM seeds WHERE kind='fact'
                UNION ALL
                SELECT s.unit_id, f.unit_id FROM seeds s JOIN support sp
                  USING(tenant_id,user_id,evidence_id,passage_id)
                JOIN filtered f ON (f.tenant_id,f.user_id,f.memory_id,f.generation_id)=
                                   (sp.tenant_id,sp.user_id,sp.memory_id,s.generation_id)
                WHERE s.kind='passage' AND f.kind='fact'
            )
            SELECT DISTINCT f.seed, n.unit_id,
                   CASE WHEN f.unit_id=c.unit_id THEN c.anchor ELSE f.unit_id END AS partner
            FROM facts f LEFT JOIN unit_entities m ON m.tenant_id=%(ann_tenant)s
              AND m.user_id=%(ann_user)s AND m.generation_id=%(generation)s AND m.unit_id=f.unit_id
            JOIN changes c ON f.unit_id IN (c.anchor,c.unit_id)
              OR (m.entity_id=c.entity_id AND (m.name_id=c.old_name OR
                m.source_mentions @> jsonb_build_array(jsonb_build_object('name_id',c.old_name))))
            JOIN latest n ON n.entity_id=c.entity_id
            ORDER BY f.seed,n.unit_id,partner
            """,
            {"ids": list(ids), "generation": generation},
        )

    def _query_entity_names(self, query: str) -> list[dict]:
        terms = query_terms(query, max_terms=None)
        normalized = normalize_entity_text(query)
        if not normalized:
            return []
        parameters = {
            "entity_query": normalized,
            "query_name_keys": list(
                dict.fromkeys(
                    [
                        normalized,
                        *normalized.split(),
                        *re.findall(r"\w+(?:[.-]\w+)*", normalized),
                        # Single-Han names inside a run have no shared bigram.
                        # Probe only the exact name key, never the body postings.
                        *HAN.findall(normalized),
                    ]
                )
            ),
        }
        candidate = _tsquery((*terms.candidates, *terms.modifiers), "||", parameters, "name_term")
        return self._execute(
            "WITH matched_query_names AS MATERIALIZED ("
            "SELECT n.* FROM entity_names n WHERE "
            "n.tenant_id=current_setting('oam.tenant_id',true) "
            "AND n.user_id=current_setting('oam.user_id',true) "
            f"AND (n.lexical @@ {candidate} OR n.name_key=ANY(%(query_name_keys)s) "
            "OR (n.lexical=''::tsvector "
            "AND split_part(n.name_key,' ',1)=ANY(%(query_name_keys)s))) "
            "AND %(entity_query)s ~ ("
            r"CASE WHEN left(n.name_key,1) ~ '[[:alnum:]_]' "
            r"AND left(n.name_key,1) !~ '[㐀-鿿]' THEN '\m' ELSE '' END || "
            r"regexp_replace(n.name_key,'([\\.^$|?*+(){}\[\]])','\\\1','g') || "
            r"CASE WHEN right(n.name_key,1) ~ '[[:alnum:]_]' "
            r"AND right(n.name_key,1) !~ '[㐀-鿿]' THEN '\M' ELSE '' END))"
            + query_entity_support_ctes()
            + " SELECT DISTINCT n.entity_id,n.name_text,n.name_id FROM matched_query_names n "
            "WHERE EXISTS (SELECT 1 FROM name_support binding WHERE "
            "(binding.tenant_id,binding.user_id,binding.entity_id,"
            "binding.name_id)=(n.tenant_id,n.user_id,n.entity_id,n.name_id)) "
            "ORDER BY n.entity_id,n.name_text",
            parameters,
        )

    def lexical(self, query: str, limit: int) -> list[dict]:
        # Protected literals are ranked by anchors, including their query remainder.
        if has_literal_anchor(query):
            return []
        entity_names = (
            self._query_entity_names(query) if self.config.search.query_entity_boost else []
        )
        terms = query_terms(query, prioritized_names=[row["name_text"] for row in entity_names])
        candidates = _informative_terms(terms.candidates)
        parameters = {
            "limit": limit,
            "weights": list(self.config.search.fts_rank_weights),
            "normalization": LEXICAL_DOCUMENT_LENGTH_NORMALIZATION,
            "entity_boost": self.config.search.query_entity_boost,
        }
        fallback = not candidates
        if fallback:
            if not terms.candidates and not entity_names:
                return []
            if not entity_names:
                return self._execute(
                    self._eligible(candidate_facts=True)
                    + "SELECT u.unit_id,ts_rank_cd(u.lexical,plainto_tsquery('simple',%(query)s)) "
                    "AS score,true AS strict_match FROM filtered u WHERE "
                    "u.lexical @@ plainto_tsquery('simple',%(query)s) "
                    "ORDER BY score DESC,u.mentioned_at DESC NULLS LAST,u.unit_id "
                    "LIMIT %(limit)s",
                    {"query": query, "limit": limit},
                )
            candidates = (("simple", query),)
            terms = QueryTerms(candidates, candidates, ())
        request = self.request
        settings = request.search_settings(self.config) if request else self.config.search
        whole_query = fallback or settings.lexical_ranking == "whole_query"
        if whole_query:
            parameters["normalization"] = (
                LEXICAL_DOCUMENT_LENGTH_NORMALIZATION
                if request is not None and request.recall_level.value != "fast" and not fallback
                else LEXICAL_WHOLE_QUERY_NORMALIZATION
            )
        candidate, primary, full, term_queries = _rank_queries(terms, parameters)
        if fallback:
            candidate = primary = full = _tsquery(candidates, "&&", parameters, "fallback")
        lexical_vector = "u.lexical" if fallback else "u.lexical_bilingual"
        bm25 = not fallback and self.config.search.lexical_ranker == "bm25"
        rank_user_originals = (
            bm25
            and whole_query
            and request is not None
            and request.recall_level.value == "normal"
            and request.include.chunks
            and limit > 1
        )
        matched_terms = bm25 and whole_query and not entity_names and _simple_pairs(candidates)
        bm25_prefix = (
            _bm25_candidate_ctes(candidates, parameters, matched_terms=matched_terms)
            if bm25
            else ""
        )
        score_query = "bm.matched" if matched_terms else "q.candidate"
        bm25_score = "bm.score"
        entity_prefix = ""
        entity_hints = ""
        entity_match = "false"
        hits_predicate = f"{lexical_vector} @@ {score_query}"
        hits_source = "search_units u"
        if bm25:
            hits_source += (
                " JOIN bm25_hits bm ON (u.tenant_id,u.user_id,u.unit_id)"
                "=(%(ann_tenant)s,%(ann_user)s,bm.unit_id)"
            )
        if entity_names:
            parameters["query_entities"] = sorted({row["entity_id"] for row in entity_names})
            entity_prefix = (
                ", query_entity_memberships AS MATERIALIZED ("
                "SELECT * FROM unit_entities WHERE "
                "tenant_id=current_setting('oam.tenant_id',true) "
                "AND user_id=current_setting('oam.user_id',true) "
                "AND entity_id=ANY(%(query_entities)s))"
                + query_entity_support_ctes(include_memberships=True)
                + ", query_entity_units AS MATERIALIZED (SELECT DISTINCT unit_id FROM memberships)"
            )
            if (
                request is not None
                and request.search_tier(self.config).entity_semantic_graph == "corroborated"
                and len(entity_names) == 1
                and (matched := entity_names[0]).get("name_id")
                and whole_source_mention(
                    normalize_entity_text(query), normalize_entity_text(matched["name_text"])
                )
            ):
                # Check uniqueness before the lexical cut. The only fact naming
                # a subject can still describe a second subject's progress.
                parameters.update(query_name=matched["name_id"])
                entity_hints = (
                    ", (SELECT min(unit_id) FROM (SELECT m.unit_id,m.name_id,NOT EXISTS ("
                    "SELECT 1 FROM unit_entities other WHERE "
                    "(other.tenant_id,other.user_id,other.unit_id,other.generation_id)="
                    "(m.tenant_id,m.user_id,m.unit_id,m.generation_id) "
                    "AND other.entity_id IS DISTINCT FROM m.entity_id) AS sole_subject "
                    "FROM memberships m LIMIT 2) hits HAVING count(*)=1 "
                    "AND min(name_id)=%(query_name)s AND bool_and(sole_subject)) "
                    "AS sole_entity_fact"
                    ", (SELECT jsonb_build_object('target',min(unit_id),'entity',min(entity_id),"
                    "'name_ids',ARRAY[%(query_name)s::text,min(name_id)]) FROM ("
                    "SELECT m.unit_id,m.entity_id,m.name_id FROM memberships m "
                    "JOIN filtered f USING(tenant_id,user_id,unit_id,generation_id) "
                    "WHERE m.name_id<>%(query_name)s AND f.locator->>'role'='user' LIMIT 2"
                    ") alternatives HAVING count(*)=1) AS alias_target"
                )
            if bm25:
                # Carry scores through candidate deduplication to avoid rescanning
                # the materialized BM25 hits for every candidate.
                lexical_hits = (
                    "SELECT unit_id,max(score) AS score,bool_or(entity_match) AS entity_match "
                    "FROM (SELECT unit_id,score,false AS entity_match FROM bm25_hits "
                    "UNION ALL SELECT unit_id,NULL::float8,true FROM query_entity_units) matches "
                    "GROUP BY unit_id"
                )
                bm25_score = "candidate_hit.score"
                entity_match = "candidate_hit.entity_match"
                hits_predicate = f"({hits_predicate} OR {entity_match})"
            else:
                lexical_hits = (
                    "SELECT u.unit_id FROM search_units u,queries q WHERE "
                    "u.tenant_id=current_setting('oam.tenant_id',true) "
                    "AND u.user_id=current_setting('oam.user_id',true) "
                    f"AND {self.lexical_candidate_predicate} AND {hits_predicate} "
                    "UNION SELECT unit_id FROM query_entity_units"
                )
                entity_match = "u.unit_id IN (SELECT unit_id FROM query_entity_units)"
                hits_predicate = "true"
            entity_prefix += f", lexical_candidate_hits AS MATERIALIZED ({lexical_hits})"
            hits_source = (
                "lexical_candidate_hits candidate_hit JOIN search_units u "
                "ON (u.tenant_id,u.user_id,u.unit_id)"
                "=(%(ann_tenant)s,%(ann_user)s,candidate_hit.unit_id)"
            )
        score_vector = lexical_vector
        if not whole_query:
            # Concatenating an empty tsvector preserves its positions and weights, while
            # materializing one detoasted value for all comparisons on this physical hit.
            hits_source += (
                f" CROSS JOIN LATERAL (SELECT {lexical_vector} || ''::tsvector AS value "
                "OFFSET 0) score_vector"
            )
            score_vector = "score_vector.value"
        cover_density = (
            f"ts_rank_cd(%(weights)s::float4[],{score_vector},{score_query},%(normalization)s)"
        )
        partial_score = (
            f"coalesce({bm25_score},0) + 2.0 * {cover_density}" if bm25 else cover_density
        )
        score = "u.partial_score*(1+%(entity_boost)s*u.entity_match::int)"
        # Order matches before checking support so a common term does not
        # validate the entire history. Eligibility still precedes every cap.
        eligible_ordered = self.candidate_units_sql.replace("FROM search_units u", "FROM ordered u")
        term_prefix = ""
        term_matches = ""
        if not whole_query:
            entity_tail = ",NULL::tsquery" if entity_names else ""
            term_prefix = (
                ", lexical_terms AS MATERIALIZED (SELECT t.term,t.term_order "
                f"FROM unnest(ARRAY[{term_queries}{entity_tail}]) "
                "WITH ORDINALITY AS t(term,term_order))"
            )
            # Keep the hit rows small when each term scans them.
            term_matches = (
                "ARRAY(SELECT t.term_order FROM lexical_terms t "
                f"WHERE {score_vector} @@ t.term) AS matched_term_orders,"
            )
        user_original = (
            "(u.kind='passage' AND u.origin='memory' AND u.locator->>'role'='user') "
            "AS user_original,"
            if rank_user_originals
            else ""
        )
        hits_sql = (
            "WITH queries AS (SELECT "
            f"{candidate} AS candidate,{primary} AS primary,{full} AS full)"
            f"{bm25_prefix}{entity_prefix}{term_prefix}, hits AS MATERIALIZED "
            "(SELECT u.tenant_id,u.user_id,u.unit_id,u.kind,u.origin,"
            "u.source_id,u.source_version,u.evidence_id,u.passage_id,u.memory_id,"
            "u.insight_id,u.insight_revision,u.generation_id,"
            f"{term_matches}u.mentioned_at,{user_original}"
            f"{partial_score} AS partial_score,"
            f"{score_vector} @@ q.full AS full_match,"
            f"{score_vector} @@ q.primary AS primary_match,"
            f"({entity_match}) AS entity_match "
            f"FROM {hits_source},queries q WHERE "
            "u.tenant_id=current_setting('oam.tenant_id',true) "
            "AND u.user_id=current_setting('oam.user_id',true) "
            f"AND {self.lexical_candidate_predicate} AND {hits_predicate})"
        )
        if whole_query:
            order = (
                "u.full_match DESC,u.primary_match DESC,score DESC,"
                "u.mentioned_at DESC NULLS LAST,u.unit_id"
            )
            ordered = (
                hits_sql + f", ordered AS (SELECT u.*,{score} AS score FROM hits u "
                f"ORDER BY {order} OFFSET 0) "
            )
            if rank_user_originals:
                fields = (
                    "u.unit_id,u.kind,u.score,u.entity_match,u.full_match,u.primary_match,"
                    "u.mentioned_at,u.user_original,"
                    "(u.full_match OR u.primary_match) AS strict_match"
                )
                eligible_user_originals = eligible_ordered.replace(
                    "FROM ordered u", "FROM user_ordered u"
                )
                # The shared order makes the original top four redundant when the ordinary
                # shortlist already contains four originals or exhausts all eligible hits.
                rows = self._execute(
                    ordered + f", ordinary AS MATERIALIZED (SELECT 0 AS branch,{fields} "
                    f"FROM ({eligible_ordered}) u ORDER BY {order} LIMIT %(limit)s), "
                    f"user_ordered AS (SELECT u.*,{score} AS score FROM hits u "
                    "WHERE u.user_original AND (SELECT count(*) FROM ordinary)=%(limit)s "
                    "AND (SELECT count(*) FROM ordinary WHERE user_original)<4 "
                    f"ORDER BY {order} OFFSET 0) "
                    "SELECT unit_id,kind,score,entity_match,strict_match,branch"
                    f"{entity_hints} FROM ("
                    "SELECT * FROM ordinary UNION ALL "
                    f"(SELECT 1 AS branch,{fields} FROM ({eligible_user_originals}) u "
                    f"ORDER BY {order} LIMIT 4)) u ORDER BY branch,{order}",
                    parameters,
                )
                ordinary, originals = [], []
                for row in rows:
                    if row.pop("branch") == 0:
                        ordinary.append(row)
                    else:
                        originals.append(row)
                known = {row["unit_id"] for row in ordinary}
                novel = [row for row in originals if row["unit_id"] not in known][:2]
                for index, row in enumerate(novel):
                    ordinary.insert(2 * index + 1, row)
                return ordinary[:limit]
            return self._execute(
                ordered + "SELECT u.unit_id,u.kind,u.score,u.entity_match,"
                f"(u.full_match OR u.primary_match) AS strict_match{entity_hints} FROM ("
                + eligible_ordered
                + f") u ORDER BY {order} LIMIT %(limit)s",
                parameters,
            )
        rows = self._execute(
            hits_sql + " "
            "SELECT t.term_order,hit.unit_id,hit.kind,hit.mentioned_at,hit.full_match,"
            f"hit.primary_match,hit.entity_match{entity_hints} "
            "FROM lexical_terms t "
            "CROSS JOIN LATERAL (WITH ordered AS (SELECT u.*,"
            f"{score} AS score "
            "FROM hits u WHERE t.term_order = ANY(u.matched_term_orders) "
            "OR (t.term IS NULL AND u.entity_match AND u.partial_score=0) "
            "ORDER BY u.full_match DESC,u.primary_match DESC,score DESC,"
            "u.mentioned_at DESC NULLS LAST,u.unit_id OFFSET 0) "
            "SELECT u.unit_id,u.kind,u.mentioned_at,u.full_match,u.primary_match,u.score,"
            "u.entity_match FROM ("
            + eligible_ordered
            + ") u ORDER BY u.full_match DESC,u.primary_match DESC,u.score DESC,"
            "u.mentioned_at DESC NULLS LAST,u.unit_id LIMIT %(limit)s) hit "
            "ORDER BY t.term_order,hit.full_match DESC,hit.primary_match DESC,hit.score DESC,"
            "hit.mentioned_at DESC NULLS LAST,hit.unit_id",
            parameters,
        )

        def hints(row):
            if not entity_hints:
                return {}
            return {key: row[key] for key in ("alias_target", "sole_entity_fact")}

        arms = [[] for _ in candidates]
        evidence = {}
        tail = []
        for row in rows:
            if row["term_order"] > len(arms):
                tail.append(
                    {
                        "unit_id": row["unit_id"],
                        "score": 0.0,
                        "strict_match": False,
                        "entity_match": True,
                        **hints(row),
                    }
                )
                continue
            arms[row["term_order"] - 1].append(row["unit_id"])
            evidence[row["unit_id"]] = row
        ranked = reciprocal_rank_fusion(arms, rrf_k=self.config.search.rrf_k)
        boosted_scores = {
            item.node_id: item.score
            * (1 + self.config.search.query_entity_boost * evidence[item.node_id]["entity_match"])
            for item in ranked
        }
        ranked = sorted(
            ranked,
            key=lambda item: (
                -evidence[item.node_id]["full_match"],
                -evidence[item.node_id]["primary_match"],
                -boosted_scores[item.node_id],
                -(
                    evidence[item.node_id]["mentioned_at"].timestamp()
                    if evidence[item.node_id]["mentioned_at"]
                    else float("-inf")
                ),
                item.node_id,
            ),
        )
        selected = [
            {
                "unit_id": item.node_id,
                "kind": evidence[item.node_id]["kind"],
                "score": boosted_scores[item.node_id],
                "entity_match": evidence[item.node_id]["entity_match"],
                **hints(evidence[item.node_id]),
                "strict_match": bool(
                    evidence[item.node_id]["full_match"] or evidence[item.node_id]["primary_match"]
                ),
            }
            for item in ranked[:limit]
        ]
        return [*selected, *tail[: max(0, limit - len(selected))]]

    def anchors(self, query: str, limit: int) -> list[dict]:
        predicate, parameters = _anchor_predicate(query)
        if not predicate:
            return []
        terms = query_terms(_ANCHOR.sub(" ", query))
        candidates = _informative_terms(terms.candidates)
        parameters.update(limit=limit, weights=list(self.config.search.fts_rank_weights))
        relevance_order = ""
        if candidates:
            candidate, primary, full, term_queries = _rank_queries(terms, parameters)
            relevance_order = (
                f"(u.lexical_bilingual @@ {full}) DESC,"
                f"(u.lexical_bilingual @@ {primary}) DESC,"
                f"(SELECT count(*) FROM unnest(ARRAY[{term_queries}]) t(term) "
                "WHERE u.lexical_bilingual @@ t.term) DESC,"
                f"ts_rank_cd(%(weights)s::float4[],u.lexical_bilingual,{candidate}) DESC,"
            )
        # Check source/support eligibility only for scoped literal matches, before the result cap.
        return self._execute(
            self._eligible()
            + ", physical_matches AS MATERIALIZED (SELECT u.tenant_id,u.user_id,u.unit_id "
            "FROM search_units u WHERE (u.tenant_id,u.user_id)=(%(ann_tenant)s,%(ann_user)s) "
            f"AND ({predicate})) "
            "SELECT u.unit_id,1.0 AS score FROM physical_matches p CROSS JOIN LATERAL ("
            "SELECT u.* FROM filtered u WHERE (u.tenant_id,u.user_id,u.unit_id)="
            "(p.tenant_id,p.user_id,p.unit_id) OFFSET 0) u ORDER BY "
            + relevance_order
            + "u.mentioned_at DESC NULLS LAST,u.unit_id LIMIT %(limit)s",
            parameters,
        )

    def dense(self, vector: Sequence[float], limit: int) -> list[dict]:
        distance = ann_distance(self.config)
        return self._execute(
            self._eligible(candidate_facts=True)
            + "SELECT u.unit_id,u.kind,u.source_id,u.source_version,u.passage_id,"
            + f"1-({distance}) AS score FROM search_units u WHERE "
            + owner_scope()
            + "AND "
            + "(SELECT true FROM filtered f WHERE "
            "(f.tenant_id,f.user_id,f.unit_id)=(u.tenant_id,u.user_id,u.unit_id)) IS TRUE "
            f"ORDER BY {distance} LIMIT %(limit)s",
            {"vector": json.dumps(tuple(vector)), "limit": limit},
            configure_ann=True,
        )

    def partial_lexical_rank_offsets(self, query: str, unit_ids: tuple[str, ...]) -> dict[str, int]:
        terms = _terms_by_language(_informative_terms(query_terms(query).primary))
        rows = self._execute(
            "WITH query_lexemes AS MATERIALIZED (SELECT DISTINCT unnest("
            "tsvector_to_array(to_tsvector('english',%(english)s)) || "
            "tsvector_to_array(to_tsvector('simple',%(simple)s))) AS lexeme), "
            "lexical_units AS MATERIALIZED ("
            "SELECT u.unit_id,tsvector_to_array(u.lexical_bilingual) AS lexemes "
            "FROM search_units u WHERE "
            + owner_scope()
            + "AND u.unit_id=ANY(%(units)s) AND u.kind='resource_passage') "
            "SELECT unit_id,(SELECT count(*) FILTER (WHERE NOT q.lexeme=ANY(u.lexemes)) "
            "/ greatest(1,count(*) FILTER (WHERE q.lexeme=ANY(u.lexemes))) "
            "FROM query_lexemes q) AS rank_offset FROM lexical_units u",
            {**terms, "units": list(unit_ids)},
        )
        return {row["unit_id"]: row["rank_offset"] for row in rows if row["rank_offset"]}

    def personal_evidence(self, vector: Sequence[float], limit: int) -> list[dict]:
        # Keep both lookups tied to their parent. Flattening the joins can repeat
        # every memory's support checks for each unrelated passage.
        return self._execute(
            "WITH eligible_passages AS NOT MATERIALIZED (" + ELIGIBLE_PASSAGE_UNITS + "), "
            "eligible_memories AS NOT MATERIALIZED (" + _ELIGIBLE_MEMORIES + "), "
            "eligible_support AS NOT MATERIALIZED (" + ELIGIBLE_SUPPORT + "), "
            "supported AS MATERIALIZED ("
            "SELECT DISTINCT s.tenant_id,s.user_id,s.source_id,s.source_version,"
            "s.evidence_id,s.passage_id,s.generation_id "
            "FROM eligible_memories m CROSS JOIN LATERAL ("
            "SELECT s.* FROM eligible_support s "
            "WHERE (m.tenant_id,m.user_id,m.memory_id,m.generation_id)="
            "(s.tenant_id,s.user_id,s.memory_id,s.generation_id) "
            "AND s.span->>'role'='user' OFFSET 0) s "
            "WHERE m.category IN ('preference','experience')), "
            "qualified AS MATERIALIZED ("
            "SELECT u.unit_id,u.embedding FROM supported s CROSS JOIN LATERAL ("
            "SELECT u.unit_id,u.embedding FROM eligible_passages u "
            "WHERE (s.tenant_id,s.user_id,s.source_id,s.source_version)="
            "(u.tenant_id,u.user_id,u.source_id,u.source_version) "
            "AND (s.evidence_id,s.passage_id,s.generation_id)="
            "(u.evidence_id,u.passage_id,u.generation_id) "
            "AND u.kind='passage' AND u.origin='memory' "
            "AND u.locator->>'role'='user' AND u.embedding IS NOT NULL OFFSET 0) u) "
            "SELECT u.unit_id FROM qualified u "
            "ORDER BY u.embedding <=> %(vector)s::vector,u.unit_id LIMIT %(limit)s",
            {"vector": json.dumps(tuple(vector)), "limit": limit},
        )

    def related_user_fact(self, unit_ids: Sequence[str]) -> dict | None:
        if not unit_ids:
            return None
        scope = owner_scope()
        distance = ann_distance(self.config, right="s.embedding")
        user_fact = (
            "u.kind='fact' AND EXISTS (SELECT 1 FROM support sp WHERE "
            "(sp.tenant_id,sp.user_id,sp.memory_id)=(u.tenant_id,u.user_id,u.memory_id) "
            "AND sp.support_kind NOT IN ('subject','request') AND sp.span->>'role'='user') "
        )
        eligible = (
            "(SELECT true FROM filtered f WHERE "
            "(f.tenant_id,f.user_id,f.unit_id)=(u.tenant_id,u.user_id,u.unit_id)) IS TRUE "
        )
        rows = self._execute(
            self._eligible(candidate_facts=True)
            + ", seed AS MATERIALIZED (SELECT u.unit_id,u.embedding FROM ("
            "SELECT u.tenant_id,u.user_id,u.unit_id,u.embedding,"
            "array_position(%(ids)s,u.unit_id) AS position FROM search_units u WHERE "
            + scope
            + "AND "
            + user_fact
            + "AND u.unit_id=ANY(%(ids)s) ORDER BY position OFFSET 0) u WHERE "
            + eligible
            + "ORDER BY u.position LIMIT 1), "
            "ranked AS MATERIALIZED (SELECT u.tenant_id,u.user_id,u.unit_id,"
            "u.source_id,u.source_version,u.distance FROM seed s CROSS JOIN LATERAL ("
            "SELECT u.tenant_id,u.user_id,u.unit_id,u.memory_id,"
            f"u.source_id,u.source_version,{distance} AS distance "
            "FROM search_units u WHERE "
            + scope
            + "AND "
            + user_fact
            + "AND u.unit_id<>s.unit_id AND u.source_id IS NOT NULL "
            "AND " + eligible + f"ORDER BY {distance} LIMIT 1) u) "
            "SELECT s.unit_id AS seed_id,u.unit_id,u.source_id,u.source_version "
            "FROM seed s JOIN ranked u ON true",
            {"ids": list(unit_ids)},
            configure_ann=True,
        )
        return rows[0] if rows else None

    def resources_by_update(self, generation: str, labels: Sequence[str], limit: int):
        """Count, order and hydrate one opening per eligible document in the same snapshot."""
        rows = self._execute(
            f"""
            WITH eligible AS NOT MATERIALIZED ({ELIGIBLE_PASSAGE_UNITS}),
            openings AS MATERIALIZED (
                SELECT DISTINCT ON (u.source_id) u.source_id, u.unit_id, u.source_updated_at
                FROM eligible u JOIN sources s USING (tenant_id,user_id,source_id)
                WHERE u.kind='resource_passage' AND u.origin='evidence'
                  AND u.generation_id=%(generation)s AND u.source_version=s.active_version
                  AND s.input_role='evidence_resource' AND s.status='active'
                  AND s.labels @> %(labels)s::text[]
                ORDER BY u.source_id,u.ordinal,u.unit_id
            ), page AS (
                SELECT * FROM openings WHERE source_updated_at IS NOT NULL
                ORDER BY source_updated_at DESC,source_id LIMIT %(limit)s
            ), totals AS (
                SELECT count(source_updated_at) AS dated,
                       count(*) - count(source_updated_at) AS undated FROM openings
            )
            SELECT totals.*,u.unit_id,u.content_text AS text,u.locator,p.source_updated_at
            FROM totals LEFT JOIN page p ON true
            LEFT JOIN search_units u ON (u.tenant_id,u.user_id,u.unit_id)=
                (%(ann_tenant)s,%(ann_user)s,p.unit_id)
            ORDER BY p.source_updated_at DESC,p.source_id
            """,
            {"generation": generation, "labels": list(labels), "limit": limit},
        )
        items = [
            {
                "unit_id": row["unit_id"],
                "kind": "resource_passage",
                "origin": "evidence",
                "memory_id": None,
                "insight_id": None,
                "insight_revision": None,
                "text": row["text"],
                "citations": [row["locator"]],
                "paths": [],
                "time_evidence": [
                    {"role": "updated", "at": row["source_updated_at"].astimezone(UTC).isoformat()}
                ],
            }
            for row in rows
            if row["unit_id"] is not None
        ]
        return items, rows[0]["dated"], rows[0]["undated"]

    def hydrate(self, unit_ids: Sequence[str]) -> list[dict]:
        # Start with requested support keys. A memory ID alone still lets the
        # planner scan unrelated passages for every citation.
        rows = self._execute(
            self._eligible(candidate_facts=True).rstrip() + ", "
            "valid_support AS MATERIALIZED (SELECT sp.* FROM ("
            "SELECT sp.tenant_id,sp.user_id,sp.memory_id,sp.evidence_id,sp.passage_id "
            "FROM support sp WHERE sp.tenant_id=current_setting('oam.tenant_id',true) "
            "AND sp.user_id=current_setting('oam.user_id',true) AND sp.memory_id IN ("
            "SELECT u.memory_id FROM search_units u WHERE "
            "u.tenant_id=current_setting('oam.tenant_id',true) "
            "AND u.user_id=current_setting('oam.user_id',true) "
            "AND u.unit_id=ANY(%(ids)s) AND u.memory_id IS NOT NULL "
            "UNION SELECT isp.memory_id FROM insight_support isp JOIN search_units u ON "
            "(u.tenant_id,u.user_id,u.insight_id,u.insight_revision)="
            "(isp.tenant_id,isp.user_id,isp.insight_id,isp.insight_revision) "
            "WHERE u.tenant_id=current_setting('oam.tenant_id',true) "
            "AND u.user_id=current_setting('oam.user_id',true) "
            "AND u.unit_id=ANY(%(ids)s) AND u.kind='insight')) seed "
            f"CROSS JOIN LATERAL (SELECT sp.* FROM ({ELIGIBLE_SUPPORT}) sp WHERE "
            "(sp.tenant_id,sp.user_id,sp.memory_id,sp.evidence_id,sp.passage_id)="
            "(seed.tenant_id,seed.user_id,seed.memory_id,seed.evidence_id,seed.passage_id) "
            "OFFSET 0) sp) "
            "SELECT u.unit_id,u.kind,u.memory_id,u.insight_id,u.insight_revision,"
            "u.origin,u.content_text AS text,"
            "u.locator - 'related_existing_ids' - 'name_change' AS locator, "
            "u.mentioned_at,u.source_created_at,u.source_updated_at, "
            "(SELECT i.subtype FROM insights i WHERE "
            "(i.tenant_id,i.user_id,i.insight_id,i.revision)="
            "(u.tenant_id,u.user_id,u.insight_id,u.insight_revision)) AS subtype, "
            "COALESCE((SELECT jsonb_agg(jsonb_build_object('memory_id',isp.memory_id,"
            "'support_revision',isp.support_revision) ORDER BY isp.memory_id) "
            "FROM insight_support isp WHERE "
            "(isp.tenant_id,isp.user_id,isp.insight_id,isp.insight_revision)="
            "(u.tenant_id,u.user_id,u.insight_id,u.insight_revision)), '[]') AS supports, "
            f"COALESCE((SELECT jsonb_agg({SUPPORT_CITATION_FIELDS} || "
            "jsonb_build_object('source_id',sp.source_id,"
            "'source_version',sp.source_version,'evidence_id',sp.evidence_id,"
            "'passage_id',sp.passage_id,'span',sp.span) "
            "ORDER BY sp.source_id,sp.passage_id,sp.memory_id) "
            "FROM valid_support sp WHERE sp.memory_id=ANY(CASE WHEN u.kind='insight' "
            "THEN ARRAY(SELECT isp.memory_id FROM insight_support isp WHERE "
            "(isp.tenant_id,isp.user_id,isp.insight_id,isp.insight_revision)="
            "(u.tenant_id,u.user_id,u.insight_id,u.insight_revision)) "
            "ELSE ARRAY[u.memory_id] END)), "
            "jsonb_build_array(u.locator - 'related_existing_ids' - 'name_change')) AS citations, "
            "COALESCE((SELECT jsonb_agg(jsonb_build_object("
            "'role',ut.role,'range',ut.time_span::text,"
            "'detail',ut.detail) ORDER BY ut.annotation_id) FROM unit_times ut WHERE "
            "(ut.tenant_id,ut.user_id,ut.unit_id)=(u.tenant_id,u.user_id,u.unit_id)), "
            "'[]') AS time_evidence "
            "FROM filtered u WHERE unit_id=ANY(%(ids)s) ORDER BY array_position(%(ids)s,unit_id)",
            {"ids": list(unit_ids)},
        )
        for row in rows:
            if row["kind"] != "insight":
                row.pop("subtype")
                row.pop("supports")
            for column, role in (
                ("mentioned_at", "mentioned"),
                ("source_created_at", "created"),
                ("source_updated_at", "updated"),
            ):
                instant = row.pop(column)
                if instant is not None:
                    row["time_evidence"].append({"role": role, "at": instant.isoformat()})
        return rows

    def insight_support_units(
        self, unit_ids: Sequence[str], vector: Sequence[float] | None, limit: int
    ) -> list[dict]:
        """Rank bounded supports of current eligible parents, independent of direct hits."""
        if not unit_ids:
            return []
        return self._execute(
            self._eligible(candidate_facts=True).rstrip()
            + " SELECT parent.unit_id AS insight_unit_id,child.* FROM filtered parent "
            "CROSS JOIN LATERAL (SELECT fact.unit_id,fact.memory_id,sp.support_revision,"
            "CASE WHEN %(vector)s::vector IS NOT NULL THEN "
            "fact.embedding <=> %(vector)s::vector END AS distance "
            "FROM insight_support sp JOIN filtered fact ON fact.kind='fact' AND "
            "(fact.tenant_id,fact.user_id,fact.memory_id,fact.generation_id)="
            "(sp.tenant_id,sp.user_id,sp.memory_id,parent.generation_id) "
            "WHERE (sp.tenant_id,sp.user_id,sp.insight_id,sp.insight_revision)="
            "(parent.tenant_id,parent.user_id,parent.insight_id,parent.insight_revision) "
            "AND sp.support_revision=1 ORDER BY distance NULLS LAST,fact.unit_id "
            "LIMIT %(limit)s) child WHERE parent.kind='insight' "
            "AND parent.unit_id=ANY(%(ids)s) "
            "ORDER BY array_position(%(ids)s,parent.unit_id),"
            "child.distance NULLS LAST,child.unit_id",
            {
                "ids": list(unit_ids),
                "vector": json.dumps(tuple(vector)) if vector else None,
                "limit": limit,
            },
        )

    def source_passage_locators(self, source_ids: Sequence[str]) -> list[dict]:
        if not source_ids:
            return []
        # Bound the inputs before eligibility joins so a small owner in a large database
        # does not get a plan that repeatedly scans unrelated source projections.
        return self._execute(
            "WITH source_units AS MATERIALIZED ("
            "SELECT u.tenant_id,u.user_id,u.unit_id,u.passage_id,u.source_id,u.source_version,"
            "u.generation_id,u.locator,u.ordinal FROM search_units u WHERE "
            + owner_scope()
            + "AND u.kind='passage' AND u.source_id=ANY(%(source_ids)s)), "
            "eligible AS NOT MATERIALIZED ("
            + ELIGIBLE_PASSAGE_UNITS
            + ") SELECT u.unit_id,u.passage_id,u.source_id,u.source_version,"
            "u.generation_id,u.locator "
            "FROM source_units u WHERE (SELECT true FROM eligible e WHERE "
            "(e.tenant_id,e.user_id,e.unit_id)=(u.tenant_id,u.user_id,u.unit_id)) IS TRUE "
            "ORDER BY u.source_id,u.source_version,u.ordinal,u.unit_id",
            {"source_ids": list(source_ids)},
        )

    def resource_page_dense(
        self,
        vector: Sequence[float],
        generation_id: str,
        limit: int,
        *,
        lexical_ids: Sequence[str] = (),
    ) -> list[str]:
        """Rank eligible pages by their best admitted vector and choose a citable passage."""
        query = (
            resource_sql.PAGE_LAYOUT_DENSE
            if pdf_layout_enabled(
                generation_id, opted_in=self.config.resource.pdf_layout_text_grouping
            )
            else resource_sql.PAGE_DENSE
        )
        rows = self._execute(
            query,
            {
                "vector": json.dumps(tuple(vector)),
                "generation": generation_id,
                "limit": limit,
                "lexical_ids": list(lexical_ids),
            },
        )
        return [row["unit_id"] for row in rows]

    def resource_page_dense_groups(
        self, vector: Sequence[float], generation_id: str, limit: int
    ) -> tuple[list | None, list[list[str]]]:
        """Rank pages and return their eligible passages with the same-snapshot revision."""
        query = (
            resource_sql.PAGE_LAYOUT_DENSE_GROUPS
            if pdf_layout_enabled(
                generation_id, opted_in=self.config.resource.pdf_layout_text_grouping
            )
            else resource_sql.PAGE_DENSE_GROUPS
        )
        rows = self._execute(
            query,
            {"vector": json.dumps(tuple(vector)), "generation": generation_id, "limit": limit},
        )
        return (rows[0]["revision"] if rows else None), [row["unit_ids"] for row in rows]

    def resource_page_revision(self) -> list | None:
        rows = self._execute(resource_sql.PAGE_RETRIEVAL_REVISION, {})
        return rows[0]["revision"] if rows else None

    def resource_page_lexical(self, query: str, generation_id: str, limit: int) -> list[str]:
        """Rank eligible pages by body BM25 and return their strongest lexical passages."""
        terms = _resource_query_parameters(query)
        if not any(terms.values()):
            return []
        (previous,) = self.connection.execute("SHOW enable_nestloop").fetchone()
        # The matches-to-lengths join otherwise plans as a repeated corpus scan.
        self.connection.execute("SET LOCAL enable_nestloop = off")
        rows = self._execute(
            resource_sql.PAGE_LEXICAL, {**terms, "generation": generation_id, "limit": limit}
        )
        self.connection.execute("SELECT set_config('enable_nestloop',%s,true)", (previous,))
        return [row["unit_id"] for row in rows]

    def resource_page_evidence(
        self, unit_ids: Sequence[str], generation_id: str, *, vector: Sequence[float] | None = None
    ) -> list[dict]:
        """Read complete current page text for ranked native passage leaders."""
        return self._execute(
            resource_sql.PAGE_EVIDENCE,
            {
                "ids": list(unit_ids),
                "generation": generation_id,
                "vector": json.dumps(tuple(vector)) if vector is not None else None,
            },
        )

    def resource_pdf_original(
        self, source_id: str, source_version: int
    ) -> OriginalDescriptor | None:
        """Read the current authorized PDF version associated with a ranked page."""
        rows = self._execute(
            READ_ORIGINAL_SQL,
            (self.authority.tenant_id, self.authority.user_id, source_id, source_version),
        )
        if not rows or rows[0]["media_type"] != ResourceMediaType.PDF:
            return None
        row = rows[0]
        return OriginalDescriptor(
            ResourceMediaType.PDF, bytes(row["original_bytes"]), bytes(row["content_sha256"]).hex()
        )

    def resource_only_plain_text(self, generation_id: str) -> bool:
        """Check the current searchable source roles before an optional concurrent read."""
        rows = self._execute(resource_sql.ONLY_PLAIN_TEXT, {"generation": generation_id})
        return bool(rows[0]["only_plain_text"])

    def resource_markdown_term_stats(
        self, terms: tuple[str, ...], generation_id: str
    ) -> tuple[int, dict[str, int]]:
        """Count current indexed Markdown sources and body-posting word coverage.

        Raw requested words match exact lexemes or their English stems.
        Multiple passages containing a term count once for their original source.
        """
        rows = self._execute(
            resource_sql.MARKDOWN_TERM_STATS,
            {"terms": list(terms), "generation": generation_id},
        )
        return int(rows[0]["corpus_size"]), {
            row["lexeme"]: int(row["df"]) for row in rows if row["lexeme"] is not None
        }

    def resource_first_passage_anchor(self, query: str, generation_id: str) -> bool:
        """Confirm a literal match in an eligible first passage before speculative ranking."""
        predicate, parameters = _anchor_predicate(query)
        if not predicate or not generation_id:
            return False
        rows = self._execute(
            resource_sql.FIRST_PASSAGE_ANCHOR.format(predicate=predicate),
            {**parameters, "generation": generation_id},
        )
        return bool(rows[0]["matched"])

    def resource_document_rank(self, query: str, generation_id: str, limit: int) -> list[str]:
        """Rank text sources by passage term frequencies and original byte lengths."""
        terms = _resource_query_parameters(query)
        if limit <= 0 or not generation_id or not any(terms.values()):
            return []
        rows = self._execute(
            resource_sql.DOCUMENT_RANK, {**terms, "generation": generation_id, "limit": limit}
        )
        return [row["source_id"] for row in rows]

    def resource_clause_rank(
        self, query: str, generation_id: str, source_ids: Sequence[str], limit: int
    ) -> dict[str, list[str]]:
        """Rank up to limit passages independently in each supplied current text Resource."""
        terms = _resource_query_parameters(query)
        if not source_ids or limit <= 0 or not generation_id or not any(terms.values()):
            return {}
        rows = self._execute(
            resource_sql.CLAUSE_RANK,
            {**terms, "generation": generation_id, "source_ids": list(source_ids), "limit": limit},
        )
        ranked: dict[str, list[str]] = defaultdict(list)
        for row in rows:
            ranked[row["source_id"]].append(row["unit_id"])
        return dict(ranked)

    def resource_source_openings(
        self, unit_ids: Sequence[str], generation_id: str
    ) -> dict[str, tuple[str, str]]:
        """Resolve each eligible unit to its original source ID and first 160 characters."""
        if not unit_ids or not generation_id:
            return {}
        rows = self._execute(
            resource_sql.OPENINGS, {"generation": generation_id, "ids": list(unit_ids)}
        )
        return {row["unit_id"]: (row["source_id"], row["opening"]) for row in rows}

    def resource_neighbors(
        self, unit_ids: Sequence[str], generation_id: str
    ) -> dict[str, list[str]]:
        """Return each current seed and its nearby source passages in original order."""
        if not unit_ids or not generation_id:
            return {}
        rows = self._execute(
            resource_sql.NEIGHBORS,
            {
                "generation": generation_id,
                "ids": list(unit_ids),
                "radius": resource_sql.NEIGHBOR_RADIUS,
            },
        )
        return self._resource_members(rows)

    def resource_context_members(
        self, unit_ids: Sequence[str], generation_id: str
    ) -> tuple[dict[str, list[str]], set[str]]:
        """Return page or neighbor IDs and the passages following omitted whitespace."""
        if not unit_ids or not generation_id:
            return {}, set()
        rows = self._execute(
            resource_sql.CONTEXT_MEMBERS, {"generation": generation_id, "ids": list(unit_ids)}
        )
        last = {}
        for row in rows:
            if evidence := row["inline_id"]:
                last[evidence] = max(last.get(evidence, 0), row["last_ordinal"])
        windows = self._resource_members(rows)
        if not last:
            return windows, set()
        prefixes = self._execute(
            resource_sql.INLINE_TEXT_GAPS,
            {"generation": generation_id, "evidence": list(last), "ordinals": list(last.values())},
        )
        spaces = set()
        for prefix in prefixes:
            spans = published_spans(prefix["original"], prefix["bodies"])
            previous_end = 0
            try:
                for node, (start, end) in zip(prefix["ids"], spans, strict=True):
                    if start > previous_end:
                        spaces.add(node)
                    previous_end = end
            except ValueError:
                # Never combine passages if their source prefix is no longer available.
                for node in prefix["ids"]:
                    windows.pop(node, None)
        return windows, spaces

    @staticmethod
    def _resource_members(rows):
        around: dict[str, list[str]] = defaultdict(list)
        for row in rows:
            around[row["seed_id"]].append(row["unit_id"])
        return dict(around)

    def source_user_passage_ids(
        self,
        source_keys: Sequence[tuple[str, int]],
        vector: Sequence[float],
        limit: int,
        excluded_ids: Sequence[str],
    ) -> list[dict]:
        """Rank current user originals inside query-selected interaction sources."""
        if not source_keys:
            return []
        return self._execute(
            "WITH eligible AS NOT MATERIALIZED ("
            + ELIGIBLE_PASSAGE_UNITS
            + "), source_candidates AS MATERIALIZED ("
            "SELECT u.unit_id,u.embedding FROM search_units u WHERE "
            + owner_scope()
            + "AND u.kind='passage' "
            "AND u.origin='memory' AND u.locator->>'role'='user' "
            "AND u.embedding IS NOT NULL AND (u.source_id,u.source_version) IN ("
            "SELECT * FROM unnest(%(source_ids)s::text[],%(source_versions)s::integer[])) "
            "AND NOT (u.unit_id=ANY(%(excluded_ids)s::text[])) "
            "AND (SELECT true FROM eligible qualified WHERE "
            "(qualified.tenant_id,qualified.user_id,qualified.unit_id)="
            "(u.tenant_id,u.user_id,u.unit_id)) IS TRUE) "
            "SELECT u.unit_id FROM source_candidates u "
            "ORDER BY u.embedding <=> %(vector)s::vector,u.unit_id LIMIT %(limit)s",
            {
                "source_ids": [key[0] for key in source_keys],
                "source_versions": [key[1] for key in source_keys],
                "vector": json.dumps(tuple(vector)),
                "limit": limit,
                "excluded_ids": list(excluded_ids),
            },
            configure_ann=True,
        )

    def related_user_facts(
        self, query: str, generation: str, anchor: dict, candidates: dict[str, dict]
    ) -> set[str]:
        """Check only retrieved facts, with independent name support on both sides."""

        def terms(text):
            return set(query_terms(text, max_terms=None).primary)

        def quote(fact):
            return fact["citations"][0]["span"]["quote"]

        extra = set(_informative_terms(query_terms(query).primary))
        extra.difference_update(terms(anchor["text"]), terms(quote(anchor)))
        if not extra:
            return set()
        facts = {
            node: fact
            for node, fact in candidates.items()
            if extra.intersection(terms(fact["text"]), terms(quote(fact)))
        }
        if not facts:
            return set()
        anchor_id = anchor["unit_id"]
        facts[anchor_id] = anchor
        rows = self._execute(
            "WITH filtered AS MATERIALIZED (SELECT * FROM ("
            + ELIGIBLE_UNITS_CANDIDATE_NO_INSIGHTS
            + ") u WHERE u.kind='fact' AND u.generation_id=%(generation)s "
            "AND u.unit_id=ANY(%(ids)s))"
            + ENTITY_PROJECTIONS_FROM_FILTERED_FACTS
            + " SELECT m.unit_id,m.entity_id,m.name_id,m.observed_mention AS name,"
            "n.quote,n.source_id,n.source_version,n.passage_id FROM memberships m "
            "JOIN name_support n USING(tenant_id,user_id,entity_id,name_id,generation_id) "
            "WHERE m.unit_id=n.memory_id AND n.name_kind='canonical' "
            "AND n.support_kind='canonical' AND m.mention_quote=n.quote "
            "AND m.observed_mention=n.name_text",
            {"generation": generation, "ids": list(facts)},
        )
        names = defaultdict(set)
        for row in rows:
            node = row["unit_id"]
            if node not in facts or not all(
                isinstance(row.get(key), str) and row[key].strip()
                for key in ("name", "quote", "entity_id", "name_id")
            ):
                continue
            fact = facts[node]
            citation = fact["citations"][0]
            if (
                all(
                    row[key] == citation[key]
                    for key in ("source_id", "source_version", "passage_id")
                )
                and whole_source_mention(fact["text"], row["name"])
                and row["name"] in row["quote"]
                and row["quote"] in quote(fact)
            ):
                names[node].add((row["entity_id"], row["name_id"]))
        return {node for node in candidates if names[node] & names[anchor_id]}

    def supported_fact_ids(
        self,
        passage_ids: Sequence[str],
        vector: Sequence[float],
        limit: int,
        excluded_ids: Sequence[str],
    ) -> list[dict]:
        if not passage_ids:
            return []
        return self._execute(
            self._eligible(candidate_facts=True) + ", selected AS MATERIALIZED ("
            "SELECT u.tenant_id,u.user_id,u.unit_id,u.evidence_id,u.passage_id,u.generation_id "
            "FROM filtered u WHERE u.kind='passage' AND u.unit_id=ANY(%(ids)s)), "
            "ranked AS (SELECT selected.unit_id AS passage_id, fact.unit_id, "
            "1-(fact.embedding <=> %(vector)s::vector) AS score, "
            "row_number() OVER (PARTITION BY selected.unit_id "
            "ORDER BY fact.embedding <=> %(vector)s::vector, fact.unit_id) AS rank "
            "FROM selected JOIN support sp ON "
            "(sp.tenant_id,sp.user_id,sp.evidence_id,sp.passage_id)="
            "(selected.tenant_id,selected.user_id,selected.evidence_id,selected.passage_id) "
            "JOIN filtered fact ON "
            "(fact.tenant_id,fact.user_id,fact.memory_id,fact.generation_id)="
            "(sp.tenant_id,sp.user_id,sp.memory_id,selected.generation_id) "
            "WHERE fact.kind='fact' AND sp.span->>'role'='user' "
            "AND fact.unit_id<>ALL(%(excluded)s::text[])) "
            "SELECT passage_id,unit_id,score FROM ranked WHERE rank=1 "
            "ORDER BY array_position(%(ids)s,passage_id) LIMIT %(limit)s",
            {
                "ids": list(passage_ids),
                "vector": json.dumps(tuple(vector)),
                "limit": limit,
                "excluded": list(excluded_ids),
            },
        )

    def earlier_user_references(self, seeds: Sequence[str]) -> list[tuple[str, str, str]]:
        """Resolve single, explicit references to earlier user evidence in the same scope."""
        rows = self._execute(
            self._eligible(candidate_facts=True)
            + """
            , anchors AS MATERIALIZED (
                SELECT unit_id AS seed, generation_id, source_id, mentioned_at,
                       locator->'related_existing_ids'->>0 AS target
                FROM filtered
                WHERE unit_id=ANY(%(seeds)s) AND kind='fact' AND origin='memory'
                  AND locator->>'role'='user'
                  AND locator->'related_existing_ids' =
                      jsonb_build_array(locator->'related_existing_ids'->>0)
            ), refs AS MATERIALIZED (
                SELECT s.seed, f.unit_id, f.tenant_id, f.user_id, f.generation_id,
                       f.source_id, f.source_version, f.memory_id, f.evidence_id
                FROM anchors s JOIN filtered f ON f.unit_id=s.target
                                               AND f.generation_id=s.generation_id
                WHERE f.unit_id=ANY(ARRAY(SELECT target FROM anchors))
                  AND f.kind='fact' AND f.origin='memory' AND f.mentioned_at<s.mentioned_at
                  AND f.locator->>'role'='user' AND f.source_id<>s.source_id
            )
            SELECT f.seed, f.unit_id, p.unit_id AS passage FROM refs f
            JOIN support sp ON (sp.tenant_id,sp.user_id,sp.memory_id,sp.evidence_id) =
                               (f.tenant_id,f.user_id,f.memory_id,f.evidence_id)
            JOIN filtered p ON (p.tenant_id,p.user_id,p.generation_id,p.passage_id,p.evidence_id) =
                               (f.tenant_id,f.user_id,f.generation_id,sp.passage_id,f.evidence_id)
            WHERE sp.support_kind='source'
              AND sp.span->>'role'='user' AND p.kind='passage' AND p.locator->>'role'='user'
              AND p.source_id=f.source_id AND p.source_version=f.source_version
            """,
            {"seeds": list(seeds)},
        )
        return [(row["seed"], row["unit_id"], row["passage"]) for row in rows]

    def referencing_user_facts(
        self, seed: str, *, single_reference: bool = False
    ) -> list[tuple[str, str]]:
        """Find later user claims explicitly referring to one eligible earlier claim."""
        limit = self.config.search.links_per_seed
        rows = self._execute(
            self._eligible(candidate_facts=True)
            + ", "
            + _SHARED_POSTINGS
            + """
            SELECT f.unit_id, p.unit_id AS passage_id,
                   f.locator->'related_existing_ids'=jsonb_build_array(s.unit_id) AS sole_reference
            FROM matched m JOIN filtered f ON f.unit_id=m.unit_id
            JOIN filtered s USING (tenant_id,user_id,generation_id)
            JOIN support sp ON (sp.tenant_id,sp.user_id,sp.memory_id,sp.evidence_id) =
                               (f.tenant_id,f.user_id,f.memory_id,f.evidence_id)
            JOIN filtered p ON (p.tenant_id,p.user_id,p.generation_id,p.passage_id,p.evidence_id) =
                               (f.tenant_id,f.user_id,f.generation_id,sp.passage_id,f.evidence_id)
            WHERE s.unit_id=%(seed)s AND s.kind='fact' AND s.origin='memory'
              AND s.locator->>'role'='user' AND f.kind='fact' AND f.origin='memory'
              AND f.locator->>'role'='user' AND f.source_id<>s.source_id
              AND f.mentioned_at>s.mentioned_at AND sp.support_kind='source'
              AND sp.span->>'role'='user' AND p.kind='passage' AND p.locator->>'role'='user'
              AND p.source_id=f.source_id AND p.source_version=f.source_version
              AND (f.locator->'related_existing_ids') ? s.unit_id
            LIMIT %(overflow)s
            """,
            {"seed": seed, "overflow": limit + 1},
        )
        if len(rows) > limit or (single_reference and any(not r["sole_reference"] for r in rows)):
            return []
        return [(row["unit_id"], row["passage_id"]) for row in rows]

    def later_user_original(self, seed_id: str, passage_id: str) -> str | None:
        """Find a later user original with lexical and semantic support from a sibling fact."""
        rows = self._execute(
            self._eligible(candidate_facts=True)
            + """
            , seed AS MATERIALIZED (
                SELECT f.embedding, f.content_text, sp.span->>'quote' AS quote,
                       p.generation_id, p.source_id, p.mentioned_at
                FROM filtered p
                JOIN support sp USING (tenant_id,user_id,evidence_id,passage_id)
                JOIN filtered f ON (f.tenant_id,f.user_id,f.memory_id,f.generation_id) =
                    (sp.tenant_id,sp.user_id,sp.memory_id,p.generation_id)
                WHERE p.unit_id=%(passage)s AND p.kind='passage' AND p.origin='memory'
                  AND p.locator->>'role'='user' AND sp.span->>'role'='user'
                  AND f.kind='fact' AND f.unit_id=%(seed)s AND f.embedding IS NOT NULL
                  AND strpos(p.content_text,sp.span->>'quote')>0
            ), """
            + _SHARED_POSTINGS
            + """
            SELECT s.content_text AS claim,s.quote,u.unit_id,u.content_text
            FROM matched JOIN filtered u USING (unit_id) CROSS JOIN seed s
            WHERE u.kind='passage' AND u.origin='memory' AND u.locator->>'role'='user'
              AND u.generation_id=s.generation_id AND u.source_id<>s.source_id
              AND u.mentioned_at>s.mentioned_at AND u.embedding IS NOT NULL
              AND 1-(u.embedding <=> s.embedding)>=%(minimum)s
              AND 1-(u.embedding <=> s.embedding)>0
            ORDER BY u.embedding <=> s.embedding,u.unit_id LIMIT %(limit)s
            """,
            {
                "seed": seed_id,
                "passage": passage_id,
                "limit": self.config.search.links_per_seed,
                "minimum": self.config.index.semantic_link_min_similarity,
            },
        )

        matches = set()
        for row in rows:
            if separate_shared_terms(row["quote"], row["claim"], row["content_text"]):
                matches.add(row["unit_id"])
        return matches.pop() if len(matches) == 1 else None

    def fast_graph(
        self,
        seed_ids: Sequence[str],
        vector: Sequence[float],
        *,
        include_entities: bool = True,
        include_causal: bool = False,
    ):
        """Bounded independent identity/causal expansion without semantic discovery."""
        if not seed_ids:
            return (), {}
        # A negative raw-superset check proves the existing nonseed eligibility
        # gate cannot admit any seed. A positive check keeps the full graph proof.
        if not self._execute(
            "SELECT unit_id FROM search_units WHERE tenant_id=%(tenant)s "
            "AND user_id=%(user)s AND kind='fact' "
            "AND unit_id<>ALL(%(seeds)s::text[]) LIMIT 1",
            {
                "tenant": self.authority.tenant_id,
                "user": self.authority.user_id,
                "seeds": list(seed_ids),
            },
        ):
            return (), {}
        return self.ordinary(
            seed_ids,
            vector,
            include_semantic=False,
            include_entities=include_entities,
            include_causal=include_causal,
        )

    def ordinary(
        self,
        seed_ids: Sequence[str],
        vector: Sequence[float],
        *,
        include_semantic: bool = True,
        include_entities: bool = True,
        include_causal: bool = True,
    ):
        if not (include_entities or include_semantic or include_causal):
            return (), {}
        config = self.config.search
        parameters = {
            "seeds": list(seed_ids),
            "vector": json.dumps(tuple(vector)),
            "entities": config.entities_per_seed,
            "per_entity": config.entity_candidates_per_entity,
            "links": config.links_per_seed,
        }
        prefix = _graph_fact_eligibility(
            include_semantic=include_semantic,
            include_entities=include_entities,
            include_causal=include_causal,
        ) + (ENTITY_PROJECTIONS_FROM_SEED_ENTITIES if include_entities else "")
        directions = []
        for source, target in (("source_id", "target_id"), ("target_id", "source_id")):
            directions.append(
                "(SELECT l.source_id,l.target_id,l.weight FROM unit_links l JOIN filtered u ON "
                f"(u.tenant_id,u.user_id,u.unit_id)=(l.tenant_id,l.user_id,l.{target}) "
                f"WHERE (l.tenant_id,l.user_id,l.{source})=(s.tenant_id,s.user_id,s.unit_id) "
                "AND l.kind='semantic' AND u.kind='fact' "
                f"AND u.unit_id<>ALL(%(seeds)s::text[]) ORDER BY l.weight DESC,l.{target} "
                "LIMIT %(links)s)"
            )
        ctes = [_causal_ctes()] if include_causal else []
        if include_entities:
            ctes.append(
                "seed_entities AS MATERIALIZED (SELECT s.unit_id AS seed_id,e.entity_id,e.name_id "
                "FROM seeds s CROSS JOIN LATERAL (SELECT entity_id,name_id "
                "FROM memberships ue WHERE "
                "(ue.tenant_id,ue.user_id,ue.unit_id)=(s.tenant_id,s.user_id,s.unit_id) "
                "ORDER BY entity_id LIMIT %(entities)s) e), "
                "entity_candidates AS MATERIALIZED ("
                "SELECT e.entity_id,c.unit_id,c.name_id,c.distance "
                "FROM (SELECT DISTINCT entity_id FROM seed_entities) e "
                "CROSS JOIN LATERAL (SELECT u.unit_id,ue.name_id,"
                "u.embedding <=> %(vector)s::vector "
                "AS distance FROM filtered u JOIN memberships ue "
                "USING(tenant_id,user_id,unit_id) WHERE u.kind='fact' "
                "AND ue.entity_id=e.entity_id AND u.unit_id<>ALL(%(seeds)s::text[]) "
                "ORDER BY u.embedding <=> %(vector)s::vector,u.unit_id "
                "LIMIT %(per_entity)s) c), "
                "entity_rows AS (SELECT s.seed_id,s.entity_id,s.name_id AS seed_name_id,"
                "c.name_id AS target_name_id,c.unit_id FROM seed_entities s "
                "CROSS JOIN LATERAL (SELECT unit_id,name_id FROM entity_candidates c "
                "WHERE c.entity_id=s.entity_id AND c.unit_id<>s.seed_id "
                "ORDER BY c.distance,c.unit_id LIMIT %(per_entity)s) c)"
            )
        if include_semantic:
            ctes.append(
                "semantic_rows AS (SELECT e.* FROM seeds s CROSS JOIN LATERAL ("
                + " UNION ALL ".join(directions)
                + ") e)"
            )
        branches = []
        if include_entities:
            branches.append(
                "SELECT 'entity' AS source,seed_id,entity_id AS entity_key,unit_id,"
                "NULL::text AS source_id,NULL::text AS target_id,NULL::double precision AS weight,"
                "NULL::text[] AS nodes,NULL::double precision AS path_score,"
                "jsonb_build_object('name_ids',"
                "ARRAY[seed_name_id,target_name_id],'alias_witnesses',COALESCE(w.witnesses,'[]')) "
                "AS entity_evidence FROM entity_rows e LEFT JOIN LATERAL ("
                "SELECT jsonb_agg(jsonb_build_object('support_id',support_id,'name_id',name_id,"
                "'entity_id',entity_id,'quote',quote,'citation',jsonb_build_object("
                "'source_id',source_id,'source_version',source_version,"
                "'span',locator||jsonb_build_object('quote',quote))) "
                "ORDER BY name_id) AS witnesses "
                "FROM (SELECT DISTINCT ON(name_id) * FROM name_support ns "
                "WHERE ns.entity_id=e.entity_id AND ns.name_id=ANY("
                "ARRAY[e.seed_name_id,e.target_name_id]) AND ns.support_kind='alias' "
                "ORDER BY name_id,support_id) ns) w ON true"
            )
        if include_semantic:
            branches.append(
                "SELECT 'semantic' AS source,NULL::text AS seed_id,NULL::text AS entity_key,"
                "NULL::text AS unit_id,"
                "source_id,target_id,weight,NULL::text[] AS nodes,weight AS path_score,"
                "NULL::jsonb AS entity_evidence FROM semantic_rows"
            )
        if include_causal:
            branches.append(
                "SELECT 'causal' AS source,NULL::text AS seed_id,NULL::text AS entity_key,"
                "NULL::text AS unit_id,source_id,target_id,weight,nodes,path_score,"
                "NULL::jsonb AS entity_evidence FROM causal_rows"
            )
        graph = self._execute(
            prefix.rstrip()
            + (", " + ", ".join(ctes) if ctes else "")
            + " "
            + " UNION ALL ".join(branches)
            + " ORDER BY source,source_id,target_id,seed_id,unit_id",
            parameters,
        )
        entities = [row for row in graph if row["source"] == "entity"]
        semantic = [row for row in graph if row["source"] == "semantic"]
        causal = [row for row in graph if row["source"] == "causal"]
        matches = defaultdict(set)
        paths = defaultdict(list)
        for row in entities:
            matches[row["unit_id"]].add(row["entity_key"])
            paths[row["unit_id"]].append(
                {
                    "arm": "graph",
                    "relation": "entity",
                    "nodes": [row["seed_id"], row["unit_id"]],
                    "entity": row["entity_key"],
                    **row["entity_evidence"],
                }
            )
        for row in semantic:
            source, target = row["source_id"], row["target_id"]
            if target in seed_ids:
                source, target = target, source
            paths[target].append(
                {
                    "arm": "graph",
                    "relation": "semantic",
                    "nodes": [source, target],
                    "score": row["path_score"],
                }
            )
        for node, group in _causal_paths(causal).items():
            paths[node].extend(group)
        ranked = ordinary_graph_activation(
            seed_ids,
            entity_matches=matches,
            semantic_edges=tuple(
                GraphEdge(r["source_id"], r["target_id"], r["weight"]) for r in semantic
            ),
            causal_edges=tuple(
                GraphEdge(r["source_id"], r["target_id"], r["weight"]) for r in causal
            ),
        )[: config.relation_candidates]
        return tuple(item.node_id for item in ranked), {
            item.node_id: paths[item.node_id] for item in ranked
        }

    def _basis_date(self, alias: str) -> str:
        basis = self.request.time_basis
        if basis in {"event", "referenced"}:
            return (
                "(SELECT greatest(lower(ut.time_span),%(time_start)s::timestamptz) + "
                "(least(upper(ut.time_span),%(time_end)s::timestamptz) - "
                "greatest(lower(ut.time_span),%(time_start)s::timestamptz))/2 "
                "FROM unit_times ut WHERE "
                "(ut.tenant_id,ut.user_id,ut.unit_id)="
                f"({alias}.tenant_id,{alias}.user_id,{alias}.unit_id) "
                "AND ut.role=%(time_role)s AND ut.time_span && "
                "tstzrange(%(time_start)s,%(time_end)s,'[)') "
                "ORDER BY greatest(lower(ut.time_span),%(time_start)s::timestamptz),"
                "least(upper(ut.time_span),%(time_end)s::timestamptz),ut.annotation_id LIMIT 1)"
            )
        return (
            alias
            + "."
            + {
                "mentioned": "mentioned_at",
                "created": "source_created_at",
                "updated": "source_updated_at",
            }[basis]
        )

    def temporal_matches(self, unit_ids: Sequence[str]) -> tuple[str, ...]:
        """Qualify bounded direct candidates without inventing an Insight event time."""
        rows = self._execute(
            self._eligible(temporal=True)
            + "SELECT unit_id FROM filtered WHERE unit_id=ANY(%(ids)s) "
            "ORDER BY array_position(%(ids)s,unit_id)",
            {"ids": list(unit_ids)},
        )
        return tuple(row["unit_id"] for row in rows)

    def temporal_nodes(self, unit_ids: Sequence[str], vector: Sequence[float]):
        rows = self._execute(
            self._eligible(temporal=True) + "SELECT u.unit_id,LEAST(1.0,GREATEST(-1.0,"
            "1-(u.embedding <=> %(vector)s::vector))) AS cosine,"
            + self._basis_date("u")
            + " AS basis_date FROM filtered u WHERE kind='fact' AND unit_id=ANY(%(ids)s)",
            {"ids": list(unit_ids), "vector": json.dumps(tuple(vector))},
        )
        return tuple(TemporalNode(row["unit_id"], row["cosine"], row["basis_date"]) for row in rows)

    def temporal_candidates(self, vector: Sequence[float], limit: int):
        """Rank eligible facts inside the requested window before the pool cap."""
        if self.request is None or self.request.time_window is None:
            return ()
        prefix = self._eligible(temporal=True, candidate_facts=True)
        if self.request.time_basis in {"event", "referenced"}:
            time_predicate = (
                "EXISTS(SELECT 1 FROM unit_times ut WHERE "
                "(ut.tenant_id,ut.user_id,ut.unit_id)=(u.tenant_id,u.user_id,u.unit_id) "
                "AND ut.role=%(time_role)s AND ut.time_span && "
                "tstzrange(%(time_start)s,%(time_end)s,'[)'))"
            )
        else:
            time_predicate = (
                self._basis_date("u") + " <@ tstzrange(%(time_start)s,%(time_end)s,'[)')"
            )
        distance = ann_distance(self.config)
        rows = self._execute(
            prefix + ", nearest AS MATERIALIZED (SELECT u.*,"
            f"{distance} AS distance FROM search_units u WHERE "
            + owner_scope()
            + "AND u.kind='fact' AND u.embedding IS NOT NULL AND "
            + time_predicate
            + " AND (SELECT true FROM filtered f WHERE "
            "(f.tenant_id,f.user_id,f.unit_id)=(u.tenant_id,u.user_id,u.unit_id)) IS TRUE "
            f"ORDER BY {distance} LIMIT %(limit)s) "
            "SELECT u.unit_id,LEAST(1.0,GREATEST(-1.0,1-u.distance)) AS cosine,"
            + self._basis_date("u")
            + " AS basis_date FROM nearest u WHERE 1-u.distance>=%(floor)s "
            "ORDER BY u.distance,u.unit_id LIMIT %(limit)s",
            {
                "vector": json.dumps(tuple(vector)),
                "floor": self.config.search.temporal_semantic_floor,
                "limit": limit,
            },
            configure_ann=True,
        )
        return tuple(TemporalNode(row["unit_id"], row["cosine"], row["basis_date"]) for row in rows)

    def _temporal_edges(self, source_ids, vector, *, limit=None, edge_ids=None, per_source=False):
        prefix = self._eligible(temporal=True)
        source_match = "=source_seed.unit_id" if per_source else "=ANY(%(sources)s)"
        adjacent = []
        for source, target in (("left_id", "right_id"), ("right_id", "left_id")):
            adjacent.append(
                f"SELECT t.tenant_id,t.user_id,t.{source} AS source_id,t.{target} AS target_id,"
                "t.weight,'temporal' AS relation,t.left_id,t.right_id,"
                "t.left_annotation_id,t.right_annotation_id,"
                "jsonb_build_array('temporal',t.time_basis,t.left_id,t.right_id,"
                "t.left_annotation_id,t.right_annotation_id)::text AS edge_id "
                f"FROM temporal_links t WHERE t.{source}{source_match} "
                "AND t.time_basis=%(basis)s"
            )
        if self.causal_graph_enabled:
            adjacent.append(
                "SELECT l.tenant_id,l.user_id,l.source_id,l.target_id,l.weight,'caused_by',"
                "NULL::text,NULL::text,NULL::text,NULL::text,"
                "jsonb_build_array('caused_by',l.source_id,l.target_id)::text FROM unit_links l "
                f"WHERE l.kind='caused_by' AND l.source_id{source_match}"
            )
        witnesses = "true"
        if self.request.time_basis in {"event", "referenced"}:
            conditions = []
            for side in ("left", "right"):
                conditions.append(
                    "EXISTS(SELECT 1 FROM unit_times witness WHERE "
                    f"(witness.tenant_id,witness.user_id,witness.unit_id,witness.annotation_id)="
                    f"(edge.tenant_id,edge.user_id,edge.{side}_id,edge.{side}_annotation_id) "
                    "AND witness.role=%(time_role)s AND witness.time_span && "
                    "tstzrange(%(time_start)s,%(time_end)s,'[)'))"
                )
            witnesses = "(" + " AND ".join(conditions) + ")"
            if self.causal_graph_enabled:
                witnesses = "(edge.relation='caused_by' OR " + witnesses + ")"

        def eligible_edges(edges):
            return (
                ("SELECT edge.source_id," if per_source else "SELECT ")
                + "target.unit_id,LEAST(1.0,GREATEST(-1.0,"
                "1-(target.embedding <=> %(vector)s::vector))) AS cosine,"
                + self._basis_date("target")
                + " AS basis_date,edge.weight,edge.relation,edge.edge_id "
                f"FROM {edges} JOIN filtered source ON "
                "(source.tenant_id,source.user_id,source.unit_id)="
                "(edge.tenant_id,edge.user_id,edge.source_id) "
                "JOIN filtered target ON "
                "(target.tenant_id,target.user_id,target.unit_id)="
                "(edge.tenant_id,edge.user_id,edge.target_id) "
                "WHERE source.kind='fact' AND target.kind='fact' "
                "AND 1-(target.embedding <=> %(vector)s::vector)>=%(floor)s AND "
                + witnesses
                + (" AND edge.edge_id=ANY(%(edges)s)" if edge_ids is not None else "")
            )

        parameters = {
            "sources": list(source_ids),
            "vector": json.dumps(tuple(vector)),
            "basis": self.request.time_basis.value,
            "floor": self.config.search.temporal_semantic_floor,
        }
        if edge_ids is not None:
            parameters["edges"] = list(edge_ids)
        if per_source:
            # A union's top-k is contained in its eligible branches' top-k.
            # Keep every support/time/cosine predicate before each branch cap.
            branches = [
                "("
                + eligible_edges(
                    f"({edges}) edge(tenant_id,user_id,source_id,target_id,weight,relation,"
                    "left_id,right_id,left_annotation_id,right_annotation_id,edge_id)"
                )
                + " ORDER BY edge.weight DESC,target.unit_id,edge.edge_id LIMIT %(limit)s)"
                for edges in adjacent
            ]
            query = (
                "SELECT * FROM (SELECT candidates.*,row_number() OVER (PARTITION BY source_id "
                "ORDER BY weight DESC,unit_id,edge_id) AS neighbor_rank FROM ("
                + prefix
                + " SELECT limited.* FROM (SELECT DISTINCT unnest(%(sources)s::text[]) "
                "AS unit_id) source_seed CROSS JOIN LATERAL ("
                + " UNION ALL ".join(branches)
                + ") limited"
                + ") candidates) ranked WHERE neighbor_rank<=%(limit)s "
                "ORDER BY source_id,weight DESC,unit_id,edge_id"
            )
            parameters["limit"] = limit
        else:
            query = (
                prefix
                + ", adjacent AS ("
                + " UNION ALL ".join(adjacent)
                + ") "
                + eligible_edges("adjacent edge")
                + " ORDER BY edge.weight DESC,target.unit_id,edge.edge_id"
            )
        if limit is not None and not per_source:
            query += " LIMIT %(limit)s"
            parameters["limit"] = limit
        return self._execute(query, parameters)

    def temporal_neighbors_batch(
        self, source_ids: Sequence[str], vector: Sequence[float], limit: int
    ) -> dict[str, tuple[TemporalEdge, ...]]:
        if not source_ids:
            return {}
        grouped: dict[str, list[TemporalEdge]] = {source_id: [] for source_id in source_ids}
        for row in self._temporal_edges(source_ids, vector, limit=limit, per_source=True):
            grouped[row["source_id"]].append(
                TemporalEdge(
                    TemporalNode(row["unit_id"], row["cosine"], row["basis_date"]),
                    row["weight"],
                    row["relation"],
                    row["edge_id"],
                )
            )
        return {source_id: tuple(edges) for source_id, edges in grouped.items()}

    def temporal_neighbors(self, source_id: str, vector: Sequence[float], limit: int):
        rows = self._temporal_edges((source_id,), vector, limit=limit)
        return tuple(
            TemporalEdge(
                TemporalNode(row["unit_id"], row["cosine"], row["basis_date"]),
                row["weight"],
                row["relation"],
                row["edge_id"],
            )
            for row in rows
        )

    def valid_paths(self, paths: dict[str, list[dict]], vector: Sequence[float]):
        node_ids = sorted(
            {node for group in paths.values() for path in group for node in path["nodes"]}
        )
        fact_only = all(
            path.get("relation") in {"caused_by", "entity"}
            for group in paths.values()
            for path in group
        )
        rows = self._execute(
            (_fact_only_eligible() if fact_only else self._eligible(candidate_facts=True))
            + "SELECT unit_id FROM filtered WHERE unit_id=ANY(%(ids)s)",
            {"ids": node_ids},
        )
        eligible = {row["unit_id"] for row in rows}
        temporal_ids = {
            node
            for group in paths.values()
            for path in group
            if path["arm"] == "temporal"
            for node in path["nodes"]
        }
        temporal_eligible = (
            set(self.temporal_matches(sorted(temporal_ids))) if temporal_ids else set()
        )
        edge_ids = {
            edge for group in paths.values() for path in group for edge in path.get("edge_ids", ())
        }
        valid_edges = set()
        if edge_ids:
            valid_edges = {
                row["edge_id"] for row in self._temporal_edges(node_ids, vector, edge_ids=edge_ids)
            }
        entity_paths = self._entity_path_witnesses(paths)
        return {
            node_id: [
                entity_paths[id(path)] if path.get("relation") == "entity" else path
                for path in group
                if set(path["nodes"]) <= eligible
                and (path["arm"] != "temporal" or set(path["nodes"]) <= temporal_eligible)
                and set(path.get("edge_ids", ())) <= valid_edges
                and (path.get("relation") != "caused_by" or self.causal_graph_enabled)
                and (path.get("relation") != "entity" or id(path) in entity_paths)
            ]
            for node_id, group in paths.items()
        }

    def _entity_path_witnesses(self, paths: dict[str, list[dict]]) -> dict[int, dict]:
        entity_paths = [
            path for group in paths.values() for path in group if path.get("relation") == "entity"
        ]
        if not entity_paths:
            return {}
        parameters = {
            "nodes": sorted({node for path in entity_paths for node in path["nodes"]}),
            "entities": sorted({path["entity"] for path in entity_paths}),
            "names": sorted({name for path in entity_paths for name in path.get("name_ids", ())}),
        }
        members = self._execute(
            "SELECT unit_id,entity_id,name_id FROM ("
            + ELIGIBLE_ENTITY_MEMBERSHIPS
            + ") membership WHERE unit_id=ANY(%(nodes)s) AND entity_id=ANY(%(entities)s)",
            parameters,
        )
        membership_keys = {(row["unit_id"], row["entity_id"], row["name_id"]) for row in members}
        supports = self._execute(
            "SELECT DISTINCT ON(entity_id,name_id) * FROM ("
            + ELIGIBLE_ENTITY_NAME_SUPPORT
            + ") binding WHERE entity_id=ANY(%(entities)s) AND name_id=ANY(%(names)s) "
            "ORDER BY entity_id,name_id,support_id",
            parameters,
        )
        by_name = {(row["entity_id"], row["name_id"]): row for row in supports}
        current = {}
        for path in entity_paths:
            names = path.get("name_ids", ())
            if len(names) != len(path["nodes"]) or not all(
                (node, path["entity"], name) in membership_keys
                for node, name in zip(path["nodes"], names, strict=True)
            ):
                continue
            bindings = [by_name.get((path["entity"], name)) for name in dict.fromkeys(names)]
            if any(binding is None for binding in bindings):
                continue
            witnesses = []
            for binding in bindings:
                if binding["support_kind"] == "alias":
                    witnesses.append(
                        {
                            "support_id": binding["support_id"],
                            "name_id": binding["name_id"],
                            "entity_id": binding["entity_id"],
                            "quote": binding["quote"],
                            "citation": {
                                "source_id": binding["source_id"],
                                "source_version": binding["source_version"],
                                "span": {**binding["locator"], "quote": binding["quote"]},
                            },
                        }
                    )
            current[id(path)] = {**path, "alias_witnesses": witnesses}
        return current
