"""Explicit owner-exported cloud collection package; ordinary ZIP has no manifest semantics."""

from typing import Literal

from pydantic import Field

from oam.contracts.evidence import FrozenContract
from oam.contracts.resources import CloudSource
from oam.resources.collections import prepare_archive

CLOUD_COLLECTION_MEDIA_TYPE = "application/vnd.oam.cloud-collection+zip"


class CloudPackageMember(FrozenContract):
    key: str = Field(min_length=1, max_length=512)
    file: str | None = None
    cloud_source: CloudSource
    outcome: Literal["pending", "denied", "unsupported", "limited"] = "pending"
    error: str | None = Field(default=None, max_length=256)


class CloudPackage(FrozenContract):
    version: Literal[1]
    children: list[CloudPackageMember] = Field(min_length=1, max_length=999)


def parse_cloud_package(content: bytes) -> list[dict]:
    files = {child.key: child.content for child in prepare_archive(content)}
    if "oam-collection.json" not in files:
        raise ValueError("cloud collection manifest is missing")
    manifest = CloudPackage.model_validate_json(files.pop("oam-collection.json"))
    seen, used, result = set(), set(), []
    for child in manifest.children:
        if child.key != child.cloud_source.object_id or child.key in seen:
            raise ValueError("cloud member identity is invalid or duplicated")
        seen.add(child.key)
        if child.outcome == "pending":
            if not child.file or child.file not in files or child.file in used:
                raise ValueError("cloud member original is missing or duplicated")
            used.add(child.file)
        elif child.file is not None:
            raise ValueError("nonpending cloud member must not contain an original")
        result.append(
            {
                "key": child.key,
                "content": files[child.file] if child.file else b"",
                "filename": child.file or child.key,
                "cloud_source": child.cloud_source.model_dump(mode="json"),
                "outcome": child.outcome,
                "error": child.error,
            }
        )
    if set(files) != used:
        raise ValueError("cloud package contains undeclared files")
    return result
