"""Source-guided text Resource retrieval through the recall service."""

from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from threading import Barrier, Event
from time import monotonic

import pytest
from psycopg.errors import QueryCanceled
from psycopg_pool import PoolTimeout
from test_query_time_recall import CONFIG as TEXT_CONFIG
from test_query_time_recall import DatedRepository, EmbeddingOnly

from oam.api.runtime import DatabaseRuntime
from oam.auth.credentials import AuthorizedUser
from oam.config import DecisionModelBinding, ModelBinding, ModelCapability
from oam.contracts.retain import RecallRequest
from oam.contracts.search import SearchRequest
from oam.models.decision import DecisionAnswer, DecisionResult
from oam.models.runtime import ModelOutputError, RerankResult, Usage
from oam.retrieval.context import assemble_context, context_token_count, render_context
from oam.retrieval.pdf_companion import PdfCompanionWork
from oam.retrieval.repository import RecallRepository
from oam.retrieval.resource_ranking import pdf_visual_agreement
from oam.retrieval.service import RecallService, RecallUnavailable

TEST_QUERY = "What is the binding clause?"
_text_embedding = TEXT_CONFIG.models.embedding
assert _text_embedding is not None
CONFIG = TEXT_CONFIG.model_copy(
    update={
        "models": TEXT_CONFIG.models.model_copy(
            update={
                "embedding": _text_embedding.model_copy(
                    update={
                        "capabilities": _text_embedding.capabilities
                        | {ModelCapability.IMAGE_EMBEDDINGS}
                    }
                )
            }
        )
    }
)


def resource(unit_id, source_id, ordinal, text):
    citation = {"source_id": source_id, "source_version": 1, "block": f"text:{ordinal}"}
    return {
        "unit_id": unit_id,
        "kind": "resource_passage",
        "origin": "evidence",
        "text": text,
        "citations": [citation],
        "location": citation,
        "time_evidence": [],
        "paths": [],
    }


class ResourceRepository(DatedRepository):
    expected_query = TEST_QUERY

    def __init__(self, mixed=False):
        super().__init__(None)
        self.rows = {
            "global": resource("global", "general", 0, "General discussion."),
            "rescue": resource("rescue", "focused", 6, "The binding clause."),
            "neighbor": resource("neighbor", "focused", 5, "The clause applies to the account."),
        }
        if mixed:
            self.rows["global"]["kind"] = "passage"
        self.trace = None
        self.document_calls = 0

    def lexical(self, query, limit):
        return [{"unit_id": "global"}]

    def dense(self, vector, limit):
        return [
            {
                "unit_id": "global",
                "kind": self.rows["global"]["kind"],
                "score": 0.8,
                "source_id": "general",
                "source_version": 1,
                "passage_id": "global",
            }
        ]

    def hydrate(self, unit_ids):
        return [self.rows[unit_id] for unit_id in unit_ids if unit_id in self.rows]

    def resource_document_rank(self, query, generation_id, limit):
        assert query == self.expected_query
        assert generation_id == "generation"
        self.document_calls += 1
        return ["focused"]

    def resource_clause_rank(self, query, generation_id, source_ids, limit):
        assert source_ids[0] == "focused"
        return {"focused": ["rescue"]}

    def resource_source_openings(self, unit_ids, generation_id):
        return {
            unit_id: (
                self.rows[unit_id]["citations"][0]["source_id"],
                "Opening material for ranking only.",
            )
            for unit_id in unit_ids
            if self.rows[unit_id]["kind"] == "resource_passage"
        }

    def resource_neighbors(self, unit_ids, generation_id):
        assert "rescue" in unit_ids
        return {"rescue": ["neighbor", "rescue"], "global": ["global"]}

    def resource_context_members(self, unit_ids, generation_id):
        return {}, set()

    def record_trace(self, trace_id, policy_epoch, decisions, result):
        self.trace = decisions
        return super().record_trace(trace_id, policy_epoch, decisions, result)


class Reranker(EmbeddingOnly):
    expected_query = TEST_QUERY

    def __init__(self):
        self.documents = ()

    def rerank(self, query, documents, *, timeout_seconds):
        assert query == self.expected_query
        self.documents = documents
        return RerankResult(
            scores=tuple(float("The binding clause." in body) for body in documents),
            usage=Usage(input_tokens=1, total_tokens=1),
        )


class ResourceService(RecallService):
    def __init__(self, *, guidance, mixed=False):
        search = CONFIG.search.model_copy(
            update={
                "resource_document_guidance": guidance,
                "normal": CONFIG.search.normal.model_copy(
                    update={"max_results": 1, "rerank_candidates": 3}
                ),
            }
        )
        model = ModelBinding(
            model="test-reranker",
            protocol="openai_compatible",
            endpoint_env="TEST_RERANK_ENDPOINT",
            capabilities=frozenset({"rerank"}),
        )
        settings = CONFIG.model_copy(
            update={
                "search": search,
                "models": CONFIG.models.model_copy(update={"reranker": model}),
            }
        )
        self.repo = ResourceRepository(mixed=mixed)
        super().__init__(settings, None, Reranker(), generation_id="generation")

    @contextmanager
    def _repository(self, authority, request, deadline, *, checkout_timeout=None):
        yield self.repo


def recall(service, mode="normal", chunks=True, allow_partial=False, query=TEST_QUERY):
    return service.search(
        object(),
        SearchRequest(
            query=query,
            recall_level=mode,
            include={"chunks": chunks},
            allow_partial=allow_partial,
        ),
    )


def test_text_only_embedding_skips_page_recall_on_an_existing_generation():
    service = ResourceService(guidance=False)
    service.config = service.config.model_copy(
        update={
            "resource": service.config.resource.model_copy(update={"enable_img_embedding": True}),
            "models": service.config.models.model_copy(
                update={"embedding": TEXT_CONFIG.models.embedding}
            ),
        }
    )
    service.repo.user_state = lambda: dict(
        DatedRepository.user_state(service.repo),
        index_generation_id="generation_resource_pages_v1",
    )

    result = recall(service)

    assert "General discussion." in result["context"]
    assert "resource_page_dense" not in result["diagnostics"]["executed_arms"]
    assert "resource_page_lexical" not in result["diagnostics"]["executed_arms"]


def test_layout_page_recall_can_read_projections_in_an_existing_generation():
    service = ResourceService(guidance=False)
    service.config = service.config.model_copy(
        update={
            "resource": service.config.resource.model_copy(
                update={"enable_img_embedding": True, "pdf_layout_text_grouping": True}
            )
        }
    )
    service.repo.user_state = lambda: dict(
        DatedRepository.user_state(service.repo), index_generation_id="existing-generation"
    )
    service.repo.resource_page_lexical = lambda *_: []
    service.repo.resource_page_dense = lambda *_, **_kwargs: []

    result = recall(service)

    assert "resource_page_dense" in result["diagnostics"]["timing_ms"]
    assert "General discussion." in result["context"]


def test_pdf_visual_agreement_uses_distinct_measured_pages_and_breaks_ties_by_page():
    scores = [(1, 0.9), (1, 0.85), (2, 0.8), (3, 0.7), (4, 0.6), (5, 0.5), (6, 0.5)]
    pages = [
        {"source_id": "report", "source_version": 1, "page": page, "image_score": score}
        for page, score in [*scores, (7, float("nan")), (8, None)]
    ]
    first_two = (("report", 1, 1), ("report", 1, 2))
    assert pdf_visual_agreement((*first_two, ("report", 1, 5)), list(reversed(pages)))
    assert not pdf_visual_agreement((*first_two, ("report", 1, 6)), pages)
    assert not pdf_visual_agreement((*first_two, ("report", 1, 3)), pages[:5])


