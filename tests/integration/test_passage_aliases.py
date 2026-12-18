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


async def test_paired_naming_then_correction_keeps_the_second_subject(reference_client):
    client, dsn, _, config, _ = reference_client
    introduction = "A violinist arrived with her aunt."
    naming = "The violinist is named Mira and her aunt is named Beth."
    later = "Beth brought the instrument."
    correction = "I was wrong about Mira. Her actual name is Mika."

    class Names(ReferenceModels):
        def generate(self, role, **kwargs):
            if role != "extraction":
                return super().generate(role, **kwargs)
            envelope = json.loads(kwargs["user"])
            text = envelope["center"]["text"]
            fact = dict(text=text, quote=text, entity_mentions=[])

            def mention(name, handle, existing=False):
                m = dict(
                    name=name, quote=name, object=handle, decision="same" if existing else "new"
                )
                if existing:
                    ref, label = next(
                        (r, n)
                        for r in envelope["reference_facts"]
                        for n in r.get("entities", ())
                        if n["name"] == name
                    )
                    m.update(reference_id=ref["id"], reference_name_id=label["name_id"])
                fact["entity_mentions"].append(m)

            if text == introduction:
                mention("violinist", "a")
                mention("aunt", "b")
            elif text == naming:
                for handle, title, name in (("a", "violinist", "Mira"), ("b", "aunt", "Beth")):
                    mention(title, handle, True)
                    mention(name, handle)
                    fact.setdefault("entity_aliases", []).append(
                        dict(object=handle, canonical_name=title, alias=name, quote=text)
                    )
            elif text == later:
                mention("Beth", "b", True)
            else:
                assert text == correction
                mention("Mira", "a", True)
                mention("Mika", "a")
                fact["name_change"] = dict(
                    kind="correction", old="Mira", new="Mika", object="a", quote=text
                )
            return ModelResult(
                content=json.dumps(dict(outcome="facts", facts=[fact])),
                usage=Usage(input_tokens=5, output_tokens=4, total_tokens=9, coverage="complete"),
            )

    async def lookup(spelling):
        response = await client.get("/v1/users/lin/entities", params={"query": spelling})
        (item,) = response.raise_for_status().json()["items"]
        return item["entity_id"], item["name"]

    models = Names()
    for i, text in enumerate((introduction, naming, later, correction)):
        await retain(client, f"naming-{i}", [text])
        assert run_source(dsn, config, models)
        if text == naming:
            musician = await lookup("violinist")
            relative = await lookup("aunt")
            assert musician[0] != relative[0]
            assert await lookup("Mira") == musician
            assert await lookup("Beth") == relative
    assert await lookup("Mira") == await lookup("Mika") == (musician[0], "Mika")
    assert await lookup("Beth") == relative
    for mode in ("fast", "normal"):
        res = await client.post(
            "/v1/recall",
            json=dict(
                user_id="lin",
                query="Who is the violinist's aunt?",
                recall_level=mode,
                overrides={"context_max_tokens": 1200},
            ),
        )
        data = res.raise_for_status().json()
        assert data["context_tokens"] <= 1200
        assert correction in data["context"] and naming in data["context"]


async def test_han_declaration_offsets_survive_publication_and_recall(reference_client):
    client, dsn, _, config, app = reference_client
    source = "两只小狗都取了名字。花狗叫麦芽，黄狗叫豆皮。周末去打疫苗。"
    pairs = (("花狗", "麦芽"), ("黄狗", "豆皮"))

    class NamedPets(ReferenceModels):
        def generate(self, role, **kwargs):
            if role != "extraction":
                return super().generate(role, **kwargs)
            self.inputs.append(json.loads(kwargs["user"]))
            fact = dict(
                text="用户给小狗取名：花狗叫麦芽，黄狗叫豆皮。",
                quote=source.split("周末")[0],
                entity_aliases=[
                    dict(
                        object=f"pet{i}",
                        canonical_name=right,
                        alias=left,
                        quote=left + "叫" + right,
                    )
                    for i, (left, right) in enumerate(pairs)
                ],
                entity_mentions=[
                    dict(name=name, quote=name, object=f"pet{i}", decision="new")
                    for i, pair in enumerate(pairs)
                    for name in pair
                ],
            )
            return ModelResult(
                content=json.dumps(dict(outcome="facts", facts=[fact])),
                usage=Usage(input_tokens=10, output_tokens=8, total_tokens=18, coverage="complete"),
            )

    models = app.state.runtime.models = NamedPets()
    await retain(client, "new-pets", [source])
    assert run_source(dsn, config, models)
    assert len(models.inputs) == 1
    listed = await client.get("/v1/users/lin/entities")
    assert listed.status_code == 200
    ids = {e["name"]: e["entity_id"] for e in listed.json()["items"]}
    assert len(set(ids.values())) == 2
    with psycopg.connect(dsn) as connection:
        mentions = connection.execute(
            "SELECT entity_id, source_mentions FROM unit_entities WHERE entity_id IS NOT NULL"
        ).fetchall()
    assert len(mentions) == 2
    for entity, spans in mentions:
        assert {m["name"] for m in spans} == set(
            next(pair for pair in pairs if ids[pair[1]] == entity)
        )
        for m in spans:
            assert source[slice(*m["span"])] == m["name"]
    for left, right in pairs:
        response = await client.get(f"/v1/users/lin/entities/{ids[right]}/memories")
        assert response.json()["aliases"] == [left]
        for mode in ("fast", "normal"):
            answer = await client.post(
                "/v1/recall",
                json={"user_id": "lin", "query": f"{left}叫什么名字？", "recall_level": mode},
            )
            assert answer.status_code == 200, answer.text
            assert left + "叫" + right in answer.json()["context"]
    assert len(models.inputs) == 1


