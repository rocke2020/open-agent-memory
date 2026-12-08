"""Resource titles and abstracts published by the real source worker."""

# ruff: noqa: F811

import json
from pathlib import Path

import httpx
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


@pytest.mark.parametrize(
    ("supplied", "word_count", "reuse_text"),
    [(None, 3, False), ("Caller  title", 400, True), ("Caller  title", 401, False)],
)
@pytest.mark.parametrize("generated", ["  Annual  report  ", None, "x" * 257, "bad\x00title"])
async def test_worker_publishes_resource_title_and_abstract(
    core_database, supplied, word_count, reuse_text, generated
):
    class TitledModels(SyntheticIndexModels):
        def generate(self, role, **kwargs):
            result = super().generate(role, **kwargs)
            if role == "abstract":
                assert "Aim for at most 400 words" in kwargs["system"]
                assert "including its punctuation and whitespace" in kwargs["system"]
                value = json.loads(result.content)
                if generated is not None:
                    value["title"] = generated
                return result.model_copy(update={"content": json.dumps(value)})
            return result

    dsn, _, headers = core_database
    config = load_config(ROOT / "configs/oam.yaml").config
    app = create_api_only_app(ROOT / "configs/oam.yaml")
    models = TitledModels()
    source_text = "  " + "word " * (word_count - 2) + "\nannual\t—\tmeasurements.\n"
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test", headers=headers
        ) as client,
    ):
        await use_created_user_key(client, "scope")
        body = {"input_type": "document", "text": source_text}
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
        detail = await client.get(f"/v1/users/scope/resources/{source_id}")
        assert detail.status_code == 200, detail.text
    resource = detail.json()
    assert resource["source_searchable"] is True
    assert resource["operation_status"] == "succeeded"
    assert resource["abstract_status"] == "current"
    assert resource["abstract"] == (
        source_text if reuse_text else "Synthetic medical measurements."
    )
    expected_title = supplied or (
        generated.strip()
        if generated == "  Annual  report  "
        else "Synthetic medical measurements."
    )
    assert resource["title"] == expected_title
    assert models.generation_calls == ([] if reuse_text else ["abstract"])
