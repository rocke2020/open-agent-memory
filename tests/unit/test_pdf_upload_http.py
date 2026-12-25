"""PDF upload methods are chosen at admission for each accepted original."""

import hashlib
import json
from contextlib import nullcontext
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import Mock
from zipfile import ZipFile

import httpx
import pytest
from pypdf import PdfWriter

from oam.api import runtime as runtime_module
from oam.api.app import create_app
from oam.api.runtime import DatabaseRuntime
from oam.auth.credentials import AuthorizedUser
from oam.config import load_config
from oam.db.memory_settings import LibrarySettings
from oam.db.sources import AcceptanceReceipt, IdempotencyConflict, SourceRepository
from oam.resources.collection_imports import accept_archive, process_collection
from oam.resources.originals import AcceptedEvidenceResource

RESOURCE_PATH = "/v1/users/lin/resources"


class ApiRuntime(DatabaseRuntime):
    def __post_init__(self):
        pass

    def authenticate(self, actor):
        pass

    def _authorize(self, connection, actor, user_id, capability):
        assert (user_id, capability) == ("lin", "resource:write")

    def preflight_revision(self, actor, user_id, resource_id, expected_version, idempotency_key):
        pass

    def _retain_response(self, connection, authority, receipt):
        return {"operation_id": receipt.operation_id, "reused": receipt.reused}


class Pool:
    def connection(self):
        return nullcontext()


@pytest.fixture
def pdf():
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    writer.add_blank_page(width=144, height=72)
    stream = BytesIO()
    writer.write(stream)
    return stream.getvalue()


@pytest.fixture
def admission(monkeypatch):
    for key, value in {
        "VLM_MODEL": "fixture-vlm",
        "VLM_BASE_URL": "http://127.0.0.1:1/v1",
        "VLM_API_KEY": "fixture",
        "OAM_EMBEDDING_MODEL": "fixture-embedding",
        "OAM_EMBEDDING_URL": "http://127.0.0.1:1/v1",
        "OAM_EMBEDDING_KEY": "fixture",
    }.items():
        monkeypatch.setenv(key, value)
    accepted = {}

    def find_idempotent(repository, connection, authority, *, idempotency_key, request_hash, **kw):
        prior = accepted.get(idempotency_key)
        if prior is None:
            return None
        if prior.request_hash != request_hash:
            raise IdempotencyConflict(idempotency_key)
        return AcceptanceReceipt(prior.operation_id, 1, reused=True)

    def accept(repository, connection, authority, command, **kw):
        if receipt := find_idempotent(
            repository,
            connection,
            authority,
            idempotency_key=command.idempotency_key,
            request_hash=command.request_hash,
        ):
            return receipt
        if prepare_resource := kw.get("prepare_resource"):
            command = prepare_resource(command, kw["indexing_config"])
        accepted[command.idempotency_key] = command
        return AcceptanceReceipt(command.operation_id, 1, reused=False)

    monkeypatch.setattr(SourceRepository, "find_idempotent", find_idempotent)
    monkeypatch.setattr(SourceRepository, "accept", accept)
    monkeypatch.setattr(
        runtime_module, "read_library_settings", lambda *args, **kwargs: LibrarySettings(0, {})
    )
    return accepted


def _client(tmp_path, config_yaml="{}", *, fetch=None):
    config_path = tmp_path / "oam.yaml"
    config_path.write_text(config_yaml, encoding="utf-8")
    runtime = ApiRuntime(load_config(config_path).config, Pool())
    if fetch is not None:
        runtime.url_fetcher = fetch
    transport = httpx.ASGITransport(app=create_app(config_path, runtime=runtime))
    return httpx.AsyncClient(
        base_url="http://test", transport=transport, headers={"Authorization": "Bearer fixture"}
    )


def _file(content, *, filename="document.pdf", media_type="application/pdf", **fields):
    return {
        "data": {"metadata": json.dumps({"input_type": "document", **fields})},
        "files": {"original": (filename, content, media_type)},
    }


@pytest.mark.parametrize(
    ("config_yaml", "fields", "expected"),
    [
        ("{}", {}, "local"),
        ("resource: {pdf_markdown_method: vlm}", {}, "local"),
        ("resource: {pdf_markdown_method: mineru}", {"pdf_markdown_method": "local"}, "local"),
        ("{}", {"pdf_markdown_method": "mineru"}, "mineru"),
        ("resource: {pdf_markdown_method: vlm}", {"indexing_mode": "light"}, "local"),
        (
            "resource: {indexing_mode: light, pdf_markdown_method: vlm}",
            {"indexing_mode": "generative"},
            "vlm",
        ),
    ],
)
async def test_multipart_pdf_upload_accepts_one_method_and_unchanged_original(
    tmp_path, admission, pdf, config_yaml, fields, expected
):
    async with _client(tmp_path, config_yaml) as client:
        response = await client.post(
            RESOURCE_PATH, headers={"Idempotency-Key": "upload"}, **_file(pdf, **fields)
        )

    assert response.status_code == 202, response.text
    upload = admission["upload"]
    assert json.loads(upload.content_text)["indexing_mode"] == fields.get("indexing_mode", "light")
    assert upload.pdf_markdown_method == expected
    assert upload.original_bytes == pdf
    assert upload.source_version == 1
    assert upload.stage == "index_source"