@pytest.mark.parametrize("reference_client", [(0, 1)], indirect=True)
@pytest.mark.parametrize("interrupt", [False, True])
async def test_later_new_name_yields_to_pending_user_declaration(
    reference_client, monkeypatch, interrupt
):
    """The acknowledgement may finish first. It cannot preempt the earlier alias."""
    from threading import Event

    client, dsn, _, config, app = reference_client
    intro = "My workshop Nightfall is also called Ember."
    later = "I will send the Ember schedule tomorrow."
    independent = "Maple is my cat."
    second_saved, third_published = Event(), Event()
    calls = []
    publish = index_source._publish_facts
    checkpoint = index_source.IndexStore.checkpoint

    def saved(store, stage, *args, **kwargs):
        result = checkpoint(store, stage, *args, **kwargs)
        if stage.startswith("extract:") and result["facts"][0]["quote"] == later:
            second_saved.set()
        return result

    def published(store, owners, result, *args, **kwargs):
        ids = publish(store, owners, result, *args, **kwargs)
        if result.facts[0].quote == independent:
            third_published.set()
        return ids

    monkeypatch.setattr(index_source.IndexStore, "checkpoint", saved)
    monkeypatch.setattr(index_source, "_publish_facts", published)

    class AliasRace(ReferenceModels):
        def generate(self, role, **kwargs):
            if role != "extraction":
                return super().generate(role, **kwargs)
            text = json.loads(kwargs["user"])["center"]["text"]
            calls.append(text)
            if text == intro:
                assert third_published.wait(8), "independent work should publish"
                if interrupt and calls.count(intro) == 1:
                    raise ModelOutputError("interrupted declaration", usage=Usage(total_tokens=0))
            if text == independent:
                assert second_saved.wait(6), "later claim must finish first"
            names = (
                ("Nightfall", "Ember")
                if text == intro
                else ("Ember",)
                if text == later
                else ("Maple",)
            )
            fact = dict(
                text=text,
                quote=text,
                entity_mentions=[dict(name=n, quote=n, decision="new", object="a") for n in names],
            )
            if text == intro:
                fact["entity_aliases"] = [
                    dict(canonical_name="Nightfall", alias="Ember", quote=text, object="a")
                ]
            return ModelResult(
                content=json.dumps(dict(outcome="facts", facts=[fact])),
                usage=Usage(input_tokens=5, output_tokens=4, total_tokens=9, coverage="complete"),
            )

    models = app.state.runtime.models = AliasRace()
    response = await client.post(
        "/v1/retain",
        headers={"Idempotency-Key": "overlap"},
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
                for role, text in (("user", intro), ("assistant", later), ("user", independent))
            ],
        },
    )
    op = response.raise_for_status().json()["operation_id"]
    if interrupt:
        with pytest.raises(ModelOutputError, match="interrupted declaration"):
            run_source(dsn, config, models)
        retry = await client.post(
            f"/v1/users/lin/operations/{op}/retry", headers={"Idempotency-Key": "resume-overlap"}
        )
        assert retry.status_code == 201, retry.text
    assert run_source(dsn, config, models)
    assert calls.count(later) == calls.count(independent) == 1
    assert calls.count(intro) == 1 + int(interrupt)

    async def lookup(name):
        response = await client.get("/v1/users/lin/entities", params={"query": name})
        (item,) = response.raise_for_status().json()["items"]
        return item["entity_id"]

    assert await lookup("Nightfall") == await lookup("Ember") != await lookup("Maple")
    with psycopg.connect(dsn) as conn:
        assert conn.execute(
            "SELECT quote FROM entity_name_support WHERE support_kind='alias'"
        ).fetchall() == [(intro,)]
        assert conn.execute("SELECT count(*) FROM search_units WHERE kind='fact'").fetchone() == (
            3,
        )
