"""A split introduction still needs one source-backed identity through retain and recall."""

import json

import psycopg
import pytest
from test_extraction_references import ReferenceModels, retain, run_source
from test_extraction_references import core_database as core_database
from test_extraction_references import reference_client as reference_client

from oam.models.runtime import ModelOutputError, ModelResult, Usage
from oam.workers import index_source

pytestmark = pytest.mark.integration


class IntroductionModels(ReferenceModels):
    introduction = "My name is Miranda, I live in Lima, please call me Pip."

    def generate(self, role, **kwargs):
        if role != "extraction":
            return super().generate(role, **kwargs)
        request = json.loads(kwargs["user"])
        self.inputs.append(request)
        assert "items" not in request
        grouped = "passages" in request
        text = (request["passages"][0] if grouped else request)["center"]["text"]
        pip = dict(name="Pip", quote="Pip", object="nickname", decision="new")
        facts = [dict(text=text, quote=text, entity_mentions=[pip])]
        if text == self.introduction:
            ref = request["reference_facts"][0]
            pip.update(
                decision="same",
                reference_id=ref["id"],
                reference_name_id=ref["entities"][0]["name_id"],
            )
            facts = [
                dict(
                    text="The user prefers Pip.",
                    quote=text,
                    entity_mentions=[
                        dict(name="Miranda", quote="Miranda", object="nickname", decision="new"),
                        pip,
                    ],
                    entity_aliases=[
                        dict(canonical_name="Pip", alias="Miranda", object="nickname", quote=text)
                    ],
                ),
                dict(
                    text="Miranda lives in Lima.",
                    quote="I live in Lima",
                    entity_mentions=[
                        dict(name="Lima", quote="Lima", object="city", decision="new")
                    ],
                ),
            ]
        if grouped:
            for fact in facts:
                fact["passage_id"] = "p0"
        content = dict(outcome="facts", facts=facts)
        return ModelResult(
            content=json.dumps(content),
            usage=Usage(
                input_tokens=30,
                output_tokens=20,
                total_tokens=50,
                reasoning_tokens=8,
                coverage="complete",
            ),
        )


async def test_split_introduction_reuses_known_entity_and_preserves_claims(reference_client):
    client, dsn, _, config, app = reference_client
    models = app.state.runtime.models = IntroductionModels()
    await retain(client, "nickname", ["Pip is my nickname."])
    assert run_source(dsn, config, models)
    await retain(client, "intro", [models.introduction])
    assert run_source(dsn, config, models)
    with psycopg.connect(dsn) as connection:
        names = {
            name: (entity, kind)
            for name, entity, kind in connection.execute(
                "SELECT name_text,entity_id,name_kind FROM entity_names"
            )
        }
        anchor = names["Pip"][0]
        assert names["Miranda"] == (anchor, "alias")
        assert names["Lima"][0] != anchor
        claims = connection.execute(
            "SELECT m.canonical_claim FROM memories m JOIN unit_entities u "
            "ON u.unit_id=m.memory_id WHERE u.entity_id=%s ORDER BY 1",
            (anchor,),
        ).fetchall()
        assert claims == [
            ("Pip is my nickname.",),
            ("The user prefers Pip.",),
        ]
        assert connection.execute(
            "SELECT quote FROM entity_name_support WHERE support_kind='alias'"
        ).fetchall() == [(models.introduction,)]
        usage = connection.execute(
            "SELECT usage FROM index_stage_results WHERE stage_key LIKE 'extract:%' "
            "AND jsonb_array_length(output->'facts')=2"
        ).fetchone()[0]
        assert (usage["total_tokens"], usage["reasoning_tokens"]) == (50, 8)
    for name in ("Pip", "Miranda"):
        response = await client.post(
            "/v1/recall",
            json={"user_id": "lin", "query": f"Where does {name} live?", "recall_level": "normal"},
        )
        assert response.status_code == 200, response.text
        assert "Lima" in response.json()["context"]
    detail_path = f"/v1/users/lin/entities/{anchor}/memories"
    detail = (await client.get(detail_path)).json()
    assert detail["aliases"] == ["Miranda"]
    witness = next(
        item for item in detail["items"] if len(item["source_chunks"][0]["mention_spans"]) == 2
    )
    chunk = witness["source_chunks"][0]
    assert chunk["text"] == models.introduction
    assert {chunk["text"][start:end] for start, end in chunk["mention_spans"]} == {"Miranda", "Pip"}
    removed = await client.delete(f"/v1/users/lin/memories/{witness['unit_id']}")
    assert removed.status_code == 202, removed.text
    remaining = (await client.get(detail_path)).json()
    assert remaining["aliases"] == []
    assert remaining["original_names"] == ["Pip"]
    assert len(remaining["items"]) == 1
    with psycopg.connect(dsn) as connection:
        assert connection.execute(
            "SELECT count(*) FROM memories WHERE canonical_claim='Miranda lives in Lima.'"
        ).fetchone() == (1,)


