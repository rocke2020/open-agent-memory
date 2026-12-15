"""Corroboration attaches one later user report without voting in fusion."""

from contextlib import contextmanager
from copy import deepcopy

import pytest
from test_source_context import SourceRepository, SourceService, owning_passage

from oam.contracts.search import SearchRequest
from oam.retrieval.context import context_token_count, corroborated_pair, render_context
from oam.retrieval.repository import RecallRepository


def user_pair(uid, text, at):
    locator = {
        "source_id": uid,
        "source_version": 1,
        "message_id": "0",
        "message_index": 0,
        "role": "user",
        "passage_index": 0,
    }
    fact = {
        "unit_id": uid,
        "kind": "fact",
        "origin": "memory",
        "locator": {},
        "text": text,
        "citations": [
            {
                "source_id": uid,
                "source_version": 1,
                "passage_id": uid + "-source",
                "span": {**locator, "quote": text},
            }
        ],
        "time_evidence": [{"role": "mentioned", "at": at}],
    }
    original = owning_passage(fact)
    original["time_evidence"] = deepcopy(fact["time_evidence"])
    return fact, original


def evidence():
    return [
        *user_pair("plan", "I requested an estimate.", "2026-01-04T01:00:00Z"),
        *user_pair("other", "I checked the workshop hours.", "2026-01-03T02:00:00Z"),
        *user_pair("reply", "I received the estimate.", "2026-01-04T04:00:00Z"),
    ]


def links(target="reply"):
    return [
        dict(arm="graph", relation="entity", nodes=["seed", target], entity="x"),
        dict(arm="graph", relation="semantic", nodes=["seed", target], score=0.8),
    ]


class Repository(SourceRepository):
    dense_ids: tuple[str, ...] = ("plan-source", "plan", "other")
    lexical_ids: tuple[str, ...] = ("plan", "other")

    def dense(self, vector, limit):
        return [
            dict(
                unit_id=uid,
                kind=self.rows[uid]["kind"],
                score=0.95,
                source_id=self.rows[uid]["citations"][0]["source_id"],
                source_version=1,
                passage_id=uid,
            )
            for uid in self.dense_ids
        ]

    def lexical(self, query, limit):
        return [{"unit_id": uid} for uid in self.lexical_ids]

    def supported_fact_ids(self, passage_ids, vector, limit, excluded_ids):
        if limit != 1 or passage_ids != ("plan-source",):
            return []
        assert "plan" in excluded_ids
        return [dict(unit_id="seed", passage_id="plan-source", score=0.9)]

    def ordinary(self, seeds, vector, **options):
        assert seeds == ("seed",)
        assert options == dict(include_entities=True, include_semantic=True, include_causal=False)
        return tuple(self.graph_paths), self.graph_paths


class Service(SourceService):
    repository = Repository

    @contextmanager
    def _repository(self, authority, request, deadline):
        repo = self.repository(request, self.rows, self.graph_paths)

        def save(trace_id, epoch, decisions, result):
            self.trace = decisions
            return trace_id

        repo.record_trace = save
        yield repo


def recall(
    service, mode="corroborated", *, level="fast", chunks=True, query="workshop estimate", **options
):
    if mode is not None:
        options["entity_semantic_graph"] = mode
    return service.search(
        object(),
        SearchRequest(
            query=query,
            recall_level=level,
            include={"chunks": chunks},
            overrides={"personal_evidence_candidates": 0, **options},
        ),
    )


@pytest.mark.parametrize("level", ["fast", "normal", "deep"])
def test_corroboration_keeps_direct_order_and_adds_only_the_later_pair(level):
    service = Service(evidence(), graph_paths={"reply": links()})
    direct = recall(service, "off", level=level)
    baseline = service.trace
    result = recall(service, level=level)
    assert service.trace["fusion"] == baseline["fusion"]
    assert service.trace["arms"] == baseline["arms"]
    assert [i["unit_id"] for i in result["items"]] == [
        "plan",
        "plan-source",
        "reply",
        "reply-source",
        "other",
        "other-source",
    ]
    assert result["items"][:2] + result["items"][4:] == direct["items"]
    assert result["items"][2]["paths"] == links()
    assert result["context"] == render_context(result["items"])
    assert result["context_tokens"] == context_token_count(result["context"])
    assert service.trace["packing"]["selected_ids"] == service.trace["result_ids"]
    assert result["diagnostics"]["generative_calls"] == 0


