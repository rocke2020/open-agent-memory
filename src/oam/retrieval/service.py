"""One non-generative recall pipeline with a single operation deadline."""

from __future__ import annotations

import hashlib
import logging
import time
from base64 import b64encode
from collections import defaultdict
from concurrent.futures import CancelledError, ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime
from itertools import zip_longest
from threading import Event
from uuid import uuid4

import httpx
import psycopg
from psycopg_pool import PoolTimeout

from oam.auth.credentials import AuthorizedUser
from oam.config import NormalSearchTier, OAMConfig
from oam.contracts.retain import RANKED_EVIDENCE_DEFAULT_TOKENS, RecallRequest
from oam.contracts.search import SearchRequest, TimeBasis
from oam.indexing.identity import RESOURCE_PAGE_EMBEDDING_GENERATION_SUFFIX
from oam.models.decision import DecisionQuestion
from oam.models.embedding_inputs import EmbeddingInputLimitError
from oam.models.embedding_text import query_prefix
from oam.models.runtime import ModelOutputError
from oam.quotes import unique_quote
from oam.resources.pdf_isolated import render_rerank_pages
from oam.retrieval.algorithms import (
    GraphEdge,
    TimeRange,
    ordinary_graph_activation,
    reciprocal_rank_fusion,
    select_temporal_seeds,
    temporal_spread,
)
from oam.retrieval.context import (
    CONTEXT_TOKENIZER,
    ORIGINAL_KINDS,
    adjacent_graph_evidence,
    assemble_context,
    bundle_items,
    context_token_count,
    corroborated_pair,
    corroboration_anchor,
    expand_resource_context,
    extend_resource_evidence,
    has_exact_support,
    mentioned_time,
    render_context,
    report_calendar,
    source_diverse_seed_order,
    source_window_excerpts,
    source_window_ids,
    supported_user_original,
)
from oam.retrieval.local_context import local_evidence_ids, matched_reply_original
from oam.retrieval.pdf_companion import PdfCompanionWork
from oam.retrieval.query_time import infer_query_time
from oam.retrieval.repository import RecallRepository, has_literal_anchor, separate_shared_terms
from oam.retrieval.resource_ranking import (
    MARKDOWN_COMPANION_CANDIDATES,
    PAGE_COMPANION_SECONDS,
    PROTECTED_PDF_PAGES,
    apply_pdf_scope_order,
    cited_page_head,
    cited_pdf_head,
    cited_pdf_page,
    contents_repack_order,
    coverage_terms,
    grade_cited_pdf_context,
    is_navigation_page,
    markdown_companion_documents,
    markdown_coverage_order,
    markdown_lexical_head,
    markdown_page_selector,
    pdf_companion_image_ids,
    pdf_companion_page_order,
    pdf_companion_preserves_other_evidence,
    pdf_visual_agreement,
    rank_cited_markdown_companion,
    rank_cited_markdown_context,
    rank_cited_markdown_passage_tail,
    rank_cited_pdf_unit_tail,
    rank_pdf_tail,
    ranked_resource_references,
    reorder_page_candidates,
    resource_reference_keys,
)
from oam.tokens import estimate_units, estimated_tokens

USER_PASSAGE_COMPANION_LIMIT = 16
PDF_COMPANION_SECONDS = 4.75
PDF_COMPANION_RETURN_RESERVE_SECONDS = 0.1
RESOURCE_CONTEXT_RETURN_RESERVE_SECONDS = 0.1
RELATED_SOURCE_WINDOW_OFFSETS = (0, 1, -1, 2, -2, 3)
# Speculation may borrow an idle SQL connection without queuing behind required recall work.
RESOURCE_PREFETCH_CHECKOUT_SECONDS = 0.01
RESOURCE_TERM_PREFETCH_SECONDS = 0.4
RESOURCE_PAGE_QUESTION = "Can the retrieval question in state be answered from the following page?"
RESOURCE_PAGE_DECISION_WORKERS = 4
PDF_SINGLE_BATCH_PAGES = 32


class RecallUnavailable(RuntimeError):
    """The configured current index cannot satisfy this recall operation."""


def _plain_text_resource(item):
    return (
        item["kind"] == "resource_passage"
        and item["origin"] == "evidence"
        and len(item["citations"]) == 1
        and str(item["citations"][0].get("block", "")).startswith("text:")
    )


def _resource_context_seeds(items):
    pages = set()
    for item in items:
        if item["kind"] != "resource_passage" or item["origin"] != "evidence":
            continue
        citation = item["citations"][0]
        if citation.get("content_kind") == "image":
            continue
        block = citation.get("block", "")
        if block.startswith("pdf:"):
            page = cited_pdf_page(item)
            if not page or page in pages:
                continue
            pages.add(page)
        elif not block.startswith(("text:", "file:")):
            continue
        yield item["unit_id"]