@pytest.mark.parametrize(
    "failure", [None, TimeoutError, PermissionError, QueryCanceled, ModelOutputError]
)
@pytest.mark.parametrize("allow_partial", [False, True])
def test_resource_ranker_can_be_enabled_as_primary_without_decision_model(
    failure, allow_partial, caplog
):
    service = ResourceService(guidance=False)
    generation = "generation_resource_pages_v1"
    page_ids = ["page-1", "page-2", "page-3"]
    service.repo.rows = {
        node: resource(node, "report", index, f"Resource page {index}.")
        for index, node in enumerate(page_ids, 1)
    }
    service.repo.lexical = lambda *_: []
    service.repo.dense = lambda *_: []
    service.repo.user_state = lambda: dict(
        DatedRepository.user_state(service.repo), index_generation_id=generation
    )
    service.repo.resource_page_dense = lambda *_, **_kwargs: page_ids
    service.repo.resource_page_lexical = lambda *_: []
    service.repo.resource_page_evidence = lambda ids, _generation, **_kwargs: [
        {"unit_id": node, "kind": "text", "text": service.repo.rows[node]["text"]} for node in ids
    ]
    service.config = CONFIG.model_copy(
        update={
            "resource": CONFIG.resource.model_copy(
                update={"enable_img_embedding": True, "page_reranker_enabled": True}
            ),
            "models": CONFIG.models.model_copy(
                update={
                    "reranker": ModelBinding(
                        model="generic-ranker",
                        protocol="openai_compatible",
                        endpoint_env="RANK_URL",
                        capabilities=frozenset({"rerank"}),
                    )
                }
            ),
            "search": CONFIG.search.model_copy(
                update={"normal": CONFIG.search.normal.model_copy(update={"max_results": 3})}
            ),
        }
    )
    reranked = []

    class GenericReranker(EmbeddingOnly):
        def rerank(self, query, documents, *, timeout_seconds):
            reranked.append(documents)
            if failure is ModelOutputError:
                raise ModelOutputError(
                    "invalid response", usage=Usage(input_tokens=12, total_tokens=12)
                )
            if failure is not None:
                raise failure("ranking failed")
            return RerankResult(
                scores=(0.1, 0.9, 0.2), usage=Usage(input_tokens=12, total_tokens=12)
            )

    service.models = GenericReranker()
    if failure is not None and failure is not ModelOutputError:
        with pytest.raises(TimeoutError if failure is QueryCanceled else failure):
            recall(service, allow_partial=allow_partial)
        return
    if failure is ModelOutputError and not allow_partial:
        with pytest.raises(RecallUnavailable, match="resource_page_reranker"):
            recall(service)
        assert "oam.page_reranker trace_id=trace_" in caplog.text
        assert "outcome=invalid_response" in caplog.text and "total_tokens=12" in caplog.text
        return
    result = recall(service, allow_partial=allow_partial)

    assert reranked == [("Resource page 1.", "Resource page 2.", "Resource page 3.")]
    if failure:
        assert [item["unit_id"] for item in result["items"]] == page_ids
        assert result["diagnostics"]["usage"]["resource_page_reranker"]["input_tokens"] == 12
        assert result["diagnostics"]["degraded"] == ["resource_page_reranker"]
        return
    assert [item["unit_id"] for item in result["items"]] == ["page-2", "page-3", "page-1"]
    assert result["diagnostics"]["usage"]["resource_page_reranker"]["applied"] is True
    assert result["diagnostics"]["timing_ms"]["resource_page_reranker"] > 0


@pytest.mark.parametrize("pdf", [False, True], ids=["markdown", "pdf"])
def test_primary_page_reranker_orders_all_passages_of_ranked_references(pdf):
    service = ResourceService(guidance=False)
    generation = "generation_resource_pages_v1"
    service.repo.rows = {
        "a-first-extra": resource("a-first-extra", "a", 2, "Another passage from A."),
        "a-leader": resource("a-leader", "a", 1, "Page A."),
        "b-leader": resource("b-leader", "b", 0, "Page B."),
    }
    if pdf:
        for item in service.repo.rows.values():
            item["citations"][0]["page"] = 1
    service.repo.lexical = lambda *_: []
    service.repo.dense = lambda *_: [{"unit_id": "a-first-extra", "kind": "resource_passage"}]
    service.repo.user_state = lambda: dict(
        DatedRepository.user_state(service.repo), index_generation_id=generation
    )
    service.repo.resource_page_dense = lambda *_, **_kwargs: ["a-leader", "b-leader"]
    service.repo.resource_page_lexical = lambda *_: []
    service.repo.resource_page_evidence = lambda ids, _generation, **_kwargs: [
        {
            "unit_id": node,
            "kind": "image" if pdf else "text",
            "text": service.repo.rows[node]["text"],
        }
        for node in ids
    ]
    service.config = service.config.model_copy(
        update={
            "resource": service.config.resource.model_copy(
                update={
                    "enable_img_embedding": True,
                    "page_decision_enabled": False,
                    "page_reranker_enabled": True,
                }
            ),
            "search": service.config.search.model_copy(
                update={
                    "normal": service.config.search.normal.model_copy(update={"max_results": 3})
                }
            ),
        }
    )

    class PageReranker(EmbeddingOnly):
        def rerank(self, query, documents, *, timeout_seconds):
            return RerankResult(scores=(0.1, 0.9), usage=Usage(input_tokens=2))

    service.models = PageReranker()
    result = service.search(
        object(),
        RecallRequest(
            user_id="reader",
            query=TEST_QUERY,
            recall_level="normal",
            include={"ranked_pages": True},
        ),
    )

    assert [page["source_id"] for page in result["ranked_pages"]] == ["b", "a"]
    assert result["items"][0]["citations"][0]["source_id"] == "b"


def test_generic_resource_reranker_primary_orders_pdf_pages_by_extracted_text():
    service = ResourceService(guidance=False)
    generation = "generation_resource_pages_v1"
    page_ids = ["pdf-1", "pdf-2", "pdf-3"]
    service.repo.rows = {
        node: resource(node, "report", index, f"Extracted PDF text {index}.")
        for index, node in enumerate(page_ids, 1)
    }
    for index, node in enumerate(page_ids, 1):
        service.repo.rows[node]["citations"][0]["page"] = index
    service.repo.lexical = lambda *_: []
    service.repo.dense = lambda *_: []
    service.repo.user_state = lambda: dict(
        DatedRepository.user_state(service.repo), index_generation_id=generation
    )
    service.repo.resource_page_dense = lambda *_, **_kwargs: page_ids
    service.repo.resource_page_lexical = lambda *_: []
    service.repo.resource_page_evidence = lambda ids, _generation, **_kwargs: [
        {
            "unit_id": node,
            "kind": "image",
            "text": service.repo.rows[node]["text"],
            "source_id": "report",
            "source_version": 1,
            "page": page_ids.index(node) + 1,
        }
        for node in ids
    ]
    service.config = service.config.model_copy(
        update={
            "resource": service.config.resource.model_copy(
                update={"enable_img_embedding": True, "page_reranker_enabled": True}
            ),
            "search": service.config.search.model_copy(
                update={
                    "normal": service.config.search.normal.model_copy(update={"max_results": 3})
                }
            ),
        }
    )
    seen_documents = []

    class TextOnlyReranker(EmbeddingOnly):
        def rerank(self, query, documents, *, timeout_seconds):
            seen_documents.append(documents)
            return RerankResult(
                scores=(0.1, 0.9, 0.2), usage=Usage(input_tokens=12, total_tokens=12)
            )

    service.models = TextOnlyReranker()
    result = recall(service)

    assert seen_documents == [
        ("Extracted PDF text 1.", "Extracted PDF text 2.", "Extracted PDF text 3.")
    ]
    assert [item["citations"][0]["page"] for item in result["items"]] == [2, 3, 1]


def test_dashscope_resource_reranker_primary_sends_selected_pdf_images(monkeypatch):
    from oam.resources.originals import OriginalDescriptor

    service = ResourceService(guidance=False)
    generation = "generation_resource_pages_v1"
    page_ids = ["pdf-1", "pdf-2", "pdf-3"]
    service.repo.rows = {
        node: resource(node, "report", index, f"Extracted PDF text {index}.")
        for index, node in enumerate(page_ids, 1)
    }
    for index, node in enumerate(page_ids, 1):
        service.repo.rows[node]["citations"][0]["page"] = index
    service.repo.lexical = lambda *_: []
    service.repo.dense = lambda *_: []
    service.repo.user_state = lambda: dict(
        DatedRepository.user_state(service.repo), index_generation_id=generation
    )
    service.repo.resource_page_dense = lambda *_, **_kwargs: page_ids
    service.repo.resource_page_lexical = lambda *_: []
    service.repo.resource_page_evidence = lambda ids, _generation, **_kwargs: [
        {
            "unit_id": node,
            "kind": "image",
            "text": service.repo.rows[node]["text"],
            "source_id": "report",
            "source_version": 1,
            "page": page_ids.index(node) + 1,
            "filename": "report.pdf",
        }
        for node in ids
    ]
    original = OriginalDescriptor.from_bytes("application/pdf", b"original PDF bytes")
    service.repo.resource_pdf_original = lambda source_id, source_version: original
    rendered = []

    def render(descriptor, pages, limits, *, timeout_seconds):
        assert descriptor is original
        assert timeout_seconds > 0
        rendered.append(tuple(pages))
        return {page: b"\xff\xd8JPG" for page in pages}

    monkeypatch.setattr("oam.retrieval.service.render_rerank_pages", render)
    service.config = service.config.model_copy(
        update={
            "resource": service.config.resource.model_copy(
                update={
                    "enable_img_embedding": True,
                    "page_decision_enabled": False,
                    "page_reranker_enabled": True,
                    "page_reranker_mode": "text_image",
                }
            ),
            "models": service.config.models.model_copy(
                update={
                    "reranker": ModelBinding(
                        model="native-vl-ranker",
                        protocol="dashscope_rerank",
                        endpoint_env="RANK_URL",
                        capabilities=frozenset({"rerank"}),
                    )
                }
            ),
            "search": service.config.search.model_copy(
                update={
                    "normal": service.config.search.normal.model_copy(update={"max_results": 3})
                }
            ),
        }
    )
    reranked = []

    class NativeReranker(EmbeddingOnly):
        def rerank(self, query, documents, *, timeout_seconds, images=None):
            reranked.append((documents, images))
            return RerankResult(
                scores=(0.1, 0.9, 0.2),
                usage=Usage(input_tokens=12, image_tokens=2, total_tokens=14),
            )

    service.models = NativeReranker()
    result = recall(service)

    assert rendered == [(1, 2, 3)]
    assert reranked[0][0] == tuple(f"Extracted PDF text {i}." for i in range(1, 4))
    assert all(image.startswith("data:image/jpeg;base64,") for image in reranked[0][1])
    assert [item["citations"][0]["page"] for item in result["items"]] == [2, 3, 1]


