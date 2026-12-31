"""Deployment and personal retrieval settings and deployment indexing policy."""

import math
from collections.abc import Collection
from dataclasses import dataclass
from typing import Any

from psycopg import Connection
from psycopg.types.json import Jsonb

from oam.auth.credentials import AuthorizedUser
from oam.config import (
    PUBLIC_PROFILE_PACKING,
    ConversationBatchingConfig,
    IngestionChunkConfig,
    OAMConfig,
    SearchConfig,
)
from oam.contracts.memory_settings import (
    LibrarySettingsPatch,
    MemorySettingsPatch,
    RetrievalSettingsPatch,
)
from oam.db.context import bind_user
from oam.resources.originals import stored_resource_indexing_mode

RECALL_MODES = ("fast", "normal", "deep")
INDEXING_FIELDS = (
    "chunk_ingestion_target_estimated_tokens",
    "chunk_ingestion_max_estimated_tokens",
    "index_generation_token_budget",
)
PROFILE_FIELDS = {
    key: key.removeprefix("profile_")
    for key in MemorySettingsPatch.model_fields
    if key.startswith("profile_")
}
BATCHING_PREFIX = "conversation_batching_"


class MemorySettingsConflict(ValueError):
    """The operator edited an older revision of the settings."""


class MemorySettingsInvalid(ValueError):
    """The proposed effective settings violate a configuration constraint."""


@dataclass(frozen=True, slots=True)
class MemorySettings:
    revision: int
    overrides: dict[str, Any]

    def apply(self, config: OAMConfig) -> OAMConfig:
        """Resolve recall defaults independently of the ingestion policy."""
        if not self.overrides:
            return config
        search = config.search.model_dump()
        if "default_recall_level" in self.overrides:
            search["default_recall_level"] = self.overrides["default_recall_level"]
        for mode in RECALL_MODES:
            key = f"{mode}_context_max_tokens"
            if key in self.overrides:
                search[mode]["context_max_tokens"] = self.overrides[key]
        return config.model_copy(update={"search": SearchConfig.model_validate(search)})

    def indexing_snapshot(self, config: OAMConfig) -> dict[str, Any]:
        baseline = _values(config)
        snapshot = {
            "revision": self.revision,
            **{key: self.overrides.get(key, baseline[key]) for key in INDEXING_FIELDS},
        }
        _snapshot_ingestion(config, snapshot)
        return snapshot

    def conversation_batching(self, config: OAMConfig) -> ConversationBatchingConfig:
        return ConversationBatchingConfig.model_validate(
            {
                field: self.overrides.get(f"{BATCHING_PREFIX}{field}", value)
                for field, value in config.ingest.conversation_batching.model_dump().items()
            }
        )

    def with_profile(self, config: OAMConfig) -> OAMConfig:
        from oam.profiles.scheduling import resolve_profile_policy

        overrides = {
            field: self.overrides[key]
            for key, field in PROFILE_FIELDS.items()
            if key in self.overrides
        }
        if not overrides:
            return config
        try:
            profile = resolve_profile_policy(config.profile, overrides)
        except ValueError as exc:
            raise MemorySettingsInvalid(str(exc)) from exc
        return config.model_copy(update={"profile": profile})

    def response(self, config: OAMConfig) -> dict:
        baseline = _values(config)
        return {
            "revision": self.revision,
            "baseline": baseline,
            "overrides": self.overrides,
            "effective": baseline | self.overrides | _profile_values(self.with_profile(config)),
        }


def _profile_values(config: OAMConfig) -> dict:
    return {
        key: getattr(config.profile, field)
        for key, field in PROFILE_FIELDS.items()
        if field != "evidence_packing" or config.profile.evidence_packing in PUBLIC_PROFILE_PACKING
    }


def _values(config: OAMConfig) -> dict:
    search = config.search
    return {
        **_profile_values(config),
        "default_recall_level": search.default_recall_level,
        **{
            f"{mode}_context_max_tokens": getattr(search, mode).context_max_tokens
            for mode in RECALL_MODES
        },
        "chunk_ingestion_target_estimated_tokens": config.chunk.ingestion.target_estimated_tokens,
        "chunk_ingestion_max_estimated_tokens": config.chunk.ingestion.max_estimated_tokens,
        "index_generation_token_budget": config.index.generation_token_budget,
        **{
            f"{BATCHING_PREFIX}{field}": value
            for field, value in config.ingest.conversation_batching.model_dump().items()
        },
    }


def apply_indexing_snapshot(config: OAMConfig, state: dict[str, Any]) -> OAMConfig:
    snapshot = state.get("indexing_settings")
    if snapshot is None:
        return config
    return config.model_copy(
        update={
            "chunk": config.chunk.model_copy(
                update={"ingestion": _snapshot_ingestion(config, snapshot)}
            ),
            "index": config.index.model_copy(
                update={"generation_token_budget": snapshot["index_generation_token_budget"]}
            ),
            "resource": config.resource.model_copy(
                update={
                    "generate_abstract": snapshot.get(
                        "resource_generate_abstract", config.resource.generate_abstract
                    ),
                    "passage_embedding_format": snapshot.get(
                        "passage_embedding_format", config.resource.passage_embedding_format
                    ),
                }
            ),
        }
    )


