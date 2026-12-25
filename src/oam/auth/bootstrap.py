"""Serialized first-credential bootstrap and explicit operator recovery."""

from __future__ import annotations

import os
import secrets
import sys
from contextlib import contextmanager
from dataclasses import dataclass, replace
from enum import StrEnum
from pathlib import Path

import psycopg

from oam.auth.credentials import digest_secret, issue_credential
from oam.config import ConfigurationError, load_config


class BootstrapTransitionError(RuntimeError):
    """The requested bootstrap transition is not allowed."""


class BootstrapPhase(StrEnum):
    UNINITIALIZED = "uninitialized"
    COMMITTED = "committed"
    HANDED_OFF = "handed_off"
    RECOVERY_REQUIRED = "recovery_required"


@dataclass(frozen=True, slots=True)
class BootstrapState:
    phase: BootstrapPhase
    winner_id: str | None

    @classmethod
    def initial(cls) -> BootstrapState:
        return cls(phase=BootstrapPhase.UNINITIALIZED, winner_id=None)


@dataclass(frozen=True, slots=True)
class BootstrapDecision:
    winner: bool
    state: BootstrapState


def claim_bootstrap(state: BootstrapState, *, contender_id: str) -> BootstrapDecision:
    """Choose exactly one winner; committed observers never mint another credential."""
    if not contender_id.strip():
        raise ValueError("contender_id cannot be empty")
    if state.phase is not BootstrapPhase.UNINITIALIZED:
        return BootstrapDecision(winner=False, state=state)
    return BootstrapDecision(
        winner=True,
        state=BootstrapState(phase=BootstrapPhase.COMMITTED, winner_id=contender_id),
    )


def record_handoff(state: BootstrapState, *, contender_id: str) -> BootstrapState:
    _require_winner(state, contender_id)
    return replace(state, phase=BootstrapPhase.HANDED_OFF)


def record_handoff_failure(state: BootstrapState, *, contender_id: str) -> BootstrapState:
    _require_winner(state, contender_id)
    return replace(state, phase=BootstrapPhase.RECOVERY_REQUIRED)


def _require_winner(state: BootstrapState, contender_id: str) -> None:
    if state.phase is not BootstrapPhase.COMMITTED or state.winner_id != contender_id:
        raise BootstrapTransitionError("only the committed bootstrap winner may hand off")


def _operator_dsn(config_path: str | Path) -> str:
    try:
        resolved = load_config(config_path)
    except ConfigurationError:
        raise ConfigurationError("invalid OAM configuration") from None
    dsn_environment_name = resolved.config.database.migration_dsn_env
    dsn = os.environ.get(dsn_environment_name)
    if not dsn:
        raise ConfigurationError(f"missing required environment variable {dsn_environment_name}")
    return dsn


def bootstrap_from_environment(config_path: str | Path) -> int:
    """Initialize after schema migration using the explicit operator destination."""
    try:
        dsn = _operator_dsn(config_path)
    except ConfigurationError as error:
        print(str(error), file=sys.stderr)
        return 2
    return bootstrap_with_dsn(dsn, load_config(config_path).config.auth.root_key_env)


def bootstrap_with_dsn(dsn: str, root_key_env: str) -> int:
    """Use the same migration connection settings for the first credential."""
    output = os.environ.get("OAM_BOOTSTRAP_OUTPUT")
    provided_secret = os.environ.get(root_key_env)
    if provided_secret == "":
        print(f"{root_key_env} cannot be empty", file=sys.stderr)
        return 2
    try:
        if provided_secret is None:
            created = initialize_bootstrap(dsn, Path(output) if output else None)
        else:
            created = initialize_bootstrap(dsn, provided_secret=provided_secret)
    except (OSError, psycopg.Error, BootstrapTransitionError):
        print(
            "bootstrap failed; inspect OAM_BOOTSTRAP_OUTPUT and bootstrap recovery state",
            file=sys.stderr,
        )
        return 1
    if created:
        if provided_secret is None:
            print(f"bootstrap credential written to {output}")
        else:
            print("operator-provided bootstrap credential configured")
    return 0