async def test_multipart_pdf_replay_preserves_the_old_request_hash(tmp_path, admission, pdf):
    headers = {"Idempotency-Key": "upload"}
    async with _client(tmp_path) as client:
        first = await client.post(RESOURCE_PATH, headers=headers, **_file(pdf))
    async with _client(tmp_path, "resource: {pdf_markdown_method: vlm}") as client:
        retry = await client.post(RESOURCE_PATH, headers=headers, **_file(pdf))

    assert first.status_code == 202, first.text
    assert retry.status_code == 202, retry.text
    assert retry.json() == {"operation_id": first.json()["operation_id"], "reused": True}
    upload = admission["upload"]
    assert upload.pdf_markdown_method == "local"
    old_request = (
        b'{"filename":"document.pdf","media_type":"application/pdf",'
        b'"request":{"input_type":"document","reference_timezone":null,"source_created_at":null,'
        b'"source_updated_at":null,"temporal_annotations":[],"update_mode":"replace","user_id":"lin"}}'
        b"\\0" + pdf
    )
    assert upload.request_hash == hashlib.sha256(old_request).digest()
    legacy = json.loads(upload.content_text)
    del legacy["indexing_mode"]
    assert AcceptedEvidenceResource.model_validate(legacy).indexing_mode == "generative"
    legacy["indexing_mode"] = "default"
    assert AcceptedEvidenceResource.model_validate(legacy).indexing_mode == "generative"


@pytest.mark.parametrize("via_url", [True, False])
async def test_light_rejects_explicit_vlm_only_after_checking_replay(
    tmp_path, admission, pdf, via_url
):
    def request(**fields):
        if via_url:
            return {
                "json": {
                    "input_type": "document_url",
                    "media_type": "application/pdf",
                    "url": "https://example.test/book.pdf",
                    "pdf_markdown_method": "vlm",
                    **fields,
                }
            }
        return _file(pdf, pdf_markdown_method="vlm", **fields)

    def unexpected_fetch(*args, **kwargs):
        pytest.fail("replay or incompatible conversion fetched the URL")

    headers = {"Idempotency-Key": "accepted"}
    async with _client(
        tmp_path, "resource: {indexing_mode: generative}", fetch=lambda *args, **kw: pdf
    ) as client:
        first = await client.post(RESOURCE_PATH, headers=headers, **request())
        assert first.status_code == 202, first.text
    async with _client(
        tmp_path, "resource: {indexing_mode: light}", fetch=unexpected_fetch
    ) as client:
        replay = await client.post(RESOURCE_PATH, headers=headers, **request())
        assert replay.json() == {"operation_id": first.json()["operation_id"], "reused": True}
        changed = await client.post(
            RESOURCE_PATH, headers=headers, **request(indexing_mode="generative")
        )
        assert changed.status_code == 409, changed.text
        for fields in ({}, {"indexing_mode": "light"}):
            invalid = await client.post(
                RESOURCE_PATH, headers={"Idempotency-Key": "new"}, **request(**fields)
            )
            assert invalid.status_code == 422, invalid.text
    assert set(admission) == {"accepted"}


async def test_text_inherits_indexing_mode_and_explicit_choice_changes_request_identity(
    tmp_path, admission
):
    body = {"input_type": "document", "text": "A text resource."}
    headers = {"Idempotency-Key": "text"}
    async with _client(tmp_path) as client:
        created = await client.post(RESOURCE_PATH, json=body, headers=headers)
        assert created.status_code == 202, created.text
        assert json.loads(admission["text"].content_text)["indexing_mode"] == "light"
        changed = await client.post(
            RESOURCE_PATH, json={**body, "indexing_mode": "light"}, headers=headers
        )
        assert changed.status_code == 409, changed.text
        invalid = await client.post(
            RESOURCE_PATH, json={**body, "indexing_mode": "default"}, headers=headers
        )
        assert invalid.status_code == 422, invalid.text


