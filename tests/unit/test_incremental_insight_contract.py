"""Incremental synthesis validates dispositions, targets and complete input bounds."""

import json
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from oam.config import ModelsConfig, load_config
from oam.indexing import consolidation, extraction
from oam.indexing.batch import BatchBudgetModels, run_batch
from oam.models.runtime import ModelResult, Usage

CONFIG = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config


def inputs():
    facts = tuple(
        extraction.InsightInput(id=name, text=text, source_refs=("source:1",))
        for name, text in (("new", "The approval rule changed."), ("old", "Approval is required."))
    )
    target = {
        "id": "policy",
        "revision": 1,
        "text": "Approval is required.",
        "title": "Deployment approval",
        "retrieval_text": "Deployment approval",
        "subtype": "projects",
        "supports": [{"id": "old", "revision": 1}, {"id": "prior", "revision": 1}],
    }
    return facts, target


class Reply:
    def __init__(self, actions):
        self.actions = actions
        self.requests = []

    def generate(self, role, **kwargs):
        self.requests.append((role, kwargs))
        return ModelResult(content=json.dumps({"actions": self.actions}), usage=Usage())


def update(**changes):
    return {
        "action": "UPDATE",
        "target_id": "policy",
        "text": "Approval is required; the approval rule changed.",
        "title": "Deployment approval",
        "retrieval_text": "Deployment approval",
        "subtype": "projects",
        "support_ids": ["new"],
        "seed_ids": ["new"],
        **changes,
    }


def synthesize(model, config=CONFIG):
    facts, target = inputs()
    return extraction.consolidate_insights(
        model,
        facts=facts,
        seeds=("new",),
        targets=(target,),
        config=config,
        timeout_seconds=10,
    )


@pytest.mark.parametrize("completion_bound", [8192, 64000, None])
def test_incremental_update_accepts_one_new_fact_and_uses_dedicated_completion_bound(
    completion_bound,
):
    model = Reply([update()])
    config = CONFIG.model_copy(
        update={
            "index": CONFIG.index.model_copy(
                update={"insight_max_output_tokens": completion_bound}
            ),
            "extraction": CONFIG.extraction.model_copy(update={"max_output_tokens": 4096}),
        }
    )
    result = synthesize(model, config)
    assert result.actions[0].target_id == "policy"
    assert result.actions[0].title == "Deployment approval"
    assert result.actions[0].support_ids == ("new",)
    assert result.actions[0].expected_revision == 1
    role, request = model.requests[0]
    assert role == "insights"
    assert request["max_output_tokens"] == completion_bound
    prompt = json.loads(request["user"])
    assert prompt["targets"][0]["text"] == "Approval is required."
    assert prompt["seed_ids"] == ["new"]
    for action in ("CREATE", "UPDATE", "KEEP_TEXT", "NO_INSIGHT"):
        assert f"{action} requires action, seed_ids" in request["system"]


@pytest.mark.parametrize(
    "actions",
    [
        [],
        [update(seed_ids=[])],
        [update(), update()],
        [update(target_id="unseen")],
        [update(expected_revision=2)],
        [update(support_ids=["unseen"])],
        [update(action="CREATE", target_id=None)],
        [update(action="NO_CHANGE", text=None, retrieval_text=None, subtype=None, support_ids=[])],
    ],
)
def test_incremental_rejects_lost_duplicate_stale_or_unsupported_actions(actions):
    with pytest.raises(extraction.ExtractionError):
        synthesize(Reply(actions))


@pytest.mark.parametrize("title", [None, "", " \t", "x" * 121])
def test_incremental_update_rejects_missing_title(title):
    action = update(title=title)
    if title is None:
        action.pop("title")
    with pytest.raises(extraction.ExtractionError):
        synthesize(Reply([action]))


def test_incremental_update_can_retitle_the_same_insight():
    result = synthesize(Reply([update(title="Production deployment approval")]))
    assert result.actions[0].title == "Production deployment approval"
    assert result.actions[0].target_id == "policy"


