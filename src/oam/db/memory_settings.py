"""Read and update the deployment's shared recall overrides."""

from dataclasses import dataclass
from typing import Any

from psycopg import Connection
from psycopg.types.json import Jsonb

from oam.config import OAMConfig, SearchConfig
from oam.contracts.memory_settings import MemorySettingsPatch

RECALL_MODES = ("fast", "normal", "deep")


class MemorySettingsConflict(ValueError):
    """The operator edited an older revision of the settings."""


@dataclass(frozen=True, slots=True)
class MemorySettings:
    revision: int
    overrides: dict[str, Any]

    def apply(self, config: OAMConfig) -> OAMConfig:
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

    def response(self, config: OAMConfig) -> dict:
        return {
            "revision": self.revision,
            "baseline": _values(config.search),
            "overrides": self.overrides,
            "effective": _values(self.apply(config).search),
        }


def _values(search: SearchConfig) -> dict:
    return {
        "default_recall_level": search.default_recall_level,
        **{
            f"{mode}_context_max_tokens": getattr(search, mode).context_max_tokens
            for mode in RECALL_MODES
        },
    }


def read_memory_settings(connection: Connection) -> MemorySettings:
    row = connection.execute(
        "SELECT revision, overrides FROM memory_settings WHERE singleton"
    ).fetchone()
    if row is None:
        raise RuntimeError("Deployment memory settings row is missing")
    return MemorySettings(*row)


def patch_memory_settings(connection: Connection, patch: MemorySettingsPatch) -> MemorySettings:
    changes = patch.model_dump(mode="json", exclude={"expected_revision"}, exclude_unset=True)
    row = connection.execute(
        "UPDATE memory_settings "
        "SET revision = revision + 1, overrides = jsonb_strip_nulls(overrides || %s) "
        "WHERE singleton AND revision = %s RETURNING revision, overrides",
        (Jsonb(changes), patch.expected_revision),
    ).fetchone()
    if row is None:
        raise MemorySettingsConflict
    return MemorySettings(*row)