async def test_url_pdf_replay_keeps_the_method_and_hash_across_default_changes(
    tmp_path, admission, pdf
):
    fetches = []

    def fetch(url, media_type, **limits):
        fetches.append((url, media_type))
        return pdf

    url = "https://example.test/reference.pdf"
    body = {"input_type": "document_url", "media_type": "application/pdf", "url": url}
    headers = {"Idempotency-Key": "url"}
    async with _client(tmp_path, "resource: {pdf_markdown_method: mineru}", fetch=fetch) as client:
        first = await client.post(RESOURCE_PATH, json=body, headers=headers)
    async with _client(tmp_path, "resource: {pdf_markdown_method: vlm}", fetch=fetch) as client:
        retry = await client.post(RESOURCE_PATH, json=body, headers=headers)
        changed = await client.post(
            RESOURCE_PATH, json={**body, "pdf_markdown_method": "vlm"}, headers=headers
        )
        override = await client.post(
            RESOURCE_PATH,
            json={**body, "pdf_markdown_method": "local"},
            headers={"Idempotency-Key": "override"},
        )

    assert first.status_code == 202, first.text
    assert retry.status_code == 202, retry.text
    assert retry.json() == {"operation_id": first.json()["operation_id"], "reused": True}
    assert changed.status_code == 409, changed.text
    assert override.status_code == 202, override.text
    assert fetches == [(url, "application/pdf")] * 2
    assert admission["override"].pdf_markdown_method == "local"
    upload = admission["url"]
    assert upload.pdf_markdown_method == "mineru"
    assert upload.original_bytes == pdf
    # This is the canonical request from before upload-selectable reading methods existed.
    old_request = (
        b'{"input_type":"document_url","media_type":"application/pdf",'
        b'"reference_timezone":null,"source_created_at":null,"source_updated_at":null,'
        b'"temporal_annotations":[],"update_mode":"replace",'
        b'"url":"https://example.test/reference.pdf","user_id":"lin"}'
    )
    assert upload.request_hash == hashlib.sha256(old_request).digest()


async def test_multipart_pdf_revision_selects_the_method_for_the_new_original(
    tmp_path, admission, pdf
):
    async with _client(tmp_path, "resource: {pdf_markdown_method: mineru}") as client:
        response = await client.put(
            f"{RESOURCE_PATH}/reference",
            headers={"Idempotency-Key": "revision", "If-Match": "4"},
            **_file(pdf, user_id="lin", indexing_mode="generative", pdf_markdown_method="vlm"),
        )

    assert response.status_code == 202, response.text
    upload = admission["revision"]
    assert upload.pdf_markdown_method == "vlm"
    assert upload.original_bytes == pdf
    assert upload.source_id == "reference"
    assert upload.expected_active_version == 4


async def test_pdf_method_is_rejected_for_non_pdf_originals(tmp_path, admission):
    def fetch(*args, **kwargs):
        pytest.fail("invalid URL override reached resource fetching")

    async with _client(tmp_path, fetch=fetch) as client:
        ordinary = await client.post(
            RESOURCE_PATH,
            json={"input_type": "document", "text": "A text resource."},
            headers={"Idempotency-Key": "text"},
        )
        html = await client.post(
            RESOURCE_PATH,
            headers={"Idempotency-Key": "html-file"},
            **_file(
                b"<html><body>Evidence.</body></html>",
                filename="original.html",
                media_type="text/html",
                pdf_markdown_method="local",
            ),
        )
        remote_html = await client.post(
            RESOURCE_PATH,
            json={
                "input_type": "document_url",
                "media_type": "text/html",
                "url": "https://example.test/document.html",
                "pdf_markdown_method": "local",
            },
            headers={"Idempotency-Key": "html-url"},
        )

    assert ordinary.status_code == 202, ordinary.text
    assert html.status_code == 422, html.text
    assert remote_html.status_code == 422, remote_html.text
    assert set(admission) == {"text"}
    assert admission["text"].pdf_markdown_method is None


@pytest.mark.parametrize(("method", "expected"), [("mineru", "mineru"), ("vlm", "local")])
def test_pdf_archive_uses_the_default_at_collection_acceptance(
    tmp_path, admission, pdf, method, expected
):
    config_path = tmp_path / "archive.yaml"
    config_path.write_text(f"resource: {{pdf_markdown_method: {method}}}", encoding="utf-8")
    config = load_config(config_path).config
    authority = AuthorizedUser("key", "tenant", "writer", "lin", frozenset({"resource:write"}))
    archive = BytesIO()
    with ZipFile(archive, "w") as zipped:
        zipped.writestr("doc.pdf", pdf)
    connection = Mock(transaction=nullcontext)
    accept_archive(connection, authority, config, "documents", archive.getvalue(), "collection")
    parent = admission["collection"]
    assert parent.request_hash == hashlib.sha256(b"documents\0" + archive.getvalue()).digest()
    # Resume the accepted collection after the operator changes the default.
    config_path.write_text("resource: {indexing_mode: generative}", encoding="utf-8")
    store = SimpleNamespace(
        config=load_config(config_path).config,
        source={"original_bytes": parent.original_bytes},
        generation_id=parent.generation_id,
        key=("tenant", "lin"),
        claim=SimpleNamespace(
            operation_id=parent.operation_id, work_unit_id="work", attempt_id="1"
        ),
        transaction=lambda: nullcontext(connection),
        guard=lambda _: None,
    )
    sha256 = hashlib.sha256(pdf).hexdigest()
    member = (
        "doc.pdf",
        "pdf-resource",
        pdf,
        "application/pdf",
        "doc.pdf",
        sha256,
        None,
        "pending",
        {},
    )
    connection.execute.return_value.fetchone.side_effect = [
        ("writer",),  # Importing principal.
        (True,),  # The principal still has the grant.
        None,  # Child has no existing source version.
        (1, 0),  # One admitted child is still running.
        ("false",),  # Import was not limited.
    ]
    connection.execute.return_value.fetchall.return_value = [member]

    process_collection(store)

    child = admission[f"{parent.operation_id}:{sha256}:doc.pdf"]
    assert child.pdf_markdown_method == expected
    assert json.loads(child.content_text)["indexing_mode"] == "light"
    assert child.original_bytes == pdf


