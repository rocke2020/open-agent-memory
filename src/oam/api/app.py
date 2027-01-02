import asyncio
import hashlib
import json
import logging
import os
import re
from collections.abc import Callable, Coroutine
from contextlib import asynccontextmanager
from hmac import compare_digest
from html import escape
from importlib.resources import files
from ipaddress import ip_address
from pathlib import Path
from time import monotonic
from typing import Annotated, Any, Literal, TypeVar
from uuid import uuid4

import psycopg
from fastapi import (
    APIRouter,
    FastAPI,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
    status,
)
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from starlette._utils import get_route_path
from starlette.background import BackgroundTasks
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.formparsers import MultiPartException

from oam import __version__
from oam.api import inspector_session
from oam.api.admission import RETRY_AFTER_SECONDS, RequestAdmissionMiddleware
from oam.api.runtime import (
    APIRuntime,
    AuthenticationFailed,
    AuthorizationFailed,
    DatabaseRuntime,
    RecallInputLimitExceeded,
)
from oam.auth.administration import (
    CredentialAdministrationDenied,
    CredentialAuthenticationFailed,
    CredentialPrincipalUnavailable,
)
from oam.auth.credentials import digest_secret
from oam.auth.modes import (
    MAX_INSPECTOR_LOGIN_BYTES,
    InspectorAccess,
    RequestActor,
    StandaloneAccess,
)
from oam.capacity import CapacityUnavailable
from oam.config import (
    PUBLIC_PROFILE_PACKING,
    ConfigurationError,
    ModelCapability,
    OAMConfig,
    load_config,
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
from oam.contracts.memory import (
    MAX_MEMORY_OFFSET,
    MAX_MEMORY_PAGE_SIZE,
    MEMORY_KIND_BY_TYPE,
    MemoryCategory,
    MemorySourceRole,
    MemoryType,
)
from oam.contracts.memory_settings import (
    LibrarySettingsPatch,
    MemorySettingsPatch,
    RetrievalSettingsPatch,
)
from oam.contracts.operations import (
    OperationError,
    OperationReadiness,
    OperationResponse,
    OperationStatus,
    ReconcileAttemptRequest,
)
from oam.contracts.profile import (
    ProfileCreate,
    ProfileDataRequest,
    ProfileGenerateRequest,
    ProfileHistoryPage,
    ProfilePolicyPatch,
    ProfileRefreshRequest,
    SavedProfilePolicyPatch,
)
from oam.contracts.resources import (
    MAX_RESOURCE_LABELS,
    PdfConversionRequest,
    ResourceLabel,
    ResourceLabelsRequest,
    ResourceTitleRequest,
)
from oam.contracts.retain import (
    RETAIN_JSON,
    RecallRequest,
    RetainFileDocument,
    RetainInteraction,
    RetainTextDocument,
    RetainURLDocument,
    UserRequest,
)
from oam.contracts.search import SearchManyRequest, SearchRequest
from oam.contracts.users import (
    USER_LIST_DEFAULT_LIMIT,
    USER_LIST_MAX_LIMIT,
    USER_LIST_MAX_OFFSET,
    LastWriteFilter,
    UserListResponse,
)
from oam.db.conversation_batching import (
    ConversationMessageTooLarge,
    ConversationTurnTransferred,
    ConversationTurnUnavailable,
)
from oam.db.inspection import INSPECTION_PAGE_SIZE, MemoryNotFound, SourcePolicyChanged
from oam.db.memory_settings import MemorySettingsConflict, MemorySettingsInvalid
from oam.db.migrations import migrate_before_api_start
from oam.db.pdf_renditions import PdfReplacementConflict
from oam.db.queue_admission import QueueAdmissionFull
from oam.db.sources import IdempotencyConflict, SourceNotFound, SourceVersionConflict
from oam.debug.traces import TraceNotFound
from oam.exports.repository import ExportNotFound, ExportPolicyChanged
from oam.governance.removal import RemovalNotFound
from oam.indexing.identity import index_generation
from oam.models.bindings import ModelBindingResolutionError, resolve_model_binding
from oam.operations.repository import (
    AttemptOwnershipMismatch,
    OperationIdempotencyConflict,
    OperationNotCancellable,
    OperationNotFound,
    OperationNotRetryable,
    OperationRecord,
    RemovalRecoveryConflict,
    RetryRequiresPlanning,
    RetryRequiresReconciliation,
)
from oam.operations.state import OperationStatus as StoredOperationStatus
from oam.profiles.generation import (
    ProfileGenerationChanged,
    ProfileGenerationDeadlineExceeded,
    ProfileGenerationUnavailable,
)
from oam.profiles.scheduling import ProfileAlreadyExists, ProfileRefreshInProgress
from oam.profiles.service import ProfileInputsNotReady, ProfileNotFound, ProfileRefreshUnresolved
from oam.resources.audio import AUDIO_CLIP_MS
from oam.resources.pdf import PDF_READER_MAX_FIGURES
from oam.resources.types import PdfFigureOutOfRange, PdfPageOutOfRange
from oam.resources.url_fetch import ResourceFetchUnavailable
from oam.retrieval.service import RecallUnavailable
from oam.startup import inspector_key, validate_model_environment
from oam.workers.runner import WorkerRunner

CSP = "; ".join(
    [
        "default-src 'self'",
        "script-src 'self'",
        "style-src 'self'",
        "connect-src 'self'",
        "img-src 'self' data: blob:",
        "media-src 'self' blob:",
        "object-src 'none'",
        "base-uri 'none'",
        "frame-ancestors 'none'",
    ]
)
PUBLIC_LIMIT_SECTIONS = (
    "resource",
    "api",
    "chunk",
    "extraction",
    "search",
    "index",
    "recall",
    "profile",
    "planner",
    "request",
    "model",
    "retry",
    "worker",
    "lease",
    "auth",
    "ingest",
    "queue",
    "provider",
    "user",
    "trace",
    "evidence",
    "audit",
    "export",
    "backup",
)


JSONBody = TypeVar("JSONBody", bound=BaseModel)

VLM_PUBLIC_ROLES = ("extraction", "insights", "abstract", "profile", "planner")


def _text_retrieval_route_sha256(config: OAMConfig) -> str | None:
    """Identify providers that can receive a text query or Resource during retrieval."""
    roles = ["embedding", "reranker"]
    # A collection may select Normal recall even when the deployment defaults to Fast.
    if config.resource_page_embeddings_enabled and config.resource.page_decision_enabled:
        roles.append("decision")
    routes = {}
    for role in roles:
        try:
            binding = resolve_model_binding(config.models, role, os.environ)
        except ModelBindingResolutionError:
            return None
        if binding is not None:
            routes[role] = (binding.protocol, binding.endpoint, binding.model)
    payload = json.dumps(routes, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode()).hexdigest()


def _public_model_summary(
    config: OAMConfig, roles: tuple[str, ...], *, include_modalities: bool = False
) -> dict[str, Any] | None:
    for role in roles:
        if config.models.binding_for(role) is None:
            continue
        try:
            binding = resolve_model_binding(config.models, role, os.environ)
        except ModelBindingResolutionError:
            return None
        if binding is not None:
            summary: dict[str, Any] = {"model": binding.model, "protocol": binding.protocol}
            if include_modalities:
                summary["modalities"] = [
                    "text",
                    *(
                        ["image"]
                        if ModelCapability.IMAGE_EMBEDDINGS in binding.capabilities
                        else []
                    ),
                ]
            return summary
    return None


OPERATOR_MEMORY_SETTINGS = "/v1/operator/memory-settings"
OPERATOR_MONITORING = "/v1/operator/monitoring"
OPERATOR_ROUTES = {OPERATOR_MEMORY_SETTINGS, OPERATOR_MONITORING}


class EvidenceSearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(default="", max_length=1024, pattern=r"^[^\x00]*$")
    limit: int = Field(default=INSPECTION_PAGE_SIZE, strict=True, ge=1, le=MAX_MEMORY_PAGE_SIZE)
    after: str | None = Field(default=None, min_length=1, max_length=256, pattern=r"^[^\x00]+$")


class MemoryCitationsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    trace_id: str = Field(min_length=1, max_length=256, pattern=r"^[^\x00\s]+$")
    unit_ids: list[
        Annotated[str, StringConstraints(min_length=1, max_length=512, pattern=r"^[^\x00\s]+$")]
    ] = Field(min_length=1, max_length=200)


class MemoryLinksRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    unit_ids: list[
        Annotated[str, StringConstraints(min_length=1, max_length=512, pattern=r"\S")]
    ] = Field(max_length=200)


def _unavailable() -> None:
    raise HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail={"code": "CapabilityUnavailable", "retryable": False},
    )


