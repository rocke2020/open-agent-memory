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
from oam.indexing.store import IndexStore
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
        body = {"input_type": "document", "text": source_text, "indexing_mode": "generative"}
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


@pytest.mark.parametrize("mode", [None, "light", "generative"])
async def test_resource_operation_retry_preserves_the_accepted_abstract_policy(
    core_database, monkeypatch, tmp_path, mode
):
    dsn, _, headers = core_database
    worker_path = tmp_path / "worker.yaml"
    worker_path.write_text("resource: {indexing_mode: generative, generate_abstract: true}\n")
    config = load_config(worker_path).config
    app = create_api_only_app(worker_path if mode else ROOT / "configs/oam.yaml")
    models = SyntheticIndexModels()
    queue_dsn = make_conninfo(dsn, options="-c role=oam_queue")
    content_dsn = make_conninfo(dsn, options="-c role=oam_content")
    source_text = "Annual revenue increased."

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test", headers=headers
        ) as client,
    ):
        await use_created_user_key(client, "scope")
        body = {"input_type": "document", "text": source_text}
        if mode is not None:
            body["indexing_mode"] = mode
        response = await client.post(
            "/v1/users/scope/resources",
            json=body,
            headers={"Idempotency-Key": "resource"},
        )
        assert response.status_code == 202, response.text
        receipt = response.json()
        resource = f"/v1/users/scope/resources/{receipt['source_id']}"
        operation = f"/v1/users/scope/operations/{receipt['operation_id']}"

        # Leave the work claimed after resolving the abstract, before terminal completion.
        with monkeypatch.context() as patch:
            patch.setattr(IndexStore, "finish", lambda self: None)
            assert process_one(config, queue_dsn, content_dsn, models=models, worker_id="first")
        before = (await client.get(resource)).json()
        assert before["metadata"]["indexing_mode"] == (mode or "light")
        if mode == "generative":
            assert before["abstract_status"] == "current"
            assert before["abstract"] and before["abstract"] != source_text and before["title"]
        else:
            assert before["abstract_status"] == "skipped"
            assert before["abstract"] is None and before["title"] == source_text

        cancelled = await client.post(operation + "/cancel")
        assert cancelled.status_code == 200, cancelled.text
        retried = await client.post(operation + "/retry", headers={"Idempotency-Key": "retry"})
        assert retried.status_code == 201, retried.text
        during = (await client.get(resource)).json()
        assert during["abstract"] == before["abstract"]

        assert process_one(config, queue_dsn, content_dsn, models=models, worker_id="retry")
        after = (await client.get(resource)).json()
        assert after["operation_id"] == retried.json()["operation_id"]
        assert after["operation_status"] == "succeeded"
        assert after["source_searchable"] is True
        assert after["abstract_status"] == before["abstract_status"]
        assert (after["abstract"], after["title"]) == (before["abstract"], before["title"])
        assert models.generation_calls == (["abstract"] if mode == "generative" else [])
