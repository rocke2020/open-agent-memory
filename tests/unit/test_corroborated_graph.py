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


@pytest.mark.parametrize("passage_first", [False, True])
@pytest.mark.parametrize(
    "case",
    [
        "supported",
        "gated",
        "competition",
        "weak",
        "overlap",
        "earlier",
        "assistant",
        "ranked",
        "unrelated",
    ],
)
def test_explicit_follow_up_only_adds_one_grounded_later_original(case, passage_first):
    first, later = "2026-01-01T00:00:00Z", "2026-01-02T00:00:00Z"
    subject = "OpenAI研究院" if case == "overlap" else "ferry permit"
    rows = [
        *user_pair("plan", f"Requested {subject}.", first),
        *user_pair("other", "Unrelated report.", first),
        *user_pair("reply", f"Granted {subject}.", first if case == "earlier" else later),
        *user_pair("second", f"Renewed {subject}.", later),
    ]
    if case == "assistant":
        rows[4]["citations"][0]["span"]["role"] = rows[5]["citations"][0]["role"] = "assistant"
    if case == "overlap":
        rows[4]["text"] = "研究院获批"

    class Referenced(Repository):
        dense_ids = (
            ("plan-source", "plan", "other") if passage_first else ("plan", "plan-source", "other")
        )
        if case == "unrelated":
            dense_ids = (
                ("plan-source", "other", "plan")
                if passage_first
                else ("other", "plan-source", "plan")
            )
        lexical_ids = (
            ("plan", "other", "plan-source") if passage_first else ("other", "plan-source", "plan")
        )
        if case == "weak":
            lexical_ids = ("other", "plan-source")
        if case == "ranked":
            lexical_ids = (*lexical_ids, "reply-source")

        def related_user_fact(self, unit_ids):
            if case == "gated":
                return dict(seed_id="plan", unit_id="reply", source_id="reply", source_version=1)
            return None

        def later_user_original(self, seed_id, passage_id):
            return None

        def referencing_user_facts(self, seed):
            assert seed == "plan" and case not in ("weak", "unrelated")
            pairs = [("reply", "reply-source")]
            return pairs + [("second", "second-source")] if case == "competition" else pairs

    service = Service(rows)
    service.repository = Referenced
    settings = dict(partial_match_gate="user_fact_exchange")
    direct = recall(service, "off", **settings)
    baseline = service.trace
    result = recall(service, **settings)
    assert baseline["fusion"] == service.trace["fusion"]
    assert baseline["arms"] == service.trace["arms"]
    assert result["context_tokens"] == context_token_count(result["context"])
    assert result["context_tokens"] <= result["diagnostics"]["context_budget"]["limit"]
    if case in ("supported", "gated"):
        assert "reply-source" not in [row["unit_id"] for row in direct["items"]]
        ids = [item["unit_id"] for item in result["items"]]
        assert "reply-source" in ids and "reply" not in ids
        assert ids.index("reply-source") == ids.index("plan-source") + 1
        assert result["items"][ids.index("reply-source")]["paths"] == []
        assert result["context"] == render_context(result["items"])
    else:
        assert result["items"] == direct["items"]


