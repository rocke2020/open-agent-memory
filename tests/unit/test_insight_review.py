from pathlib import Path
from types import SimpleNamespace

import pytest

from oam.config import ModelsConfig, load_config
from oam.indexing.consolidation import _group_inputs
from oam.indexing.identity import index_generation


def test_review_is_opt_in_and_reuses_l1_and_source_checkpoints(tmp_path):
    base = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config
    assert not base.index.insight_review
    p = tmp_path / "opt-in.yaml"
    p.write_text("index:\n  insight_review: true\n")
    enabled = load_config(p).config
    assert enabled.index.insight_review and enabled.index.insight_review_effort == "high"
    before, after = (c.model_copy(update={"models": ModelsConfig()}) for c in (base, enabled))
    assert index_generation(before, {}) == index_generation(after, {})
    store = SimpleNamespace(generation_id="gen")
    assert _group_inputs(store, (), (), (), [], config=before) == _group_inputs(
        store, (), (), (), [], config=after
    )


def test_review_preserves_other_support_and_drops_disputed_seed():
    from oam.indexing.extraction import InsightAction
    from oam.indexing.insight_review import apply_review

    draft = InsightAction(
        action="UPDATE",
        target_id="atlas",
        expected_revision=4,
        text="Atlas shares Beacon's cutoff",
        title="Atlas",
        retrieval_text="Atlas cutoff",
        subtype="projects",
        seed_ids=("new", "other"),
        support_ids=("new", "other"),
    )
    review = {
        "decisions": [
            {
                "draft": 0,
                "decision": "correct",
                "changes": [
                    dict(
                        field="text",
                        before="shares Beacon's cutoff",
                        after="alone has an earlier cutoff.",
                        passage=1,
                        quote="Atlas alone has an earlier cutoff.",
                    )
                ],
                "remove": [
                    {"id": "other", "quote": "Beacon ships at noon.", "reason": "Other project"}
                ],
            }
        ]
    }
    envelope = {
        "drafts": [{"draft": 0, "support_ids": ["old", "new", "other"]}],
        "facts": [{"id": "other", "passage": 0}, {"id": "new", "passage": 1}],
        "passages": ["Beacon ships at noon.", "Atlas alone has an earlier cutoff."],
    }
    result = apply_review((draft,), review, envelope)[0]
    assert result.support_ids == ("new",)
    assert result.excluded_support_ids == ("other",)
    assert result.text == "Atlas alone has an earlier cutoff."
    assert result.expected_revision == 4
    for change in [{"id": "invented"}, {"quote": "incorrect"}, {"id": "old"}]:
        removal = review["decisions"][0]["remove"][0]
        bad = dict(review["decisions"][0], remove=[removal | change])
        with pytest.raises(ValueError):
            apply_review((draft,), {"decisions": [bad]}, envelope)


def test_detach_only_new_seed_keeps_checkpoint_valid():
    from oam.indexing.extraction import InsightAction
    from oam.indexing.insight_review import apply_review

    draft = InsightAction(
        action="UPDATE",
        target_id="t",
        expected_revision=2,
        title="A",
        text="A x",
        subtype="projects",
        seed_ids=("x",),
        support_ids=("x",),
    )
    envelope = {
        "drafts": [{"draft": 0, "support_ids": ["a", "b", "x"]}],
        "facts": [{"id": "x", "passage": 0}],
        "passages": ["B owns X"],
    }
    body = {
        "decisions": [
            {
                "draft": 0,
                "decision": "correct",
                "remove": [{"id": "x", "quote": "B owns X", "reason": "B is a different owner"}],
            }
        ]
    }
    out = apply_review((draft,), body, envelope)[0]
    assert InsightAction.model_validate(out.model_dump()) == out


def test_withdrawn_review_evidence_blocks_embedding():
    from contextlib import nullcontext

    from oam.indexing.insight_review import _review_input
    from oam.indexing.store import StaleConsolidationInputs

    conn = SimpleNamespace(execute=lambda *a: SimpleNamespace(fetchall=lambda: []))
    store = SimpleNamespace(
        transaction=lambda: nullcontext(conn), guard=lambda conn: None, generation_id="g"
    )
    config = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config
    draft = SimpleNamespace(
        action="CREATE",
        support_ids=["a", "b"],
        target_id=None,
        title="x",
        text="x",
        retrieval_text="x",
    )
    with pytest.raises(StaleConsolidationInputs):
        _review_input(store, config, [], [draft])


def test_removal_requires_a_reason():
    from oam.indexing.insight_review import Removal

    with pytest.raises(ValueError):
        Removal(id="f", quote="a different job")


def test_saved_batch_from_before_review_remains_disabled_and_readable():
    from oam.config import IndexConfig

    config = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config
    old = {k: v for k, v in config.index.model_dump().items() if not k.startswith("insight_review")}
    assert not IndexConfig.model_validate(old).insight_review


def test_review_effort_is_request_local_on_the_wire():
    import json

    import httpx

    from oam.models.runtime import RuntimeModels

    cfg = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config
    env = {
        "VLM_BASE_URL": "https://model.example/v1",
        "VLM_MODEL": "sample",
        "VLM_API_KEY": "synthetic",
    }
    requests = []

    def handle(req):
        requests.append(json.loads(req.content))
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": '{"decisions":[{"draft":0,"decision":"keep"}]}'},
                    }
                ]
            },
        )

    with httpx.Client(transport=httpx.MockTransport(handle)) as http:
        runtime = RuntimeModels(cfg, env, http)
        for effort in (None, "high", None):
            runtime.generate(
                "insights",
                system="Read",
                user="Check",
                timeout_seconds=3,
                max_output_tokens=None,
                reasoning_effort=effort,
            )
    assert [r["reasoning_effort"] for r in requests] == ["low", "high", "low"]
    assert all("max_tokens" not in r and "max_completion_tokens" not in r for r in requests)