def test_incremental_language_counts_retained_messages_without_repeating_them():
    facts, target = inputs()
    facts = (
        facts[0].model_copy(update={"source_message_id": "private-new", "source_language": "en"}),
        facts[1].model_copy(update={"source_message_id": "private-old", "source_language": "zh"}),
        facts[0].model_copy(
            update={"id": "second", "source_message_id": "private-new", "source_language": "en"}
        ),
    )
    target["source_languages"] = {"private-old": "zh", "private-omitted": "zh-cn"}
    model = Reply([update()])
    extraction.consolidate_insights(
        model, facts=facts, seeds=("new",), targets=(target,), config=CONFIG, timeout_seconds=10
    )
    request = json.loads(model.requests[0][1]["user"])
    assert [fact["source_message"] for fact in request["facts"]] == [1, 2, 1]
    assert request["targets"][0]["retained_source_languages"] == {"zh": 1, "zh-cn": 1}
    assert request["targets"][0]["retained_source_messages"] == [2]
    assert request["targets"][0]["output_language"] == "zh"
    assert "private-" not in model.requests[0][1]["user"]


def test_creation_language_hint_counts_messages_instead_of_facts():
    facts = tuple(
        extraction.InsightInput(
            id=str(index),
            text="A supporting fact about practice.",
            source_refs=("private",),
            source_message_id=message,
            source_language=language,
        )
        for index, (message, language) in enumerate(
            [("a", "en"), ("a", "en"), ("a", "en"), ("b", "zh"), ("c", "zh-CN")]
        )
    )

    envelope = extraction.consolidation_envelope(facts, tuple(fact.id for fact in facts), ())
    assert envelope["creation_language"] == "zh"


@pytest.mark.parametrize("legacy_recall_config", [False, True])
def test_resumed_batch_can_publish_an_update_to_a_frozen_target(monkeypatch, legacy_recall_config):
    facts, target = inputs()
    stored_target = {**target, "vector": [1.0, 0.0]}
    body = "fact" + " fact" * 280
    model = Reply([update(text=body)])
    store = MagicMock(
        config=CONFIG, generation_id="generation", batch_id="batch", retrospective=None
    )
    store.claim.operation_id = "batch"
    saved = consolidation._group_inputs(store, facts, ("new",), (target,), [stored_target])
    saved["batch_config"] = CONFIG.model_dump(mode="json")
    saved["batch_config"]["index"]["insight_max_output_tokens"] = 2048
    if legacy_recall_config:
        saved.pop("summary_max_tokens", None)
        saved["batch_config"]["search"].pop("deep")
        saved["batch_config"]["recall"].pop("deep_deadline_seconds")
    else:
        saved["summary_max_tokens"] = 280
    saved["system"] = "Synthesize L2 Insights using the previous worker's recorded instructions."
    saved_digest = consolidation.input_digest(saved)
    connection = store.transaction.return_value.__enter__.return_value
    connection.execute.return_value.fetchone.side_effect = [
        (saved,),
        None,
        ({"l2_seed_policy": "related"},),
    ]
    store.l2_progress.return_value = (set(), "no_insight")
    store.checkpoint.side_effect = lambda stage, inputs, produce: produce().model_dump(mode="json")
    monkeypatch.setattr(BatchBudgetModels, "_reserve", lambda *_: None)
    monkeypatch.setattr(consolidation, "_pending_group", lambda *_: [])
    published = []

    def publish(store, connection, *, targets, prepared, **kwargs):
        published.append((targets[0]["revision"], prepared[0]))

    monkeypatch.setattr(consolidation, "_publish_group", publish)
    run_batch(store, model)

    ((revision, (action, vector)),) = published
    assert revision == action.expected_revision == 1
    assert action.action == "UPDATE"
    assert action.text == body
    assert action.target_id == "policy"
    assert vector == [1.0, 0.0]
    assert model.requests[0][1]["max_output_tokens"] == 2048
    assert model.requests[0][1]["system"] == saved["system"]
    assert json.loads(model.requests[0][1]["user"]) == saved["envelope"]
    assert consolidation.input_digest(saved) == saved_digest