def _snapshot_ingestion(config: OAMConfig, snapshot: dict[str, Any]) -> IngestionChunkConfig:
    values = config.chunk.ingestion.model_dump()
    values["target_estimated_tokens"] = snapshot["chunk_ingestion_target_estimated_tokens"]
    values["max_estimated_tokens"] = snapshot["chunk_ingestion_max_estimated_tokens"]
    try:
        return IngestionChunkConfig.model_validate(values)
    except ValueError as error:
        raise MemorySettingsInvalid(str(error)) from error


def read_memory_settings(connection: Connection, *, for_share: bool = False) -> MemorySettings:
    if for_share:
        row = connection.execute(
            "SELECT revision, overrides FROM oam_lock_memory_settings()"
        ).fetchone()
    else:
        row = connection.execute(
            "SELECT revision, overrides FROM memory_settings WHERE singleton"
        ).fetchone()
    if row is None:
        raise RuntimeError("Deployment memory settings row is missing")
    return MemorySettings(*row)


def patch_memory_settings(
    connection: Connection, patch: MemorySettingsPatch, config: OAMConfig
) -> MemorySettings:
    changes = patch.model_dump(mode="json", exclude={"expected_revision"}, exclude_unset=True)
    current = read_memory_settings(connection)
    if current.revision != patch.expected_revision:
        raise MemorySettingsConflict
    proposed = {
        key: value for key, value in (current.overrides | changes).items() if value is not None
    }
    candidate = MemorySettings(current.revision, proposed)
    candidate.indexing_snapshot(config)
    effective = candidate.with_profile(config)
    if (
        effective.profile.enabled
        and not config.profile.enabled
        and effective.models.binding_for("profile") is None
    ):
        raise MemorySettingsInvalid("Enable a Profile model in the server configuration first")
    row = connection.execute(
        "UPDATE memory_settings "
        "SET revision = revision + 1, overrides = jsonb_strip_nulls(overrides || %s) "
        "WHERE singleton AND revision = %s RETURNING revision, overrides",
        (Jsonb(changes), patch.expected_revision),
    ).fetchone()
    if row is None:
        raise MemorySettingsConflict
    return MemorySettings(*row)


@dataclass(frozen=True, slots=True)
class LibrarySettings:
    revision: int
    overrides: dict[str, Any]

    def __post_init__(self) -> None:
        mode = self.overrides.get("indexing_mode")
        if mode == "default":
            object.__setattr__(
                self,
                "overrides",
                self.overrides | {"indexing_mode": stored_resource_indexing_mode(mode)},
            )

    def apply(self, config: OAMConfig) -> OAMConfig:
        if not self.overrides:
            return config
        overrides = self.overrides
        if overrides.get("generate_abstract") and config.models.binding_for("abstract") is None:
            overrides = overrides | {"generate_abstract": False}
        return config.model_copy(update={"resource": config.resource.model_copy(update=overrides)})

    def response(self, config: OAMConfig, *, can_write: bool) -> dict:
        baseline = {
            key: getattr(config.resource, key)
            for key in LibrarySettingsPatch.model_fields
            if key != "expected_revision"
        }
        effective = self.apply(config).resource
        return {
            "revision": self.revision,
            "baseline": baseline,
            "overrides": self.overrides,
            "effective": {key: getattr(effective, key) for key in baseline},
            "can_write": can_write,
        }


def read_library_settings(
    connection: Connection, authority: AuthorizedUser, *, allow_missing: bool = False
) -> LibrarySettings:
    bind_user(connection.cursor(), authority)
    row = connection.execute(
        "SELECT library_revision, library_overrides FROM users "
        "WHERE tenant_id=%s AND user_id=%s AND state='active'",
        (authority.tenant_id, authority.user_id),
    ).fetchone()
    if row is None:
        if allow_missing:
            return LibrarySettings(0, {})
        raise PermissionError("User unavailable")
    return LibrarySettings(*row)


def patch_library_settings(
    connection: Connection,
    authority: AuthorizedUser,
    current: LibrarySettings,
    patch: LibrarySettingsPatch,
    config: OAMConfig,
) -> LibrarySettings:
    if current.revision != patch.expected_revision:
        raise MemorySettingsConflict
    changes = patch.model_dump(mode="json", exclude={"expected_revision"}, exclude_unset=True)
    if changes.get("generate_abstract") is True and config.models.binding_for("abstract") is None:
        raise MemorySettingsInvalid("Enable an abstract model in the server configuration first")
    row = connection.execute(
        "UPDATE users SET library_revision=library_revision+1, "
        "library_overrides=jsonb_strip_nulls(library_overrides || %s) "
        "WHERE tenant_id=%s AND user_id=%s AND state='active' AND library_revision=%s "
        "RETURNING library_revision, library_overrides",
        (Jsonb(changes), authority.tenant_id, authority.user_id, current.revision),
    ).fetchone()
    if row is None:
        raise MemorySettingsConflict
    return LibrarySettings(*row)


