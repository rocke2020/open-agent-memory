"""Bearer credentials and standalone collection access."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True, slots=True)
class StandaloneAccess:
    """A standalone request selects its collection through the endpoint."""

    bearer: str | None = field(repr=False)


RequestActor = str | StandaloneAccess