def create_app(
    config_path: str | Path,
    *,
    runtime: APIRuntime | None = None,
    bind_host: str = "127.0.0.1",
) -> FastAPI:
    resolved = load_config(config_path)
    configured_root = os.environ.get(resolved.config.auth.root_key_env)
    if configured_root == "":
        raise ConfigurationError("configured root key cannot be empty")
    auth_mode = resolved.config.auth.mode
    web_key = inspector_key(resolved.config, os.environ)
    web_login: inspector_session.InspectorLogin | None = None
    owned_runtime: DatabaseRuntime | None = None
    if runtime is None:
        dsn = os.environ.get(resolved.config.database.api_dsn_env)
        if dsn:
            owned_runtime = DatabaseRuntime.from_dsn(resolved.config, dsn)
            runtime = owned_runtime
    settings_runtime = runtime if isinstance(runtime, DatabaseRuntime) else None
    operator_key = os.environ.get("OAM_OPERATOR_API_KEY", "").strip().encode()
    if operator_key and len(operator_key) < 32:
        raise ConfigurationError("OAM_OPERATOR_API_KEY must be at least 32 bytes")
    settings_administrator = resolved.config.auth.memory_settings_administrator
    operator_enabled = bool(settings_runtime and (operator_key or settings_administrator))

    def matches_operator_key(bearer: str | None) -> bool:
        return bool(operator_key and bearer and compare_digest(operator_key, bearer.encode()))

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        nonlocal web_login
        try:
            if owned_runtime is not None:
                if resolved.config.database.migrate_on_startup:
                    migrate_before_api_start(resolved.config)
                owned_runtime.open()
                if configured_root is not None:
                    root = owned_runtime.active_credential(configured_root)
                    if root is None or root.role != "administrator":
                        raise ConfigurationError(
                            "configured root key is not active in this database"
                        )
                    if web_key is not None:
                        if owned_runtime.active_credential(web_key.decode().strip()) is not None:
                            raise ConfigurationError(
                                "OAM_WEB_ACCESS_KEY must be separate from API credentials"
                            )
                        web_login = inspector_session.InspectorLogin(
                            web_key, InspectorAccess(digest_secret(configured_root), root.tenant_id)
                        )
                if auth_mode == "standalone":
                    stored_mode = owned_runtime.choose_auto_auth_mode()
                    app.state.auth_mode = "none" if stored_mode == "none" else "shared_key"
                elif auth_mode is None and configured_root is None:
                    app.state.auth_mode = owned_runtime.choose_auto_auth_mode()
                    if app.state.auth_mode == "none" and not _is_loopback_bind(bind_host):
                        raise ConfigurationError(
                            "automatic keyless access requires a loopback bind"
                        )
                if app.state.auth_mode != "none" and not owned_runtime.has_active_root():
                    raise ConfigurationError("authentication mode requires an active root key")
            if resolved.config.worker.embedded_enabled:
                app.state.worker = WorkerRunner.from_environment(resolved.config)
                app.state.worker.start()
            yield
        finally:
            web_login = None
            if app.state.worker is not None:
                await asyncio.to_thread(app.state.worker.shutdown)
            if owned_runtime is not None:
                owned_runtime.close()

    app = FastAPI(
        title="Open Agent Memory",
        version=resolved.config.contract_version,
        lifespan=lifespan,
    )
    app.state.resolved_config = resolved
    app.state.runtime = runtime
    # Until database-backed startup has resolved standalone, require a credential.
    app.state.auth_mode = "shared_key" if auth_mode == "standalone" else "api_key"
    app.state.worker = None
    app.add_middleware(RequestAdmissionMiddleware, runtime=runtime)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        # Invalid schema strings or numbers may themselves be impossible to echo as JSON.
        for error in exc.errors():
            if tuple(error["loc"]) in {
                ("body", "evidence_packing"),
                ("body", "profile_evidence_packing"),
            }:
                return JSONResponse(
                    status_code=422,
                    content={"detail": {"code": "InvalidRequest", "message": error["msg"]}},
                )
            if error["type"] != "extra_forbidden" and tuple(error["loc"][:2]) == (
                "body",
                "response_schema",
            ):
                return JSONResponse(
                    status_code=422,
                    content={
                        "detail": {"code": "InvalidRequest", "message": "Invalid response_schema"}
                    },
                )
        return await request_validation_exception_handler(request, exc)

    @app.middleware("http")
    async def request_boundary(request: Request, call_next):
        request.state.request_id = f"req_{uuid4().hex}"
        bearer_secret = _bearer_secret(request.headers.get("authorization"))
        mode = app.state.auth_mode
        path = get_route_path(request.scope)
        requires_bearer = _requires_bearer(path)
        admin_route = _is_admin_route(path)
        local_directory = mode == "none" and request.method == "GET" and path == "/v1/users"
        operator_authenticated = matches_operator_key(bearer_secret)
        inspector = request.headers.get("x-oam-inspector")
        if web_login is not None and requires_bearer and "authorization" not in request.headers:
            directory = (request.method, path) in {
                ("GET", "/v1/users"),
                ("POST", "/v1/collections"),
            }
            collection = path.startswith("/v1/users/") and not admin_route
            if not web_login.valid(request.cookies.get(inspector_session.COOKIE, "")):
                response = inspector_session.denied(401)
            elif not (directory or collection or path in ("/v1/recall", "/v1/retain")):
                response = inspector_session.denied(403)
            else:
                request.state.actor = web_login.access
                response = await call_next(request)
            response.headers["Cache-Control"] = "private, no-store"
        elif path.rstrip("/") in OPERATOR_ROUTES:
            if not operator_enabled:
                response = JSONResponse(
                    {"detail": {"code": "CapabilityUnavailable", "retryable": False}},
                    status_code=503,
                )
            elif not operator_authenticated and (
                bearer_secret is None or settings_administrator is None
            ):
                response = JSONResponse(
                    {"detail": {"code": "AuthenticationFailed", "retryable": False}},
                    status_code=401,
                )
            else:
                response = await call_next(request)
            response.headers["Cache-Control"] = "no-store"
        elif operator_authenticated and requires_bearer:
            response = JSONResponse(
                {"detail": {"code": "AuthenticationFailed", "retryable": False}},
                status_code=401,
            )
        elif mode == "none" and admin_route and not local_directory:
            response = JSONResponse(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                content={"detail": {"code": "CapabilityUnavailable", "retryable": False}},
            )
        elif requires_bearer and mode != "none" and bearer_secret is None:
            response = JSONResponse(
                status_code=status.HTTP_401_UNAUTHORIZED,
                content={
                    "detail": {
                        "code": "AuthenticationRequired",
                        "retryable": False,
                    }
                },
            )
        else:
            actor: RequestActor | None = None if local_directory else bearer_secret
            personal = web_login is not None and inspector == "personal"
            if (
                requires_bearer
                and not admin_route
                and mode in ("none", "shared_key")
                and not personal
            ):
                actor = StandaloneAccess(bearer_secret if mode == "shared_key" else None)
            request.state.actor = actor
            response = await call_next(request)
        response.headers["X-Request-ID"] = request.state.request_id
        response.headers["OAM-Contract-Version"] = resolved.config.contract_version
        return response

    @app.middleware("http")
    async def log_requests(request: Request, call_next):
        import logging
        from time import perf_counter

        from starlette.concurrency import run_in_threadpool

        from oam.api.request_logging import metadata

        state = {}
        token = metadata.set(state)
        started = perf_counter()
        response = None
        try:
            response = await call_next(request)
            return response
        finally:
            metadata.reset(token)
            route = request.scope.get("route")
            template = getattr(route, "path", "")
            authority = state.get("authority")
            if (
                authority is not None
                and template.startswith("/v1/")
                and not template.endswith("/request-logs")
            ):
                record = {
                    "request_id": getattr(request.state, "request_id", ""),
                    "operation": request.method + " " + template,
                    "status": response.status_code if response is not None else 500,
                    "duration_ms": (perf_counter() - started) * 1000,
                    "error_code": state.get("error_code")
                    if response is not None
                    else "InternalError",
                    "operation_id": state.get("operation_id"),
                }

                async def persist_record():
                    try:
                        await run_in_threadpool(runtime.record_request, authority, record)
                    except Exception:
                        logging.getLogger("uvicorn.error").warning(
                            "request_log_write_failed request_id=%s", record["request_id"]
                        )

                if response is None:
                    await persist_record()
                else:
                    background = BackgroundTasks()
                    if response.background is not None:
                        background.add_task(response.background)
                    background.add_task(persist_record)
                    response.background = background

    @app.get("/v1/users/{user_id}/request-logs", tags=["Inspection"])
    def request_logs(
        request: Request,
        user_id: str,
        operation: str | None = None,
        errors_only: bool = False,
        request_id: str | None = None,
        after: str | None = None,
        limit: int = Query(default=50, ge=1, le=500),
        offset: int = Query(default=0, ge=0, le=MAX_MEMORY_OFFSET),
        status_code: int | None = Query(default=None, ge=100, le=599),
    ):
        return _content_call(
            lambda: _require_runtime(runtime).list_request_logs(
                request.state.actor,
                user_id,
                operation=operation,
                errors_only=errors_only,
                request_id=request_id,
                after=after,
                limit=limit,
                offset=offset,
                status_code=status_code,
            )
        )

    @app.get("/v1/users/{user_id}/entities", tags=["Inspection"])
    def entities(request: Request, user_id: str, query: str = "", after: str | None = None):
        return _content_call(
            lambda: _require_runtime(runtime).list_entities(
                request.state.actor, user_id, query=query, after=after
            )
        )

    @app.get("/v1/users/{user_id}/memory-stats", tags=["Inspection"])
    def memory_stats(request: Request, user_id: str, count_only: bool = False) -> dict:
        return _content_call(
            lambda: _require_runtime(runtime).memory_stats(
                request.state.actor, user_id, count_only=count_only
            )
        )

    @app.post(
        "/v1/users/{user_id}/memory-links",
        tags=["Inspection"],
        openapi_extra={
            "requestBody": {
                "required": True,
                "content": {"application/json": {"schema": MemoryLinksRequest.model_json_schema()}},
            }
        },
    )
    async def memory_links(request: Request, user_id: str):
        bounded, over_limit = _bounded_request(request, resolved.config.api.max_request_bytes)
        try:
            body = MemoryLinksRequest.model_validate_json(await bounded.body())
        except (MultiPartException, StarletteHTTPException) as exc:
            if over_limit():
                raise HTTPException(413, detail={"code": "RequestTooLarge"}) from exc
            raise
        except ValueError as exc:
            raise HTTPException(422, detail={"code": "InvalidMemoryLinksRequest"}) from exc
        return await run_in_threadpool(
            lambda: _content_call(
                lambda: _require_runtime(runtime).memory_links(
                    request.state.actor, user_id, unit_ids=body.unit_ids
                )
            )
        )

    @app.get("/v1/users/{user_id}/entities/graph", tags=["Inspection"])
    def entity_graph(request: Request, user_id: str, query: str = ""):
        return _content_call(
            lambda: _require_runtime(runtime).entity_graph(
                request.state.actor, user_id, query=query
            )
        )

    @app.get("/v1/users/{user_id}/entities/{entity_id}/memories", tags=["Inspection"])
    def entity_memories(
        request: Request,
        user_id: str,
        entity_id: str,
        after: str | None = None,
        names_after: str | None = None,
    ):
        return _content_call(
            lambda: _require_runtime(runtime).get_entity_memories(
                request.state.actor, user_id, entity_id, after=after, names_after=names_after
            )
        )

    @app.get("/health/live", tags=["Health"])
    async def liveness() -> dict[str, str]:
        return {"status": "alive", "contract_version": resolved.config.contract_version}

    @app.get("/health/ready", tags=["Health"])
    async def readiness(response: Response) -> dict[str, Any]:
        missing = sorted(resolved.config.required_unbound_roles())
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        worker = app.state.worker
        worker_running = worker is not None and worker.healthy
        payload = {
            "ready": False,
            "database": "not_configured",
            "conversation_batching": {"supported": settings_runtime is not None, "enabled": False},
            "schema": "unchecked",
            "missing_required_roles": missing,
            "embedded_worker_running": (
                worker_running if resolved.config.worker.embedded_enabled else None
            ),
            "reason": (
                "embedded_worker_unavailable"
                if resolved.config.worker.embedded_enabled and not worker_running
                else "core_only"
            ),
        }
        probe = getattr(runtime, "readiness", None)
        if probe is not None:
            payload.update(await run_in_threadpool(probe))
            if payload["database"] != "connected" or payload["schema"] != "current":
                return payload
        capacity = getattr(runtime, "capacity", None)
        if capacity is not None:
            try:
                state = await run_in_threadpool(capacity.status)
            except (psycopg.Error, CapacityUnavailable):
                payload["reason"] = "capacity_unavailable"
                return payload
            else:
                payload["capacity"] = state
                if (
                    state["llm_unknown"] >= resolved.config.provider.llm_concurrency
                    or state["embedding_unknown"] >= resolved.config.provider.embedding_concurrency
                ):
                    payload["reason"] = "model_capacity_blocked"
                    return payload
        if probe is None:
            return payload
        if payload["missing_required_roles"]:
            payload["reason"] = "model_configuration_invalid"
            return payload
        try:
            validate_model_environment(resolved.config, os.environ)
        except ConfigurationError:
            payload["reason"] = "model_configuration_invalid"
            return payload
        if resolved.config.worker.embedded_enabled and not worker_running:
            payload["reason"] = "embedded_worker_unavailable"
            return payload
        if resolved.config.worker.embedded_enabled and not await run_in_threadpool(
            worker.databases_ready
        ):
            payload["reason"] = "worker_database_unavailable"
            return payload
        payload.pop("reason", None)
        payload["ready"] = True
        response.status_code = status.HTTP_200_OK
        return payload

    @app.get("/v1/capabilities", tags=["Capabilities"])
    def capabilities(response: Response) -> dict[str, Any]:
        response.headers["Cache-Control"] = "no-store"
        config = (
            settings_runtime.effective_capability_config() if settings_runtime else resolved.config
        )
        limits = {
            section: getattr(config, section).model_dump(mode="json")
            for section in PUBLIC_LIMIT_SECTIONS
        }
        limits["profile"] = _public_profile_settings(limits["profile"])
        limits["resource"].pop("asr_api_key_env")
        limits["resource"].pop("asr_endpoint_env")
        limits["auth"] = config.auth.model_dump(
            mode="json", exclude={"mode", "root_key_env", "memory_settings_administrator"}
        )
        limits["database"] = {
            "api_pool_max": config.database.api_pool_max,
            "indexing_concurrency": config.database.indexing_concurrency,
        }
        return {
            "contract_version": config.contract_version,
            "config_sha256": resolved.sha256,
            "auth_mode": app.state.auth_mode,
            "index_generation_id": index_generation(resolved.config, os.environ),
            "text_retrieval_route_sha256": _text_retrieval_route_sha256(config),
            "limits": limits,
            "models": {
                "vlm": _public_model_summary(config, VLM_PUBLIC_ROLES),
                "embedding": _public_model_summary(config, ("embedding",), include_modalities=True),
            },
            "export_format_versions": [1],
            "conversation_batching": {
                "supported": settings_runtime is not None,
                "default_capture": settings_runtime is not None,
                "enabled": settings_runtime is not None
                and config.ingest.conversation_batching.enabled,
            },
            "features": {
                "python_sdk": False,
                "fast_recall": True,
                "normal_recall": True,
                "deep_recall": True,
                "batch_recall": True,
                "resource_backed_facts": settings_runtime is not None,
                "resource_update_order": settings_runtime is not None,
                "planner": config.models.binding_for("planner") is not None,
                "profiles": runtime is not None and config.profile.enabled,
                "inspector": True,
                "inspector_web_login": web_login is not None,
                "operator_memory_settings": operator_enabled,
                "administrator_memory_settings": settings_runtime is not None
                and settings_administrator is not None,
                "source_lifecycle": True,
                "recorded_debug": True,
                "portable_export": True,
            },
        }

    class MemorySettingsRoute(APIRoute):
        def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
            handle = super().get_route_handler()

            async def authorize(request: Request) -> Response:
                # Apply the HTTP admission limit before a database lookup, and verify the
                # administrator before FastAPI receives and parses the request body.
                if get_route_path(request.scope) not in OPERATOR_ROUTES:
                    raise HTTPException(404, headers={"Cache-Control": "no-store"})
                if not operator_enabled:
                    _unavailable()
                bearer = _bearer_secret(request.headers.get("authorization"))
                authorized = matches_operator_key(bearer)
                if (
                    not authorized
                    and bearer is not None
                    and settings_runtime is not None
                    and settings_administrator is not None
                ):
                    try:
                        authorized = await run_in_threadpool(
                            settings_runtime.has_active_administrator,
                            bearer,
                            settings_administrator,
                        )
                    except psycopg.Error as exc:
                        raise HTTPException(
                            503,
                            detail={"code": "CapacityUnavailable", "retryable": True},
                            headers={"Retry-After": str(RETRY_AFTER_SECONDS)},
                        ) from exc
                if not authorized:
                    raise HTTPException(
                        401,
                        detail={"code": "AuthenticationFailed", "retryable": False},
                        headers={"Cache-Control": "no-store"},
                    )
                return await handle(request)

            return authorize

    settings_router = APIRouter(route_class=MemorySettingsRoute)

    @settings_router.get(OPERATOR_MONITORING, tags=["Operator"])
    def get_operator_monitoring() -> dict:
        assert settings_runtime is not None
        try:
            with settings_runtime.pool.connection() as connection, connection.transaction():
                connection.execute("SET LOCAL statement_timeout = '3000ms'")
                row = connection.execute("SELECT oam_operator_monitoring()").fetchone()
                if row is None:
                    raise RuntimeError("Deployment monitoring row is missing")
                return row[0]
        except psycopg.Error as exc:
            raise HTTPException(
                503,
                detail={"code": "MonitoringUnavailable", "retryable": True},
                headers={"Retry-After": str(RETRY_AFTER_SECONDS)},
            ) from exc

    @settings_router.get(OPERATOR_MEMORY_SETTINGS, tags=["Operator"])
    def get_memory_settings() -> dict:
        assert settings_runtime is not None
        return settings_runtime.get_memory_settings()

    @settings_router.patch(OPERATOR_MEMORY_SETTINGS, tags=["Operator"])
    def update_memory_settings(request: Request, body: MemorySettingsPatch) -> dict:
        assert settings_runtime is not None
        started = monotonic()
        try:
            result = settings_runtime.update_memory_settings(body)
        except MemorySettingsConflict as exc:
            raise HTTPException(409, detail={"code": "MemorySettingsConflict"}) from exc
        except MemorySettingsInvalid as exc:
            raise HTTPException(
                422,
                detail={"code": "InvalidRequest", "reason": str(exc)},
            ) from exc
        logging.getLogger("uvicorn.error").info(
            "memory_settings_saved request_id=%s revision=%d fields=%s duration_ms=%.1f",
            request.state.request_id,
            result["revision"],
            ",".join(sorted(body.model_fields_set - {"expected_revision"})),
            (monotonic() - started) * 1000,
        )
        return result

    app.include_router(settings_router)

    @app.api_route("/ui/session", methods=["POST", "DELETE"], include_in_schema=False)
    async def web_session(request: Request) -> Response:
        _check_content_length(request, MAX_INSPECTOR_LOGIN_BYTES)
        response = await inspector_session.exchange(request, web_login)
        response.headers["Cache-Control"] = "private, no-store"
        return response

    @app.get("/ui/", response_class=HTMLResponse, include_in_schema=False)
    def inspector() -> HTMLResponse:
        web = files("oam.web")
        page = web.joinpath("index.html").read_text(encoding="utf-8")
        page = page.replace("__OAM_VERSION__", escape(__version__), 1)
        page = page.replace("__OAM_AUTH_MODE__", escape(app.state.auth_mode), 1)
        # A local update can change the Inspector without changing the package version.
        for name in re.findall(r'"/ui/([\w-]+\.(?:js|css))"', page):
            revision = hashlib.sha256(web.joinpath(name).read_bytes()).hexdigest()[:16]
            page = page.replace(f'"/ui/{name}"', f'"/ui/{name}?v={revision}"')
        return HTMLResponse(
            page,
            headers={"Content-Security-Policy": CSP, "Cache-Control": "private, no-store"},
        )

    @app.get("/ui/styles.css", include_in_schema=False)
    async def inspector_styles() -> Response:
        return Response(
            files("oam.web").joinpath("styles.css").read_text(encoding="utf-8"),
            media_type="text/css",
            headers={"Content-Security-Policy": CSP},
        )

    @app.get("/ui/oam-logo.svg", include_in_schema=False)
    async def inspector_logo() -> Response:
        return Response(
            files("oam.web").joinpath("oam-logo.svg").read_text(encoding="utf-8"),
            media_type="image/svg+xml",
            headers={"Content-Security-Policy": CSP},
        )

    @app.get("/ui/app.js", include_in_schema=False)
    @app.get("/ui/locales.js", include_in_schema=False)
    @app.get("/ui/memory-constellation.js", include_in_schema=False)
    @app.get("/ui/entity-graph.js", include_in_schema=False)
    async def inspector_script(request: Request) -> Response:
        name = request.url.path.rsplit("/", 1)[-1]
        return Response(
            files("oam.web").joinpath(name).read_text(encoding="utf-8"),
            media_type="text/javascript",
            headers={"Content-Security-Policy": CSP},
        )

    @app.get("/ui/{user_id}", response_class=HTMLResponse, include_in_schema=False)
    def inspector_user(user_id: str) -> HTMLResponse:
        if not user_id.strip():
            raise HTTPException(status_code=404)
        return inspector()

    from oam.api.resource_collections import register_collection_routes

    register_collection_routes(app, runtime, resolved.config)
    _register_reserved_routes(app, runtime, resolved.config)
    # These endpoints dispatch their own bounded bodies; publish their tagged
    # schemas explicitly for OpenAPI clients.
    definitions = RETAIN_JSON.json_schema(ref_template="#/components/schemas/{model}")["$defs"]
    schemas = app.openapi().setdefault("components", {}).setdefault("schemas", {})
    schemas.update(definitions)
    schemas["ProfileDataRequest"] = ProfileDataRequest.model_json_schema(
        ref_template="#/components/schemas/{model}"
    )
    conversation_schema = ConversationTurnAppend.model_json_schema(
        ref_template="#/components/schemas/{model}"
    )
    schemas.update(conversation_schema.pop("$defs"))
    schemas["ConversationTurnAppend"] = conversation_schema
    schemas["LibrarySettingsPatch"] = LibrarySettingsPatch.model_json_schema()
    schemas["RetrievalSettingsPatch"] = RetrievalSettingsPatch.model_json_schema()
    schemas["EvidenceTextResourceRequest"] = _resource_evidence_schema(RetainTextDocument)
    schemas["EvidenceURLResourceRequest"] = _resource_evidence_schema(RetainURLDocument)
    return app


