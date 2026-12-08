"""Hybrid recall preserves strong lexical evidence and discounts weak overlaps."""

from contextlib import contextmanager

import pytest
from test_query_time_recall import CONFIG, EmbeddingOnly
from test_resource_guided_recall import ResourceRepository, resource

from oam.contracts.search import SearchRequest
from oam.retrieval.service import RecallService


class MixedResourceRepository(ResourceRepository):
    def __init__(self, *, image_leads, dense_available):
        super().__init__()
        self.rows = {
            "a-weak": resource("a-weak", "report", 0, "The circuit has internal connections."),
            "z-image": resource("z-image", "deck", 0, "Image in the slide deck."),
            "paragraph": resource("paragraph", "deck", 1, "The anatomy of the specimen."),
            "strict": resource("strict", "catalog", 0, "The requested exact description."),
            "entity": resource("entity", "catalog2", 0, "The requested entity description."),
            "strong": resource(
                "strong", "reference", 0, "The translucent blue specimen has internal organs."
            ),
        }
        self.rows["z-image"]["citations"][0].update(asset="slide:1:image:1", content_kind="image")
        self.image_leads = image_leads
        self.dense_available = dense_available

    def dense(self, vector, limit):
        if not self.dense_available:
            return []
        ids = ("z-image", "paragraph") if self.image_leads else ("paragraph", "z-image")
        return [
            {
                "unit_id": node,
                "kind": "resource_passage",
                "content_kind": "image" if node == "z-image" else None,
                "score": 0.9 if i == 0 else 0.8,
            }
            for i, node in enumerate(ids)
        ][:limit]

    def lexical(self, query, limit):
        return [
            {"unit_id": "a-weak", "kind": "resource_passage"},
            {"unit_id": "strict", "kind": "resource_passage", "strict_match": True},
            {"unit_id": "entity", "kind": "resource_passage", "entity_match": True},
            {"unit_id": "strong", "kind": "resource_passage"},
            {"unit_id": "paragraph", "kind": "resource_passage"},
        ][:limit]

    def partial_lexical_rank_offsets(self, query, unit_ids):
        assert unit_ids == ("a-weak", "strong")
        return {"a-weak": 6}


@pytest.mark.parametrize(
    ("image_leads", "dense_available", "effective_rank"),
    [(True, True, 7), (False, True, 7), (True, False, 1)],
)
def test_hybrid_fusion_discounts_weak_partial_lexical_evidence_with_any_dense_leader(
    image_leads, dense_available, effective_rank
):
    repository = MixedResourceRepository(image_leads=image_leads, dense_available=dense_available)

    class Service(RecallService):
        @contextmanager
        def _repository(self, authority, request, deadline):
            yield repository

    service = Service(CONFIG, None, EmbeddingOnly(), generation_id="generation")
    result = service.search(
        object(),
        SearchRequest(query="blue translucent specimen silhouette with glowing internal organs"),
    )
    returned = [item["unit_id"] for item in result["items"]]
    assert "a-weak" in returned
    if effective_rank == 7:
        assert returned.index("z-image") < returned.index("a-weak")
        assert returned.index("paragraph") < returned.index("a-weak")
        assert result["context"].index("Image in the slide deck.") < result["context"].index(
            "The circuit has internal connections."
        )
    else:
        assert returned.index("a-weak") < returned.index("strict")
    trace = repository.trace
    assert trace["arms"]["lexical"] == ["a-weak", "strict", "entity", "strong", "paragraph"]
    by_id = {row["unit_id"]: row for row in trace["fusion"]}
    vote = by_id["a-weak"]["contributions"][0]
    assert vote["rank"] == 1
    assert vote.get("effective_rank", vote["rank"]) == effective_rank
    assert vote["score"] == pytest.approx(1 / (CONFIG.search.rrf_k + effective_rank))
    for node in ("strict", "entity", "strong", "paragraph"):
        lexical = next(v for v in by_id[node]["contributions"] if v["arm"] == "lexical")
        assert lexical.get("effective_rank", lexical["rank"]) == lexical["rank"]
