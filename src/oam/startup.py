"""Validate service inputs without opening connections or dispatching model calls."""

import json
from collections.abc import Mapping
from typing import Literal

import psycopg
from psycopg.conninfo import conninfo_to_dict

from oam.auth.modes import MAX_INSPECTOR_LOGIN_BYTES
from oam.config import ROLE_CAPABILITIES, ConfigurationError, ModelCapability, OAMConfig
from oam.models.bindings import ModelBindingResolutionError, resolve_model_binding


def inspector_key(config: OAMConfig, environment: Mapping[str, str]) -> bytes | None:
    if config.auth.mode != "standalone" or "OAM_WEB_ACCESS_KEY" not in environment:
        return None
    key = environment["OAM_WEB_ACCESS_KEY"]
    root = environment.get(config.auth.root_key_env)
    if not root:
        raise ConfigurationError("OAM_WEB_ACCESS_KEY requires a configured root key")
    if len(key.encode()) < 32 or key.strip() != key or "\n" in key or "\r" in key:
        raise ConfigurationError(
            "OAM_WEB_ACCESS_KEY requires at least 32 bytes, no line breaks or outer whitespace"
        )
    # Match the UTF-8 body produced by JSON.stringify({key}) in Inspector.
    body = json.dumps({"key": key}, ensure_ascii=False, separators=(",", ":"))
    if len(body.encode()) > MAX_INSPECTOR_LOGIN_BYTES:
        raise ConfigurationError("OAM_WEB_ACCESS_KEY exceeds the Inspector login request limit")
    if key in (root.strip(), environment.get("OAM_OPERATOR_API_KEY", "").strip()):
        raise ConfigurationError("OAM_WEB_ACCESS_KEY must be separate from API credentials")
    return key.encode()


def validate_model_environment(config: OAMConfig, environment: Mapping[str, str]) -> None:
    missing = sorted(config.required_unbound_roles())
    if missing:
        raise ConfigurationError(f"missing required model roles: {', '.join(missing)}")
    roles = set(config.required_model_roles())
    roles.update(
        role
        for role in ("reranker", "planner", "decision")
        if config.models.binding_for(role) is not None
    )
    for role in sorted(roles):
        try:
            binding = resolve_model_binding(config.models, role, environment)
            if binding is not None and any(
                capability in {ModelCapability.TEXT, ModelCapability.VISION}
                for capability in ROLE_CAPABILITIES[role]
            ):
                binding.chat_parameters()
        except ModelBindingResolutionError as error:
            raise ConfigurationError(str(error)) from None


def validate_startup_environment(
    config: OAMConfig,
    environment: Mapping[str, str],
    *,
    command: Literal["api", "worker", "migrate"],
) -> None:
    names = []
    if command == "migrate":
        # Reject accidental key reuse before the first administrator is committed.
        inspector_key(config, environment)
        names.append(config.database.migration_dsn_env)
    if command == "api":
        names.append(config.database.api_dsn_env)
    if command == "worker" or (command == "api" and config.worker.embedded_enabled):
        names.extend((config.database.worker_queue_dsn_env, config.database.worker_content_dsn_env))
    for name in names:
        dsn = environment.get(name, "").strip()
        if not dsn:
            raise ConfigurationError(f"missing required environment variable {name}")
        try:
            conninfo_to_dict(dsn)
        except psycopg.Error:
            raise ConfigurationError(
                f"{name} must be a valid PostgreSQL connection string"
            ) from None
    if command != "migrate":
        validate_model_environment(config, environment)