def _resource_evidence_schema(model) -> dict:
    schema = model.model_json_schema(ref_template="#/components/schemas/{model}")
    schema.pop("$defs", None)
    schema["properties"].pop("user_id")
    schema["required"] = [name for name in schema["required"] if name != "user_id"]
    return schema


def _check_content_length(request: Request, limit: int) -> None:
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            length = int(declared)
            if length < 0:
                raise ValueError
        except ValueError as exc:
            raise HTTPException(400, detail={"code": "InvalidContentLength"}) from exc
        if length > limit:
            raise HTTPException(413, detail={"code": "RequestTooLarge"})


def _bounded_request(request: Request, limit: int) -> tuple[Request, Callable[[], bool]]:
    _check_content_length(request, limit)
    consumed = 0

    async def limited_receive():
        nonlocal consumed
        message = await request.receive()
        consumed += len(message.get("body", b""))
        if consumed > limit:
            raise MultiPartException("request exceeds byte limit")
        return message

    return Request(request.scope, receive=limited_receive), lambda: consumed > limit


def _register_reserved_routes(
    app: FastAPI,
    runtime: APIRuntime | None,
    config: OAMConfig,
) -> None:
    inspector_assets = {
        route.path
        for route in app.routes
        if isinstance(route, APIRoute)
        and "GET" in route.methods
        and route.path.startswith("/ui/")
        and not route.param_convertors
    }

    @app.post("/v1/collections", status_code=201, tags=["Inspection"])
    def create_collection(request: Request, body: UserRequest) -> UserRequest:
        """Create an empty standalone memory collection without issuing a key."""
        user_id = body.user_id
        if (
            user_id in {".", ".."}
            or re.search(r"[/\\\x00-\x1f]", user_id)
            or f"/ui/{user_id}" in inspector_assets
        ):
            raise HTTPException(422, detail={"code": "InvalidCollectionId"})
        created = _credential_call(
            lambda: _require_runtime(runtime).create_collection(request.state.actor, user_id)
        )
        if not created:
            raise HTTPException(409, detail={"code": "CollectionAlreadyExists"})
        return body

    @app.post("/v1/users", status_code=201, tags=["Administration"])
    def create_user(request: Request, body: UserRequest) -> dict:
        return _content_call(
            lambda: _require_runtime(runtime).create_user(request.state.actor, body.user_id)
        )

    @app.get(
        "/v1/users",
        tags=["Administration"],
        response_model=UserListResponse,
    )
    def list_users(
        request: Request,
        limit: int = Query(default=USER_LIST_DEFAULT_LIMIT, ge=1, le=USER_LIST_MAX_LIMIT),
        offset: int = Query(default=0, ge=0, le=USER_LIST_MAX_OFFSET),
        last_write_at_gte: LastWriteFilter = None,
    ) -> UserListResponse:
        return _credential_call(
            lambda: _require_runtime(runtime).list_users(
                request.state.actor,
                limit=limit,
                offset=offset,
                last_write_at_gte=last_write_at_gte,
            )
        )

    @app.put(
        "/v1/users/{user_id}/grants/{principal_id}",
        tags=["Administration"],
    )
    async def replace_user_grant(
        user_id: str,
        principal_id: str,
        body: dict[str, Any],
    ) -> None:
        _unavailable()

    @app.get("/v1/credentials", tags=["Administration"], response_model=CredentialListResponse)
    def list_credentials(
        request: Request, limit: int | None = Query(default=None, ge=1), after: str | None = None
    ) -> CredentialListResponse:
        selected_limit = config.auth.credential_page_size if limit is None else limit
        if selected_limit > config.auth.credential_page_size:
            raise HTTPException(
                status_code=422, detail={"code": "InputLimitExceeded", "retryable": False}
            )
        return _credential_call(
            lambda: _require_runtime(runtime).list_credentials(
                request.state.actor, limit=selected_limit, after=after
            )
        )

    @app.post(
        "/v1/credentials",
        status_code=201,
        tags=["Administration"],
        response_model=CredentialIssuedResponse,
    )
    def issue_credential(
        request: Request, body: CredentialIssueRequest
    ) -> CredentialIssuedResponse:
        return _credential_call(
            lambda: _require_runtime(runtime).issue_credential(request.state.actor, body)
        )

    @app.delete(
        "/v1/credentials/{credential_id}",
        tags=["Administration"],
        response_model=CredentialRevokedResponse,
    )
    def revoke_credential(request: Request, credential_id: str) -> CredentialRevokedResponse:
        return _credential_call(
            lambda: _require_runtime(runtime).revoke_credential(request.state.actor, credential_id)
        )

    @app.post(
        "/v1/retain",
        status_code=202,
        tags=["Retain"],
        openapi_extra={
            "requestBody": {
                "required": True,
                "content": {
                    "application/json": {
                        "schema": {
                            key: value
                            for key, value in RetainInteraction.model_json_schema(
                                ref_template="#/components/schemas/{model}"
                            ).items()
                            if key != "$defs"
                        }
                    }
                },
            }
        },
    )
    async def retain(
        request: Request,
        idempotency_key: str = Header(min_length=1),
    ) -> dict:
        await run_in_threadpool(
            lambda: _content_call(
                lambda: _require_runtime(runtime).authenticate(request.state.actor)
            )
        )
        bounded, over_limit = _bounded_request(request, config.api.max_request_bytes)
        try:
            if bounded.headers.get("content-type", "").startswith("multipart/form-data"):
                raise ValueError("interaction retain requires JSON")
            else:
                body = RetainInteraction.model_validate_json(await bounded.body())
                _validate_limits(body, config)
        except (MultiPartException, StarletteHTTPException) as exc:
            if over_limit():
                raise HTTPException(413, detail={"code": "RequestTooLarge"}) from exc
            raise
        except ValueError as exc:
            raise HTTPException(422, detail={"code": "InvalidRetainRequest"}) from exc
        return await run_in_threadpool(
            lambda: _content_call(
                lambda: _require_runtime(runtime).retain(request.state.actor, body, idempotency_key)
            )
        )

    @app.post(
        "/v1/users/{user_id}/conversation-turns",
        status_code=202,
        tags=["Retain"],
        openapi_extra={
            "requestBody": {
                "required": True,
                "content": {
                    "application/json": {
                        "schema": {"$ref": "#/components/schemas/ConversationTurnAppend"}
                    }
                },
            }
        },
    )
    async def append_conversation_turn(
        request: Request, user_id: str, idempotency_key: str = Header(min_length=1, max_length=256)
    ) -> ConversationTurnReceipt:
        await run_in_threadpool(
            lambda: _content_call(
                lambda: _require_runtime(runtime).authenticate(request.state.actor)
            )
        )
        bounded, over_limit = _bounded_request(request, config.api.max_request_bytes)
        try:
            body = ConversationTurnAppend.model_validate_json(await bounded.body())
        except (MultiPartException, StarletteHTTPException) as exc:
            if over_limit():
                raise HTTPException(413, detail={"code": "RequestTooLarge"}) from exc
            raise
        except ValueError as exc:
            raise HTTPException(422, detail={"code": "InvalidConversationTurn"}) from exc
        return await run_in_threadpool(
            lambda: _content_call(
                lambda: _require_runtime(runtime).append_conversation_turn(
                    request.state.actor, user_id, body, idempotency_key
                )
            )
        )

    @app.get("/v1/users/{user_id}/conversation-turns/{turn_id}", tags=["Retain"])
    def get_conversation_turn(
        request: Request, user_id: str, turn_id: str
    ) -> ConversationTurnStatus:
        return _content_call(
            lambda: _require_runtime(runtime).conversation_turn_status(
                request.state.actor, user_id, turn_id
            )
        )

    @app.delete("/v1/users/{user_id}/conversation-turns/{turn_id}", tags=["Retain"])
    def withdraw_conversation_turn(
        request: Request, user_id: str, turn_id: str
    ) -> ConversationTurnStatus:
        return _content_call(
            lambda: _require_runtime(runtime).conversation_turn_status(
                request.state.actor, user_id, turn_id, withdraw=True
            )
        )

    async def bounded_json_body(request: Request, model: type[JSONBody]) -> JSONBody:
        await run_in_threadpool(
            lambda: _content_call(
                lambda: _require_runtime(runtime).authenticate(request.state.actor)
            )
        )
        bounded, over_limit = _bounded_request(request, config.api.max_request_bytes)
        try:
            return model.model_validate_json(await bounded.body())
        except (MultiPartException, StarletteHTTPException) as exc:
            if over_limit():
                raise HTTPException(413, detail={"code": "RequestTooLarge"}) from exc
            raise
        except ValueError as exc:
            raise HTTPException(422, detail={"code": f"Invalid{model.__name__}"}) from exc

    @app.post(
        "/v1/users/{user_id}/profile-data",
        status_code=202,
        tags=["Profile Data"],
        openapi_extra={
            "requestBody": {
                "required": True,
                "content": {
                    "application/json": {
                        "schema": {"$ref": "#/components/schemas/ProfileDataRequest"}
                    }
                },
            }
        },
    )
    async def create_profile_data(
        request: Request,
        user_id: str,
        idempotency_key: str = Header(alias="Idempotency-Key", min_length=1),
    ) -> dict:
        body = await bounded_json_body(request, ProfileDataRequest)
        if "if-match" in request.headers:
            raise HTTPException(422, detail={"code": "InvalidProfileDataRequest"})
        return await run_in_threadpool(
            lambda: _content_call(
                lambda: _require_runtime(runtime).retain_profile_data(
                    request.state.actor, user_id, body, idempotency_key, expected_version=None
                )
            )
        )

    @app.get("/v1/users/{user_id}/profile-data", tags=["Profile Data"])
    def list_profile_data(request: Request, user_id: str, after: str | None = None) -> dict:
        return _content_call(
            lambda: _require_runtime(runtime).list_profile_data(
                request.state.actor, user_id, after=after
            )
        )

    @app.get("/v1/users/{user_id}/profile-data/{profile_data_id}", tags=["Profile Data"])
    def get_profile_data(request: Request, user_id: str, profile_data_id: str) -> dict:
        return _content_call(
            lambda: _require_runtime(runtime).get_profile_data(
                request.state.actor, user_id, profile_data_id
            )
        )

    @app.get("/v1/users/{user_id}/profile-data/{profile_data_id}/original", tags=["Profile Data"])
    def get_profile_data_original(request: Request, user_id: str, profile_data_id: str) -> Response:
        content, media_type = _content_call(
            lambda: _require_runtime(runtime).get_profile_data_original(
                request.state.actor, user_id, profile_data_id
            )
        )
        return Response(
            content=content,
            media_type=media_type,
            headers={
                "Content-Disposition": 'attachment; filename="original"',
                "X-Content-Type-Options": "nosniff",
            },
        )

    @app.put(
        "/v1/users/{user_id}/profile-data/{profile_data_id}",
        status_code=202,
        tags=["Profile Data"],
        openapi_extra={
            "requestBody": {
                "required": True,
                "content": {
                    "application/json": {
                        "schema": {"$ref": "#/components/schemas/ProfileDataRequest"}
                    }
                },
            }
        },
    )
    async def revise_profile_data(
        request: Request,
        user_id: str,
        profile_data_id: str,
        idempotency_key: str = Header(alias="Idempotency-Key", min_length=1),
        if_match: int = Header(alias="If-Match", ge=1),
    ) -> dict:
        await run_in_threadpool(
            lambda: _content_call(
                lambda: _require_runtime(runtime).preflight_revision(
                    request.state.actor,
                    user_id,
                    profile_data_id,
                    if_match,
                    idempotency_key,
                    input_role="profile_resource",
                )
            )
        )
        body = await bounded_json_body(request, ProfileDataRequest)
        if body.profile_data_id != profile_data_id:
            raise HTTPException(422, detail={"code": "InvalidProfileDataRevision"})
        return await run_in_threadpool(
            lambda: _content_call(
                lambda: _require_runtime(runtime).retain_profile_data(
                    request.state.actor, user_id, body, idempotency_key, expected_version=if_match
                )
            )
        )

    @app.delete(
        "/v1/users/{user_id}/profile-data/{profile_data_id}", status_code=202, tags=["Profile Data"]
    )
    def delete_profile_data(request: Request, user_id: str, profile_data_id: str) -> dict:
        return _content_call(
            lambda: _require_runtime(runtime).delete_source(
                request.state.actor,
                user_id,
                profile_data_id,
                resource_only=True,
                expected_input_role="profile_resource",
            )
        )

    @app.post(
        "/v1/users/{user_id}/resources",
        status_code=202,
        tags=["Resources"],
        openapi_extra={
            "requestBody": {
                "required": True,
                "content": {
                    "application/json": {
                        "schema": {
                            "oneOf": [
                                {"$ref": "#/components/schemas/EvidenceTextResourceRequest"},
                                {"$ref": "#/components/schemas/EvidenceURLResourceRequest"},
                            ]
                        }
                    },
                    "multipart/form-data": {
                        "schema": {
                            "type": "object",
                            "required": ["metadata", "original"],
                            "properties": {
                                "metadata": {
                                    "type": "string",
                                    "description": (
                                        "JSON with input_type=document, "
                                        "optional title, labels, passage_prefix, "
                                        "indexing_mode (light or generative), and "
                                        "pdf_markdown_method (local, vlm, or mineru) for PDF "
                                        "originals. OAM assigns the resource ID."
                                    ),
                                },
                                "original": {"type": "string", "format": "binary"},
                                "image": {
                                    "type": "array",
                                    "items": {"type": "string", "format": "binary"},
                                    "description": "Markdown images with relative filenames.",
                                },
                            },
                        }
                    },
                },
            }
        },
    )
    async def create_resource(
        request: Request,
        user_id: str,
        idempotency_key: str = Header(alias="Idempotency-Key", min_length=1),
        if_match: int | None = Header(default=None, alias="If-Match", ge=1),
    ) -> dict:
        await run_in_threadpool(
            lambda: _content_call(
                lambda: _require_runtime(runtime).authenticate(request.state.actor)
            )
        )
        bounded, over_limit = _bounded_request(request, config.api.max_request_bytes)
        upload = {}
        try:
            if bounded.headers.get("content-type", "").startswith("multipart/form-data"):
                async with bounded.form(
                    max_files=1 + config.resource.max_images, max_fields=1
                ) as form:
                    if if_match is not None:
                        raise ValueError("If-Match is unavailable for Evidence admission")
                    metadata = form.get("metadata")
                    if not isinstance(metadata, str):
                        raise ValueError("multipart Resource metadata must be JSON text")
                    wire = json.loads(metadata)
                    if not isinstance(wire, dict):
                        raise ValueError("Resource metadata must be an object")
                    if "user_id" in wire:
                        raise ValueError("Resource user_id belongs in the path")
                    body = RetainFileDocument.model_validate({**wire, "user_id": user_id})
                    upload = await _resource_upload(form, config)
            else:
                wire = json.loads(await bounded.body())
                if not isinstance(wire, dict) or "user_id" in wire:
                    raise ValueError("Resource body must be an object without user_id")
                if if_match is not None:
                    raise ValueError("If-Match is unavailable for Resource admission")
                body = RETAIN_JSON.validate_python({**wire, "user_id": user_id})
                if not isinstance(body, (RetainTextDocument, RetainURLDocument)):
                    raise ValueError("Resource input_type must be document or document_url")
                _validate_limits(body, config)
        except (MultiPartException, StarletteHTTPException) as exc:
            if over_limit():
                raise HTTPException(413, detail={"code": "RequestTooLarge"}) from exc
            raise
        except ValueError as exc:
            raise HTTPException(422, detail={"code": "InvalidResourceRequest"}) from exc
        return await run_in_threadpool(
            lambda: _content_call(
                lambda: _require_runtime(runtime).retain(
                    request.state.actor, body, idempotency_key, **upload
                )
            )
        )

    @app.get("/v1/users/{user_id}/resources", tags=["Resources"])
    def list_resources(
        request: Request,
        user_id: str,
        after: str | None = None,
        label: Annotated[list[ResourceLabel] | None, Query(max_length=MAX_RESOURCE_LABELS)] = None,
        q: Annotated[str, Query(max_length=1024, pattern=r"^[^\x00]*$")] = "",
        file_type: Literal["pdf", "text", "image", "audio", "other"] | None = None,
        status: Literal[
            StoredOperationStatus.ACCEPTED,
            StoredOperationStatus.RUNNING,
            StoredOperationStatus.SUCCEEDED,
            StoredOperationStatus.PARTIAL_FAILED,
            StoredOperationStatus.FAILED_TERMINAL,
            StoredOperationStatus.CANCELLED,
        ]
        | None = None,
    ) -> dict:
        return _content_call(
            lambda: _require_runtime(runtime).list_resources(
                request.state.actor,
                user_id,
                after=after,
                labels=label or [],
                query=q.strip(),
                file_type=file_type,
                status=status,
            )
        )

    @app.put(
        "/v1/users/{user_id}/resources/{resource_id}/labels",
        tags=["Resources"],
        openapi_extra={
            "requestBody": {
                "required": True,
                "content": {
                    "application/json": {
                        "schema": {"$ref": "#/components/schemas/ResourceLabelsRequest"}
                    }
                },
            }
        },
    )
    async def set_resource_labels(
        request: Request, user_id: str, resource_id: str
    ) -> ResourceLabelsRequest:
        body = await bounded_json_body(request, ResourceLabelsRequest)
        return await run_in_threadpool(
            lambda: _content_call(
                lambda: _require_runtime(runtime).set_resource_labels(
                    request.state.actor, user_id, resource_id, body.labels
                )
            )
        )

    @app.put(
        "/v1/users/{user_id}/resources/{resource_id}/title",
        tags=["Resources"],
        openapi_extra={
            "requestBody": {
                "required": True,
                "content": {
                    "application/json": {
                        "schema": {"$ref": "#/components/schemas/ResourceTitleRequest"}
                    }
                },
            }
        },
    )
    async def set_resource_title(
        request: Request, user_id: str, resource_id: str
    ) -> ResourceTitleRequest:
        body = await bounded_json_body(request, ResourceTitleRequest)
        return await run_in_threadpool(
            lambda: _content_call(
                lambda: _require_runtime(runtime).set_resource_title(
                    request.state.actor, user_id, resource_id, body.title
                )
            )
        )

    @app.get("/v1/users/{user_id}/resources/{resource_id}", tags=["Resources"])
    def get_resource(
        request: Request,
        user_id: str,
        resource_id: str,
        page: int | None = Query(default=None, ge=1),
        include_page_count: bool = False,
    ) -> dict:
        return _content_call(
            lambda: _require_runtime(runtime).get_resource(
                request.state.actor,
                user_id,
                resource_id,
                page=page,
                include_page_count=include_page_count,
            )
        )

    pdf_page_path = "/v1/users/{user_id}/resources/{resource_id}/pages/{page}"

    @app.get(pdf_page_path, tags=["Resources"])
    def get_pdf_page(
        request: Request,
        response: Response,
        user_id: str,
        resource_id: str,
        page: Annotated[int, Field(ge=1)],
        version: int = Query(ge=1, le=2147483647),
    ) -> dict:
        response.headers["Cache-Control"] = "private, no-store"
        return _content_call(
            lambda: _require_runtime(runtime).read_pdf_page(
                request.state.actor, user_id, resource_id, page, version
            )
        )

    @app.get(
        pdf_page_path + "/image",
        tags=["Resources"],
        response_class=Response,
        responses={200: {"content": {"image/png": {}}}},
    )
    def get_pdf_page_image(
        request: Request,
        user_id: str,
        resource_id: str,
        page: Annotated[int, Field(ge=1)],
        version: int = Query(ge=1, le=2147483647),
        figure: int | None = Query(default=None, ge=1, le=PDF_READER_MAX_FIGURES),
    ) -> Response:
        image = _content_call(
            lambda: _require_runtime(runtime).read_pdf_image(
                request.state.actor, user_id, resource_id, page, version, figure=figure
            )
        )
        return Response(
            image,
            media_type="image/png",
            headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-store"},
        )

    @app.post(
        pdf_page_path + "/conversions",
        include_in_schema=False,
        tags=["Resources"],
        status_code=202,
        responses={200: {"description": "Existing terminal conversion"}},
    )
    def request_pdf_conversion(
        request: Request,
        response: Response,
        user_id: str,
        resource_id: str,
        page: Annotated[int, Field(ge=1)],
        body: PdfConversionRequest,
        version: int = Query(ge=1, le=2147483647),
    ) -> dict:
        receipt = _content_call(
            lambda: _require_runtime(runtime).convert_pdf(
                request.state.actor, user_id, resource_id, page, version, body.method
            )
        )
        response.status_code = 202 if receipt["state"] == "pending" else 200
        return receipt

    @app.post(
        "/v1/users/{user_id}/resources/{resource_id}/conversions",
        tags=["Resources"],
        status_code=202,
        responses={200: {"description": "Existing terminal conversion"}},
    )
    def request_pdf_document_conversion(
        request: Request,
        response: Response,
        user_id: str,
        resource_id: str,
        body: PdfConversionRequest,
        version: int = Query(ge=1, le=2147483647),
    ) -> dict:
        receipt = _content_call(
            lambda: _require_runtime(runtime).convert_pdf(
                request.state.actor, user_id, resource_id, None, version, body.method
            )
        )
        response.status_code = 202 if receipt["state"] == "pending" else 200
        return receipt

    @app.get("/v1/users/{user_id}/resources/{resource_id}/original", tags=["Resources"])
    def get_resource_original(
        request: Request,
        user_id: str,
        resource_id: str,
        version: int | None = Query(default=None, ge=1),
        asset: str | None = Query(
            default=None, min_length=1, max_length=500, pattern=r"^[^\x00]+$"
        ),
        audio_start_ms: int | None = Query(default=None, ge=0, multiple_of=AUDIO_CLIP_MS),
    ) -> Response:
        if asset is not None and version is None:
            raise HTTPException(status_code=422, detail="asset opening requires version")
        if audio_start_ms is not None and (version is None or asset is not None):
            raise HTTPException(
                status_code=422, detail="audio opening requires version without asset"
            )
        options = {}
        if version is not None:
            options["version"] = version
        if asset is not None:
            options["asset"] = asset
        if audio_start_ms is not None:
            options["audio_start_ms"] = audio_start_ms
        content, media_type = _content_call(
            lambda: _require_runtime(runtime).get_resource_original(
                request.state.actor, user_id, resource_id, **options
            )
        )
        filename = "clip.wav" if audio_start_ms is not None else "original"
        return Response(
            content=content,
            media_type=media_type,
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "X-Content-Type-Options": "nosniff",
            },
        )

    @app.put("/v1/users/{user_id}/resources/{resource_id}", status_code=202, tags=["Resources"])
    async def revise_resource(
        request: Request,
        user_id: str,
        resource_id: str,
        idempotency_key: str = Header(alias="Idempotency-Key", min_length=1),
        if_match: int = Header(alias="If-Match", ge=1),
    ) -> dict:
        await run_in_threadpool(
            lambda: _content_call(
                lambda: _require_runtime(runtime).preflight_revision(
                    request.state.actor, user_id, resource_id, if_match, idempotency_key
                )
            )
        )
        body, upload = await _parse_retain_request(request, config)
        if not isinstance(body, (RetainTextDocument, RetainURLDocument, RetainFileDocument)):
            raise HTTPException(422, detail={"code": "InvalidResourceRevision"})
        return await run_in_threadpool(
            lambda: _content_call(
                lambda: _require_runtime(runtime).revise_resource(
                    request.state.actor,
                    user_id,
                    resource_id,
                    body,
                    idempotency_key,
                    if_match,
                    **upload,
                )
            )
        )

    @app.delete("/v1/users/{user_id}/resources/{resource_id}", status_code=202, tags=["Resources"])
    def delete_resource(request: Request, user_id: str, resource_id: str) -> dict:
        return _content_call(
            lambda: _require_runtime(runtime).delete_source(
                request.state.actor,
                user_id,
                resource_id,
                resource_only=True,
                expected_input_role="evidence_resource",
            )
        )

    @app.post(
        "/v1/users/{user_id}/evidence/search",
        tags=["Inspection"],
        openapi_extra={
            "requestBody": {
                "required": True,
                "content": {
                    "application/json": {"schema": EvidenceSearchRequest.model_json_schema()}
                },
            }
        },
    )
    async def search_evidence(request: Request, user_id: str) -> dict:
        body = await bounded_json_body(request, EvidenceSearchRequest)
        return await run_in_threadpool(
            _memory_read_call,
            request,
            lambda: _require_runtime(runtime).search_evidence(
                request.state.actor,
                user_id,
                query=body.query.strip(),
                after=body.after,
                limit=body.limit,
            ),
            operation="evidence_search",
            memory_type="evidence",
            pagination="cursor" if body.after else "first",
        )

    @app.delete("/v1/users/{user_id}/evidence/{source_id}", status_code=202, tags=["Retain"])
    def delete_evidence(request: Request, user_id: str, source_id: str) -> dict:
        return _content_call(
            lambda: _require_runtime(runtime).delete_source(
                request.state.actor, user_id, source_id, resource_only=False
            )
        )

    @app.get("/v1/users/{user_id}/evidence/{source_id}", tags=["Retain"])
    def get_evidence(request: Request, user_id: str, source_id: str) -> dict:
        return _content_call(
            lambda: _require_runtime(runtime).get_evidence(request.state.actor, user_id, source_id)
        )

    @app.get("/v1/users/{user_id}/memories", tags=["Memory"])
    def list_memories(
        request: Request,
        user_id: str,
        after: str | None = None,
        memory_type: MemoryType | None = None,
        category: MemoryCategory | None = None,
        source_role: MemorySourceRole | None = None,
        source_id: Annotated[str | None, Query(max_length=256, pattern=r"^[^\x00]+$")] = None,
        limit: int | None = Query(default=None, ge=1, le=MAX_MEMORY_PAGE_SIZE),
        offset: int = Query(default=0, ge=0, le=MAX_MEMORY_OFFSET),
    ) -> dict:
        if after and offset:
            raise HTTPException(422, detail={"code": "InvalidRequest"})
        return _memory_read_call(
            request,
            lambda: _require_runtime(runtime).list_memories(
                request.state.actor,
                user_id,
                after=after,
                memory_type=memory_type,
                **({"category": category} if category is not None else {}),
                **({"source_role": source_role} if source_role is not None else {}),
                **({"source_id": source_id} if source_id is not None else {}),
                limit=limit,
                offset=offset,
            ),
            operation="list",
            memory_type=memory_type or "all",
        )

    @app.get("/v1/users/{user_id}/memories/{memory_id}", tags=["Memory"])
    def get_memory(
        request: Request,
        user_id: str,
        memory_id: str,
        memory_type: MemoryType,
    ) -> dict:
        return _memory_read_call(
            request,
            lambda: _require_runtime(runtime).get_memory(
                request.state.actor, user_id, memory_id, kind=MEMORY_KIND_BY_TYPE[memory_type]
            ),
            operation="detail",
            memory_type=memory_type,
        )

    @app.delete("/v1/users/{user_id}/memories/{memory_id}", status_code=202, tags=["Memory"])
    def delete_memory(request: Request, user_id: str, memory_id: str) -> dict:
        return _content_call(
            lambda: _require_runtime(runtime).delete_memory(request.state.actor, user_id, memory_id)
        )

    @app.delete("/v1/users/{user_id}/insights/{insight_id}", status_code=202, tags=["Memory"])
    def delete_insight(request: Request, user_id: str, insight_id: str) -> dict:
        return _content_call(
            lambda: _require_runtime(runtime).delete_insight(
                request.state.actor, user_id, insight_id
            )
        )

    def recall_input[T: (SearchRequest, SearchManyRequest)](body: T) -> T:
        if isinstance(runtime, DatabaseRuntime):
            return body
        body = body.resolve_defaults(config)
        _validate_limits(body, config)
        return body

    @app.get("/v1/users/{user_id}/retrieval-settings", tags=["Recall"])
    def get_retrieval_settings(request: Request, user_id: str) -> dict:
        return _content_call(
            lambda: _require_runtime(runtime).retrieval_settings(request.state.actor, user_id)
        )

    @app.patch(
        "/v1/users/{user_id}/retrieval-settings",
        tags=["Recall"],
        openapi_extra={
            "requestBody": {
                "required": True,
                "content": {
                    "application/json": {
                        "schema": {"$ref": "#/components/schemas/RetrievalSettingsPatch"}
                    }
                },
            }
        },
    )
    async def update_retrieval_settings(request: Request, user_id: str) -> dict:
        body = await bounded_json_body(request, RetrievalSettingsPatch)
        return await run_in_threadpool(
            lambda: _content_call(
                lambda: _require_runtime(runtime).retrieval_settings(
                    request.state.actor, user_id, body
                )
            )
        )

    @app.get("/v1/users/{user_id}/library-settings", tags=["Resources"])
    def get_library_settings(request: Request, user_id: str) -> dict:
        return _content_call(
            lambda: _require_runtime(runtime).library_settings(request.state.actor, user_id)
        )

    @app.patch(
        "/v1/users/{user_id}/library-settings",
        tags=["Resources"],
        openapi_extra={
            "requestBody": {
                "required": True,
                "content": {
                    "application/json": {
                        "schema": {"$ref": "#/components/schemas/LibrarySettingsPatch"}
                    }
                },
            }
        },
    )
    async def update_library_settings(request: Request, user_id: str) -> dict:
        body = await bounded_json_body(request, LibrarySettingsPatch)
        return await run_in_threadpool(
            lambda: _content_call(
                lambda: _require_runtime(runtime).library_settings(
                    request.state.actor, user_id, body
                )
            )
        )

    @app.post("/v1/recall", tags=["Recall"])
    def search(request: Request, body: RecallRequest) -> dict:
        body = recall_input(body)
        return _content_call(
            lambda: _require_runtime(runtime).search(request.state.actor, body.user_id, body)
        )

    @app.post(
        "/v1/users/{user_id}/memory-citations",
        tags=["Recall"],
        openapi_extra={
            "requestBody": {
                "required": True,
                "content": {
                    "application/json": {"schema": MemoryCitationsRequest.model_json_schema()}
                },
            }
        },
    )
    async def report_citations(request: Request, user_id: str) -> dict:
        """Report final-answer citations from one recall without scheduling a refresh."""
        body = await bounded_json_body(request, MemoryCitationsRequest)
        return await run_in_threadpool(
            _content_call,
            lambda: _require_runtime(runtime).report_citations(
                request.state.actor, user_id, body.trace_id, body.unit_ids
            ),
        )

    @app.post("/v1/users/{user_id}/search-many", tags=["Recall"])
    async def search_many(request: Request, user_id: str, body: SearchManyRequest) -> dict:
        body = recall_input(body)
        return await run_in_threadpool(
            lambda: _content_call(
                lambda: _require_runtime(runtime).search_many(request.state.actor, user_id, body)
            )
        )

    @app.post("/v1/users/{user_id}/decompose-and-search", tags=["Recall"])
    async def decompose_and_search(request: Request, user_id: str, body: SearchRequest) -> dict:
        body = recall_input(body)
        return await run_in_threadpool(
            lambda: _content_call(
                lambda: _require_runtime(runtime).decompose_and_search(
                    request.state.actor, user_id, body
                )
            )
        )

    def profile_read_budget(max_tokens: int | None) -> int | None:
        # DatabaseRuntime resolves the limit alongside the authorized Profile read.
        if isinstance(runtime, DatabaseRuntime):
            return max_tokens
        budget = max_tokens if max_tokens is not None else config.profile.max_response_tokens
        if budget > config.profile.max_response_tokens:
            raise HTTPException(422, detail={"code": "InputLimitExceeded"})
        return budget

    @app.get("/v1/users/{user_id}/profile", tags=["User Profile"])
    async def get_profile(
        request: Request,
        user_id: str,
        max_tokens: int | None = Query(default=None, ge=0),
    ) -> dict:
        budget = profile_read_budget(max_tokens)
        return await run_in_threadpool(
            lambda: _content_call(
                lambda: _require_runtime(runtime).get_profile(request.state.actor, user_id, budget)
            )
        )

    history_after = Query(default=None, ge=1, le=2**31 - 1, description="Exclusive revision cursor")
    history_limit = Query(default=20, ge=1, le=50, description="Maximum revisions to examine")

    @app.get(
        "/v1/users/{user_id}/profile/history",
        tags=["User Profile"],
        response_model=ProfileHistoryPage,
    )
    def get_profile_history(
        request: Request,
        user_id: str,
        after: int | None = history_after,
        limit: int = history_limit,
    ) -> dict:
        """Read previous publications of the default Profile, newest first."""
        return get_named_profile_history(request, user_id, "user", after, limit)

    @app.get(
        "/v1/users/{user_id}/profiles/{profile_id}/history",
        tags=["User Profile"],
        response_model=ProfileHistoryPage,
    )
    def get_named_profile_history(
        request: Request,
        user_id: str,
        profile_id: str,
        after: int | None = history_after,
        limit: int = history_limit,
    ) -> dict:
        """Read previous publications, continuing with next_after even on an empty page."""
        return _content_call(
            lambda: _require_runtime(runtime).get_profile_history(
                request.state.actor, user_id, profile_id, after=after, limit=limit
            )
        )

    @app.get("/v1/users/{user_id}/profiles", tags=["User Profile"])
    def list_profiles(request: Request, user_id: str) -> dict:
        return _content_call(
            lambda: _require_runtime(runtime).list_profiles(request.state.actor, user_id)
        )

    @app.post("/v1/users/{user_id}/profiles", tags=["User Profile"], status_code=201)
    def create_profile(request: Request, user_id: str, body: ProfileCreate) -> dict:
        return _content_call(
            lambda: _require_runtime(runtime).create_profile(
                request.state.actor,
                user_id,
                body.profile_id,
                body.instruction,
                name=body.name,
                response_schema=body.response_schema,
            )
        )

    @app.get("/v1/users/{user_id}/profiles/{profile_id}", tags=["User Profile"])
    def get_named_profile(
        request: Request,
        user_id: str,
        profile_id: str,
        max_tokens: int | None = Query(default=None, ge=0),
    ) -> dict:
        budget = profile_read_budget(max_tokens)
        return _content_call(
            lambda: _require_runtime(runtime).get_profile(
                request.state.actor, user_id, budget, profile_id
            )
        )

    @app.delete("/v1/users/{user_id}/profiles/{profile_id}", tags=["User Profile"], status_code=204)
    def remove_profile(request: Request, user_id: str, profile_id: str) -> Response:
        _content_call(
            lambda: _require_runtime(runtime).remove_profile(
                request.state.actor, user_id, profile_id
            )
        )
        return Response(status_code=204)

    @app.patch("/v1/users/{user_id}/profile/policy", tags=["User Profile"])
    def patch_user_profile_policy(request: Request, user_id: str, body: ProfilePolicyPatch) -> dict:
        return _content_call(
            lambda: _require_runtime(runtime).patch_profile_policy(
                request.state.actor, user_id, body.model_dump(exclude_unset=True)
            )
        )

    @app.get("/v1/users/{user_id}/profiles/{profile_id}/policy", tags=["User Profile"])
    def get_named_profile_policy(request: Request, user_id: str, profile_id: str) -> dict:
        return _content_call(
            lambda: _require_runtime(runtime).get_profile_policy(
                request.state.actor, user_id, profile_id
            )
        )

    @app.patch("/v1/users/{user_id}/profiles/{profile_id}/policy", tags=["User Profile"])
    def patch_named_profile_policy(
        request: Request, user_id: str, profile_id: str, body: SavedProfilePolicyPatch
    ) -> dict:
        return _content_call(
            lambda: _require_runtime(runtime).patch_profile_policy(
                request.state.actor, user_id, body.model_dump(exclude_unset=True), profile_id
            )
        )

    @app.post("/v1/users/{user_id}/profiles/{profile_id}/refresh", tags=["User Profile"])
    def refresh_named_profile(
        request: Request,
        user_id: str,
        profile_id: str,
        body: ProfileRefreshRequest,
        response: Response,
    ) -> dict:
        outcome = _content_call(
            lambda: _require_runtime(runtime).refresh_profile(
                request.state.actor,
                user_id,
                body.instruction,
                body.reset_instruction,
                body.mode,
                profile_id,
                **body.model_dump(
                    include={"response_schema", "evidence_packing"}, exclude_unset=True
                ),
            )
        )
        if outcome["status"] == "accepted":
            response.status_code = status.HTTP_202_ACCEPTED
        return outcome

    @app.post("/v1/users/{user_id}/profile/generate", tags=["User Profile"])
    async def generate_profile(
        request: Request, user_id: str, body: ProfileGenerateRequest, response: Response
    ) -> dict:
        response.headers["Cache-Control"] = "no-store"
        return await run_in_threadpool(
            lambda: _content_call(
                lambda: _require_runtime(runtime).generate_profile(
                    request.state.actor,
                    user_id,
                    body.instruction,
                    response_schema=body.response_schema,
                )
            )
        )

    @app.get("/v1/users/{user_id}/profile/policy", tags=["User Profile"])
    def get_profile_policy(request: Request, user_id: str) -> dict:
        return _content_call(
            lambda: _require_runtime(runtime).get_profile_policy(request.state.actor, user_id)
        )

    @app.post("/v1/users/{user_id}/profile/refresh", tags=["User Profile"])
    async def refresh_profile(
        request: Request, user_id: str, body: ProfileRefreshRequest, response: Response
    ) -> dict:
        outcome = await run_in_threadpool(
            lambda: _content_call(
                lambda: _require_runtime(runtime).refresh_profile(
                    request.state.actor,
                    user_id,
                    body.instruction,
                    body.reset_instruction,
                    body.mode,
                    **body.model_dump(
                        include={"response_schema", "evidence_packing"}, exclude_unset=True
                    ),
                )
            )
        )
        if outcome["status"] == "accepted":
            response.status_code = status.HTTP_202_ACCEPTED
        return outcome

    @app.get(
        "/v1/users/{user_id}/operations/{operation_id}",
        response_model=OperationResponse,
        tags=["Operations"],
    )
    def get_operation(
        request: Request,
        user_id: str,
        operation_id: str,
    ) -> OperationResponse:
        active_runtime = _require_runtime(runtime)
        return _operation_call(
            lambda: active_runtime.get(request.state.actor, user_id, operation_id)
        )

    @app.post(
        "/v1/users/{user_id}/operations/{operation_id}/cancel",
        response_model=OperationResponse,
        tags=["Operations"],
    )
    def cancel_operation(
        request: Request,
        user_id: str,
        operation_id: str,
    ) -> OperationResponse:
        active_runtime = _require_runtime(runtime)
        return _operation_call(
            lambda: active_runtime.cancel(request.state.actor, user_id, operation_id)
        )

    @app.post(
        "/v1/users/{user_id}/operations/{operation_id}/retry",
        response_model=OperationResponse,
        status_code=status.HTTP_201_CREATED,
        tags=["Operations"],
    )
    def retry_operation(
        request: Request,
        user_id: str,
        operation_id: str,
        idempotency_key: str = Header(alias="Idempotency-Key", min_length=1),
    ) -> OperationResponse:
        active_runtime = _require_runtime(runtime)
        return _operation_call(
            lambda: active_runtime.retry(
                request.state.actor,
                user_id,
                operation_id,
                idempotency_key,
            )
        )

    @app.post(
        "/v1/users/{user_id}/operations/{operation_id}/recover",
        response_model=OperationResponse,
        tags=["Operations"],
    )
    def recover_removal_operation(
        request: Request,
        user_id: str,
        operation_id: str,
    ) -> OperationResponse:
        active_runtime = _require_runtime(runtime)
        return _operation_call(
            lambda: active_runtime.recover(request.state.actor, user_id, operation_id)
        )

    @app.post(
        "/v1/users/{user_id}/operations/{operation_id}/reconcile-attempt",
        response_model=OperationResponse,
        tags=["Operations"],
    )
    def reconcile_attempt(
        request: Request,
        user_id: str,
        operation_id: str,
        body: ReconcileAttemptRequest,
    ) -> OperationResponse:
        active_runtime = _require_runtime(runtime)
        return _operation_call(
            lambda: active_runtime.reconcile(
                request.state.actor,
                user_id,
                operation_id,
                body,
            )
        )

    @app.get("/v1/users/{user_id}/debug/traces/{trace_id}", tags=["Debug"])
    def get_trace(request: Request, user_id: str, trace_id: str) -> dict:
        return _content_call(
            lambda: _require_runtime(runtime).get_trace(request.state.actor, user_id, trace_id)
        )

    @app.get("/v1/users/{user_id}/debug/diff", tags=["Debug"])
    def trace_diff(request: Request, user_id: str, before: str, after: str) -> dict:
        return _content_call(
            lambda: _require_runtime(runtime).diff_traces(
                request.state.actor, user_id, before, after
            )
        )

    @app.get("/v1/users/{user_id}/profile/diff", tags=["Debug"])
    async def profile_diff(user_id: str, from_revision: str, to_revision: str) -> None:
        _unavailable()

    @app.post("/v1/users/{user_id}/replays", tags=["Debug"])
    def create_replay(request: Request, user_id: str, body: ReplayRequest) -> dict:
        return _content_call(
            lambda: _require_runtime(runtime).replay(request.state.actor, user_id, body)
        )

    @app.post("/v1/users/{user_id}/exports", status_code=202, tags=["Exports"])
    def create_export(request: Request, user_id: str) -> dict:
        return _content_call(
            lambda: _require_runtime(runtime).create_export(request.state.actor, user_id)
        )

    @app.get("/v1/users/{user_id}/exports/{export_id}", tags=["Exports"])
    def get_export(request: Request, user_id: str, export_id: str) -> dict:
        return _content_call(
            lambda: _require_runtime(runtime).get_export(request.state.actor, user_id, export_id)
        )

    @app.get("/v1/users/{user_id}/exports/{export_id}/records/{index}", tags=["Exports"])
    def get_export_part(request: Request, user_id: str, export_id: str, index: int) -> Response:
        content = _content_call(
            lambda: _require_runtime(runtime).get_export_part(
                request.state.actor, user_id, export_id, index
            )
        )
        return Response(
            content=content,
            media_type="application/x-ndjson",
            headers={
                "Content-Disposition": f'attachment; filename="records-{index:06d}.jsonl"',
                "X-Content-Type-Options": "nosniff",
            },
        )

    @app.get("/v1/users/{user_id}/exports/{export_id}/originals/{index}", tags=["Exports"])
    def get_export_original(request: Request, user_id: str, export_id: str, index: int) -> Response:
        content, media_type = _content_call(
            lambda: _require_runtime(runtime).get_export_original(
                request.state.actor, user_id, export_id, index
            )
        )
        return Response(
            content=content,
            media_type=media_type,
            headers={
                "Content-Disposition": f'attachment; filename="original-{index:06d}.bin"',
                "X-Content-Type-Options": "nosniff",
            },
        )