def test_keep_text_with_retained_support_normalizes_to_no_change():
    facts, target = inputs()
    target["supports"].append({"id": "new", "revision": 1})
    model = Reply(
        [
            {
                "action": "KEEP_TEXT",
                "target_id": "policy",
                "support_ids": ["new"],
                "seed_ids": ["new"],
            }
        ]
    )
    result = extraction.consolidate_insights(
        model,
        facts=facts,
        seeds=("new",),
        targets=(target,),
        config=CONFIG,
        timeout_seconds=10,
    )
    assert result.actions[0].action == "NO_CHANGE"
    assert result.actions[0].expected_revision == 1
    request = json.loads(model.requests[0][1]["user"])
    assert request["seed_ids"] == ["new"]
    assert request["facts"][0]["existing_support"] is True


def test_target_without_support_metadata_does_not_mark_offered_facts():
    facts, _ = inputs()
    target = {"id": "policy", "text": "Approval is required."}
    envelope = extraction.consolidation_envelope(facts, ("new",), (target,))
    assert all("existing_support" not in fact for fact in envelope["facts"])


def test_no_insight_accepts_absent_inapplicable_fields():
    result = synthesize(
        Reply(
            [
                update(
                    action="NO_INSIGHT",
                    title=None,
                    target_id=None,
                    text=None,
                    retrieval_text=None,
                    subtype=None,
                    support_ids=[],
                )
            ]
        )
    )
    assert result.actions[0].action == "NO_INSIGHT"


def test_complete_target_that_exceeds_input_budget_fails_before_dispatch():
    facts, target = inputs()
    target["text"] = "Complete historic policy. " * 5000
    model = Reply([update()])
    with pytest.raises(extraction.ExtractionInputTooLongError):
        extraction.consolidate_insights(
            model,
            facts=facts,
            seeds=("new",),
            targets=(target,),
            config=CONFIG,
            timeout_seconds=10,
        )
    assert model.requests == []


@pytest.mark.parametrize(
    "field,value",
    [
        ("insight_seed_max", 2),
        ("insight_candidate_max", 3),
        ("insight_max_output_tokens", 8192),
    ],
)
def test_producing_l2_bounds_bind_enabled_generation_and_not_disabled_generation(field, value):
    from oam.indexing.identity import index_generation

    config = CONFIG.model_copy(update={"models": ModelsConfig()})
    tuned = config.model_copy(update={"index": config.index.model_copy(update={field: value})})
    assert index_generation(config, {}) != index_generation(tuned, {})
    disabled = config.model_copy(
        update={"index": config.index.model_copy(update={"insights_enabled": False})}
    )
    disabled_tuned = tuned.model_copy(
        update={"index": tuned.index.model_copy(update={"insights_enabled": False})}
    )
    assert index_generation(disabled, {}) == index_generation(disabled_tuned, {})


def test_model_boundary_recipe_does_not_require_collection_rebuild(monkeypatch):
    from oam.indexing import identity

    config = CONFIG.model_copy(update={"models": ModelsConfig()})
    disabled = config.model_copy(
        update={"index": config.index.model_copy(update={"insights_enabled": False})}
    )
    enabled_before = identity.index_generation(config, {})
    disabled_before = identity.index_generation(disabled, {})
    monkeypatch.setattr(identity, "INSIGHT_MODEL_RECIPE", "different-model-boundary")
    assert identity.index_generation(config, {}) == enabled_before
    assert identity.index_generation(disabled, {}) == disabled_before


@pytest.mark.parametrize(
    "actions",
    [
        [update(action="NO_INSIGHT", target_id=None)],
        [update(support_ids=["new", "new"])],
        [update(seed_ids=["new", "new"])],
        [update(action="UPDATE", text=" ")],
    ],
)
def test_actions_reject_claims_in_no_insight_and_duplicate_support(actions):
    with pytest.raises(extraction.ExtractionError):
        synthesize(Reply(actions))


