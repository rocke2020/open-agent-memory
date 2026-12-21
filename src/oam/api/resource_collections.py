"""Archive collection admission and durable member-status endpoints."""

from typing import Literal

from fastapi import Header, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from oam.config import ResourceIndexingMode
from oam.resources.collection_package import CLOUD_COLLECTION_MEDIA_TYPE


class RemoteCollectionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_url: str = Field(min_length=1, max_length=2048)
    mode: Literal["auto", "web", "crawl", "site", "git"] = "auto"
    options: dict = Field(default_factory=dict)


def register_collection_routes(app, runtime, config):
    from oam.api.app import _content_call, _require_runtime

    @app.post(
        "/v1/users/{user_id}/resource-collections/{collection_id}/imports",
        status_code=202,
        tags=["Resources"],
        openapi_extra={
            "requestBody": {
                "required": True,
                "content": {
                    "application/zip": {"schema": {"type": "string", "format": "binary"}},
                    CLOUD_COLLECTION_MEDIA_TYPE: {
                        "schema": {"type": "string", "format": "binary"},
                        "description": (
                            "Owner-exported ZIP with oam-collection.json version 1 "
                            "and typed per-child cloud_source."
                        ),
                    },
                    "application/json": {"schema": RemoteCollectionRequest.model_json_schema()},
                },
            }
        },
    )
    async def import_archive(
        user_id: str,
        collection_id: str,
        request: Request,
        indexing_mode: ResourceIndexingMode | None = None,
        idempotency_key: str = Header(alias="Idempotency-Key", min_length=1, max_length=256),
    ):
        key = idempotency_key
        if not key or len(key) > 256:
            raise HTTPException(422, detail="Idempotency-Key is required")
        media_type = request.headers.get("content-type", "").split(";")[0]
        if media_type not in {"application/zip", "application/json", CLOUD_COLLECTION_MEDIA_TYPE}:
            raise HTTPException(415, detail="collection import requires ZIP or JSON")
        await run_in_threadpool(
            _content_call,
            lambda: _require_runtime(runtime).resource_collection(
                request.state.actor, user_id, preflight=True
            ),
        )
        content = bytearray()
        async for chunk in request.stream():
            content.extend(chunk)
            if len(content) > config.resource.max_bytes:
                raise HTTPException(413, detail="collection upload exceeds byte limit")
        remote = None
        if media_type == "application/json":
            try:
                remote = RemoteCollectionRequest.model_validate_json(content).model_dump()
            except (ValueError, TypeError) as error:
                raise HTTPException(422, detail="invalid collection request") from error
        return await run_in_threadpool(
            _content_call,
            lambda: _require_runtime(runtime).resource_collection(
                request.state.actor,
                user_id,
                collection_id=collection_id,
                content=bytes(content),
                idempotency_key=key,
                remote_request=remote,
                indexing_mode=indexing_mode,
                cloud_package=media_type == CLOUD_COLLECTION_MEDIA_TYPE,
            ),
        )

    @app.get("/v1/users/{user_id}/resource-collection-imports/{operation_id}", tags=["Resources"])
    def import_status(user_id: str, operation_id: str, request: Request):
        return _content_call(
            lambda: _require_runtime(runtime).resource_collection(
                request.state.actor, user_id, operation_id=operation_id
            )
        )