async def _resource_upload(form, config: OAMConfig) -> dict:
    if (
        set(form) - {"metadata", "original", "image"}
        or len(form.getlist("metadata")) != 1
        or len(form.getlist("original")) != 1
    ):
        raise ValueError("expected one metadata field and one original")
    original = form["original"]
    if not hasattr(original, "read"):
        raise ValueError("original file is required")
    content = await original.read(config.resource.max_bytes + 1)
    if not content or len(content) > config.resource.max_bytes:
        raise ValueError("original exceeds byte limit or is empty")
    upload = {
        "content": content,
        "media_type": original.content_type,
        "filename": original.filename,
    }
    remaining = config.resource.max_bytes - len(content)
    images = []
    for image in form.getlist("image"):
        if not getattr(image, "filename", None):
            raise ValueError("image file is required")
        data = await image.read(remaining + 1)
        if not data or len(data) > remaining:
            raise ValueError("image exceeds remaining byte limit or is empty")
        remaining -= len(data)
        images.append((image.filename, data))
    if images:
        upload["images"] = images
    return upload


async def _parse_retain_request(request: Request, config: OAMConfig):
    limit = config.api.max_request_bytes
    _check_content_length(request, limit)
    consumed = 0

    async def limited_receive():
        nonlocal consumed
        message = await request.receive()
        consumed += len(message.get("body", b""))
        if consumed > limit:
            raise MultiPartException("retain request exceeds byte limit")
        return message

    bounded = Request(request.scope, receive=limited_receive)
    upload = {}
    try:
        if bounded.headers.get("content-type", "").startswith("multipart/form-data"):
            async with bounded.form(max_files=1 + config.resource.max_images, max_fields=1) as form:
                body = RetainFileDocument.model_validate_json(form.get("metadata", ""))
                upload = await _resource_upload(form, config)
        else:
            body = RETAIN_JSON.validate_json(await bounded.body())
            _validate_limits(body, config)
    except (MultiPartException, StarletteHTTPException) as exc:
        if consumed > limit:
            raise HTTPException(413, detail={"code": "RequestTooLarge"}) from exc
        raise
    except ValueError as exc:
        raise HTTPException(422, detail={"code": "InvalidRetainRequest"}) from exc
    return body, upload


