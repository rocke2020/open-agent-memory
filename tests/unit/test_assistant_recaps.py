import pytest

from oam.contracts.evidence import EvidenceMessage
from oam.indexing.assistant_recaps import select_assistant_facts
from oam.indexing.extraction import EntityMention, Fact, FactExtraction
from oam.models.runtime import Usage


@pytest.fixture
def recap():
    refs = [
        dict(id="m1", role="user", text="Ada asked for a tent.", entities=[dict(name_id="a")]),
        dict(id="m2", role="user", text="Ben is Ada's guide.", entities=[dict(name_id="b")]),
    ]
    quotes = ("Ada travels with Ben", "Ada travels with Ben and owns a tent.")
    owner = EvidenceMessage(
        message_id="msg", role="assistant", content=quotes[1], event_time="2026-06-01T00:00:00Z"
    )
    names = tuple(
        EntityMention(
            name=name,
            quote=name,
            object=key,
            decision="same",
            reference_id=rid,
            reference_name_id=key,
            span=(pos, pos + len(name)),
        )
        for name, key, rid, pos in [("Ada", "a", "m1", 0), ("Ben", "b", "m2", 17)]
    )
    topic = EntityMention(name="tent", quote="tent", object="t", decision="new", span=(32, 36))
    result = FactExtraction(
        facts=(
            Fact(
                text="Ada travels with Ben.", quote=quotes[0], output_index=0, entity_mentions=names
            ),
            Fact(
                text="Ada owns a tent.",
                quote=quotes[1],
                output_index=1,
                entity_mentions=(*names, topic),
            ),
        ),
        outcome="facts",
        usage=Usage(input_tokens=145, output_tokens=27),
        entity_candidates=({"output_index": "1", "name": "Ben"},),
    )
    return result, owner, refs


def test_recap_only_is_a_successful_empty_extraction_with_usage(recap):
    result, owner, refs = recap
    out = select_assistant_facts(result, {None: owner}, refs)
    assert out.outcome == "no_facts"
    assert not out.facts and not out.entity_candidates
    assert out.usage == result.usage


@pytest.mark.parametrize(
    "case",
    [
        "user",
        "unknown_owner",
        "assistant_history",
        "other_subject",
        "unrelated_topic",
        "topic_only_in_intro",
        "result",
        "action_for_owner",
        "passive_result",
        "repeated_name",
        "line_break",
        "measurement",
        "new_sentence",
        "update",
        "dependency",
        "shared_identity",
    ],
)
def test_keep_independent_or_uncertain_statements(recap, case):
    result, owner, refs = recap
    first, last = result.facts
    extra = ()
    if case == "user":
        owner = owner.model_copy(update={"role": "user"})
    elif case == "unknown_owner":
        owner = None
    elif case == "assistant_history":
        refs[0]["role"] = "assistant"
    elif case == "other_subject":
        refs[0]["text"] = "Ada asked to go hiking."
        refs[1]["text"] = "Ben asked for a tent."
    elif case == "unrelated_topic":
        refs[0]["text"] = "Ada asked for a tentacle."
    elif case == "topic_only_in_intro":
        intro = "Ada travels with Ben and owns a tent"
        text = intro + " that I waterproofed."
        owner = owner.model_copy(update={"content": text})
        first = first.model_copy(update={"quote": intro})
        last = last.model_copy(update={"quote": text, "text": "I waterproofed Ada's tent."})
    elif case in {
        "result",
        "action_for_owner",
        "passive_result",
        "measurement",
        "new_sentence",
        "repeated_name",
        "line_break",
    }:
        tail, claim = {
            "passive_result": (
                " and I repaired her tent.",
                "Ada’s tent was repaired by the assistant.",
            ),
            "action_for_owner": (" and I repaired the tent.", "I repaired Ada’s tent."),
            "result": (" and I repaired the tent.", "I repaired the tent."),
            "repeated_name": (" and I repaired the tent for Ada.", "I repaired the tent for Ada."),
            "line_break": ("\nI repaired her tent.", "I repaired Ada's tent."),
            "measurement": (" and Ada paid 80 for a tent.", "Ada paid 80 for a tent."),
            "new_sentence": (". Ada received the tent.", "Ada received the tent."),
        }[case]
        text = first.quote + tail
        owner = owner.model_copy(update={"content": text})
        start = text.index("tent")
        *names, topic = last.entity_mentions
        topic = topic.model_copy(update={"span": (start, start + 4)})
        last = last.model_copy(
            update={"quote": text, "text": claim, "entity_mentions": (*names, topic)}
        )
    elif case == "update":
        last = last.model_copy(update={"updates": (0,)})
    elif case == "dependency":
        extra = (Fact(text="Later change", quote="Later change", output_index=2, caused_by=(1,)),)
    elif case == "shared_identity":
        extra = (
            Fact(
                text="Another tent",
                quote="Another tent",
                output_index=2,
                entity_mentions=(
                    EntityMention(
                        name="tent",
                        quote="tent",
                        object="other",
                        decision="different",
                        different_from=("t",),
                    ),
                ),
            ),
        )
    source = result.model_copy(update={"facts": (first, last, *extra)})
    assert select_assistant_facts(source, {None: owner} if owner else {}, refs) == source


def test_keep_assistant_delivery_when_the_last_named_participant_is_the_object(recap):
    result, owner, refs = recap
    refs[1]["text"] = "Ben requested a tent."
    intro = "I booked Ada and Ben"
    source = intro + " and ordered a tent."
    first, last = result.facts
    mentions = tuple(
        mention.model_copy(update={"span": (start, start + len(mention.name))})
        for mention in last.entity_mentions
        for start in [source.index(mention.name)]
    )
    first = first.model_copy(
        update={
            "text": "The assistant booked Ada and Ben.",
            "quote": intro,
            "entity_mentions": mentions[:2],
        }
    )
    last = last.model_copy(
        update={
            "text": "The assistant booked Ada and Ben and ordered a tent.",
            "quote": source,
            "entity_mentions": mentions,
        }
    )
    extracted = result.model_copy(update={"facts": (first, last)})
    owner = owner.model_copy(update={"content": source})
    assert select_assistant_facts(extracted, {None: owner}, refs) == extracted