def test_resource_decision_switch_disables_pdf_scope_decisions():
    service = ResourceService(guidance=False)
    generation = "generation_resource_pages_v1"
    page_ids = ["pdf-1", "pdf-2", "pdf-3"]
    service.repo.rows = {
        node: resource(node, "report", index, f"Extracted PDF text {index}.")
        for index, node in enumerate(page_ids, 1)
    }
    for index, node in enumerate(page_ids, 1):
        service.repo.rows[node]["citations"][0]["page"] = index
    service.repo.lexical = lambda *_: []
    service.repo.dense = lambda *_: []
    service.repo.user_state = lambda: dict(
        DatedRepository.user_state(service.repo), index_generation_id=generation
    )
    service.repo.resource_page_dense = lambda *_, **_kwargs: page_ids
    service.repo.resource_page_lexical = lambda *_: []
    service.repo.resource_page_evidence = lambda ids, _generation, **_kwargs: [
        {
            "unit_id": node,
            "kind": "image",
            "text": service.repo.rows[node]["text"],
            "source_id": "report",
            "source_version": 1,
            "page": page_ids.index(node) + 1,
            "filename": "report.pdf",
        }
        for node in ids
    ]
    service.config = service.config.model_copy(
        update={
            "resource": service.config.resource.model_copy(
                update={
                    "enable_img_embedding": True,
                    "page_decision_enabled": False,
                    "page_reranker_enabled": True,
                }
            ),
            "search": service.config.search.model_copy(
                update={
                    "normal": service.config.search.normal.model_copy(update={"max_results": 3})
                }
            ),
        }
    )

    class NoDecisionModel(EmbeddingOnly):
        def decide(self, *args, **kwargs):
            pytest.fail("disabled Resource decision ranking must not call the decision model")

        def rerank(self, query, documents, *, timeout_seconds):
            return RerankResult(
                scores=(0.1, 0.9, 0.2), usage=Usage(input_tokens=12, total_tokens=12)
            )

    service.models = NoDecisionModel()

    result = recall(service)

    assert [item["citations"][0]["page"] for item in result["items"]] == [2, 3, 1]
    assert "resource_pdf_scope" not in result["diagnostics"]["usage"]


@pytest.mark.parametrize("decision_enabled", [False, True])
def test_resource_page_switches_skip_general_reranking(decision_enabled):
    service = ResourceService(guidance=False)
    generation = "generation_resource_pages_v1"
    page_ids = ["page-1", "page-2", "page-3"]
    service.repo.rows = {
        node: resource(node, "report", index, f"Resource page {index}.")
        for index, node in enumerate(page_ids, 1)
    }
    service.repo.lexical = lambda *_: []
    service.repo.dense = lambda *_: []
    service.repo.user_state = lambda: dict(
        DatedRepository.user_state(service.repo), index_generation_id=generation
    )
    service.repo.resource_page_dense = lambda *_, **_kwargs: page_ids
    service.repo.resource_page_lexical = lambda *_: []
    service.repo.resource_page_evidence = lambda ids, _generation, **_kwargs: [
        {"unit_id": node, "kind": "text", "text": service.repo.rows[node]["text"]} for node in ids
    ]
    service.config = service.config.model_copy(
        update={
            "resource": service.config.resource.model_copy(
                update={
                    "enable_img_embedding": True,
                    "page_decision_enabled": decision_enabled,
                    "page_reranker_enabled": False,
                }
            ),
            "models": service.config.models.model_copy(
                update={
                    "decision": DecisionModelBinding(
                        enabled=True, model_env="DECISION", endpoint_env="URL", api_key_env="KEY"
                    )
                }
            ),
            "search": service.config.search.model_copy(
                update={
                    "normal": service.config.search.normal.model_copy(update={"max_results": 3})
                }
            ),
        }
    )

    class DisabledDecision(EmbeddingOnly):
        decision_configured = True

        def decide(self, state, questions, *, timeout_seconds):
            assert decision_enabled
            return DecisionResult(
                answers={node: DecisionAnswer(type="noul", noul=0.5) for node in questions},
                usage=Usage(input_tokens=3),
            )

        def rerank(self, *args, **kwargs):
            pytest.fail("Resource page reranking is disabled even with a general binding")

    service.models = DisabledDecision()

    result = recall(service)

    assert [item["unit_id"] for item in result["items"]] == page_ids
    assert (
        "resource_page_decision" in result["diagnostics"]["executed_stages"]
    ) == decision_enabled


def test_resource_reranker_switch_off_preserves_general_reranking():
    service = ResourceService(guidance=False)
    service.config = service.config.model_copy(
        update={
            "resource": service.config.resource.model_copy(
                update={"enable_img_embedding": False, "page_reranker_enabled": False}
            )
        }
    )
    calls = []

    class GeneralReranker(EmbeddingOnly):
        def rerank(self, query, documents, *, timeout_seconds):
            calls.append(documents)
            return RerankResult(scores=(0.1,), usage=Usage(input_tokens=1, total_tokens=1))

    service.models = GeneralReranker()
    result = recall(service)

    assert calls == [("General discussion.",)]
    assert "resource_page_reranker" not in result["diagnostics"]["usage"]


@pytest.mark.parametrize("protocol", ["openai_compatible", "dashscope_rerank"])
def test_resource_text_companion_is_wired_by_the_database_runtime(protocol):
    from psycopg_pool import ConnectionPool

    config = CONFIG.model_copy(
        update={
            "resource": CONFIG.resource.model_copy(
                update={"enable_img_embedding": True, "page_reranker_enabled": True}
            ),
            "models": CONFIG.models.model_copy(
                update={
                    "reranker": ModelBinding(
                        model="text-ranker",
                        protocol=protocol,
                        endpoint_env="RANK_URL",
                        capabilities=frozenset({"rerank"}),
                    )
                }
            ),
        }
    )
    runtime = DatabaseRuntime(
        config, ConnectionPool("postgresql://unused.invalid/postgres", open=False), models=object()
    )
    try:
        assert runtime._pdf_companions is not None
        accepted = runtime._pdf_companions.submit(lambda: "completed")
        assert accepted is not None and accepted.result(timeout=1) == "completed"
    finally:
        runtime.close()
    assert runtime._pdf_companions.submit(lambda: "closed") is None


@pytest.mark.parametrize("pdf", [False, True], ids=["markdown", "pdf"])
def test_ranked_pages_keep_the_same_order_and_extend_evidence(pdf):
    service = ResourceService(guidance=False)
    generation = "generation_resource_pages_v1"
    ids = tuple(f"page-{number}" for number in range(1, 13))
    service.repo.rows = {
        node: resource(
            node, "annual-report" if pdf else node, number, f"Page {number}." + " clause" * 1440
        )
        for number, node in enumerate(ids, 1)
    }
    if pdf:
        for page, item in enumerate(service.repo.rows.values(), 1):
            item["citations"][0]["page"] = page
    service.repo.lexical = lambda *_: []
    service.repo.dense = lambda *_: []
    service.repo.user_state = lambda: dict(
        DatedRepository.user_state(service.repo), index_generation_id=generation
    )
    service.repo.resource_page_dense = lambda *_, **_kwargs: list(ids)
    service.repo.resource_page_lexical = lambda *_: []
    service.repo.resource_markdown_term_stats = lambda *_: (len(ids), {})
    service.repo.resource_page_evidence = lambda nodes, _generation, **_kwargs: [
        {
            "unit_id": node,
            "kind": "image" if pdf else "text",
            "text": service.repo.rows[node]["text"],
            "source_id": "annual-report" if pdf else node,
            "source_version": 1,
            **(
                {"page": ids.index(node) + 1, "filename": "annual-report.pdf", "unit_score": 0.5}
                if pdf
                else {}
            ),
        }
        for node in nodes
    ]
    decision = DecisionModelBinding(
        enabled=True, model_env="DECISION", endpoint_env="URL", api_key_env="KEY"
    )
    service.config = CONFIG.model_copy(
        update={
            "resource": CONFIG.resource.model_copy(update={"enable_img_embedding": True}),
            "models": CONFIG.models.model_copy(update={"decision": decision}),
        }
    )
    scope_inputs = []

    class PrimaryOrder(EmbeddingOnly):
        decision_configured = True

        def decide(self, state, questions, *, timeout_seconds):
            if any(question.type == "score" for question in questions.values()):
                scope_inputs.append(tuple(questions))
                answers = {
                    node: DecisionAnswer(type="score", score=2.0)
                    if question.type == "score"
                    else DecisionAnswer(
                        type="choice",
                        choice="conflict" if node == "scope-page-2" else "compatible",
                        probabilities={"conflict": float(node == "scope-page-2")},
                    )
                    for node, question in questions.items()
                }
            else:
                answers = {
                    node: DecisionAnswer(type="noul", noul=1.0 - ids.index(node) / len(ids))
                    for node in questions
                }
            return DecisionResult(answers=answers, usage=Usage(input_tokens=1))

    service.models = PrimaryOrder()

    def search(*, chunks=True, **overrides):
        return service.search(
            object(),
            RecallRequest(
                user_id="reader",
                query=TEST_QUERY,
                recall_level="normal",
                include={"ranked_pages": True, "chunks": chunks},
                overrides=overrides,
            ),
        )

    default = search()
    expanded = search(context_max_tokens=16000)
    references_only = search(chunks=False)
    expected = (
        [
            {"source_id": "annual-report", "source_version": 1, "page": page}
            for page in (1, 3, 4, 5, 6, 7, 8, 9, 10, 2, 11, 12)
        ]
        if pdf
        else [{"source_id": node, "source_version": 1} for node in ids]
    )
    assert default["ranked_pages"] == expanded["ranked_pages"] == references_only["ranked_pages"]
    assert default["ranked_pages"] == expected
    assert not references_only["items"]
    assert expanded["items"][: len(default["items"])] == default["items"]
    assert 0 < len(default["items"]) < 10
    assert len(expanded["items"]) > len(default["items"])
    for result, limit in ((default, 8000), (expanded, 16000)):
        assert result["diagnostics"]["context_budget"]["limit"] == limit
        assert result["context"] == render_context(result["items"])
        assert result["context_tokens"] == context_token_count(result["context"]) <= limit
    if pdf:
        assert len(scope_inputs) == 3 and all(inputs == scope_inputs[0] for inputs in scope_inputs)
    assert "ranked_pages" not in recall(service)