def _validate_limits(body, config: OAMConfig) -> None:
    try:
        body.validate_limits(config)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"code": "InputLimitExceeded", "retryable": False},
        ) from exc


def _memory_read_call(
    request: Request,
    call: Callable[[], dict],
    *,
    operation: str,
    memory_type: str,
    pagination: str | None = None,
):
    began = monotonic()
    result: dict = {}
    status_code, reason = 500, "InternalError"
    try:
        result = _content_call(call)
        status_code, reason = 200, "none"
        return result
    except HTTPException as exc:
        status_code = exc.status_code
        reason = exc.detail.get("code", "RequestFailed")
        raise
    finally:
        returned = len(result["items"]) if "items" in result else int(status_code == 200)
        logging.getLogger("uvicorn.error").info(
            "memory_read request_id=%s operation=%s memory_type=%s status=%s "
            "limit=%s offset=%s pagination=%s returned=%s total=%s policy_epoch=%s "
            "reason=%s duration_ms=%.2f",
            request.state.request_id,
            operation,
            memory_type,
            status_code,
            result.get("limit"),
            result.get("offset"),
            pagination or ("cursor" if request.query_params.get("after") else "offset"),
            returned,
            result.get("total"),
            result.get("policy_epoch"),
            reason,
            (monotonic() - began) * 1000,
        )