def test_earlier_direct_groups_keep_their_position_when_dense_leader_ranks_lower():
    class Fused(Repository):
        dense_ids = ("plan-source", "other", "plan")
        lexical_ids = ("other", "plan")

    service = Service(evidence(), graph_paths={"reply": links()})
    service.repository = Fused
    direct = recall(service, "off")
    assert direct["items"][0]["unit_id"] == "other"
    assert recall(service)["items"][:-2] == direct["items"]


@pytest.mark.parametrize("causal", [True, False])
def test_causal_or_time_filter_keeps_its_independent_expansion(causal):
    calls = []

    class Controls(Repository):
        def fast_graph(self, seeds, vector, **options):
            assert options == dict(include_entities=False, include_causal=True)
            calls.append(("causal", seeds))
            return (), {}

        def temporal_matches(self, unit_ids):
            return ()

        def temporal_nodes(self, unit_ids, vector):
            calls.append(("time", unit_ids))
            return []

        def ordinary(self, *args, **kwargs):
            pytest.fail("corroboration cannot bypass an active time or causal control")

    service = Service(evidence(), graph_paths={"reply": links()})
    service.repository = Controls
    query = "workshop" if causal else "workshop in 2026"
    service.search(
        object(),
        SearchRequest(
            query=query,
            recall_level="fast",
            overrides=dict(
                entity_semantic_graph="corroborated",
                causal_graph=causal,
                personal_evidence_candidates=0,
            ),
        ),
    )
    assert calls == [("causal" if causal else "time", ("plan", "other"))]


@pytest.mark.parametrize("level", ["fast", "normal", "deep"])
def test_default_graph_supplements_only_normal_and_deep(level):
    service = Service(evidence(), graph_paths={"reply": links()})
    result = recall(service, None, level=level)
    assert result["diagnostics"]["graph"] == ("off" if level == "fast" else "corroborated")
    assert ("I received the estimate." in result["context"]) is (level != "fast")
    assert "graph" not in service.trace["arms"]
    assert "I received the estimate." not in recall(service, "off", level=level)["context"]


@pytest.mark.parametrize("case", ["one", "two_entities", "split_seed", "wrong_target", "revoked"])
def test_only_two_surviving_relations_from_the_same_seed_can_add_a_pair(case):
    paths = links()
    if case == "one":
        paths = paths[1:]
    elif case == "two_entities":
        paths[1] = {**paths[0], "entity": "y"}
    elif case == "split_seed":
        paths[0]["nodes"][0] = "plan"
    elif case == "wrong_target":
        paths[1]["nodes"][1] = "other"

    class Recheck(Repository):
        def valid_paths(self, paths, vector):
            assert case == "revoked", "skip witness queries for one-sided evidence"
            return {"reply": paths["reply"][1:]}

    service = Service(evidence(), graph_paths={"reply": paths})
    service.repository = Recheck
    assert recall(service)["items"] == recall(service, "off")["items"]


@pytest.mark.parametrize(
    "case",
    [
        "earlier",
        "equal",
        "unknown",
        "naive",
        "actor",
        "missing",
        "locator",
        "no_span",
        "no_source",
        "excerpt",
        "quote",
        "mismatch",
    ],
)
def test_only_later_reports_with_intact_user_support_qualify(case):
    rows = evidence()
    fact, source = rows[-2:]
    if case in ("earlier", "equal", "unknown", "naive"):
        stamp = {
            "earlier": "2026-01-04T02:00:00+02:00",
            "equal": "2026-01-04T03:00:00+02:00",
            "unknown": "Wednesday",
            "naive": "2026-01-04T02:00:00",
        }[case]
        for item in (fact, source):
            item["time_evidence"][0]["at"] = stamp
    elif case == "actor":
        fact["citations"][0]["span"]["role"] = source["citations"][0]["role"] = "assistant"
    elif case == "missing":
        fact["citations"] = []
    elif case == "locator":
        fact["citations"] = [source["citations"][0]]
    elif case == "no_span":
        fact["citations"][0]["span"] = None
    elif case == "no_source":
        fact["citations"][0].pop("passage_id")
    elif case == "excerpt":
        source["excerpt"] = {"start": 0, "end": 10, "original_length": 80}
    elif case == "quote":
        source["text"] *= 2
    else:
        source["citations"][0]["source_version"] = 2
    service = Service(rows, graph_paths={"reply": links()})
    assert recall(service)["items"] == recall(service, "off")["items"]