@pytest.mark.parametrize("reference_client", [(8, 2)], indirect=True)
async def test_grouped_alias_witness_survives_publication_retry(reference_client, monkeypatch):
    client, dsn, _, config, _ = reference_client
    models = IntroductionModels()
    await retain(client, "nickname", ["Pip is my nickname."])
    assert run_source(dsn, config, models)
    operation = await retain(client, "intro", [models.introduction, "Thanks."])

    def interrupted(*args, **kwargs):
        raise ModelOutputError("interrupted before publication", usage=Usage(total_tokens=0))

    with monkeypatch.context() as patch:
        patch.setattr(index_source, "_publish_facts", interrupted)
        with pytest.raises(ModelOutputError, match="interrupted before publication"):
            run_source(dsn, config, models)
    assert "passages" in models.inputs[1] and len(models.inputs) == 2
    retry = await client.post(
        f"/v1/users/lin/operations/{operation}/retry", headers={"Idempotency-Key": "resume"}
    )
    assert retry.status_code == 201, retry.text
    assert run_source(dsn, config, models)
    assert len(models.inputs) == 2
    entities = (await client.get("/v1/users/lin/entities")).json()["items"]
    assert {e["name"]: e["memory_count"] for e in entities} == {"Pip": 2, "Lima": 1}
    anchor = next(e["entity_id"] for e in entities if e["name"] == "Pip")
    detail = await client.get(f"/v1/users/lin/entities/{anchor}/memories")
    assert detail.json()["aliases"] == ["Miranda"]


@pytest.mark.parametrize("role", ["assistant", "user"])
async def test_assistant_or_caller_dated_claims_keep_original_support(reference_client, role):
    client, dsn, _, config, _ = reference_client
    models = IntroductionModels()
    await retain(client, "nickname", ["Pip is my nickname."])
    assert run_source(dsn, config, models)
    annotations = (
        [
            {
                "role": "event",
                "start": "2026-09-24T08:00:00Z",
                "end": "2026-09-24T09:00:00Z",
                "quote": "please call me Pip",
            }
        ]
        if role == "user"
        else []
    )
    response = await client.post(
        "/v1/retain",
        headers={"Idempotency-Key": "intro"},
        json={
            "user_id": "lin",
            "input_type": "interaction",
            "messages": [
                {
                    "role": role,
                    "content": models.introduction,
                    "event_time": "2026-09-24T09:00:00Z",
                    "learning_eligible": True,
                    "temporal_annotations": annotations,
                }
            ],
        },
    )
    assert response.status_code == 202, response.text
    assert run_source(dsn, config, models)
    with psycopg.connect(dsn) as connection:
        quotes = connection.execute(
            "SELECT locator->>'quote' FROM search_units WHERE kind='fact' ORDER BY 1"
        ).fetchall()
        assert quotes == [
            ("I live in Lima",),
            (models.introduction,),
            ("Pip is my nickname.",),
        ]
        assert connection.execute(
            "SELECT count(*) FROM entity_names WHERE name_kind='alias'"
        ).fetchone() == (int(role == "user"),)
    assert len(models.inputs) == 2


@pytest.mark.parametrize("reverse", [False, True])
async def test_new_names_share_one_identity_with_multiple_independent_claims(
    reference_client, reverse
):
    client, dsn, _, config, _ = reference_client
    source = "I am Sam.\nMy studio is Opal. Please call me Red."

    class FreshNames(ReferenceModels):
        def generate(self, role, **kwargs):
            if role != "extraction":
                return super().generate(role, **kwargs)
            self.inputs.append(json.loads(kwargs["user"]))
            assert len(self.inputs) == 1
            pair = [dict(name=n, quote=n, object="person", decision="new") for n in ("Sam", "Red")]
            facts = [
                dict(
                    text="Sam goes by Red.",
                    quote=source,
                    entity_aliases=[
                        dict(canonical_name="Sam", alias="Red", object="person", quote=source)
                    ],
                    entity_mentions=pair[::-1] if reverse else pair,
                ),
                dict(
                    text="My studio is Opal.",
                    quote="My studio is Opal.",
                    entity_mentions=[
                        dict(name="Opal", quote="Opal", object="studio", decision="new")
                    ],
                ),
                dict(
                    text="Please call me Red.",
                    quote="Please call me Red.",
                    entity_mentions=[dict(pair[1], decision="same")],
                ),
            ]
            body = dict(outcome="facts", facts=facts)
            return ModelResult(
                content=json.dumps(body),
                usage=Usage(input_tokens=5, output_tokens=4, total_tokens=9, coverage="complete"),
            )

    await retain(client, "first-intro", [source])
    assert run_source(dsn, config, FreshNames())
    response = await client.get("/v1/users/lin/entities")
    entities = response.json()["items"]
    assert {e["name"]: e["memory_count"] for e in entities} == {"Sam": 2, "Opal": 1}
    entity = next(e["entity_id"] for e in entities if e["name"] == "Sam")
    detail = (await client.get(f"/v1/users/lin/entities/{entity}/memories")).json()
    assert detail["aliases"] == ["Red"]
    assert detail["original_names"] == ["Sam"]