def initialize_bootstrap(
    dsn: str, output_path: Path | None = None, *, provided_secret: str | None = None
) -> bool:
    """Commit one default administrator, then hand off its secret exactly once."""
    with _locked_connection(dsn) as connection:
        row = connection.execute(
            "SELECT phase FROM bootstrap_state WHERE singleton = true"
        ).fetchone()
        if row is None:
            raise BootstrapTransitionError("bootstrap state is missing")
        phase = BootstrapPhase(row[0])
        if phase is BootstrapPhase.HANDED_OFF:
            if provided_secret is not None and not _active_root_digest(
                connection, digest_secret(provided_secret)
            ):
                raise BootstrapTransitionError("configured root key is not active")
            return False
        if phase is BootstrapPhase.COMMITTED:
            _require_recovery(connection)
            raise BootstrapTransitionError("interrupted bootstrap requires operator recovery")
        if phase is BootstrapPhase.RECOVERY_REQUIRED:
            raise BootstrapTransitionError("bootstrap requires operator recovery")
        if provided_secret is not None and _active_root_digest(
            connection, digest_secret(provided_secret)
        ):
            return False
        if (
            provided_secret is not None
            and connection.execute(
                "SELECT EXISTS(SELECT 1 FROM credentials c JOIN principals p "
                "ON (p.tenant_id,p.principal_id)=(c.tenant_id,c.principal_id) "
                "WHERE p.role='administrator')"
            ).fetchone()[0]
        ):
            raise BootstrapTransitionError("configured root key does not match existing root")
        if provided_secret is not None and output_path is not None:
            raise BootstrapTransitionError("choose a supplied root key or an output destination")
        if provided_secret is None and output_path is None:
            raise BootstrapTransitionError("bootstrap requires an explicit operator destination")
        descriptor = _reserve_destination(output_path) if output_path is not None else None
        try:
            secret = provided_secret if provided_secret is not None else issue_credential().secret
            principal_id = f"principal_{secrets.token_hex(12)}"
            credential_id = f"key_{secrets.token_hex(12)}"
            with connection.transaction(), connection.cursor() as cursor:
                # Serialize against automatic selection of the rootless tenant.
                cursor.execute("SELECT 1 FROM bootstrap_state WHERE singleton = true FOR UPDATE")
                if cursor.execute("SELECT oam_is_unkeyed()").fetchone() == (True,):
                    tenant_id = "default"
                else:
                    tenant_id = f"tenant_{secrets.token_hex(12)}"
                    cursor.execute(
                        "INSERT INTO tenants (tenant_id, state) VALUES (%s, 'active')", (tenant_id,)
                    )
                cursor.execute(
                    "INSERT INTO principals (tenant_id, principal_id, role, state) "
                    "VALUES (%s, %s, 'administrator', 'active')",
                    (tenant_id, principal_id),
                )
                cursor.execute(
                    "INSERT INTO credentials "
                    "(tenant_id, credential_id, principal_id, secret_digest, state) "
                    "VALUES (%s, %s, %s, %s, 'active')",
                    (tenant_id, credential_id, principal_id, digest_secret(secret)),
                )
                cursor.execute(
                    "UPDATE bootstrap_state SET phase = %s, winner_id = %s, "
                    "tenant_id = %s, principal_id = %s, credential_id = %s, "
                    "committed_at = clock_timestamp(), "
                    "handed_off_at = CASE WHEN %s THEN clock_timestamp() ELSE NULL END "
                    "WHERE singleton = true",
                    (
                        "handed_off" if provided_secret is not None else "committed",
                        secrets.token_hex(16),
                        tenant_id,
                        principal_id,
                        credential_id,
                        provided_secret is not None,
                    ),
                )
            if descriptor is not None:
                _handoff(connection, descriptor, secret)
        finally:
            if descriptor is not None:
                os.close(descriptor)
    return True


def _active_root_digest(connection: psycopg.Connection, digest: bytes) -> bool:
    return (
        connection.execute(
            "SELECT EXISTS(SELECT 1 FROM credentials c JOIN principals p "
            "ON (p.tenant_id,p.principal_id)=(c.tenant_id,c.principal_id) "
            "JOIN tenants t ON t.tenant_id=c.tenant_id "
            "WHERE c.secret_digest=%s AND c.state='active' "
            "AND (c.expires_at IS NULL OR c.expires_at > statement_timestamp()) "
            "AND p.state='active' AND p.role='administrator' AND t.state='active')",
            (digest,),
        ).fetchone()[0]
        is True
    )


