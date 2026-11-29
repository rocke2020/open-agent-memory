"""Ranking policies for complete Resource pages and their native passage leaders."""

import re
from collections import Counter
from collections.abc import Sequence
from math import isfinite, log

from oam.models.decision import DecisionQuestion
from oam.retrieval.algorithms import reciprocal_rank_fusion
from oam.retrieval.context import context_token_count, render_context

PROTECTED_PDF_PAGES = 5
PDF_TEXT_UNIT_WEIGHT = 0.7
PDF_TAIL_RRF_K = 20
CITED_PAGE_HEAD_LIMIT = 10
MARKDOWN_COVERAGE_END = 12
PDF_UNIT_TAIL_END = 20
PDF_SCOPE_CONFLICT = 0.8
PAGE_COMPANION_SECONDS = 2.0
MARKDOWN_COMPANION_CANDIDATES = 24
MARKDOWN_COMPANION_CHARACTERS = 8_000
MARKDOWN_COMPANION_TOKEN_LIMIT = 120_000
PDF_COMPANION_TEXT_LIMIT = 100_000
PDF_COMPANION_MAX_PAGE_TOKENS = 6_400
PDF_COMPANION_IMAGE_TOKENS = 800
PDF_COMPANION_MAX_IMAGES = 8
PDF_EVIDENCE_LEVELS = [
    "The page provides no usable evidence for the question, including evidence about a different "
    "entity, time period, or metric than the one requested.",
    "The page provides useful evidence for one material part of the question, or relevant "
    "supporting context that needs another page to establish the requested facts.",
    "The page directly supplies the main requested facts or central comparison, with the "
    "matching entities, time periods, and figures where the question requires them.",
]
_PAGE_NUMBER_END = re.compile(r"(?:^|\s)\d{1,3}(?:\s+\d{1,3}){0,2}$")
_COVERAGE_TERM = re.compile(r"\b[a-z0-9]{2,}\b")


def rank_pdf_tail(primary: tuple[str, ...], pages: Sequence[dict]) -> tuple[str, ...]:
    """Refine the PDF tail in place, preserving the primary head and other formats."""
    pdf = {page["unit_id"]: page for page in pages if page["kind"] == "image"}
    tail = [node for node in primary if node in pdf][PROTECTED_PDF_PAGES:]
    scores = {}
    for node in tail:
        image = pdf[node].get("image_score")
        if image is None:
            continue
        unit = pdf[node].get("unit_score")
        scores[node] = (
            image
            if unit is None
            else (1 - PDF_TEXT_UNIT_WEIGHT) * image + PDF_TEXT_UNIT_WEIGHT * unit
        )
    if len(scores) < 2:
        return primary
    eligible = [node for node in tail if node in scores]
    dense = sorted(eligible, key=scores.__getitem__, reverse=True)
    fused = reciprocal_rank_fusion((eligible, dense), rrf_k=PDF_TAIL_RRF_K, weights=(1, 0.5))
    nodes = iter(hit.node_id for hit in fused)
    return tuple(next(nodes) if node in scores else node for node in primary)


def _page_key(citation):
    if citation.get("page"):
        return citation["source_id"], citation["source_version"], citation["page"]
    return None


def cited_pdf_page(item):
    if item["kind"] != "resource_passage" or item["origin"] != "evidence":
        return None
    pages = {_page_key(citation) for citation in item["citations"]}
    return pages.pop() if len(pages) == 1 else None


def cited_pdf_head(items):
    return cited_page_head(items, cited_pdf_page)


def cited_page_head(items, item_key):
    return tuple(dict.fromkeys(page for item in items if (page := item_key(item))))[
        :CITED_PAGE_HEAD_LIMIT
    ]


def reorder_page_candidates(items, order, item_key):
    ranks = {page: rank for rank, page in enumerate(order)}
    keys = [item_key(item) for item in items]
    slots = [index for index, key in enumerate(keys) if key in ranks]
    result = list(items)
    by_rank = sorted(slots, key=lambda index: ranks[keys[index]])
    for index, source in zip(slots, by_rank, strict=True):
        result[index] = items[source]
    return result


def _reorder_context(items, order, item_key, context_limit, *, movable_order=None):
    result = reorder_page_candidates(
        items, order if movable_order is None else movable_order, item_key
    )
    actual = tuple(dict.fromkeys(key for item in result if (key := item_key(item))))
    if actual[: len(order)] != order:
        return None
    if context_limit is None:
        return result, "", 0
    context = render_context(result)
    tokens = context_token_count(context)
    if tokens <= context_limit:
        return result, context, tokens
    return None