@pytest.mark.parametrize("reference_client", [(8, 2)], indirect=True)
async def test_optional_mentions_keep_cited_claims_and_report_omissions_on_retry(
    reference_client, monkeypatch
):
    client, dsn, _, config, app = reference_client
    texts = (
        "My colleague Tessa and Eli handle shipping.",
        "I will remind your colleague on Monday.",
    )

    class Mentions(ReferenceModels):
        def generate(self, role, **kwargs):
            if role != "extraction":
                return super().generate(role, **kwargs)
            self.inputs.append(json.loads(kwargs["user"]))
            facts = [
                dict(
                    passage_id="p0",
                    text=texts[0],
                    quote=texts[0],
                    entity_mentions=[
                        dict(name="Tessa", quote="Tessa", object="person", decision="new"),
                        dict(name="Eli", quote="Eli", object="other", decision="new"),
                        dict(name="ship", quote="ship", object="shipping", decision="new"),
                    ],
                ),
                dict(
                    passage_id="p1",
                    text=texts[1],
                    quote=texts[1],
                    entity_mentions=[
                        dict(name="colleague", quote="colleague", object="person", decision="same"),
                    ],
                ),
            ]
            return ModelResult(
                content=json.dumps(dict(outcome="facts", facts=facts)),
                usage=Usage(
                    input_tokens=30, output_tokens=20, total_tokens=50, coverage="complete"
                ),
            )

    models = app.state.runtime.models = Mentions()
    response = await client.post(
        "/v1/retain",
        headers={"Idempotency-Key": "fragments"},
        json={
            "user_id": "lin",
            "input_type": "interaction",
            "messages": [
                dict(
                    role=role,
                    content=text,
                    learning_eligible=True,
                    event_time="2026-09-24T09:00:00Z",
                )
                for role, text in zip(("user", "assistant"), texts, strict=True)
            ],
        },
    )
    assert response.status_code == 202, response.text
    operation = response.json()["operation_id"]

    def interrupted(*args, **kwargs):
        raise ModelOutputError("before publication", usage=Usage(total_tokens=0))

    with monkeypatch.context() as patch:
        patch.setattr(index_source, "_publish_facts", interrupted)
        with pytest.raises(ModelOutputError, match="before publication"):
            run_source(dsn, config, models)
    response = await client.post(
        f"/v1/users/lin/operations/{operation}/retry", headers={"Idempotency-Key": "try-again"}
    )
    assert response.status_code == 201, response.text
    assert run_source(dsn, config, models)
    assert len(models.inputs) == 1
    final = (await client.get(f"/v1/users/lin/operations/{response.json()['operation_id']}")).json()
    assert final["status"] == "succeeded"
    state = final["stage_state"]
    assert state["extraction_coverage"] == "complete"
    assert state["entity_coverage"] == "partial"
    assert [(x["output_index"], x["code"]) for x in state["extraction_diagnostics"]] == [
        (0, "omitted_word_fragment"),
        (1, "omitted_unproven_spelling"),
    ]
    with psycopg.connect(dsn) as db:
        assert {z[0] for z in db.execute("SELECT name_text FROM entity_names")} == {"Tessa", "Eli"}
        assert set(
            db.execute(
                "SELECT locator->>'role',locator->>'quote' FROM search_units WHERE kind='fact'"
            )
        ) == {("user", texts[0]), ("assistant", texts[1])}
    recall = await client.post(
        "/v1/recall",
        json={
            "user_id": "lin",
            "query": "Tessa shipping colleague reminder",
            "recall_level": "fast",
            "allow_partial": False,
        },
    )
    assert recall.status_code == 200, recall.text
    data = recall.json()
    assert data["diagnostics"]["readiness"] == "ready"
    assert all(t in data["context"] for t in texts)