@pytest.mark.parametrize(
    "case", ["direct", "anchor", "absent", "weak", "no_chunks", "cap", "budget"]
)
def test_insufficient_room_or_missing_anchor_preserves_every_direct_result(case):
    rows = evidence()
    options = {}
    if case == "anchor":
        rows[0]["citations"][0]["span"]["role"] = rows[1]["citations"][0]["role"] = "assistant"
    if case == "no_chunks":
        options["chunks"] = False
    if case == "cap":
        options["max_results"] = 2

    class Conditions(Repository):
        if case == "direct":
            lexical_ids = ("plan", "other", "reply")

        def supported_fact_ids(self, passage_ids, vector, limit, excluded_ids):
            if case == "absent":
                return []
            found = super().supported_fact_ids(passage_ids, vector, limit, excluded_ids)
            if case == "weak" and found:
                found[0]["score"] = 0.01
            return found

    service = Service(rows, graph_paths={"reply": links()})
    service.repository = Conditions
    baseline = recall(service, "off", **options)
    if case == "budget":
        options["context_max_tokens"] = baseline["context_tokens"]
    result = recall(service, **options)
    assert result["items"] == baseline["items"]
    assert result["context"] == baseline["context"]
    assert result["context_tokens"] == baseline["context_tokens"]


def test_fast_graph_boolean_still_overrides_configured_corroboration():
    service = Service(evidence())
    cfg = service.config
    values = cfg.model_dump()
    values["search"]["fast"]["entity_semantic_graph"] = "corroborated"
    selected = type(cfg).model_validate(values)
    for flag, mode in ((True, "light"), (False, "off"), (None, "corroborated")):
        request = SearchRequest(query="quote", recall_level="fast", fast_graph=flag)
        assert request.search_tier(selected).entity_semantic_graph == mode


@pytest.mark.parametrize("ranked", [False, True])
def test_only_unranked_recovered_original_can_make_room_for_pair(ranked):
    rows = evidence()
    optional = deepcopy(rows[1])
    optional.update(unit_id="optional", text="The weather was hot. " * 40)
    optional["citations"][0].update(message_id="8", message_index=8)
    optional["locator"] = optional["citations"][0]
    rows.append(optional)

    class Recovery(Repository):
        if ranked:
            lexical_ids = ("plan", "other", "optional")

        def source_user_passage_ids(self, source_keys, vector, limit, excluded_ids):
            return [] if "optional" in excluded_ids else [{"unit_id": "optional"}]

    service = Service(rows, graph_paths={"reply": links()})
    service.repository = Recovery
    settings = dict(partial_match_gate="user_fact_exchange", max_results=3)
    settings["context_max_tokens"] = recall(service, "off", **settings)["context_tokens"] + 8
    direct = recall(service, "off", **settings)
    assert "optional" in [i["unit_id"] for i in direct["items"]]
    result = recall(service, **settings)
    if ranked:
        assert result["items"] == direct["items"]
        return
    assert direct["items"][-1]["unit_id"] == "optional"
    assert result["items"][:2] + result["items"][4:] == direct["items"][:-1]
    assert [item["unit_id"] for item in result["items"][2:4]] == ["reply", "reply-source"]
    assert result["context_tokens"] <= direct["context_tokens"]
    assert result["context_tokens"] == context_token_count(render_context(result["items"]))
    assert "optional" in service.trace["packing"]["budget_omissions"]
    assert result["diagnostics"]["context_budget"]["original_count"] == 3