def resource_reference_keys(item):
    return tuple(
        (citation["source_id"], citation["source_version"], citation.get("page"))
        for citation in item["citations"]
    )


def ranked_resource_references(items, limit):
    references = {}
    for item in items:
        if item["kind"] != "resource_passage" or item["origin"] != "evidence":
            continue
        for source in resource_reference_keys(item):
            references.setdefault(source, item["unit_id"])
        if len(references) >= limit:
            break
    return [
        (
            {"source_id": source, "source_version": version, **({"page": page} if page else {})},
            unit_id,
        )
        for (source, version, page), unit_id in list(references.items())[:limit]
    ]


def reorder_pdf_candidates(items, order):
    return reorder_page_candidates(items, order, cited_pdf_page)


def markdown_companion_documents(query, pages):
    documents = tuple(page["text"][:MARKDOWN_COMPANION_CHARACTERS] for page in pages)
    estimated = int(
        1.25
        * (
            len(documents) * context_token_count(query)
            + sum(context_token_count(document) for document in documents)
        )
    )
    return documents if estimated <= MARKDOWN_COMPANION_TOKEN_LIMIT else ()


def pdf_companion_image_ids(query, pages, dense):
    sizes = [context_token_count(page["text"]) for page in pages]
    if not sizes or not 0 < max(sizes) < PDF_COMPANION_MAX_PAGE_TOKENS:
        return ()
    estimate = int(1.25 * (sum(sizes) + len(sizes) * context_token_count(query)))
    slots = min(
        PDF_COMPANION_MAX_IMAGES,
        max(0, (PDF_COMPANION_TEXT_LIMIT - estimate) // PDF_COMPANION_IMAGE_TOKENS),
    )
    candidates = {page["unit_id"] for page in pages}
    return tuple(node for node in dense if node in candidates)[:slots]


def pdf_visual_agreement(head, pages):
    """Compare the cited head with five distinct pages ranked by image-only cosine."""
    measured = {}
    for page in pages:
        score = page.get("image_score")
        if score is None or not isfinite(score):
            continue
        identity = page["source_id"], page["source_version"], page["page"]
        measured[identity] = max(measured.get(identity, score), score)
    highest = sorted(measured, key=lambda page: (-measured[page], page))[:5]
    return len(highest) == 5 and len(set(highest).intersection(head)) >= 3


def pdf_companion_page_order(head, roster, page_scores):
    original = tuple(dict.fromkeys((*head, *roster)))
    tail = original[PROTECTED_PDF_PAGES:]
    scored_tail = tuple(page for page in tail if page in page_scores)
    if len(scored_tail) < 2:
        return original
    by_model = sorted(scored_tail, key=page_scores.__getitem__, reverse=True)
    keys = {str(page): page for page in scored_tail}
    fused = reciprocal_rank_fusion((tuple(keys), tuple(map(str, by_model))), rrf_k=PDF_TAIL_RRF_K)
    ordered = iter(keys[hit.node_id] for hit in fused)
    return original[:PROTECTED_PDF_PAGES] + tuple(
        next(ordered) if page in page_scores else page for page in tail
    )


def pdf_companion_preserves_other_evidence(before, after, pdf_sources):
    def other(items):
        return [
            item
            for item in items
            if (page := cited_pdf_page(item)) is None or page[:2] not in pdf_sources
        ]

    return other(before) == other(after)


def markdown_page_selector(pages):
    unit_ids = {page["unit_id"] for page in pages}
    by_source = {
        (p["source_id"], p["source_version"]): p["unit_id"] for p in pages if "source_id" in p
    }

    def key(item):
        if item["kind"] != "resource_passage" or item["origin"] != "evidence":
            return None
        citations = item["citations"]
        if len(citations) != 1 or citations[0].get("page"):
            return None
        citation = citations[0]
        if item["unit_id"] in unit_ids:
            return item["unit_id"]
        return by_source.get((citation["source_id"], citation["source_version"]))

    return key


def markdown_lexical_head(head, lexical):
    present = set(head)
    filtered = tuple(node for node in lexical if node in present)
    return tuple(
        hit.node_id for hit in reciprocal_rank_fusion((head, filtered), rrf_k=PDF_TAIL_RRF_K)
    )


def coverage_terms(text):
    return set(_COVERAGE_TERM.findall(text.casefold()))


def markdown_coverage_order(order, texts, corpus_size, frequencies):
    weights = {
        term: log(corpus_size / frequency)
        for term, frequency in frequencies.items()
        if 0 < frequency * 2 < corpus_size
    }
    if not weights:
        return order
    front = order[:PROTECTED_PDF_PAGES]
    pending = list(order[PROTECTED_PDF_PAGES:MARKDOWN_COVERAGE_END])
    original_rank = {node: rank for rank, node in enumerate(pending)}
    terms = {node: coverage_terms(texts[node]) & weights.keys() for node in (*front, *pending)}
    seen = Counter(term for node in front for term in terms[node])
    chosen = []
    while pending:
        by_coverage = sorted(
            pending,
            key=lambda node: (
                -sum(weights[term] * (0.5 ** seen[term]) for term in sorted(terms[node])),
                original_rank[node],
            ),
        )
        new_rank = {node: rank for rank, node in enumerate(by_coverage)}
        best = max(
            pending, key=lambda node: 1 / (2 + original_rank[node]) + 1 / (2 + new_rank[node])
        )
        pending.remove(best)
        chosen.append(best)
        seen.update(terms[best])
    return (*front, *chosen, *order[MARKDOWN_COVERAGE_END:])


def is_navigation_page(text):
    rows = [
        row
        for line in text.splitlines()
        if (row := " ".join(line.strip("# |\t").replace("|", " ").split()))
        and any(character.isalnum() for character in row)
    ]
    for position, row in enumerate(rows[:8]):
        if row.casefold() != "table of contents":
            continue
        for label_pos in range(position + 1, min(position + 4, len(rows))):
            if rows[label_pos].casefold() in {"page", "pages", "page no."}:
                entries = rows[label_pos + 1 :]
                numbers = sum(bool(_PAGE_NUMBER_END.search(entry)) for entry in entries)
                return (
                    numbers >= 6
                    and numbers * 3 >= len(entries)
                    and all(len(entry.split()) <= 16 for entry in entries)
                )
    return False


def contents_repack_order(head, primary, texts):
    navigation = {node for node in head if is_navigation_page(texts.get(node, ""))}
    if not navigation:
        return ()
    tail = tuple(node for node in primary if node not in head)
    navigation.update(node for node in tail if is_navigation_page(texts[node]))
    return tuple(sorted((*head, *tail), key=navigation.__contains__))


def rank_cited_markdown_context(items, key, dense, context_limit):
    """Fuse dense scores within already cited text pages."""
    head = cited_page_head(items, key)
    if len(head) < 2:
        return None
    positions = {node: rank for rank, node in enumerate(head, 1)}
    dense_ranks = {node: rank for rank, node in enumerate(dense, 1)}

    def dense_score(node):
        score = 1 / (PDF_TAIL_RRF_K + positions[node])
        if node in dense_ranks:
            score += 0.5 / (PDF_TAIL_RRF_K + dense_ranks[node])
        return score

    order = (head[0], *sorted(head[1:], key=dense_score, reverse=True))
    return _reorder_context(items, order, key, context_limit)


def rank_cited_markdown_companion(items, key, scores, context_limit):
    """Order scored text citations at ranks two through ten, keeping all other slots."""
    order = tuple(dict.fromkeys(page for item in items if (page := key(item))))
    movable = tuple(page for page in order[1:CITED_PAGE_HEAD_LIMIT] if page in scores)
    if len(movable) < 2:
        return None
    # Use incumbent positions as stable tie-break IDs in the rank fusion.
    positions = {page: str(index) for index, page in enumerate(movable)}
    supplemental = sorted(movable, key=scores.__getitem__, reverse=True)
    fused = tuple(
        movable[int(hit.node_id)]
        for hit in reciprocal_rank_fusion(
            (tuple(positions.values()), tuple(positions[page] for page in supplemental)),
            rrf_k=PDF_TAIL_RRF_K,
        )
    )
    if fused == movable:
        return None
    replacement = iter(fused)
    requested = tuple(next(replacement) if page in positions else page for page in order)
    return _reorder_context(items, requested, key, context_limit, movable_order=fused)


def rank_cited_markdown_passage_tail(items, key, dense, context_limit):
    """Refine measured tail slots using the exact passages returned to the caller."""
    dense_ranks = {unit: rank for rank, unit in enumerate(dense, 1)}
    passage_ranks = {}
    for item in items:
        page = key(item)
        rank = dense_ranks.get(item["unit_id"])
        if page is not None and rank is not None:
            passage_ranks[page] = min(passage_ranks.get(page, rank), rank)
    return _rank_measured_tail(items, key, passage_ranks, MARKDOWN_COVERAGE_END, context_limit)


def rank_cited_pdf_unit_tail(items, scores, fixed, context_limit):
    """Fuse measured PDF page scores with citation order, preserving explicit demotions."""
    measured = [page for page, score in scores.items() if score is not None]
    measured.sort(key=scores.__getitem__, reverse=True)
    ranks = {page: rank for rank, page in enumerate(measured, 1) if page not in fixed}
    return _rank_measured_tail(
        items, cited_pdf_page, ranks, PDF_UNIT_TAIL_END, context_limit, keep_other_slots=True
    )


def _rank_measured_tail(items, key, passage_ranks, end, context_limit, *, keep_other_slots=False):
    order = tuple(dict.fromkeys(page for item in items if (page := key(item))))
    positions = {page: rank for rank, page in enumerate(order, 1)}
    band = order[PROTECTED_PDF_PAGES:end]
    measured = [page for page in band if page in passage_ranks]
    ranked = iter(
        sorted(
            measured,
            key=lambda page: (
                1 / (PDF_TAIL_RRF_K + positions[page])
                + 0.5 / (PDF_TAIL_RRF_K + passage_ranks[page])
            ),
            reverse=True,
        )
    )
    requested = (
        *order[:PROTECTED_PDF_PAGES],
        *(next(ranked) if page in passage_ranks else page for page in band),
        *order[end:],
    )
    if requested == order:
        return None
    movable = tuple(page for page in requested if page in measured) if keep_other_slots else None
    return _reorder_context(items, requested, key, context_limit, movable_order=movable)


def _scope_questions(pages):
    questions = {}
    for page in pages:
        questions[page["unit_id"]] = DecisionQuestion(
            type="score",
            instructions=(
                "How useful is this PDF page as evidence for the original retrieval question "
                f"in state?\n\n{page['text']}"
            ),
            criteria=PDF_EVIDENCE_LEVELS,
        )
    for page in pages:
        unit, body, filename = page["unit_id"], page["text"], page["filename"]
        questions[f"scope-{unit}"] = DecisionQuestion(
            type="choice",
            instructions=(
                "Determine whether this page's evidence applies to the entities and time periods "
                "requested in state. A page may supply one part of a comparison. Use the document "
                "name as source context and the page itself to check which facts it reports.\n\n"
                f"Document: {filename}\n\n{body}"
            ),
            criteria={
                "conflict": "The evidence clearly concerns a different entity or period and "
                "supplies no applicable partial evidence.",
                "compatible": "The evidence applies to at least one requested entity and period.",
                "unclear": "The entity or time period of the page's evidence is unclear.",
            },
        )
    return questions


def grade_cited_pdf_context(items, head, pages, lexical, decide, context_limit):
    """Find the protected head using the same already-admitted source items."""
    lexical_order = tuple(page for page in dict.fromkeys(lexical) if page in head)
    original_head = head
    lexical_context = None
    if lexical_order:
        lead = {cited_pdf_page(item): item["unit_id"] for item in reversed(items)}
        keys = {lead[page]: page for page in head}
        fused = reciprocal_rank_fusion(
            (tuple(keys), tuple(lead[page] for page in lexical_order)), rrf_k=PDF_TAIL_RRF_K
        )
        head = tuple(keys[hit.node_id] for hit in fused)
        lexical_context = _reorder_context(items, head, cited_pdf_page, context_limit)
        if lexical_context is None:
            head = original_head
    scoped = [page for page in head[1:PROTECTED_PDF_PAGES] if page in pages]
    if not scoped:
        return head, set(), lexical_context
    answers = decide(_scope_questions([pages[page] for page in scoped])).answers
    grades, conflicts = {}, set()
    for page in scoped:
        unit = pages[page]["unit_id"]
        grade = answers[unit].score
        probabilities = answers[f"scope-{unit}"].probabilities or {}
        if grade is None or "conflict" not in probabilities:
            raise ValueError("PDF applicability requires grades and conflict probabilities")
        conflict = probabilities["conflict"] >= PDF_SCOPE_CONFLICT
        grades[page] = grade - len(PDF_EVIDENCE_LEVELS) * conflict
        if conflict:
            conflicts.add(page)
    scoped_order = iter(sorted(scoped, key=grades.__getitem__, reverse=True))
    graded = tuple(next(scoped_order) if page in grades else page for page in head)
    graded_context = None
    if graded != head:
        graded_context = _reorder_context(items, graded, cited_pdf_page, context_limit)
        if graded_context is None:
            graded = head
    return graded, conflicts, graded_context or lexical_context


def apply_pdf_scope_order(items, head, conflicts, context_limit):
    actual = cited_pdf_head(items)
    if set(actual) != set(head):
        head = actual
    final = head[:1] + tuple(sorted(head[1:], key=conflicts.__contains__))
    return (
        _reorder_context(items, final, cited_pdf_page, context_limit) if final != actual else None
    )