def test_reranked_rescue_outside_fusion_reaches_native_context_with_eligible_neighbor():
    service = ResourceService(guidance=True)
    result = recall(service)
    assert service.repo.document_calls == 1
    assert service.models.documents[1] == (
        "Source opening: Opening material for ranking only.\nPassage: The binding clause."
    )
    assert [v["unit_id"] for v in result["items"]] == ["rescue"]
    assert result["items"][0]["text"] == (
        "The clause applies to the account.\n\nThe binding clause."
    )
    assert [c["block"] for c in result["items"][0]["citations"]] == ["text:5", "text:6"]
    assert "Opening material" not in result["context"]
    assert result["context_tokens"] == context_token_count(result["context"])
    assert "resource_neighbors" in result["diagnostics"]["executed_stages"]
    assert result["diagnostics"]["timing_ms"]["resource_document_rank"] >= 0
    assert [row["unit_id"] for row in service.repo.trace["fusion"]] == ["global"]
    assert service.repo.trace["resource_rerank_ids"] == ["global", "rescue"]
    assert result["items"][0]["paths"][0]["nodes"] == ["neighbor", "rescue"]


@pytest.mark.parametrize(
    ("guidance", "mode", "chunks", "mixed"),
    [
        (False, "normal", True, False),
        (True, "fast", True, False),
        (True, "deep", True, False),
        (True, "normal", False, False),
        (True, "normal", True, True),
    ],
)
def test_other_recall_paths_do_not_fetch_document_candidates(guidance, mode, chunks, mixed):
    service = ResourceService(guidance=guidance, mixed=mixed)
    result = recall(service, mode, chunks)
    assert service.repo.document_calls == 0
    assert all(v["unit_id"] != "rescue" for v in result["items"])
    assert "resource_rerank_ids" not in service.repo.trace
    if mode == "fast":
        assert not service.models.documents


@pytest.mark.parametrize("mode", ["fast", "normal", "deep"])
def test_text_context_spends_only_spare_tokens_and_preserves_split_words(mode):
    service = ResourceService(guidance=False)
    service.repo.rows = {
        "before": resource("before", "general", 0, "Non"),
        "global": resource("global", "general", 1, "refundable."),
        "after": resource("after", "general", 2, " Except for delays."),
    }
    service.repo.resource_context_members = lambda *_: (
        {"global": ["before", "global", "after"]},
        set(),
    )

    def search(**overrides):
        return service.search(
            object(),
            RecallRequest(
                user_id="reader", query=TEST_QUERY, recall_level=mode, overrides=overrides
            ),
        )

    expanded = search()
    (hit,) = expanded["items"]
    assert hit["text"] == "Nonrefundable. Except for delays."
    assert [c["block"] for c in hit["citations"]] == ["text:0", "text:1", "text:2"]
    assert [path["nodes"] for path in hit["paths"] if path["arm"] == "resource_window"] == [
        ["before", "global", "after"]
    ]
    exact = context_token_count(expanded["context"])
    assert search(context_max_tokens=exact)["context"] == expanded["context"]
    smaller = search(context_max_tokens=exact - 1)
    assert smaller["items"][0]["text"] == "Nonrefundable."
    assert smaller["context_tokens"] <= exact - 1
    service.repo.rows["before"]["time_evidence"] = [{"role": "created", "at": "2026-01-01"}]
    assert search()["items"][0]["text"] == "refundable. Except for delays."


def test_pdf_context_respects_ranked_hits_and_declines_a_partial_page():
    service = ResourceService(guidance=False)
    service.repo.rows = {
        "global": resource("global", "book", 0, "Part "),
        "middle": resource("middle", "book", 1, "one. "),
        "last": resource("last", "book", 2, "Part two."),
        "other": resource("other", "report", 0, "Different document."),
    }
    for node, start in (("global", 0), ("middle", 5), ("last", 10)):
        hit = service.repo.rows[node]
        end = start + len(hit["text"])
        hit["citations"][0].update(
            page=2, block=f"pdf:page:0002:span:{start}:{end}", start=start, end=end
        )
    service.repo.dense = lambda *_: [
        {"unit_id": node, "kind": "resource_passage"} for node in ("global", "other", "last")
    ]
    service.repo.resource_context_members = lambda *_: (
        {"global": ["global", "middle", "last"]},
        set(),
    )

    def search(**overrides):
        return service.search(
            object(),
            RecallRequest(
                user_id="reader", query=TEST_QUERY, recall_level="fast", overrides=overrides
            ),
        )

    expanded = search()
    assert [item["text"] for item in expanded["items"]] == [
        "Part one. ",
        "Different document.",
        "Part two.",
    ]
    assert expanded["context"].count("Part two.") == 1
    tight = search(context_max_tokens=expanded["context_tokens"] - 1)
    assert [item["text"] for item in tight["items"]] == [
        "Part ",
        "Different document.",
        "Part two.",
    ]
    single = search(max_results=1)
    assert single["items"][0]["text"] == "Part one. Part two."
    assert "last" not in single["diagnostics"]["context_budget"]["omitted_ids"]
    fallback = search(max_results=1, context_max_tokens=single["context_tokens"] - 1)
    assert fallback["items"][0]["text"] == "Part "
    ranked = service.search(
        object(),
        RecallRequest(
            user_id="reader",
            query=TEST_QUERY,
            recall_level="normal",
            include={"ranked_pages": True},
            overrides={"max_results": 1},
        ),
    )
    assert ranked["ranked_pages"] == [{"source_id": "book", "source_version": 1, "page": 2}]
    assert ranked["items"][0]["text"] == "Part one. Part two."


def test_overlapping_text_windows_use_the_shared_passage_once_and_preserve_rank():
    service = ResourceService(guidance=False)
    service.repo.rows = {
        "global": resource("global", "general", 0, "First. "),
        "middle": resource("middle", "general", 1, "Shared exception. "),
        "last": resource("last", "general", 2, "Last."),
    }
    service.repo.dense = lambda *_: [
        {"unit_id": node, "kind": "resource_passage"} for node in ("global", "last")
    ]
    service.repo.resource_context_members = lambda *_: (
        {"global": ["global", "middle"], "last": ["middle", "last"]},
        set(),
    )
    result = recall(service, "fast")
    assert [hit["text"] for hit in result["items"]] == ["First. Shared exception. ", "Last."]
    assert result["context"].count("Shared exception.") == 1


def test_library_context_preserves_the_seed_on_partial_lookup_failure():
    service = ResourceService(guidance=False)

    def unavailable(*_args):
        raise RuntimeError("unavailable")

    service.repo.resource_context_members = unavailable
    result = recall(service, allow_partial=True)
    assert "General discussion." in result["context"]
    assert "resource_context" in result["diagnostics"]["degraded"]
    assert not recall(service, chunks=False)["items"]
    service.repo.rows["global"]["citations"][0].update(
        block="pdf:page:0001:image", content_kind="image", page=1
    )
    assert "resource_context" not in recall(service)["diagnostics"]["executed_stages"]


def test_resource_window_falls_back_to_seed_when_complete_window_does_not_fit():
    seed = resource("seed", "doc", 1, "Small binding clause.")
    neighbor = resource("neighbor", "doc", 0, "Too long. " * 500)
    budget = context_token_count(render_context([seed]))
    items, _, _, _ = assemble_context(
        [seed],
        [],
        context_max_tokens=budget,
        include_chunks=True,
        max_results=5,
        resource_windows={"seed": [neighbor, seed]},
    )
    assert items == [seed]


@pytest.mark.parametrize(
    ("max_results", "expected", "omitted"),
    [(1, ["first"], ["second"]), (2, ["first", "second"], [])],
)
def test_resource_windows_keep_earlier_results_and_share_cap(max_results, expected, omitted):
    first = resource("first", "doc-a", 0, "First seed.")
    first_neighbor = resource("first-neighbor", "doc-a", 1, "First continuation.")
    second = resource("second", "doc-b", 0, "Second seed.")
    second_neighbor = resource("second-neighbor", "doc-b", 1, "Second continuation.")
    items, omissions, _, _ = assemble_context(
        [first, second],
        [],
        context_max_tokens=4096,
        include_chunks=True,
        max_results=max_results,
        resource_windows={"first": [first, first_neighbor], "second": [second, second_neighbor]},
    )
    assert [item["unit_id"] for item in items] == expected
    assert [len(item["citations"]) for item in items] == [2] * len(expected)
    assert omissions == omitted