def test_create_and_no_insight_can_account_for_different_seeds_in_one_group():
    facts, _ = inputs()
    extra = extraction.InsightInput(
        id="unrelated", text="An isolated report.", source_refs=("other:1",)
    )
    model = Reply(
        [
            update(action="CREATE", target_id=None, support_ids=["new", "old"]),
            update(
                action="NO_INSIGHT",
                title=None,
                target_id=None,
                text=None,
                retrieval_text=None,
                subtype=None,
                support_ids=[],
                seed_ids=["unrelated"],
            ),
        ]
    )
    result = extraction.consolidate_insights(
        model,
        facts=(*facts, extra),
        seeds=("new", "unrelated"),
        targets=(),
        config=CONFIG,
        timeout_seconds=10,
    )
    assert [action.action for action in result.actions] == ["CREATE", "NO_INSIGHT"]


def test_model_projection_excludes_private_state_and_omits_absent_values():
    facts, target = inputs()
    target["vector"] = [0.25, 0.75]
    annotated = facts[0].model_copy(
        update={
            "mentioned_at": datetime(2026, 10, 22, tzinfo=UTC),
            "message_role": extraction.MessageRole.TOOL,
            "temporal_annotations": (
                extraction.TemporalAnnotation(
                    role="event",
                    start="2026-07-03T00:00:00Z",
                    end="2026-07-04T00:00:00Z",
                    quote="on July 3",
                ),
            ),
        }
    )
    model = Reply([update()])
    extraction.consolidate_insights(
        model,
        facts=(annotated, facts[1]),
        seeds=("new",),
        targets=(target,),
        config=CONFIG,
        timeout_seconds=10,
    )
    body = json.loads(model.requests[0][1]["user"])
    assert body == {
        "facts": [
            {
                "id": "new",
                "text": "The approval rule changed.",
                "message_role": "tool",
                "mentioned_at": "2026-10-22T00:00:00Z",
                "temporal_annotations": [
                    {
                        "role": "event",
                        "start": "2026-07-03T00:00:00Z",
                        "end": "2026-07-04T00:00:00Z",
                        "quote": "on July 3",
                    }
                ],
            },
            {"id": "old", "text": "Approval is required.", "existing_support": True},
        ],
        "seed_ids": ["new"],
        "targets": [
            {
                "id": "policy",
                "title": "Deployment approval",
                "text": "Approval is required.",
                "retrieval_text": "Deployment approval",
            }
        ],
    }
    assert annotated.model_dump(mode="json")["source_refs"] == ["source:1"]


@pytest.mark.parametrize("label", [None, "", "Approval is required.", "Deployment approval"])
def test_target_labels_survive_without_redundancy_classification(label):
    facts, target = inputs()
    target["retrieval_text"] = label
    model = Reply([update()])
    extraction.consolidate_insights(
        model, facts=facts, seeds=("new",), targets=(target,), config=CONFIG, timeout_seconds=10
    )
    supplied = json.loads(model.requests[0][1]["user"])["targets"][0]
    assert supplied == {
        "id": "policy",
        "title": "Deployment approval",
        "text": "Approval is required.",
        **({"retrieval_text": label} if label else {}),
    }


def test_keep_text_adds_support_and_binds_exact_captured_claim_and_revision():
    facts, target = inputs()
    stored_claim = "  Exact stored claim." + " fact" * 280 + "  "
    target.update(revision=7, text=stored_claim, title="  Deployment approval  ")
    result = extraction.consolidate_insights(
        Reply(
            [
                {
                    "action": "KEEP_TEXT",
                    "target_id": "policy",
                    "support_ids": ["new"],
                    "seed_ids": ["new"],
                }
            ]
        ),
        facts=facts,
        seeds=("new",),
        targets=(target,),
        config=CONFIG,
        timeout_seconds=10,
    )
    action = result.actions[0]
    assert (action.action, action.expected_revision) == ("UPDATE", 7)
    assert action.title == "  Deployment approval  "
    assert (action.text, action.retrieval_text, action.subtype) == (
        stored_claim,
        "Deployment approval",
        "projects",
    )
    assert action.support_ids == ("new",)


