"""Bearer credentials and standalone collection access."""

from __future__ import annotations

from dataclasses import dataclass, field

MAX_INSPECTOR_LOGIN_BYTES = 100 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class StandaloneAccess:
    """A standalone request selects its collection through the endpoint."""

    bearer: str | None = field(repr=False)


@dataclass(frozen=True, slots=True)
class InspectorAccess:
    """Server-side binding for a tenant-scoped Inspector session, never a bearer."""

    root_digest: bytes = field(repr=False)
    tenant_id: str


RequestActor = str | StandaloneAccess | InspectorAccess