def test_resource_window_keeps_distinct_passage_time_evidence_separate():
    service = ResourceService(guidance=True)
    service.repo.rows["neighbor"]["time_evidence"] = [{"basis": "event", "start": "2024-01-01"}]
    result = recall(service)
    assert result["items"][0]["text"] == "The binding clause."
    assert [c["block"] for c in result["items"][0]["citations"]] == ["text:6"]


def test_resource_window_stops_at_a_gap_in_eligible_passages():
    seed = resource("seed", "doc", 4, "The marked clause.")
    earlier = resource("earlier", "doc", 2, "Earlier text across the gap.")
    following = resource("following", "doc", 5, "The next paragraph.")
    later = resource("later", "doc", 6, "Its continuation.")
    items, _, _, _ = assemble_context(
        [seed],
        [],
        context_max_tokens=4096,
        include_chunks=True,
        max_results=5,
        resource_windows={"seed": [earlier, seed, following, later]},
    )
    assert items[0]["text"] == "The marked clause.\n\nThe next paragraph.\n\nIts continuation."
    assert [c["block"] for c in items[0]["citations"]] == ["text:4", "text:5", "text:6"]


def test_neighbor_lookup_failure_keeps_seed_in_partial_recall(monkeypatch):
    service = ResourceService(guidance=True)

    def fail_lookup(*_args):
        raise RuntimeError("unavailable")

    monkeypatch.setattr(service.repo, "resource_neighbors", fail_lookup)
    result = recall(service, allow_partial=True)
    assert result["items"][0]["text"] == "The binding clause."
    assert "resource_neighbors" in result["diagnostics"]["degraded"]


@pytest.mark.parametrize(
    ("page_failure", "allow_partial"),
    [(None, False), (RuntimeError, True), (RuntimeError, False), (TimeoutError, True)],
)
def test_native_page_bm25_overlaps_fts_and_preserves_dense_citation_leaders(
    page_failure, allow_partial
):
    service = ResourceService(guidance=False)
    # Enable the pooled path while the in-memory repository supplies search data.
    service.pool = object()
    generation = "generation_resource_pages_v1"
    service.config = service.config.model_copy(
        update={
            "resource": service.config.resource.model_copy(update={"enable_img_embedding": True}),
            "models": service.config.models.model_copy(update={"reranker": None}),
        }
    )
    service.repo.user_state = lambda: dict(
        DatedRepository.user_state(service.repo), index_generation_id=generation
    )
    overlap = Barrier(2, timeout=1)
    page_finished = Event()

    def lexical(query, limit):
        assert query == TEST_QUERY
        overlap.wait()
        return [{"unit_id": "global"}]

    def page_lexical(query, page_generation, limit):
        assert (query, page_generation) == (TEST_QUERY, generation)
        overlap.wait()
        page_finished.set()
        if page_failure is not None:
            raise page_failure("page BM25 unavailable")
        return ["rescue", "global"]

    def page_dense(vector, page_generation, limit, *, lexical_ids):
        assert page_finished.is_set()
        assert lexical_ids == (("global",) if page_failure else ("rescue", "global"))
        return ["rescue"]

    service.repo.lexical = lexical
    service.repo.resource_page_lexical = page_lexical
    service.repo.resource_page_dense = page_dense

    if page_failure is TimeoutError or (page_failure is RuntimeError and not allow_partial):
        error = TimeoutError if page_failure is TimeoutError else RecallUnavailable
        with pytest.raises(error):
            recall(service, allow_partial=allow_partial)
        assert page_finished.is_set()
        assert service.repo.trace is None
        return

    result = recall(service, allow_partial=allow_partial)

    assert service.repo.trace["arms"]["lexical"] == ["global"]
    assert service.repo.trace["arms"]["resource_page_dense"] == ["rescue"]
    if page_failure:
        assert result["diagnostics"]["degraded"] == ["resource_page_lexical"]
        assert "resource_page_lexical" not in service.repo.trace["arms"]
        return
    assert service.repo.trace["arms"]["resource_page_lexical"] == ["rescue", "global"]
    assert result["items"][0]["citations"][0]["source_id"] == "general"
    assert "General discussion." in result["context"]


@pytest.mark.parametrize("prefetch", ["ready", "changed", "projection_changed", "checkout_timeout"])
def test_native_page_vector_prefetch_overlaps_lexical_and_uses_current_leader(prefetch):
    service = ResourceService(guidance=False)
    service.pool = object()
    generation = "generation_resource_pages_v1"
    service.config = service.config.model_copy(
        update={
            "resource": service.config.resource.model_copy(update={"enable_img_embedding": True}),
            "models": service.config.models.model_copy(update={"reranker": None}),
        }
    )
    service.repo.user_state = lambda: dict(
        DatedRepository.user_state(service.repo), index_generation_id=generation, accepted_seq=1
    )
    started = Event()
    finished = Event()
    sequential_reads = []
    revision = [generation, 0, 1, 1, 1]

    def lexical(query, page_generation, limit):
        assert started.wait(1), "vector retrieval must start while lexical retrieval is pending"
        return ["rescue", "global"]

    def page_groups(vector, page_generation, limit):
        try:
            started.set()
            if prefetch == "checkout_timeout":
                raise PoolTimeout("no spare page-vector connection")
            return revision, [["neighbor", "rescue"], ["global"]]
        finally:
            finished.set()

    def current_revision():
        if prefetch == "changed":
            return [generation, 0, 2, 2, 2]
        if prefetch == "projection_changed":
            return [generation, 0, 1, 1, 2]
        return revision

    def sequential(vector, page_generation, limit, *, lexical_ids):
        assert lexical_ids == ("rescue", "global")
        sequential_reads.append(lexical_ids)
        return ["global"]

    service.repo.resource_page_lexical = lexical
    service.repo.resource_page_dense_groups = page_groups
    service.repo.resource_page_revision = current_revision
    service.repo.resource_page_dense = sequential
    recall(service)

    assert finished.is_set()
    if prefetch == "ready":
        assert not sequential_reads
        assert service.repo.trace["arms"]["resource_page_dense"] == ["rescue", "global"]
    else:
        assert len(sequential_reads) == 1
        assert service.repo.trace["arms"]["resource_page_dense"] == ["global"]


@pytest.mark.parametrize("previous_setting", ["on", "off"])
def test_page_bm25_planner_setting_is_restored_after_read(monkeypatch, previous_setting):
    class Connection:
        def __init__(self):
            self.nestloop = previous_setting

        def execute(self, statement, parameters=()):
            if statement == "SHOW enable_nestloop":
                return self
            if statement == "SET LOCAL enable_nestloop = off":
                self.nestloop = "off"
            if statement == "SELECT set_config('enable_nestloop',%s,true)":
                self.nestloop = parameters[0]
            return self

        def fetchone(self):
            return (self.nestloop,)

    connection = Connection()

    def execute(repository, sql, parameters):
        assert repository.connection.nestloop == "off"
        return [{"unit_id": "rescue"}]

    monkeypatch.setattr(RecallRepository, "_execute", execute)
    authority = AuthorizedUser("key", "tenant", "reader", "scope", frozenset({"memory:read"}))
    repository = RecallRepository(connection, authority, CONFIG, deadline=monotonic() + 2)

    assert repository.resource_page_lexical(TEST_QUERY, "generation", 2) == ["rescue"]
    assert connection.nestloop == previous_setting


@pytest.mark.parametrize(
    ("kind", "count", "groups"), [("text", 64, 4), ("image", 64, 2), ("image", 32, 1)]
)
def test_complete_pages_share_balanced_concurrent_decision_requests(kind, count, groups):
    service = ResourceService(guidance=False)
    pages = [{"unit_id": str(i), "kind": kind, "text": "equal size"} for i in range(count)]
    overlap = Barrier(groups, timeout=3)
    received = []

    class PageDecisions:
        def decide(self, state, questions, *, timeout_seconds):
            received.append(list(questions))
            assert state == TEST_QUERY
            if len(questions) == count // groups:
                overlap.wait()
            return DecisionResult(
                answers={key: DecisionAnswer(type="noul", noul=0.5) for key in questions},
                usage=Usage(input_tokens=len(questions)),
            )

    service.models = PageDecisions()
    meters = []
    scores, _ = service._rank_resource_pages(TEST_QUERY, pages, monotonic() + 6, meters)
    assert sorted(len(batch) for batch in received) == [count // groups] * groups
    assert sorted(key for batch in received for key in batch) == sorted(scores)
    assert list(scores) == [p["unit_id"] for p in pages]
    assert len(meters) == groups and sum(m["input_tokens"] for m in meters) == count


def test_mixed_page_batches_drain_and_meter_under_the_shared_worker_limit(monkeypatch):
    service = ResourceService(guidance=False)
    groups = {"text": 8, "image": 33}
    pages = [
        {
            "unit_id": f"{kind}-{index}",
            "kind": kind,
            "text": "a long passage " * 64 if index < 2 else "short",
        }
        for kind, count in groups.items()
        for index in range(count)
    ]
    text_overlap = Barrier(4, timeout=3)
    received = []

    def executor(*, max_workers, thread_name_prefix):
        assert max_workers == 4
        return ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix=thread_name_prefix)

    class PageDecisions:
        def decide(self, state, questions, *, timeout_seconds):
            keys = tuple(questions)
            received.append(keys)
            if keys[0].startswith("text-"):
                text_overlap.wait()
                if "text-0" in keys:
                    raise ValueError("invalid page decision")
            return DecisionResult(
                answers={key: DecisionAnswer(type="noul", noul=0.5) for key in keys},
                usage=Usage(input_tokens=len(keys)),
            )

    service.models = PageDecisions()
    monkeypatch.setattr("oam.retrieval.service.ThreadPoolExecutor", executor)
    meters = []
    with pytest.raises(ValueError, match="invalid page decision"):
        service._rank_resource_pages(TEST_QUERY, pages, monotonic() + 6, meters)
    assert len(received) == len(meters) == 6
    assert sum(m["outcome"] == "success" for m in meters) == 5
    assert sorted(key for batch in received for key in batch) == sorted(p["unit_id"] for p in pages)
    for kind in groups:
        batches = [keys for keys in received if keys[0].startswith(kind + "-")]
        assert all(all(k.startswith(kind + "-") for k in keys) for keys in batches)
        assert all(not {f"{kind}-0", f"{kind}-1"}.issubset(keys) for keys in batches)