# Only search behavior is personal. Admission, pool and ANN limits stay global.
_TIER_FIELDS = (
    "context_max_tokens",
    "entity_semantic_graph",
    "channel_candidates",
    "personal_evidence_candidates",
    "fused_candidates",
    "temporal_nodes",
    "source_seed_results",
    "max_results",
)
_RETRIEVAL_FIELDS = (
    "default_recall_level",
    "rrf_k",
    "lexical_ranking",
    "resource_document_guidance",
    "partial_match_gate",
    "adjacent_user_context",
    "adjacent_user_context_max_chars",
    "causal_graph",
    "fact_source_bodies",
    "lexical_ranker",
    "fts_rank_weights",
    "query_entity_boost",
    "graph_seed_min_similarity",
    "graph_seed_max",
    "relation_candidates",
    "entity_candidates_per_entity",
    "entities_per_seed",
    "links_per_seed",
    "temporal_seed_max",
    "temporal_coverage_buckets",
    "temporal_neighbors",
    "temporal_semantic_floor",
    *(f"normal_arm_weights.{arm}" for arm in ("lexical", "dense", "graph", "temporal")),
    *(f"{mode}.{field}" for mode in RECALL_MODES for field in _TIER_FIELDS),
    "normal.rerank_candidates",
    "deep.rerank_candidates",
)


def _retrieval_values(config: OAMConfig) -> dict:
    search = config.search.model_dump(mode="json")
    values = {}
    for key in _RETRIEVAL_FIELDS:
        group, _, field = key.partition(".")
        values[key] = search[group][field] if field else search[group]
    return values


@dataclass(frozen=True, slots=True)
class RetrievalSettings:
    baseline: OAMConfig
    revision: int
    overrides: dict[str, Any]

    def apply(self, *, changed: Collection[str] = ()) -> OAMConfig:
        if not self.overrides:
            return self.baseline
        search = self.baseline.search.model_dump()
        for key, value in self.overrides.items():
            group, _, field = key.partition(".")
            if field:
                search[group][field] = value
            else:
                search[key] = (
                    tuple(value) if key == "fts_rank_weights" and isinstance(value, list) else value
                )
        # Inherited or previously saved limits can exceed the current fused pool.
        # Preserve preferences but reject incompatible explicit edits.
        for mode in RECALL_MODES:
            if f"{mode}.fused_candidates" in changed:
                continue
            tier = search[mode]
            for field in ("max_results", "rerank_candidates"):
                if tier.get(field) is not None and f"{mode}.{field}" not in changed:
                    tier[field] = min(tier[field], tier["fused_candidates"])
        return self.baseline.model_copy(
            update={"search": SearchConfig.model_validate(search, strict=True)}
        )

    def response(self) -> dict:
        baseline = _retrieval_values(self.baseline)
        return {
            "revision": self.revision,
            "baseline": baseline,
            "overrides": self.overrides,
            "effective": _retrieval_values(self.apply()),
        }


def read_retrieval_settings(
    connection: Connection, authority: AuthorizedUser, config: OAMConfig
) -> RetrievalSettings:
    bind_user(connection.cursor(), authority)
    row = connection.execute(
        "SELECT m.revision, m.overrides, u.retrieval_revision, u.retrieval_overrides "
        "FROM users u CROSS JOIN memory_settings m "
        "WHERE m.singleton AND u.tenant_id=%s AND u.user_id=%s AND u.state='active'",
        (authority.tenant_id, authority.user_id),
    ).fetchone()
    if row is None:
        raise PermissionError("User unavailable")
    baseline = MemorySettings(row[0], row[1]).apply(config)
    return RetrievalSettings(baseline, row[2], row[3])


def patch_retrieval_settings(
    connection: Connection,
    authority: AuthorizedUser,
    current: RetrievalSettings,
    patch: RetrievalSettingsPatch,
) -> RetrievalSettings:
    if current.revision != patch.expected_revision:
        raise MemorySettingsConflict
    for key, value in patch.overrides.items():
        if key not in _RETRIEVAL_FIELDS:
            raise MemorySettingsInvalid("Unknown retrieval setting")
        if isinstance(value, float) and not math.isfinite(value):
            raise MemorySettingsInvalid("Weights and thresholds must be finite")
        if isinstance(value, int) and value > 2**53 - 1:
            raise MemorySettingsInvalid("Integer exceeds the supported range")
    proposed = {
        key: value
        for key, value in (current.overrides | patch.overrides).items()
        if value is not None
    }
    updated = RetrievalSettings(current.baseline, current.revision + 1, proposed)
    updated.apply(changed=patch.overrides.keys() & proposed.keys())
    row = connection.execute(
        "UPDATE users SET retrieval_revision=retrieval_revision+1, retrieval_overrides=%s "
        "WHERE tenant_id=%s AND user_id=%s AND state='active' AND retrieval_revision=%s "
        "RETURNING retrieval_revision",
        (Jsonb(proposed), authority.tenant_id, authority.user_id, current.revision),
    ).fetchone()
    if row is None:
        raise MemorySettingsConflict
    return updated