def _content_call(call):
    from oam.api.request_logging import metadata

    state = metadata.get()
    try:
        result = _content_call_inner(call)
        if (
            state is not None
            and isinstance(result, dict)
            and isinstance(result.get("operation_id"), str)
        ):
            state["operation_id"] = result["operation_id"]
        return result
    except HTTPException as exc:
        if state is not None and isinstance(exc.detail, dict):
            state["error_code"] = exc.detail.get("code")
        raise


def _content_call_inner(call):
    try:
        return call()
    except QueueAdmissionFull as exc:
        raise _queue_capacity_error() from exc
    except AuthenticationFailed as exc:
        raise HTTPException(401, detail={"code": "AuthenticationFailed"}) from exc
    except PermissionError as exc:
        raise HTTPException(404, detail={"code": "UserUnavailable"}) from exc
    except NotImplementedError as exc:
        raise HTTPException(503, detail={"code": "CapabilityUnavailable"}) from exc
    except RecallUnavailable as exc:
        raise HTTPException(503, detail={"code": "RecallUnavailable"}) from exc
    except RecallInputLimitExceeded as exc:
        raise HTTPException(422, detail={"code": "InputLimitExceeded", "retryable": False}) from exc
    except SourcePolicyChanged as exc:
        raise HTTPException(503, detail={"code": "SourcePolicyChanged"}) from exc
    except ResourceFetchUnavailable as exc:
        raise HTTPException(502, detail={"code": "ResourceFetchUnavailable"}) from exc
    except ProfileGenerationUnavailable as exc:
        raise HTTPException(502, detail={"code": "ProfileGenerationUnavailable"}) from exc
    except ProfileGenerationChanged as exc:
        raise HTTPException(409, detail={"code": "ProfileGenerationChanged"}) from exc
    except ProfileGenerationDeadlineExceeded as exc:
        raise HTTPException(504, detail={"code": "ProfileGenerationDeadlineExceeded"}) from exc
    except TimeoutError as exc:
        raise HTTPException(504, detail={"code": "RecallDeadlineExceeded"}) from exc
    except ConversationTurnUnavailable as exc:
        raise HTTPException(404, detail={"code": "ConversationTurnUnavailable"}) from exc
    except ConversationTurnTransferred as exc:
        raise HTTPException(409, detail={"code": "ConversationTurnTransferred"}) from exc
    except ConversationMessageTooLarge as exc:
        raise HTTPException(422, detail={"code": "InputLimitExceeded", "retryable": False}) from exc
    except (
        IdempotencyConflict,
        SourceVersionConflict,
        MemorySettingsConflict,
        ProfileRefreshInProgress,
    ) as exc:
        raise HTTPException(409, detail={"code": type(exc).__name__}) from exc
    except (PdfPageOutOfRange, PdfFigureOutOfRange) as exc:
        raise HTTPException(422, detail={"code": type(exc).__name__}) from exc
    except PdfReplacementConflict as exc:
        raise HTTPException(409, detail={"code": "PdfReplacementConflict"}) from exc
    except SourceNotFound as exc:
        raise HTTPException(404, detail={"code": "SourceUnavailable"}) from exc
    except (RemovalNotFound, MemoryNotFound) as exc:
        raise HTTPException(404, detail={"code": "MemoryUnavailable"}) from exc
    except TraceNotFound as exc:
        raise HTTPException(404, detail={"code": "TraceUnavailable"}) from exc
    except ExportNotFound as exc:
        raise HTTPException(404, detail={"code": "ExportUnavailable"}) from exc
    except ExportPolicyChanged as exc:
        raise HTTPException(409, detail={"code": "ExportPolicyChanged"}) from exc
    except ProfileAlreadyExists as exc:
        raise HTTPException(409, detail={"code": "ProfileAlreadyExists"}) from exc
    except ProfileNotFound as exc:
        raise HTTPException(404, detail={"code": "ProfileNotFound"}) from exc
    except ProfileRefreshUnresolved as exc:
        raise HTTPException(409, detail={"code": "ProfileRefreshUnresolved"}) from exc
    except ProfileInputsNotReady as exc:
        raise HTTPException(409, detail={"code": "ProfileInputsNotReady"}) from exc
    except ValueError as exc:
        raise HTTPException(422, detail={"code": "InvalidRequest", "message": str(exc)}) from exc


