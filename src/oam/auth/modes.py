"""Request identity asserted by a local process or trusted upstream."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal


@dataclass(frozen=True, slots=True)
class AssertedIdentity:
    mode: Literal["dev", "trusted"]
    tenant_id: str
    user_id: str
    root_secret: str | None = None
    role: Literal["user", "admin"] = "user"


@dataclass(frozen=True, slots=True)
class StandaloneAccess:
    """A standalone request selects its collection through the endpoint."""

    bearer: str | None = field(repr=False)


RequestActor = str | AssertedIdentity | StandaloneAccess