@pytest.mark.parametrize("slots", [2, 3, 9])
def test_exchange_checks_at_most_two_of_the_last_eight_extra_originals(slots):
    plan, anchor, _, _, reply, original = evidence()
    reply["paths"] = links()
    extras = [user_pair(f"extra-{i}", "A note.", "2026-01-03T04:00:00Z")[1] for i in range(slots)]
    if slots == 9:
        extras[0]["text"] *= 100
    # Two or three removals respectively, or one outside the allowed tail.
    keep = extras[1:] if slots == 9 else []
    budget = context_token_count(render_context([plan, anchor, reply, original, *keep]))
    selected = corroborated_pair(
        [plan, anchor, *extras],
        anchor["unit_id"],
        "seed",
        reply,
        original,
        budget=budget,
        limit=20,
        supplemental={p["unit_id"] for p in extras},
        deadline=float("inf"),
    )
    if slots == 2:
        assert selected and selected[2] == budget
        assert selected[3] == ("extra-1-source", "extra-0-source")
    else:
        assert selected is None


class Gated(Repository):
    dense_ids = ("assistant-source", "assistant", "walk")
    lexical_ids = ("assistant", "walk", "change")

    def related_user_facts(self, *args):
        return RecallRepository.related_user_facts(self, *args)

    def _execute(self, sql, parameters):
        assert parameters["generation"] == "generation"
        assert "u.unit_id=ANY(%(ids)s)" in sql and "u.generation_id=%(generation)s" in sql
        assert "current_setting('oam.user_id',true)" in sql
        assert "current_setting('oam.tenant_id',true)" in sql
        assert "m.unit_id=n.memory_id" in sql
        assert "n.support_kind='canonical'" in sql
        assert "m.mention_quote=n.quote" in sql
        return [
            dict(
                unit_id=node,
                entity_id="person",
                name_id="name",
                name="Uma",
                quote="Uma",
                **{
                    k: self.rows[node]["citations"][0][k]
                    for k in ("source_id", "source_version", "passage_id")
                },
            )
            for node in parameters["ids"]
        ]


def walk():
    assistant, original = user_pair("assistant", "Take a map.", "2026-02-01T10:00:00Z")
    assistant["citations"][0]["span"]["role"] = original["citations"][0]["role"] = "assistant"
    return [
        assistant,
        original,
        *user_pair("walk", "Uma planned a walk.", "2026-02-01T10:00:00Z"),
        *user_pair("change", "Uma changed the route.", "2026-02-02T10:00:00Z"),
    ]


def walking(service, mode="corroborated", **options):
    return recall(
        service,
        mode,
        query="How was Uma's route changed?",
        partial_match_gate="user_fact_exchange",
        source_seed_results=3,
        **options,
    )


@pytest.mark.parametrize("level", ["fast", "normal", "deep"])
def test_gated_fact_can_supply_only_its_complete_original_after_a_retained_joint_user_anchor(level):
    service = Service(walk())
    service.repository = Gated
    direct = walking(service, "off", level=level)
    baseline = service.trace
    assert [row["unit_id"] for row in direct["items"]] == [
        "assistant",
        "assistant-source",
        "walk",
        "walk-source",
    ]
    result = walking(service, level=level)
    assert result["items"][:-1] == direct["items"]
    assert result["items"][-1]["unit_id"] == "change-source"
    assert result["items"][-1]["paths"] == []
    assert service.trace["fusion"] == baseline["fusion"]
    assert service.trace["arms"] == baseline["arms"]
    budget = result["diagnostics"]["context_budget"]
    assert budget["omission_reasons"]["change"] == "partial_match_without_local_witness"
    assert not set(service.trace["result_ids"]).intersection(budget["omitted_ids"])


@pytest.mark.parametrize(
    "mismatch",
    [
        {"entity_id": "another"},
        {"name_id": "alias"},
        {"source_version": 2},
        {"source_id": "elsewhere"},
        {"passage_id": "old"},
        {"quote": "Uma later"},
        {"name": ""},
        {"quote": None},
    ],
)
def test_membership_must_match_both_specific_cited_user_claims(mismatch):
    class WrongScope(Gated):
        def _execute(self, sql, parameters):
            rows = super()._execute(sql, parameters)
            next(row for row in rows if row["unit_id"] == "change").update(mismatch)
            return rows

    service = Service(walk())
    service.repository = WrongScope
    assert walking(service)["items"] == walking(service, "off")["items"]


@pytest.mark.parametrize("word", ["Umair", "Uma-Rae", "Uma2"])
def test_other_mentioned_person_is_not_the_subject_of_the_changed_route(word):
    rows = walk()
    fact, original = rows[-2:]
    fact["text"] = f"{word} changed the route."
    original["text"] = fact["citations"][0]["span"]["quote"] = (
        f"I told Uma that {word} changed the route."
    )
    service = Service(rows)
    service.repository = Gated
    assert walking(service)["items"] == walking(service, "off")["items"]