def _credential_call(call):
    try:
        return call()
    except AuthenticationFailed as exc:
        raise HTTPException(
            status_code=401, detail={"code": "AuthenticationFailed", "retryable": False}
        ) from exc
    except AuthorizationFailed as exc:
        raise HTTPException(
            status_code=403, detail={"code": "AdministrationDenied", "retryable": False}
        ) from exc
    except CredentialAuthenticationFailed as exc:
        raise HTTPException(
            status_code=401, detail={"code": "AuthenticationFailed", "retryable": False}
        ) from exc
    except CredentialAdministrationDenied as exc:
        raise HTTPException(
            status_code=403, detail={"code": "AdministrationDenied", "retryable": False}
        ) from exc
    except CredentialPrincipalUnavailable as exc:
        raise HTTPException(
            status_code=404, detail={"code": "PrincipalUnavailable", "retryable": False}
        ) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=422, detail={"code": "InvalidCredentialRequest", "retryable": False}
        ) from exc


def _bearer_secret(authorization: str | None) -> str | None:
    if authorization is None:
        return None
    scheme, separator, secret = authorization.partition(" ")
    if not separator or scheme.lower() != "bearer" or not secret.strip():
        return None
    return secret.strip()


def _requires_bearer(path: str) -> bool:
    return path.startswith("/v1/") and path != "/v1/capabilities"


