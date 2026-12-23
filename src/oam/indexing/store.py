"""Fenced publication and compatible stage checkpoints for one accepted source."""

from __future__ import annotations

import hashlib
import json
import math
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import asdict, dataclass, field
from threading import BoundedSemaphore, Lock
from typing import TYPE_CHECKING

import httpx
import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool, PoolTimeout

from oam.auth.credentials import AuthorizedUser
from oam.capacity import CAPACITY_POLL_SECONDS, CapacityUnavailable
from oam.config import InsightSourceBatchConfig, OAMConfig
from oam.db.context import bind_user
from oam.db.pools import worker_content_transaction
from oam.indexing.budget import GenerationBudgetRejection
from oam.indexing.identity import pdf_layout_enabled
from oam.models.embedding_inputs import EmbeddingInputLimitError
from oam.workers.claims import RENEW_LEASE_SQL, ClaimedWork

if TYPE_CHECKING:
    from oam.indexing.extraction import InsightResult

MEMORY_REVISION = 1
_INDEXING_CONNECTION_SLOTS: dict[tuple[str, int], BoundedSemaphore] = {}
_INDEXING_CONNECTION_SLOTS_LOCK = Lock()
OPPORTUNISTIC_POOL_TIMEOUT_SECONDS = 0.05
# Migration 0041 records zero additional usage for a settled claim with no pending call.
_EXPIRED_SOURCE_ZERO_USAGE = {
    "coverage": "complete",
    "input_tokens": 0,
    "output_tokens": 0,
    "total_tokens": 0,
    "reasoning_tokens": 0,
}


class StaleIndexWork(RuntimeError):
    """The claim or accepted source no longer permits publication."""


class StaleResourceSubject(StaleIndexWork):
    """An earlier turn supplied new attribution while this reply was being verified."""


class StaleConsolidationInputs(StaleIndexWork):
    """Consolidation must reload changed inputs before retrying publication."""


class StaleConsolidationPolicy(StaleConsolidationInputs):
    """Consolidation must restart from the current eligible support policy."""


class SourceStageFailures(RuntimeError):
    """Failures remaining after the source coordinator drained its stages."""

    def __init__(self, errors: tuple[BaseException, ...]):
        super().__init__("multiple indexing stages failed; usage coverage is partial")
        self.errors = errors