def _resource_rerank_slate(read, query, generation, arms, global_ids, limit):
    lexical, dense = arms.get("lexical", ()), arms.get("dense", ())
    openings = read(
        "resource_source_openings", tuple(dict.fromkeys((*lexical, *dense))), generation
    )

    def sources(ids):
        return tuple(dict.fromkeys(openings[unit_id][0] for unit_id in ids if unit_id in openings))[
            :3
        ]

    lexical_sources, dense_sources = sources(lexical), sources(dense)
    selected_sources = dense_sources
    if lexical_sources:
        documents = read("resource_document_rank", query, generation, 3)
        selected_sources = tuple(
            dict.fromkeys(
                source
                for ordered in zip_longest(documents, dense_sources, lexical_sources)
                for source in ordered
                if source is not None
            )
        )[:3]

    clauses = read("resource_clause_rank", query, generation, selected_sources, limit)
    focused = [iter(clauses[source]) for source in selected_sources if clauses.get(source)]
    supplement = (
        unit_id
        for ordered in zip_longest(*focused[:1], *focused)
        for unit_id in ordered
        if unit_id is not None
    )
    # Reserve one third of the reranker inputs for global passage search.
    needed = tuple(dict.fromkeys((*global_ids[: (limit + 2) // 3], *supplement, *global_ids)))[
        :limit
    ]
    rows = read("hydrate", needed)
    openings = read("resource_source_openings", tuple(row["unit_id"] for row in rows), generation)
    if not rows or any(
        not _plain_text_resource(row)
        or row["unit_id"] not in openings
        or openings[row["unit_id"]][0] != row["citations"][0]["source_id"]
        for row in rows
    ):
        return None
    return rows, tuple(
        f"Source opening: {openings[row['unit_id']][1].strip()}\nPassage: {row['text']}"
        for row in rows
    )


def _corroborated_candidate(read, passage_id, since, seeds, vector, minimum, excluded):
    """Return a supported pair, or the sibling seed only when it has no neighbors."""
    extra = read("supported_fact_ids", (passage_id,), vector, 1, seeds)
    if not (extra and extra[0]["score"] >= minimum):
        return None, None
    seed = extra[0]["unit_id"]
    ranked, evidence = read(
        "ordinary",
        (seed,),
        vector,
        include_semantic=True,
        include_entities=True,
        include_causal=False,
    )
    if not ranked:
        return None, seed

    def both_relations(paths):
        return {"entity", "semantic"} <= {path["relation"] for path in paths}

    candidates = {}
    for node in ranked:
        if node in excluded:
            continue
        paths = [
            path
            for path in evidence.get(node, ())
            if path["arm"] == "graph" and path["nodes"] == [seed, node]
        ]
        if both_relations(paths):
            candidates[node] = paths
    if not candidates:
        return None, None
    valid = read("valid_paths", candidates, vector)
    targets = tuple(node for node in candidates if both_relations(valid.get(node, ())))
    return _user_pair(read, passage_id, seed, valid, targets, excluded, since=since), None


def _later_original(read, items, arms, limit, passage_id, seed, excluded):
    """Use the original alone when both direct arms point to the same user message."""
    if not arms.get("lexical") or arms["lexical"][0] not in arms["dense"][:limit]:
        return None
    selected = {item["unit_id"]: item for item in items}
    anchor = selected.get(arms["lexical"][0])
    if not anchor or anchor["kind"] != "fact":
        return None
    source = supported_user_original(anchor, selected)
    if not source or source["unit_id"] != passage_id:
        return None
    target = read("later_user_original", seed, passage_id)
    if not target or target in excluded:
        return None
    rows = read("hydrate", (target,))
    when = corroboration_anchor(rows, target, limit)
    if not when or when <= mentioned_time(source):
        return None
    original = {k: v for k, v in rows[0].items() if k != "locator"}
    original["paths"] = []
    return passage_id, None, None, original


def _user_pair(read, passage_id, seed, valid, targets, excluded, *, since=None):
    if not targets:
        return None
    for row in read("hydrate", targets):
        if (
            row["kind"] != "fact"
            or row["origin"] != "memory"
            or row.get("truncated")
            or len(row["citations"]) != 1
            or not isinstance(span := row["citations"][0].get("span"), dict)
            or span.get("role") != "user"
            or not isinstance(source := row["citations"][0].get("passage_id"), str)
            or not source
            or source in excluded
            or (when := mentioned_time(row)) is None
            or (since is not None and when <= since)
        ):
            continue
        originals = read("hydrate", (source,))
        if not originals or originals[0]["origin"] != "memory":
            return None
        fact = {k: v for k, v in row.items() if k != "locator"}
        fact["paths"] = valid[row["unit_id"]]
        original = {k: v for k, v in originals[0].items() if k != "locator"}
        original["paths"] = []
        return passage_id, seed, fact, original
    return None


def _alias_pair(read, items, lexical, arms, limit, vector, excluded):
    """An explicit alias connects two names without implying a later update."""
    selected = {row["unit_id"]: row for row in items}
    dense = set(arms["dense"][:limit])
    prefix = set(arms["lexical"][:limit])
    for hit in lexical:
        seed = hit["unit_id"]
        hint = hit.get("alias_target")
        if not hint or not hit.get("entity_match") or seed not in prefix or seed not in selected:
            continue
        target = hint["target"]
        if target in excluded:
            continue
        original = supported_user_original(selected[seed], selected)
        if not original or (seed not in dense and original["unit_id"] not in dense):
            continue
        path = {
            "arm": "graph",
            "relation": "entity",
            "nodes": [seed, target],
            "entity": hint["entity"],
            "name_ids": hint["name_ids"],
        }
        valid = read("valid_paths", {target: [path]}, vector)
        # All hits share the same single binding. Stop if its proof has changed.
        if not any(p.get("alias_witnesses") for p in valid.get(target, ())):
            return None
        return _user_pair(read, original["unit_id"], seed, valid, (target,), excluded)
    return None


def _referenced_original(read, items, arms, limit, excluded, *, entity_seed=None):
    """An explicit reference can locate an original, never prove a state change."""
    prefix = arms.get("lexical", ())[:limit]
    leaders = arms["dense"][:2]
    selected = {item["unit_id"]: item for item in items}
    if entity_seed is None:
        if len(leaders) != 2:
            return None
        fact_id = next(
            (uid for uid in leaders if selected.get(uid, {}).get("kind") == "fact"), None
        )
    else:
        fact_id = entity_seed
    anchor = selected.get(fact_id)
    if not anchor or not (source := supported_user_original(anchor, selected)):
        return None
    pair = {fact_id, source["unit_id"]}
    if not pair.issubset(prefix):
        return None
    if entity_seed is None:
        if pair != set(leaders):
            return None
        pairs = read("referencing_user_facts", fact_id)
    else:
        if pair == set(leaders):  # Already checked with the stronger dense witness.
            return None
        pairs = read("referencing_user_facts", fact_id, single_reference=True)
    return _reference_passage(
        read, selected, [(fact_id, node, passage) for node, passage in pairs], excluded
    )


def _earlier_reference(read, items, arms, excluded, personal):
    """Look back one hop when a selected dense fact and personal original agree."""
    if not personal:
        return None
    selected = {item["unit_id"]: item for item in items}
    seeds = [
        node
        for node in arms["dense"]
        if node in selected
        and (original := supported_user_original(selected[node], selected))
        and original["unit_id"] in personal
    ]
    if not seeds:
        return None
    pairs = read("earlier_user_references", seeds)
    return _reference_passage(read, selected, pairs, excluded, earlier=True)


def _reference_passage(read, selected, pairs, excluded, *, earlier=False):
    """Use only explicit, source-backed references with an unambiguous destination."""
    if not pairs:
        return None
    ids = tuple(dict.fromkeys(node for _, *targets in pairs for node in targets))
    rows = {row["unit_id"]: row for row in read("hydrate", ids)}
    matches = set()
    for seed, node, passage in pairs:
        anchor = selected[seed]
        source = supported_user_original(anchor, selected)
        fact = rows.get(node)
        if not source or not fact or not (original := supported_user_original(fact, rows)):
            continue
        first, last = (original, source) if earlier else (source, original)
        if (
            original["unit_id"] == passage
            and original["citations"][0]["source_id"] != source["citations"][0]["source_id"]
            and mentioned_time(first) < mentioned_time(last)
            and separate_shared_terms(
                anchor["text"],
                anchor["citations"][0]["span"]["quote"],
                fact["text"],
                fact["citations"][0]["span"]["quote"],
            )
        ):
            if node in excluded or passage in excluded:
                return None
            matches.add((seed, node, passage) if earlier else (seed, None, passage))
    if len(matches) != 1:
        return None
    seed, node, passage = matches.pop()
    anchor_id = selected[seed]["citations"][0]["passage_id"]
    prior = None
    if node is not None:
        prior = {key: value for key, value in rows[node].items() if key != "locator"}
        prior["paths"] = []
    original = {key: value for key, value in rows[passage].items() if key != "locator"}
    return anchor_id, None, prior, {**original, "paths": []}


def _related_original(read, query, generation, items, arms, limit, gated):
    """Find one later source for a retained user fact strong in both channels."""
    selected = {row["unit_id"]: row for row in items}
    lexical = set(arms["lexical"][:limit])
    for node in arms["dense"][:limit]:
        if node in lexical and node in selected:
            anchor = selected[node]
            source = supported_user_original(anchor, selected)
            if source:
                break
    else:
        return None
    candidates, originals = {}, {}
    for fact, original in gated:
        if (
            original["unit_id"] not in selected
            and supported_user_original(fact, {original["unit_id"]: original})
            and original["citations"][0]["source_id"] != source["citations"][0]["source_id"]
            and mentioned_time(fact) > mentioned_time(anchor)
        ):
            candidates[fact["unit_id"]] = fact
            originals[original["unit_id"]] = original
    if not candidates:
        return None
    matches = read("related_user_facts", query, generation, anchor, candidates)
    sources = {candidates[node]["citations"][0]["passage_id"] for node in matches}
    if len(sources) == 1:
        # A gated source may carry hydration paths from a discarded insight.
        original = originals[sources.pop()]
        return source["unit_id"], None, None, {**original, "paths": []}
    return None


class RecallService:
    def __init__(
        self,
        config: OAMConfig,
        pool,
        models,
        *,
        generation_id: str,
        pdf_companions: PdfCompanionWork | None = None,
    ):
        self.config = config
        self.pool = pool
        self.models = models
        self.generation_id = generation_id
        self.pdf_companions = pdf_companions

    @contextmanager
    def _repository(self, authority, request, deadline, *, checkout_timeout=None):
        remaining = _remaining(deadline)
        with (
            self.pool.connection(
                timeout=remaining if checkout_timeout is None else min(remaining, checkout_timeout)
            ) as connection,
            connection.transaction(),
        ):
            yield RecallRepository(
                connection,
                authority,
                self.config,
                deadline=deadline,
                request=request,
                read_committed=(
                    request.recall_level.value == "fast"
                    and not request.allow_partial
                    and request.time_window is None
                ),
            )

    def _rank_resource_pages(self, query, pages, deadline, meters, *, while_pending=None):
        questions = {
            item["unit_id"]: DecisionQuestion(
                type="noul", instructions=f"{RESOURCE_PAGE_QUESTION}\n\n{item['text']}"
            )
            for item in pages
        }

        def decide(batch):
            try:
                result = self.models.decide(query, batch, timeout_seconds=_remaining(deadline))
                completed = time.monotonic()
            except (RuntimeError, ValueError, TimeoutError, httpx.HTTPError) as error:
                usage = error.usage if isinstance(error, ModelOutputError) else None
                meter = {"outcome": "failed", "error": type(error).__name__}
                if usage is not None:
                    meter.update(usage.model_dump(mode="json"))
                return None, error, meter, time.monotonic()
            return (
                result,
                None,
                {
                    "outcome": "success",
                    "model": result.model,
                    **result.usage.model_dump(mode="json"),
                },
                completed,
            )

        batches = []
        for kind in ("text", "image"):
            group = {item["unit_id"]: item["text"] for item in pages if item["kind"] == kind}
            if not group:
                continue
            count = min(RESOURCE_PAGE_DECISION_WORKERS, len(group))
            if kind == "image":
                count = 2 if len(group) > PDF_SINGLE_BATCH_PAGES else 1
            if count == 1:
                batches.append({key: questions[key] for key in group})
                continue
            lengths = {key: context_token_count(body) for key, body in group.items()}
            loads = [0] * count
            membership = {}
            for key in sorted(group, key=lambda key: -lengths[key]):
                batch = min(range(count), key=loads.__getitem__)
                membership[key] = batch
                loads[batch] += lengths[key]
            balanced = [{} for _ in range(count)]
            for key in group:
                balanced[membership[key]][key] = questions[key]
            batches.extend(balanced)
        if len(batches) == 1:
            replies = (decide(batches[0]),)
        else:
            with ThreadPoolExecutor(
                max_workers=min(len(batches), RESOURCE_PAGE_DECISION_WORKERS),
                thread_name_prefix="oam-page-rank",
            ) as executor:
                pending = executor.map(decide, batches)
                if while_pending is not None:
                    while_pending()
                replies = tuple(pending)

        meters.extend(meter for _, _, meter, _ in replies)
        for _, error, _, _ in replies:
            if error is not None:
                raise error
        scores = {
            key: answer.noul
            for reply, _, _, _ in replies
            if reply is not None
            for key, answer in reply.answers.items()
            if answer.noul is not None
        }
        if scores.keys() != questions.keys():
            raise ValueError("resource page decisions did not score every candidate")
        return {key: scores[key] for key in questions}, max(reply[3] for reply in replies)

    def _score_page_companion(self, query, documents, deadline, *, images=None):
        if not documents:
            return time.monotonic(), (), {"outcome": "ineligible"}
        started = time.monotonic()
        kwargs = {"images": images} if images is not None else {}
        try:
            result = self.models.rerank(
                query, documents, timeout_seconds=_remaining(deadline), **kwargs
            )
            usage = result.usage.model_dump(mode="json")
            if (
                images is not None
                and (not result.usage.input_tokens or not result.usage.image_tokens)
            ) or len(result.scores) != len(documents):
                raise ModelOutputError(
                    "incomplete page-companion scores or usage", usage=result.usage
                )
        except (TimeoutError, RuntimeError, ValueError, httpx.HTTPError) as error:
            usage = error.usage if isinstance(error, ModelOutputError) else None
            meter = usage.model_dump(mode="json") if usage is not None else {}
            completed = time.monotonic()
            return (
                completed,
                (),
                {
                    **meter,
                    "outcome": "unavailable",
                    "error": type(error).__name__,
                    "model_ms": (completed - started) * 1000,
                },
            )
        completed = time.monotonic()
        return (
            completed,
            result.scores,
            {
                **usage,
                "outcome": "available",
                "model_ms": (completed - started) * 1000,
            },
        )

    def _score_markdown_companion(self, query, pages, deadline, trace_id):
        docs = markdown_companion_documents(query, pages)
        result = self._score_page_companion(query, docs, deadline)
        _, _, meter = result
        logging.getLogger(__name__).info(
            "oam.page_companion trace_id=%s format=markdown outcome=%s "
            "model_ms=%s input_tokens=%s total_tokens=%s",
            trace_id,
            meter["outcome"],
            meter.get("model_ms"),
            meter.get("input_tokens"),
            meter.get("total_tokens"),
        )
        return result

    def _render_pdf_page_images(self, query, pages, dense, load_original, deadline):
        selected = pdf_companion_image_ids(query, pages, dense)
        if not selected:
            return tuple(None for _ in pages), 0
        by_id = {page["unit_id"]: page for page in pages}
        grouped = defaultdict(dict)
        for node in selected:
            info = by_id[node]
            grouped[info["source_id"], info["source_version"]][info["page"]] = node
        images = {}
        for identity, nodes in grouped.items():
            original = load_original(*identity)
            if original is None:
                raise RuntimeError("PDF original is unavailable for image reranking")
            rendered = render_rerank_pages(
                original,
                tuple(nodes),
                self.config.resource,
                timeout_seconds=_remaining(deadline),
            )
            for physical_page, node in nodes.items():
                images[node] = "data:image/jpeg;base64," + b64encode(
                    rendered[physical_page]
                ).decode("ascii")
        return tuple(images.get(page["unit_id"]) for page in pages), len(images)

    def _score_pdf_companion(self, query, pages, dense, load_original, deadline):
        try:
            aligned_images, image_count = None, 0
            if self.config.resource.page_reranker_mode == "text_image":
                aligned_images, image_count = self._render_pdf_page_images(
                    query, pages, dense, load_original, deadline
                )
                if not image_count:
                    return (), {"outcome": "ineligible"}
            documents = tuple(page["text"] for page in pages)
            completed, scores, meter = self._score_page_companion(
                query, documents, deadline, images=aligned_images
            )
        except (PermissionError, TimeoutError, RuntimeError, ValueError, psycopg.Error) as error:
            return (), {"outcome": "unavailable", "error": type(error).__name__}
        meter = {**meter, "images": image_count}
        if completed > deadline:
            return (), {**meter, "outcome": "late"}
        return scores, meter

    def _prefetch_document_rank(
        self, authority, request, deadline, generation, text_future, timing
    ):
        started = time.monotonic()
        rank_started = None
        try:
            with self._repository(
                authority, request, deadline, checkout_timeout=RESOURCE_PREFETCH_CHECKOUT_SECONDS
            ) as repository:
                if not repository.resource_only_plain_text(generation) or text_future.done():
                    return None
                if has_literal_anchor(request.query):
                    witness_started = time.monotonic()
                    try:
                        matched = repository.resource_first_passage_anchor(
                            request.query, generation
                        )
                    finally:
                        timing["resource_first_passage_anchor"] = (
                            time.monotonic() - witness_started
                        ) * 1000
                    if not matched or text_future.done():
                        return None
                rank_started = time.monotonic()
                return repository.resource_document_rank(request.query, generation, 3)
        except (PermissionError, TimeoutError, psycopg.errors.QueryCanceled):
            raise
        except (RuntimeError, ValueError, psycopg.Error) as error:
            # A missed checkout/preflight leaves the ordinary path intact. Only a consumer
            # of a failed rank should apply the existing guidance stage's failure policy.
            return error if rank_started is not None else None
        finally:
            finished = time.monotonic()
            preflight_end = finished if rank_started is None else rank_started
            timing["resource_rank_preflight"] = (preflight_end - started) * 1000
            if rank_started is not None:
                timing["resource_document_rank"] = (finished - rank_started) * 1000

    def _prefetch_neighbor_ids(self, authority, request, deadline, generation, unit_ids):
        started = time.monotonic()
        try:
            with self._repository(
                authority, request, deadline, checkout_timeout=RESOURCE_PREFETCH_CHECKOUT_SECONDS
            ) as repository:
                neighbors = repository.resource_neighbors(unit_ids, generation)
        except (PermissionError, TimeoutError, psycopg.errors.QueryCanceled):
            raise
        except (RuntimeError, ValueError, psycopg.Error):
            neighbors = None  # Optional read unavailable. The consumer uses its normal lookup.
        return neighbors, (time.monotonic() - started) * 1000

    def _query_prefix(self, request: SearchRequest) -> str:
        if request.query_prefix is not None:
            return request.query_prefix
        return getattr(self.models, "embedding_query_prefix", query_prefix(self.config))

    def search(
        self,
        authority: AuthorizedUser,
        request: SearchRequest,
        *,
        deadline_at: datetime | None = None,
    ) -> dict:
        started = time.monotonic()
        try:
            with ExitStack() as sql_phase:
                result = self._search(
                    authority, request, deadline_at=deadline_at, sql_phase=sql_phase
                )
        except psycopg.errors.QueryCanceled as error:
            raise TimeoutError("recall SQL deadline exceeded") from error
        diagnostics = result["diagnostics"]
        budget = diagnostics["context_budget"]
        if ordered := diagnostics.get("resource_order"):
            logging.getLogger(__name__).info(
                "oam.recall trace_id=%s mode=%s order_by=%s outcome=%s dated=%d undated=%d "
                "originals=%d context_tokens=%d/%d duration_ms=%.1f",
                result["trace_id"],
                diagnostics["recall_level"],
                ordered["order_by"],
                ordered["status"],
                ordered["dated"],
                ordered["undated"],
                len(result["items"]),
                result["context_tokens"],
                budget["limit"],
                (time.monotonic() - started) * 1000,
            )
            return result
        local = diagnostics["local_context"]
        logging.getLogger(__name__).info(
            "oam.recall trace_id=%s mode=%s graph=%s causal_graph=%s arms=%s outcome=%s "
            "admission=%s query_prefix=%s include_chunks=%s "
            "lexical_ranking=%s entity_boost=%s entity_matches=%d "
            "partial_match_gate=%s gate_status=%s filtered_roots=%d "
            "reply_seed_limit=%d recovery_sources=%d recovered_user_originals=%d "
            "selected_recovered_user_originals=%d "
            "adjacent_user_context=%s adjacent_user_context_max_chars=%d window_originals=%d "
            "facts=%d originals=%d temporal_nodes=%d context_tokens=%d/%d "
            "omissions=%d oversized_single_fact=%s duration_ms=%.1f",
            result["trace_id"],
            diagnostics["recall_level"],
            diagnostics["graph"],
            diagnostics["causal_graph"],
            ",".join(diagnostics["executed_arms"]),
            "partial" if diagnostics["partial"] else "ok",
            "rerank" if "rerank" in diagnostics["executed_stages"] else "relevance_order",
            bool(self._query_prefix(request)),
            budget["include_chunks"],
            diagnostics["lexical_ranking"],
            local["query_entity_boost"],
            local["query_entity_matches"],
            local["partial_match_gate"],
            local["gate_status"],
            local["filtered_roots"],
            local["reply_seed_limit"],
            local["recovery_sources"],
            local["recovered_user_originals"],
            local["selected_recovered_user_originals"],
            local["adjacent_user_context"],
            local["adjacent_user_context_max_chars"],
            local["window_originals"],
            budget["learned_count"],
            budget["original_count"],
            diagnostics["search_config"]["temporal_nodes"],
            result["context_tokens"],
            budget["limit"],
            len(budget["omitted_ids"]),
            budget["oversized_single_fact"],
            (time.monotonic() - started) * 1000,
        )
        return result

    def _ordered_resources(
        self, authority, request: RecallRequest, tier, deadline, trace_id, started
    ):
        order = request.order_by
        limit = request.context_limit(self.config)
        labels = request.resource_labels or []
        with self._repository(authority, request, deadline) as repo:
            state = repo.user_state(resource_labels=labels)
            if state["parse_partial"] and not request.allow_partial:
                raise RecallUnavailable(
                    "Resource parse is incomplete; set allow_partial to read it"
                )
            generation = state["index_generation_id"] or self.generation_id
            rows, dated, undated = repo.resources_by_update(generation, labels, tier.max_results)
            fetched = time.monotonic()
            # Only a prefix is valid. Skipping a large first item would misidentify the latest.
            items: list[dict] = []
            context, tokens = "", 0
            for row in rows:
                _remaining(deadline)
                candidate = render_context([*items, row])
                size = context_token_count(candidate)
                if size > limit:
                    break
                items.append(row)
                context, tokens = candidate, size
            ids = [r["unit_id"] for r in rows]
            selected, omitted = ids[: len(items)], ids[len(items) :]
            budget = {
                "limit": limit,
                "used": tokens,
                "include_chunks": True,
                "original_count": len(items),
                "learned_count": 0,
                "oversized_single_fact": False,
                "overrun_tokens": 0,
                "omitted_ids": omitted,
                "source_omitted_ids": [],
                "omission_reasons": dict.fromkeys(omitted, "context_or_result_limit"),
            }
            diagnostics = {
                "recall_level": request.recall_level.value,
                "search_config": tier.model_dump(mode="json"),
                "resource_order": {
                    "order_by": order,
                    "dated": dated,
                    "undated": undated,
                    "status": "ok" if items else "budget" if dated else "empty",
                    "omitted": dated - len(items),
                },
                "generation_id": generation,
                "executed_arms": [order],
                "executed_stages": [order, "context_packing"],
                "degraded": [],
                "readiness": state["readiness"],
                "partial": state["parse_partial"] or state["readiness"] != "ready",
                "generative_calls": 0,
                "usage": {},
                "context_budget": budget,
                "timing_ms": {
                    order: (fetched - started) * 1000,
                    "context_packing": (time.monotonic() - fetched) * 1000,
                    "total": (time.monotonic() - started) * 1000,
                },
            }
            result = {
                "items": items,
                "context": context,
                "context_tokens": tokens,
                "tokenizer": CONTEXT_TOKENIZER,
                "diagnostics": diagnostics,
            }
            decisions = {
                "query_hash": hashlib.sha256(request.query.encode()).hexdigest(),
                "options": request.model_dump(mode="json", exclude={"query"}),
                "generation_id": generation,
                "arms": {order: ids},
                "fusion": [],
                "result_ids": selected,
                "diagnostics": diagnostics,
                "packing": {
                    "context_budget": budget,
                    "selected_ids": selected,
                    "budget_omissions": omitted,
                    "hydration_omissions": [],
                },
            }
            _remaining(deadline)
            if not repo.record_trace(trace_id, state["policy_epoch"], decisions, result):
                raise RecallUnavailable("source policy changed before trace publication")
        return {**result, "trace_id": trace_id}

    def _search(self, authority, request, *, deadline_at, sql_phase: ExitStack) -> dict:
        request = request.resolve_defaults(self.config)
        request.validate_limits(self.config)
        if estimated_tokens(estimate_units(request.query)) > self.config.search.max_query_tokens:
            raise ValueError("query exceeds configured token limit")
        prefix = self._query_prefix(request)
        started = time.monotonic()
        trace_id = f"trace_{uuid4().hex}"
        mode = request.recall_level.value
        rank_pages = isinstance(request, RecallRequest) and request.include.ranked_pages
        tier = request.search_tier(self.config)
        settings = request.search_settings(self.config)
        graph = tier.entity_semantic_graph
        voting_graph = graph in ("light", "full")
        causal_graph = settings.causal_graph
        deadline = started + getattr(self.config.recall, f"{mode}_deadline_seconds")
        if deadline_at is not None:
            if deadline_at.utcoffset() is None:
                raise ValueError("caller deadline must include an explicit offset")
            deadline = min(deadline, started + (deadline_at - datetime.now(UTC)).total_seconds())
        if isinstance(request, RecallRequest) and request.order_by == "source_updated_at_desc":
            return self._ordered_resources(authority, request, tier, deadline, trace_id, started)
        executed, degraded, timing = [], [], {}
        usage, paths, arms = {}, {}, {}
        passage_seed = None
        temporal_stop = None
        time_started = time.monotonic()
        if request.time_window is not None:
            time_status = "explicit"
            time_expression = None
        else:
            parsed = infer_query_time(
                request.query,
                request.reference_time or datetime.now(UTC),
                request.reference_timezone or "UTC",
            )
            time_status = parsed.status
            time_expression = parsed.expression
            if parsed.window is not None:
                request = request.model_copy(
                    update={"time_basis": TimeBasis.EVENT, "time_window": parsed.window}
                )
        timing["query_time"] = (time.monotonic() - time_started) * 1000
        _remaining(deadline)
        shared_repository = None
        sql_phase_ready = False

        def read(method, *args, **kwargs):
            nonlocal shared_repository
            if (
                sql_phase_ready
                and mode == "fast"
                and not request.allow_partial
                and request.time_window is None
            ):
                if shared_repository is None:
                    shared_repository = sql_phase.enter_context(
                        self._repository(authority, request, deadline)
                    )
                return getattr(shared_repository, method)(*args, **kwargs)
            with self._repository(authority, request, deadline) as repository:
                return getattr(repository, method)(*args, **kwargs)

        def stage(name, call):
            began = time.monotonic()
            try:
                value = call()
            except (PermissionError, TimeoutError, psycopg.errors.QueryCanceled):
                raise
            except (RuntimeError, ValueError, httpx.HTTPError, psycopg.Error) as exc:
                if name == "graph":
                    logging.getLogger(__name__).warning(
                        "oam.recall.graph trace_id=%s mode=%s graph=%s outcome=%s reason=%s",
                        trace_id,
                        mode,
                        graph,
                        "partial" if request.allow_partial else "failed",
                        type(exc).__name__,
                    )
                oversized_query = name == "embedding" and isinstance(exc, EmbeddingInputLimitError)
                if not oversized_query and not request.allow_partial:
                    raise RecallUnavailable(f"{name} stage failed") from exc
                degraded.append(name)
                return None
            finally:
                timing[name] = (time.monotonic() - began) * 1000
            executed.append(name)
            return value

        def l2_read(method, *args):
            began = time.monotonic()
            try:
                value = read(method, *args)
                if "l2_source_expansion" not in executed:
                    executed.append("l2_source_expansion")
                return value
            except (PermissionError, TimeoutError, psycopg.errors.QueryCanceled):
                raise
            except (RuntimeError, ValueError, httpx.HTTPError, psycopg.Error) as error:
                raise RecallUnavailable("l2_source expansion failed") from error
            finally:
                timing["l2_source_expansion"] = (
                    timing.get("l2_source_expansion", 0) + (time.monotonic() - began) * 1000
                )

        initial_index_state = read("user_state")
        generation_id = initial_index_state["index_generation_id"] or self.generation_id
        if initial_index_state["parse_partial"] and not request.allow_partial:
            raise RecallUnavailable("PDF parse is incomplete; set allow_partial to read it")

        resource_page_search = (
            self.config.resource_page_embeddings_enabled
            and (request.include.chunks or rank_pages)
            and (
                generation_id.endswith(RESOURCE_PAGE_EMBEDDING_GENERATION_SUFFIX)
                or self.config.resource.pdf_layout_text_grouping
            )
        )
        resource_guidance = (
            mode == "normal"
            and self.config.models.reranker is not None
            and settings.resource_document_guidance
            and (request.include.chunks or rank_pages)
            and request.time_window is None
        )
        prefetched_rank = None
        parallel_page_lexical = (
            resource_page_search and not resource_guidance and self.pool is not None
        )
        page_lexical_ms = None
        page_dense_future = None

        def read_page_lexical():
            nonlocal page_lexical_ms
            began = time.monotonic()
            try:
                return read(
                    "resource_page_lexical", request.query, generation_id, tier.channel_candidates
                )
            finally:
                page_lexical_ms = (time.monotonic() - began) * 1000

        def text_arms():
            return (
                stage("fts", lambda: read("lexical", request.query, tier.channel_candidates)) or [],
                stage("anchors", lambda: read("anchors", request.query, tier.channel_candidates))
                or [],
                stage("resource_page_lexical", read_page_lexical)
                if resource_page_search and not parallel_page_lexical
                else None,
            )

        def prefetch_page_groups(vector):
            began = time.monotonic()
            try:
                with self._repository(
                    authority,
                    request,
                    deadline,
                    checkout_timeout=RESOURCE_PREFETCH_CHECKOUT_SECONDS,
                ) as repository:
                    result = repository.resource_page_dense_groups(
                        vector, generation_id, tier.channel_candidates
                    )
            except PoolTimeout:
                result = None
            return result, (time.monotonic() - began) * 1000

        # The page read uses its own checkout and is joined before shared SQL reads begin.
        embedding_query = prefix + request.query
        with ThreadPoolExecutor(
            max_workers=2 if parallel_page_lexical else 1, thread_name_prefix="oam-recall-text"
        ) as executor:
            text_future = executor.submit(text_arms)
            page_future = executor.submit(read_page_lexical) if parallel_page_lexical else None
            embedding = stage(
                "embedding",
                lambda: self.models.embed(
                    (embedding_query,),
                    timeout_seconds=_remaining(deadline),
                    preserve_input=True,
                ),
            )
            vector = embedding.vectors[0] if embedding is not None else None
            if (
                vector is not None
                and mode == "normal"
                and parallel_page_lexical
                and initial_index_state["readiness"] == "ready"
                and not initial_index_state["parse_partial"]
                and initial_index_state.get("accepted_seq") is not None
            ):
                page_executor = sql_phase.enter_context(
                    ThreadPoolExecutor(max_workers=1, thread_name_prefix="oam-recall-page-vector")
                )
                page_dense_future = page_executor.submit(prefetch_page_groups, vector)
                sql_phase.callback(page_dense_future.cancel)
            if (
                resource_guidance
                and embedding is not None
                and self.pool is not None
                and not text_future.done()
            ):
                prefetched_rank = self._prefetch_document_rank(
                    authority, request, deadline, generation_id, text_future, timing
                )
            lexical, anchors, page_lexical = text_future.result(timeout=_remaining(deadline))
            if page_future is not None:
                page_lexical = stage(
                    "resource_page_lexical",
                    lambda: page_future.result(timeout=_remaining(deadline)),
                )
                if page_lexical_ms is not None:
                    timing["resource_page_lexical"] = page_lexical_ms
        sql_phase_ready = True
        arms["lexical"] = tuple(
            dict.fromkeys(
                (*[row["unit_id"] for row in anchors], *[row["unit_id"] for row in lexical])
            )
        )[: tier.channel_candidates]
        if page_lexical:
            arms["resource_page_lexical"] = tuple(page_lexical)
        strict_lexical_ids = {row["unit_id"] for row in anchors} | {
            row["unit_id"] for row in lexical if row.get("strict_match")
        }
        query_entity_ids = {row["unit_id"] for row in lexical if row.get("entity_match")}
        personal_hits: set[str] = set()
        dense_pool = []
        if embedding is not None:
            usage["embedding"] = embedding.usage.model_dump(mode="json")
            pool_limit = (
                tier.channel_candidates
                if not voting_graph and not causal_graph
                else max(tier.channel_candidates, self.config.search.graph_seed_max)
            )
            dense_pool = stage("dense", lambda: read("dense", vector, pool_limit)) or []
            arms["dense"] = tuple(row["unit_id"] for row in dense_pool[: tier.channel_candidates])
        if vector is not None:
            if resource_page_search:
                page_leaders = tuple(dict.fromkeys((*(page_lexical or ()), *arms["lexical"])))

                def load_page_leaders():
                    if page_dense_future is not None:
                        prefetched, elapsed = page_dense_future.result(timeout=_remaining(deadline))
                        timing["resource_page_dense_prefetch"] = elapsed
                        if prefetched is not None:
                            revision, groups = prefetched
                            if revision is not None and read("resource_page_revision") == revision:
                                priorities = {unit_id: i for i, unit_id in enumerate(page_leaders)}
                                return [
                                    min(
                                        group,
                                        key=lambda unit_id: priorities.get(
                                            unit_id, len(priorities)
                                        ),
                                    )
                                    for group in groups
                                ]
                    return read(
                        "resource_page_dense",
                        vector,
                        generation_id,
                        tier.channel_candidates,
                        lexical_ids=page_leaders,
                    )

                pages = stage("resource_page_dense", load_page_leaders)
                if pages:
                    arms["resource_page_dense"] = tuple(pages)
            if request.include.chunks and tier.personal_evidence_candidates:
                personal = stage(
                    "personal_evidence",
                    lambda: read(
                        "personal_evidence",
                        vector,
                        min(tier.personal_evidence_candidates, tier.channel_candidates),
                    ),
                )
                if personal:
                    # Keep independent evidence even when fusion already has the passage.
                    personal_hits = {row["unit_id"] for row in personal}
                    dense_ids = set(arms["dense"])
                    novel = tuple(
                        row["unit_id"] for row in personal if row["unit_id"] not in dense_ids
                    )
                    if novel:
                        arms["personal_evidence"] = novel
            seeds = tuple(
                row["unit_id"]
                for row in dense_pool
                if row["kind"] == "fact"
                and row["score"] >= self.config.search.graph_seed_min_similarity
            )[: self.config.search.graph_seed_max]
            graph_enabled = (voting_graph or causal_graph) and (seeds or mode != "fast")
            time_window = request.time_window
            direct_arms = arms["dense"], arms["lexical"]

            def temporal(cancelled: Event | None = None):
                assert time_window is not None
                window = TimeRange(time_window.start, time_window.end)
                node_limit = tier.temporal_nodes

                def check_cancelled():
                    if cancelled is not None and cancelled.is_set():
                        raise CancelledError

                check_cancelled()
                with self._repository(authority, request, deadline) as repository:
                    direct_ids = tuple(
                        item.node_id
                        for item in reciprocal_rank_fusion(
                            direct_arms, rrf_k=self.config.search.rrf_k
                        )
                    )
                    check_cancelled()
                    matched = repository.temporal_matches(direct_ids)
                    check_cancelled()
                    temporal_nodes = {
                        node.node_id: node for node in repository.temporal_nodes(seeds, vector)
                    }
                    check_cancelled()
                    for node in repository.temporal_candidates(vector, tier.channel_candidates):
                        temporal_nodes.setdefault(node.node_id, node)
                    check_cancelled()
                    selected = select_temporal_seeds(
                        tuple(temporal_nodes.values()),
                        window=window,
                        seed_limit=min(self.config.search.temporal_seed_max, node_limit),
                        bucket_count=self.config.search.temporal_coverage_buckets,
                    )
                    recovered_seeds = tuple(
                        node.node_id for node in selected if node.node_id not in matched
                    )

                    def temporal_neighbors(nodes, limit):
                        check_cancelled()
                        return repository.temporal_neighbors_batch(nodes, vector, limit)

                    expansion = temporal_spread(
                        selected,
                        temporal_neighbors,
                        window=window,
                        node_limit=node_limit,
                        neighbor_limit=self.config.search.temporal_neighbors,
                        deadline_reached=lambda: time.monotonic() >= deadline,
                    )
                    return tuple(dict.fromkeys((*matched, *recovered_seeds))), expansion

            temporal_elapsed = None

            def timed_temporal(cancelled: Event):
                nonlocal temporal_elapsed
                began = time.monotonic()
                try:
                    return temporal(cancelled)
                finally:
                    temporal_elapsed = (time.monotonic() - began) * 1000

            with ExitStack() as expansion_reads:
                temporal_future = None
                if (
                    graph_enabled
                    and seeds
                    and time_window is not None
                    and mode == "normal"
                    and getattr(self.pool, "max_size", 1) > 2
                ):
                    # Leave room for another borrower while both reads own a connection.
                    executor = expansion_reads.enter_context(
                        ThreadPoolExecutor(max_workers=1, thread_name_prefix="oam-recall-temporal")
                    )
                    cancelled = Event()
                    temporal_future = executor.submit(timed_temporal, cancelled)
                    expansion_reads.callback(temporal_future.cancel)
                    expansion_reads.callback(cancelled.set)
                graph_seeds = seeds

                def expand_graph():
                    nonlocal graph_seeds, passage_seed
                    # A passage can support a second topic or status absent from
                    # the dense fact pool. Keep temporal and causal roots intact.
                    search = self.config.search
                    if (
                        graph == "full"
                        and not causal_graph
                        and seeds
                        and search.graph_seed_max > 1
                        and dense_pool[0]["kind"] == "passage"
                    ):
                        extra = read(
                            "supported_fact_ids", (dense_pool[0]["unit_id"],), vector, 1, seeds
                        )
                        if extra and extra[0]["score"] >= search.graph_seed_min_similarity:
                            graph_seeds = (*seeds[: search.graph_seed_max - 1], extra[0]["unit_id"])
                            passage_seed = dense_pool[0]["unit_id"], extra[0]["unit_id"]
                    if mode == "fast" and graph != "full":
                        return read(
                            "fast_graph",
                            graph_seeds,
                            vector,
                            include_entities=voting_graph,
                            include_causal=causal_graph,
                        )
                    return read(
                        "ordinary",
                        graph_seeds,
                        vector,
                        include_semantic=graph == "full",
                        include_entities=voting_graph,
                        include_causal=causal_graph,
                    )

                if graph_enabled:
                    expansion = stage("graph", expand_graph)
                    if expansion is not None:
                        ranks, evidence = expansion
                        arms["graph"] = ranks
                        for node_id, node_paths in evidence.items():
                            paths.setdefault(node_id, []).extend(node_paths)
                if time_window is not None:
                    if temporal_future is None:
                        temporal_result = stage("temporal", temporal)
                    else:
                        temporal_result = stage(
                            "temporal", lambda: temporal_future.result(timeout=_remaining(deadline))
                        )
                        if temporal_elapsed is not None:
                            timing["temporal"] = temporal_elapsed
                else:
                    temporal_result = None
            if temporal_result is not None:
                matched, expansion = temporal_result
                temporal_stop = expansion.stop_reason
                if expansion.stop_reason == "deadline":
                    if not request.allow_partial:
                        raise RecallUnavailable("temporal stage ended at deadline")
                    degraded.append("temporal_deadline")
                arms["temporal"] = tuple(
                    dict.fromkeys((*matched, *(hit.node_id for hit in expansion.discoveries)))
                )
                for node_id in matched:
                    paths.setdefault(node_id, []).append(
                        {"arm": "temporal", "relation": "time_match", "nodes": [node_id]}
                    )
                for hit in expansion.discoveries:
                    paths.setdefault(hit.node_id, []).append(
                        {
                            "arm": "temporal",
                            "nodes": list(hit.path),
                            "edge_ids": list(hit.path_edge_ids),
                            "score": hit.score,
                        }
                    )

        def validate_paths():
            nonlocal paths
            if not paths:
                return
            current = read("valid_paths", paths, vector)
            changed = {
                path["arm"]
                for node_id, group in paths.items()
                for path in group
                if not any(
                    {key: value for key, value in path.items() if key != "alias_witnesses"}
                    == {key: value for key, value in checked.items() if key != "alias_witnesses"}
                    for checked in current[node_id]
                )
            }
            if changed:
                if not request.allow_partial:
                    raise RecallUnavailable("graph support changed during recall")
                for name in changed:
                    arms[name] = tuple(
                        node_id
                        for node_id in arms.get(name, ())
                        if any(path["arm"] == name for path in current.get(node_id, ()))
                    )
                    degraded.append(f"{name}_revalidation")
            paths = current
            if "graph" in changed:
                rescore_graph_paths()

        def rescore_graph_paths():
            groups = {
                node: [path for path in paths.get(node, ()) if path["arm"] == "graph"]
                for node in arms.get("graph", ())
            }
            activation = ordinary_graph_activation(
                graph_seeds,
                entity_matches={
                    node: {path["entity"] for path in group if path["relation"] == "entity"}
                    for node, group in groups.items()
                },
                semantic_edges=tuple(
                    GraphEdge(path["nodes"][0], node, path["score"])
                    for node, group in groups.items()
                    for path in group
                    if path["relation"] == "semantic"
                ),
                causal_edges=(),
            )
            scores = {candidate.node_id: candidate.score for candidate in activation}
            for node, group in groups.items():
                scores[node] = scores.get(node, 0) + max(
                    (path["score"] for path in group if path["relation"] == "caused_by"),
                    default=0,
                )
            arms["graph"] = tuple(sorted(scores, key=lambda node: (-scores[node], node)))

        lexical_offsets = {}
        if arms.get("dense"):
            protected = strict_lexical_ids | query_entity_ids | set(arms["dense"])
            resource_ids = {
                row["unit_id"] for row in lexical if row.get("kind") == "resource_passage"
            }
            weak_ids = tuple(
                node for node in arms["lexical"] if node in resource_ids and node not in protected
            )
            if weak_ids:
                lexical_offsets = (
                    stage(
                        "lexical_relevance",
                        lambda: read("partial_lexical_rank_offsets", request.query, weak_ids),
                    )
                    or {}
                )

        def arm_weights():
            if mode == "fast":
                return (1.0,) * len(arms)
            weights = self.config.search.normal_arm_weights
            resource_weights = {
                "personal_evidence": "dense",
                "resource_page_dense": "dense",
                "resource_page_lexical": "lexical",
            }
            return tuple(getattr(weights, resource_weights.get(name, name)) for name in arms)

        def arm_rank_offsets():
            if not lexical_offsets:
                return ({},) * len(arms)
            other_evidence = {
                node for name, nodes in arms.items() if name != "lexical" for node in nodes
            }
            lexical_ranks = {
                node: offset
                for node, offset in lexical_offsets.items()
                if node not in other_evidence
            }
            return tuple(lexical_ranks if name == "lexical" else {} for name in arms)

        def fused_ids():
            return tuple(
                item.node_id
                for item in reciprocal_rank_fusion(
                    tuple(arms.values()),
                    rrf_k=self.config.search.rrf_k,
                    weights=arm_weights(),
                    rank_offsets=arm_rank_offsets(),
                )[: tier.fused_candidates]
            )

        rerank_scores = None
        resource_page_order = ()
        resource_primary_order = ()
        markdown_companion = {}
        pdf_companion_job = None
        pdf_visual_gate = self.config.resource.pdf_visual_rerank_gate
        markdown_pages = []
        markdown_terms = ()
        prefetched_markdown_stats = None
        resource_pdf_pages = []
        resource_pdf_evidence = {}
        resource_rerank_ids = None
        neighbor_future = None
        page_ids = set(arms.get("resource_page_dense", ())) | set(
            arms.get("resource_page_lexical", ())
        )
        resource_page_ranking = (
            mode == "normal"
            and isinstance(tier, NormalSearchTier)
            and resource_page_search
            and bool(page_ids)
        )
        page_decision_enabled = (
            resource_page_ranking
            and self.config.resource.page_decision_enabled
            and self.config.models.binding_for("decision") is not None
            and self.models.decision_configured
        )
        reranker = self.config.models.reranker
        page_companion_enabled = (
            resource_page_ranking
            and self.config.resource.page_reranker_enabled
            and reranker is not None
        )
        page_reranker_primary = page_companion_enabled and not page_decision_enabled
        pdf_image_companion_enabled = (
            page_companion_enabled
            and reranker is not None
            and reranker.protocol == "dashscope_rerank"
            and self.config.resource.page_reranker_mode == "text_image"
        )

        def start_pdf_companion(pdf_pages):
            pdf_companion_started = time.monotonic()
            pdf_companion_deadline = min(
                deadline - PDF_COMPANION_RETURN_RESERVE_SECONDS,
                pdf_companion_started + PDF_COMPANION_SECONDS,
            )
            pdf_companion_pages = tuple(dict(page) for page in pdf_pages)
            pdf_companion_dense = tuple(arms.get("resource_page_dense", ()))

            def load_original(source_id, source_version):
                with self._repository(authority, request, pdf_companion_deadline) as repository:
                    return repository.resource_pdf_original(source_id, source_version)

            def score_pdf_companion():
                scores, meter = self._score_pdf_companion(
                    request.query,
                    pdf_companion_pages,
                    pdf_companion_dense,
                    load_original,
                    pdf_companion_deadline,
                )
                elapsed_ms = (time.monotonic() - pdf_companion_started) * 1000
                logging.getLogger(__name__).info(
                    "oam.page_companion trace_id=%s format=pdf outcome=%s "
                    "elapsed_ms=%.1f input_tokens=%s image_tokens=%s",
                    trace_id,
                    meter["outcome"],
                    elapsed_ms,
                    meter.get("input_tokens"),
                    meter.get("image_tokens"),
                )
                return scores, meter, elapsed_ms

            outcome = "late"
            if pdf_companion_deadline > pdf_companion_started:
                pdf_companion_work = self.pdf_companions.submit(score_pdf_companion)
                outcome = "busy"
            else:
                pdf_companion_work = None
            if pdf_companion_work is None:
                usage["resource_pdf_companion"] = {"outcome": outcome, "applied": False}
                return None
            return pdf_companion_work, pdf_companion_started, pdf_companion_deadline

        def wait_pdf_companion(job):
            if job is None:
                return ()
            pdf_companion_work, pdf_companion_started, pdf_companion_deadline = job
            try:
                pdf_companion_scores, meter, elapsed_ms = pdf_companion_work.result(
                    timeout=max(0.0, pdf_companion_deadline - time.monotonic())
                )
            except TimeoutError:
                pdf_companion_work.cancel()
                pdf_companion_scores = ()
                meter = {"outcome": "late"}
                elapsed_ms = (time.monotonic() - pdf_companion_started) * 1000
            usage["resource_pdf_companion"] = {**meter, "applied": False}
            timing["resource_pdf_companion"] = elapsed_ms
            return pdf_companion_scores

        def final_order():
            identifiers = resource_rerank_ids if resource_rerank_ids is not None else fused_ids()
            if rerank_scores is not None:
                identifiers = tuple(
                    sorted(
                        (node for node in identifiers if node in rerank_scores),
                        key=lambda node: (-rerank_scores[node], node),
                    )
                )
            if resource_page_order:
                included = set(identifiers)
                ranked = tuple(node for node in resource_page_order if node in included)
                slots = set(ranked)
                ordered = iter(ranked)
                identifiers = tuple(
                    next(ordered) if node in slots else node for node in identifiers
                )
            return identifiers

        def read_resource(method, *args):
            if method == "resource_document_rank" and prefetched_rank is not None:
                if isinstance(prefetched_rank, Exception):
                    raise prefetched_rank
                return prefetched_rank
            began = time.monotonic()
            try:
                return read(method, *args)
            finally:
                name = "resource_slate_hydration" if method == "hydrate" else method
                timing[name] = timing.get(name, 0) + (time.monotonic() - began) * 1000

        if (
            isinstance(tier, NormalSearchTier)
            and reranker is not None
            and not resource_page_ranking
        ):
            validate_paths()
            global_ids = fused_ids()
            rows = read("hydrate", global_ids)[: tier.rerank_candidates]
            if rows:
                guided = None
                if resource_guidance and all(_plain_text_resource(row) for row in rows):
                    guided = stage(
                        "resource_document_guidance",
                        lambda: _resource_rerank_slate(
                            read_resource,
                            request.query,
                            generation_id,
                            arms,
                            global_ids,
                            tier.rerank_candidates or len(rows),
                        ),
                    )
                if guided is None:
                    documents = tuple(row["text"] for row in rows)
                else:
                    rows, documents = guided
                slate_ids = tuple(row["unit_id"] for row in rows)
                if (
                    guided is not None
                    and self.pool is not None
                    and initial_index_state["readiness"] == "ready"
                    and not initial_index_state["parse_partial"]
                    and initial_index_state.get("accepted_seq") is not None
                ):
                    neighbor_executor = sql_phase.enter_context(
                        ThreadPoolExecutor(max_workers=1, thread_name_prefix="oam-recall-neighbors")
                    )
                    try:
                        neighbor_future = neighbor_executor.submit(
                            self._prefetch_neighbor_ids,
                            authority,
                            request,
                            deadline,
                            generation_id,
                            slate_ids,
                        )
                    except RuntimeError:
                        pass  # A worker could not start. The serial lookup remains available.
                    else:
                        # Cancel queued work before draining a running query under its SQL deadline.
                        sql_phase.callback(neighbor_future.cancel)
                scored = stage(
                    "rerank",
                    lambda: self.models.rerank(
                        request.query,
                        documents,
                        timeout_seconds=_remaining(deadline),
                    ),
                )
                if scored is not None:
                    rerank_scores = dict(zip(slate_ids, scored.scores, strict=True))
                    if guided is not None:
                        resource_rerank_ids = tuple(rerank_scores)
                    usage["rerank"] = scored.usage.model_dump(mode="json")
        if page_decision_enabled or page_reranker_primary:
            slate = tuple(node for node in final_order() if node in page_ids)[
                : tier.rerank_candidates
            ]
            if slate:
                pages = (
                    stage(
                        "resource_page_evidence",
                        lambda: read("resource_page_evidence", slate, generation_id, vector=vector),
                    )
                    or []
                )
                pages = [item for item in pages if item["text"] and item["text"].strip()]
                if pages:
                    meters = []
                    markdown_pages = [page for page in pages if page["kind"] == "text"]
                    pdf_pages = [page for page in pages if page["kind"] == "image"]
                    if len(markdown_pages) > PROTECTED_PDF_PAGES:
                        markdown_terms = tuple(sorted(coverage_terms(request.query)))

                    if (
                        page_companion_enabled
                        and page_decision_enabled
                        and self.pdf_companions is not None
                        and len(pdf_pages) > PROTECTED_PDF_PAGES
                        and not (pdf_visual_gate and pdf_image_companion_enabled)
                    ):
                        pdf_companion_job = start_pdf_companion(pdf_pages)

                    def prefetch_markdown_stats():
                        nonlocal prefetched_markdown_stats
                        began = time.monotonic()
                        try:
                            with self._repository(
                                authority,
                                request,
                                min(deadline, began + RESOURCE_TERM_PREFETCH_SECONDS),
                                checkout_timeout=RESOURCE_PREFETCH_CHECKOUT_SECONDS,
                            ) as repository:
                                stats = repository.resource_markdown_term_stats(
                                    markdown_terms, generation_id
                                )
                        except (
                            PermissionError,
                            TimeoutError,
                            RuntimeError,
                            ValueError,
                            psycopg.Error,
                        ):
                            return
                        prefetched_markdown_stats = stats
                        timing["resource_markdown_term_stats_prefetch"] = (
                            time.monotonic() - began
                        ) * 1000

                    use_prefetch = (
                        markdown_terms
                        and self.pool is not None
                        and initial_index_state["readiness"] == "ready"
                        and not initial_index_state["parse_partial"]
                        and initial_index_state.get("accepted_seq") is not None
                    )
                    optional = None
                    with ExitStack() as optional_work:
                        if page_companion_enabled and page_decision_enabled and markdown_pages:
                            companion_pages = markdown_pages[:MARKDOWN_COMPANION_CANDIDATES]
                            optional_deadline = min(
                                deadline, time.monotonic() + PAGE_COMPANION_SECONDS
                            )
                            executor = ThreadPoolExecutor(
                                max_workers=1, thread_name_prefix="oam-page-companion"
                            )
                            optional_work.callback(
                                executor.shutdown, wait=False, cancel_futures=True
                            )
                            optional = executor.submit(
                                self._score_markdown_companion,
                                request.query,
                                companion_pages,
                                optional_deadline,
                                trace_id,
                            )
                        if page_decision_enabled:
                            ranking = stage(
                                "resource_page_decision",
                                lambda: self._rank_resource_pages(
                                    request.query,
                                    pages,
                                    deadline,
                                    meters,
                                    while_pending=prefetch_markdown_stats if use_prefetch else None,
                                ),
                            )
                        else:
                            ranking = None
                        decision, primary_ready = ranking if ranking is not None else (None, None)
                        if optional is not None:
                            meter = {"outcome": "late"}
                            if optional.done():
                                completed, scores, meter = optional.result()
                                if primary_ready is None or completed > min(
                                    primary_ready, optional_deadline
                                ):
                                    meter["outcome"] = "late"
                                elif decision is not None and scores:
                                    markdown_companion = dict(
                                        zip(
                                            (page["unit_id"] for page in companion_pages),
                                            scores,
                                            strict=True,
                                        )
                                    )
                            usage["resource_page_companion"] = {**meter, "applied": False}
                    if meters:
                        usage["resource_page_decision"] = meters
                    if decision is not None:
                        primary = tuple(sorted(decision, key=lambda key: -decision[key]))
                        resource_primary_order = primary
                        resource_page_order = rank_pdf_tail(primary, pages)
                        resource_pdf_pages = pdf_pages
                        resource_pdf_evidence = {
                            (page["source_id"], page["source_version"], page["page"]): page
                            for page in resource_pdf_pages
                            if page.get("filename")
                        }
                    elif page_reranker_primary:
                        ranked_pages = pages[: tier.rerank_candidates]

                        def score_resource_pages():
                            began = time.monotonic()
                            try:
                                rerank_documents = tuple(page["text"] for page in ranked_pages)
                                rerank_images = None
                                image_count = 0
                                pdf_ranked_pages = tuple(
                                    page for page in ranked_pages if page["kind"] == "image"
                                )
                                if (
                                    reranker.protocol == "dashscope_rerank"
                                    and self.config.resource.page_reranker_mode == "text_image"
                                    and pdf_ranked_pages
                                ):
                                    pdf_images, image_count = self._render_pdf_page_images(
                                        request.query,
                                        pdf_ranked_pages,
                                        arms.get("resource_page_dense", ()),
                                        lambda source_id, source_version: read_resource(
                                            "resource_pdf_original", source_id, source_version
                                        ),
                                        deadline,
                                    )
                                    images_by_id = {
                                        page["unit_id"]: image
                                        for page, image in zip(
                                            pdf_ranked_pages, pdf_images, strict=True
                                        )
                                        if image is not None
                                    }
                                    rerank_images = tuple(
                                        images_by_id.get(page["unit_id"]) for page in ranked_pages
                                    )
                                scored = self.models.rerank(
                                    request.query,
                                    rerank_documents,
                                    timeout_seconds=_remaining(deadline),
                                    **({"images": rerank_images} if image_count else {}),
                                )
                                return scored, image_count
                            except ModelOutputError as error:
                                meter = error.usage
                                if error.usage is not None:
                                    usage["resource_page_reranker"] = error.usage.model_dump(
                                        mode="json"
                                    )
                                logging.getLogger(__name__).warning(
                                    "oam.page_reranker trace_id=%s outcome=invalid_response "
                                    "duration_ms=%.1f input_tokens=%s image_tokens=%s "
                                    "output_tokens=%s reasoning_tokens=%s total_tokens=%s",
                                    trace_id,
                                    (time.monotonic() - began) * 1000,
                                    meter.input_tokens if meter else None,
                                    meter.image_tokens if meter else None,
                                    meter.output_tokens if meter else None,
                                    meter.reasoning_tokens if meter else None,
                                    meter.total_tokens if meter else None,
                                )
                                raise

                        ranking = stage("resource_page_reranker", score_resource_pages)
                        if ranking is None:
                            usage["resource_page_reranker"] = {
                                **usage.get("resource_page_reranker", {}),
                                "outcome": "unavailable",
                                "fallback": "fused_resource_page_order",
                                "applied": False,
                            }
                        else:
                            scored, image_count = ranking
                            ranked_ids = tuple(
                                page["unit_id"]
                                for _, page in sorted(
                                    zip(scored.scores, ranked_pages, strict=True),
                                    key=lambda pair: -pair[0],
                                )
                            )
                            ranked_set = set(ranked_ids)
                            resource_page_order = (
                                *ranked_ids,
                                *(
                                    page["unit_id"]
                                    for page in pages
                                    if page["unit_id"] not in ranked_set
                                ),
                            )
                            usage["resource_page_reranker"] = {
                                **scored.usage.model_dump(mode="json"),
                                "model": reranker.model,
                                "role": "primary",
                                "images": image_count,
                                "applied": True,
                            }
        validate_paths()
        final_ids = final_order()
        related = (
            stage("related_user_fact", lambda: read("related_user_fact", final_ids))
            if vector is not None and final_ids and len(final_ids) < tier.fused_candidates
            else None
        )
        related_tail_id = None
        if related is not None and related["unit_id"] not in final_ids:
            related_tail_id = related["unit_id"]
            final_ids = (*final_ids, related_tail_id)
        index_state = read("user_state")
        if index_state["index_generation_id"] != initial_index_state["index_generation_id"]:
            raise RecallUnavailable("user generation changed during recall")
        if index_state["parse_partial"] and not request.allow_partial:
            raise RecallUnavailable("PDF parse became incomplete during recall")
        if neighbor_future is not None and (
            resource_rerank_ids is None
            or index_state["readiness"] != "ready"
            or index_state["parse_partial"]
            or index_state.get("accepted_seq") != initial_index_state["accepted_seq"]
            or index_state["policy_epoch"] != initial_index_state["policy_epoch"]
        ):
            neighbor_future.cancel()
            neighbor_future = None
        gate_active = settings.partial_match_gate == "user_fact_exchange" and "dense" in executed
        independent_ids = (
            set(arms.get("dense", ()))
            | set(arms.get("resource_page_dense", ()))
            | set(arms.get("graph", ()))
            | strict_lexical_ids
            | query_entity_ids
        )
        dense_fact_ids = (
            {
                row["unit_id"]
                for row in dense_pool[: tier.channel_candidates]
                if row["kind"] == "fact"
            }
            if gate_active
            else set()
        )
        hydration_ids = tuple(dict.fromkeys((*final_ids, *sorted(dense_fact_ids))))
        hydrated_rows = {row["unit_id"]: row for row in read("hydrate", hydration_ids)}
        dense_facts = [row for node, row in hydrated_rows.items() if node in dense_fact_ids]
        hydrated = [hydrated_rows[node] for node in final_ids if node in hydrated_rows]
        hydrated_passages = {row["unit_id"]: row for row in hydrated if row["kind"] == "passage"}
        context_limit = request.context_limit(self.config)
        ranking_limit = None if rank_pages else context_limit
        base_context_limit = (
            min(context_limit, RANKED_EVIDENCE_DEFAULT_TOKENS) if rank_pages else context_limit
        )
        chunks = request.include.chunks
        fact_source_bodies = settings.fact_source_bodies if chunks else "required"
        admission_source_bodies = (
            "required" if fact_source_bodies == "assistant_deduplicated" else fact_source_bodies
        )
        candidates = []
        for row in hydrated:
            item = {key: value for key, value in row.items() if key != "locator"}
            item["paths"] = paths.get(item["unit_id"], [])
            candidates.append(item)
        seed_limit = tier.source_seed_results
        ranked_candidates = [item for item in candidates if item["unit_id"] != related_tail_id]
        personal_only = set(arms.get("personal_evidence", ())) - set(arms.get("lexical", ()))
        discovery_seed_items = source_diverse_seed_order(
            [item for item in ranked_candidates if item["unit_id"] not in personal_only]
        )[:seed_limit]
        seed_items = [
            item for item in ranked_candidates if chunks or item["kind"] not in ORIGINAL_KINDS
        ][:seed_limit]
        source_seed_items = seed_items
        if related_tail_id is not None:
            related_item = next(
                (item for item in candidates if item["unit_id"] == related_tail_id), None
            )
            if related_item is not None:
                source_seed_items = [*source_seed_items, related_item][:seed_limit]
        source_ids = tuple(
            dict.fromkeys(
                citation["source_id"]
                for item in candidates
                if item["kind"] == "fact" and not has_exact_support(item)
                for citation in item["citations"]
                if isinstance(citation.get("source_id"), str)
            )
        )
        primary_direct_ids = frozenset(item["unit_id"] for item in seed_items).intersection(
            (*arms.get("dense", ()), *arms.get("lexical", ()))
        )
        primary_insights = [
            item
            for item in candidates
            if item["unit_id"] in primary_direct_ids and item["kind"] == "insight"
        ]
        l2_diagnostics, l2_supports, l2_fact_items = [], {}, {}
        if primary_insights:
            selected = l2_read(
                "insight_support_units",
                tuple(item["unit_id"] for item in primary_insights),
                vector,
                tier.max_results,
            )
            support_rows = {
                row["unit_id"]: row
                for row in l2_read(
                    "hydrate", tuple(dict.fromkeys(row["unit_id"] for row in selected))
                )
            }
            for insight in primary_insights:
                identity = insight["unit_id"]
                expected = {
                    support["memory_id"]: support["support_revision"]
                    for support in insight["supports"]
                }
                links = [row for row in selected if row["insight_unit_id"] == identity]
                facts = []
                # Parent eligibility in both reads checks every stored support. Only displayable
                # detail needs separate hydration when a cited summary can represent the rest.
                expected_count = len(expected)
                if mode in ("fast", "normal"):
                    expected_count = min(expected_count, tier.max_results)
                valid = (
                    bool(expected) and len({link["memory_id"] for link in links}) == expected_count
                )
                for link in links:
                    row = support_rows.get(link["unit_id"])
                    if (
                        row is None
                        or row["kind"] != "fact"
                        or row.get("memory_id") != link["memory_id"]
                        or expected.get(link["memory_id"]) != link["support_revision"]
                        or not row["citations"]
                    ):
                        valid = False
                        continue
                    facts.append(
                        l2_fact_items.setdefault(
                            row["unit_id"],
                            {
                                key: value
                                for key, value in {
                                    **row,
                                    "paths": list(paths.get(row["unit_id"], [])),
                                }.items()
                                if key != "locator"
                            },
                        )
                    )
                l2_diagnostics.append(
                    {
                        "unit_id": identity,
                        "insight_id": insight["insight_id"],
                        "insight_revision": insight["insight_revision"],
                        "support_count": len(expected),
                        "selected_support_ids": [row["memory_id"] for row in facts],
                        "support_selection_limit": tier.max_results,
                        "unselected_support_count": max(0, len(expected) - len(links)),
                        "selection": (
                            "query_vector_ranked_bounded_supports"
                            if vector is not None
                            else "stable_support_order_without_query_vector"
                        ),
                        "direct_chunk_ids": [],
                        "status": "pending" if valid else "ineligible",
                        "reason": (
                            None
                            if valid
                            else "complete_group_exceeds_hard_limit"
                            if expected_count > tier.max_results
                            else "missing_or_ineligible_support"
                        ),
                    }
                )
                if valid:
                    l2_supports[identity] = facts
            source_ids = tuple(
                dict.fromkeys(
                    (
                        *source_ids,
                        *(
                            citation["source_id"]
                            for facts in l2_supports.values()
                            for fact in facts
                            if not has_exact_support(fact)
                            for citation in fact["citations"]
                            if isinstance(citation.get("source_id"), str)
                        ),
                    )
                )
            )
        source_passages = []
        by_citation = {}
        original_detail_ids = []
        expanded_detail_ids = []
        l2_detail_ids = []
        if source_ids:
            locators = (l2_read if primary_insights else read)(
                "source_passage_locators", source_ids
            )
            original_detail_ids = list(
                dict.fromkeys(
                    [
                        *source_window_ids(seed_items, locators),
                        *source_window_ids(candidates, locators, policy="l2_direct"),
                    ]
                )
            )
            by_citation = {
                (row["source_id"], row["source_version"], row["passage_id"]): row
                for row in locators
            }
            for diagnostic in l2_diagnostics:
                identity = diagnostic["unit_id"]
                if identity not in l2_supports:
                    continue
                facts = l2_supports[identity]
                direct_ids = source_window_ids(facts, locators, policy="l2_direct")
                citations = [
                    citation
                    for fact in facts
                    if not has_exact_support(fact)
                    for citation in fact["citations"]
                ]
                if (citations and not direct_ids) or any(
                    (
                        citation.get("source_id"),
                        citation.get("source_version"),
                        citation.get("passage_id"),
                    )
                    not in by_citation
                    for citation in citations
                ):
                    diagnostic.update(
                        status="ineligible", reason="missing_or_ineligible_direct_chunk"
                    )
                    continue
                diagnostic["direct_chunk_ids"] = direct_ids
                l2_detail_ids.extend(direct_ids)
            detail_ids = list(dict.fromkeys((*original_detail_ids, *l2_detail_ids)))
            related_seed = next(
                (
                    item
                    for item in source_seed_items
                    if related and item["unit_id"] == related["unit_id"]
                ),
                None,
            )
            if related_seed is not None:
                source_rows = sorted(
                    (
                        row
                        for row in locators
                        if row["source_id"] == related["source_id"]
                        and row["source_version"] == related["source_version"]
                    ),
                    key=lambda row: (
                        row["locator"].get("message_index", float("inf")),
                        row["locator"].get("passage_index", 0),
                        row["unit_id"],
                    ),
                )
                source_positions = {
                    row["passage_id"]: index for index, row in enumerate(source_rows)
                }
                direct = (
                    citation.get("passage_id")
                    for citation in related_seed["citations"]
                    if citation.get("source_id") == related["source_id"]
                    and citation.get("source_version") == related["source_version"]
                )
                for passage_id in direct:
                    center = source_positions.get(passage_id)
                    if center is None:
                        continue
                    for offset in RELATED_SOURCE_WINDOW_OFFSETS:
                        index = center + offset
                        if 0 <= index < len(source_rows):
                            unit_id = source_rows[index]["unit_id"]
                            if unit_id not in expanded_detail_ids:
                                expanded_detail_ids.append(unit_id)
                    if len(expanded_detail_ids) >= len(RELATED_SOURCE_WINDOW_OFFSETS):
                        break
                expanded_detail_ids = expanded_detail_ids[: len(RELATED_SOURCE_WINDOW_OFFSETS)]
                detail_ids = list(dict.fromkeys((*expanded_detail_ids, *detail_ids)))
            if detail_ids:
                missing_ids = [node for node in detail_ids if node not in hydrated_passages]
                if missing_ids:
                    hydrated_passages.update(
                        (row["unit_id"], row)
                        for row in (l2_read if primary_insights else read)("hydrate", missing_ids)
                    )
                for node in detail_ids:
                    row = hydrated_passages.get(node)
                    if row is None:
                        continue
                    item = {key: value for key, value in row.items() if key != "locator"}
                    item["paths"] = paths.get(item["unit_id"], [])
                    source_passages.append(item)
                for diagnostic in l2_diagnostics:
                    if diagnostic["status"] != "pending":
                        continue
                    if any(
                        node not in hydrated_passages for node in diagnostic["direct_chunk_ids"]
                    ):
                        diagnostic.update(
                            status="ineligible", reason="missing_or_ineligible_direct_chunk"
                        )
                if expanded_detail_ids:
                    by_id = {item["unit_id"]: item for item in source_passages}
                    expanded = [
                        by_id[unit_id] for unit_id in expanded_detail_ids if unit_id in by_id
                    ]
                    selected = set(original_detail_ids) | set(l2_detail_ids)
                    source_passages = [
                        *(
                            by_id[unit_id]
                            for unit_id in dict.fromkeys((*original_detail_ids, *l2_detail_ids))
                            if unit_id in by_id
                        ),
                        *(item for item in expanded if item["unit_id"] not in selected),
                    ]
        if vector is not None:
            source_by_id = {item["unit_id"]: item for item in source_passages}
            companion_order = [
                *(
                    source_by_id[unit_id]
                    for unit_id in original_detail_ids
                    if unit_id in source_by_id
                ),
                *(item for item in source_passages if item["unit_id"] not in l2_detail_ids),
            ]
            passage_ids = tuple(
                dict.fromkeys(
                    item["unit_id"]
                    for item in (*seed_items, *companion_order)
                    if item["kind"] == "passage"
                    and item["citations"]
                    and item["citations"][0].get("role") == "user"
                )
            )[:USER_PASSAGE_COMPANION_LIMIT]
            if passage_ids:
                existing = {item["unit_id"] for item in candidates}
                supported = (
                    stage(
                        "supported_facts",
                        lambda: read(
                            "supported_fact_ids",
                            passage_ids,
                            vector,
                            len(passage_ids),
                            tuple(existing),
                        ),
                    )
                    or []
                )
                fresh = [row for row in supported if row["unit_id"] not in existing]
                if fresh:
                    fact_ids = tuple(dict.fromkeys(row["unit_id"] for row in fresh))
                    companions = {}
                    for row in read("hydrate", fact_ids):
                        item = {key: value for key, value in row.items() if key != "locator"}
                        item["paths"] = paths.get(item["unit_id"], [])
                        companions[item["unit_id"]] = item
                    candidates.extend(companions.values())
        recovery_anchors = {}
        recovered_user_context = {}
        recovered_user_ids = set()
        recovery_source_count = 0
        if gate_active:
            for item in candidates:
                if (
                    item["kind"] != "fact"
                    or item["origin"] != "memory"
                    or item["unit_id"] not in independent_ids
                ):
                    continue
                for citation in item["citations"]:
                    if citation.get("span", {}).get("role") == "user":
                        recovery_anchors.setdefault(
                            (citation["source_id"], citation["source_version"]), item["unit_id"]
                        )
        if vector is not None and chunks:
            discovery_source_keys = tuple(
                dict.fromkeys(
                    (citation["source_id"], citation["source_version"])
                    for item in discovery_seed_items
                    if item["kind"] in {"fact", "passage"}
                    and item["origin"] == "memory"
                    and not has_exact_support(item)
                    for citation in item["citations"]
                    if isinstance(citation.get("source_id"), str)
                    and type(citation.get("source_version")) is int
                )
            )
            if gate_active:
                recovery_source_count = sum(
                    key in recovery_anchors for key in discovery_source_keys
                )
                corroborated_ids = set(arms.get("lexical", ())).intersection(arms["dense"])
                # A corroborated assistant fact can locate user originals in its source.
                # Keep the existing source count and leave reply witnesses untouched.
                for item in discovery_seed_items:
                    if (
                        item["kind"] != "fact"
                        or item["origin"] != "memory"
                        or item["unit_id"] not in corroborated_ids
                    ):
                        continue
                    for citation in item["citations"]:
                        if citation.get("span", {}).get("role") == "assistant":
                            recovery_anchors.setdefault(
                                (citation["source_id"], citation["source_version"]), item["unit_id"]
                            )
                discovery_source_keys = tuple(
                    key for key in discovery_source_keys if key in recovery_anchors
                )[:recovery_source_count]
            if discovery_source_keys:
                excluded_originals = tuple(hydrated_passages)
                if gate_active:
                    # Fetched support for a late fact may never be admitted.
                    # Only direct roots and this source's anchor support already
                    # have their own intended position in context assembly.
                    recovery_exclusions = {
                        item["unit_id"] for item in ranked_candidates if item["kind"] == "passage"
                    }
                    anchor_ids = set(recovery_anchors.values())
                    for item in candidates:
                        if item["unit_id"] not in anchor_ids:
                            continue
                        for citation in item["citations"]:
                            locator = by_citation.get(
                                (
                                    citation.get("source_id"),
                                    citation.get("source_version"),
                                    citation.get("passage_id"),
                                )
                            )
                            if locator is not None:
                                recovery_exclusions.add(locator["unit_id"])
                    excluded_originals = tuple(sorted(recovery_exclusions))
                originals = (
                    stage(
                        "source_user_originals",
                        lambda: read(
                            "source_user_passage_ids",
                            discovery_source_keys,
                            vector,
                            seed_limit,
                            excluded_originals,
                        ),
                    )
                    or []
                )
                if originals:
                    original_ids = tuple(dict.fromkeys(row["unit_id"] for row in originals))
                    if gate_active:
                        missing_ids = [
                            node for node in original_ids if node not in hydrated_passages
                        ]
                        if missing_ids:
                            hydrated_passages.update(
                                (row["unit_id"], row) for row in read("hydrate", missing_ids)
                            )
                        original_rows = [
                            hydrated_passages[node]
                            for node in original_ids
                            if node in hydrated_passages
                        ]
                    else:
                        original_rows = read("hydrate", original_ids)
                    recovered = []
                    for row in original_rows:
                        item = {key: value for key, value in row.items() if key != "locator"}
                        item["paths"] = paths.get(item["unit_id"], item.get("paths", []))
                        recovered.append(item)
                        if gate_active and item["kind"] == "passage" and item["origin"] == "memory":
                            for citation in item["citations"]:
                                key = (citation.get("source_id"), citation.get("source_version"))
                                if citation.get("role") == "user" and key in discovery_source_keys:
                                    owner = recovery_anchors[key]
                                    recovered_user_context.setdefault(owner, []).append(item)
                                    recovered_user_ids.add(item["unit_id"])
                                    break
                    existing_ids = (
                        {item["unit_id"] for item in candidates} if gate_active else set()
                    )
                    candidates.extend(
                        item for item in recovered if item["unit_id"] not in existing_ids
                    )
        original_detail_set = set(original_detail_ids)
        evidence_groups = []
        passages_by_id = {item["unit_id"]: item for item in source_passages}
        direct_locators = {row["unit_id"]: row for row in locators} if source_ids else {}
        for node in dict.fromkeys(l2_detail_ids):
            if node in passages_by_id:
                item = passages_by_id[node]
                item["citations"] = [
                    {**citation, "passage_id": direct_locators[node]["passage_id"]}
                    for citation in item["citations"]
                ]
        for insight, diagnostic in zip(primary_insights, l2_diagnostics, strict=True):
            if diagnostic["status"] != "pending":
                continue
            facts = l2_supports[insight["unit_id"]]
            for fact in facts:
                fact["paths"].append(
                    {
                        "arm": "l2_source",
                        "insight_id": insight["insight_id"],
                        "insight_revision": insight["insight_revision"],
                        "memory_id": fact["memory_id"],
                    }
                )
                if has_exact_support(fact):
                    continue
                for citation in fact["citations"]:
                    locator = by_citation[
                        (citation["source_id"], citation["source_version"], citation["passage_id"])
                    ]
                    passage = passages_by_id[locator["unit_id"]]
                    edge = {
                        "arm": "l2_source",
                        "insight_id": insight["insight_id"],
                        "insight_revision": insight["insight_revision"],
                        "memory_id": fact["memory_id"],
                        "support_revision": 1,
                        "passage_id": citation["passage_id"],
                        "source_id": citation["source_id"],
                        "source_version": citation["source_version"],
                    }
                    if edge not in passage["paths"]:
                        passage["paths"].append(edge)
            evidence_groups.append(
                [
                    insight,
                    *facts,
                    *(passages_by_id[node] for node in diagnostic["direct_chunk_ids"]),
                ]
            )
        invalid_insights = {
            entry["unit_id"] for entry in l2_diagnostics if entry["status"] == "ineligible"
        }
        candidates = [
            l2_fact_items.get(item["unit_id"], passages_by_id.get(item["unit_id"], item))
            for item in candidates
            if item["unit_id"] not in invalid_insights
        ]
        seed_items = [
            l2_fact_items.get(item["unit_id"], passages_by_id.get(item["unit_id"], item))
            for item in seed_items
            if item["unit_id"] not in invalid_insights
        ]
        candidates.extend(
            item
            for item in source_passages
            if item["unit_id"] not in original_detail_set and item["unit_id"] not in l2_detail_ids
        )
        source_passages = [
            item for item in source_passages if item["unit_id"] in original_detail_set
        ]
        change_pairs = []
        change_facts = []
        if index_state.get("has_name_changes"):
            seeds_for_changes = [
                item["unit_id"]
                for item in (*candidates, *source_passages)
                if item["kind"] == "fact" or (chunks and item["kind"] == "passage")
            ]
            if seeds_for_changes:
                change_pairs = (
                    stage(
                        "name_changes",
                        lambda: read("name_change_pairs", seeds_for_changes, generation_id),
                    )
                    or []
                )
            missing_changes = set(
                node for pair in change_pairs for node in (pair["unit_id"], pair["partner"]) if node
            ).difference(seeds_for_changes)
            if missing_changes:
                for row in read("hydrate", sorted(missing_changes)):
                    row.pop("locator")
                    change_facts.append({**row, "paths": []})
        all_facts = [item for item in candidates if item["kind"] == "fact"] + change_facts
        # Companion facts can be discovered after the initial bounded source window.
        late_sources = tuple(
            dict.fromkeys(
                citation["source_id"]
                for fact in all_facts
                if not has_exact_support(fact)
                for citation in fact["citations"]
                if isinstance(citation.get("source_id"), str)
                and citation["source_id"] not in source_ids
            )
        )
        if late_sources:
            for row in read("source_passage_locators", late_sources):
                by_citation[(row["source_id"], row["source_version"], row["passage_id"])] = row
        required_ids = tuple(
            dict.fromkeys(
                locator["unit_id"]
                for fact in all_facts
                if not has_exact_support(fact)
                for citation in fact["citations"]
                if (
                    locator := by_citation.get(
                        (
                            citation.get("source_id"),
                            citation.get("source_version"),
                            citation.get("passage_id"),
                        )
                    )
                )
            )
        )
        missing_owners = [
            identity for identity in required_ids if identity not in hydrated_passages
        ]
        if missing_owners:
            hydrated_passages.update(
                (row["unit_id"], row) for row in read("hydrate", missing_owners)
            )
        for identity in required_ids:
            if identity in hydrated_passages and identity not in passages_by_id:
                passage = hydrated_passages[identity]
                passages_by_id[identity] = {
                    **{key: value for key, value in passage.items() if key != "locator"},
                    "paths": paths.get(identity, []),
                }
        source_omissions = []
        for fact in all_facts:
            if has_exact_support(fact):
                # These exact spans have already passed the joint source check
                # in hydrate. They deliberately have no searchable chat owner.
                evidence_groups.append([fact])
                continue
            required = []
            for citation in fact["citations"]:
                locator = by_citation.get(
                    (
                        citation.get("source_id"),
                        citation.get("source_version"),
                        citation.get("passage_id"),
                    )
                )
                passage = passages_by_id.get(locator["unit_id"]) if locator else None
                span = citation.get("span", {})
                if (
                    passage is None
                    or not unique_quote(passage["text"], span.get("quote"))
                    or any(
                        span.get(key) != locator["locator"].get(key)
                        for key in (
                            "source_id",
                            "source_version",
                            "message_id",
                            "message_index",
                            "role",
                            "passage_index",
                        )
                        if key in span
                    )
                ):
                    break
                required.append(passage)
            else:
                if required:
                    evidence_groups.append([fact, *required])
                    continue
            source_omissions.append(fact["unit_id"])
        grouped_roots = {group[0]["unit_id"] for group in evidence_groups}
        nonprimary_insights = {
            item["unit_id"]
            for item in candidates
            if item["kind"] == "insight" and item["unit_id"] not in grouped_roots
        }
        unavailable_roots = set(source_omissions) | nonprimary_insights
        packing_candidates = [
            item for item in candidates if item["unit_id"] not in unavailable_roots
        ]
        if page_reranker_primary and resource_page_order:

            def page_key(item):
                if item["kind"] == "resource_passage" and item["origin"] == "evidence":
                    return resource_reference_keys(item)
                return None

            page_order = tuple(
                page_key(hydrated_rows[node])
                for node in resource_page_order
                if node in hydrated_rows
            )
            packing_candidates = reorder_page_candidates(packing_candidates, page_order, page_key)
        selection_started = time.monotonic()
        available_originals = {
            item["unit_id"]: item
            for item in (*packing_candidates, *source_passages)
            if item["kind"] in ORIGINAL_KINDS
        }
        change_groups = {
            group[0]["unit_id"]: group
            for group in evidence_groups
            if change_pairs and group[0]["kind"] == "fact"
        }
        gate_omissions = []
        gated_user_pairs = []
        if gate_active:
            allowed_ids = local_evidence_ids(
                [*packing_candidates, *source_passages],
                dense_facts,
                independent_ids,
                lexical_seed_ids=frozenset(arms.get("lexical", ())[:seed_limit]),
                lexical_hits=arms.get("lexical", ()),
                reply_fact_ids={
                    row["unit_id"]
                    for row in dense_pool[: min(seed_limit, tier.channel_candidates)]
                    if row["kind"] == "fact"
                },
                reply_parent_keys={
                    (row["source_id"], row["source_version"], row["passage_id"])
                    for row in dense_pool[: min(seed_limit, tier.channel_candidates)]
                    if row["kind"] == "passage"
                },
            )
            # A matched exchange admits only its exact reply, never a new witness.
            if reply := matched_reply_original(
                evidence_groups,
                available_originals,
                set(arms["dense"]).union(arms.get("personal_evidence", ())),
                arms["lexical"],
                seed_limit,
            ):
                allowed_ids.add(reply)
            # Preserve the lexical arm's leading original without a dense witness.
            # Weaker assistant matches still need their local user-fact evidence.
            lexical_original = next(
                (
                    node
                    for node in arms.get("lexical", ())
                    if (row := hydrated_passages.get(node)) is not None
                    and row["origin"] == "memory"
                    and row.get("locator", {}).get("role") in {"user", "assistant"}
                ),
                None,
            )
            # Keep these original-root exemptions local; they create no reply witnesses.
            allowed_ids.update(
                node
                for node, row in hydrated_passages.items()
                if row["origin"] == "memory"
                and (
                    node == lexical_original
                    or (
                        row.get("locator", {}).get("role") == "user"
                        and (
                            node in arms.get("lexical", ())
                            or node in arms.get("personal_evidence", ())
                        )
                    )
                )
            )
            # Source-local recovery admits user originals without creating witnesses.
            allowed_ids.update(recovered_user_ids)
            gate_omissions = list(
                dict.fromkeys(
                    item["unit_id"]
                    for item in (*packing_candidates, *source_passages)
                    if item["unit_id"] not in allowed_ids
                )
            )
            packing_candidates = [
                item for item in packing_candidates if item["unit_id"] in allowed_ids
            ]
            source_passages = [item for item in source_passages if item["unit_id"] in allowed_ids]
            if graph == "corroborated":
                lexical_only = set(arms["lexical"]).difference(
                    allowed_ids, arms.get("personal_evidence", ())
                )
                gated_user_pairs = [
                    group
                    for group in evidence_groups
                    if len(group) == 2 and group[0]["unit_id"] in lexical_only
                ]
            evidence_groups = [
                group for group in evidence_groups if group[0]["unit_id"] in allowed_ids
            ]
        optional_context = {}
        if settings.adjacent_user_context and chunks and source_ids:
            required_originals = {
                group[0]["unit_id"]: {
                    row["unit_id"] for row in group if row["kind"] in ORIGINAL_KINDS
                }
                for group in evidence_groups
            }
            window_neighbor_ids = set()
            for item in packing_candidates:
                if item["kind"] != "fact" or (
                    item["unit_id"] in l2_fact_items and item["unit_id"] not in final_ids
                ):
                    continue
                window_neighbor_ids.update(
                    set(source_window_ids([item], locators))
                    - required_originals.get(item["unit_id"], set())
                )
                optional_context[item["unit_id"]] = source_window_excerpts(
                    item,
                    locators,
                    available_originals,
                    max_chars=settings.adjacent_user_context_max_chars,
                )
            # Window discovery cannot return a rejected neighbor as a full body.
            # Independently selected originals still compete in packing_candidates.
            source_passages = [
                item for item in source_passages if item["unit_id"] not in window_neighbor_ids
            ]
        window_original_ids = {
            item["unit_id"] for originals in optional_context.values() for item in originals
        }
        for owner, originals in recovered_user_context.items():
            optional_context.setdefault(owner, []).extend(originals)
        if settings.partial_match_gate != "off" or settings.adjacent_user_context:
            timing["local_context_selection"] = (time.monotonic() - selection_started) * 1000
            executed.append("local_context_selection")
        if admission_source_bodies != "required":
            source_passages = []
            optional_context = {}

        required_changes: dict[str, set[str]] = defaultdict(set)
        if change_pairs:
            # Only surviving matches can supply a rank. Each companion must pass
            # ordinary citation checks, and compete under the same rendered cap.
            companions = defaultdict(list)
            for pair in change_pairs:
                current, partner = pair["unit_id"], pair["partner"]
                if current in change_groups:
                    companions[pair["seed"]].append(current)
                    if partner in change_groups:
                        companions[pair["seed"]].append(partner)
                        current_ids = {row["unit_id"] for row in change_groups[current]}
                        for row in change_groups[partner]:
                            if row["unit_id"] not in current_ids:
                                required_changes[row["unit_id"]].add(current)
            paired = {}
            matched_passages = [item for item in source_passages if item["unit_id"] in companions]
            for item in (*packing_candidates, *matched_passages):
                node = item["unit_id"]
                for partner in companions.get(node, []):
                    paired.setdefault(partner, change_groups[partner][0])
                paired.setdefault(node, item)
            packing_candidates = list(paired.values())
            retained = {group[0]["unit_id"] for group in evidence_groups}
            evidence_groups.extend(
                group
                for node, group in change_groups.items()
                if node in paired and node not in retained
            )

        def load_resource_windows(unit_ids):
            neighbors = None
            if neighbor_future is not None:
                neighbors, timing["resource_neighbor_ids_prefetch"] = neighbor_future.result(
                    timeout=_remaining(deadline)
                )
            if neighbors is None:
                neighbors = read("resource_neighbors", unit_ids, generation_id)
            by_unit_id = {
                row["unit_id"]: row
                for row in read(
                    "hydrate",
                    tuple(dict.fromkeys(unit for ids in neighbors.values() for unit in ids)),
                )
                if _plain_text_resource(row)
            }
            return {
                root: [by_unit_id[unit] for unit in members if unit in by_unit_id]
                for root, members in neighbors.items()
            }

        resource_windows = (
            stage("resource_neighbors", lambda: load_resource_windows(resource_rerank_ids))
            if resource_rerank_ids is not None
            else None
        )

        related_fact_pair = None
        related_seed_id = (related or {}).get("seed_id")
        if (
            mode == "normal"
            and chunks
            and fact_source_bodies == "required"
            and related is not None
            and related_seed_id in primary_direct_ids
            and related["unit_id"] in arms.get("dense", ())
        ):
            related_fact_pair = related_seed_id, related["unit_id"]

        shared_original_ids: frozenset[str] = frozenset()
        if (
            mode in ("fast", "normal")
            and fact_source_bodies == "required"
            and any(optional_context.values())
        ):
            # Separate facts from one passage can split the two channels' votes.
            # Require the original itself to rank in a source prefix as well.
            dense_hits = frozenset(arms.get("dense", ())[:seed_limit])
            lexical_hits = frozenset(arms.get("lexical", ())[:seed_limit])
            direct = (dense_hits | lexical_hits).intersection(final_ids)
            source_for_fact = {
                fact["unit_id"]: original["unit_id"]
                for fact, *_ in evidence_groups
                if fact["kind"] == "fact"
                and fact["unit_id"] in direct
                and (original := supported_user_original(fact, available_originals))
            }
            shared_original_ids = direct.intersection(
                (source_for_fact[node] for node in dense_hits & source_for_fact.keys()),
                (source_for_fact[node] for node in lexical_hits & source_for_fact.keys()),
            )

        def pack_context(ordered_candidates):
            return assemble_context(
                ordered_candidates,
                source_passages,
                context_max_tokens=base_context_limit,
                include_chunks=chunks,
                max_results=tier.max_results,
                evidence_groups=evidence_groups,
                compact_insights=mode in ("fast", "normal"),
                optional_context=optional_context,
                resource_windows=resource_windows,
                fact_source_bodies=admission_source_bodies,
                ranked_original_ids=(
                    primary_direct_ids
                    if mode == "normal" and fact_source_bodies == "required"
                    else frozenset()
                ),
                shared_original_ids=shared_original_ids,
                related_user_fact=related_fact_pair,
                required_changes=required_changes,
                deadline=deadline,
            )

        def ranking_view(ordered_candidates):
            if rank_pages:
                return ordered_candidates, [], [], False
            return pack_context(ordered_candidates)

        packing_started = time.monotonic()
        items, budget_omissions, admitted_roots, _ = ranking_view(packing_candidates)
        timing["context_packing"] = (time.monotonic() - packing_started) * 1000

        markdown_key = markdown_page_selector(markdown_pages)
        markdown_text = {page["unit_id"]: page["text"] for page in markdown_pages}
        markdown_primary = tuple(node for node in resource_primary_order if node in markdown_text)
        if markdown_primary and (head := cited_page_head(items, markdown_key)):
            markdown_lexical = tuple(
                markdown_key(item)
                for unit in arms.get("resource_page_lexical", ())
                if (item := hydrated_rows.get(unit)) is not None
            )
            preferred = markdown_lexical_head(head, markdown_lexical)
            roster = tuple(dict.fromkeys((*preferred, *markdown_primary)))
            if preferred != head:
                reorder = reorder_page_candidates(packing_candidates, roster, markdown_key)
                trial = ranking_view(reorder)
                if cited_page_head(trial[0], markdown_key) == preferred:
                    packing_candidates = reorder
                    items, budget_omissions, admitted_roots, _ = trial
                    head = preferred
                else:
                    roster = tuple(dict.fromkeys((*head, *markdown_primary)))
            if markdown_terms and len(head) > PROTECTED_PDF_PAGES:
                reusable_stats = (
                    prefetched_markdown_stats
                    if index_state["readiness"] == "ready"
                    and not index_state["parse_partial"]
                    and index_state.get("accepted_seq") == initial_index_state.get("accepted_seq")
                    and index_state["policy_epoch"] == initial_index_state["policy_epoch"]
                    else None
                )
                stats = stage(
                    "resource_markdown_term_stats",
                    lambda: (
                        reusable_stats
                        or read("resource_markdown_term_stats", markdown_terms, generation_id)
                    ),
                )
                if stats is not None:
                    began = time.monotonic()
                    covered = markdown_coverage_order(roster, markdown_text, *stats)
                    if covered != roster:
                        reorder = reorder_page_candidates(packing_candidates, covered, markdown_key)
                        trial = ranking_view(reorder)
                        actual = cited_page_head(trial[0], markdown_key)
                        if (
                            len(actual) == len(head)
                            and actual[:PROTECTED_PDF_PAGES] == head[:PROTECTED_PDF_PAGES]
                        ):
                            packing_candidates = reorder
                            items, budget_omissions, admitted_roots, _ = trial
                            executed.append("resource_markdown_coverage")
                    timing["resource_markdown_coverage"] = (time.monotonic() - began) * 1000

        def assess_pdf_scope(questions):
            try:
                result = self.models.decide(
                    request.query, questions, timeout_seconds=_remaining(deadline)
                )
            except ModelOutputError as error:
                if error.usage is not None:
                    usage["resource_pdf_scope"] = error.usage.model_dump(mode="json")
                raise
            usage["resource_pdf_scope"] = {
                "model": result.model,
                **result.usage.model_dump(mode="json"),
            }
            return result

        cited_pages = (
            {item["unit_id"]: cited_pdf_page(item) for item in hydrated}
            if resource_pdf_evidence
            else {}
        )
        pdf_lexical = [cited_pages.get(unit) for unit in arms.get("resource_page_lexical", ())]
        pdf_scope_plan = None
        if resource_pdf_evidence and len(prepack_head := cited_pdf_head(items)) > 1:
            grades = stage(
                "resource_pdf_scope",
                lambda: grade_cited_pdf_context(
                    items,
                    prepack_head,
                    resource_pdf_evidence,
                    pdf_lexical,
                    assess_pdf_scope,
                    ranking_limit,
                ),
            )
            if grades is not None:
                preferred, conflicts, _ = grades
                pdf_scope_plan = preferred, conflicts
        pdf_companion_scores = wait_pdf_companion(pdf_companion_job)

        def project_markdown(items):
            return rank_cited_markdown_context(
                items,
                markdown_key,
                arms.get("resource_page_dense", ()),
                ranking_limit,
            )

        def project_pdf(items):
            return (
                apply_pdf_scope_order(items, *pdf_scope_plan, ranking_limit)
                if pdf_scope_plan is not None
                else None
            )

        pdf_by_unit = {
            page["unit_id"]: (page["source_id"], page["source_version"], page["page"])
            for page in resource_pdf_pages
            if "source_id" in page
        }
        pdf_text = {
            pdf_by_unit[p["unit_id"]]: p["text"]
            for p in resource_pdf_pages
            if p["unit_id"] in pdf_by_unit
        }
        navigation_formats = set()
        for format_, key, texts, primary, projection in (
            ("markdown", markdown_key, markdown_text, markdown_primary, project_markdown),
            (
                "pdf",
                cited_pdf_page,
                pdf_text,
                tuple(pdf_by_unit[node] for node in resource_primary_order if node in pdf_by_unit),
                project_pdf,
            ),
        ):
            if not primary:
                continue
            head = cited_page_head(items, key)
            if not any(is_navigation_page(texts.get(node, "")) for node in head):
                continue
            began = time.monotonic()
            projected = projection(items)
            if projected is not None:
                head = cited_page_head(projected[0], key)
            order = contents_repack_order(head, primary, texts)
            if order:
                packing_candidates = reorder_page_candidates(packing_candidates, order, key)
                items, budget_omissions, admitted_roots, _ = ranking_view(packing_candidates)
                navigation_formats.add(format_)
                timing["resource_navigation"] = (
                    timing.get("resource_navigation", 0) + (time.monotonic() - began) * 1000
                )
        if navigation_formats:
            executed.append("resource_navigation")

        def project_pdf_unit_tail(items):
            fixed = pdf_scope_plan[1].union(
                page
                for page in {cited_pdf_page(item) for item in items}
                if page in pdf_text and is_navigation_page(pdf_text[page])
            )
            scores = {
                page: resource_pdf_evidence[page].get("unit_score")
                for node in resource_page_order
                if (page := pdf_by_unit.get(node)) in resource_pdf_evidence
            }
            return rank_cited_pdf_unit_tail(items, scores, fixed, ranking_limit)

        if (
            pdf_visual_gate
            and pdf_image_companion_enabled
            and self.pdf_companions is not None
            and len(resource_pdf_pages) > PROTECTED_PDF_PAGES
            and pdf_scope_plan is not None
        ):
            projected = project_pdf(items) if "pdf" not in navigation_formats else None
            base_items = projected[0] if projected is not None else items
            refined = project_pdf_unit_tail(base_items)
            baseline = refined[0] if refined is not None else base_items
            if pdf_visual_agreement(cited_pdf_head(baseline), resource_pdf_pages):
                usage["resource_pdf_companion"] = {
                    "outcome": "skipped_visual_agreement",
                    "applied": False,
                }
            else:
                pdf_companion_scores = wait_pdf_companion(start_pdf_companion(resource_pdf_pages))

        if pdf_companion_scores and pdf_scope_plan is not None:
            projection = project_pdf if "pdf" not in navigation_formats else None
            projected = projection(items) if projection is not None else None
            baseline = projected[0] if projected is not None else items
            head = cited_pdf_head(baseline)
            protected = pdf_scope_plan[1].union(
                page for page, body in pdf_text.items() if is_navigation_page(body)
            )
            scores = dict(
                zip(
                    (pdf_by_unit[page["unit_id"]] for page in resource_pdf_pages),
                    pdf_companion_scores,
                    strict=True,
                )
            )
            roster = tuple(
                dict.fromkeys(
                    pdf_by_unit[node] for node in resource_page_order if node in pdf_by_unit
                )
            )
            order = pdf_companion_page_order(
                head,
                roster,
                {page: score for page, score in scores.items() if page not in protected},
            )

            def companion_key(item):
                page = cited_pdf_page(item)
                return page if page in scores else None

            reordered = reorder_page_candidates(packing_candidates, order, companion_key)
            trial = ranking_view(reordered)
            projected = projection(trial[0]) if projection is not None else None
            proposed = projected[0] if projected is not None else trial[0]
            target = cited_pdf_head(proposed)
            pdf_sources = {page[:2] for page in scores}
            if (
                len(target) == len(head)
                and target[:PROTECTED_PDF_PAGES] == head[:PROTECTED_PDF_PAGES]
                and {i: p for i, p in enumerate(head) if p in protected}
                == {i: p for i, p in enumerate(target) if p in protected}
                and pdf_companion_preserves_other_evidence(baseline, proposed, pdf_sources)
                and (
                    ranking_limit is None
                    or context_token_count(render_context(proposed)) <= ranking_limit
                )
            ):
                items, budget_omissions, admitted_roots, _ = trial
                usage["resource_pdf_companion"]["applied"] = True
                if "resource_page_companion" not in executed:
                    executed.append("resource_page_companion")

        def finalize_page_order(items, context, context_tokens):
            if (
                not page_reranker_primary
                and pdf_scope_plan is not None
                and "pdf" not in navigation_formats
            ):
                ranked = project_pdf(items)
                if ranked is not None:
                    items, context, context_tokens = ranked
            if (
                not page_reranker_primary
                and markdown_primary
                and "markdown" not in navigation_formats
            ):
                timing_started = time.monotonic()
                ranked = project_markdown(items)
                timing["resource_markdown_projection"] = (time.monotonic() - timing_started) * 1000
                if ranked is not None:
                    items, context, context_tokens = ranked
            if page_decision_enabled and markdown_primary:
                timing_started = time.monotonic()
                ranked = rank_cited_markdown_passage_tail(
                    items, markdown_key, arms.get("dense", ()), ranking_limit
                )
                if ranked is not None:
                    items, context, context_tokens = ranked
                    timing["resource_markdown_passage_tail"] = (
                        time.monotonic() - timing_started
                    ) * 1000
                    executed.append("resource_markdown_passage_tail")
            if markdown_companion:
                ranked = rank_cited_markdown_companion(
                    items, markdown_key, markdown_companion, ranking_limit
                )
                if ranked is not None:
                    items, context, context_tokens = ranked
                    executed.append("resource_page_companion")
                    usage["resource_page_companion"]["applied"] = True
            if (
                page_decision_enabled
                and pdf_scope_plan is not None
                and not usage.get("resource_pdf_companion", {}).get("applied")
            ):
                timing_started = time.monotonic()
                ranked = project_pdf_unit_tail(items)
                if ranked is not None:
                    items, context, context_tokens = ranked
                    timing["resource_pdf_unit_tail"] = (time.monotonic() - timing_started) * 1000
                    executed.append("resource_pdf_unit_tail")
            return items, context, context_tokens

        ranked_references = []
        if rank_pages:
            items, _, _ = finalize_page_order(items, "", 0)
            ranked_references = ranked_resource_references(items, tier.max_results)
            keys = {
                (ref["source_id"], ref["source_version"], ref.get("page"))
                for ref, _ in ranked_references
            }
            ranked_candidates = [
                item
                for item in items
                if item["kind"] != "resource_passage"
                or keys.issuperset(resource_reference_keys(item))
            ]
            packing_started = time.monotonic()
            items, budget_omissions, admitted_roots, _ = pack_context(ranked_candidates)
            timing["context_packing"] += (time.monotonic() - packing_started) * 1000
        selected_insights = [
            item for item in items if item["kind"] == "insight" and item["unit_id"] in l2_supports
        ]
        fresh_insights = (
            {
                row["unit_id"]: row
                for row in l2_read("hydrate", tuple(item["unit_id"] for item in selected_insights))
            }
            if selected_insights
            else {}
        )
        selected_ids = {item["unit_id"] for item in items}
        for diagnostic in l2_diagnostics:
            if diagnostic["status"] != "pending":
                continue
            identity = diagnostic["unit_id"]
            if identity not in selected_ids:
                diagnostic.update(
                    status="budget_omitted", reason="complete_group_exceeds_hard_limit"
                )
                continue
            old = next(item for item in primary_insights if item["unit_id"] == identity)
            fresh = fresh_insights.get(identity)
            if (
                fresh is None
                or fresh["insight_revision"] != old["insight_revision"]
                or fresh["supports"] != old["supports"]
            ):
                diagnostic.update(status="ineligible", reason="insight_changed_before_return")
            else:
                diagnostic.update(status="included")
        # Only admitted roots own output; hydration-pool membership is not admission.
        invalid = {entry["unit_id"] for entry in l2_diagnostics if entry["status"] == "ineligible"}
        admitted_roots = [group for group in admitted_roots if group[0]["unit_id"] not in invalid]
        retained_identities = {
            group[0]["insight_id"] for group in admitted_roots if group[0]["kind"] == "insight"
        }
        for item in bundle_items(admitted_roots):
            item["paths"] = [
                path
                for path in item["paths"]
                if path.get("arm") != "l2_source" or path["insight_id"] in retained_identities
            ]
        items = bundle_items(admitted_roots, fact_source_bodies=admission_source_bodies)
        context = render_context(items)
        context_tokens = context_token_count(context)
        while context_tokens > base_context_limit and admitted_roots:
            removed = admitted_roots.pop()
            budget_omissions.append(removed[0]["unit_id"])
            items = bundle_items(admitted_roots, fact_source_bodies=admission_source_bodies)
            context = render_context(items)
            context_tokens = context_token_count(context)
        assistant_deduplicated_fact_ids = []
        if fact_source_bodies == "assistant_deduplicated":
            projection_started = time.monotonic()
            required_ids = {item["unit_id"] for item in items}
            items = bundle_items(admitted_roots, fact_source_bodies=fact_source_bodies)
            context = render_context(items)
            context_tokens = context_token_count(context)
            projected_ids = {item["unit_id"] for item in items}
            assistant_deduplicated_fact_ids = sorted(required_ids - projected_ids)
            timing["context_packing"] += (time.monotonic() - projection_started) * 1000
        if rank_pages:
            if chunks and context_limit > base_context_limit:
                items, context, context_tokens = extend_resource_evidence(
                    items, ranked_candidates, context_limit, tier.max_results
                )
        else:
            items, context, context_tokens = finalize_page_order(items, context, context_tokens)
        supplemental = set()
        if (
            recovered_user_ids
            and fact_source_bodies == "required"
            and not rank_pages
            and all(item["origin"] == "memory" for item in items)
        ):
            # Admission prioritizes recovery from eligible sources under tight budgets.
            # A recovered passage alone does not inherit its anchor's display rank.
            supplemental = recovered_user_ids.difference(
                independent_ids, final_ids, window_original_ids, *arms.values()
            )
            for group in admitted_roots:
                if len(group) > 1:
                    supplemental.difference_update(row["unit_id"] for row in group)
            if supplemental:
                ordered = sorted(items, key=lambda item: item["unit_id"] in supplemental)
                if ordered != items:
                    rendered = render_context(ordered)
                    size = context_token_count(rendered)
                    if size <= context_limit:
                        items, context, context_tokens = ordered, rendered, size
        if passage_seed and chunks and fact_source_bodies == "required" and not rank_pages:
            ordered = adjacent_graph_evidence(items, *passage_seed)
            if ordered is not items:
                rendered = render_context(ordered)
                size = context_token_count(rendered)
                if size <= context_limit:
                    items, context, context_tokens = ordered, rendered, size
        if (
            graph == "corroborated"
            and not causal_graph
            and request.time_window is None
            and chunks
            and fact_source_bodies == "required"
            and not rank_pages
            and vector is not None
            and dense_pool
            and all(
                row["origin"] == "memory" and row["kind"] in ("fact", "passage") for row in items
            )
        ):

            def try_supplement(candidate, *, exchange=True):
                if candidate is None:
                    return None
                packing_started = time.monotonic()
                addition = corroborated_pair(
                    items,
                    *candidate,
                    budget=context_limit,
                    limit=tier.max_results,
                    supplemental=supplemental if exchange else set(),
                    deadline=deadline,
                )
                timing["context_packing"] += (time.monotonic() - packing_started) * 1000
                if addition and index_state.get("has_name_changes"):
                    # Late additions bypass the main correction-aware packer.
                    # Check exactly what fit, including passage-only fallbacks.
                    retained = {item["unit_id"] for item in addition[0]}
                    extra = retained.difference(item["unit_id"] for item in items)
                    changes = read("name_change_pairs", sorted(extra), generation_id)
                    if any(pair["unit_id"] not in retained for pair in changes):
                        return None
                return addition

            def corroborate():
                lead = dense_pool[0]
                unlinked = None
                protected = {item["unit_id"] for item in items}.union(
                    *arms.values(), budget_omissions, source_omissions
                )
                protected.update(node for node in final_ids if node != related_tail_id)
                excluded = protected.union(final_ids, gate_omissions)
                if (
                    seeds
                    and lead["kind"] == "passage"
                    and (since := corroboration_anchor(items, lead["unit_id"], tier.max_results))
                ):
                    pair, unlinked = _corroborated_candidate(
                        read,
                        lead["unit_id"],
                        since,
                        seeds,
                        vector,
                        self.config.search.graph_seed_min_similarity,
                        excluded,
                    )
                    if addition := try_supplement(pair):
                        return addition
                # An ineligible or oversized pair leaves the original budget intact.
                if gated_user_pairs and time.monotonic() < deadline:
                    original = _related_original(
                        read,
                        request.query,
                        generation_id,
                        items,
                        arms,
                        seed_limit,
                        gated_user_pairs,
                    )
                    if addition := try_supplement(original):
                        return addition
                if (
                    any(hit.get("alias_target") for hit in lexical)
                    and time.monotonic() < deadline
                    and sum(i["kind"] == "fact" for i in items) < tier.max_results
                    and sum(i["kind"] == "passage" for i in items) < tier.max_results
                ):
                    pair = _alias_pair(read, items, lexical, arms, seed_limit, vector, excluded)
                    if addition := try_supplement(pair, exchange=False):
                        return addition
                if unlinked and time.monotonic() < deadline:
                    candidate = _later_original(
                        read, items, arms, seed_limit, lead["unit_id"], unlinked, excluded
                    )
                    if candidate is not None:
                        return try_supplement(candidate)
                if time.monotonic() < deadline:
                    # The nearest related fact can have failed the local witness
                    # check. A validated reference can admit its original alone.
                    later = _referenced_original(read, items, arms, seed_limit, protected)
                    if later is not None:
                        return try_supplement(later)
                if time.monotonic() < deadline:
                    earlier = try_supplement(
                        _earlier_reference(read, items, arms, excluded, personal_hits),
                        exchange=False,
                    )
                    if earlier is not None:
                        return earlier
                # A named subject may be absent from dense search. Only a single
                # binding established before lexical truncation can substitute.
                if len(query_entity_ids) == 1 and time.monotonic() < deadline:
                    (seed,) = query_entity_ids
                    if any(
                        hit.get("sole_entity_fact") == hit["unit_id"] == seed for hit in lexical
                    ):
                        return try_supplement(
                            _referenced_original(
                                read, items, arms, seed_limit, protected, entity_seed=seed
                            )
                        )
                return None

            prior_packing = timing["context_packing"]
            addition = stage("graph", corroborate)
            timing["graph"] -= timing["context_packing"] - prior_packing
            if addition is not None:
                items, context, context_tokens, displaced = addition
                budget_omissions.extend(displaced)
        selected_ids = {item["unit_id"] for item in items}
        expansion_deadline = deadline - RESOURCE_CONTEXT_RETURN_RESERVE_SECONDS
        if (
            chunks
            and request.time_window is None
            and resource_rerank_ids is None
            and context_tokens < context_limit
            and time.monotonic() < expansion_deadline
            and (seeds := tuple(_resource_context_seeds(items)))
        ):

            def expand_resources():
                windows, space_before = read("resource_context_members", seeds, generation_id)
                missing = tuple(
                    dict.fromkeys(
                        node
                        for ids in windows.values()
                        for node in ids
                        if node not in hydrated_rows
                    )
                )
                if missing:
                    hydrated_rows.update((row["unit_id"], row) for row in read("hydrate", missing))
                return expand_resource_context(
                    items,
                    context,
                    context_tokens,
                    windows,
                    hydrated_rows,
                    context_limit,
                    expansion_deadline,
                    space_before,
                )

            expanded = stage("resource_context", expand_resources)
            if expanded is not None:
                items, context, context_tokens, added = expanded
                selected_ids.update(added)
        context, context_tokens = report_calendar(items, context, context_tokens)
        # A rejected full passage may still appear as a selected adjacent excerpt.
        budget_omissions = [node for node in budget_omissions if node not in selected_ids]
        passed_to_packing = selected_ids.union(budget_omissions)
        omitted_by_gate = [node for node in gate_omissions if node not in passed_to_packing]
        for diagnostic in l2_diagnostics:
            if diagnostic["status"] == "included" and diagnostic["unit_id"] not in selected_ids:
                diagnostic.update(
                    status="budget_omitted", reason="complete_group_exceeds_hard_limit"
                )
        context_budget = {
            "limit": context_limit,
            "used": context_tokens,
            "oversized_single_fact": False,
            "overrun_tokens": max(0, context_tokens - context_limit),
            "include_chunks": chunks,
            **(
                {"fact_source_bodies": fact_source_bodies}
                if fact_source_bodies != "required"
                else {}
            ),
            **(
                {
                    "source_deduplicated_fact_ids": [
                        item["unit_id"]
                        for item in bundle_items(admitted_roots)
                        if item["kind"] == "fact" and item["unit_id"] not in selected_ids
                    ]
                }
                if fact_source_bodies == "ranked_deduplicated"
                else {}
            ),
            **(
                {"assistant_deduplicated_fact_ids": assistant_deduplicated_fact_ids}
                if fact_source_bodies == "assistant_deduplicated"
                else {}
            ),
            "learned_count": sum(item["kind"] not in ORIGINAL_KINDS for item in items),
            "original_count": sum(item["kind"] in ORIGINAL_KINDS for item in items),
            "omitted_ids": list(
                dict.fromkeys(
                    [
                        *budget_omissions,
                        *source_omissions,
                        *sorted(nonprimary_insights),
                        *omitted_by_gate,
                    ]
                )
            ),
            "omission_reasons": {
                **dict.fromkeys(budget_omissions, "context_or_result_limit"),
                **dict.fromkeys(source_omissions, "missing_or_invalid_source_support"),
                **dict.fromkeys(sorted(nonprimary_insights), "insight_not_primary_seed"),
                **dict.fromkeys(omitted_by_gate, "partial_match_without_local_witness"),
                **{
                    entry["unit_id"]: entry["reason"] for entry in l2_diagnostics if entry["reason"]
                },
            },
            "source_omitted_ids": source_omissions,
        }
        _remaining(deadline)
        result = {
            "items": items,
            "context": context,
            "context_tokens": context_tokens,
            "tokenizer": CONTEXT_TOKENIZER,
            **({"ranked_pages": [ref for ref, _ in ranked_references]} if rank_pages else {}),
            "diagnostics": {
                "recall_level": mode,
                "search_config": {
                    **tier.model_dump(mode="json"),
                    **({"context_max_tokens": context_limit} if rank_pages else {}),
                    "lexical_ranking": settings.lexical_ranking,
                    "partial_match_gate": settings.partial_match_gate,
                    "adjacent_user_context": settings.adjacent_user_context,
                    "adjacent_user_context_max_chars": settings.adjacent_user_context_max_chars,
                    "causal_graph": causal_graph,
                    "fact_source_bodies": settings.fact_source_bodies,
                },
                "graph": graph,
                "causal_graph": causal_graph,
                "lexical_ranking": settings.lexical_ranking,
                "local_context": {
                    "query_entity_boost": self.config.search.query_entity_boost,
                    "query_entity_matches": len(query_entity_ids),
                    "partial_match_gate": settings.partial_match_gate,
                    "gate_status": (
                        "applied"
                        if gate_active
                        else "off"
                        if settings.partial_match_gate == "off"
                        else "dense_unavailable"
                    ),
                    "filtered_roots": len(gate_omissions),
                    "reply_seed_limit": min(seed_limit, tier.channel_candidates)
                    if gate_active
                    else 0,
                    "recovery_sources": recovery_source_count,
                    "recovered_user_originals": len(recovered_user_ids),
                    "selected_recovered_user_originals": sum(
                        item["unit_id"] in recovered_user_ids and "excerpt" not in item
                        for item in items
                    ),
                    "source_user_context": [
                        {
                            "anchor_unit_id": owner,
                            "original_ids": [item["unit_id"] for item in originals],
                        }
                        for owner, originals in recovered_user_context.items()
                    ],
                    "adjacent_user_context": settings.adjacent_user_context,
                    "adjacent_user_context_max_chars": settings.adjacent_user_context_max_chars,
                    "window_originals": len(window_original_ids & selected_ids),
                },
                "generation_id": generation_id,
                "executed_arms": list(arms),
                "executed_stages": [
                    name
                    for name in (
                        "fts",
                        "anchors",
                        "resource_page_lexical",
                        "embedding",
                        "dense",
                        "resource_page_dense",
                        "personal_evidence",
                        "lexical_relevance",
                        "related_user_fact",
                        "graph",
                        "temporal",
                        "rerank",
                        "resource_page_evidence",
                        "resource_page_decision",
                        "resource_page_reranker",
                        "resource_markdown_term_stats",
                        "resource_markdown_coverage",
                        "resource_markdown_passage_tail",
                        "resource_pdf_scope",
                        "resource_pdf_unit_tail",
                        "resource_page_companion",
                        "resource_navigation",
                        "resource_document_guidance",
                        "resource_neighbors",
                        "resource_context",
                        "source_user_originals",
                        "l2_source_expansion",
                        "local_context_selection",
                    )
                    if name in executed
                ],
                "omitted_stages": [
                    name
                    for name in ("graph", "temporal", "rerank")
                    if name not in executed and name not in degraded
                ],
                "degraded": sorted(set(degraded)),
                "readiness": index_state["readiness"],
                "partial": index_state["readiness"] != "ready" or bool(degraded),
                "generative_calls": 0,
                "context_budget": context_budget,
                "l2_source_expansion": l2_diagnostics,
                "temporal_stop": temporal_stop,
                "query_time": {
                    "status": time_status,
                    "expression": time_expression,
                    "basis": request.time_basis.value if request.time_basis else None,
                    "window": request.time_window.model_dump(mode="json")
                    if request.time_window
                    else None,
                },
                "usage": usage,
                "timing_ms": {**timing, "total": (time.monotonic() - started) * 1000},
            },
        }
        weights = arm_weights()
        rank_offsets = arm_rank_offsets()
        arm_positions = {
            name: {node_id: rank for rank, node_id in enumerate(dict.fromkeys(ids), 1)}
            for name, ids in arms.items()
        }
        fused = reciprocal_rank_fusion(
            tuple(arms.values()),
            rrf_k=self.config.search.rrf_k,
            weights=weights,
            rank_offsets=rank_offsets,
        )[: tier.fused_candidates]

        def contribution(name, weight, rank, offset):
            vote = {
                "arm": name,
                "rank": rank,
                "weight": weight,
                "score": weight / (self.config.search.rrf_k + rank + offset),
            }
            if offset:
                vote["effective_rank"] = rank + offset
            return vote

        fusion = [
            {
                "unit_id": candidate.node_id,
                "score": candidate.score,
                "contributions": [
                    contribution(
                        name,
                        weight,
                        arm_positions[name][candidate.node_id],
                        offsets.get(candidate.node_id, 0),
                    )
                    for name, weight, offsets in zip(arms, weights, rank_offsets, strict=True)
                    if candidate.node_id in arm_positions[name]
                ],
            }
            for candidate in fused
        ]
        decisions = {
            "query_hash": hashlib.sha256(request.query.encode()).hexdigest(),
            "options": request.model_dump(mode="json", exclude={"query"}),
            "generation_id": generation_id,
            "arms": {name: list(ids) for name, ids in arms.items()},
            "fusion": fusion,
            "rerank_scores": rerank_scores,
            **({"resource_page_order": list(resource_page_order)} if resource_page_order else {}),
            **(
                {"resource_rerank_ids": list(resource_rerank_ids)}
                if resource_rerank_ids is not None
                else {}
            ),
            "related_user_fact": related,
            "result_ids": [item["unit_id"] for item in items],
            **(
                {"ranked_page_unit_ids": list(dict.fromkeys(unit for _, unit in ranked_references))}
                if rank_pages
                else {}
            ),
            "l2_source_expansion": l2_diagnostics,
            "packing": {
                "context_budget": context_budget,
                "selected_ids": [item["unit_id"] for item in items],
                "budget_omissions": budget_omissions,
                "hydration_omissions": [
                    node_id
                    for node_id in final_ids
                    if node_id not in {row["unit_id"] for row in hydrated}
                ],
            },
            "diagnostics": result["diagnostics"],
        }
        _remaining(deadline)
        if not read(
            "record_trace", trace_id, initial_index_state["policy_epoch"], decisions, result
        ):
            raise RecallUnavailable("source policy changed before trace publication")
        result["trace_id"] = trace_id
        return result


def _remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("recall deadline exhausted")
    return remaining