@pytest.mark.parametrize(
    ("include_pdf", "failed_batch"), [(False, False), (True, False), (True, True)]
)
def test_page_decision_batches_markdown_and_preserves_other_origins(
    monkeypatch, include_pdf, failed_batch
):
    service = ResourceService(guidance=False, mixed=True)
    service.repo.rows["global"].update(origin="memory", locator={})
    # Separate documents let all three native pages reach the packer.
    service.repo.rows["neighbor"]["citations"][0]["source_id"] = "third"
    service.repo.rows["filler"] = resource("filler", "short", 0, "A short note.")
    page_ids = ("rescue", "neighbor", "filler")
    if include_pdf:
        service.repo.rows["pdf"] = resource("pdf", "report", 0, "An older report.")
        service.repo.rows["pdf"]["citations"][0]["page"] = 1
        page_ids += ("pdf",)
    generation = "generation_resource_pages_v1"
    monkeypatch.setattr(
        service.repo,
        "user_state",
        lambda: dict(DatedRepository.user_state(service.repo), index_generation_id=generation),
    )
    service.repo.resource_page_dense = lambda *_, **_kwargs: list(page_ids)
    service.repo.resource_page_lexical = lambda *_: []
    service.repo.source_user_passage_ids = lambda *_: []
    service.repo.resource_page_evidence = lambda ids, _generation, **_kwargs: [
        {
            "unit_id": node,
            "kind": "image" if node == "pdf" else "text",
            "text": f"Complete page for {node}.",
        }
        for node in ids
    ]
    decision = DecisionModelBinding(
        enabled=True, model_env="DECISION", endpoint_env="URL", api_key_env="KEY"
    )
    service.config = CONFIG.model_copy(
        update={
            "resource": CONFIG.resource.model_copy(update={"enable_img_embedding": True}),
            "models": CONFIG.models.model_copy(update={"decision": decision}),
        }
    )
    ready = Barrier(len(page_ids), timeout=3)

    class DecisionOnly(EmbeddingOnly):
        decision_configured = True

        def decide(self, state, questions, *, timeout_seconds):
            [node] = questions
            assert state == TEST_QUERY
            assert questions[node].instructions.endswith(f"\n\nComplete page for {node}.")
            ready.wait()
            if failed_batch and node == "pdf":
                raise ValueError("provider did not return a page score")
            probability = {"rescue": 0.2, "neighbor": 0.5, "filler": 0.8, "pdf": 0.3}[node]
            return DecisionResult(
                answers={node: DecisionAnswer(type="noul", noul=probability)},
                usage=Usage(input_tokens=5),
            )

    service.models = DecisionOnly()
    result = recall(service, allow_partial=failed_batch)
    expected = ["global", "filler", "neighbor", "rescue"]
    if failed_batch:
        expected = ["global", *page_ids]
        assert "resource_page_decision" in result["diagnostics"]["degraded"]
    elif include_pdf:
        expected.insert(3, "pdf")
    assert [item["unit_id"] for item in result["items"]] == expected
    meters = result["diagnostics"]["usage"]["resource_page_decision"]
    assert len(meters) == len(page_ids)
    assert sum(row.get("input_tokens") or 0 for row in meters) == 5 * (len(page_ids) - failed_batch)
    assert "Complete page for" not in result["context"]
    assert result["items"][1]["citations"][0]["block"] == ("text:6" if failed_batch else "text:0")