@pytest.mark.parametrize(
    "case", ["claim", "quote", "anchor", "earlier", "assistant", "stale", "nonjoint", "budget"]
)
def test_only_a_later_user_report_with_additional_grounded_terms_can_supply_an_original(case):
    rows = walk()
    target, original = rows[-2:]
    if case == "claim":
        target["text"] = "Uma made lunch."
    elif case == "quote":
        original["text"] = target["citations"][0]["span"]["quote"] = "Uma made lunch."
    elif case == "anchor":
        rows[2]["text"] = "Uma planned the route."
        rows[3]["text"] = rows[2]["citations"][0]["span"]["quote"] = "Uma changed plans."
    elif case == "earlier":
        for item in (target, original):
            item["time_evidence"][0]["at"] = "2026-02-01T11:00:00+02:00"
    elif case == "assistant":
        target["citations"][0]["span"]["role"] = original["citations"][0]["role"] = "assistant"
    elif case == "stale":
        original["citations"][0]["source_version"] = 2

    class Unrelated(Gated):
        if case == "nonjoint":
            lexical_ids = ("assistant", "change")

        def _execute(self, sql, parameters):
            assert case == "budget", "weak matches should not request membership checks"
            return super()._execute(sql, parameters)

    service = Service(rows)
    service.repository = Unrelated
    direct = walking(service, "off")
    assert walking(service, context_max_tokens=direct["context_tokens"])["items"] == direct["items"]


@pytest.mark.parametrize("distinct", [True, False])
def test_one_passage_can_support_several_facts_but_competing_passages_block_fallback(distinct):
    rows = walk()
    if distinct:
        rows.extend(user_pair("second", "Uma changed trains.", "2026-02-03T10:00:00Z"))
    else:
        rows.append({**rows[-2], "unit_id": "second"})

    class Competing(Gated):
        lexical_ids = (*Gated.lexical_ids, "second")

    service = Service(rows)
    service.repository = Competing
    result = walking(service)
    ids = [i["unit_id"] for i in result["items"]]
    assert ids.count("change-source") == (0 if distinct else 1)
    assert all(node not in ids for node in ("change", "second", "second-source"))


def test_high_fanout_actor_does_not_expand_queries_or_hide_a_low_lexical_target():
    rows = walk()
    unrelated = [f"other-{n}" for n in range(88)]
    for name in unrelated:
        rows.extend(user_pair(name, "Uma planned another trip.", "2026-02-02T10:00:00Z"))

    class Popular(Gated):
        lexical_ids = ("assistant", "walk", *unrelated, "change")

        def _execute(self, sql, parameters):
            assert set(parameters["ids"]) == {"walk", "change"}
            return super()._execute(sql, parameters)

    service = Service(rows)
    service.repository = Popular
    assert walking(service, channel_candidates=64)["items"][-1]["unit_id"] == "walk-source"
    assert walking(service, channel_candidates=96)["items"][-1]["unit_id"] == "change-source"
    assert service.trace["arms"]["lexical"].index("change") == 90


@pytest.mark.parametrize("case", ["eligible", "stale", "oversized"])
def test_only_an_admissible_semantic_pair_takes_precedence_over_gated_original(case):
    class Both(Gated):
        dense_ids = ("walk-source", "walk", "assistant")

        def supported_fact_ids(self, passage_ids, vector, limit, excluded_ids):
            if passage_ids == ("walk-source",):
                return [dict(unit_id="seed", passage_id="walk-source", score=0.9)]
            return []

        def _execute(self, sql, parameters):
            assert case != "eligible", "a semantic candidate already qualifies"
            return super()._execute(sql, parameters)

    rows = [*walk(), *user_pair("reply", "News of the walk.", "2026-02-04T10:00:00Z")]
    if case == "stale":
        rows[-1]["citations"][0]["source_version"] = 2
    if case == "oversized":
        rows[-1]["text"] += " One giant passage." * 500
    service = Service(rows, graph_paths={"reply": links()})
    service.repository = Both
    result = walking(service, context_max_tokens=650)
    ids = {row["unit_id"] for row in result["items"]}
    assert result["context_tokens"] <= 650
    if case == "eligible":
        assert {"reply", "reply-source"} <= ids
        assert "change-source" not in ids
    else:
        assert "change-source" in ids
        assert not ids.intersection({"reply", "reply-source", "change"})


