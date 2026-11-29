"""A PDF short-unit match refines measured citation slots under the caller budget."""

from test_resource_guided_recall import resource

from oam.retrieval import resource_ranking
from oam.retrieval.context import context_token_count, render_context


def test_pdf_companion_can_repack_an_unscored_page_from_the_same_report():
    scored = resource("high", "owned-report", 0, "A scored PDF candidate.")
    extra = resource("extra", "owned-report", 0, "An additional eligible PDF page.")
    unrelated = resource("other", "other-report", 0, "Evidence from another report.")
    for page, item in enumerate((scored, extra, unrelated), 1):
        item["citations"][0]["page"] = page
    text = resource("text", "markdown", 0, "An independent Markdown resource.")
    known = {("owned-report", 1)}
    preserves = resource_ranking.pdf_companion_preserves_other_evidence
    before = [scored, unrelated, text]
    assert preserves(before, [extra, unrelated, text], known)
    assert not preserves(before, [extra, unrelated], known)
    assert not preserves(before, [extra, text], known)
    assert not preserves(before, [extra, text, unrelated], known)


def test_pdf_unit_tail_keeps_scope_conflicts_unmeasured_slots_and_other_origins():
    items = [resource(f"u{i}", "report", i, f"Source evidence {i}.") for i in range(1, 22)]
    for index, item in enumerate(items, 1):
        item["citations"][0]["page"] = index
    other = resource("other", "text", 0, "A separate text resource.")
    items.insert(6, other)
    key = resource_ranking.cited_pdf_page
    pages = [key(item) for item in items if key(item)]
    second_passage = {**items[1], "unit_id": "u2-second", "text": "More evidence from page two."}
    items.insert(12, second_passage)
    # Other shortlisted pages count towards the absolute similarity rank.
    scores = {("outside", 1, n): 0.5 for n in range(50)}
    scores.update({page: 0.1 for page in pages})
    scores.update({pages[5]: None, pages[9]: 0.99, pages[10]: 0.98, pages[20]: 1.0})
    fixed = {pages[9]}
    reordered = resource_ranking.rank_cited_pdf_unit_tail(items, scores, fixed, 10_000)
    assert reordered is not None
    ordered, context, tokens = reordered
    after = list(dict.fromkeys(key(item) for item in ordered if key(item)))
    assert after[:6] == pages[:6]
    assert after[6] == pages[10]
    assert after[9] == pages[9] and after[20:] == pages[20:]
    assert ordered[:5] == items[:5] and ordered[12] is second_passage
    assert ordered[6] is other and sorted(map(id, items)) == sorted(map(id, ordered))
    assert context == render_context(ordered) and tokens == context_token_count(context)
    assert resource_ranking.rank_cited_pdf_unit_tail(items, scores, fixed, tokens - 1) is None
    assert resource_ranking.rank_cited_pdf_unit_tail(items, {}, fixed, 10_000) is None
