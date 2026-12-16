"""Version-scoped images accompanying an unmodified Markdown original."""

# ruff: noqa: F811

from pathlib import Path

import httpx
import psycopg
import pytest
from api_test_app import create_api_only_app
from psycopg.conninfo import make_conninfo
from test_core_http import (
    SyntheticIndexModels,
    core_database,  # noqa: F401
    use_created_user_key,
)

from oam.config import load_config
from oam.workers.index_source import process_one

pytestmark = pytest.mark.integration
ROOT = Path(__file__).parents[2]


async def test_markdown_images_are_attached_to_one_immutable_resource_version(core_database):
    from io import BytesIO

    from PIL import Image

    def picture(color):
        output = BytesIO()
        Image.new("RGB", (2, 3), color).save(output, format="PNG")
        return output.getvalue()

    dsn, _, headers = core_database
    app = create_api_only_app(ROOT / "configs/oam.yaml")
    text = "Before ![图](./图.png)\n![Next](pics/two%20cats(1).png)\nAfter".encode()
    png = picture("red")
    original = ("original", ("story.md", text, "text/markdown"))
    other = ("image", ("pics/two cats(1).png", picture("blue"), "image/png"))
    files = [original, ("image", ("图.png", png, "image/png")), other]
    data = {"metadata": '{"input_type":"document"}'}
    key = {"Idempotency-Key": "story"}
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test", headers=headers
        ) as client,
    ):
        await use_created_user_key(client, "scope")
        path = "/v1/users/scope/resources"
        duplicate = [
            ("metadata", ("ignored", b"extra file")),
            ("metadata", (None, data["metadata"])),
            original,
        ]
        assert (await client.post(path, files=duplicate, headers=key)).status_code == 422
        first = await client.post(path, files=files, data=data, headers=key)
        assert first.status_code == 202, first.text
        detail = path + "/" + first.json()["source_id"]
        replay = await client.post(path, files=files[::-1], data=data, headers=key)
        assert replay.json()["operation_id"] == first.json()["operation_id"]
        changed = [original, ("image", ("图.png", picture("green"), "image/png")), other]
        assert (await client.post(path, files=changed, data=data, headers=key)).status_code == 409
        assert process_one(
            load_config(ROOT / "configs/oam.yaml").config,
            make_conninfo(dsn, options="-c role=oam_queue"),
            make_conninfo(dsn, options="-c role=oam_content"),
            models=SyntheticIndexModels(),
            worker_id="markdown-worker",
        )
        item = (await client.get(detail)).json()
        assert item["source_searchable"] and "![图]" in item["passages"][0]["text"]
        assert set(item["markdown_images"]) == {"图.png", "pics/two cats(1).png"}
        assert (await client.get(detail + "/original")).content == text
        url = detail + "/original"
        params = {"version": 1, "asset": "markdown:图.png"}
        image = await client.get(url, params=params)
        assert image.headers["content-type"] == "image/png" and image.content == png
        assert (await client.get(url.replace("/scope/", "/bob/"), params=params)).status_code == 404
        assert (
            await client.get(url, params={**params, "asset": "markdown:missing.png"})
        ).status_code == 404
        revised = await client.put(
            detail,
            files=[original, other],
            data={"metadata": '{"input_type":"document","user_id":"scope"}'},
            headers={"If-Match": "1", "Idempotency-Key": "update"},
        )
        assert revised.status_code == 202, revised.text
        assert (await client.get(detail)).json()["markdown_images"] == ["pics/two cats(1).png"]
        assert (await client.get(url, params=params)).status_code == 404
        assert (await client.get(url, params={**params, "version": 2})).status_code == 404

        appended = await client.post(
            path,
            json={
                "input_type": "document",
                "document_id": first.json()["source_id"],
                "text": "\nAfterword",
                "update_mode": "append",
            },
            headers={"Idempotency-Key": "append"},
        )
        assert appended.status_code == 202, appended.text
        assert (await client.get(detail)).json()["markdown_images"] == ["pics/two cats(1).png"]
        assert (
            await client.get(url, params={"version": 3, "asset": "markdown:pics/two cats(1).png"})
        ).content == other[1][1]

        assert (await client.delete(detail)).status_code == 202
        assert (
            await client.get(url, params={"version": 3, "asset": "markdown:pics/two cats(1).png"})
        ).status_code == 404
        assert process_one(
            load_config(ROOT / "configs/oam.yaml").config,
            make_conninfo(dsn, options="-c role=oam_queue"),
            make_conninfo(dsn, options="-c role=oam_content"),
            models=object(),
            worker_id="cleanup-images",
        )
        with psycopg.connect(dsn) as connection:
            assert not connection.execute("SELECT 1 FROM resource_markdown_images").fetchall()