def recover_bootstrap_from_environment(config_path: str | Path) -> int:
    """Issue one replacement for the exact default administrator after failed handoff."""
    try:
        dsn = _operator_dsn(config_path)
    except ConfigurationError as error:
        print(str(error), file=sys.stderr)
        return 2
    output_environment_name = "OAM_BOOTSTRAP_RECOVERY_OUTPUT"
    output = os.environ.get(output_environment_name)
    if not output:
        print(
            f"missing required environment variable {output_environment_name}",
            file=sys.stderr,
        )
        return 2
    try:
        _recover_bootstrap(dsn, Path(output))
    except (OSError, psycopg.Error, BootstrapTransitionError):
        print("bootstrap recovery failed; inspect the operator destination", file=sys.stderr)
        return 1
    print(f"replacement bootstrap credential written to {output}")
    return 0


def _recover_bootstrap(dsn: str, output_path: Path) -> None:
    with _locked_connection(dsn) as connection:
        row = connection.execute(
            "SELECT phase, tenant_id, principal_id, credential_id FROM bootstrap_state "
            "WHERE singleton = true"
        ).fetchone()
        if row is None or row[0] != BootstrapPhase.RECOVERY_REQUIRED.value:
            raise BootstrapTransitionError("bootstrap recovery requires recovery_required state")
        tenant_id, principal_id, previous_credential_id = row[1], row[2], row[3]
        if not tenant_id or not principal_id or not previous_credential_id:
            raise BootstrapTransitionError("bootstrap administrator identity is missing")
        administrator = connection.execute(
            "SELECT 1 FROM principals p JOIN tenants t ON t.tenant_id = p.tenant_id "
            "WHERE p.tenant_id = %s AND p.principal_id = %s "
            "AND p.role = 'administrator' AND p.state = 'active' AND t.state = 'active'",
            (tenant_id, principal_id),
        ).fetchone()
        if administrator is None:
            raise BootstrapTransitionError("bootstrap administrator is not active")
        descriptor = _reserve_destination(output_path)
        try:
            issued = issue_credential()
            credential_id = f"key_{secrets.token_hex(12)}"
            with connection.transaction(), connection.cursor() as cursor:
                cursor.execute(
                    "UPDATE credentials SET state = 'revoked', revoked_at = clock_timestamp() "
                    "WHERE tenant_id = %s AND principal_id = %s AND credential_id = %s "
                    "AND state = 'active' RETURNING credential_id",
                    (tenant_id, principal_id, previous_credential_id),
                )
                if cursor.fetchone() is None:
                    raise BootstrapTransitionError("lost bootstrap credential is not active")
                cursor.execute(
                    "INSERT INTO credentials "
                    "(tenant_id, credential_id, principal_id, secret_digest, state) "
                    "VALUES (%s, %s, %s, %s, 'active')",
                    (tenant_id, credential_id, principal_id, issued.digest),
                )
                cursor.execute(
                    "UPDATE bootstrap_state SET phase = 'committed', credential_id = %s, "
                    "winner_id = %s, committed_at = clock_timestamp(), handed_off_at = NULL "
                    "WHERE singleton = true",
                    (credential_id, secrets.token_hex(16)),
                )
            _handoff(connection, descriptor, issued.secret)
        finally:
            os.close(descriptor)


@contextmanager
def _locked_connection(dsn: str):
    # The dedicated session owns the lock across transactions and file handoff.
    # Closing it also releases the lock after a crash or any exception.
    with psycopg.connect(dsn, autocommit=True) as connection:
        connection.execute("SELECT pg_advisory_lock(hashtext('open-agent-memory:bootstrap'))")
        yield connection


def _reserve_destination(output_path: Path) -> int:
    return os.open(output_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)


def _handoff(connection: psycopg.Connection, descriptor: int, secret: str) -> None:
    try:
        remaining = f"{secret}\n".encode("ascii")
        while remaining:
            written = os.write(descriptor, remaining)
            if written == 0:
                raise OSError("bootstrap destination accepted no bytes")
            remaining = remaining[written:]
        os.fsync(descriptor)
        with connection.transaction():
            connection.execute(
                "UPDATE bootstrap_state SET phase = 'handed_off', "
                "handed_off_at = clock_timestamp() WHERE singleton = true"
            )
    except Exception:
        _require_recovery(connection)
        raise


def _require_recovery(connection: psycopg.Connection) -> None:
    with connection.transaction():
        connection.execute(
            "UPDATE bootstrap_state SET phase = 'recovery_required' WHERE singleton = true"
        )