@pytest.mark.parametrize("level", ["fast", "normal"])
@pytest.mark.parametrize(
    "case",
    ["supported", "low_dense", "ambiguous", "no_original_hit", "weak", "competing", "unlinked"],
)
def test_unique_entity_recovers_an_indirect_update_outside_dense_search(level, case):
    first, later = "2026-03-01T00:00:00Z", "2026-03-04T00:00:00Z"
    rows = [
        *user_pair("plan", "For Atlas the shipyard still owes a survey.", first),
        *user_pair("other", "Delivery progress report.", first),
        *user_pair("reply", "The shipyard sent the survey. Hold repairs.", later),
        *user_pair("second", "The shipyard sent a survey for Vega.", later),
    ]
    if case == "weak":
        rows[4]["citations"][0]["span"]["quote"] = "the survey"

    class Named(Repository):
        dense_ids = (
            ("other", "other-source", "plan") if case == "low_dense" else ("other", "other-source")
        )

        def lexical(self, query, limit):
            hits = [dict(unit_id="other"), dict(unit_id="plan", entity_match=True)]
            if case != "ambiguous":
                hits[1]["sole_entity_fact"] = "plan"
            if case != "no_original_hit":
                hits.append(dict(unit_id="plan-source"))
            return hits

        def referencing_user_facts(self, seed, *, single_reference=False):
            if case == "unlinked":
                return []
            pairs = [("reply", "reply-source")]
            return pairs + [("second", "second-source")] if case == "competing" else pairs

    service = Service(rows)
    service.repository = Named
    direct = recall(service, "off", level=level, query="Atlas progress")
    baseline = service.trace
    result = recall(service, level=level, query="Atlas progress")
    assert service.trace["fusion"] == baseline["fusion"]
    assert service.trace["arms"] == baseline["arms"]
    original = [i["unit_id"] for i in direct["items"]]
    assert "plan-source" in original and "reply-source" not in original
    if case in ("supported", "low_dense"):
        original.insert(original.index("plan-source") + 1, "reply-source")
        assert "Hold repairs." in result["context"]
    assert [i["unit_id"] for i in result["items"]] == original


def test_passage_led_pair_keeps_higher_priority_sibling_original():
    class Sibling(Repository):
        lexical_ids = ("plan", "other", "plan-source")

        def later_user_original(self, seed_id, passage_id):
            assert (seed_id, passage_id) == ("seed", "plan-source")
            return "reply-source"

        def referencing_user_facts(self, seed):
            pytest.fail("the sibling original already qualified")

    service = Service(evidence())
    service.repository = Sibling
    assert "reply-source" in {item["unit_id"] for item in recall(service)["items"]}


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


@pytest.mark.parametrize(
    "case",
    [
        "missing",
        "earlier",
        "weak_anchor",
        "competing_path",
        "already_ranked",
        "truncated",
        "superseded",
    ],
)
def test_user_original_can_supply_a_follow_up_when_split_facts_lack_links(case):
    rows = evidence()
    if case == "earlier":
        rows[-1]["time_evidence"][0]["at"] = "2026-01-01T00:00:00Z"
    if case == "truncated":
        rows[-1]["truncated"] = True

    class FollowUpRepository(Repository):
        def user_state(self):
            return {**super().user_state(), "has_name_changes": case == "superseded"}

        def name_change_pairs(self, ids, generation):
            if "reply-source" in ids:
                return [dict(seed="reply-source", unit_id="current-name", partner="reply")]
            return []

        def lexical(self, query, limit):
            if case == "weak_anchor":
                return [dict(unit_id="other")]
            return super().lexical(query, limit)

        def later_user_original(self, seed_id, passage_id):
            assert (seed_id, passage_id) == ("seed", "plan-source")
            assert case not in {"weak_anchor", "competing_path"}
            return "other-source" if case == "already_ranked" else "reply-source"

    svc = Service(rows, graph_paths={"reply": links()[:1]} if case == "competing_path" else {})
    svc.repository = FollowUpRepository
    direct = recall(svc, "off")
    result = recall(svc)
    if case == "missing":
        ids = [i["unit_id"] for i in result["items"]]
        assert ids == ["plan", "plan-source", "reply-source", "other", "other-source"]
        assert result["items"][2]["paths"] == []
        assert result["context"] == render_context(result["items"])
    else:
        assert result["items"] == direct["items"]