def _is_admin_route(path: str) -> bool:
    if path == "/v1/users" or path == "/v1/credentials" or path.startswith("/v1/credentials/"):
        return True
    parts = path.split("/")
    return len(parts) == 6 and parts[1:3] == ["v1", "users"] and parts[4] == "grants"


def _is_loopback_bind(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ip_address(host).is_loopback
    except ValueError:
        return False


def _require_runtime(runtime: APIRuntime | None) -> APIRuntime:
    if runtime is None:
        _unavailable()
    return runtime


def _operation_call(call) -> OperationResponse:
    from oam.api.request_logging import metadata

    state = metadata.get()
    try:
        result = _operation_call_inner(call)
        if state is not None:
            state["operation_id"] = result.operation_id
        return result
    except HTTPException as exc:
        if state is not None and isinstance(exc.detail, dict):
            state["error_code"] = exc.detail.get("code")
        raise


def _operation_call_inner(call) -> OperationResponse:
    try:
        return _operation_response(call())
    except QueueAdmissionFull as exc:
        raise _queue_capacity_error() from exc
    except AuthenticationFailed as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": "AuthenticationFailed", "retryable": False},
        ) from exc
    except (AuthorizationFailed, OperationNotFound) as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "OperationNotFound", "retryable": False},
        ) from exc
    except (
        OperationNotCancellable,
        OperationNotRetryable,
        OperationIdempotencyConflict,
        RetryRequiresPlanning,
        RetryRequiresReconciliation,
        RemovalRecoveryConflict,
        AttemptOwnershipMismatch,
    ) as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": type(exc).__name__, "retryable": False},
        ) from exc


def _queue_capacity_error() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        detail={"code": "QueueAdmissionFull", "retryable": True},
        headers={"Retry-After": "1"},
    )


def _public_profile_settings(settings: dict) -> dict:
    if settings.get("evidence_packing") not in PUBLIC_PROFILE_PACKING:
        return {key: value for key, value in settings.items() if key != "evidence_packing"}
    return settings


def _operation_response(record: OperationRecord) -> OperationResponse:
    statuses = {
        StoredOperationStatus.ACCEPTED: OperationStatus.PENDING,
        StoredOperationStatus.RUNNING: OperationStatus.PROCESSING,
        StoredOperationStatus.SUCCEEDED: OperationStatus.SUCCEEDED,
        StoredOperationStatus.PARTIAL_FAILED: OperationStatus.PARTIAL,
        StoredOperationStatus.FAILED_TERMINAL: OperationStatus.FAILED,
        StoredOperationStatus.CANCELLED: OperationStatus.CANCELLED,
    }
    stage_state = record.stage_state
    if record.kind == "refresh_profile" and stage_state.get("profile_settings"):
        settings = _public_profile_settings(stage_state["profile_settings"])
        stage_state = {**stage_state, "profile_settings": settings}
    if record.status == StoredOperationStatus.PARTIAL_FAILED and stage_state.get("error") in (
        "SourceLeaseExhausted",
        "BatchLeaseExhausted",
        "InferenceLeaseExhausted",
    ):
        # The expired worker could not summarize its final checkpoints.
        stage_state = {
            **stage_state,
            **{
                field: {**stage_state.get(field, {}), "coverage": "partial"}
                for field in ("usage", "embedding_usage")
            },
        }
    return OperationResponse(
        operation_id=record.operation_id,
        source_id=record.source_id,
        revision=record.source_version,
        kind=record.kind,
        status=statuses[record.status],
        readiness=OperationReadiness(
            accepted=True,
            **{
                name: bool(stage_state.get(name, False))
                for name in (
                    "source_searchable",
                    "memory_ready",
                    "links_ready",
                    "temporal_links_ready",
                    "insights_ready",
                    "profile_current",
                )
            },
        ),
        error=OperationError(
            code=stage_state["error"],
            stage="convert_pdf_page",
            retryable=stage_state.get("retryable") is True,
        )
        if record.kind == "convert_pdf_page" and stage_state.get("error")
        else None,
        stage_state=stage_state,
        usage=stage_state.get("usage", {}),
        embedding_usage=stage_state.get("embedding_usage", {}),
    )
