"""Deployment overrides for recall and newly accepted indexing sources."""

from dataclasses import dataclass
from typing import Any

from psycopg import Connection
from psycopg.types.json import Jsonb

from oam.config import ConversationBatchingConfig, IngestionChunkConfig, OAMConfig, SearchConfig
from oam.contracts.memory_settings import MemorySettingsPatch

RECALL_MODES = ("fast", "normal", "deep")
INDEXING_FIELDS = (
    "chunk_ingestion_target_estimated_tokens",
    "chunk_ingestion_max_estimated_tokens",
    "index_generation_token_budget",
)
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

    def response(self, config: OAMConfig) -> dict:
        baseline = _values(config)
        return {
            "revision": self.revision,
            "baseline": baseline,
            "overrides": self.overrides,
            "effective": {key: self.overrides.get(key, value) for key, value in baseline.items()},
        }


def _values(config: OAMConfig) -> dict:
    search = config.search
    return {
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
                    "passage_embedding_format": snapshot.get(
                        "passage_embedding_format", config.resource.passage_embedding_format
                    )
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
    MemorySettings(current.revision, proposed).indexing_snapshot(config)
    row = connection.execute(
        "UPDATE memory_settings "
        "SET revision = revision + 1, overrides = jsonb_strip_nulls(overrides || %s) "
        "WHERE singleton AND revision = %s RETURNING revision, overrides",
        (Jsonb(changes), patch.expected_revision),
    ).fetchone()
    if row is None:
        raise MemorySettingsConflict
    return MemorySettings(*row)
