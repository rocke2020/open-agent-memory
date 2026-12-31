"""Authenticated database composition for the public operation routes."""

from __future__ import annotations

import hashlib
import json
import os
import secrets
from collections.abc import Callable
from contextlib import closing, suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from types import EllipsisType
from typing import Protocol

import httpx
import psycopg
from psycopg.errors import (
    InsufficientPrivilege,
    InvalidAuthorizationSpecification,
    SerializationFailure,
    UndefinedTable,
    UniqueViolation,
)
from psycopg_pool import ConnectionPool

from oam.auth.administration import CredentialAdministration
from oam.auth.credentials import (
    AuthenticatedPrincipal,
    AuthorizedUser,
    PositiveCredentialCache,
    digest_secret,
    issue_credential,
)
from oam.auth.modes import InspectorAccess, RequestActor, StandaloneAccess
from oam.auth.repository import AuthRepository, UserDenied
from oam.capacity import PostgresCapacity
from oam.config import (
    ConfigurationError,
    MemorySettingsAdministrator,
    OAMConfig,
    ResourceIndexingMode,
)
from oam.contracts.conversation_batching import (
    ConversationTurnAppend,
    ConversationTurnReceipt,
    ConversationTurnStatus,
)
from oam.contracts.credentials import (
    CredentialIssuedResponse,
    CredentialIssueRequest,
    CredentialListResponse,
    CredentialRevokedResponse,
)
from oam.contracts.debug import ReplayRequest
from oam.contracts.memory import MemoryCategory, MemoryKind, MemorySourceRole, MemoryType
from oam.contracts.memory_settings import (
    LibrarySettingsPatch,
    MemorySettingsPatch,
    RetrievalSettingsPatch,
)
from oam.contracts.operations import ReconcileAttemptRequest
from oam.contracts.profile import ProfileDataRequest
from oam.contracts.resources import MAX_RESOURCE_TITLE_CHARS, ResourceMediaType
from oam.contracts.retain import (
    RetainFileDocument,
    RetainInteraction,
    RetainOriginalDocument,
    RetainTextDocument,
    RetainURLDocument,
)
from oam.contracts.search import SearchManyRequest, SearchRequest
from oam.contracts.users import UserListResponse
from oam.db.context import SET_USER_CONTEXT_SQL, bind_user
from oam.db.conversation_batching import append_turn, turn_status
from oam.db.inspection import MemoryNotFound, SourceInspector
from oam.db.interaction_admission import interaction_command
from oam.db.memory_settings import (
    patch_library_settings,
    patch_memory_settings,
    patch_retrieval_settings,
    read_library_settings,
    read_memory_settings,
    read_retrieval_settings,
)
from oam.db.migrations import load_migrations
from oam.db.readiness import DATABASE_READINESS_TIMEOUT_SECONDS, check_content_rls
from oam.db.sources import AcceptanceReceipt, AcceptSource, SourceNotFound, SourceRepository
from oam.debug.traces import TraceRepository
from oam.exports.repository import ExportRepository
from oam.governance.removal import RemovalRepository
from oam.indexing.identity import index_generation
from oam.models.runtime import RuntimeModels
from oam.operations.repository import OperationNotFound, OperationRecord, OperationRepository
from oam.paths import default_migration_directory
from oam.profiles.citations import record_citations
from oam.profiles.resources import map_profile_data
from oam.resources.formats import MARKDOWN_SUFFIXES, upload_media_type
from oam.resources.markdown_images import validate_images
from oam.resources.originals import AcceptedEvidenceResource, filename_title, url_filename
from oam.resources.url_fetch import fetch_resource_url, safe_source_url
from oam.retrieval.pdf_companion import PdfCompanionWork


class AuthenticationFailed(PermissionError):
    """The supplied request credential is not currently valid."""


class AuthorizationFailed(PermissionError):
    """The caller cannot use the requested operation capability for this user."""


class RecallInputLimitExceeded(ValueError):
    """The recall request is incompatible with its effective settings."""