def test_original_previously_omitted_at_packing_replaces_only_optional_recovery():
    rows = walk()
    rows[-1]["locator"] = rows[-1]["citations"][0]
    optional = deepcopy(rows[3])
    optional.update(unit_id="extra", text="I bought postcards.")
    optional["citations"][0].update(message_id="4", message_index=4)
    optional["locator"] = optional["citations"][0]
    rows.append(optional)

    class PackedOut(Gated):
        dense_ids = ("walk", "assistant", "assistant-source")
        lexical_ids = ("walk", "assistant", "change", "change-source")

        def source_user_passage_ids(self, source_keys, vector, limit, excluded_ids):
            return [{"unit_id": "extra"}]

    service = Service(rows)
    service.repository = PackedOut
    direct = walking(service, "off", max_results=3)
    assert "change-source" in service.trace["packing"]["budget_omissions"]
    assert direct["items"][-1]["unit_id"] == "extra"
    result = walking(service, max_results=3)
    assert result["items"][:2] + result["items"][3:] == direct["items"][:-1]
    assert result["items"][2]["unit_id"] == "change-source"
    assert service.trace["packing"]["budget_omissions"] == ["extra"]
    budget = result["diagnostics"]["context_budget"]
    assert set(budget["omitted_ids"]) == {"extra", "change"}
    assert budget["original_count"] == 3
    assert result["context_tokens"] == context_token_count(render_context(result["items"]))


def test_original_recovery_does_not_create_an_assistant_witness():
    class Reply(Gated):
        lexical_ids = (*Gated.lexical_ids, "response")

    assistant, source = user_pair("response", "Try another route.", "2026-02-02T10:00:00Z")
    citation = assistant["citations"][0]
    citation["source_id"] = "change"
    for locator in (citation["span"], source["citations"][0]):
        locator.update(source_id="change", role="assistant", message_index=1, message_id="1")
    service = Service([*walk(), assistant, source])
    service.repository = Reply
    result = walking(service)
    assert result["items"][-1]["unit_id"] == "change-source"
    assert all("response" not in row["unit_id"] for row in result["items"])
    assert "response" in result["diagnostics"]["context_budget"]["omitted_ids"]


def test_passage_leading_its_fact_stays_with_the_fact_in_structured_items():
    class PassageFirst(Gated):
        dense_ids = ("assistant-source", "walk-source", "walk")
        lexical_ids = ("walk-source", "walk", "change")

    service = Service(walk())
    service.repository = PassageFirst
    result = walking(service)
    ids = [row["unit_id"] for row in result["items"]]
    start = ids.index("walk-source")
    assert ids[start : start + 3] == ["walk-source", "walk", "change-source"]


def test_omitted_insight_cannot_lend_its_provenance_to_a_later_original():
    rows = walk()
    rows[2]["memory_id"] = "walk"
    rows[4]["memory_id"] = "change"
    rows.append(
        dict(
            unit_id="insight",
            insight_id="insight",
            insight_revision=1,
            kind="insight",
            origin="memory",
            time_evidence=[],
            locator={},
            text="One long summary. " * 115,
            citations=rows[2]["citations"],
            supports=[dict(memory_id=node, support_revision=1) for node in ("walk", "change")],
        )
    )

    class InsightHit(Gated):
        lexical_ids = (*Gated.lexical_ids, "insight")

        def insight_support_units(self, unit_ids, vector, limit):
            return [
                dict(insight_unit_id="insight", unit_id=node, memory_id=node, support_revision=1)
                for node in ("walk", "change")
            ][:limit]

    service = Service(rows)
    service.repository = InsightHit
    result = recall(
        service,
        query="How was Uma's route changed?",
        partial_match_gate="user_fact_exchange",
        source_seed_results=8,
        context_max_tokens=410,
    )
    by_id = {r["unit_id"]: r for r in result["items"]}
    assert "insight" not in by_id
    assert by_id["change-source"]["paths"] == []