@pytest.mark.parametrize("level", ["fast", "normal"])
@pytest.mark.parametrize(
    "case",
    [
        "prior",
        "dense_original",
        "changed",
        "superseded",
        "tight",
        "ambiguous",
        "weak",
        "assistant",
        "later",
        "no_parent",
    ],
)
def test_personal_reminder_recovers_one_dated_user_original(level, case):
    first = "2026-01-02T02:00:00Z"
    recent = "2026-03-09T04:00:00Z"
    rows = [
        *user_pair(
            "early", "Route invoices through finance.", first if case != "later" else recent
        ),
        *user_pair("repeat", "Please route invoices through finance again.", recent),
        *user_pair("other", "Use freight on weekends.", recent),
        *user_pair("extra", "Use freight on weekends.", first),
    ]
    rows[0]["text"] = "The user asks to route invoices through finance."
    if case == "changed":
        rows[2], rows[3] = user_pair("repeat", "Stop routing invoices through finance.", recent)
    if case == "weak":
        rows[0]["text"] = "What about finance?"
    if case == "assistant":
        rows[0]["citations"][0]["span"]["role"] = "assistant"
        rows[1]["citations"][0]["role"] = "assistant"

    class Reminders(Repository):
        dense_ids = (
            ("other", "repeat", "repeat-source")
            if case == "dense_original"
            else ("other", "repeat")
        )
        lexical_ids = ("other",)

        def personal_evidence(self, vector, limit):
            ids = ["other-source"]
            if case != "no_parent":
                ids.append("repeat-source")
            return [dict(unit_id=k) for k in ids]

        def user_state(self):
            return {**super().user_state(), "has_name_changes": case == "superseded"}

        def name_change_pairs(self, ids, generation):
            if "early-source" in ids:
                return [dict(seed="early-source", unit_id="current-name", partner="early")]
            return []

        def earlier_user_references(self, seeds):
            pairs = {"repeat": ("early", "early-source")}
            if case == "ambiguous":
                pairs["other"] = ("extra", "extra-source")
            return [(k, *pairs[k]) for k in seeds if k in pairs]

    service = Service(rows)
    service.repository = Reminders
    options = dict(
        level=level, personal_evidence_candidates=4, partial_match_gate="user_fact_exchange"
    )
    direct = recall(service, "off", **options)
    if case == "tight":
        rows[0]["text"] += "context " * 20000
    result = recall(service, **options)
    ids = [row["unit_id"] for row in result["items"]]
    if case == "tight":
        assert "early-source" in ids and "early" not in ids
        assert "context context" not in result["context"]
    elif case in ("prior", "changed", "dense_original"):
        assert "early-source" in ids and "early" in ids
        assert ids.index("early-source") < ids.index("repeat-source")
        assert result["context"].index(rows[0]["text"]) < result["context"].index(rows[3]["text"])
        assert all(
            row["paths"] == []
            for row in result["items"]
            if row["unit_id"] in {"early-source", "early"}
        )
        assert "2026-01-02" in result["context"] and "2026-03-09" in result["context"]
        assert "Route invoices through finance." in result["context"]
        assert [node for node in ids if node not in ("early-source", "early")] == [
            row["unit_id"] for row in direct["items"]
        ]
        assert result["context_tokens"] == context_token_count(result["context"])
    else:
        assert result["items"] == direct["items"]


@pytest.mark.parametrize("at_fact_limit", [False, True])
def test_prior_never_displaces_ranked_evidence_or_overflows_either_pool(at_fact_limit):
    first = "2026-01-01T00:00:00Z"
    prior, original = user_pair("prior", "Use the east entrance.", first)
    center, passage = user_pair("reminder", "Still use the east entrance.", "2026-01-05T00:00:00Z")
    items = [center, passage]
    if at_fact_limit:
        other = deepcopy(center)
        other["unit_id"] = "other"
        items.insert(1, other)
    else:
        items.append(user_pair("ranked", "Read the manual.", first)[1])
    result = corroborated_pair(
        items,
        "reminder-source",
        None,
        prior,
        original,
        budget=12000,
        limit=2,
        supplemental=set(),
        deadline=float("inf"),
    )
    if at_fact_limit:
        assert result is not None
        assert result[0] == [original, *items]
        assert result[1] == render_context(result[0])
    else:
        assert result is None