class APIRuntime(Protocol):
    def resource_collection(
        self,
        actor,
        user_id,
        *,
        collection_id=None,
        content=None,
        idempotency_key=None,
        operation_id=None,
        remote_request=None,
        cloud_package=False,
        indexing_mode: ResourceIndexingMode | None = None,
        preflight=False,
    ) -> dict: ...

    def authenticate(self, actor: RequestActor) -> None: ...

    def append_conversation_turn(
        self, actor: RequestActor, user_id: str, body: ConversationTurnAppend, idempotency_key: str
    ) -> ConversationTurnReceipt: ...

    def conversation_turn_status(
        self, actor: RequestActor, user_id: str, turn_id: str, *, withdraw: bool = False
    ) -> ConversationTurnStatus: ...

    def create_collection(self, actor: RequestActor, user_id: str) -> bool: ...

    def list_users(
        self,
        actor: str | InspectorAccess | None,
        *,
        limit: int,
        offset: int,
        last_write_at_gte: datetime | None,
    ) -> UserListResponse: ...

    def preflight_revision(
        self,
        actor: RequestActor,
        user_id: str,
        resource_id: str,
        expected_version: int,
        idempotency_key: str,
        *,
        input_role: str = "evidence_resource",
    ) -> None: ...

    def list_profile_data(
        self, actor: RequestActor, user_id: str, *, after: str | None
    ) -> dict: ...

    def get_profile_data(self, actor: RequestActor, user_id: str, profile_data_id: str) -> dict: ...

    def get_profile_data_original(
        self, actor: RequestActor, user_id: str, profile_data_id: str
    ) -> tuple[bytes, str]: ...

    def list_resources(
        self,
        actor: RequestActor,
        user_id: str,
        *,
        after: str | None,
        labels: list[str],
        query: str,
        file_type: str | None = None,
        status: str | None = None,
    ) -> dict: ...

    def set_resource_labels(
        self, actor: RequestActor, user_id: str, resource_id: str, labels: list[str]
    ) -> dict: ...

    def set_resource_title(
        self, actor: RequestActor, user_id: str, resource_id: str, title: str
    ) -> dict: ...

    def get_resource(
        self,
        actor: RequestActor,
        user_id: str,
        resource_id: str,
        *,
        page: int | None = None,
        include_page_count: bool = False,
    ) -> dict: ...

    def read_pdf_page(self, actor, user_id, resource_id, page, version) -> dict: ...

    def read_pdf_image(
        self, actor, user_id, resource_id, page, version, *, figure=None
    ) -> bytes: ...

    def convert_pdf(self, actor, user_id, resource_id, page, version, method) -> dict: ...

    def get_resource_original(
        self,
        actor: RequestActor,
        user_id: str,
        resource_id: str,
        *,
        version: int | None = None,
        asset: str | None = None,
        audio_start_ms: int | None = None,
    ) -> tuple[bytes, str]: ...

    def list_entities(self, actor, user_id, *, query="", after=None) -> dict: ...

    def memory_links(self, actor, user_id, *, unit_ids) -> dict: ...

    def memory_stats(self, actor, user_id, *, count_only: bool = False) -> dict: ...

    def entity_graph(self, actor, user_id, *, query="") -> dict: ...

    def get_entity_memories(
        self, actor, user_id, entity_id, *, after=None, names_after=None
    ) -> dict: ...

    def list_request_logs(self, actor, user_id, **filters) -> dict: ...

    def record_request(self, authority, record) -> None: ...

    def search_evidence(
        self, actor: RequestActor, user_id: str, *, query: str, after: str | None, limit: int
    ) -> dict: ...

    def list_memories(
        self,
        actor: RequestActor,
        user_id: str,
        *,
        after: str | None,
        memory_type: MemoryType | None = None,
        category: MemoryCategory | None = None,
        source_role: MemorySourceRole | None = None,
        source_id: str | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> dict: ...

    def get_memory(
        self, actor: RequestActor, user_id: str, memory_id: str, *, kind: MemoryKind
    ) -> dict: ...

    def delete_memory(self, actor: RequestActor, user_id: str, memory_id: str) -> dict: ...

    def delete_insight(self, actor: RequestActor, user_id: str, insight_id: str) -> dict: ...

    def get_evidence(self, actor: RequestActor, user_id: str, source_id: str) -> dict: ...

    def report_citations(
        self, actor: RequestActor, user_id: str, trace_id: str, unit_ids: list[str]
    ) -> dict: ...

    def get_trace(self, actor: RequestActor, user_id: str, trace_id: str) -> dict: ...

    def replay(self, actor: RequestActor, user_id: str, body: ReplayRequest) -> dict: ...

    def diff_traces(self, actor: RequestActor, user_id: str, before: str, after: str) -> dict: ...

    def create_export(self, actor: RequestActor, user_id: str) -> dict: ...

    def get_export(self, actor: RequestActor, user_id: str, export_id: str) -> dict: ...

    def get_export_part(
        self, actor: RequestActor, user_id: str, export_id: str, index: int
    ) -> bytes: ...

    def get_export_original(
        self, actor: RequestActor, user_id: str, export_id: str, index: int
    ) -> tuple[bytes, str]: ...

    def revise_resource(
        self,
        actor: RequestActor,
        user_id: str,
        resource_id: str,
        body: RetainTextDocument | RetainURLDocument | RetainFileDocument,
        idempotency_key: str,
        expected_version: int,
        **upload,
    ) -> dict: ...

    def delete_source(
        self,
        actor: RequestActor,
        user_id: str,
        source_id: str,
        *,
        resource_only: bool,
        expected_input_role: str | None = None,
    ) -> dict: ...

    def retain_profile_data(
        self,
        actor: RequestActor,
        user_id: str,
        body: ProfileDataRequest,
        idempotency_key: str,
        *,
        expected_version: int | None,
    ) -> dict: ...

    def get_profile(
        self, actor: RequestActor, user_id: str, max_tokens: int | None, profile_id: str = "user"
    ) -> dict: ...

    def get_profile_history(
        self, actor: RequestActor, user_id: str, profile_id: str, *, after: int | None, limit: int
    ) -> dict: ...

    def generate_profile(
        self,
        actor: RequestActor,
        user_id: str,
        instruction: str,
        *,
        response_schema: dict | None = None,
    ) -> dict: ...

    def list_profiles(self, actor: RequestActor, user_id: str) -> dict: ...

    def create_profile(
        self,
        actor: RequestActor,
        user_id: str,
        profile_id: str | None,
        instruction: str | None,
        *,
        name: str | None = None,
        response_schema: dict | None = None,
    ) -> dict: ...

    def remove_profile(self, actor: RequestActor, user_id: str, profile_id: str) -> None: ...

    def get_profile_policy(
        self, actor: RequestActor, user_id: str, profile_id: str | None = None
    ) -> dict: ...

    def patch_profile_policy(
        self, actor: RequestActor, user_id: str, patch: dict, profile_id: str | None = None
    ) -> dict: ...

    def refresh_profile(
        self,
        actor: RequestActor,
        user_id: str,
        instruction: str | None,
        reset_instruction: bool,
        mode: str,
        profile_id: str = "user",
        *,
        response_schema: dict | None | EllipsisType = ...,
        evidence_packing: str | None = None,
    ) -> dict: ...

    def retrieval_settings(
        self, actor: RequestActor, user_id: str, patch: RetrievalSettingsPatch | None = None
    ) -> dict: ...

    def library_settings(
        self, actor: RequestActor, user_id: str, patch: LibrarySettingsPatch | None = None
    ) -> dict: ...

    def search_many(
        self, actor: RequestActor, user_id: str, request: SearchManyRequest
    ) -> dict: ...

    def decompose_and_search(
        self, actor: RequestActor, user_id: str, request: SearchRequest
    ) -> dict: ...

    def list_credentials(
        self, actor: str, *, limit: int, after: str | None
    ) -> CredentialListResponse: ...

    def issue_credential(
        self, actor: str, request: CredentialIssueRequest
    ) -> CredentialIssuedResponse: ...

    def revoke_credential(self, actor: str, credential_id: str) -> CredentialRevokedResponse: ...

    def get(self, actor: RequestActor, user_id: str, operation_id: str) -> OperationRecord: ...

    def cancel(self, actor: RequestActor, user_id: str, operation_id: str) -> OperationRecord: ...

    def retry(
        self,
        actor: RequestActor,
        user_id: str,
        operation_id: str,
        idempotency_key: str,
    ) -> OperationRecord: ...

    def recover(self, actor: RequestActor, user_id: str, operation_id: str) -> OperationRecord: ...

    def reconcile(
        self,
        actor: RequestActor,
        user_id: str,
        operation_id: str,
        request: ReconcileAttemptRequest,
    ) -> OperationRecord: ...


@dataclass(slots=True)
class DatabaseRuntime:
    """Own the API connection pool and compose auth with user operation repositories."""

    config: OAMConfig
    pool: ConnectionPool
    models: object | None = None
    url_fetcher: Callable[..., bytes] = fetch_resource_url
    capacity: PostgresCapacity | None = None
    _http: httpx.Client = field(init=False, repr=False)
    _auth: AuthRepository = field(init=False, repr=False)
    _operations: OperationRepository = field(init=False, repr=False)
    _credential_cache: PositiveCredentialCache = field(init=False, repr=False)
    _administration: CredentialAdministration = field(init=False, repr=False)
    _required_migrations: frozenset[int] = field(init=False, repr=False)
    _pdf_companions: PdfCompanionWork | None = field(init=False, default=None, repr=False)

    def __post_init__(self) -> None:
        self._required_migrations = frozenset(
            item.version for item in load_migrations(default_migration_directory())
        )
        self._http = httpx.Client(
            trust_env=False,
            limits=httpx.Limits(
                max_connections=100, max_keepalive_connections=20, keepalive_expiry=30
            ),
        )
        if self.models is None:
            self.models = RuntimeModels(
                self.config, os.environ, self._http, admission=self.capacity
            )
        reranker = self.config.models.reranker
        if (
            self.config.resource_page_embeddings_enabled
            and self.config.resource.page_reranker_enabled
            and reranker is not None
        ):
            self._pdf_companions = PdfCompanionWork(self.config.provider.rerank_concurrency)
        self._auth = AuthRepository()
        self._operations = OperationRepository()
        self._administration = CredentialAdministration()
        self._credential_cache = PositiveCredentialCache(
            ttl_seconds=self.config.auth.cache_ttl_seconds,
            max_entries=self.config.auth.cache_max_entries,
        )

    @classmethod
    def from_dsn(cls, config: OAMConfig, dsn: str) -> DatabaseRuntime:
        pool = ConnectionPool(
            conninfo=dsn,
            min_size=config.database.pool_min_size,
            max_size=config.database.api_pool_max,
            open=False,
            timeout=config.database.pool_acquire_timeout_seconds,
            name="oam-api",
        )
        return cls(config=config, pool=pool, capacity=PostgresCapacity(config, dsn, pool=pool))

    def open(self) -> None:
        self.pool.open(wait=True, timeout=self.config.database.pool_acquire_timeout_seconds)
        check_content_rls(self.pool, required=self.config.database.require_rls, component="api")
        if self.capacity is not None:
            self.capacity.configure()

    def close(self) -> None:
        if self._pdf_companions is not None:
            self._pdf_companions.close()
        self.pool.close()
        self._http.close()
        if self.capacity is not None:
            self.capacity.close()

    def readiness(self) -> dict:
        """Probe the current connection and required schema using runtime authority."""
        try:
            with (
                self.pool.connection(timeout=DATABASE_READINESS_TIMEOUT_SECONDS) as connection,
                connection.transaction(),
            ):
                connection.execute("SET TRANSACTION READ ONLY")
                connection.execute(
                    "SELECT set_config('statement_timeout',%s,true)",
                    (str(int(DATABASE_READINESS_TIMEOUT_SECONDS * 1000)),),
                )
                rows = connection.execute("SELECT version FROM schema_migrations").fetchall()
                missing = sorted(self._required_migrations - {row[0] for row in rows})
                if missing:
                    return {
                        "database": "connected",
                        "schema": "outdated",
                        "missing_migrations": missing,
                        "reason": "schema_outdated",
                    }
                settings = read_memory_settings(connection)
                batching = settings.conversation_batching(self.config)
                missing_roles = settings.with_profile(self.config).required_unbound_roles()
        except (UndefinedTable, InsufficientPrivilege):
            return {
                "database": "connected",
                "schema": "unavailable",
                "reason": "schema_unavailable",
            }
        except (psycopg.Error, TimeoutError):
            return {
                "database": "unavailable",
                "schema": "unchecked",
                "reason": "database_unavailable",
            }
        return {
            "database": "connected",
            "schema": "current",
            "missing_required_roles": sorted(missing_roles),
            "conversation_batching": {"supported": True, "enabled": batching.enabled},
        }

    def choose_auto_auth_mode(self) -> str:
        with self.pool.connection() as connection:
            row = connection.execute("SELECT oam_choose_auto_auth_mode()").fetchone()
        if row is None or row[0] not in ("api_key", "dev"):
            raise ConfigurationError(
                "automatic authentication mode is unavailable for this database"
            )
        # Migration 0006 names the rootless bootstrap state "dev".
        return "none" if row[0] == "dev" else "api_key"

    def has_active_root(self) -> bool:
        with self.pool.connection() as connection:
            return connection.execute("SELECT oam_has_active_root()").fetchone()[0] is True

    def active_credential(self, secret: str) -> AuthenticatedPrincipal | None:
        with self.pool.connection() as connection:
            return self._auth.lookup_credential(connection, digest_secret(secret))

    def has_active_administrator(
        self, secret: str, selection: MemorySettingsAdministrator | None = None
    ) -> bool:
        principal = self.active_credential(secret)
        return (
            principal is not None
            and principal.role == "administrator"
            and (
                selection is None
                or (principal.tenant_id, principal.credential_id)
                == (selection.tenant_id, selection.credential_id)
            )
        )

    def authenticate(self, actor: RequestActor) -> None:
        """Reject invalid credentials before reading a retained original."""
        with self.pool.connection() as connection:
            self._authenticate(connection, actor)

    def preflight_revision(
        self,
        actor: RequestActor,
        user_id: str,
        resource_id: str,
        expected_version: int,
        idempotency_key: str,
        *,
        input_role: str = "evidence_resource",
    ) -> None:
        with self.pool.connection() as connection:
            authority = self._authorize(connection, actor, user_id, "resource:write")
            SourceRepository().require_active_resource_version(
                connection,
                authority,
                resource_id,
                expected_version,
                idempotency_key,
                input_role=input_role,
            )

    def search(self, actor: RequestActor, user_id: str, request: SearchRequest) -> dict:
        authority, request, config = self._prepare_recall(actor, user_id, request)
        return self._recall_service(config).search(
            authority, request, deadline_at=request.deadline_at
        )

    def _prepare_recall[T: (SearchRequest, SearchManyRequest)](
        self, actor: RequestActor, user_id: str, request: T
    ) -> tuple[AuthorizedUser, T, OAMConfig]:
        with self.pool.connection() as connection:
            authority = self._authorize(connection, actor, user_id, "memory:read")
            config = read_retrieval_settings(connection, authority, self.config).apply()
        request = request.resolve_defaults(config)
        try:
            request.validate_limits(config)
        except ValueError as exc:
            raise RecallInputLimitExceeded from exc
        return authority, request, config

    def retrieval_settings(
        self, actor: RequestActor, user_id: str, patch: RetrievalSettingsPatch | None = None
    ) -> dict:
        with self.pool.connection() as connection, connection.transaction():
            authority = self._authorize(connection, actor, user_id, "memory:read")
            if patch is not None:
                self._authorize(connection, actor, user_id, "memory:append")
            current = read_retrieval_settings(connection, authority, self.config)
            if patch is not None:
                current = patch_retrieval_settings(connection, authority, current, patch)
            return current.response()

    def library_settings(
        self, actor: RequestActor, user_id: str, patch: LibrarySettingsPatch | None = None
    ) -> dict:
        with self.pool.connection() as connection, connection.transaction():
            authority = self._authorize(connection, actor, user_id, "memory:read")
            try:
                self._authorize(connection, actor, user_id, "resource:write")
                can_write = True
            except AuthorizationFailed:
                if patch is not None:
                    raise
                can_write = False
            current = read_library_settings(connection, authority)
            if patch is not None:
                current = patch_library_settings(connection, authority, current, patch, self.config)
            return current.response(self.config, can_write=can_write)

    def effective_capability_config(self) -> OAMConfig:
        with self.pool.connection() as connection:
            settings = read_memory_settings(connection)
            config = settings.with_profile(settings.apply(self.config))
            ingest = config.ingest.model_copy(
                update={"conversation_batching": settings.conversation_batching(config)}
            )
            return config.model_copy(update={"ingest": ingest})

    def get_memory_settings(self) -> dict:
        with self.pool.connection() as connection:
            return read_memory_settings(connection).response(self.config)

    def update_memory_settings(self, patch: MemorySettingsPatch) -> dict:
        with self.pool.connection() as connection, connection.transaction():
            return patch_memory_settings(connection, patch, self.config).response(self.config)

    def get_profile(
        self, actor: RequestActor, user_id: str, max_tokens: int | None, profile_id: str = "user"
    ) -> dict:
        from oam.profiles.service import ProfileService

        authority, config = self._profile_context(actor, user_id)
        limit = config.profile.max_response_tokens
        if max_tokens is not None and max_tokens > limit:
            raise RecallInputLimitExceeded
        return ProfileService(config, self.pool).get(
            authority, limit if max_tokens is None else max_tokens, profile_id=profile_id
        )

    def get_profile_history(
        self, actor: RequestActor, user_id: str, profile_id: str, *, after: int | None, limit: int
    ) -> dict:
        from oam.profiles.service import ProfileService

        authority, config = self._profile_context(actor, user_id)
        return ProfileService(config, self.pool).history(
            authority, profile_id, after=after, limit=limit
        )

    def generate_profile(
        self,
        actor: RequestActor,
        user_id: str,
        instruction: str,
        *,
        response_schema: dict | None = None,
    ) -> dict:
        from oam.profiles.generation import ProfileGenerator

        authority, config = self._profile_context(actor, user_id)

        def reauthorize(connection):
            # Recheck current credentials/grants within the generation deadline.
            if isinstance(actor, str):
                self._credential_cache.invalidate(digest_secret(actor))
            self._authorize(connection, actor, user_id, "memory:read")

        return ProfileGenerator(config, self.pool, self.models).generate(
            authority, instruction, reauthorize=reauthorize, response_schema=response_schema
        )

    def _profile_context(
        self, actor: RequestActor, user_id: str, *, write: bool = False, remove: bool = False
    ):
        with self.pool.connection() as connection:
            grant = "source:delete" if remove else "memory:read"
            authority = self._authorize(connection, actor, user_id, grant)
            config = read_memory_settings(connection).with_profile(self.config)
            if not config.profile.enabled:
                raise NotImplementedError("Profile feature is disabled")
            if write:
                self._authorize(connection, actor, user_id, "memory:append")
                authority = replace(authority, capabilities=frozenset({"memory:append", grant}))
            return authority, config

    def list_profiles(self, actor: RequestActor, user_id: str) -> dict:
        from oam.profiles.scheduling import ProfilePolicyService

        authority, config = self._profile_context(actor, user_id)
        return ProfilePolicyService(config, self.pool).list_profiles(authority)

    def create_profile(
        self,
        actor: RequestActor,
        user_id: str,
        profile_id: str | None,
        instruction: str | None,
        *,
        name: str | None = None,
        response_schema: dict | None = None,
    ) -> dict:
        from oam.profiles.scheduling import ProfilePolicyService

        authority, config = self._profile_context(actor, user_id, write=True)
        return ProfilePolicyService(config, self.pool).create(
            authority, profile_id, instruction, name=name, response_schema=response_schema
        )

    def remove_profile(self, actor: RequestActor, user_id: str, profile_id: str) -> None:
        from oam.profiles.scheduling import ProfilePolicyService

        authority, config = self._profile_context(actor, user_id, write=True, remove=True)
        ProfilePolicyService(config, self.pool).remove(authority, profile_id)

    def get_profile_policy(
        self, actor: RequestActor, user_id: str, profile_id: str | None = None
    ) -> dict:
        from oam.profiles.scheduling import ProfilePolicyService

        authority, config = self._profile_context(actor, user_id)
        return ProfilePolicyService(config, self.pool).policy(authority, profile_id)

    def patch_profile_policy(
        self, actor: RequestActor, user_id: str, patch: dict, profile_id: str | None = None
    ) -> dict:
        from oam.profiles.scheduling import ProfilePolicyService

        authority, config = self._profile_context(actor, user_id, write=True)
        return ProfilePolicyService(config, self.pool).policy(authority, profile_id, patch)

    def refresh_profile(
        self,
        actor: RequestActor,
        user_id: str,
        instruction: str | None,
        reset_instruction: bool,
        mode: str,
        profile_id: str = "user",
        *,
        response_schema: dict | None | EllipsisType = ...,
        evidence_packing: str | None = None,
    ) -> dict:
        from oam.profiles.service import ProfileService

        authority, config = self._profile_context(actor, user_id, write=True)
        return ProfileService(config, self.pool).refresh(
            authority,
            instruction,
            reset_instruction=reset_instruction,
            mode=mode,
            profile_id=profile_id,
            response_schema=response_schema,
            evidence_packing=evidence_packing,
        )

    def list_profile_data(self, actor: RequestActor, user_id: str, *, after: str | None) -> dict:
        with self.pool.connection() as connection:
            authority = self._authorize(connection, actor, user_id, "memory:read")
            return SourceInspector().list_resources(
                connection, authority, after=after, input_role="profile_resource"
            )

    def get_profile_data(self, actor: RequestActor, user_id: str, profile_data_id: str) -> dict:
        with self.pool.connection() as connection:
            authority = self._authorize(connection, actor, user_id, "memory:read")
            result = SourceInspector().get_resource(
                connection, authority, profile_data_id, input_role="profile_resource"
            )
        if result is None:
            raise SourceNotFound(profile_data_id)
        return result

    def get_profile_data_original(
        self, actor: RequestActor, user_id: str, profile_data_id: str
    ) -> tuple[bytes, str]:
        with self.pool.connection() as connection:
            authority = self._authorize(connection, actor, user_id, "memory:read")
            result = SourceInspector().get_original(
                connection, authority, profile_data_id, input_role="profile_resource"
            )
        if result is None:
            raise SourceNotFound(profile_data_id)
        return result

    def list_resources(
        self,
        actor: RequestActor,
        user_id: str,
        *,
        after: str | None,
        labels: list[str],
        query: str,
        file_type: str | None = None,
        status: str | None = None,
    ) -> dict:
        with self.pool.connection() as connection:
            authority = self._authorize(connection, actor, user_id, "memory:read")
            return SourceInspector().list_resources(
                connection,
                authority,
                after=after,
                labels=labels,
                query=query,
                file_type=file_type,
                status=status,
            )

    def set_resource_labels(
        self, actor: RequestActor, user_id: str, resource_id: str, labels: list[str]
    ) -> dict:
        with self.pool.connection() as connection:
            authority = self._authorize(connection, actor, user_id, "resource:write")
            saved = SourceRepository().set_resource_labels(
                connection, authority, resource_id, labels
            )
            return {"labels": saved}

    def set_resource_title(
        self, actor: RequestActor, user_id: str, resource_id: str, title: str
    ) -> dict:
        with self.pool.connection() as connection:
            authority = self._authorize(connection, actor, user_id, "resource:write")
            saved = SourceRepository().set_resource_title(connection, authority, resource_id, title)
            return {"title": saved}

    def get_resource(
        self,
        actor: RequestActor,
        user_id: str,
        resource_id: str,
        *,
        page: int | None = None,
        include_page_count: bool = False,
    ) -> dict:
        from oam.resources.assets_isolated import PAGED_MEDIA_TYPES, count_resource_pages
        from oam.resources.types import ResourceParseError

        inspector = SourceInspector()
        original = None
        with self.pool.connection() as connection:
            authority = self._authorize(connection, actor, user_id, "memory:read")
            result = inspector.get_resource(connection, authority, resource_id, page=page)
            if result is None:
                raise SourceNotFound(resource_id)
            if result["media_type"] == ResourceMediaType.PDF:
                from oam.db.pdf_renditions import PdfRenditionRepository

                summary = PdfRenditionRepository().summary(
                    connection, authority, resource_id, version=result["active_version"]
                )
                if summary is not None:
                    result["pdf_markdown"] = summary
                    if include_page_count and summary["page_count"] is not None:
                        result["page_count"] = summary["page_count"]
            if (
                include_page_count
                and "pdf_markdown" not in result
                and result["media_type"] in PAGED_MEDIA_TYPES
            ):
                original = inspector.get_original(
                    connection, authority, resource_id, expected_version=result["active_version"]
                )
        if original is not None:
            content, media_type = original
            # A failed metadata read still leaves the indexed passages available.
            with suppress(ResourceParseError, OSError):
                result["page_count"] = count_resource_pages(
                    content, media_type, self.config.resource
                )
        return result

    def _pdf_original(self, actor, user_id, resource_id, version, *, require_write=False):
        from oam.resources.originals import OriginalDescriptor

        with self.pool.connection() as connection:
            authority = self._authorize(connection, actor, user_id, "memory:read")
            if require_write:
                self._authorize(connection, actor, user_id, "resource:write")
            result = SourceInspector().get_original(
                connection, authority, resource_id, expected_version=version
            )
        if result is None or result[1] != ResourceMediaType.PDF:
            raise SourceNotFound(resource_id)
        return OriginalDescriptor.from_bytes(result[1], result[0])

    def _pdf_page_count(self, original, page) -> int:
        from oam.resources.assets_isolated import count_resource_pages
        from oam.resources.types import PdfPageOutOfRange

        count = count_resource_pages(original.content, original.media_type, self.config.resource)
        if page is not None and not 1 <= page <= count:
            raise PdfPageOutOfRange("PDF page number is out of range")
        return count

    def _pdf_state(self, actor, user_id, resource_id, version, page):
        from oam.db.pdf_renditions import PdfRenditionRepository

        with self.pool.connection() as connection:
            authority = self._authorize(connection, actor, user_id, "memory:read")
            try:
                self._authorize(connection, actor, user_id, "resource:write")
                methods = ["local", "vlm", "mineru"]
            except AuthorizationFailed:
                methods = []
            return PdfRenditionRepository().page_state(
                connection, authority, resource_id, version=version, page=page
            ), methods

    def _retained_pdf_text(self, actor, user_id, resource_id, version, page):
        from oam.resources.pdf_markdown_format import PDF_MARKDOWN_MAX_BYTES

        with self.pool.connection() as connection:
            authority = self._authorize(connection, actor, user_id, "memory:read")
            details = SourceInspector().get_resource(connection, authority, resource_id, page=page)
            if details is None or details["active_version"] != version:
                raise SourceNotFound(resource_id)
        for extraction in ("mineru", "vision"):
            texts = [
                item["text"]
                for item in details["passages"]
                if item["locator"].get("extraction_method") == extraction and item["text"]
            ]
            if texts:
                encoded = "\n\n".join(dict.fromkeys(texts)).encode()
                truncated = details["passages_truncated"] or len(encoded) > PDF_MARKDOWN_MAX_BYTES
                return (
                    encoded[:PDF_MARKDOWN_MAX_BYTES].decode(errors="ignore"),
                    "retained_" + extraction,
                    truncated,
                )
        return "", "no_text", False

    def read_pdf_page(self, actor, user_id, resource_id, page, version) -> dict:
        from oam.resources.pdf_isolated import inspect_page_figures
        from oam.resources.pdf_markdown import read_local_page
        from oam.resources.types import PdfPageOutOfRange, ResourceParseError

        state, methods = self._pdf_state(actor, user_id, resource_id, version, page)
        count = (state["summary"] or {}).get("page_count")
        markdown, origin, truncated = "", "no_text", False
        original = None
        legacy = state["summary"] is None or state.get("legacy_local")
        if legacy and (state["current"] is None or count is None):
            original = self._pdf_original(actor, user_id, resource_id, version)
            if state["current"] is not None:
                count = self._pdf_page_count(original, page)
            else:
                count, markdown, origin = read_local_page(original, page, self.config.resource)
                if not markdown:
                    markdown, origin, truncated = self._retained_pdf_text(
                        actor, user_id, resource_id, version, page
                    )
            # A replacement may have published while the legacy PDF was being parsed.
            state, methods = self._pdf_state(actor, user_id, resource_id, version, page)
        current = state["current"]
        summary = state["summary"] or {}
        if count is not None and not 1 <= page <= count:
            raise PdfPageOutOfRange("PDF page number is out of range")
        operation_id = None
        operation_status = None
        retryable = False
        method = summary.get("method", "local")
        status = "ready" if markdown else "no_text"
        if current is not None:
            method = current.method
            operation_id = current.operation_id
            operation_status = {
                "accepted": "pending",
                "running": "processing",
                "failed_terminal": "failed",
                "partial_failed": "partial",
            }.get(current.operation_status, current.operation_status)
            origin = current.provenance.get("content_origin") or method
            markdown = current.markdown or ""
            truncated = False
            if current.markdown is None:
                status = "pending" if operation_status in ("pending", "processing") else "failed"
                retryable = bool(methods and current.retryable)
            else:
                status = "ready" if markdown else "no_text"
        elif summary and not state.get("legacy_local"):
            status = "failed" if summary.get("state") == "failed" else "pending"
        result = {
            "resource_id": resource_id,
            "version": version,
            "page": page,
            "page_count": count,
            "method": method,
            "state": status,
            "content_origin": origin,
            "markdown": markdown,
            "passages_truncated": truncated,
            "pdf_markdown": state["summary"],
            "available_conversions": methods,
            "replacement": state["replacement"],
            "operation_id": operation_id,
            "operation_status": operation_status,
            "retryable": retryable,
        }
        if status == "ready":
            original = original or self._pdf_original(actor, user_id, resource_id, version)
            figures, figure_text, equation, prefer_original = 0, None, None, False
            local_native = method == "local" and origin in ("native_text", "native_layout")
            with suppress(ResourceParseError, OSError):
                figures, figure_text, equation, prefer_original = inspect_page_figures(
                    original,
                    page,
                    self.config.resource,
                    include_text=local_native,
                )
            self._require_active_pdf(actor, user_id, resource_id, version)
            if prefer_original:
                result["prefer_original_page"] = True
            if figure_text is not None:
                result["visual_kind"] = "figure"
                result["display_markdown"] = figure_text.display
            elif equation is not None:
                result["visual_kind"] = "equation"
                if local_native:
                    result["display_markdown"] = equation.display
            if figures:
                result["reading_markdown"] = "\n\n".join(
                    (
                        markdown,
                        *(
                            f"![Figure {figure}](./{page}/image?version={version}&figure={figure})"
                            for figure in range(1, figures + 1)
                        ),
                    )
                )
        return result

    def _require_active_pdf(self, actor, user_id, resource_id, version) -> None:
        from oam.db.pdf_renditions import PdfRenditionRepository

        with self.pool.connection() as connection:
            authority = self._authorize(connection, actor, user_id, "memory:read")
            PdfRenditionRepository().require_active(
                connection, authority, resource_id, version=version
            )

    def read_pdf_image(self, actor, user_id, resource_id, page, version, *, figure=None) -> bytes:
        from oam.resources.pdf_isolated import render_page

        original = self._pdf_original(actor, user_id, resource_id, version)
        limits = self.config.resource
        image, _ = render_page(
            original,
            page,
            limits,
            remaining_pixels=limits.max_total_pixels,
            validate_source=True,
            figure=figure,
        )
        self._require_active_pdf(actor, user_id, resource_id, version)
        return image

    def convert_pdf(self, actor, user_id, resource_id, page, version, method) -> dict:
        from oam.db.pdf_renditions import PDF_CONVERSION_CAPABILITIES, PdfRenditionRepository

        original = self._pdf_original(actor, user_id, resource_id, version, require_write=True)
        count = self._pdf_page_count(original, page)
        with self.pool.connection() as connection:
            authority = self._authorize(connection, actor, user_id, "memory:read")
            self._authorize(connection, actor, user_id, "resource:write")
            authority = replace(authority, capabilities=PDF_CONVERSION_CAPABILITIES)
            return PdfRenditionRepository().submit_replacement(
                connection,
                authority,
                resource_id,
                version=version,
                page=page,
                page_count=count,
                method=method,
                max_pending_per_user=self.config.queue.max_pending_per_user,
            )

    def get_resource_original(
        self,
        actor: RequestActor,
        user_id: str,
        resource_id: str,
        *,
        version: int | None = None,
        asset: str | None = None,
        audio_start_ms: int | None = None,
    ) -> tuple[bytes, str]:
        if audio_start_ms is not None and (version is None or asset is not None):
            raise ValueError("audio opening requires version without asset")
        with self.pool.connection() as connection:
            authority = self._authorize(connection, actor, user_id, "memory:read")
            if asset is not None and asset.startswith("markdown:"):
                if version is None:
                    raise ValueError("asset opening requires version")
                image = SourceInspector().get_original(
                    connection,
                    authority,
                    resource_id,
                    expected_version=version,
                    markdown_path=asset.removeprefix("markdown:"),
                )
                if image is None:
                    raise SourceNotFound(resource_id)
                return image
            result = SourceInspector().get_original(
                connection, authority, resource_id, expected_version=version
            )
        if result is None:
            raise SourceNotFound(resource_id)
        if audio_start_ms is not None:
            from oam.resources.audio import AUDIO_TYPES, audio_clips
            from oam.resources.types import ResourceParseError

            content, media_type = result
            if (
                media_type not in AUDIO_TYPES.values()
                or audio_start_ms >= self.config.resource.max_audio_seconds * 1000
            ):
                raise SourceNotFound(resource_id)
            try:
                with closing(audio_clips(content, media_type, self.config.resource)) as clips:
                    for start_ms, _, clip in clips:
                        if start_ms == audio_start_ms:
                            return clip, "audio/wav"
            except ResourceParseError as exc:
                raise SourceNotFound(resource_id) from exc
            raise SourceNotFound(resource_id)
        if asset is not None:
            if version is None:
                raise ValueError("asset opening requires version")
            from oam.resources.assets_isolated import parse_assets
            from oam.resources.image_assets import IMAGE_TYPES
            from oam.resources.structured_files import STRUCTURED_TYPES
            from oam.resources.types import ResourceParseError

            content, media_type = result
            extension = next(
                (
                    suffix
                    for suffix, mime in {**IMAGE_TYPES, **STRUCTURED_TYPES}.items()
                    if mime == media_type
                ),
                "",
            )
            if not extension:
                raise SourceNotFound(resource_id)
            try:
                units = parse_assets(
                    content, "original" + extension, media_type, self.config.resource
                )
            except ResourceParseError as exc:
                raise SourceNotFound(resource_id) from exc
            match = next((unit for unit in units if unit.locator == asset and unit.png), None)
            if match is None:
                raise SourceNotFound(resource_id)
            return match.png, "image/png"
        return result

    def record_request(self, authority, record):
        from oam.db.request_logs import record_request

        with self.pool.connection() as connection:
            record_request(connection, authority, record)

    def list_request_logs(self, actor, user_id, **filters):
        from oam.db.request_logs import list_request_logs

        with self.pool.connection() as connection:
            authority = self._authorize(connection, actor, user_id, "memory:read")
            return list_request_logs(connection, authority, **filters)

    def list_entities(self, actor, user_id, *, query="", after=None):
        from oam.db.inspection_entities import list_entities

        with self.pool.connection() as connection:
            authority = self._authorize(connection, actor, user_id, "memory:read")
            return list_entities(connection, authority, query=query, after=after)

    def get_entity_memories(self, actor, user_id, entity_id, *, after=None, names_after=None):
        from oam.db.inspection_entities import get_entity_memories

        with self.pool.connection() as connection:
            authority = self._authorize(connection, actor, user_id, "memory:read")
            result = get_entity_memories(
                connection, authority, entity_id, after=after, names_after=names_after
            )
        if result is None:
            raise MemoryNotFound(entity_id)
        return result

    def memory_stats(self, actor, user_id, *, count_only=False):
        from oam.db.inspection_memory_links import memory_stats

        with self.pool.connection() as connection:
            authority = self._authorize(connection, actor, user_id, "memory:read")
            return memory_stats(
                connection,
                authority,
                count_only=count_only,
                enable_causal=not count_only
                and read_memory_settings(connection).apply(self.config).index.enable_causal_graph,
            )

    def memory_links(self, actor, user_id, *, unit_ids):
        from oam.db.inspection_memory_links import memory_links

        with self.pool.connection() as connection:
            authority = self._authorize(connection, actor, user_id, "memory:read")
            config = read_memory_settings(connection).apply(self.config)
            return memory_links(
                connection,
                authority,
                unit_ids=unit_ids,
                enable_causal=config.index.enable_causal_graph,
            )

    def entity_graph(self, actor, user_id, *, query=""):
        from oam.db.inspection_entities import entity_graph

        with self.pool.connection() as connection:
            authority = self._authorize(connection, actor, user_id, "memory:read")
            return entity_graph(connection, authority, query=query)

    def search_evidence(
        self, actor: RequestActor, user_id: str, *, query: str, after: str | None, limit: int
    ) -> dict:
        with self.pool.connection() as connection:
            authority = self._authorize(connection, actor, user_id, "memory:read")
            return SourceInspector().search_evidence(
                connection, authority, query=query, after=after, limit=limit
            )

    def list_memories(
        self,
        actor: RequestActor,
        user_id: str,
        *,
        after: str | None,
        memory_type: MemoryType | None = None,
        category: MemoryCategory | None = None,
        source_role: MemorySourceRole | None = None,
        source_id: str | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> dict:
        with self.pool.connection() as connection:
            authority = self._authorize(connection, actor, user_id, "memory:read")
            return SourceInspector().list_memories(
                connection,
                authority,
                after=after,
                memory_type=memory_type,
                **({"category": category} if category is not None else {}),
                source_role=source_role,
                source_id=source_id,
                limit=limit,
                offset=offset,
            )

    def get_memory(
        self, actor: RequestActor, user_id: str, memory_id: str, *, kind: MemoryKind
    ) -> dict:
        with self.pool.connection() as connection:
            authority = self._authorize(connection, actor, user_id, "memory:read")
            result = SourceInspector().get_memory(connection, authority, memory_id, kind=kind)
        if result is None:
            raise MemoryNotFound(memory_id)
        return result

    def delete_memory(self, actor: RequestActor, user_id: str, memory_id: str) -> dict:
        with self.pool.connection() as connection:
            authority = self._authorize(connection, actor, user_id, "source:delete")
            receipt = RemovalRepository().remove(
                connection,
                authority,
                target_kind="memory",
                target_id=memory_id,
                attempts_remaining=self.config.retry.max_attempts,
            )
        return receipt.as_dict()

    def delete_insight(self, actor: RequestActor, user_id: str, insight_id: str) -> dict:
        with self.pool.connection() as connection:
            authority = self._authorize(connection, actor, user_id, "source:delete")
            receipt = RemovalRepository().remove(
                connection,
                authority,
                target_kind="insight",
                target_id=insight_id,
                attempts_remaining=self.config.retry.max_attempts,
            )
        return receipt.as_dict()

    def get_evidence(self, actor: RequestActor, user_id: str, source_id: str) -> dict:
        with self.pool.connection() as connection:
            authority = self._authorize(connection, actor, user_id, "memory:read")
            result = SourceInspector().get_interaction(connection, authority, source_id)
        if result is None:
            raise SourceNotFound(source_id)
        return result

    def report_citations(
        self, actor: RequestActor, user_id: str, trace_id: str, unit_ids: list[str]
    ) -> dict:
        with self.pool.connection() as connection:
            authority = self._authorize(connection, actor, user_id, "memory:read")
            self._authorize(connection, actor, user_id, "memory:append")
            return record_citations(
                connection, authority, trace_id, unit_ids, self.config.trace.content_retention_days
            )

    def get_trace(self, actor: RequestActor, user_id: str, trace_id: str) -> dict:
        with self.pool.connection() as connection:
            authority = self._authorize(connection, actor, user_id, "debug:read")
            try:
                reader = self._authorize(connection, actor, user_id, "memory:read")
            except AuthorizationFailed:
                pass  # Debug-only grants can still inspect the original recording.
            else:
                authority = replace(
                    authority, capabilities=authority.capabilities | reader.capabilities
                )
            return TraceRepository(
                content_retention_days=self.config.trace.content_retention_days
            ).get(connection, authority, trace_id)

    def replay(self, actor: RequestActor, user_id: str, body: ReplayRequest) -> dict:
        with self.pool.connection() as connection:
            authority = self._authorize(connection, actor, user_id, "debug:read")
            return TraceRepository(
                content_retention_days=self.config.trace.content_retention_days
            ).replay(connection, authority, body.trace_id, body.mode)

    def diff_traces(self, actor: RequestActor, user_id: str, before: str, after: str) -> dict:
        with self.pool.connection() as connection:
            authority = self._authorize(connection, actor, user_id, "debug:read")
            return TraceRepository(
                content_retention_days=self.config.trace.content_retention_days
            ).diff(connection, authority, before, after)

    def create_export(self, actor: RequestActor, user_id: str) -> dict:
        with self.pool.connection() as connection:
            authority = self._authorize(connection, actor, user_id, "export:read")
            config = read_memory_settings(connection).with_profile(self.config)
            return ExportRepository(config).create(
                connection,
                authority,
                export_id=f"export_{secrets.token_hex(16)}",
                retention_hours=self.config.export.retention_hours,
            )

    def get_export(self, actor: RequestActor, user_id: str, export_id: str) -> dict:
        with self.pool.connection() as connection:
            authority = self._authorize(connection, actor, user_id, "export:read")
            return ExportRepository(self.config).get_manifest(connection, authority, export_id)

    def get_export_part(
        self, actor: RequestActor, user_id: str, export_id: str, index: int
    ) -> bytes:
        with self.pool.connection() as connection:
            authority = self._authorize(connection, actor, user_id, "export:read")
            return ExportRepository(self.config).get_part(connection, authority, export_id, index)

    def get_export_original(
        self, actor: RequestActor, user_id: str, export_id: str, index: int
    ) -> tuple[bytes, str]:
        with self.pool.connection() as connection:
            authority = self._authorize(connection, actor, user_id, "export:read")
            return ExportRepository(self.config).get_original(
                connection, authority, export_id, index
            )

    def search_many(self, actor: RequestActor, user_id: str, request: SearchManyRequest) -> dict:
        from oam.api.search import search_many

        authority, request, config = self._prepare_recall(actor, user_id, request)
        recall = self._recall_service(config)
        return search_many(
            config,
            request,
            lambda child, deadline: recall.search(authority, child, deadline_at=deadline),
        )

    def decompose_and_search(
        self, actor: RequestActor, user_id: str, request: SearchRequest
    ) -> dict:
        from oam.api.search import decompose_and_search

        authority, request, config = self._prepare_recall(actor, user_id, request)
        recall = self._recall_service(config)
        return decompose_and_search(
            config,
            request,
            lambda child, deadline: recall.search(authority, child, deadline_at=deadline),
            self.models,
        )

    def _recall_service(self, config: OAMConfig):
        from oam.retrieval.service import RecallService

        return RecallService(
            config,
            self.pool,
            self.models,
            generation_id=index_generation(self.config, os.environ),
            pdf_companions=self._pdf_companions,
        )

    def create_collection(self, actor: RequestActor, user_id: str) -> bool:
        """Register a new standalone user without creating credentials or content."""
        if not isinstance(actor, (StandaloneAccess, InspectorAccess)):
            raise AuthorizationFailed
        with self.pool.connection() as connection, connection.transaction():
            # Registration accepts existing users for first-write callers. Keep the
            # absence check and registration on one snapshot for create-only semantics.
            connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            principal = self._authenticate(connection, actor)
            if isinstance(principal, StandaloneAccess):
                tenant_id = "default"
            elif isinstance(principal, InspectorAccess) or principal.role == "administrator":
                tenant_id = principal.tenant_id
            else:
                raise AuthorizationFailed
            key = (tenant_id, user_id)
            connection.execute(SET_USER_CONTEXT_SQL, key)
            if connection.execute(
                "SELECT 1 FROM users WHERE tenant_id=%s AND user_id=%s", key
            ).fetchone():
                return False
            try:
                self._register_collection(connection, tenant_id, user_id)
            except SerializationFailure:
                # A concurrent insert won the unique user ID during registration.
                return False
        return True

    def create_user(self, actor: str, user_id: str) -> dict:
        """Create a personal collection and return its first user key after commit."""
        issued = issue_credential()
        credential_id = f"key_{secrets.token_hex(12)}"
        try:
            with self.pool.connection() as connection, connection.transaction():
                connection.execute(
                    "SELECT oam_create_user_with_key(%s,%s,%s,%s)",
                    (digest_secret(actor), user_id, credential_id, issued.digest),
                )
        except InvalidAuthorizationSpecification as exc:
            raise AuthenticationFailed from exc
        except InsufficientPrivilege as exc:
            raise AuthorizationFailed from exc
        except UniqueViolation as exc:
            raise ValueError("user_id already exists") from exc
        return {"user_id": user_id, "credential_id": credential_id, "secret": issued.secret}

    def list_users(
        self,
        actor: str | InspectorAccess | None,
        *,
        limit: int,
        offset: int,
        last_write_at_gte: datetime | None,
    ) -> UserListResponse:
        try:
            with self.pool.connection() as connection:
                if actor is None:
                    row = connection.execute(
                        "SELECT oam_list_local_users(%s,%s,%s)", (limit, offset, last_write_at_gte)
                    ).fetchone()
                else:
                    digest = (
                        actor.root_digest
                        if isinstance(actor, InspectorAccess)
                        else digest_secret(actor)
                    )
                    row = connection.execute(
                        "SELECT oam_list_users(%s,%s,%s,%s)",
                        (digest, limit, offset, last_write_at_gte),
                    ).fetchone()
        except InvalidAuthorizationSpecification as exc:
            raise AuthenticationFailed from exc
        except InsufficientPrivilege as exc:
            raise AuthorizationFailed from exc
        if row is None:
            raise RuntimeError("user listing returned no result")
        return UserListResponse.model_validate(row[0] | {"limit": limit, "offset": offset})

    def _authorize_interaction(self, connection, actor, user_id, body, *, new_source=True):
        authority = self._authorize_intake(
            connection, actor, user_id, "memory:append", new_source=new_source
        )
        if any(message.resource_refs for message in body.messages):
            reader = self._authorize(connection, actor, user_id, "memory:read")
            authority = replace(
                authority, capabilities=authority.capabilities | reader.capabilities
            )
        return authority

    def append_conversation_turn(
        self, actor: RequestActor, user_id: str, body: ConversationTurnAppend, idempotency_key: str
    ) -> ConversationTurnReceipt:
        with self.pool.connection() as connection:
            authority = self._authorize_interaction(connection, actor, user_id, body)
            return append_turn(connection, authority, self.config, body, idempotency_key)

    def conversation_turn_status(
        self, actor: RequestActor, user_id: str, turn_id: str, *, withdraw: bool = False
    ) -> ConversationTurnStatus:
        with self.pool.connection() as connection:
            capability = "source:delete" if withdraw else "memory:read"
            authority = self._authorize(connection, actor, user_id, capability)
            return turn_status(connection, authority, turn_id, withdraw=withdraw)

    def resource_collection(
        self,
        actor,
        user_id,
        *,
        collection_id=None,
        content=None,
        idempotency_key=None,
        operation_id=None,
        remote_request=None,
        cloud_package=False,
        indexing_mode: ResourceIndexingMode | None = None,
        preflight=False,
    ):
        from oam.resources.collection_imports import (
            accept_archive,
            accept_cloud_package,
            accept_remote,
            collection_status,
        )

        with self.pool.connection() as connection:
            if operation_id:
                authority = self._authorize(connection, actor, user_id, "memory:read")
                return collection_status(connection, authority, operation_id)
            authority = self._authorize_intake(
                connection, actor, user_id, "resource:write", preflight=preflight
            )
            if preflight:
                return {}
            if remote_request is not None:
                return accept_remote(
                    connection,
                    authority,
                    self.config,
                    collection_id,
                    remote_request,
                    idempotency_key,
                    indexing_mode=indexing_mode,
                )
            accept = accept_cloud_package if cloud_package else accept_archive
            return accept(
                connection,
                authority,
                self.config,
                collection_id,
                content,
                idempotency_key,
                indexing_mode=indexing_mode,
            )

    def retain(
        self,
        actor: RequestActor,
        body,
        idempotency_key: str,
        *,
        content: bytes | None = None,
        media_type: str | None = None,
        filename: str | None = None,
        images: list[tuple[str, bytes]] | None = None,
        expected_active_version: int | None = None,
    ) -> dict:
        """Freeze the caller payload, then let admission assign immutable source revisions."""
        if isinstance(body, RetainInteraction):
            command = interaction_command(
                self.config,
                os.environ,
                body,
                idempotency_key=idempotency_key,
                expected_active_version=expected_active_version,
            )
            with self.pool.connection() as connection:
                authority = self._authorize_interaction(
                    connection,
                    actor,
                    body.user_id,
                    body,
                    new_source=expected_active_version is None,
                )
                receipt = SourceRepository().accept(
                    connection,
                    authority,
                    command,
                    max_pending_per_user=self.config.queue.max_pending_per_user,
                    indexing_config=self.config,
                )
                return self._retain_response(connection, authority, receipt)

        # Keep existing request hashes replayable, and generated IDs out of the caller hash.
        omitted = {
            name
            for name in ("labels", "title", "document_id", "passage_prefix", "indexing_mode")
            if getattr(body, name) is None
        }
        pdf_markdown_method = (
            body.pdf_markdown_method if isinstance(body, RetainOriginalDocument) else None
        )
        if pdf_markdown_method is None:
            omitted.add("pdf_markdown_method")
        if isinstance(body, RetainFileDocument) and body.cloud_source is None:
            omitted.add("cloud_source")
        caller = body.model_dump(mode="json", exclude=omitted)
        if body.update_mode == "append" and body.document_id is None:
            raise ValueError("append requires an existing document ID")
        if expected_active_version is not None:
            caller = {**caller, "expected_active_version": expected_active_version}
        identifier = secrets.token_hex(16)
        metadata_fields = {
            name: caller.get(name)
            for name in ("source_created_at", "source_updated_at", "reference_timezone")
        }
        source_id = body.document_id or f"res_{identifier}"
        default_filename = body.document_id or "document"
        if isinstance(body, RetainTextDocument):
            body.validate_limits(self.config)
            original, stored_media_type = body.text.encode(), ResourceMediaType.TEXT.value
            stored_filename = default_filename
        elif isinstance(body, RetainURLDocument):
            stored_media_type = body.media_type
            metadata_fields["source_url"] = safe_source_url(body.url)
            filename = url_filename(body.url)
            if "\x00" in filename:
                raise ValueError("URL filename must not contain NUL")
            stored_filename = filename or default_filename
        else:
            if not isinstance(body, RetainFileDocument) or content is None:
                raise ValueError("document original is required")
            if not content or len(content) > self.config.resource.max_bytes:
                raise ValueError("document exceeds byte limit or is empty")
            stored_filename = filename or default_filename
            original = content
            # Probing can start an external decoder. Check the target scope before that work.
            with self.pool.connection() as connection:
                self._authorize_intake(
                    connection,
                    actor,
                    body.user_id,
                    "resource:write",
                    new_source=body.document_id is None,
                    preflight=True,
                )
            stored_media_type = upload_media_type(content, stored_filename, media_type).value
        markdown_images = ()
        if images:
            if (
                not isinstance(body, RetainFileDocument)
                or stored_media_type != ResourceMediaType.TEXT
                or not stored_filename.lower().endswith(tuple(MARKDOWN_SUFFIXES))
            ):
                raise ValueError("image attachments require a Markdown upload")
            markdown_images = validate_images(original, images, self.config.resource)
            caller["markdown_images"] = {
                image.path: hashlib.sha256(image.content).hexdigest() for image in markdown_images
            }
        if isinstance(body, RetainURLDocument):
            request_bytes = json.dumps(
                caller, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            ).encode()
        else:
            request_bytes = (
                json.dumps(
                    {
                        "request": caller,
                        "media_type": stored_media_type,
                        "filename": stored_filename,
                    },
                    sort_keys=True,
                    separators=(",", ":"),
                    ensure_ascii=False,
                ).encode()
                + b"\\0"
                + original
            )
        request_hash = hashlib.sha256(request_bytes).digest()
        image_blocked = "image" not in self.config.resource.library_modalities and (
            stored_media_type.startswith("image/") or bool(markdown_images)
        )

        def check_upload_policy() -> None:
            if image_blocked:
                raise ValueError("Image uploads are disabled for this Library.")

        # Honor earlier receipts before fetching or applying a changed server default.
        if isinstance(body, RetainURLDocument):
            with self.pool.connection() as connection:
                authority = self._authorize_intake(
                    connection,
                    actor,
                    body.user_id,
                    "resource:write",
                    new_source=body.document_id is None,
                    preflight=True,
                )
                config = (
                    read_library_settings(connection, authority, allow_missing=True).apply(
                        self.config
                    )
                    if pdf_markdown_method == "vlm" and body.indexing_mode is None
                    else self.config
                )
                conflicting_method = (
                    pdf_markdown_method == "vlm"
                    and (body.indexing_mode or config.resource.indexing_mode) == "light"
                )
                prior = SourceRepository().find_idempotent(
                    connection,
                    authority,
                    operation_kind="index_resource",
                    idempotency_key=idempotency_key,
                    request_hash=request_hash,
                    max_pending_per_user=None
                    if conflicting_method or image_blocked
                    else self.config.queue.max_pending_per_user,
                )
                if prior is not None:
                    return self._retain_response(connection, authority, prior)
            check_upload_policy()
            if conflicting_method:
                raise ValueError("light indexing does not support pdf_markdown_method=vlm")
            original = self.url_fetcher(
                body.url,
                body.media_type,
                max_bytes=self.config.resource.max_bytes,
                timeout_seconds=self.config.resource.url_fetch_timeout_seconds,
            )
        content_hash = hashlib.sha256(original).hexdigest()

        def prepare_resource(command: AcceptSource, config: OAMConfig) -> AcceptSource:
            check_upload_policy()
            indexing_mode = body.indexing_mode or config.resource.indexing_mode
            method = pdf_markdown_method
            if indexing_mode == "light" and method == "vlm":
                raise ValueError("light indexing does not support pdf_markdown_method=vlm")
            if stored_media_type == ResourceMediaType.PDF:
                method = method or config.resource.inherited_pdf_method(indexing_mode)
            elif method is not None:
                raise ValueError("pdf_markdown_method requires a PDF original")
            accepted_resource = AcceptedEvidenceResource(
                resource_id=source_id,
                indexing_mode=indexing_mode,
                media_type=stored_media_type,
                filename=stored_filename,
                cloud_source=body.cloud_source if isinstance(body, RetainFileDocument) else None,
                file_upload=isinstance(body, (RetainFileDocument, RetainURLDocument))
                and (
                    stored_media_type == ResourceMediaType.TEXT
                    or (
                        stored_media_type in {ResourceMediaType.PNG, ResourceMediaType.JPEG}
                        and self.config.resource_page_embeddings_enabled
                    )
                ),
                byte_length=len(original),
                sha256=content_hash,
                temporal_annotations=body.temporal_annotations,
                pdf_parser=(
                    self.config.resource.pdf_parser
                    if stored_media_type == ResourceMediaType.PDF
                    else "builtin"
                ),
                **metadata_fields,
            )
            omitted = {"cloud_source"} if accepted_resource.cloud_source is None else set()
            if accepted_resource.pdf_parser == "builtin":
                omitted.add("pdf_parser")
            if not accepted_resource.file_upload:
                omitted.add("file_upload")
            metadata = accepted_resource.model_dump_json(exclude=omitted)
            title = command.title
            if body.document_id is None and title is None and indexing_mode == "light":
                if isinstance(body, RetainTextDocument):
                    preview = body.text.lstrip()[:MAX_RESOURCE_TITLE_CHARS].splitlines()[0]
                    title = preview.replace("\x00", "").strip() or source_id
                else:
                    title = filename_title(filename, source_id)
            return replace(command, content_text=metadata, pdf_markdown_method=method, title=title)

        with self.pool.connection() as connection:
            authority = self._authorize_intake(
                connection,
                actor,
                body.user_id,
                "resource:write",
                new_source=body.document_id is None,
            )
            receipt = SourceRepository().accept(
                connection,
                authority,
                AcceptSource(
                    source_id=source_id,
                    source_version=1 if body.document_id is None else None,
                    input_role="evidence_resource",
                    resource_type="evidence",
                    media_type=stored_media_type,
                    original_bytes=original,
                    evidence_id=f"envelope_{identifier}",
                    content_text=None,
                    learning_eligible=False,
                    operation_id=f"op_{identifier}",
                    operation_kind="index_resource",
                    schema_version=1,
                    idempotency_key=idempotency_key,
                    request_hash=request_hash,
                    work_unit_id=f"work_{identifier}",
                    stage="index_source",
                    generation_id=index_generation(self.config, os.environ),
                    attempts_remaining=self.config.retry.max_attempts,
                    expected_active_version=expected_active_version,
                    update_mode=body.update_mode,
                    max_bytes=self.config.resource.max_bytes,
                    labels=body.labels,
                    title=body.title,
                    require_existing=body.document_id is not None,
                    markdown_images=markdown_images,
                    passage_prefix=body.passage_prefix,
                ),
                max_pending_per_user=self.config.queue.max_pending_per_user,
                indexing_config=self.config,
                prepare_resource=prepare_resource,
            )
            return self._retain_response(connection, authority, receipt)

    def revise_resource(
        self,
        actor: RequestActor,
        user_id: str,
        resource_id: str,
        body: RetainTextDocument | RetainURLDocument | RetainFileDocument,
        idempotency_key: str,
        expected_version: int,
        **upload,
    ) -> dict:
        if body.user_id != user_id or body.document_id not in (None, resource_id):
            raise PermissionError("resource identity does not match the authorized path")
        if body.update_mode != "replace":
            raise ValueError("Resource revision requires replace")
        return self.retain(
            actor,
            body.model_copy(update={"document_id": resource_id}),
            idempotency_key,
            expected_active_version=expected_version,
            **upload,
        )

    def delete_source(
        self,
        actor: RequestActor,
        user_id: str,
        source_id: str,
        *,
        resource_only: bool,
        expected_input_role: str | None = None,
    ) -> dict:
        from oam.db.sources import SourceRepository

        with self.pool.connection() as connection:
            authority = self._authorize(connection, actor, user_id, "source:delete")
            receipt = SourceRepository().delete(
                connection,
                authority,
                source_id=source_id,
                resource_only=resource_only,
                expected_input_role=expected_input_role,
                operation_id=f"op_{secrets.token_hex(16)}",
                work_unit_id=f"work_{secrets.token_hex(16)}",
                attempts_remaining=self.config.retry.max_attempts,
            )
        return {
            "source_id": receipt.source_id,
            "status": "excluded",
            "excluded_versions": list(receipt.excluded_versions),
            "policy_epoch": receipt.policy_epoch,
            "cleanup_operation_id": receipt.cleanup_operation_id,
            "cleanup_status": receipt.cleanup_status,
        }

    def _retain_response(self, connection, authority, receipt: AcceptanceReceipt) -> dict:
        with connection.transaction():
            cursor = connection.cursor()
            bind_user(cursor, authority)
            cursor.execute(
                "SELECT source_id,source_version FROM operations "
                "WHERE tenant_id=%s AND user_id=%s AND operation_id=%s",
                (authority.tenant_id, authority.user_id, receipt.operation_id),
            )
            source = cursor.fetchone()
        if source is None:
            raise RuntimeError("accepted operation is unavailable")
        return {
            "operation_id": receipt.operation_id,
            "source_id": source[0],
            "revision": source[1],
            "accepted_seq": receipt.accepted_seq,
            "reused": receipt.reused,
            "readiness": {"accepted": True},
        }

    def retain_profile_data(
        self,
        actor: RequestActor,
        user_id: str,
        body: ProfileDataRequest,
        idempotency_key: str,
        *,
        expected_version: int | None,
    ) -> dict:
        with self.pool.connection() as connection:
            authority = self._authorize_intake(
                connection, actor, user_id, "resource:write", new_source=expected_version is None
            )
            # Preserve non-finite numbers for validation. JSON mode converts them to null.
            resource = body.model_dump(exclude_none=True)
            # Exact fields are a deterministic read view of the active original.
            # Validate all mappings before atomic source-version activation.
            map_profile_data(resource, resource_version=1)
            original = json.dumps(
                resource, sort_keys=True, ensure_ascii=False, separators=(",", ":")
            ).encode()
            if len(original) > self.config.resource.max_bytes:
                raise ValueError("Profile Data exceeds byte limit")
            request_hash = hashlib.sha256(
                json.dumps(
                    {"resource": resource, "expected_version": expected_version},
                    sort_keys=True,
                    ensure_ascii=False,
                    separators=(",", ":"),
                ).encode()
            ).digest()
            identifier = secrets.token_hex(16)
            receipt = SourceRepository().accept(
                connection,
                authority,
                AcceptSource(
                    source_id=body.profile_data_id,
                    source_version=None,
                    input_role="profile_resource",
                    resource_type="profile",
                    media_type="application/json",
                    original_bytes=original,
                    evidence_id=f"envelope_{identifier}",
                    content_text=None,
                    learning_eligible=False,
                    operation_id=f"op_{identifier}",
                    operation_kind="index_profile_resource",
                    schema_version=1,
                    idempotency_key=idempotency_key,
                    request_hash=request_hash,
                    work_unit_id=f"work_{identifier}",
                    stage="index_source",
                    generation_id=index_generation(self.config, os.environ),
                    attempts_remaining=self.config.retry.max_attempts,
                    expected_active_version=expected_version,
                    max_bytes=self.config.resource.max_bytes,
                ),
                max_pending_per_user=self.config.queue.max_pending_per_user,
            )
            return self._retain_response(connection, authority, receipt)

    def list_credentials(
        self, actor: str, *, limit: int, after: str | None
    ) -> CredentialListResponse:
        with self.pool.connection() as connection:
            return self._administration.list(
                connection, digest_secret(actor), limit=limit, after=after
            )

    def issue_credential(
        self, actor: str, request: CredentialIssueRequest
    ) -> CredentialIssuedResponse:
        with self.pool.connection() as connection:
            issued = self._administration.issue(connection, digest_secret(actor), request)
        return issued

    def revoke_credential(self, actor: str, credential_id: str) -> CredentialRevokedResponse:
        with self.pool.connection() as connection:
            digest = self._administration.revoke(connection, digest_secret(actor), credential_id)
        if digest is not None:
            self._credential_cache.invalidate(bytes(digest))
        return CredentialRevokedResponse(
            credential_id=credential_id,
            revocation_effective_by=datetime.now(UTC)
            + timedelta(seconds=self.config.auth.cache_ttl_seconds),
        )

    def get(self, actor: RequestActor, user_id: str, operation_id: str) -> OperationRecord:
        with self.pool.connection() as connection:
            authority = self._authorize(connection, actor, user_id, "memory:read")
            record = self._operations.get(connection, authority, operation_id)
        if record is None:
            raise OperationNotFound(operation_id)
        return record

    def _authorize_operation_mutation(self, connection, actor, user_id: str, operation_id: str):
        from oam.db.pdf_renditions import PDF_CONVERSION_CAPABILITIES, PDF_CONVERSION_KIND

        try:
            authority = self._authorize(connection, actor, user_id, "memory:append")
        except AuthorizationFailed:
            authority = self._authorize(connection, actor, user_id, "resource:write")
        with connection.transaction():
            bind_user(connection.cursor(), authority)
            result = connection.execute(
                "SELECT kind FROM operations WHERE tenant_id=%s AND user_id=%s AND operation_id=%s",
                (authority.tenant_id, authority.user_id, operation_id),
            ).fetchone()
        if result == (PDF_CONVERSION_KIND,):
            self._authorize(connection, actor, user_id, "memory:read")
            resource_authority = (
                authority
                if authority.allows("resource:write")
                else self._authorize(connection, actor, user_id, "resource:write")
            )
            return replace(resource_authority, capabilities=PDF_CONVERSION_CAPABILITIES)
        if not authority.allows("memory:append"):
            raise AuthorizationFailed
        return authority

    def cancel(self, actor: RequestActor, user_id: str, operation_id: str) -> OperationRecord:
        with self.pool.connection() as connection:
            authority = self._authorize_operation_mutation(connection, actor, user_id, operation_id)
            record = self._operations.cancel(connection, authority, operation_id)
            if record.kind == "refresh_profile":
                # Append permits cancellation, but reading the saved request needs read access.
                try:
                    self._authorize(connection, actor, user_id, "memory:read")
                except AuthorizationFailed:
                    return replace(record, stage_state={})
            if record.kind == "import_collection":
                from oam.resources.collection_imports import cancel_collection_children

                cancel_collection_children(connection, authority, operation_id)
            return record

    def retry(
        self,
        actor: RequestActor,
        user_id: str,
        operation_id: str,
        idempotency_key: str,
    ) -> OperationRecord:
        request_hash = hashlib.sha256(
            f"operation-retry\0{user_id}\0{operation_id}\0{idempotency_key}".encode()
        ).digest()
        with self.pool.connection() as connection:
            authority = self._authorize_operation_mutation(connection, actor, user_id, operation_id)
            bind_user(connection.cursor(), authority)
            parent = connection.execute(
                "SELECT 1 FROM operations WHERE tenant_id=%s AND user_id=%s AND operation_id=%s "
                "AND kind='import_collection'",
                (authority.tenant_id, authority.user_id, operation_id),
            ).fetchone()
            if parent:
                self._authorize(connection, actor, user_id, "resource:write")
            managed_candidate = connection.execute(
                "SELECT 1 FROM resource_candidates c JOIN resource_collection_members m "
                "ON (m.tenant_id,m.user_id,m.child_operation_id)="
                "(c.tenant_id,c.user_id,c.operation_id) "
                "WHERE c.tenant_id=%s AND c.user_id=%s AND c.operation_id=%s",
                (authority.tenant_id, authority.user_id, operation_id),
            ).fetchone()
            if managed_candidate:
                from oam.operations.repository import RetryRequiresPlanning

                raise RetryRequiresPlanning("retry the parent collection import operation")
            record = self._operations.retry(
                connection,
                authority,
                original_operation_id=operation_id,
                new_operation_id=f"op_{secrets.token_hex(12)}",
                idempotency_key=idempotency_key,
                request_hash=request_hash,
                attempts_remaining=self.config.retry.max_attempts,
                max_pending_per_user=self.config.queue.max_pending_per_user,
            )

            if record.kind == "import_collection":
                from oam.resources.collection_imports import clone_collection_retry

                clone_collection_retry(connection, authority, operation_id, record.operation_id)
            return record

    def recover(self, actor: RequestActor, user_id: str, operation_id: str) -> OperationRecord:
        with self.pool.connection() as connection:
            authority = self._authorize(connection, actor, user_id, "source:delete")
            return self._operations.recover_removal(
                connection,
                authority,
                operation_id,
                attempts_remaining=self.config.retry.max_attempts,
                max_pending_per_user=self.config.queue.max_pending_per_user,
            )

    def reconcile(
        self,
        actor: RequestActor,
        user_id: str,
        operation_id: str,
        request: ReconcileAttemptRequest,
    ) -> OperationRecord:
        with self.pool.connection() as connection:
            authority = self._authorize(
                connection,
                actor,
                user_id,
                "operation:reconcile",
            )
            read_authority = self._authorize(connection, actor, user_id, "memory:read")
            self._operations.reconcile_attempt(
                connection,
                authority,
                operation_id=operation_id,
                work_unit_id=request.work_unit_id,
                attempt_id=request.attempt_id,
                owner_id=request.owner_id,
                fence=request.fence,
                disposition=request.disposition,
                response_ref=request.response_ref,
                usage=request.usage,
            )
            record = self._operations.get(connection, read_authority, operation_id)
        if record is None:
            raise OperationNotFound(operation_id)
        return record

    def _authenticate(self, connection, actor: RequestActor):
        if isinstance(actor, InspectorAccess):
            principal = self._auth.lookup_credential(connection, actor.root_digest)
            if (
                principal is None
                or principal.role != "administrator"
                or principal.tenant_id != actor.tenant_id
            ):
                raise AuthenticationFailed
            return actor
        if isinstance(actor, StandaloneAccess):
            if actor.bearer is None:
                if connection.execute("SELECT oam_is_unkeyed()").fetchone()[0] is not True:
                    raise AuthenticationFailed
                return actor
            principal = self._auth.lookup_credential(connection, digest_secret(actor.bearer))
            if principal is None:
                raise AuthenticationFailed
            return principal
        digest = digest_secret(actor)
        principal = self._credential_cache.get(digest)
        if principal is None:
            lookup = self._credential_cache.begin_lookup(digest)
            principal = self._auth.lookup_credential(connection, digest)
            if principal is None:
                raise AuthenticationFailed
            self._credential_cache.store(lookup, principal)
        return principal

    def _authorize_intake(
        self, connection, actor, user_id, capability, *, new_source=True, preflight=False
    ):
        if not isinstance(actor, StandaloneAccess) or not new_source:
            return self._authorize(connection, actor, user_id, capability)
        if preflight:
            # The user becomes visible only when a write is accepted.
            with connection.transaction(force_rollback=True):
                return self._authorize(connection, actor, user_id, capability, create_user=True)
        return self._authorize(connection, actor, user_id, capability, create_user=True)

    def _authorize(
        self,
        connection,
        actor: RequestActor,
        user_id: str,
        capability: str,
        *,
        create_user: bool = False,
    ):
        principal = self._authenticate(connection, actor)
        if isinstance(principal, InspectorAccess):
            principal = self._collection_principal(
                connection, principal.tenant_id, user_id, "inspector", create_user=False
            )
        elif isinstance(principal, StandaloneAccess):
            principal = self._collection_principal(
                connection, "default", user_id, "standalone-local", create_user=create_user
            )
        elif isinstance(actor, StandaloneAccess) and principal.role == "administrator":
            principal = self._collection_principal(
                connection,
                principal.tenant_id,
                user_id,
                principal.credential_id,
                create_user=create_user,
            )
        try:
            from oam.api.request_logging import capture_authority

            return capture_authority(
                self._auth.authorize_user(
                    connection,
                    principal,
                    user_id=user_id,
                    capability=capability,
                )
            )
        except UserDenied as exc:
            raise AuthorizationFailed from exc

    @staticmethod
    def _register_collection(connection, tenant_id, user_id):
        try:
            registered = connection.execute(
                "SELECT oam_register_asserted_user(%s,%s)", (tenant_id, user_id)
            ).fetchone()[0]
        except UniqueViolation as exc:
            raise AuthorizationFailed from exc
        if not registered:
            raise AuthorizationFailed

    @classmethod
    def _collection_principal(cls, connection, tenant_id, user_id, credential_id, *, create_user):
        if create_user:
            cls._register_collection(connection, tenant_id, user_id)
        return AuthenticatedPrincipal(
            credential_id=credential_id,
            tenant_id=tenant_id,
            principal_id=f"user:{user_id}",
            role="user",
            expires_at=None,
        )