@pytest.fixture
def image_png():
    from PIL import Image

    data = BytesIO()
    Image.new("RGB", (2, 2)).save(data, "PNG")
    return data.getvalue()


@pytest.mark.parametrize("kind", ["file", "url", "markdown"])
async def test_text_upload_policy_blocks_new_images_but_keeps_receipts_and_pdf_vectors(
    tmp_path, admission, pdf, image_png, kind
):
    binding = "models: {embedding: {capabilities: [embeddings, image_embeddings]}}"
    if kind == "url":
        request = {
            "json": {
                "input_type": "document_url",
                "media_type": "image/png",
                "url": "https://example.test/p.png",
            }
        }
    elif kind == "markdown":
        request = _file(b"![picture](p.png)", filename="doc.md", media_type="text/markdown")
        request["files"]["image"] = ("p.png", image_png, "image/png")
    else:
        request = _file(image_png, filename="unknown", media_type="application/octet-stream")

    headers = {"Idempotency-Key": "old"}
    async with _client(tmp_path, binding, fetch=lambda *args, **kw: image_png) as client:
        first = await client.post(RESOURCE_PATH, headers=headers, **request)
        assert first.status_code == 202, first.text

    def unexpected_fetch(*args, **kwargs):
        pytest.fail("image URL was fetched after uploads were disabled")

    async with _client(
        tmp_path, binding + "\nresource: {library_modalities: [text]}", fetch=unexpected_fetch
    ) as client:
        replay = await client.post(RESOURCE_PATH, headers=headers, **request)
        assert replay.json() == {"operation_id": first.json()["operation_id"], "reused": True}
        denied = await client.post(RESOURCE_PATH, headers={"Idempotency-Key": "new"}, **request)
        assert denied.status_code == 422, denied.text
        assert "Image uploads" in denied.text
        allowed = await client.post(RESOURCE_PATH, headers={"Idempotency-Key": "pdf"}, **_file(pdf))
        assert allowed.status_code == 202, allowed.text
    assert set(admission) == {"old", "pdf"}
    assert admission["pdf"].generation_id == admission["old"].generation_id
    assert admission["pdf"].generation_id.endswith("_resource_pages_v1")


@pytest.mark.parametrize("cloud", [False, True])
def test_text_upload_policy_denies_collection_images_and_keeps_pdf(
    tmp_path, admission, pdf, image_png, cloud
):
    from oam.resources.collection_imports import accept_cloud_package

    path = tmp_path / "config.yaml"
    path.write_text("resource: {library_modalities: [text]}")
    config = load_config(path).config
    authority = AuthorizedUser("key", "tenant", "writer", "lin", frozenset({"resource:write"}))
    archive = BytesIO()
    with ZipFile(archive, "w") as zipped:
        zipped.writestr("doc.pdf", pdf)
        zipped.writestr("pic.png", image_png)
        if cloud:
            children = [
                {
                    "key": name,
                    "file": name,
                    "cloud_source": {
                        "object_id": name,
                        "provider": "lark",
                        "source_url": "https://example.org/doc",
                        "fetched_at": "2026-10-12T00:00:00Z",
                    },
                }
                for name in ("pic.png", "doc.pdf")
            ]
            zipped.writestr("oam-collection.json", json.dumps({"version": 1, "children": children}))
    connection = Mock(transaction=nullcontext)
    accept = accept_cloud_package if cloud else accept_archive
    accept(connection, authority, config, "library", archive.getvalue(), "import")
    rows = {
        args[3]: (args[5], args[9])
        for (sql, args), _ in connection.execute.call_args_list
        if "INSERT INTO resource_collection_members" in sql and "VALUES" in sql
    }
    assert rows == {"doc.pdf": (pdf, "pending"), "pic.png": (b"", "denied")}