def _pair():
    from oam.indexing.extraction import InsightAction

    note = InsightAction(
        action="UPDATE",
        target_id="n",
        expected_revision=1,
        subtype="projects",
        seed_ids=(),
        title="Shipping",
        retrieval_text="per crate",
        text="Only for the north depot: 3 kg per crate.\n  Excludes fragile items.",
    )
    envelope = {
        "drafts": [
            {"draft": 0, "support_ids": ["a", "b"]},
            {"draft": 2, "support_ids": ["c", "d"]},
        ],
        "facts": [
            {"id": "a", "passage": 0},
            {"id": "b", "passage": 1},
            {"id": "c", "passage": 2},
            {"id": "d", "passage": 3},
        ],
        "passages": [
            "North: 3 lb per crate.",
            "Exclude fragile items.",
            "South: 6 kg.",
            "Confirmed.",
        ],
    }
    change = {
        "field": "text",
        "before": "3 kg",
        "after": "3 lb",
        "passage": 0,
        "quote": "3 lb per crate",
    }
    return (note, note.model_copy(update={"action": "NO_CHANGE"}), note), envelope, change


def test_local_review_preserves_unrelated_qualifiers_and_requires_each_offered_decision():
    from oam.indexing.insight_review import apply_review

    actions, env, change = _pair()
    keep = {"draft": 2, "decision": "keep"}
    correct = {"draft": 0, "decision": "correct", "changes": [change]}
    result = apply_review(actions, {"decisions": [keep, correct]}, env)
    assert result[0].text == "Only for the north depot: 3 lb per crate.\n  Excludes fragile items."
    assert result[0].title == "Shipping" and result[0].retrieval_text == "per crate"
    assert result[1:] == actions[1:]
    for invalid in (
        [],
        [keep],
        [correct],
        [keep, keep],
        [correct, keep, keep],
        [keep, dict(correct, draft=1)],
    ):
        with pytest.raises(ValueError):
            apply_review(actions, {"decisions": invalid}, env)


def test_omitting_every_draft_is_not_a_keep():
    from oam.indexing.insight_review import apply_review

    actions, env, _ = _pair()
    with pytest.raises(ValueError):
        apply_review(actions, {"edits": []}, env)


@pytest.mark.parametrize(
    "change",
    [
        {"passage": 2, "quote": "6 kg"},
        {"passage": -1, "quote": "Confirmed."},
        {"passage": False},
        {"quote": "3 ounces"},
        {"quote": " 3 lb per crate  "},
        {"quote": " "},
        {"before": "kg ", "after": "kg "},
        {"before": "e"},
        {"before": "bad"},
        {"field": "title", "before": "Shipping", "after": ""},
        {"field": "title", "before": "Shipping", "after": "X" * 121},
        {"field": "retrieval_text", "before": "per crate", "after": " "},
    ],
)
def test_reject_unproven_cross_draft_or_ambiguous_correction(change):
    from oam.indexing.insight_review import apply_review

    actions, env, base = _pair()
    body = {
        "decisions": [
            {"draft": 0, "decision": "correct", "changes": [base | change]},
            {"draft": 2, "decision": "keep"},
        ]
    }
    with pytest.raises(ValueError):
        apply_review(actions, body, env)


def test_multiple_replacements_use_original_offsets_and_never_cascade():
    from oam.indexing.insight_review import apply_review

    actions, env, edit = _pair()
    note = actions[0].model_copy(update={"text": "red blue  gold"})
    env["passages"][0] = "Blue and green."
    first = dict(edit, before="red ", after="blue ", quote="Blue")
    second = dict(edit, before="blue", after="green", quote="green")

    def patch(*changes):
        return apply_review(
            (note, *actions[1:]),
            {
                "decisions": [
                    {"draft": 0, "decision": "correct", "changes": list(changes)},
                    {"draft": 2, "decision": "keep"},
                ]
            },
            env,
        )[0].text

    assert patch(second, first) == "blue green  gold"
    for changes in ((), (first, first), (first, dict(second, before="ed blue"))):
        with pytest.raises(ValueError):
            patch(*changes)
    note = note.model_copy(update={"text": "aaa"})
    with pytest.raises(ValueError):
        patch(dict(first, before="aa"))


def test_review_repairs_labels_and_preserves_body_while_withholding_another_draft():
    from oam.indexing.insight_review import apply_review

    actions, env, change = _pair()
    body = {
        "decisions": [
            {
                "draft": 0,
                "decision": "correct",
                "changes": [
                    dict(
                        change,
                        field="title",
                        before="Shipping",
                        after="North depot shipping",
                        quote="North",
                    ),
                    dict(
                        change, field="retrieval_text", before="per crate", after="3 lb per crate"
                    ),
                ],
            },
            {"draft": 2, "decision": "withhold", "reason": "uncertain"},
        ]
    }
    out = apply_review(actions, body, env)
    assert out[0].title == "North depot shipping"
    assert out[0].retrieval_text == "3 lb per crate"
    assert out[0].text == actions[0].text
    assert out[1] == actions[1] and out[2].action == "NO_INSIGHT"