@pytest.mark.parametrize(
    "scope_mode",
    [
        "missing_evidence",
        "valid",
        "missing_probability",
        "companion",
        "companion_text",
        "companion_text_generic",
        "companion_text_unmetered",
        "companion_unavailable",
        "companion_late",
        "tail_contents",
        "visual_gate_agree",
        "visual_gate_disagree",
        "visual_gate_unmeasured",
        "visual_gate_late",
    ],
)
def test_pdf_ranking_reaches_the_native_cited_context(scope_mode, monkeypatch, request):
    check_applicability = scope_mode != "missing_evidence"
    service = ResourceService(guidance=False)
    generation = "generation_resource_pages_v1"
    visual_gate = scope_mode.startswith("visual_gate")
    text_companion = scope_mode.startswith("companion_text")
    pdf_count = 16 if visual_gate else 11
    pdf = tuple(f"pdf-{page:02d}" for page in range(1, pdf_count + 1))
    service.repo.rows = {
        node: resource(node, "report", page, f"Native passage on PDF page {page}.")
        for page, node in enumerate(pdf, 1)
    }
    for page, item in enumerate(service.repo.rows.values(), 1):
        item["citations"][0]["page"] = page
    if scope_mode == "tail_contents":
        from oam.retrieval import service as recall_module

        contents = "Table of Contents\nPage\n" + "\n".join(f"Section {i} {i}" for i in range(1, 8))
        service.repo.rows["pdf-11"]["text"] = contents
        tail = recall_module.rank_cited_pdf_unit_tail

        def verify_contents_slot(items, scores, fixed, limit):
            assert ("report", 1, 11) in fixed
            return tail(items, scores, fixed, limit)

        monkeypatch.setattr(recall_module, "rank_cited_pdf_unit_tail", verify_contents_slot)
    service.repo.lexical = lambda *_: []
    service.repo.dense = lambda *_: []
    service.repo.user_state = lambda: dict(
        DatedRepository.user_state(service.repo), index_generation_id=generation
    )
    service.repo.resource_page_dense = lambda *_, **_kwargs: list(pdf)
    service.repo.resource_page_lexical = lambda *_: []
    service.repo.resource_page_evidence = lambda ids, _generation, **_kwargs: [
        {
            "unit_id": node,
            "kind": "image",
            "text": service.repo.rows[node]["text"],
            "image_score": (
                None
                if scope_mode == "visual_gate_unmeasured" and node >= "pdf-05"
                else 0.11
                if scope_mode in ("visual_gate_disagree", "visual_gate_late") and node >= "pdf-12"
                else 0.1
            ),
            "unit_score": (
                float(node <= "pdf-10")
                if visual_gate
                else 1.0
                if node == "pdf-07"
                else 0.0
                if node == "pdf-06"
                else 0.3
            ),
            **(
                {
                    "source_id": "report",
                    "source_version": 1,
                    "page": pdf.index(node) + 1,
                    "filename": "annual-report.pdf",
                }
                if check_applicability
                else {}
            ),
        }
        for node in ids
    ]
    decision = DecisionModelBinding(
        enabled=True, model_env="DECISION", endpoint_env="URL", api_key_env="KEY"
    )
    models = CONFIG.models.model_copy(update={"decision": decision})
    companion = scope_mode.startswith("companion") or visual_gate
    late = scope_mode in ("companion_late", "visual_gate_late")
    companion_started, release_companion = Event(), Event()
    companion_documents = []
    if late:
        monkeypatch.setattr("oam.retrieval.service.PAGE_COMPANION_SECONDS", 0.05)
        monkeypatch.setattr("oam.retrieval.service.PDF_COMPANION_SECONDS", 0.05, raising=False)
    if companion:
        from oam.resources.originals import OriginalDescriptor

        service.pdf_companions = PdfCompanionWork(1)
        request.addfinalizer(service.pdf_companions.close)
        original = OriginalDescriptor.from_bytes("application/pdf", b"original PDF bytes")

        def read_original(source_id, source_version):
            assert not text_companion, "text reranking must not fetch original PDFs"
            assert scope_mode != "visual_gate_agree", "agreement must skip optional original reads"
            assert (source_id, source_version) == ("report", 1)
            return original

        def render(descriptor, pages, limits, *, timeout_seconds):
            assert descriptor is original and pages == tuple(range(1, 9))
            assert timeout_seconds > 0
            return dict.fromkeys(pages, b"\xff\xd8JPG")

        service.repo.resource_pdf_original = read_original
        monkeypatch.setattr("oam.retrieval.service.render_rerank_pages", render, raising=False)
        models = models.model_copy(
            update={
                "reranker": ModelBinding(
                    model="native-qwen",
                    protocol="openai_compatible"
                    if scope_mode in ("companion_text_generic", "companion_text_unmetered")
                    else "dashscope_rerank",
                    endpoint_env="RANK_URL",
                    capabilities=frozenset({"rerank"}),
                )
            }
        )

    service.config = CONFIG.model_copy(
        update={
            "resource": type(CONFIG.resource).model_validate(
                {
                    **CONFIG.resource.model_dump(),
                    "enable_img_embedding": True,
                    "page_decision_enabled": True,
                    "page_reranker_enabled": companion,
                    "page_reranker_mode": "text_image"
                    if companion and not text_companion
                    else "text",
                    **({"pdf_visual_rerank_gate": True} if visual_gate else {}),
                }
            ),
            "models": models,
            "search": CONFIG.search.model_copy(
                update={"normal": CONFIG.search.normal.model_copy(update={"max_results": 10})}
            )
            if scope_mode == "companion" or text_companion or visual_gate
            else CONFIG.search,
        }
    )

    class PrimaryOrder(EmbeddingOnly):
        decision_configured = True

        def rerank(self, state, documents, *, timeout_seconds, images=None):
            if text_companion:
                assert images is None
            else:
                assert images is not None and len(documents) == len(images)
                assert all(
                    image.startswith("data:image/jpeg;base64,") if index <= 8 else image is None
                    for doc, image in zip(documents, images, strict=True)
                    for index in [int(doc.removesuffix(".").split()[-1])]
                )
            companion_documents.append(documents)
            companion_started.set()
            if late:
                release_companion.wait(timeout=2)
            if (
                scope_mode == "companion_unavailable"
                and "Native passage on PDF page 1." in documents
            ):
                raise TimeoutError("optional reranker timed out")
            scores = tuple(float("page 11." in doc) for doc in documents)
            meter = Usage(
                input_tokens=10, image_tokens=sum(image is not None for image in (images or ()))
            )
            if scope_mode == "companion_text_generic":
                meter = Usage(input_tokens=10)
            elif scope_mode == "companion_text_unmetered":
                meter = Usage()
            return RerankResult(scores=scores, usage=meter)

        def decide(self, state, questions, *, timeout_seconds):
            if any(question.type == "score" for question in questions.values()):
                assert check_applicability
                if visual_gate:
                    assert not companion_started.is_set(), "gate runs after scope assessment"
                scoped = pdf[1:5]
                assert set(questions) == set(scoped) | {f"scope-{node}" for node in scoped}
                assert "Document: annual-report.pdf" in questions["scope-pdf-02"].instructions
                assert "Native passage on PDF page 2." in questions["pdf-02"].instructions
                return DecisionResult(
                    answers={
                        name: DecisionAnswer(type="score", score=2.0)
                        if question.type == "score"
                        else DecisionAnswer(
                            type="choice",
                            choice="conflict" if name.endswith("02") else "compatible",
                            probabilities=None
                            if scope_mode == "missing_probability"
                            else {"conflict": 0.9 if name.endswith("02") else 0.0},
                        )
                        for name, question in questions.items()
                    },
                    usage=Usage(input_tokens=12),
                )
            if companion and not visual_gate:
                assert companion_started.wait(1), "PDF reranking must overlap Jev"
            return DecisionResult(
                answers={
                    node: DecisionAnswer(type="noul", noul=1.0 - pdf.index(node) / len(pdf))
                    for node in questions
                },
                usage=Usage(input_tokens=20),
            )

    service.models = PrimaryOrder()
    if scope_mode == "missing_probability":
        with pytest.raises(RecallUnavailable, match="resource_pdf_scope stage failed"):
            recall(service)
        result = recall(service, allow_partial=True)
        assert "resource_pdf_scope" in result["diagnostics"]["degraded"]
        assert result["diagnostics"]["usage"]["resource_pdf_scope"]["input_tokens"] == 12
    elif late:
        with ThreadPoolExecutor(max_workers=1) as caller:
            pending = caller.submit(recall, service)
            try:
                assert companion_started.wait(1)
                # The provider remains stuck until after the caller receives its result.
                result = pending.result(timeout=0.5)
            finally:
                release_companion.set()
    else:
        result = recall(service)
    first = result["items"][:10]
    if scope_mode == "visual_gate_agree":
        assert not companion_documents
        assert result["diagnostics"]["usage"]["resource_pdf_companion"] == {
            "outcome": "skipped_visual_agreement",
            "applied": False,
        }
        assert "resource_page_companion" not in result["diagnostics"]["executed_stages"]
    elif companion:
        assert len(companion_documents) == 1
        assert sorted(companion_documents[0]) == sorted(
            item["text"] for item in service.repo.rows.values()
        )
    if scope_mode == "companion" or text_companion:
        pages = [item["citations"][0]["page"] for item in first]
        assert pages[:4] == [1, 3, 4, 5] and 11 in pages
        assert "resource_page_companion" in result["diagnostics"]["executed_stages"]
        assert "resource_pdf_unit_tail" not in result["diagnostics"]["executed_stages"]
        meter = result["diagnostics"]["usage"]["resource_pdf_companion"]
        if scope_mode in ("companion_text_generic", "companion_text_unmetered"):
            assert "image_tokens" not in meter
        else:
            assert meter["image_tokens"] == (0 if text_companion else 8)
        assert result["context"] == render_context(result["items"])
    elif scope_mode == "visual_gate_late":
        assert [item["citations"][0]["page"] for item in first[:5]] == [1, 3, 4, 5, 6]
        assert result["diagnostics"]["usage"]["resource_pdf_companion"] == {
            "outcome": "late",
            "applied": False,
        }
    elif visual_gate:
        if scope_mode == "visual_gate_agree":
            assert [item["citations"][0]["page"] for item in first[:5]] == [1, 3, 4, 5, 6]
        else:
            assert (
                result["diagnostics"]["usage"]["resource_pdf_companion"]["outcome"] == "available"
            )
        ranked = []
        for overrides in ({}, {"context_max_tokens": 16000}):
            companion_started.clear()
            calls_before_recall = len(companion_documents)
            ranked_recall = service.search(
                object(),
                RecallRequest(
                    user_id="reader",
                    query=TEST_QUERY,
                    recall_level="normal",
                    include={"ranked_pages": True},
                    overrides=overrides,
                ),
            )
            assert len(companion_documents) - calls_before_recall == (
                scope_mode != "visual_gate_agree"
            )
            ranked.append(ranked_recall["ranked_pages"])
        assert ranked[0] == ranked[1]
    elif scope_mode in (
        "valid",
        "tail_contents",
        "companion_unavailable",
        "companion_late",
    ):
        assert [item["citations"][0]["page"] for item in first] == [1, 3, 4, 5, 7, 8, 6, 9, 10, 2]
        assert "resource_pdf_unit_tail" in result["diagnostics"]["executed_stages"]
        assert result["diagnostics"]["timing_ms"]["resource_pdf_unit_tail"] >= 0
        assert "resource_pdf_scope" in result["diagnostics"]["executed_stages"]
        assert result["diagnostics"]["usage"]["resource_pdf_scope"]["input_tokens"] == 12
        assert result["context"] == render_context(result["items"])
        assert service.repo.trace["result_ids"] == [item["unit_id"] for item in result["items"]]
        if scope_mode in ("companion_unavailable", "companion_late"):
            meter = result["diagnostics"]["usage"]["resource_pdf_companion"]
            assert meter["outcome"] == ("late" if late else "unavailable")
            assert meter["applied"] is False and not meter.get("input_tokens")
    else:
        assert [item["citations"][0]["page"] for item in first[:7]] == [1, 2, 3, 4, 5, 7, 6]
    second_page = 3 if companion or scope_mode in ("valid", "tail_contents") else 2
    assert [item["text"] for item in first[:2]] == [
        "Native passage on PDF page 1.",
        f"Native passage on PDF page {second_page}.",
    ]


def test_pdf_companion_capacity_has_no_backlog_and_shutdown_drains():
    worker = PdfCompanionWork(1)
    work_started, release_work, closing = Event(), Event(), Event()

    def slow():
        work_started.set()
        assert release_work.wait(2)
        return "finished"

    def drain():
        closing.set()
        worker.close()

    accepted = worker.submit(slow)
    assert accepted is not None
    with ThreadPoolExecutor(max_workers=1) as supervisor:
        try:
            assert work_started.wait(1)
            assert worker.submit(lambda: pytest.fail("saturated work must be skipped")) is None
            shutdown = supervisor.submit(drain)
            assert closing.wait(1)
            assert not shutdown.done()
        finally:
            release_work.set()
    assert accepted.result() == "finished"
    assert worker.submit(lambda: pytest.fail("closed worker must reject work")) is None