@pytest.mark.parametrize(
    "changes",
    [
        {"target_id": "unknown"},
        {"support_ids": []},
        {"support_ids": ["old"]},
        {"support_ids": ["unknown"]},
        {"text": "Replacement"},
        {"expected_revision": 1},
    ],
)
def test_keep_text_rejects_unknown_or_unsupported_decisions(changes):
    decision = {
        "action": "KEEP_TEXT",
        "target_id": "policy",
        "support_ids": ["new"],
        "seed_ids": ["new"],
        **changes,
    }
    with pytest.raises(extraction.ExtractionError):
        synthesize(Reply([decision]))


def test_two_distinct_seed_decisions_cannot_address_one_target():
    facts, target = inputs()
    model = Reply(
        [
            {
                "action": "KEEP_TEXT",
                "target_id": "policy",
                "support_ids": [seed],
                "seed_ids": [seed],
            }
            for seed in ("new", "old")
        ]
    )
    with pytest.raises(extraction.ExtractionError, match="duplicate.*target"):
        extraction.consolidate_insights(
            model,
            facts=facts,
            seeds=("new", "old"),
            targets=(target,),
            config=CONFIG,
            timeout_seconds=10,
        )


@pytest.mark.parametrize("shared_batch", [False, True])
def test_label_budget_matches_dispatch_and_ignores_private_source_metadata(shared_batch):
    from oam.indexing.consolidation import _pack_facts

    facts, target = inputs()
    facts = tuple(
        fact.model_copy(update={"source_refs": ("private provenance " * 10000,)}) for fact in facts
    )
    expected = {
        "facts": [
            {"id": "new", "text": "The approval rule changed."},
            {"id": "old", "text": "Approval is required.", "existing_support": True},
        ],
        "seed_ids": ["new"],
        "targets": [
            {
                "id": "policy",
                "title": "Deployment approval",
                "text": "Approval is required.",
                "retrieval_text": "Deployment approval",
            }
        ],
    }
    bound = extraction.model_input_tokens(extraction.INCREMENTAL_INSIGHT_SYSTEM, expected)
    config = CONFIG.model_copy(
        update={"extraction": CONFIG.extraction.model_copy(update={"max_input_tokens": bound})}
    )
    assert _pack_facts(facts, ("new",), (target,), config) == facts
    config = config.model_copy(
        update={"index": config.index.model_copy(update={"generation_token_budget": 100000})}
    )
    assert _pack_facts(facts, ("new",), (target,), config) == facts
    model = Reply([update()])

    def synthesize_facts():
        captured_request = (
            {
                "system": extraction.INCREMENTAL_INSIGHT_SYSTEM,
                "envelope": extraction.consolidation_envelope(facts, ("new",), (target,)),
                "batch_config": config.model_dump(mode="json"),
            }
            if shared_batch
            else None
        )
        return extraction.consolidate_insights(
            model,
            facts=facts,
            seeds=("new",),
            targets=(target,),
            config=config,
            timeout_seconds=10,
            captured_request=captured_request,
        )

    synthesize_facts()
    assert json.loads(model.requests[0][1]["user"]) == expected
    target["retrieval_text"] = "Label-only context " * 5000
    assert _pack_facts(facts, ("new",), (target,), config) is None
    with pytest.raises(extraction.ExtractionInputTooLongError):
        synthesize_facts()
    assert len(model.requests) == 1


@pytest.mark.parametrize("size", [200, 280, 281])
@pytest.mark.parametrize("incremental", [True, False])
def test_insight_summary_token_target_is_advisory(size, incremental):
    from oam.retrieval.context import context_token_count

    text = "fact" + " fact" * (size - 1)
    assert context_token_count(text) == size
    model = Reply([update(text=text)])
    if incremental:

        def generate():
            return synthesize(model).actions[0].text
    else:
        facts, _ = inputs()
        response = {
            "outcome": "insight",
            "text": text,
            "subtype": "projects",
            "title": "Project",
            "support_ids": ["new", "old"],
        }
        model = MagicMock()
        model.generate.return_value = ModelResult(content=json.dumps(response), usage=Usage())

        def generate():
            return extraction.synthesize_insight(
                model, facts=facts, config=CONFIG, timeout_seconds=1
            ).text

    assert generate() == text
    prompt = (
        model.requests[0][1]["system"] if incremental else model.generate.call_args.kwargs["system"]
    )
    assert "280 tokens" in prompt
