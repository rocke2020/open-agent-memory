"""Generated Resource titles persisted by the real source worker."""

# ruff: noqa: F811

import json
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


@pytest.mark.parametrize("supplied", [None, "Caller  title"])
@pytest.mark.parametrize("generated", ["  Annual  report  ", None, "x" * 257, "bad\x00title"])
async def test_worker_persists_generated_title_without_overwriting_user_title(
    core_database, supplied, generated
):
    class TitledModels(SyntheticIndexModels):
        def generate(self, role, **kwargs):
            result = super().generate(role, **kwargs)
            if role == "abstract":
                value = json.loads(result.content)
                if generated is not None:
                    value["title"] = generated
                return result.model_copy(update={"content": json.dumps(value)})
            return result

    dsn, tenant, headers = core_database
    config = load_config(ROOT / "configs/oam.yaml").config
    app = create_api_only_app(ROOT / "configs/oam.yaml")
    models = TitledModels()
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test", headers=headers
        ) as client,
    ):
        await use_created_user_key(client, "scope")
        body = {"input_type": "document", "text": "Annual revenue increased."}
        if supplied:
            body["title"] = supplied
        response = await client.post(
            "/v1/users/scope/resources", json=body, headers={"Idempotency-Key": "resource"}
        )
        assert response.status_code == 202, response.text
        source_id = response.json()["source_id"]
        assert process_one(
            config,
            make_conninfo(dsn, options="-c role=oam_queue"),
            make_conninfo(dsn, options="-c role=oam_content"),
            models=models,
            worker_id="generated-title-worker",
        )
    expected = supplied or (
        generated.strip()
        if generated == "  Annual  report  "
        else "Synthetic medical measurements."
    )
    with psycopg.connect(dsn) as connection:
        row = connection.execute(
            "SELECT title FROM sources WHERE tenant_id=%s AND user_id='scope' AND source_id=%s",
            (tenant, source_id),
        ).fetchone()
    assert row == (expected,)
    assert models.generation_calls == ["abstract"]