@pytest.mark.parametrize(
    ("companion_timing", "candidate_count"),
    [("ready", 4), ("queued", 4), ("after_jev", 4), ("detached", 4), ("ready", 30)],
)
def test_dashscope_markdown_page_companion_overlaps_jev_and_reaches_citations(
    companion_timing, candidate_count, caplog, monkeypatch
):
    service = ResourceService(guidance=False)
    generation = "generation_resource_pages_v1"
    docs = tuple(f"md-{i}" for i in range(1, candidate_count + 1))
    service.repo.rows = {
        node: resource(node, node, 0, f"Native Markdown document {node}.") for node in docs
    }
    service.repo.lexical = lambda *_: []
    service.repo.dense = lambda *_: []
    service.repo.user_state = lambda: dict(
        DatedRepository.user_state(service.repo), index_generation_id=generation
    )
    service.repo.resource_page_dense = lambda *_, **_kwargs: list(docs)
    service.repo.resource_page_lexical = lambda *_: []
    service.repo.resource_markdown_term_stats = lambda *_: (len(docs), {})
    service.repo.resource_page_evidence = lambda ids, _generation, **_kwargs: [
        {"unit_id": node, "kind": "text", "text": service.repo.rows[node]["text"]} for node in ids
    ]
    models = CONFIG.models.model_copy(
        update={
            "decision": DecisionModelBinding(
                enabled=True, model_env="DECISION", endpoint_env="URL", api_key_env="KEY"
            ),
            "reranker": ModelBinding(
                model="native-qwen",
                protocol="dashscope_rerank",
                endpoint_env="RANK_URL",
                capabilities=frozenset({"rerank"}),
            ),
        }
    )
    service.config = CONFIG.model_copy(
        update={
            "resource": CONFIG.resource.model_copy(
                update={"enable_img_embedding": True, "page_reranker_enabled": True}
            ),
            "models": models,
        }
    )
    primary_entered, companion_entered, companion_finished, release_companion = (
        Event(),
        Event(),
        Event(),
        Event(),
    )
    timely = companion_timing in ("ready", "queued")
    if companion_timing == "queued":
        queued = Future()
        submitted = []

        class DeferredExecutor:
            def submit(self, call, *args):
                submitted.append(lambda: call(*args))
                return queued

            def shutdown(self, *, wait, cancel_futures):
                if cancel_futures:
                    queued.cancel()

        def executor(**kwargs):
            if kwargs.get("thread_name_prefix") == "oam-page-companion":
                return DeferredExecutor()
            return ThreadPoolExecutor(**kwargs)

        monkeypatch.setattr("oam.retrieval.service.ThreadPoolExecutor", executor)
        original_primary = service._rank_resource_pages

        def run_queued(*args, **kwargs):
            assert not queued.cancelled(), "companion was cancelled before primary ranking"
            primary_entered.set()
            queued.set_result(submitted[0]())
            return original_primary(*args, **kwargs)

        monkeypatch.setattr(service, "_rank_resource_pages", run_queued)

    class PageModels(EmbeddingOnly):
        decision_configured = True

        def decide(self, state, questions, *, timeout_seconds):
            primary_entered.set()
            assert companion_entered.wait(0.8)
            if timely:
                assert companion_finished.wait(0.8)
            return DecisionResult(
                answers={
                    node: DecisionAnswer(type="noul", noul=1 - docs.index(node) / candidate_count)
                    for node in questions
                },
                usage=Usage(input_tokens=24),
            )

        def rerank(self, query, documents, *, timeout_seconds):
            assert primary_entered.wait(0.8), "legacy rerank ran before the primary decisions"
            assert 0 < timeout_seconds <= 2
            expected = tuple(service.repo.rows[page]["text"] for page in docs[:24])
            assert documents == expected
            companion_entered.set()
            if not timely:
                assert release_companion.wait(2)
            scores = (0.0, 0.1, 0.2, 0.9) + (0.0,) * (len(documents) - 4)
            return RerankResult(scores=scores, usage=Usage(input_tokens=36, image_tokens=0))

    service.models = PageModels()
    original_companion = service._score_markdown_companion

    def capture_completion(*args, **kwargs):
        result = original_companion(*args, **kwargs)
        companion_finished.set()
        return result

    monkeypatch.setattr(service, "_score_markdown_companion", capture_completion)
    if companion_timing == "after_jev":
        original_primary = service._rank_resource_pages

        def finish_primary(*args, **kwargs):
            result = original_primary(*args, **kwargs)
            release_companion.set()
            assert companion_finished.wait(0.8)
            return result

        monkeypatch.setattr(service, "_rank_resource_pages", finish_primary)

    caplog.set_level("INFO", logger="oam.retrieval.service")
    if companion_timing == "detached":
        with ThreadPoolExecutor(max_workers=1) as caller:
            pending = caller.submit(recall, service)
            try:
                result = pending.result(timeout=1)
            finally:
                release_companion.set()
        assert companion_finished.wait(0.8)
        assert any(
            result["trace_id"] in record.message and "input_tokens=36" in record.message
            for record in caplog.records
        )
    else:
        result = recall(service)
    actual = [item["unit_id"] for item in result["items"]]
    assert "rerank" not in result["diagnostics"]["executed_stages"]
    meter = result["diagnostics"]["usage"]["resource_page_companion"]
    if timely:
        assert actual == ["md-1", "md-2", "md-4", "md-3", *docs[4:]]
        assert "resource_page_companion" in result["diagnostics"]["executed_stages"]
        assert meter["input_tokens"] == 36 and meter["applied"]
    else:
        assert actual == list(docs)
        assert meter["outcome"] == "late" and not meter["applied"]


@pytest.mark.parametrize(
    ("policy", "stats_state"),
    [
        ("markdown_coverage", None),
        ("markdown_coverage", "stable"),
        ("markdown_coverage", "advanced"),
        ("markdown_coverage", "checkout_timeout"),
        ("markdown_contents", None),
        ("pdf_contents", None),
    ],
)
def test_resource_page_policy_repacks_real_citations(policy, stats_state):
    service = ResourceService(guidance=False)
    docs = tuple(f"page-{i:02d}" for i in range(1, 13))
    is_pdf = policy == "pdf_contents"
    navigation = policy.endswith("_contents")
    contents = "# Table of Contents\n| | Page |\n" + "\n".join(
        f"| Section number {i} | {i} |" for i in range(1, 9)
    )
    texts = {
        node: (
            contents
            if navigation and i == 0
            else "Binding clause archival condition."
            if i < 11
            else "Binding clause archival condition is citable on cobalt records."
        )
        for i, node in enumerate(docs)
    }
    service.repo.rows = {node: resource(node, node, 0, text) for node, text in texts.items()}
    if is_pdf:
        for item in service.repo.rows.values():
            item["citations"][0]["page"] = 1
    generation = "generation_resource_pages_v1"
    jev_started = Event()
    stats_available = Event()
    page_vector_completed = Event()
    stats_reads = []
    if stats_state:
        service.pool = object()
    if stats_state == "checkout_timeout":
        base_repository = service._repository

        @contextmanager
        def repository(authority, request, deadline, *, checkout_timeout=None):
            if checkout_timeout is not None and page_vector_completed.is_set():
                assert jev_started.wait(0.8)
                stats_available.set()
                raise TimeoutError("no spare connection for term statistics")
            with base_repository(authority, request, deadline) as repo:
                yield repo

        service._repository = repository
    service.repo.lexical = lambda *_: []
    service.repo.dense = lambda *_: []
    service.repo.user_state = lambda: dict(
        DatedRepository.user_state(service.repo),
        index_generation_id=generation,
        accepted_seq=2 if stats_state == "advanced" and stats_available.is_set() else 1,
    )
    service.repo.resource_page_dense = lambda *_, **_kwargs: list(docs)
    revision = [generation, 0, 1, 1]

    def page_groups(*_):
        page_vector_completed.set()
        return revision, [[node] for node in docs]

    service.repo.resource_page_dense_groups = page_groups
    service.repo.resource_page_revision = lambda: revision
    service.repo.resource_page_lexical = lambda *_: []
    service.repo.resource_page_evidence = lambda ids, _generation, **_kwargs: [
        {
            "unit_id": node,
            "kind": "image" if is_pdf else "text",
            "text": texts[node],
            "source_id": node,
            "source_version": 1,
            "page": int(is_pdf),
        }
        for node in ids
    ]

    def markdown_stats(terms, generation_id):
        assert generation_id == generation
        stats_reads.append(terms)
        if stats_state:
            assert jev_started.wait(0.8)
            stats_available.set()
        early_stale = stats_state == "advanced" and len(stats_reads) == 1
        return 12, {
            term: 1
            if term == "cobalt" and policy == "markdown_coverage" and not early_stale
            else 12
            for term in terms
        }

    service.repo.resource_markdown_term_stats = markdown_stats
    models = CONFIG.models.model_copy(
        update={
            "decision": DecisionModelBinding(
                enabled=True, model_env="DECISION", endpoint_env="URL", api_key_env="KEY"
            )
        }
    )
    service.config = CONFIG.model_copy(
        update={
            "resource": CONFIG.resource.model_copy(update={"enable_img_embedding": True}),
            "models": models,
            "search": CONFIG.search.model_copy(
                update={"normal": CONFIG.search.normal.model_copy(update={"max_results": 10})}
            ),
        }
    )

    class Primary(EmbeddingOnly):
        decision_configured = True

        def decide(self, state, questions, *, timeout_seconds):
            if stats_state:
                jev_started.set()
                assert stats_available.wait(0.8), "term statistics must run during page decisions"
            return DecisionResult(
                answers={
                    node: DecisionAnswer(type="noul", noul=1 - docs.index(node) / 12)
                    for node in questions
                },
                usage=Usage(input_tokens=24),
            )

    service.models = Primary()
    result = recall(service, query="Binding clause for cobalt records")
    ids = [item["unit_id"] for item in result["items"]]
    assert len(ids) == 10 and result["context"] == render_context(result["items"])
    assert "generative_calls" in result["diagnostics"]
    if navigation:
        assert ids == list(docs[1:11])
        assert "resource_navigation" in result["diagnostics"]["executed_stages"]
    else:
        assert ids[:5] == list(docs[:5]) and docs[-1] in ids
    if stats_state:
        assert len(stats_reads) == (2 if stats_state == "advanced" else 1)
        assert "resource_markdown_coverage" in result["diagnostics"]["executed_stages"]