def stable_id(prefix: str, *parts: object) -> str:
    value = json.dumps(parts, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return prefix + "_" + hashlib.sha256(value.encode()).hexdigest()[:32]


def extraction_group_id(passage_ids: list[str]) -> str:
    return passage_ids[0] if len(passage_ids) == 1 else stable_id("extraction_group", passage_ids)


@dataclass(frozen=True)
class SavedExtraction:
    stage: str
    input_digest: bytes
    members: tuple[str, ...]
    fact_ids: frozenset[str]
    output: dict


def log_insight_indexed(
    store: IndexStore, result: InsightResult, insight_id: str, revision: int, started: float
) -> None:
    print(
        json.dumps(
            {
                "stage": "insight_indexed",
                "operation_id": store.claim.operation_id,
                "generation_id": store.generation_id,
                "insight_id": insight_id,
                "revision": revision,
                "embedding_input": "purpose" if result.retrieval_text is not None else "full_text",
                "support_count": len(result.support_ids),
                "elapsed_ms": round((time.monotonic() - started) * 1000, 2),
            }
        ),
        flush=True,
    )


def input_digest(inputs: object) -> bytes:
    return hashlib.sha256(json.dumps(inputs, sort_keys=True, default=str).encode()).digest()


@dataclass
class IndexStore:
    dsn: str
    config: OAMConfig
    claim: ClaimedWork
    worker_id: str
    generation_id: str
    pool: ConnectionPool | None = None
    _unsettled_model_stages: set[str] = field(default_factory=set, init=False, repr=False)
    _model_stage_lock: Lock = field(default_factory=Lock, init=False, repr=False)
    _model_stage_failures: dict[str, Exception] = field(
        default_factory=dict, init=False, repr=False
    )
    _uncached_model_stages: set[str] = field(default_factory=set, init=False, repr=False)
    _inline_semantic: bool = field(default=False, init=False, repr=False)
    _semantic_handoff: bool = field(default=False, init=False, repr=False)

    def __post_init__(self):
        self.authority = AuthorizedUser(
            "worker",
            self.claim.tenant_id,
            "worker",
            self.claim.user_id,
            frozenset({"memory:read", "memory:append"}),
        )
        self.key = (self.claim.tenant_id, self.claim.user_id)
        with self.transaction() as connection:
            with connection.cursor(row_factory=dict_row) as cursor:
                cursor.execute(
                    "SELECT o.source_id,o.source_version,o.accepted_seq,w.input_digest,"
                    "w.generation_id,s.input_role,s.title,sv.original_bytes,sv.media_type,"
                    "q.policy_epoch,"
                    "o.stage_state,sv.pdf_markdown_method,sv.pdf_markdown_page_count "
                    "FROM work_units w JOIN operations o USING(tenant_id,user_id,operation_id) "
                    "JOIN users q USING(tenant_id,user_id) "
                    "JOIN sources s ON (s.tenant_id,s.user_id,s.source_id)="
                    "(o.tenant_id,o.user_id,o.source_id) "
                    "JOIN source_versions sv ON "
                    "(sv.tenant_id,sv.user_id,sv.source_id,sv.source_version)="
                    "(o.tenant_id,o.user_id,o.source_id,o.source_version) "
                    "WHERE w.tenant_id=%s AND w.user_id=%s AND w.work_unit_id=%s",
                    (*self.key, self.claim.work_unit_id),
                )
                self.source = cursor.fetchone()
            if self.source is None:
                raise StaleIndexWork("index work is unavailable")
            self.generation_id = self.source["generation_id"]
            from oam.db.memory_settings import apply_indexing_snapshot

            self.config = apply_indexing_snapshot(self.config, self.source["stage_state"])
            connection.execute(
                "UPDATE users SET index_generation_id=%s WHERE tenant_id=%s AND user_id=%s "
                "AND index_generation_id IS NULL",
                (self.generation_id, *self.key),
            )
            self.guard(connection)
            connection.execute(
                "UPDATE operations SET status='running',updated_at=clock_timestamp() "
                "WHERE tenant_id=%s AND user_id=%s AND operation_id=%s",
                (*self.key, self.claim.operation_id),
            )

    def resume_source(self):
        """Recover existing interaction publications and their source readiness."""
        with self.transaction() as connection:
            self.guard(connection)
            rows = connection.execute(
                "SELECT p.passage_id,p.locator,p.normalized_text,m.memory_id "
                "FROM passages p JOIN evidence e USING(tenant_id,user_id,evidence_id) "
                "LEFT JOIN support sp USING(tenant_id,user_id,passage_id) "
                "LEFT JOIN memories m ON (m.tenant_id,m.user_id,m.memory_id)="
                "(sp.tenant_id,sp.user_id,sp.memory_id) "
                "AND m.generation_id=p.generation_id "
                "AND m.lifecycle_state='active' AND m.visible_to IS NULL "
                "WHERE p.tenant_id=%s AND p.user_id=%s AND e.source_id=%s "
                "AND e.source_version=%s AND p.generation_id=%s AND p.visible_to IS NULL "
                "AND p.locator->>'support_only' IS NULL "
                "ORDER BY p.passage_id,m.memory_id",
                (
                    *self.key,
                    self.source["source_id"],
                    self.source["source_version"],
                    self.generation_id,
                ),
            ).fetchall()
            if (
                rows
                and connection.execute(
                    "SELECT EXISTS (SELECT 1 FROM search_units u "
                    "JOIN passages p USING(tenant_id,user_id,passage_id) "
                    "JOIN evidence e ON (e.tenant_id,e.user_id,e.evidence_id)="
                    "(p.tenant_id,p.user_id,p.evidence_id) "
                    "WHERE u.tenant_id=%s AND u.user_id=%s AND u.source_id=%s "
                    "AND u.source_version=%s AND u.generation_id=%s AND u.kind='passage' "
                    "AND p.visible_to IS NULL AND e.status='active')",
                    (
                        *self.key,
                        self.source["source_id"],
                        self.source["source_version"],
                        self.generation_id,
                    ),
                ).fetchone()[0]
            ):
                self.readiness(connection, source_searchable=True)
            diagnostic_rows = connection.execute(
                "SELECT stage_key,input_digest,output FROM index_stage_results "
                "WHERE tenant_id=%s AND user_id=%s AND source_id=%s AND source_version=%s "
                "AND generation_id=%s AND starts_with(stage_key,'extract:') "
                "ORDER BY stage_key,created_at,input_digest",
                (
                    *self.key,
                    self.source["source_id"],
                    self.source["source_version"],
                    self.generation_id,
                ),
            ).fetchall()
            saved_ids = {row[3] for row in rows if row[3] is not None}
            links = set()
            if saved_ids and any(
                fact.get("caused_by") or fact.get("updates")
                for _, _, output in diagnostic_rows
                for fact in output.get("facts", ())
            ):
                links = set(
                    connection.execute(
                        "SELECT source_id,target_id,kind FROM unit_links "
                        "WHERE tenant_id=%s AND user_id=%s AND source_id=ANY(%s) "
                        "AND kind IN ('caused_by','updates')",
                        (*self.key, sorted(saved_ids)),
                    ).fetchall()
                )
            removed_passages = self.removed_fact_passages(connection)
            state_row = connection.execute(
                "SELECT COALESCE(o.stage_state->'extraction_diagnostics', "
                "parent.stage_state->'extraction_diagnostics', '[]'::jsonb) "
                "FROM operations o LEFT JOIN operations parent ON "
                "(parent.tenant_id,parent.user_id,parent.operation_id)="
                "(o.tenant_id,o.user_id,o.retry_of_operation_id) "
                "WHERE o.tenant_id=%s AND o.user_id=%s AND o.operation_id=%s",
                (*self.key, self.claim.operation_id),
            ).fetchone()
        passages = {}
        facts = {}
        for passage_id, locator, content, memory_id in rows:
            message_index = locator.get("message_index")
            passage_index = locator.get("passage_index")
            if type(message_index) is not int or type(passage_index) is not int:
                raise StaleIndexWork("published passage has no source position")
            passages.setdefault(message_index, {})[passage_index] = (content, passage_id)
            if memory_id:
                facts.setdefault(passage_id, set()).add(memory_id)
        saved_passages = {passage_id for passage_id, _, _, _ in rows}
        for passage_id in removed_passages:
            if passage_id in saved_passages:
                facts.setdefault(passage_id, set())
        diagnostics = list(state_row[0]) if state_row else []
        unfinished = []
        for stage, digest, output in diagnostic_rows:
            group_id = stage.removeprefix("extract:").split(":recipe=", 1)[0]
            output_facts = output.get("facts", ())
            identifiers = {
                fact["output_index"]: stable_id(
                    "memory", fact.get("passage_id") or group_id, fact["output_index"], fact["text"]
                )
                for fact in output_facts
            }
            output_ids = set(identifiers.values())
            members = output.get("_passage_ids", [group_id] if group_id in saved_passages else [])
            valid_members = (
                members
                and len(set(members)) == len(members)
                and set(members) <= saved_passages
                and group_id == extraction_group_id(members)
                and all((fact.get("passage_id") or group_id) in members for fact in output_facts)
            )
            missing_links = any(
                (identifiers[fact["output_index"]], identifiers[target], kind) not in links
                for fact in output_facts
                if identifiers[fact["output_index"]] in saved_ids
                for kind in ("caused_by", "updates")
                for target in fact.get(kind, ())
                if identifiers.get(target) in saved_ids
            )
            if valid_members and output_ids <= saved_ids and not missing_links:
                for passage_id in members:
                    facts.setdefault(passage_id, set())
            elif (
                valid_members
                and (output_ids - saved_ids or missing_links)
                and not removed_passages.intersection(members)
            ):
                unfinished.append(
                    SavedExtraction(
                        stage, bytes(digest), tuple(members), frozenset(output_ids), output
                    )
                )
            elif not output_ids & saved_ids:
                continue
            for item in (*output.get("diagnostics", ()), *output.get("entity_omissions", ())):
                diagnostic = {"passage_id": group_id, **item}
                if diagnostic not in diagnostics:
                    diagnostics.append(diagnostic)
        return (
            {
                message: [(index, *entries[index]) for index in sorted(entries)]
                for message, entries in passages.items()
            },
            facts,
            diagnostics,
            unfinished,
        )

    def removed_fact_passages(self, connection):
        rows = connection.execute(
            "SELECT DISTINCT passage_id FROM operations o "
            "CROSS JOIN LATERAL jsonb_array_elements_text("
            "COALESCE(o.stage_state->'removed_passage_ids','[]'::jsonb)) AS passage_id "
            "WHERE o.tenant_id=%s AND o.user_id=%s AND o.kind='remove_memory' "
            "UNION SELECT sp.passage_id FROM operations o JOIN support sp ON "
            "(sp.tenant_id,sp.user_id,sp.memory_id)="
            "(o.tenant_id,o.user_id,o.removal_target_id) "
            "WHERE o.tenant_id=%s AND o.user_id=%s AND o.kind='remove_memory'",
            (*self.key, *self.key),
        ).fetchall()
        return {row[0] for row in rows}

    def guard_extraction_replay(self, connection, checkpoint: SavedExtraction) -> None:
        # The caller holds the same user lock as memory removal and source publication.
        exists = connection.execute(
            "SELECT 1 FROM index_stage_results WHERE tenant_id=%s AND user_id=%s "
            "AND source_id=%s AND source_version=%s AND generation_id=%s "
            "AND stage_key=%s AND input_digest=%s",
            (
                *self.key,
                self.source["source_id"],
                self.source["source_version"],
                self.generation_id,
                checkpoint.stage,
                checkpoint.input_digest,
            ),
        ).fetchone()
        if not exists or self.removed_fact_passages(connection).intersection(checkpoint.members):
            raise StaleIndexWork("saved extraction was withdrawn before publication")

    def resource_passages(self):
        """Read published Resource blocks before continuing a partial source."""
        with self.transaction() as connection:
            self.guard(connection)
            rows = connection.execute(
                "SELECT p.locator->>'block',p.normalized_text FROM passages p "
                "JOIN evidence e USING(tenant_id,user_id,evidence_id) "
                "WHERE p.tenant_id=%s AND p.user_id=%s AND e.source_id=%s "
                "AND e.source_version=%s AND p.generation_id=%s AND p.visible_to IS NULL",
                (
                    *self.key,
                    self.source["source_id"],
                    self.source["source_version"],
                    self.generation_id,
                ),
            ).fetchall()
        if any(not locator for locator, _ in rows):
            raise StaleIndexWork("published Resource passage has no locator")
        return dict(rows)

    def resource_embedding_checkpoints(self):
        with self.transaction() as connection:
            self.guard(connection)
            return connection.execute(
                "SELECT stage_key,input_digest,output FROM index_stage_results "
                "WHERE tenant_id=%s AND user_id=%s AND source_id=%s AND source_version=%s "
                "AND generation_id=%s AND starts_with(stage_key,'passage:resource_') "
                "ORDER BY strpos(stage_key,':recipe=')>0,created_at,stage_key,input_digest",
                (
                    *self.key,
                    self.source["source_id"],
                    self.source["source_version"],
                    self.generation_id,
                ),
            ).fetchall()

    @contextmanager
    def transaction(self, *, nonblocking_read=False, deadline=None):
        if nonblocking_read and self.pool is None:
            yield None
            return
        timeout = self.config.model.attempt_timeout_seconds
        deadline = (
            min(deadline, time.monotonic() + timeout)
            if deadline is not None
            else time.monotonic() + timeout
        )
        limit = self.config.database.indexing_concurrency
        with _INDEXING_CONNECTION_SLOTS_LOCK:
            slots = _INDEXING_CONNECTION_SLOTS.setdefault(
                (self.dsn, limit), BoundedSemaphore(limit)
            )
        acquired = (
            slots.acquire(blocking=False) if nonblocking_read else slots.acquire(timeout=timeout)
        )
        if not acquired:
            if nonblocking_read:
                yield None
                return
            raise CapacityUnavailable("indexing database connection wait expired")
        with ExitStack() as stack:
            stack.callback(slots.release)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise CapacityUnavailable("indexing database admission wait expired")
            if self.pool is None:
                connection_context = psycopg.connect(
                    self.dsn, connect_timeout=max(1, math.ceil(remaining))
                )
            else:
                connection_context = worker_content_transaction(
                    self.pool,
                    timeout=min(
                        remaining,
                        self.config.database.pool_acquire_timeout_seconds,
                        OPPORTUNISTIC_POOL_TIMEOUT_SECONDS if nonblocking_read else timeout,
                    ),
                )
            try:
                connection = stack.enter_context(connection_context)
            except PoolTimeout:
                if not nonblocking_read:
                    raise
                stack.close()
                yield None
                return
            if nonblocking_read:
                connection.execute("SET TRANSACTION READ ONLY")
            original_timeout = connection.execute("SHOW statement_timeout").fetchone()[0]
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise CapacityUnavailable("indexing database admission wait expired")
                connection.execute(
                    "SELECT set_config('statement_timeout',%s,true)",
                    (str(max(1, int(remaining * 1000))),),
                )
                try:
                    slot = connection.execute(
                        "SELECT oam_indexing_db_admit(%s)", (limit,)
                    ).fetchone()[0]
                except psycopg.errors.QueryCanceled as error:
                    raise CapacityUnavailable("indexing database admission wait expired") from error
                if time.monotonic() >= deadline:
                    raise CapacityUnavailable("indexing database admission wait expired")
                if slot is not None:
                    break
                if nonblocking_read:
                    stack.close()
                    yield None
                    return
                time.sleep(min(CAPACITY_POLL_SECONDS, max(0, deadline - time.monotonic())))
            connection.execute(
                "SELECT set_config('statement_timeout',%s,true)", (original_timeout,)
            )
            bind_user(connection.cursor(), self.authority)
            yield connection
            if not nonblocking_read:
                connection.execute(
                    "UPDATE users SET projection_epoch=projection_epoch+1 "
                    "WHERE tenant_id=%s AND user_id=%s",
                    self.key,
                )

    @contextmanager
    def read_only_connection(self):
        """Checkout a content connection for a read-only semantic-link batch."""
        timeout = self.config.database.pool_acquire_timeout_seconds
        if self.pool is None:
            with psycopg.connect(
                self.dsn, connect_timeout=max(1, math.ceil(timeout))
            ) as connection:
                yield connection
        else:
            with worker_content_transaction(self.pool, timeout=timeout) as connection:
                yield connection

    def guard(self, connection, *, allow_policy_change=False, require_active_generation=False):
        if self.claim.stage == "index_semantic_links":
            connection.execute("SET LOCAL jit = off")
        user = connection.execute(
            "SELECT state,policy_epoch,index_generation_id FROM users "
            "WHERE tenant_id=%s AND user_id=%s FOR UPDATE",
            self.key,
        ).fetchone()
        row = connection.execute(
            "SELECT w.owner_id,w.fence,w.status,w.lease_expires_at>clock_timestamp(),"
            "o.cancellation_revision,o.status,s.status,s.active_version,sv.status,"
            "w.generation_id,o.source_id,o.source_version,w.operation_id,w.input_digest "
            "FROM work_units w JOIN operations o USING(tenant_id,user_id,operation_id) "
            "JOIN sources s ON (s.tenant_id,s.user_id,s.source_id)="
            "(o.tenant_id,o.user_id,o.source_id) "
            "JOIN source_versions sv ON (sv.tenant_id,sv.user_id,sv.source_id,sv.source_version)="
            "(o.tenant_id,o.user_id,o.source_id,o.source_version) "
            "WHERE w.tenant_id=%s AND w.user_id=%s AND w.work_unit_id=%s FOR UPDATE OF w,o",
            (*self.key, self.claim.work_unit_id),
        ).fetchone()
        candidate_eligible = False
        if row is not None and row[6:9] != ("active", self.source["source_version"], "active"):
            candidate_eligible = (
                connection.execute(
                    "SELECT 1 FROM resource_candidates c JOIN sources s "
                    "USING(tenant_id,user_id,source_id) "
                    "WHERE c.tenant_id=%s AND c.user_id=%s AND c.operation_id=%s "
                    "AND c.source_id=%s AND c.source_version=%s AND s.status='active' "
                    "AND s.active_version IS NOT DISTINCT FROM c.predecessor_version "
                    "AND NOT EXISTS (SELECT 1 FROM resource_collection_members m "
                    "JOIN operations parent "
                    "ON (parent.tenant_id,parent.user_id,parent.operation_id)="
                    "(m.tenant_id,m.user_id,m.operation_id) JOIN sources parent_source "
                    "ON (parent_source.tenant_id,parent_source.user_id,parent_source.source_id)="
                    "(parent.tenant_id,parent.user_id,parent.source_id) "
                    "WHERE (m.tenant_id,m.user_id,m.child_operation_id)="
                    "(c.tenant_id,c.user_id,c.operation_id) AND (parent.cancellation_revision<>0 "
                    "OR parent.status NOT IN ('accepted','running') "
                    "OR parent_source.status<>'active' "
                    "OR parent_source.active_version IS DISTINCT FROM parent.source_version)) "
                    "AND EXISTS (SELECT 1 FROM source_versions v WHERE "
                    "(v.tenant_id,v.user_id,v.source_id,v.source_version)="
                    "(c.tenant_id,c.user_id,c.source_id,c.source_version) AND v.status='active')",
                    (
                        *self.key,
                        self.claim.operation_id,
                        self.source["source_id"],
                        self.source["source_version"],
                    ),
                ).fetchone()
                is not None
            )
        if (
            user is None
            or user[0] != "active"
            or row is None
            or row[:5] != (self.worker_id, self.claim.fence, "running", True, 0)
            or row[5] not in {"accepted", "running"}
            or (
                row[6:9] != ("active", self.source["source_version"], "active")
                and not candidate_eligible
            )
            or row[9:13]
            != (
                self.generation_id,
                self.source["source_id"],
                self.source["source_version"],
                self.claim.operation_id,
            )
            or bytes(row[13]) != bytes(self.source["input_digest"])
        ):
            raise StaleIndexWork("claim, policy, or source is no longer eligible")
        if require_active_generation and user[2] != self.generation_id:
            raise StaleIndexWork("Resource page index generation is no longer current")
        if (
            not allow_policy_change
            and self.claim.stage == "consolidate"
            and user[1] != self.source["policy_epoch"]
        ):
            raise StaleConsolidationPolicy("consolidation policy changed")

    def publish_resource_page_embeddings(self, evidence_id, page, vectors, *, layout_blocks=None):
        layout_blocks = layout_blocks or {}
        with self.transaction() as connection:
            self.guard(connection, require_active_generation=True)
            with connection.cursor() as cursor:
                cursor.executemany(
                    "INSERT INTO resource_page_embeddings(tenant_id,user_id,evidence_id,"
                    "generation_id,page,kind,ordinal,embedding,layout) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s::vector,%s) "
                    "ON CONFLICT (tenant_id,user_id,evidence_id,generation_id,page,kind,ordinal) "
                    "DO UPDATE SET embedding=EXCLUDED.embedding,layout=EXCLUDED.layout",
                    [
                        (
                            *self.key,
                            evidence_id,
                            self.generation_id,
                            page,
                            kind,
                            ordinal,
                            json.dumps(vector),
                            Jsonb(asdict(layout_blocks[ordinal]))
                            if kind == "unit" and ordinal in layout_blocks
                            else None,
                        )
                        for kind, ordinal, vector in vectors
                    ],
                )
                snapshot = self.source["stage_state"].get("indexing_settings", {})
                if page and pdf_layout_enabled(
                    self.generation_id, opted_in=snapshot.get("pdf_layout_text_grouping") is True
                ):
                    # A transient layout fallback can change unit count on source retry.
                    cursor.execute(
                        "DELETE FROM resource_page_embeddings WHERE "
                        "(tenant_id,user_id,evidence_id,generation_id,page)=(%s,%s,%s,%s,%s) "
                        "AND kind='unit' AND ordinal>=%s",
                        (
                            *self.key,
                            evidence_id,
                            self.generation_id,
                            page,
                            sum(kind == "unit" for kind, _, _ in vectors),
                        ),
                    )

    @property
    def model_lease_seconds(self):
        return max(
            self.config.lease.seconds,
            self.config.model.attempt_timeout_seconds + self.config.lease.heartbeat_seconds,
        )

    def check_retry_claim(self):
        """Recheck cancellation and renew the fenced lease before a split child call."""
        with self.transaction() as connection:
            self.guard(connection)
            connection.execute(
                RENEW_LEASE_SQL,
                (
                    self.model_lease_seconds,
                    *self.key,
                    self.claim.work_unit_id,
                    self.worker_id,
                    self.claim.fence,
                ),
            )

    def mark_inline_semantic(self) -> None:
        """Mark the current source claim as being in its durable semantic phase."""
        self._inline_semantic = True

    @contextmanager
    def model_pipeline(self):
        """Keep one attempt unresolved until all overlapping model stages drain."""
        self._pipeline_owns_attempt = True
        try:
            yield
            with self.transaction() as connection:
                self.guard(connection)
                connection.execute(
                    "UPDATE attempts SET disposition='claimed',request_ref=NULL,response_ref=NULL "
                    "WHERE tenant_id=%s AND user_id=%s AND work_unit_id=%s AND attempt_id=%s",
                    (*self.key, self.claim.work_unit_id, self.claim.attempt_id),
                )
        except EmbeddingInputLimitError:
            # The owning worker drains overlapping futures before leaving this scope.
            # Keep any genuinely unsettled sibling; the rejected request sent no HTTP.
            with self._model_stage_lock:
                self._pipeline_owns_attempt = False
                with self.transaction() as connection:
                    self.guard(connection)
                    self._record_model_stage_state(connection, "embedding_input_rejected")
            raise
        finally:
            self._pipeline_owns_attempt = False

    def checkpoint(
        self, stage: str, inputs: object, produce, *, replay: SavedExtraction | None = None
    ):
        digest = input_digest(inputs)
        stage_ref = stage + ":" + digest.hex()
        identity = (
            *self.key,
            self.source["source_id"],
            self.source["source_version"],
            self.generation_id,
            stage,
            digest,
        )
        with self._model_stage_lock:
            with self.transaction() as connection:
                self.guard(connection)
                if replay is not None:
                    self.guard_extraction_replay(connection, replay)
                existing = connection.execute(
                    "SELECT output FROM index_stage_results WHERE tenant_id=%s AND user_id=%s "
                    "AND source_id=%s AND source_version=%s AND generation_id=%s "
                    "AND (stage_key=%s OR starts_with(stage_key,%s||':recipe=')) "
                    "AND input_digest=%s ORDER BY (stage_key=%s) DESC,stage_key LIMIT 1",
                    (*identity[:6], identity[5], identity[6], identity[5]),
                ).fetchone()
                if existing:
                    return existing[0]
                connection.execute(
                    RENEW_LEASE_SQL,
                    (
                        self.model_lease_seconds,
                        *self.key,
                        self.claim.work_unit_id,
                        self.worker_id,
                        self.claim.fence,
                    ),
                )
                self._record_model_stage_state(connection, stage_ref, dispatched=(stage_ref,))
            self._unsettled_model_stages.add(stage_ref)
        try:
            output = produce()
        except (EmbeddingInputLimitError, GenerationBudgetRejection) as error:
            if isinstance(error, GenerationBudgetRejection) and error.has_prior_generation_usage:
                self._model_stage_failures[stage_ref] = error
            else:
                self._settle_local_rejection(stage_ref)
            raise
        except Exception as error:
            self._model_stage_failures = {
                **getattr(self, "_model_stage_failures", {}),
                stage_ref: error,
            }
            raise
        if hasattr(output, "model_dump"):
            output = output.model_dump(mode="json")
        return self._save_model_checkpoint(identity, output, stage_ref, replay=replay)

    def _save_model_checkpoint(self, identity, output, stage_ref, *, replay=None):
        policy_error = None
        try:
            with self._model_stage_lock:
                with self.transaction() as connection:
                    try:
                        self.guard(connection)
                    except StaleConsolidationPolicy as error:
                        self.guard(connection, allow_policy_change=True)
                        policy_error = error
                    if replay is not None:
                        self.guard_extraction_replay(connection, replay)
                    connection.execute(
                        "INSERT INTO index_stage_results(tenant_id,user_id,source_id,"
                        "source_version,"
                        "generation_id,stage_key,input_digest,output,usage,"
                        "work_unit_id,attempt_id) "
                        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                        (
                            *identity,
                            Jsonb(output),
                            Jsonb(output.get("usage", {})),
                            self.claim.work_unit_id,
                            self.claim.attempt_id,
                        ),
                    )
                    self._record_model_stage_state(connection, stage_ref, completed=(stage_ref,))
                self._unsettled_model_stages.remove(stage_ref)
        except Exception as error:
            self._uncached_model_stages = getattr(self, "_uncached_model_stages", set()) | {
                stage_ref
            }
            print(
                json.dumps(
                    {
                        "stage": "model_checkpoint_unsaved",
                        "operation_id": self.claim.operation_id,
                        "request_ref": stage_ref,
                        "outcome": "completed",
                        "usage": output.get("usage", {}),
                        "error": type(error).__name__,
                    }
                ),
                flush=True,
            )
            raise
        if policy_error is not None:
            raise policy_error
        return output

    def checkpoints(self, stages):
        """Run independent model stages together and persist each completed result."""
        if len(stages) == 1:
            stage, inputs, produce = stages[0]
            return [self.checkpoint(stage, inputs, produce)]
        if not stages:
            return []
        outputs = [None] * len(stages)
        pending = []
        with self._model_stage_lock:
            with self.transaction() as connection:
                self.guard(connection)
                for index, (stage, inputs, produce) in enumerate(stages):
                    digest = input_digest(inputs)
                    identity = (
                        *self.key,
                        self.source["source_id"],
                        self.source["source_version"],
                        self.generation_id,
                        stage,
                        digest,
                    )
                    existing = connection.execute(
                        "SELECT output FROM index_stage_results WHERE tenant_id=%s AND user_id=%s "
                        "AND source_id=%s AND source_version=%s AND generation_id=%s "
                        "AND (stage_key=%s OR starts_with(stage_key,%s||':recipe=')) "
                        "AND input_digest=%s ORDER BY (stage_key=%s) DESC,stage_key LIMIT 1",
                        (*identity[:6], identity[5], identity[6], identity[5]),
                    ).fetchone()
                    if existing:
                        outputs[index] = existing[0]
                    else:
                        pending.append((index, stage + ":" + digest.hex(), identity, produce))
                if pending:
                    connection.execute(
                        RENEW_LEASE_SQL,
                        (
                            self.model_lease_seconds,
                            *self.key,
                            self.claim.work_unit_id,
                            self.worker_id,
                            self.claim.fence,
                        ),
                    )
                    self._record_model_stage_state(
                        connection,
                        pending[0][1],
                        dispatched=tuple(stage for _, stage, _, _ in pending),
                    )
            self._unsettled_model_stages.update(stage for _, stage, _, _ in pending)
        if not pending:
            return outputs
        failures = []
        with ThreadPoolExecutor(max_workers=len(pending)) as executor:
            futures = {
                executor.submit(produce): (index, stage, identity)
                for index, stage, identity, produce in pending
            }
            for future in as_completed(futures):
                index, stage, identity = futures[future]
                try:
                    output = future.result()
                except Exception as error:
                    if isinstance(error, EmbeddingInputLimitError) or (
                        isinstance(error, GenerationBudgetRejection)
                        and not error.has_prior_generation_usage
                    ):
                        self._settle_local_rejection(stage)
                    else:
                        self._model_stage_failures[stage] = error
                    failures.append((stage, error))
                    outputs[index] = error
                    continue
                if hasattr(output, "model_dump"):
                    output = output.model_dump(mode="json")
                try:
                    outputs[index] = self._save_model_checkpoint(identity, output, stage)
                except Exception as error:
                    # Every sibling is drained even when a completed response cannot be saved.
                    outputs[index] = error
                    failures.append((stage, error))
        if any(isinstance(value, StaleIndexWork) for value in outputs):
            return outputs
        with self._model_stage_lock, self.transaction() as connection:
            self.guard(connection)
            self._record_model_stage_state(
                connection, failures[0][0] if failures else pending[-1][1]
            )
        return outputs

    def _settle_local_rejection(self, stage: str) -> None:
        """A local guard sent no request; unrelated outstanding calls stay unresolved."""
        with self._model_stage_lock:
            with self.transaction() as connection:
                self.guard(connection)
                self._record_model_stage_state(connection, stage, completed=(stage,))
            self._unsettled_model_stages.discard(stage)

    def _record_model_stage_state(self, connection, stage_ref, *, dispatched=(), completed=()):
        # Local stage state changes after guarded commits under the stage lock.
        # Remote calls run outside both locks; failed calls remain unsettled.
        pending = (self._unsettled_model_stages | set(dispatched)) - set(completed)
        unresolved = bool(pending) or getattr(self, "_pipeline_owns_attempt", False)
        connection.execute(
            "UPDATE attempts SET disposition=%s,request_ref=%s,response_ref=%s "
            "WHERE tenant_id=%s AND user_id=%s AND work_unit_id=%s AND attempt_id=%s",
            (
                "unknown_external_outcome" if unresolved else "claimed",
                min(pending) if pending else stage_ref,
                None if unresolved else stage_ref,
                *self.key,
                self.claim.work_unit_id,
                self.claim.attempt_id,
            ),
        )

    def l2_seed_policy(self, connection) -> str:
        """Pin batching before dispatch; existing paid work keeps its original grouping."""
        row = connection.execute(
            "SELECT stage_state FROM operations WHERE tenant_id=%s AND user_id=%s "
            "AND operation_id=%s FOR UPDATE",
            (*self.key, self.claim.operation_id),
        ).fetchone()
        state = row[0] or {}
        policy = state.get("l2_seed_policy")
        if policy is not None:
            if policy not in {"related", "source"}:
                raise StaleConsolidationInputs("Unrecognized pinned Insight seed policy")
            return policy
        policy = self.config.index.insight_seed_policy
        if policy == "source":
            cached = connection.execute(
                "SELECT EXISTS(SELECT 1 FROM index_stage_results WHERE tenant_id=%s "
                "AND user_id=%s AND source_id=%s AND source_version=%s AND generation_id=%s "
                "AND starts_with(stage_key,'insight'))",
                (
                    *self.key,
                    self.source["source_id"],
                    self.source["source_version"],
                    self.generation_id,
                ),
            ).fetchone()[0]
            if state.get("l2_examined_ids") or cached:
                policy = "related"
        connection.execute(
            "UPDATE operations SET stage_state=stage_state||%s::jsonb,updated_at=clock_timestamp() "
            "WHERE tenant_id=%s AND user_id=%s AND operation_id=%s",
            (Jsonb({"l2_seed_policy": policy}), *self.key, self.claim.operation_id),
        )
        return policy

    def l2_source_config(self, connection) -> OAMConfig:
        """Pin source-batch limits before dispatch, retaining legacy completed work."""
        row = connection.execute(
            "SELECT stage_state FROM operations WHERE tenant_id=%s AND user_id=%s "
            "AND operation_id=%s FOR UPDATE",
            (*self.key, self.claim.operation_id),
        ).fetchone()
        state = row[0] or {}
        if "l2_source_batch" in state:
            value = state["l2_source_batch"]
            batch = None if value is None else InsightSourceBatchConfig.model_validate(value)
        else:
            cached = connection.execute(
                "SELECT EXISTS(SELECT 1 FROM index_stage_results WHERE tenant_id=%s "
                "AND user_id=%s AND source_id=%s AND source_version=%s AND generation_id=%s "
                "AND starts_with(stage_key,'insight'))",
                (
                    *self.key,
                    self.source["source_id"],
                    self.source["source_version"],
                    self.generation_id,
                ),
            ).fetchone()[0]
            batch = (
                None
                if state.get("l2_examined_ids") or cached
                else self.config.index.insight_source_batch
            )
            connection.execute(
                "UPDATE operations SET stage_state=stage_state||%s::jsonb,"
                "updated_at=clock_timestamp() WHERE tenant_id=%s AND user_id=%s "
                "AND operation_id=%s",
                (
                    Jsonb({"l2_source_batch": None if batch is None else batch.model_dump()}),
                    *self.key,
                    self.claim.operation_id,
                ),
            )
        selected = self.config.model_copy(
            update={"index": self.config.index.model_copy(update={"insight_source_batch": batch})}
        )
        return selected.for_insight_source_batch()

    def l2_progress(self, connection) -> tuple[set[str], str]:
        row = connection.execute(
            "SELECT stage_state FROM operations WHERE tenant_id=%s AND user_id=%s "
            "AND operation_id=%s",
            (*self.key, self.claim.operation_id),
        ).fetchone()
        state = row[0] if row and row[0] else {}
        state = state if isinstance(state, dict) else {}
        values = state.get("l2_examined_ids", [])
        return (
            {value for value in values if isinstance(value, str)},
            state.get("last_insight_outcome", "no_insight"),
        )

    def mark_l2_group(self, connection, unit_ids, outcome: str) -> None:
        row = connection.execute(
            "SELECT stage_state FROM operations WHERE tenant_id=%s AND user_id=%s "
            "AND operation_id=%s FOR UPDATE",
            (*self.key, self.claim.operation_id),
        ).fetchone()
        state = dict(row[0] or {}) if row else {}
        existing = state.get("l2_examined_ids", [])
        state["l2_examined_ids"] = sorted(
            {value for value in existing if isinstance(value, str)} | set(unit_ids)
        )
        state["last_insight_outcome"] = (
            "insight" if state.get("last_insight_outcome") == "insight" else outcome
        )
        connection.execute(
            "UPDATE operations SET stage_state=%s,updated_at=clock_timestamp() "
            "WHERE tenant_id=%s AND user_id=%s AND operation_id=%s",
            (Jsonb(state), *self.key, self.claim.operation_id),
        )

    def readiness(self, connection, **stages):
        connection.execute(
            "UPDATE operations SET stage_state=stage_state||%s::jsonb,updated_at=clock_timestamp() "
            "WHERE tenant_id=%s AND user_id=%s AND operation_id=%s",
            (Jsonb(stages), *self.key, self.claim.operation_id),
        )

    def mark_deferred_failure_stage(self, stage: str) -> None:
        """Restore an unresolved model call after other passages are published."""
        with self.transaction() as connection:
            self.guard(connection)
            connection.execute(
                "UPDATE attempts SET disposition='unknown_external_outcome',request_ref=%s,"
                "response_ref=NULL,usage=NULL WHERE tenant_id=%s AND user_id=%s "
                "AND work_unit_id=%s AND attempt_id=%s",
                (stage, *self.key, self.claim.work_unit_id, self.claim.attempt_id),
            )

    def resource_metadata(self):
        """Read the accepted upload envelope, not derived document passages."""
        from oam.resources.originals import AcceptedEvidenceResource

        with self.transaction() as connection:
            self.guard(connection)
            rows = connection.execute(
                "SELECT e.content_text FROM evidence e WHERE e.tenant_id=%s AND e.user_id=%s "
                "AND e.source_id=%s AND e.source_version=%s AND e.status='active' "
                "AND e.content_text IS NOT NULL AND NOT EXISTS(SELECT 1 FROM passages p "
                "WHERE (p.tenant_id,p.user_id,p.evidence_id)="
                "(e.tenant_id,e.user_id,e.evidence_id))",
                (*self.key, self.source["source_id"], self.source["source_version"]),
            ).fetchall()
        if len(rows) != 1:
            raise ValueError("resource requires one accepted metadata envelope")
        return AcceptedEvidenceResource.model_validate_json(rows[0][0])

    def insert_annotation(
        self, connection, unit_id, annotation, *, origin, ordinal, reference_timezone=None
    ):
        detail = {**annotation.model_dump(mode="json"), "origin": origin}
        bounds = "[]" if annotation.start == annotation.end else "[)"
        if reference_timezone is not None:
            detail.setdefault("reference_timezone", reference_timezone)
        identifier = (
            stable_id("time", unit_id, "caller", ordinal)
            if origin == "caller"
            else stable_id("time", unit_id, ordinal)
        )
        connection.execute(
            "INSERT INTO unit_times(tenant_id,user_id,annotation_id,unit_id,role,"
            "time_span,detail) "
            "VALUES (%s,%s,%s,%s,%s,tstzrange(%s,%s,%s),%s) ON CONFLICT DO NOTHING",
            (
                *self.key,
                identifier,
                unit_id,
                annotation.role,
                annotation.start,
                annotation.end,
                bounds,
                Jsonb(detail),
            ),
        )

    def finish(
        self,
        *,
        schedule_consolidation: bool = False,
        inline_semantic: bool = False,
        enqueue_semantic: bool = False,
        connection=None,
    ):
        self._semantic_handoff = enqueue_semantic
        with self.transaction() if connection is None else nullcontext(connection) as connection:
            semantic_completion = self.claim.stage == "index_semantic_links" or inline_semantic
            if semantic_completion:
                timeout = min(self.config.lease.seconds, self.config.model.attempt_timeout_seconds)
                connection.execute(
                    "SELECT set_config('statement_timeout',%s,true)", (str(int(timeout * 1000)),)
                )
            self.guard(connection)
            if enqueue_semantic:
                manifest = self.semantic_seed_manifest(connection)
                work_id = stable_id("work_semantic_links", self.claim.operation_id)
                digest = input_digest(manifest)
                existing = connection.execute(
                    "SELECT input_digest,generation_id,dependency_ids FROM work_units "
                    "WHERE tenant_id=%s AND user_id=%s AND work_unit_id=%s",
                    (*self.key, work_id),
                ).fetchone()
                if existing and (
                    bytes(existing[0]) != digest
                    or existing[1] != self.generation_id
                    or existing[2] != [self.claim.work_unit_id]
                ):
                    raise StaleIndexWork("queued semantic work identity is incompatible")
                connection.execute(
                    "INSERT INTO work_units(tenant_id,user_id,work_unit_id,operation_id,stage,"
                    "input_digest,generation_id,dependency_ids,status,attempts_remaining) "
                    "VALUES (%s,%s,%s,%s,'index_semantic_links',%s,%s,%s,'queued',%s) "
                    "ON CONFLICT DO NOTHING",
                    (
                        *self.key,
                        work_id,
                        self.claim.operation_id,
                        digest,
                        self.generation_id,
                        [self.claim.work_unit_id],
                        self.config.retry.max_attempts,
                    ),
                )
            if self.claim.stage != "index_semantic_links" or inline_semantic:
                self.summarize_usage(connection)
            if semantic_completion:
                state = connection.execute(
                    "SELECT stage_state FROM operations WHERE tenant_id=%s AND user_id=%s "
                    "AND operation_id=%s",
                    (*self.key, self.claim.operation_id),
                ).fetchone()[0]
                schedule_consolidation = schedule_consolidation and not state.get(
                    "consolidation_operation_id"
                )
                manifest = self.semantic_seed_manifest(connection)
                count = connection.execute(
                    "SELECT count(*) FROM unit_links WHERE tenant_id=%s AND user_id=%s "
                    "AND kind='semantic' AND source_id=ANY(%s)",
                    (*self.key, manifest["seed_ids"]),
                ).fetchone()[0]
                self.readiness(
                    connection,
                    links_ready=True,
                    semantic_links_status="succeeded",
                    link_coverage={
                        **state.get("link_coverage", {}),
                        "semantic_links": count,
                        "coverage": "complete",
                    },
                )
            if schedule_consolidation:
                from oam.indexing.scheduling import enqueue_consolidation

                enqueue_consolidation(
                    connection,
                    self.config,
                    key=self.key,
                    source_operation_id=self.claim.operation_id,
                    source=self.source,
                    generation_id=self.generation_id,
                )
            if semantic_completion:
                self.guard(connection)
            if self.claim.stage == "index_source" and self.source.get("stage_state", {}).get(
                "resource_candidate"
            ):
                from oam.db.sources import activate_resource_candidate

                activate_resource_candidate(connection, *self.key, self.claim.operation_id)
            connection.execute(
                "UPDATE work_units SET status='succeeded',updated_at=clock_timestamp() "
                "WHERE tenant_id=%s AND user_id=%s AND work_unit_id=%s",
                (*self.key, self.claim.work_unit_id),
            )
            connection.execute(
                "UPDATE attempts SET disposition='succeeded',finished_at=clock_timestamp() "
                "WHERE tenant_id=%s AND user_id=%s AND work_unit_id=%s AND attempt_id=%s",
                (*self.key, self.claim.work_unit_id, self.claim.attempt_id),
            )
            connection.execute(
                "UPDATE operations SET status=%s,updated_at=clock_timestamp(), "
                "stage_state=stage_state-'error'-'error_detail'-'model_failure' "
                "WHERE tenant_id=%s AND user_id=%s AND operation_id=%s",
                (
                    "running" if enqueue_semantic else "succeeded",
                    *self.key,
                    self.claim.operation_id,
                ),
            )
            if self.claim.stage == "consolidate":
                connection.execute(
                    "UPDATE operations SET stage_state=stage_state||%s::jsonb,"
                    "updated_at=clock_timestamp() WHERE tenant_id=%s AND user_id=%s "
                    "AND stage_state->>'consolidation_operation_id'=%s "
                    "AND operation_id=(SELECT stage_state->>'source_operation_id' "
                    "FROM operations WHERE tenant_id=%s AND user_id=%s AND operation_id=%s)",
                    (
                        Jsonb(
                            {
                                "insights_ready": True,
                                "consolidation_status": "succeeded",
                            }
                        ),
                        *self.key,
                        self.claim.operation_id,
                        *self.key,
                        self.claim.operation_id,
                    ),
                )
            connection.execute(
                "UPDATE users SET published_seq=greatest(published_seq,%s) "
                "WHERE tenant_id=%s AND user_id=%s",
                (self.source["accepted_seq"], *self.key),
            )
            if semantic_completion:
                valid = connection.execute(
                    "SELECT lease_expires_at>clock_timestamp() FROM work_units "
                    "WHERE tenant_id=%s AND user_id=%s AND work_unit_id=%s",
                    (*self.key, self.claim.work_unit_id),
                ).fetchone()
                if valid is None or not valid[0]:
                    raise StaleIndexWork("semantic completion lease expired")

    def semantic_seed_manifest(self, connection):
        from oam.indexing.links import SEMANTIC_LINK_RECIPE

        state = (
            connection.execute(
                "SELECT stage_state FROM operations WHERE tenant_id=%s AND user_id=%s "
                "AND operation_id=%s",
                (*self.key, self.claim.operation_id),
            ).fetchone()[0]
            or {}
        )
        manifest = state.get("semantic_link_manifest")
        seeds = manifest.get("seed_ids") if isinstance(manifest, dict) else None
        if (
            not state.get("memory_ready")
            or not state.get("temporal_links_ready")
            or not isinstance(seeds, list)
            or any(not isinstance(seed, str) or not seed for seed in seeds)
            or seeds != sorted(set(seeds))
            or manifest.get("source_id") != self.source["source_id"]
            or manifest.get("source_version") != self.source["source_version"]
            or manifest.get("generation_id") != self.generation_id
            or manifest.get("recipe") != SEMANTIC_LINK_RECIPE
        ):
            raise StaleIndexWork("semantic seed manifest is incompatible")
        return manifest

    def fail(self, error: Exception):
        from oam.indexing.extraction import ExtractionError, ExtractionInputTooLongError
        from oam.models.runtime import (
            ModelDispatchUnavailable,
            ModelEmptyContentError,
            ModelEnvelopeError,
            ModelOutputError,
            Usage,
            retry_after_seconds,
            retryable_model_http_error,
        )

        diagnostic = {"error": type(error).__name__}
        if isinstance(
            error,
            (
                ExtractionError,
                ModelOutputError,
                EmbeddingInputLimitError,
            ),
        ):
            diagnostic["error_detail"] = str(error)
        known_usage = (
            error.usage
            if isinstance(error, (ExtractionError, ModelOutputError, ModelDispatchUnavailable))
            else None
        )
        retryable_http = retryable_model_http_error(error)
        pre_dispatch = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)
        not_dispatched = (
            not self._unsettled_model_stages
            and (
                isinstance(error, EmbeddingInputLimitError)
                or isinstance(error, GenerationBudgetRejection)
                and not error.has_prior_generation_usage
            )
            or isinstance(error, (*pre_dispatch, ExtractionInputTooLongError))
        )
        if self.claim.stage in {"discover_collection", "schedule_collection"}:
            # Parent acquisition/scheduling performs no model calls; read-only fetch is replayable.
            not_dispatched = True
            known_usage = Usage(
                input_tokens=0,
                output_tokens=0,
                total_tokens=0,
                reasoning_tokens=0,
                coverage="complete",
            )
        if retryable_http and not not_dispatched:
            known_usage = Usage(coverage="partial")
        inputs_changed = (
            isinstance(error, (StaleConsolidationInputs, StaleResourceSubject))
            and not self._unsettled_model_stages
        )

        def retryable_model_error(value):
            """Allowlist for both individual and concurrent indexing failures."""
            return (
                retryable_model_http_error(value)
                or isinstance(value, (ModelEmptyContentError, ModelEnvelopeError))
                or isinstance(value, ExtractionError)
                and value.retryable
            )

        retryable = inputs_changed or (
            (retryable_http or known_usage is not None) and retryable_model_error(error)
        )
        failures = getattr(self, "_model_stage_failures", {})
        model_errors = error.errors if isinstance(error, SourceStageFailures) else (error,)
        unresolved_batch = bool(failures and self._unsettled_model_stages - failures.keys())
        if (
            failures
            and self._unsettled_model_stages
            and self._unsettled_model_stages <= failures.keys()
        ):
            from oam.indexing.extraction import _sum_extraction_usage

            errors = [failures[stage] for stage in self._unsettled_model_stages]
            known_failures = all(
                isinstance(value, (httpx.HTTPError, ExtractionError, ModelOutputError))
                for value in errors
            )
            if known_failures:
                if not isinstance(error, SourceStageFailures):
                    model_errors = tuple(errors)
                if all(
                    isinstance(value, pre_dispatch) and getattr(value, "usage", None) is None
                    for value in errors
                ):
                    known_usage = None
                else:
                    known_usage = _sum_extraction_usage(
                        [getattr(value, "usage", None) for value in errors]
                    )
                    if any(
                        retryable_model_http_error(value)
                        and not isinstance(value, ModelDispatchUnavailable)
                        for value in errors
                    ):
                        known_usage = known_usage.model_copy(update={"coverage": "partial"})
                retryable = all(retryable_model_error(value) for value in model_errors)
            else:
                unresolved_batch = True
                known_usage = None
                retryable = False
                not_dispatched = False
        elif failures and self._unsettled_model_stages - failures.keys():
            # At least one successful response was not saved, or a call is still unknown.
            # A sibling's known transport failure must not authorize replay of that input.
            known_usage = None
            retryable = False
            not_dispatched = False
        # The source coordinator drains all producers before failure settlement.
        # One error cannot settle several stages with unsaved outcomes.
        if len(self._unsettled_model_stages) > 1 and known_usage is None and not unresolved_batch:
            not_dispatched = False
            if retryable_http:
                known_usage = Usage(coverage="partial")
            else:
                known_usage = None
                retryable = False
        semantic = (
            self.claim.stage == "index_semantic_links"
            or self._inline_semantic
            or self._semantic_handoff
        )
        if semantic:
            retryable = retryable or isinstance(error, (psycopg.Error, OSError))
        if getattr(self, "_uncached_model_stages", set()):
            known_usage = None
            retryable = False
            not_dispatched = False
            inputs_changed = False
        if any(
            isinstance(value, (httpx.HTTPError, ExtractionError, ModelOutputError))
            for value in model_errors
        ):
            replayable = (
                not unresolved_batch
                and (not_dispatched or known_usage is not None)
                and all(
                    retryable_model_error(value)
                    or type(value) is ModelOutputError
                    and value.usage is not None
                    for value in model_errors
                )
                and all(
                    not isinstance(value, httpx.TransportError) or isinstance(value, pre_dispatch)
                    for value in model_errors
                )
            )
            status_errors = [
                value for value in model_errors if isinstance(value, httpx.HTTPStatusError)
            ]
            diagnostic["model_failure"] = {
                "http_status": error.response.status_code
                if isinstance(error, httpx.HTTPStatusError)
                else min((value.response.status_code for value in status_errors), default=None),
                "retryable": replayable,
                "retry_after_seconds": (
                    max(
                        (retry_after_seconds(value.response) for value in status_errors),
                        default=0,
                    )
                    if replayable
                    else None
                ),
            }
        with self.transaction() as connection:
            connection.execute(
                "SELECT 1 FROM users WHERE tenant_id=%s AND user_id=%s FOR UPDATE", self.key
            )
            owned = connection.execute(
                "UPDATE work_units SET status=CASE WHEN %s AND attempts_remaining>0 "
                "THEN 'queued' ELSE 'failed_terminal' END,updated_at=clock_timestamp() "
                "WHERE tenant_id=%s AND user_id=%s AND work_unit_id=%s AND owner_id=%s "
                "AND fence=%s AND status='running' AND lease_expires_at>clock_timestamp() "
                "RETURNING status",
                (
                    retryable,
                    *self.key,
                    self.claim.work_unit_id,
                    self.worker_id,
                    self.claim.fence,
                ),
            ).fetchone()
            if owned:
                if ((not_dispatched or semantic) and known_usage is None) or inputs_changed:
                    connection.execute(
                        "UPDATE attempts SET disposition='failed',usage=NULL,response_ref=NULL,"
                        "finished_at=clock_timestamp() WHERE tenant_id=%s AND user_id=%s "
                        "AND work_unit_id=%s AND attempt_id=%s",
                        (*self.key, self.claim.work_unit_id, self.claim.attempt_id),
                    )
                elif known_usage is not None:
                    connection.execute(
                        "UPDATE attempts SET disposition='failed',usage=%s,"
                        "response_ref=request_ref,finished_at=clock_timestamp() "
                        "WHERE tenant_id=%s AND user_id=%s AND work_unit_id=%s AND attempt_id=%s",
                        (
                            Jsonb(known_usage.model_dump(mode="json")),
                            *self.key,
                            self.claim.work_unit_id,
                            self.claim.attempt_id,
                        ),
                    )
                retrying = owned[0] == "queued"
                if semantic:
                    diagnostic.update(
                        links_ready=False, semantic_links_status="pending" if retrying else "failed"
                    )
                if retrying:
                    diagnostic["last_retry_error"] = dict(diagnostic)
                    diagnostic.pop("model_failure", None)
                if not semantic or self._inline_semantic or self._semantic_handoff:
                    self.summarize_usage(connection)
                connection.execute(
                    "UPDATE operations SET status=%s,"
                    "stage_state=(stage_state-'model_failure')||%s::jsonb "
                    "WHERE tenant_id=%s AND user_id=%s AND operation_id=%s AND status='running'",
                    (
                        "running" if retrying else "partial_failed",
                        Jsonb(diagnostic),
                        *self.key,
                        self.claim.operation_id,
                    ),
                )
                if self.claim.stage == "consolidate":
                    connection.execute(
                        "UPDATE operations SET stage_state=stage_state||%s::jsonb,"
                        "updated_at=clock_timestamp() WHERE tenant_id=%s AND user_id=%s "
                        "AND stage_state->>'consolidation_operation_id'=%s "
                        "AND operation_id=(SELECT stage_state->>'source_operation_id' "
                        "FROM operations WHERE tenant_id=%s AND user_id=%s AND operation_id=%s)",
                        (
                            Jsonb({"consolidation_status": "pending" if retrying else "failed"}),
                            *self.key,
                            self.claim.operation_id,
                            *self.key,
                            self.claim.operation_id,
                        ),
                    )
                self.failure_settled(connection, error, retrying)

    def failure_settled(self, connection, error, retrying):
        """Source work has no additional ownership to settle in this transaction."""

    def summarize_usage(self, connection):
        work_filter = " AND work_unit_id=%s" if self.claim.stage == "consolidate" else ""
        parameters = (
            *self.key,
            self.source["source_id"],
            self.source["source_version"],
            self.generation_id,
        )
        rows = connection.execute(
            "SELECT stage_key,usage FROM index_stage_results WHERE tenant_id=%s AND user_id=%s "
            "AND source_id=%s AND source_version=%s AND generation_id=%s" + work_filter,
            (*parameters, self.claim.work_unit_id) if work_filter else parameters,
        ).fetchall()
        attempts = connection.execute(
            "SELECT a.disposition,a.request_ref,a.usage FROM attempts a "
            "JOIN work_units w USING(tenant_id,user_id,work_unit_id) "
            "JOIN operations o USING(tenant_id,user_id,operation_id) "
            "WHERE o.tenant_id=%s AND o.user_id=%s AND o.source_id=%s AND o.source_version=%s "
            "AND w.generation_id=%s" + (" AND w.work_unit_id=%s" if work_filter else ""),
            (*parameters, self.claim.work_unit_id) if work_filter else parameters,
        ).fetchall()
        # One failed attempt can include overlapping generation and embedding calls.
        uncertain = any(
            disposition == "unknown_external_outcome"
            or disposition == "failed"
            and usage is not None
            and usage.get("coverage") == "partial"
            for disposition, _, usage in attempts
        )
        generation = []
        embedding = []
        rows.extend(
            (stage, usage)
            for disposition, stage, usage in attempts
            if disposition == "failed"
            and stage is not None
            and usage is not None
            and usage != _EXPIRED_SOURCE_ZERO_USAGE
        )
        for stage, usage in rows:
            if stage.startswith(
                ("extract:", "extract_resource:", "vision:", "insight:", "abstract:recipe=")
            ) or stage in {"insight", "abstract"}:
                generation.append(usage)
            elif stage.startswith(("passage:", "facts_embed:", "insight_embed")):
                embedding.append(usage)

        def total(values):
            result = {
                name: sum(value[name] for value in values)
                if all(value.get(name) is not None for value in values)
                else None
                for name in (
                    "input_tokens",
                    "output_tokens",
                    "total_tokens",
                    "reasoning_tokens",
                    "cached_input_tokens",
                    "uncached_input_tokens",
                    "cache_creation_input_tokens",
                )
            }
            if uncertain:
                for name in (
                    "cached_input_tokens",
                    "uncached_input_tokens",
                    "cache_creation_input_tokens",
                ):
                    result[name] = None
            result["coverage"] = (
                "complete"
                if not uncertain and all(value.get("coverage") == "complete" for value in values)
                else "partial"
            )
            return result

        embedding_usage = total(embedding)
        # Image tokens are a reported subset of input tokens.
        if any(value.get("image_tokens") is not None for value in embedding):
            embedding_usage["image_tokens"] = sum(
                value.get("image_tokens") or 0 for value in embedding
            )
        self.readiness(
            connection,
            usage=total(generation),
            embedding_usage=embedding_usage,
            index_attempts=len(attempts),
        )

    def insert_unit(
        self,
        connection,
        *,
        unit_id,
        kind,
        text,
        vector,
        locator,
        evidence_id=None,
        passage_id=None,
        memory_id=None,
        insight_id=None,
        insight_revision=1,
        mentioned_at=None,
        source_created_at=None,
        source_updated_at=None,
        ordinal=0,
        title=None,
        heading=None,
        caption=None,
    ):
        from oam.retrieval.fts import index_streams

        streams = index_streams(text)
        caption_streams = index_streams(caption or "")
        heading_streams = index_streams(heading or "")
        title_streams = index_streams(title or "")

        connection.execute(
            "INSERT INTO search_units(tenant_id,user_id,unit_id,kind,origin,source_id,"
            "source_version,evidence_id,passage_id,memory_id,insight_id,insight_revision,"
            "generation_id,content_text,locator,embedding,lexical_text,lexical_english,"
            "lexical_simple,lexical_caption_english,lexical_caption_simple,"
            "lexical_heading_english,lexical_heading_simple,lexical_title_english,"
            "lexical_title_simple,mentioned_at,"
            "source_created_at,source_updated_at,ordinal) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::vector,%s,%s,%s,"
            "%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
            "ON CONFLICT DO NOTHING",
            (
                *self.key,
                unit_id,
                kind,
                "evidence" if kind == "resource_passage" else "memory",
                None if insight_id else self.source["source_id"],
                None if insight_id else self.source["source_version"],
                evidence_id,
                passage_id,
                memory_id,
                insight_id,
                insight_revision if insight_id else None,
                self.generation_id,
                text,
                Jsonb(locator),
                json.dumps(vector),
                text,
                streams.english,
                streams.simple,
                caption_streams.english,
                caption_streams.simple,
                heading_streams.english,
                heading_streams.simple,
                title_streams.english,
                title_streams.simple,
                mentioned_at,
                source_created_at,
                source_updated_at,
                ordinal,
            ),
        )
