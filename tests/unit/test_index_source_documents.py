import base64
import hashlib
import json
import os
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from threading import Event, Lock
from types import SimpleNamespace

import httpx
import pytest
from PIL import Image
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from oam.config import EmbeddingModelBinding, ModelCapability, ModelsConfig, load_config
from oam.indexing.identity import index_generation
from oam.indexing.store import input_digest, stable_id
from oam.models.embedding_inputs import EmbeddingAdmission, EmbeddingInputLimitError
from oam.models.runtime import (
    EmbeddingResult,
    ImageEmbeddingInput,
    ModelOutputError,
    ModelResult,
    RuntimeModels,
    Usage,
)
from oam.resources.originals import AcceptedEvidenceResource
from oam.resources.types import ResourceParseError
from oam.tokens import TokenCounter
from oam.workers import index_source

MEDICAL_FIXTURES = Path(__file__).parents[2] / "conformance/fixtures/medical"
IMAGE_EMBEDDING_MODELS = ModelsConfig(
    embedding=EmbeddingModelBinding(
        protocol="openai_compatible",
        model="fixture",
        endpoint_env="TEST_EMBEDDING_ENDPOINT",
        capabilities=frozenset({ModelCapability.EMBEDDINGS, ModelCapability.IMAGE_EMBEDDINGS}),
    )
)
IMAGE_EMBEDDING_ENV = {"TEST_EMBEDDING_ENDPOINT": "http://127.0.0.1:9"}


class MemoryStore:
    def require_source_recipe(self):
        pass

    def __init__(self, *, content, media_type="text/plain", input_role="evidence_resource"):
        self.config = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config.model_copy(
            update={"models": ModelsConfig()}
        )
        self.key = ("tenant", "scope")
        self.claim = SimpleNamespace(operation_id="operation")
        self.authority = None
        self.generation_id = "generation"
        self.source = {
            "source_id": "document",
            "source_version": 3,
            "accepted_seq": 1,
            "input_role": input_role,
            "media_type": media_type,
            "original_bytes": content,
        }
        self.units = []
        self.statements = []
        self.stages = {}
        self.completed_stages = []
        self.finished = False
        self.embedding_receipts = []
        self.pdf_parser = "builtin"

    @contextmanager
    def transaction(self):
        yield self

    def execute(self, query, parameters):
        self.statements.append((query, parameters))
        if "SELECT o.operation_id,o.stage_state FROM operations o JOIN work_units w" in query:
            return SimpleNamespace(fetchone=lambda: (self.claim.operation_id, self.stages))
        if "SELECT stage_state FROM operations" in query:
            return SimpleNamespace(fetchone=lambda: (self.stages,))
        if "lifecycle_state='excluded'" in query:
            return SimpleNamespace(fetchone=lambda: None)

    def guard(self, connection):
        pass

    def resume_source(self):
        return {}, {}, [], []

    def resource_passages(self):
        return {}

    def resource_embedding_checkpoints(self):
        return list(self.embedding_receipts)

    def check_retry_claim(self):
        raise AssertionError("document fixture does not expect overflow retries")

    def checkpoint(self, stage, inputs, produce):
        result = produce()
        self.completed_stages.append(stage)
        output = result.model_dump(mode="json") if hasattr(result, "model_dump") else result
        if stage.startswith("passage:resource_"):
            self.embedding_receipts.append((stage, input_digest(inputs), output))
        return output

    def insert_unit(self, connection, **unit):
        self.units.append(unit)

    def readiness(self, connection, **stages):
        self.stages.update(stages)

    def mark_deferred_failure_stage(self, stage):
        self.stages["failed_stage"] = stage

    @contextmanager
    def model_pipeline(self):
        yield

    def resource_metadata(self):
        content = self.source["original_bytes"]
        return AcceptedEvidenceResource(
            resource_id=self.source["source_id"],
            media_type=self.source["media_type"],
            filename="document.txt",
            byte_length=len(content),
            sha256=hashlib.sha256(content).hexdigest(),
            pdf_parser=self.pdf_parser,
        )

    def summarize_usage(self, connection):
        pass

    def finish(
        self,
        *,
        schedule_consolidation=False,
        inline_semantic=False,
        enqueue_semantic=False,
        connection=None,
    ):
        if enqueue_semantic:
            assert connection is self
            assert self.stages["memory_ready"] and self.stages["temporal_links_ready"]
            assert self.stages["semantic_links_status"] == "pending"
        self.finished = True

    def fail(self, error):
        raise error


def reject_inline_linking(monkeypatch):
    # Extraction tests stop at queued handoff; PostgreSQL tests own linking.
    from oam.workers import semantic_links

    def complete(store, *, inline):
        pytest.fail("new source unexpectedly ran semantic linking inline")

    monkeypatch.setattr(semantic_links, "process_semantic_claim", complete)


class LocalModels:
    def __init__(
        self,
        *,
        vision_blocks=None,
        fail_abstract=False,
        fail_vision=False,
        abstract="A document summary.",
    ):
        self.abstract = abstract
        self.embedded = []
        self.embedding_batches = []
        self.generated_roles = []
        self.abstract_inputs = []
        self.fail_abstract = fail_abstract
        self.fail_vision = fail_vision
        self.vision_blocks = vision_blocks or [
            {"text": "Subject SYN-001"},
            {"text": "Glucose 92 mg/dL", "region": [0.1, 0.2, 0.9, 0.8]},
        ]

    def embed(self, texts, **kwargs):
        self.embedding_batches.append(texts)
        self.embedded.extend(texts)
        return EmbeddingResult(vectors=tuple((1.0, 0.0) for _ in texts), usage=Usage())

    def generate(self, role, **kwargs):
        self.generated_roles.append(role)
        if role == "abstract":
            self.abstract_inputs.append(json.loads(kwargs["user"])["passages"])
        if role == "abstract" and self.fail_abstract:
            raise RuntimeError("abstract model unavailable")
        content = (
            {"abstract": self.abstract}
            if role == "abstract"
            else {"outcome": "no_facts", "facts": []}
        )
        return ModelResult(content=json.dumps(content), usage=Usage())

    def generate_vision(self, image, **kwargs):
        self.generated_roles.append("extraction")
        if self.fail_vision:
            raise RuntimeError("vision model unavailable")
        return ModelResult(
            content=json.dumps({"blocks": self.vision_blocks}),
            usage=Usage(),
        )


def test_document_abstract_admission_counts_system_and_user_before_model_call():
    store = MemoryStore(content=b"One cited sentence.")
    store.config = store.config.model_copy(
        update={"extraction": store.config.extraction.model_copy(update={"max_input_tokens": 10})}
    )
    models = LocalModels()
    try:
        index_source._resource(store, models)
    except ValueError as error:
        assert "abstract input" in str(error)
    else:
        raise AssertionError("oversize complete abstract request was dispatched")
    assert models.generated_roles == []


@pytest.mark.parametrize("blank_prefix", ("", "\n" * 4096))
def test_plain_text_resource_preserves_exact_chunks_and_document_revision(blank_prefix):
    text = "  Dose <10 mg.\n\n" + "Read literally <tag> & keep spaces.\n" * 200
    original = blank_prefix + text
    store = MemoryStore(content=original.encode())
    store.config = store.config.model_copy(
        update={
            "chunk": store.config.chunk.model_copy(
                update={
                    "ingestion": store.config.chunk.ingestion.model_copy(
                        update={"target_estimated_tokens": 512, "max_estimated_tokens": 768}
                    )
                }
            )
        }
    )
    models = LocalModels()

    index_source._resource(store, models)

    assert len(store.units) > 1
    assert "".join(unit["text"] for unit in store.units).lstrip("\n") == text
    assert models.embedded == [unit["text"] for unit in store.units]
    assert all(value.strip() for value in models.embedded)
    assert models.generated_roles == ["abstract"]
    for index, unit in enumerate(store.units):
        assert unit["kind"] == "resource_passage"
        locator = unit["locator"]
        assert locator["document_id"] == "document"
        assert locator["revision"] == 3
        assert locator["block"] == f"text:{index}"
        assert {"start", "end"}.isdisjoint(locator)
        from oam.tokens import resolve_counter

        assert (
            resolve_counter(store.config.tokenizer).count(unit["text"])
            <= store.config.chunk.ingestion.max_estimated_tokens
        )
    evidence_values = [
        parameters
        for query, parameters in store.statements
        if query.startswith("INSERT INTO evidence")
    ]
    assert evidence_values
    assert all(parameters[-1] == original for parameters in evidence_values)
    assert store.stages["abstract_state"] == "current"


@pytest.fixture
def text_embedding_batches():
    passages = ("alpha.\n\n", "beta.\n\n", "gamma.\n\n", "delta.")
    store = MemoryStore(content="".join(passages).encode())
    store.config = store.config.model_copy(
        update={
            "chunk": store.config.chunk.model_copy(
                update={
                    "ingestion": store.config.chunk.ingestion.model_copy(
                        update={"target_estimated_tokens": 5, "max_estimated_tokens": 9}
                    )
                }
            ),
            "resource": store.config.resource.model_copy(update={"generate_abstract": False}),
        }
    )

    class BatchModels(LocalModels):
        def __init__(self, max_items, max_tokens=15):
            super().__init__()
            self.calls = []
            self.embedding_admission = EmbeddingAdmission(
                TokenCounter("character-fixture", len), 9, max_tokens, max_items, False
            )

        def embed(self, texts, **kwargs):
            self.embedding_admission.validate(texts)
            self.calls.append(texts)
            return EmbeddingResult(
                vectors=tuple((float(ord(text[0])), 1.0) for text in texts), usage=Usage()
            )

    return store, passages, BatchModels


@pytest.mark.parametrize("max_items,expected_sizes", [(3, [2, 2]), (1, [1, 1, 1, 1])])
def test_text_resource_embeddings_batch_under_provider_limits(
    text_embedding_batches, max_items, expected_sizes
):
    store, passages, models_type = text_embedding_batches
    models = models_type(max_items)

    index_source._resource(store, models)

    assert [len(call) for call in models.calls] == expected_sizes
    assert [unit["text"] for unit in store.units] == list(passages)
    assert [unit["vector"] for unit in store.units] == [[97, 1], [98, 1], [103, 1], [100, 1]]
    assert store.stages["abstract_state"] == "skipped"


def test_text_resource_batch_reuses_recipe_qualified_singleton(text_embedding_batches):
    store, passages, models_type = text_embedding_batches
    evidence_id = stable_id("resource_evidence", "generation", "document", 3)
    first_id = stable_id("resource_passage", evidence_id, "text:0")
    store.embedding_receipts.append(
        (
            f"passage:{first_id}:recipe=legacy",
            input_digest(passages[0]),
            {"vectors": [[10, 1]], "usage": {}},
        )
    )
    models = models_type(1)

    index_source._resource(store, models)

    assert models.calls == [(text,) for text in passages[1:]]
    assert store.units[0]["vector"] == [10, 1]


@pytest.mark.parametrize(
    "item_limit,request_limit,retained_body",
    [(86, 200, "  tai"), (200, 86, "  tai"), (81, 200, None), (200, 82, None)],
)
def test_plain_text_opening_bounds_provider_input_and_reuses_its_digest(
    item_limit, request_limit, retained_body
):
    first = "\t".join(["x"] * 40) + "\n\n"
    body = "  tail punctuation remains evidence."
    store = MemoryStore(content=(first + body).encode())
    passages = {"text:0": first[:40], "text:1": first[40:], "text:2": body}
    store.resource_passages = lambda: passages
    store.config = store.config.model_copy(
        update={
            "resource": store.config.resource.model_copy(
                update={"plain_text_embedding_opening": True}
            )
        }
    )
    store.generation_id = index_generation(store.config, {})
    admission = EmbeddingAdmission(
        TokenCounter("character-fixture", len, lambda text, limit: text[:limit]),
        item_limit,
        request_limit,
        2,
        False,
    )
    models = LocalModels()
    models.embedding_admission = admission
    index_source._resource(store, models)

    expected = body if retained_body is None else " ".join(["x"] * 40) + "\n\n" + retained_body
    assert models.embedded[-1] == expected
    assert [unit["text"] for unit in store.units] == list(passages.values())
    assert [unit["locator"]["block"] for unit in store.units] == list(passages)
    digests = dict(
        pair for _, _, receipt in store.embedding_receipts for pair in receipt["resource_passages"]
    )
    assert digests[store.units[-1]["unit_id"]] == input_digest(expected).hex()
    resumed = LocalModels()
    resumed.embedding_admission = admission
    index_source._resource(store, resumed)
    assert resumed.embedded == []


def test_plain_text_opening_changes_only_the_enabled_index_generation(tmp_path, monkeypatch):
    monkeypatch.setattr("oam.indexing.identity.INDEX_RECIPE", "oam-source-fact-insight-v39")
    config = MemoryStore(content=b"original").config
    legacy = "gen_021fa876afbd8157b2d0e07b28ce303bd00df04437fe72976bbc63d0f45b37dd"
    assert index_generation(config, {}) == legacy
    enabled = config.model_copy(
        update={
            "resource": config.resource.model_copy(update={"plain_text_embedding_opening": True})
        }
    )
    assert index_generation(enabled, {}) != legacy
    for value, expected in [("false", legacy), ("true", index_generation(enabled, {}))]:
        path = tmp_path / "recipe.yaml"
        path.write_text(f"resource:\n  plain_text_embedding_opening: {value}\n")
        loaded = load_config(path).config.model_copy(update={"models": ModelsConfig()})
        assert index_generation(loaded, {}) == expected


@pytest.mark.parametrize("admitted_opening", [False, True])
def test_text_resource_embedding_recipe_follows_admitted_generation(admitted_opening):
    body = "A clause names the party."
    store = MemoryStore(content=body.encode())
    admitted_config = store.config.model_copy(
        update={
            "resource": store.config.resource.model_copy(
                update={"plain_text_embedding_opening": admitted_opening}
            )
        }
    )
    store.generation_id = index_generation(admitted_config, {})
    store.config = store.config.model_copy(
        update={
            "resource": store.config.resource.model_copy(
                update={"plain_text_embedding_opening": not admitted_opening}
            )
        }
    )
    models = LocalModels()

    index_source._resource(store, models)

    assert models.embedded == [f"{body}\n\n{body}" if admitted_opening else body]
    assert [unit["text"] for unit in store.units] == [body]


def test_plain_text_opening_keeps_complete_small_inputs_and_html_body():
    for media_type, content, expected in [
        ("text/plain", "\tTitle\n  And body. ", "Title And body.\n\n\tTitle\n  And body. "),
        ("text/html", "<p>A body.</p>", "A body."),
    ]:
        store = MemoryStore(content=content.encode(), media_type=media_type)
        store.config = store.config.model_copy(
            update={
                "resource": store.config.resource.model_copy(
                    update={"plain_text_embedding_opening": True}
                )
            }
        )
        store.generation_id = index_generation(store.config, {})
        models = LocalModels()
        index_source._resource(store, models)
        assert models.embedded == [expected]


@pytest.mark.parametrize("published", [0, 1])
def test_text_resource_retry_reuses_legacy_and_batch_embeddings_after_regrouping(
    text_embedding_batches, published, monkeypatch
):
    store, passages, models_type = text_embedding_batches
    evidence_id = stable_id("resource_evidence", "generation", "document", 3)
    first_id = stable_id("resource_passage", evidence_id, "text:0")
    if published:
        store.embedding_receipts.append(
            (f"passage:{first_id}", input_digest(passages[0]), {"vectors": [[10, 1]], "usage": {}})
        )

    insert = store.insert_unit

    def interrupt_publication(connection, **unit):
        if len(store.units) == published:
            raise RuntimeError("simulated interruption after embedding checkpoint")
        return insert(connection, **unit)

    with monkeypatch.context() as failed:
        failed.setattr(store, "insert_unit", interrupt_publication)
        with pytest.raises(RuntimeError, match="simulated interruption"):
            index_source._resource(store, models_type(2))

    saved_passages = {unit["locator"]["block"]: unit["text"] for unit in store.units}
    monkeypatch.setattr(store, "resource_passages", lambda: saved_passages)
    store.units.clear()
    resumed = models_type(1)
    index_source._resource(store, resumed)

    assert resumed.calls == ([(passages[3],)] if published else [(passages[2],), (passages[3],)])
    assert [unit["text"] for unit in store.units] == list(passages)
    assert store.units[0]["vector"] == ([10, 1] if published else [97, 1])


def test_partial_text_resource_preserves_published_chunks_after_limit_change():
    from oam.config import IngestionChunkConfig

    content = "甲乙丙丁戊己庚辛壬癸子丑"
    store = MemoryStore(content=content.encode())
    limits = IngestionChunkConfig(
        target_estimated_tokens=4,
        max_estimated_tokens=6,
        extractable_overlap_estimated_tokens=0,
        previous_context_estimated_tokens=2,
    )
    store.config = store.config.model_copy(
        update={"chunk": store.config.chunk.model_copy(update={"ingestion": limits})}
    )
    store.resource_passages = lambda: {"text:0": "甲乙", "text:1": "丙丁戊己"}
    index_source._resource(store, LocalModels(abstract=content))
    assert [item["text"] for item in store.units[:2]] == ["甲乙", "丙丁戊己"]
    assert "".join(item["text"] for item in store.units) == content


def test_resource_retry_rejects_conflicting_published_block_without_writing():
    from oam.resources.types import ResourceParseError

    store = MemoryStore(content=b"<p>New parsed text.</p>", media_type="text/html")
    store.resource_passages = lambda: {"removed-block": "previous text"}
    with pytest.raises(ResourceParseError, match="published Resource passages"):
        index_source._resource(store, LocalModels())
    assert store.statements == []
    assert store.units == []


def test_html_resource_also_publishes_document_identity_and_revision():
    store = MemoryStore(content=b"<p>Dose 10 mg.</p>", media_type="text/html")

    index_source._resource(store, LocalModels())

    assert store.units[0]["text"] == "Dose 10 mg."
    assert store.units[0]["locator"]["document_id"] == "document"
    assert store.units[0]["locator"]["revision"] == 3
    assert store.units[0]["locator"]["block"] == "html:block:0001"


def test_native_pdf_resource_indexes_page_text_with_page_citation():
    fixture = MEDICAL_FIXTURES / "synthetic-lab-report.pdf.b64"
    original = base64.b64decode(fixture.read_text(encoding="ascii"))
    store = MemoryStore(content=original, media_type="application/pdf")
    models = LocalModels()

    index_source._resource(store, models)

    assert len(store.units) == 1
    assert "Sodium: 140 mmol/L" in store.units[0]["text"]
    assert "Glucose: 92 mg/dL" in store.units[0]["text"]
    assert store.units[0]["locator"]["block"] == "pdf:page:0001"
    assert store.units[0]["locator"]["page"] == 1
    assert store.units[0]["locator"]["extraction_method"] == "native_text"
    assert models.generated_roles == ["abstract"]


@pytest.mark.parametrize("mode", ["layout", "missing_on_resume", "legacy", "legacy_figure"])
def test_vector_figure_indexes_the_caption_once_and_preserves_prior_passages(mode, monkeypatch):
    from oam.resources import pdf_isolated
    from oam.resources.originals import OriginalDescriptor
    from oam.resources.pdf import parse_pdf

    writer = PdfWriter()
    page = writer.add_blank_page(600, 500)
    page[NameObject("/Resources")] = DictionaryObject(
        {
            NameObject("/Font"): DictionaryObject(
                {
                    NameObject("/F1"): DictionaryObject(
                        {
                            NameObject("/Subtype"): NameObject("/Type1"),
                            NameObject("/BaseFont"): NameObject("/Helvetica"),
                        }
                    )
                }
            )
        }
    )
    stream = DecodedStreamObject()
    stream.set_data(
        b"q 95 320 40 35 re f 160 335 40 50 re f 225 315 40 35 re f Q\n"
        b"BT /F1 12 Tf 70 420 Td (Queue traffic is metered.) Tj ET\n"
        b"BT /F1 10 Tf 100 333 Td (Queue label) Tj ET\n"
        b"BT /F1 10 Tf 165 350 Td (Queue label) Tj ET\n"
        b"BT /F1 10 Tf 230 330 Td (Dispatcher) Tj ET\n"
        b"BT /F1 10 Tf 230 315 Td (++) Tj ET\n"
        b"BT /F1 12 Tf 72 270 Td (Figure 1: Service topology.) Tj ET\n"
        b"BT /F1 12 Tf 72 254 Td (Three nodes share the request load.) Tj ET\n"
        b"BT /F1 12 Tf 72 200 Td (Every node has a timeout.) Tj ET"
    )
    page[NameObject("/Contents")] = writer._add_object(stream)
    output = BytesIO()
    writer.write(output)
    original = OriginalDescriptor.from_bytes("application/pdf", output.getvalue())

    class PageStore(MemoryStore):
        def publish_resource_page_embeddings(self, evidence, page, vectors, *, layout_blocks=None):
            self.page_projection = (page, vectors, layout_blocks)

    store = PageStore(content=original.content, media_type="application/pdf")
    if mode == "layout":
        store.config = store.config.model_copy(update={"models": IMAGE_EMBEDDING_MODELS})
        store.source["stage_state"] = {"indexing_settings": {"pdf_layout_text_grouping": True}}
    models = LocalModels()
    if mode == "legacy":
        [legacy] = parse_pdf(original, store.config.resource).pages
        store.resource_passages = lambda: {legacy.locator: legacy.text}
    if mode == "legacy_figure":
        prior_body = (
            "Queue traffic is metered.\nFigure 1: Service topology.\n"
            "Three nodes share the request load.\nEvery node has a timeout."
        )
        store.resource_passages = lambda: {"pdf:page:0001:body": prior_body}

    index_source._resource(store, models)

    assert models.generated_roles == ["abstract"]
    if mode == "legacy":
        [unit] = store.units
        assert (unit["locator"]["block"], unit["text"]) == (legacy.locator, legacy.text)
        return

    body, figure = store.units
    if mode == "legacy_figure":
        assert body["text"] == prior_body and body["locator"]["parse_revision"] == 3
        assert figure["locator"]["block"] == "pdf:page:0001:figure:1"
        assert "Queue label" in figure["text"]
        return
    assert "Queue traffic is metered." in body["text"]
    assert "Every node has a timeout." in body["text"]
    assert "Queue label" not in body["text"]
    assert "Dispatcher" not in body["text"]
    assert "Figure 1: Service topology." not in body["text"]
    assert "Figure 1: Service topology." in figure["text"]
    assert "Three nodes share the request load." in figure["text"]
    assert figure["text"] == "Figure 1: Service topology. Three nodes share the request load."
    assert figure["locator"]["page"] == 1 and figure["locator"]["figure"] == 1
    assert figure["locator"]["visual_kind"] == "figure"
    assert figure["text"] in models.embedded and body["text"] in models.embedded

    if mode == "layout":
        page, vectors, layout = store.page_projection
        assert page == 1 and vectors[0][:2] == ("image", 0)
        assert layout
        assert any(
            block.kind == "figure"
            and "Figure 1: Service topology." in block.text
            and "Dispatcher" not in block.text
            and block.regions
            and any(kind == "unit" and ordinal == index for kind, ordinal, _ in vectors)
            for index, block in layout.items()
        )

    saved = {unit["locator"]["block"]: unit["text"] for unit in (body, figure)}
    store.resource_passages = lambda: saved
    store.units.clear()
    if mode == "missing_on_resume":
        inspect_pdf = pdf_isolated.inspect_pdf

        def inspect_without_optional_geometry(*args, **kwargs):
            return tuple(replace(page, vector_figure=None) for page in inspect_pdf(*args, **kwargs))

        monkeypatch.setattr(pdf_isolated, "inspect_pdf", inspect_without_optional_geometry)
    index_source._resource(store, models)
    assert {unit["locator"]["block"]: unit["text"] for unit in store.units} == saved


def test_equation_citation_recovers_same_crop_when_bulk_geometry_is_omitted(monkeypatch):
    from test_pdf_layout import fraction_document

    from oam.resources import pdf_isolated

    store = MemoryStore(content=fraction_document().content, media_type="application/pdf")
    models = LocalModels()
    index_source._resource(store, models)
    body, equation = store.units
    assert "dh1" not in body["text"] and "dh2" not in equation["text"]
    assert "identity term preserves a direct gradient path" in equation["text"]
    assert equation["locator"]["page"] == equation["locator"]["figure"] == 1
    assert equation["locator"]["visual_kind"] == "equation"

    initial = {unit["locator"]["block"]: unit["text"] for unit in store.units}
    store.resource_passages = lambda: {body["locator"]["block"]: body["text"]}
    store.units.clear()
    initial_inspect = pdf_isolated.inspect_pdf

    def without_equation(*args, **kwargs):
        return tuple(replace(page, equation=None) for page in initial_inspect(*args, **kwargs))

    monkeypatch.setattr(pdf_isolated, "inspect_pdf", without_equation)
    index_source._resource(store, models)
    assert {unit["locator"]["block"]: unit["text"] for unit in store.units} == initial


@pytest.mark.parametrize("valid_page_index", [True, False])
def test_mineru_pdf_indexes_ocr_and_tables_by_physical_page(
    tmp_path, monkeypatch, valid_page_index
):
    pdf = PdfWriter()
    pdf.add_blank_page(width=100, height=100)
    pdf.append(MEDICAL_FIXTURES / "bilingual/en-scanned.pdf")
    original = BytesIO()
    pdf.write(original)
    output = {
        "schema": "docvortex.middle",
        "schema_version": "2.0",
        "is_full_document": True,
        "pages": [
            {"page_idx": 0},
            {
                "page_idx": 1 if valid_page_index else 0,
                "blocks": [
                    {"type": "text", "content": [{"type": "text", "content": "OCR report"}]},
                    {
                        "type": "table",
                        "content": [
                            {
                                "type": "table_body",
                                "content": (
                                    "<table><tr><td>Sodium</td><td>140 mmol/L</td></tr></table>"
                                ),
                            }
                        ],
                    },
                ],
            },
        ],
    }
    command = tmp_path / "mineru-kit"
    command.write_text(
        f"#!{sys.executable}\n"
        "import os\nimport sys\nfrom pathlib import Path\n"
        "assert os.environ.get('MINERU_LLM_AIDED_FEATURES_TITLE_LEVELING') == 'false'\n"
        "assert os.environ.get('MINERU_LLM_AIDED_FEATURES_CROSS_PAGE_TABLE_CELL_MERGE')"
        " == 'false'\n"
        f"Path(sys.argv[sys.argv.index('--output') + 1]).write_text({json.dumps(output)!r})\n"
    )
    command.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.defpath)
    settings = tmp_path / "oam.yaml"
    settings.write_text("resource:\n  pdf_parser: mineru\n")
    store = MemoryStore(content=original.getvalue(), media_type="application/pdf")
    store.pdf_parser = load_config(settings).config.resource.pdf_parser
    store.config = store.config.model_copy(
        update={"resource": store.config.resource.model_copy(update={"generate_abstract": False})}
    )
    models = LocalModels(fail_vision=True)

    if not valid_page_index:
        with pytest.raises(ResourceParseError, match="MinerU returned invalid"):
            index_source._resource(store, models)
        assert store.units == []
        assert models.generated_roles == []
        return

    index_source._resource(store, models)

    assert [unit["text"] for unit in store.units] == ["OCR report\n\nSodium | 140 mmol/L"]
    assert store.units[0]["locator"]["block"] == "pdf:page:0002"
    assert store.units[0]["locator"]["page"] == 2
    assert store.units[0]["locator"]["extraction_method"] == "mineru"
    assert store.stages["parse_coverage"] == "complete"
    assert models.generated_roles == []


def test_existing_pdf_generation_does_not_inherit_new_layout_setting(monkeypatch):
    from oam.resources import pdf_isolated

    original = (MEDICAL_FIXTURES / "bilingual/en-native.pdf").read_bytes()
    store = MemoryStore(content=original, media_type="application/pdf")
    store.config = store.config.model_copy(
        update={
            "resource": store.config.resource.model_copy(update={"pdf_layout_text_grouping": True})
        }
    )
    requested_layout = []

    def inspect_pdf(original, limits, *, include_layout=None):
        requested_layout.append(
            limits.pdf_layout_text_grouping if include_layout is None else include_layout
        )
        return (pdf_isolated.InspectedPdfPage("pdf:page:0001", 1, "Report text", False),)

    monkeypatch.setattr(pdf_isolated, "inspect_pdf", inspect_pdf)

    index_source._resource(store, LocalModels())

    assert requested_layout == [False]
    assert store.units[0]["text"] == "Report text"


def test_pdf_opt_in_indexes_whole_page_and_layout_in_existing_generation():
    from test_pdf_layout import document, text

    original = document(
        [
            *(f"40 {y} m 290 {y} l S" for y in (710, 686, 662, 637)),
            *(f"{x} 637 m {x} 710 l S" for x in (40, 108, 216, 290)),
            text(40, 725, "Staff metrics", font=2),
            text(45, 694, "Category"),
            text(111, 694, "Metric"),
            text(220, 694, "December 2024"),
            text(45, 672, "Workforce"),
            text(111, 672, "Voluntary attrition"),
            text(223, 672, "9%"),
            text(45, 646, "Workforce"),
            text(111, 646, "Women officers"),
            text(223, 646, "29%"),
        ]
    )

    class PageStore(MemoryStore):
        def publish_resource_page_embeddings(self, evidence, page, vectors, *, layout_blocks=None):
            self.projection = (evidence, page, vectors, layout_blocks)

    store = PageStore(content=original.content, media_type="application/pdf")
    store.config = store.config.model_copy(update={"models": IMAGE_EMBEDDING_MODELS})
    store.source["stage_state"] = {"indexing_settings": {"pdf_layout_text_grouping": True}}
    models = LocalModels()

    index_source._resource(store, models)

    evidence, page, vectors, layout = store.projection
    assert page == 1 and evidence == store.units[0]["evidence_id"]
    [image] = [item for item in models.embedded if isinstance(item, ImageEmbeddingInput)]
    with Image.open(BytesIO(image.png)) as png:
        assert png.width >= 1100 and png.height == 1536
    assert vectors[0][:2] == ("image", 0)
    assert layout
    assert any(
        "Staff metrics" in block.text
        and "Voluntary attrition" in block.text
        and "9%" in block.text
        and "December 2024" in block.text
        for block in layout.values()
    )


@pytest.mark.parametrize("add_image_capability", [False, True])
def test_page_index_with_text_only_embedding_keeps_native_pdf_searchable(add_image_capability):
    original = (MEDICAL_FIXTURES / "bilingual/en-native.pdf").read_bytes()
    store = MemoryStore(content=original, media_type="application/pdf")
    store.generation_id = "gen_fixture_text_only_resource_pages_v1"
    if add_image_capability:
        store.config = store.config.model_copy(update={"models": IMAGE_EMBEDDING_MODELS})

    index_source._resource(store, LocalModels())

    assert store.units[0]["locator"]["extraction_method"] == "native_text"
    assert store.stages["parse_coverage"] == "complete"


def test_legacy_text_page_generation_skips_projection_with_text_only_binding():
    text = "Retain the sealed backup."
    store = MemoryStore(content=text.encode())
    store.config = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config
    store.generation_id = "gen_fixture_text_only_resource_pages_v1"
    models = LocalModels()

    index_source._resource(store, models)

    assert models.embedded == [text]
    assert store.units[0]["text"] == text
    assert store.stages["source_searchable"] is True


@pytest.mark.parametrize(
    "filename,expected",
    [
        ("folder/财报_2026.md", "财报 2026"),
        (r"C:\documents\footstep-gravel_03.md", "footstep gravel 03"),
        ("scan_003.md", "项目进展" * 10),
        ("lb-0605.md", "项目进展" * 10),
        ("document.md", "项目进展" * 10),
        ("1007129816.md", "项目进展" * 10),
        ("0002c6eafa154e8bb08ebafb715a8d46.md", "项目进展" * 10),
        ("3f9a1c0b-ace0-4f7a-a91e-5c2b7d0e6f14.md", "项目进展" * 10),
    ],
)
def test_light_plain_embedding_uses_bounded_hint_and_resumes_exact_inputs(filename, expected):
    opening = "项目进展" * 45 + "\n"
    body = "# Next\nShipping in June."
    store = MemoryStore(content=(opening + body).encode())
    metadata = store.resource_metadata().model_copy(
        update={"filename": filename, "file_upload": True, "indexing_mode": "light"}
    )
    store.resource_metadata = lambda: metadata
    store.source["stage_state"] = {
        "indexing_settings": {"light_embedding_hint": True, "passage_prefix": None}
    }
    models = LocalModels()
    index_source._resource(store, models)
    assert models.embedded == [expected + "\n\n" + text for text in (opening, body)]
    assert [unit["text"] for unit in store.units] == [opening, body]
    store.source["title"] = "Renamed while indexing"
    resumed = LocalModels()
    index_source._resource(store, resumed)
    assert resumed.embedded == []


def test_light_revised_text_uses_opening_instead_of_synthetic_resource_id():
    opening = " ".join(["ship"] * 40)
    text = opening + " after the first forty words."
    store = MemoryStore(content=text.encode())
    store.source["source_id"] = "res_0123456789abcdef0123456789abcdef"
    saved = store.resource_metadata().model_copy(
        update={"indexing_mode": "light", "filename": store.source["source_id"]}
    )
    store.resource_metadata = lambda: saved
    store.source["stage_state"] = {
        "indexing_settings": {"light_embedding_hint": True, "passage_prefix": None}
    }
    models = LocalModels()
    index_source._resource(store, models)
    assert models.embedded == [opening + "\n\n" + text]


@pytest.mark.parametrize(
    "mode,settings", [("light", {}), ("generative", {"light_embedding_hint": True})]
)
def test_older_light_and_generative_passages_keep_their_accepted_input(mode, settings):
    store = MemoryStore(content=b"Original words.")
    saved = store.resource_metadata().model_copy(
        update={"indexing_mode": mode, "filename": "annual-report.txt", "file_upload": True}
    )
    store.resource_metadata = lambda: saved
    store.source["stage_state"] = {"indexing_settings": {"passage_prefix": None, **settings}}
    models = LocalModels()
    index_source._resource(store, models)
    assert models.embedded == ["Original words."]


def _bounded_light_models(store, bounds, *, title_text):
    if title_text:
        resource = store.config.resource.model_copy(
            update={"passage_embedding_format": "title_text"}
        )
        store.config = store.config.model_copy(update={"resource": resource})
    store.source["stage_state"] = {
        "indexing_settings": {
            "light_embedding_hint": True,
            "passage_prefix": None if title_text else "title: none | text: ",
        }
    }
    models = LocalModels()
    models.embedding_admission = EmbeddingAdmission(
        TokenCounter("character-fixture", len, lambda text, limit: text[:limit]),
        *bounds,
        2,
        False,
    )
    return models


def test_light_hint_preserves_title_text_passage_offsets_for_annotations():
    from oam.contracts.resources import ResourceTemporalAnnotation

    store = MemoryStore(content=b"Due June 5. Due June 6.")
    annotation = ResourceTemporalAnnotation(
        locator="file:0:11",
        role="event",
        quote="June 6",
        start="2026-06-06T00:00:00Z",
        end="2026-06-07T00:00:00Z",
    )
    metadata = store.resource_metadata().model_copy(
        update={
            "filename": "annual-report.txt",
            "file_upload": True,
            "indexing_mode": "light",
            "temporal_annotations": [annotation],
        }
    )
    store.resource_metadata = lambda: metadata
    models = _bounded_light_models(store, (46, 200), title_text=True)
    recorded = []
    store.insert_annotation = lambda conn, key, value, **kwargs: recorded.append((key, value))
    index_source._resource(store, models)
    assert [unit["locator"]["block"] for unit in store.units] == ["file:0:0", "file:0:11"]
    assert recorded == [(store.units[1]["unit_id"], annotation)]
    assert models.embedded == [
        "title: annual report | text: Due June 5.",
        "title: annual report | text:  Due June 6.",
    ]


@pytest.mark.parametrize("bounds", [(36, 200), (200, 36), (200, 200)])
@pytest.mark.parametrize("html", [False, True])
def test_light_title_format_drops_only_the_hint_if_the_full_passage_would_not_fit(bounds, html):
    # Fixed HTML blocks and Gemma's default text format both admit the same 16-character body.
    store = (
        MemoryStore(content=b"<p>Keep this whole.</p>", media_type="text/html")
        if html
        else MemoryStore(content=b"Keep this whole.")
    )
    metadata = store.resource_metadata().model_copy(
        update={
            "filename": "extended-name.html" if html else "extended-name.txt",
            "file_upload": not html,
            "indexing_mode": "light",
        }
    )
    store.resource_metadata = lambda: metadata
    models = _bounded_light_models(store, bounds, title_text=html)
    index_source._resource(store, models)
    title = "extended name" if min(bounds) == 200 else "none"
    assert models.embedded == [f"title: {title} | text: Keep this whole."]


@pytest.mark.parametrize("override", ["chunk: ", ""])
def test_resource_passage_snapshot_overrides_title_format_without_changing_evidence(override):
    text = "Retain the sealed backup."
    store = MemoryStore(content=text.encode())
    store.config = store.config.model_copy(
        update={
            "resource": store.config.resource.model_copy(
                update={"passage_embedding_format": "title_text"}
            )
        }
    )
    store.source["stage_state"] = {"indexing_settings": {"passage_prefix": override}}
    models = LocalModels()

    index_source._resource(store, models)

    assert models.embedded == [override + text]
    assert store.units[0]["text"] == text
    assert store.source["original_bytes"] == text.encode()


def test_long_html_passage_keeps_original_when_literal_embedding_input_is_bounded():
    body = "repeated paragraph content " * 30 + "last detail"
    original = f"<html><body><p>{body}</p></body></html>".encode()
    store = MemoryStore(content=original, media_type="text/html")
    store.source["stage_state"] = {"indexing_settings": {"passage_prefix": "chunk: "}}
    models = LocalModels()
    models.embedding_admission = EmbeddingAdmission(
        TokenCounter("fixture", len, lambda text, limit: text[:limit]), 128, None, None, False
    )

    index_source._resource(store, models)

    assert len(models.embedded) == 1 and models.embedded[0].startswith("chunk: repeated")
    assert len(models.embedded[0]) <= 128
    assert store.units[0]["text"] == body
    assert store.source["original_bytes"] == original


@pytest.mark.parametrize(
    ("model", "snapshot", "expected_prefix"),
    [
        ("google/embeddinggemma-2", {}, ""),
        ("embeddinggemma-2-onnx-q4", {}, "title: none | text: "),
        ("embeddinggemma-2-onnx-q4", {"passage_prefix": ""}, ""),
    ],
)
def test_resource_resume_keeps_existing_embedding_format(model, snapshot, expected_prefix):
    text = "A legacy unfinished resource."
    store = MemoryStore(content=text.encode())
    store.config = store.config.model_copy(
        update={
            "models": ModelsConfig(
                embedding=EmbeddingModelBinding(
                    model=model,
                    endpoint_env="FIXTURE_ENDPOINT",
                    capabilities=frozenset({ModelCapability.EMBEDDINGS}),
                )
            )
        }
    )
    store.source["stage_state"] = {"indexing_settings": snapshot}
    models = LocalModels()
    sent = []

    def respond(request):
        sent.extend(json.loads(request.content)["input"])
        return httpx.Response(
            200,
            json={
                "data": [{"index": 0, "embedding": [1.0] * store.config.index.embedding_dimensions}]
            },
        )

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        models.embed = RuntimeModels(
            store.config, {"FIXTURE_ENDPOINT": "http://model.test"}, client
        ).embed
        index_source._resource(store, models)

    assert sent == [expected_prefix + text]
    assert store.embedding_receipts[0][1] == input_digest((text,))


def test_legacy_title_aware_opening_keeps_its_input_limit_behavior():
    store = MemoryStore(content=b"source data")
    store.generation_id = "gen_opening_v1_fixture"
    models = LocalModels()
    models.embedding_admission = EmbeddingAdmission(
        TokenCounter("fixture", len, lambda text, limit: text[:limit]), 55, None, None, False
    )
    passages = [("passage", SimpleNamespace(text="x" * 30))]

    with pytest.raises(EmbeddingInputLimitError):
        list(
            index_source._resource_passage_vectors(
                store,
                models,
                passages,
                plain_text_source="only the opening",
                prefix="title: document.txt | text: ",
                require_full_text=True,
            )
        )

    assert models.embedded == []


def test_interaction_does_not_embed_only_the_prefix_when_fact_text_exceeds_budget():
    from oam.config import TokenizerConfig
    from oam.contracts.evidence import EvidenceAppendRequest
    from oam.models.embedding_inputs import configured_embedding_admission

    class ExtractingModels(LocalModels):
        def generate(self, role, **kwargs):
            return ModelResult(
                content='{"outcome":"facts","facts":[{"text":"中文事实","quote":"x"}]}',
                usage=Usage(),
            )

    store = MemoryStore(content=b"x", input_role="interaction")
    store.config = store.config.model_copy(
        update={
            "tokenizer": TokenizerConfig(type="oam-unicode-quarter-v1"),
            "models": ModelsConfig(
                embedding=EmbeddingModelBinding(
                    model="fixture",
                    endpoint_env="FIXTURE_ENDPOINT",
                    capabilities=frozenset({ModelCapability.EMBEDDINGS}),
                    max_input_tokens=4,
                    tokenizer=TokenizerConfig(type="oam-unicode-quarter-v1"),
                )
            ),
            "extraction": store.config.extraction.model_copy(update={"reference_max_facts": 0}),
        }
    )
    prefix = "123456789012345"
    store.source["stage_state"] = {"indexing_settings": {"passage_prefix": prefix}}
    models = ExtractingModels()
    models.embedding_admission = configured_embedding_admission(store.config)
    request = EvidenceAppendRequest.model_validate(
        {
            "source_id": "document",
            "messages": [
                {
                    "message_id": "first",
                    "role": "user",
                    "content": "x",
                    "learning_eligible": True,
                    "event_time": "2026-11-07T00:00:00Z",
                }
            ],
        }
    )

    with pytest.raises(EmbeddingInputLimitError):
        index_source._index_interaction(store.config, store, models, request)

    assert models.embedded == [prefix + "x"]


def test_oversized_text_page_keeps_its_original_searchable_passages():
    class BoundedModels(LocalModels):
        embedding_admission = EmbeddingAdmission(
            TokenCounter("fixture", len), 96, None, None, False
        )

        def embed(self, texts, **kwargs):
            if kwargs.get("preserve_input"):
                self.embedding_admission.validate(texts)
            return super().embed(texts, **kwargs)

    text = "Retain the sealed backup. " * 20
    store = MemoryStore(content=text.encode())
    store.config = store.config.model_copy(
        update={
            "models": IMAGE_EMBEDDING_MODELS,
        }
    )
    store.generation_id = index_generation(store.config, IMAGE_EMBEDDING_ENV)

    index_source._resource(store, BoundedModels())

    assert "".join(item["text"] for item in store.units) == text
    assert store.stages["parse_coverage"] == "complete"


@pytest.mark.parametrize(
    ("media_type", "oversized_unit"),
    (("text/plain", False), ("application/pdf", False), ("application/pdf", True)),
)
def test_page_embedding_generation_publishes_vectors_without_extra_citations(
    media_type, oversized_unit, monkeypatch
):
    from oam.resources import page_embeddings

    if media_type == "application/pdf":
        fixture = MEDICAL_FIXTURES / "synthetic-lab-report.pdf.b64"
        content = base64.b64decode(fixture.read_text(encoding="ascii"))
    else:
        content = b"# A report\n\nDose: 10 mg.\n"

    class PageStore(MemoryStore):
        def publish_resource_page_embeddings(self, evidence_id, page, vectors):
            self.page_embeddings.append((evidence_id, page, vectors))

    class PageModels(LocalModels):
        def embed(self, texts, **kwargs):
            if isinstance(texts[0], ImageEmbeddingInput):
                (image,) = texts
                with Image.open(BytesIO(image.png)) as page:
                    assert page.mode == "RGB" and max(page.size) == 1536
                assert image.text == "title: document | text: " and image.image_tokens == 560
                return EmbeddingResult(vectors=((0.0, 1.0),), usage=Usage())
            if kwargs.get("preserve_input"):
                assert len(texts) == 1
            return super().embed(texts, **kwargs)

    store = PageStore(content=content, media_type=media_type)
    store.page_embeddings = []
    base = store.config.model_copy(update={"models": IMAGE_EMBEDDING_MODELS})
    store.config = base.model_copy(
        update={"resource": base.resource.model_copy(update={"library_modalities": ("text",)})}
    )
    store.generation_id = index_generation(store.config, IMAGE_EMBEDDING_ENV)
    assert store.generation_id == index_generation(base, IMAGE_EMBEDDING_ENV)

    models = PageModels()
    models.embedding_admission = replace(
        index_source._embedding_admission(store.config, models),
        max_request_items=1,
        max_input_tokens=128,
    )
    if media_type == "application/pdf":
        unit = "extra clause " * 512 if oversized_unit else "second unit"
        monkeypatch.setattr(page_embeddings, "_pdf_text_units", lambda text: [text, unit])
    index_source._resource(store, models)

    assert len(store.units) == 1
    [(evidence_id, page, indexed)] = store.page_embeddings
    assert evidence_id == store.units[0]["evidence_id"]
    if media_type == "application/pdf":
        assert page == 1 and store.units[0]["locator"]["page"] == 1
        expected = [("image", 0), ("unit", 0)]
        if not oversized_unit:
            expected.append(("unit", 1))
        assert [(kind, ordinal) for kind, ordinal, _ in indexed] == expected
        assert any(
            s.startswith("title: document | text: ") and "Sodium" in s for s in models.embedded
        )
    else:
        assert page == 0 and "page" not in store.units[0]["locator"]
        assert [(kind, ordinal) for kind, ordinal, _ in indexed] == [("text", 0)]
        assert "title: none | text: " + content.decode() in models.embedded


def test_resource_page_embeddings_share_visual_render_pixel_allowance(monkeypatch):
    from oam.resources import page_embeddings, pdf_isolated
    from oam.resources.types import ResourceLimitError

    store = MemoryStore(content=b"illustrative PDF", media_type="application/pdf")
    store.config = store.config.model_copy(
        update={
            "models": IMAGE_EMBEDDING_MODELS,
            "resource": store.config.resource.model_copy(update={"max_total_pixels": 100}),
        }
    )
    store.generation_id = index_generation(store.config, IMAGE_EMBEDDING_ENV)
    store.publish_resource_page_embeddings = lambda *args: None
    models = LocalModels()
    monkeypatch.setattr(
        pdf_isolated,
        "inspect_pdf",
        lambda *args, **kwargs: (pdf_isolated.InspectedPdfPage("pdf:page:0001", 1, "", True),),
    )
    render_budgets = []

    def render(*args, remaining_pixels, for_search=False):
        render_budgets.append(remaining_pixels)
        pixels = 50 if for_search else 80
        if pixels > remaining_pixels:
            raise ResourceLimitError("PDF rendered page exceeds Resource pixel limit")
        return b"page PNG", pixels

    monkeypatch.setattr(pdf_isolated, "render_page", render)
    monkeypatch.setattr(page_embeddings, "render_page", render)

    with pytest.raises(ResourceLimitError, match="pixel limit"):
        index_source._resource(store, models)
    assert render_budgets == [100, 20]


def test_native_pdf_splits_large_pages_into_exact_bounded_page_spans(monkeypatch):
    from oam.resources import pdf_isolated
    from oam.resources.pdf_isolated import InspectedPdfPage
    from oam.tokens import estimate_units, estimated_tokens

    text = "Manual heading\n" + "    run --safe; preserve 5 mg and do not restart.\n" * 100
    original = (MEDICAL_FIXTURES / "bilingual/en-native.pdf").read_bytes()
    store = MemoryStore(content=original, media_type="application/pdf")
    store.config = store.config.model_copy(
        update={
            "chunk": store.config.chunk.model_copy(
                update={
                    "ingestion": store.config.chunk.ingestion.model_copy(
                        update={"target_estimated_tokens": 256, "max_estimated_tokens": 512}
                    )
                }
            )
        }
    )
    monkeypatch.setattr(
        pdf_isolated,
        "inspect_pdf",
        lambda *_, **kwargs: (InspectedPdfPage("pdf:page:0001", 1, text, False),),
    )
    models = LocalModels()

    index_source._resource(store, models)

    assert len(store.units) > 1
    assert "".join(unit["text"] for unit in store.units) == text
    for unit in store.units:
        locator = unit["locator"]
        assert locator["page"] == 1 and locator["parse_revision"] == 2
        assert locator["extraction_method"] == "native_text"
        assert text[locator["start"] : locator["end"]] == unit["text"]
        assert estimated_tokens(estimate_units(unit["text"])) <= 512
    passage_rows = [
        parameters
        for query, parameters in store.statements
        if query.startswith("INSERT INTO passages")
    ]
    assert all(parameters[4] == 2 for parameters in passage_rows)
    assert models.generated_roles == ["abstract"]


def test_partial_native_pdf_preserves_published_spans_after_limit_change(monkeypatch):
    from oam.config import IngestionChunkConfig
    from oam.resources import pdf_isolated
    from oam.resources.pdf_isolated import InspectedPdfPage

    text = "甲乙丙丁戊己庚辛壬癸子丑"
    original = (MEDICAL_FIXTURES / "bilingual/en-native.pdf").read_bytes()
    store = MemoryStore(content=original, media_type="application/pdf")
    limits = IngestionChunkConfig(
        target_estimated_tokens=4,
        max_estimated_tokens=6,
        extractable_overlap_estimated_tokens=0,
        previous_context_estimated_tokens=2,
    )
    store.config = store.config.model_copy(
        update={"chunk": store.config.chunk.model_copy(update={"ingestion": limits})}
    )
    store.resource_passages = lambda: {"pdf:page:0001:span:0:2": "甲乙"}
    monkeypatch.setattr(
        pdf_isolated,
        "inspect_pdf",
        lambda *_, **kwargs: (InspectedPdfPage("pdf:page:0001", 1, text, False),),
    )
    index_source._resource(store, LocalModels(abstract=text))
    assert store.units[0]["locator"]["block"] == "pdf:page:0001:span:0:2"
    assert "".join(item["text"] for item in store.units) == text


def test_caller_annotated_pdf_keeps_legacy_page_text_locator_and_annotation(monkeypatch):
    from oam.contracts.resources import ResourceTemporalAnnotation
    from oam.resources import pdf_isolated
    from oam.resources.pdf_isolated import InspectedPdfPage

    text = "Dose\n    5 mg\n" + "Retain the sealed backup.\n" * 100
    legacy_text = "Dose 5 mg " + " ".join(["Retain the sealed backup."] * 100)
    original = (MEDICAL_FIXTURES / "bilingual/en-native.pdf").read_bytes()
    store = MemoryStore(content=original, media_type="application/pdf")
    annotation = ResourceTemporalAnnotation(
        locator="pdf:page:0001",
        role="date_reference",
        start="2026-10-07T00:00:00Z",
        end="2026-10-08T00:00:00Z",
        quote="Dose 5 mg",
    )
    metadata = store.resource_metadata().model_copy(update={"temporal_annotations": [annotation]})
    monkeypatch.setattr(store, "resource_metadata", lambda: metadata)
    inserted = []
    monkeypatch.setattr(
        store, "insert_annotation", lambda *args, **kwargs: inserted.append(args), raising=False
    )
    monkeypatch.setattr(
        pdf_isolated,
        "inspect_pdf",
        lambda *_, **kwargs: (InspectedPdfPage("pdf:page:0001", 1, text, False),),
    )
    store.config = store.config.model_copy(
        update={
            "chunk": store.config.chunk.model_copy(
                update={
                    "ingestion": store.config.chunk.ingestion.model_copy(
                        update={"target_estimated_tokens": 64, "max_estimated_tokens": 128}
                    )
                }
            )
        }
    )

    index_source._resource(store, LocalModels())

    assert len(store.units) == 1
    assert store.units[0]["text"] == legacy_text
    assert store.units[0]["locator"]["block"] == annotation.locator
    assert store.units[0]["locator"]["parse_revision"] == 1
    assert inserted[0][2] == annotation
    passage_rows = [
        parameters
        for query, parameters in store.statements
        if query.startswith("INSERT INTO passages")
    ]
    assert passage_rows[0][4] == 1


@pytest.mark.parametrize(
    ("max_input_tokens", "max_output_tokens"), [(180, None), (210, 8192), (8192, 8192)]
)
def test_resource_abstract_preserves_complete_input_or_covers_later_passages(
    max_input_tokens, max_output_tokens
):
    from oam.indexing.extraction import model_input_tokens

    content = "".join(
        f"<p>Section {index}: retain precise labels, commands and exceptions.</p>"
        for index in range(10)
    )
    store = MemoryStore(content=content.encode(), media_type="text/html")
    vlm = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config.models.vlm
    store.config = store.config.model_copy(
        update={
            "models": store.config.models.model_copy(update={"vlm": vlm}),
            "resource": store.config.resource.model_copy(
                update={"max_output_tokens": max_output_tokens}
            ),
            "extraction": store.config.extraction.model_copy(
                update={"max_input_tokens": max_input_tokens}
            ),
        }
    )
    models = LocalModels()

    index_source._resource(store, models)

    assert models.generated_roles == ["abstract"]
    passages = models.abstract_inputs[0]
    system = index_source.ABSTRACT_SYSTEM
    if max_output_tokens is not None:
        system += (
            "\n\nAim to use at most 6963 tokens total for reasoning and the final answer. "
            "Follow any shorter task-specific length guidance."
        )
    assert model_input_tokens(system, {"passages": passages}) <= max_input_tokens
    assert passages[0]["text"].startswith("Section 0:")
    assert passages[-1]["text"].startswith("Section 9:")
    assert [item["locator"] for item in passages] == sorted(item["locator"] for item in passages)
    if max_input_tokens == 8192:
        assert [item["text"] for item in passages] == [unit["text"] for unit in store.units]
        assert store.stages["abstract_coverage"] == "full"
    else:
        assert len(passages) < len(store.units)
        assert store.stages["abstract_coverage"] == "partial"


def test_resource_abstract_skips_oversized_passage_and_uses_later_detail():
    content = "<p>" + "introductory prose " * 400 + "</p><p>Retain the sealed backup.</p>"
    store = MemoryStore(content=content.encode(), media_type="text/html")
    store.config = store.config.model_copy(
        update={"extraction": store.config.extraction.model_copy(update={"max_input_tokens": 160})}
    )
    models = LocalModels()

    index_source._resource(store, models)

    assert models.abstract_inputs == [
        [{"locator": "html:block:0002", "text": "Retain the sealed backup."}]
    ]
    assert store.stages["abstract_coverage"] == "partial"


def test_image_resource_indexes_vision_text_with_region_citation():
    fixture = MEDICAL_FIXTURES / "synthetic-lab-report.png.b64"
    original = base64.b64decode(fixture.read_text(encoding="ascii"))
    store = MemoryStore(content=original, media_type="image/png")
    models = LocalModels()

    index_source._resource(store, models)

    assert [unit["text"] for unit in store.units] == ["Subject SYN-001", "Glucose 92 mg/dL"]
    assert store.units[1]["locator"]["block"] == "image:0001:region:0002"
    assert store.units[1]["locator"]["image"] == 1
    assert store.units[1]["locator"]["region"] == [0.1, 0.2, 0.9, 0.8]
    assert store.units[1]["locator"]["extraction_method"] == "vision"
    assert models.embedded == ["Subject SYN-001", "Glucose 92 mg/dL"]


@pytest.mark.parametrize("image_format,media_type", [("PNG", "image/png"), ("JPEG", "image/jpeg")])
def test_image_resource_downscales_vision_input_and_preserves_original_and_regions(
    image_format, media_type
):
    output = BytesIO()
    Image.new("RGB", (20, 10), color=(17, 91, 140)).save(output, format=image_format)
    original = output.getvalue()
    store = MemoryStore(content=original, media_type=media_type)
    store.config = store.config.model_copy(
        update={"resource": store.config.resource.model_copy(update={"max_pixels_per_image": 100})}
    )
    received = []

    class InspectingModels(LocalModels):
        def generate_vision(self, image, **kwargs):
            with Image.open(BytesIO(image)) as decoded:
                received.append((decoded.size, decoded.format, kwargs["media_type"]))
            return super().generate_vision(image, **kwargs)

    index_source._resource(store, InspectingModels())

    assert received == [((14, 7), image_format, media_type)]
    assert store.source["original_bytes"] == original
    assert store.units[1]["locator"]["region"] == [0.1, 0.2, 0.9, 0.8]
    assert store.stages["source_searchable"] is True


def test_fact_completion_cap_does_not_raise_resource_vision_or_abstract_budgets():
    original = base64.b64decode(
        (MEDICAL_FIXTURES / "synthetic-lab-report.png.b64").read_text(encoding="ascii")
    )
    store = MemoryStore(content=original, media_type="image/png")
    budgets = []

    class BudgetModels(LocalModels):
        def generate(self, role, **kwargs):
            budgets.append((role, kwargs["max_output_tokens"]))
            return super().generate(role, **kwargs)

        def generate_vision(self, image, **kwargs):
            budgets.append(("extraction", kwargs["max_output_tokens"]))
            return super().generate_vision(image, **kwargs)

    index_source._resource(store, BudgetModels())
    assert budgets == [("extraction", None), ("abstract", None)]


def test_invalid_vision_output_does_not_complete_vision_checkpoint():
    original = base64.b64decode(
        (MEDICAL_FIXTURES / "synthetic-lab-report.png.b64").read_text(encoding="ascii")
    )
    store = MemoryStore(content=original, media_type="image/png")

    with pytest.raises(ModelOutputError, match="visual extraction") as failure:
        index_source._resource(store, LocalModels(vision_blocks=[{"text": ""}]))

    assert failure.value.usage is not None
    assert "vision:image:0001" not in store.completed_stages


def test_scanned_pdf_resource_renders_page_for_vision_and_cites_page():
    fixture = MEDICAL_FIXTURES / "synthetic-lab-report.png.b64"
    image_bytes = base64.b64decode(fixture.read_text(encoding="ascii"))
    pdf_bytes = BytesIO()
    with Image.open(BytesIO(image_bytes)) as image:
        image.convert("RGB").save(pdf_bytes, format="PDF")
    store = MemoryStore(content=pdf_bytes.getvalue(), media_type="application/pdf")

    class RegionContractModels(LocalModels):
        def generate_vision(self, image, **kwargs):
            system = kwargs["system"]
            assert '"blocks": [{"text":' in system
            assert "[left, top, right, bottom]" in system
            assert "Omit region" in system
            return super().generate_vision(image, **kwargs)

    models = RegionContractModels()

    index_source._resource(store, models)

    assert "Glucose 92 mg/dL" in [unit["text"] for unit in store.units]
    assert store.units[1]["locator"]["block"] == "pdf:page:0001:region:0002"
    assert store.units[1]["locator"]["page"] == 1
    assert store.units[1]["locator"]["extraction_method"] == "vision"
    assert models.generated_roles == ["extraction", "abstract"]


def test_pdf_inspection_marks_unusable_text_for_vision(monkeypatch):
    from oam.resources import pdf_isolated
    from oam.resources.pdf_isolated import InspectedPdfPage

    original = (MEDICAL_FIXTURES / "bilingual/en-native.pdf").read_bytes()
    monkeypatch.setattr(
        pdf_isolated,
        "inspect_pdf",
        lambda original, limits, **kwargs: (
            InspectedPdfPage(locator="pdf:page:0001", page_number=1, text="", needs_vision=True),
        ),
    )
    store = MemoryStore(content=original, media_type="application/pdf")
    models = LocalModels()

    index_source._resource(store, models)

    assert models.generated_roles == ["extraction", "abstract"]
    assert all("�" not in unit["text"] for unit in store.units)
    assert all(unit["locator"]["extraction_method"] == "vision" for unit in store.units)


@pytest.mark.parametrize(
    ("region", "block_kind"),
    [
        ([0.1, 0.2, 0.9, 0.8], "region"),
        ([0.125, 0.095, 0.75, 0.03], "block"),
        ([80, 120, 600, 550], "block"),
        ([0.9, 0.1, 0.2, 0.8], "block"),
        ([False, 0.2, 0.9, 0.8], "block"),
    ],
)
def test_pdf_page_with_native_text_and_large_image_indexes_both_details(region, block_kind):
    native_bytes = base64.b64decode(
        (MEDICAL_FIXTURES / "synthetic-lab-report.pdf.b64").read_text(encoding="ascii")
    )
    image_bytes = base64.b64decode(
        (MEDICAL_FIXTURES / "synthetic-lab-report.png.b64").read_text(encoding="ascii")
    )
    image_pdf = BytesIO()
    with Image.open(BytesIO(image_bytes)) as image:
        image.convert("RGB").save(image_pdf, format="PDF")
    image_writer = PdfWriter()
    image_writer.append(BytesIO(image_pdf.getvalue()))
    image_page = image_writer.pages[0]
    image_page.scale_to(612, 792)
    writer = PdfWriter()
    writer.append(BytesIO(native_bytes))
    writer.pages[0].merge_page(image_page)
    mixed_pdf = BytesIO()
    writer.write(mixed_pdf)
    store = MemoryStore(content=mixed_pdf.getvalue(), media_type="application/pdf")
    models = LocalModels(vision_blocks=[{"text": "Potassium 4.2 mmol/L", "region": region}])

    index_source._resource(store, models)

    assert any("Sodium: 140 mmol/L" in unit["text"] for unit in store.units)
    visual = next(unit for unit in store.units if unit["text"] == "Potassium 4.2 mmol/L")
    assert visual["locator"]["page"] == 1
    assert visual["locator"]["block"] == f"pdf:page:0001:{block_kind}:0001"
    assert visual["locator"].get("region") == (region if block_kind == "region" else None)
    assert store.stages["parse_coverage"] == "complete"
    assert models.generated_roles == ["extraction", "abstract"]


def test_mixed_pdf_deduplicates_native_and_vision_wording_on_same_page():
    original = (MEDICAL_FIXTURES / "bilingual/en-mixed-native-image.pdf").read_bytes()
    store = MemoryStore(content=original, media_type="application/pdf")
    models = LocalModels(
        vision_blocks=[{"text": "Sodium 140 mmol/L"}, {"text": "Glucose 92 mg/dL"}]
    )

    index_source._resource(store, models)

    native = [unit for unit in store.units if unit["locator"]["extraction_method"] == "native_text"]
    visual = [
        unit["text"] for unit in store.units if unit["locator"]["extraction_method"] == "vision"
    ]
    assert len(native) == 1
    assert "Sodium: 140 mmol/L" in native[0]["text"]
    assert visual == ["Glucose 92 mg/dL"]
    assert models.generated_roles == ["extraction", "abstract"]


def test_pdf_visual_dedup_preserves_distinct_numeric_meanings():
    matches = index_source._native_contains_visual_observation

    assert matches("Sodium: 140 mmol/L", "Sodium 140 mmol/L")
    assert not matches("Glucose: 9.2 mg/dL", "Glucose 92 mg/dL")
    assert not matches("Potassium: <2.0 mmol/L", "Potassium 2.0 mmol/L")
    assert not matches("Temperature: -2 C", "Temperature 2 C")
    assert not matches("Creatinine: 1.25 mg/dL", "Creatinine 1.2")
    assert not matches("Dose 5 mg/kg", "Dose 5 mg")


def test_small_logo_on_native_pdf_does_not_request_vision():
    native = (MEDICAL_FIXTURES / "bilingual/en-native.pdf").read_bytes()
    image = Image.new("RGB", (100, 100), "#2563eb")
    image_pdf = BytesIO()
    image.save(image_pdf, format="PDF")
    logo = PdfWriter()
    logo.append(BytesIO(image_pdf.getvalue()))
    logo.pages[0].scale_to(100, 100)
    writer = PdfWriter()
    writer.append(BytesIO(native))
    writer.pages[0].merge_page(logo.pages[0])
    output = BytesIO()
    writer.write(output)
    store = MemoryStore(content=output.getvalue(), media_type="application/pdf")
    models = LocalModels()

    index_source._resource(store, models)

    assert models.generated_roles == ["abstract"]
    assert store.units[0]["locator"]["extraction_method"] == "native_text"


def test_pdf_vector_table_keeps_native_text_and_requests_visual_rows():
    original = (MEDICAL_FIXTURES / "bilingual/en-vector-table.pdf").read_bytes()
    store = MemoryStore(content=original, media_type="application/pdf")
    models = LocalModels(
        vision_blocks=[
            {"text": "Glucose 92 mg/dL"},
            {"text": "Glucose row has a reference interval of 70-99 mg/dL"},
        ]
    )

    index_source._resource(store, models)

    assert any("Glucose 92 mg/dL" in unit["text"] for unit in store.units)
    visual = [unit for unit in store.units if unit["locator"]["extraction_method"] == "vision"]
    assert [unit["text"] for unit in visual] == [
        "Glucose row has a reference interval of 70-99 mg/dL"
    ]
    assert models.generated_roles == ["extraction", "abstract"]


@pytest.mark.parametrize("language", ("en", "zh"))
def test_long_allergy_pdf_batches_native_passages_with_page_citations(language):
    original = (MEDICAL_FIXTURES / f"bilingual/{language}-allergy-native.pdf").read_bytes()
    store = MemoryStore(content=original, media_type="application/pdf")
    store.config = store.config.model_copy(
        update={
            "resource": store.config.resource.model_copy(
                update={"plain_text_embedding_opening": True}
            )
        }
    )
    store.generation_id = index_generation(store.config, {})
    models = LocalModels()
    models.embedding_admission = EmbeddingAdmission(
        TokenCounter("character-fixture", len), None, None, 2, False
    )

    index_source._resource(store, models)

    assert [unit["locator"]["page"] for unit in store.units] == [1, 2, 3]
    assert [unit["locator"]["block"] for unit in store.units] == [
        "pdf:page:0001",
        "pdf:page:0002",
        "pdf:page:0003",
    ]
    assert all(unit["locator"]["extraction_method"] == "native_text" for unit in store.units)
    first, second, third = store.units
    assert models.embedding_batches == [(first["text"], second["text"]), (third["text"],)]
    assert models.generated_roles == ["abstract"]

    store.embedding_receipts[-1] = (
        f"passage:{third['unit_id']}",
        input_digest(third["text"]),
        {"vectors": [[0, 1]], "usage": {}},
    )
    store.units.clear()
    resumed = LocalModels()
    index_source._resource(store, resumed)

    assert resumed.embedding_batches == []
    assert [unit["vector"] for unit in store.units] == [[1, 0], [1, 0], [0, 1]]


@pytest.mark.parametrize(
    ("source", "language", "abstract", "wrong"),
    [
        (
            "这家图书馆用马车把图书送到乡村，让孩子们在家门口就能借到书。",
            "zh-Hans",
            "图书馆把书送到偏远地区，让孩子们在家门口读书。",
            "A rural library started delivering books to families in remote villages.",
        ),
        (
            "這家圖書館用馬車把圖書送到鄉村，讓孩子們在家門口就能借到書。",
            "zh-Hant",
            "圖書館把書送到偏遠地區，讓孩子們在家門口讀書。",
            "图书馆把书送到偏远地区，让孩子们在家门口读书。",
        ),
        (
            "La bibliothèque apporte des livres aux enfants des villages éloignés.",
            "fr",
            "Les enfants des villages peuvent emprunter des livres près de chez eux.",
            "A rural library started delivering books to families in remote villages.",
        ),
        (
            "The library sent a wagon full of books to children in remote villages.",
            "en",
            "The library delivered books to families living far from town.",
            "図書館は遠くの村の子供たちに本を届けました。",
        ),
    ],
    ids=["simplified", "traditional", "french", "english"],
)
def test_abstract_language_follows_document_prose_before_checkpoint(
    source, language, abstract, wrong
):
    from oam.indexing.extraction import ExtractionError

    links = "https://example.com/the-english-name-of-a-very-long-article " * 8
    store = MemoryStore(content=(links + "\n" + source * 3).encode())
    usage = Usage(input_tokens=125, output_tokens=30, total_tokens=155)

    class Summarizer(LocalModels):
        def generate(self, role, **kwargs):
            assert links.strip() in kwargs["user"]
            self.system = kwargs["system"]
            return ModelResult(content=json.dumps({"abstract": self.answer}), usage=usage)

    models = Summarizer()
    models.answer = wrong
    with pytest.raises(ExtractionError, match="language") as exc:
        index_source._resource(store, models)
    assert exc.value.retryable and exc.value.usage == usage
    assert "abstract" not in store.completed_stages
    assert store.stages["abstract_state"] == "failed"
    assert "abstract" not in store.stages
    assert store.stages["source_searchable"]

    models.answer = abstract
    index_source._resource(store, models)
    assert language in models.system
    assert store.stages["abstract"] == abstract


def test_abstract_language_keeps_prose_touching_a_markdown_link():
    source = "Photo provided by the local library.\n[Photo](https://example.org/photo)"
    source += "这家图书馆用马车把图书送到乡村，让孩子们在家门口就能借到书。" * 4
    assert index_source._abstract_language(source) == "zh-Hans"


@pytest.mark.parametrize(
    "abstract",
    [
        "孩子在山上看日出，老人坐在石上，天空一片金色。",
        "今天下雨了。",
        "大山里的孩子们，在山上看日出。",
    ],
)
def test_chinese_abstract_accepts_shared_han_and_simplified_prose(abstract):
    source = "大山里的孩子们，在山上看日出。🌄"
    store = MemoryStore(content=source.encode())
    assert index_source._abstract_language(source) == "zh-Hans"
    index_source._resource(store, LocalModels(abstract=abstract))
    assert store.stages["abstract"] == abstract


@pytest.mark.parametrize(
    "abstract",
    [
        "圖書館把書送到偏遠地區，讓孩子們在家門口讀書。",
        "図書館は遠くの村の子供たちに本を届けました。",
    ],
)
def test_simplified_chinese_resource_rejects_distinct_script_or_language(abstract):
    from oam.indexing.extraction import ExtractionError

    store = MemoryStore(content="图书馆把书送到偏远地区，让孩子们在家门口读书。".encode())
    with pytest.raises(ExtractionError, match="language"):
        index_source._resource(store, LocalModels(abstract=abstract))
    assert "abstract" not in store.completed_stages


def test_shared_han_source_does_not_force_a_japanese_summary():
    source = "今天下雨了。"
    store = MemoryStore(content=source.encode())
    models = LocalModels(abstract="今天下起了小雨，孩子们在家里看书。")
    index_source._resource(store, models)
    assert store.stages["abstract"] == models.abstract
    assert index_source._abstract_language(source) is None
    assert index_source._abstract_language("図書館は遠くの村の子供たちに本を届けました。") == "ja"


def test_abstract_failure_keeps_passages_searchable_with_failed_abstract_state():
    store = MemoryStore(content=b"<p>Glucose 92 mg/dL</p>", media_type="text/html")

    with pytest.raises(RuntimeError, match="abstract model unavailable"):
        index_source._resource(store, LocalModels(fail_abstract=True))

    assert store.stages["source_searchable"] is True
    assert store.stages["abstract_state"] == "failed"
    assert store.stages["abstract_coverage"] == "none"
    assert [unit["text"] for unit in store.units] == ["Glucose 92 mg/dL"]


@pytest.mark.parametrize("native_page", [1, 2])
def test_scanned_pdf_page_failure_preserves_native_page_as_partial(native_page):
    native = (MEDICAL_FIXTURES / "bilingual/en-native.pdf").read_bytes()
    scanned = (MEDICAL_FIXTURES / "bilingual/en-scanned.pdf").read_bytes()
    writer = PdfWriter()
    for original in (native, scanned) if native_page == 1 else (scanned, native):
        writer.append(BytesIO(original))
    combined = BytesIO()
    writer.write(combined)
    store = MemoryStore(content=combined.getvalue(), media_type="application/pdf")

    with pytest.raises(RuntimeError, match="vision model unavailable"):
        index_source._resource(store, LocalModels(fail_vision=True))

    assert any("Glucose 92 mg/dL" in unit["text"] for unit in store.units)
    assert {unit["locator"]["page"] for unit in store.units} == {native_page}
    assert store.stages["source_searchable"] is True
    assert store.stages["parse_coverage"] == "partial"
    assert store.stages["abstract_state"] == "pending"


def test_pdf_vision_failure_keeps_error_when_annotated_block_is_unavailable(monkeypatch):
    from oam.contracts.resources import ResourceTemporalAnnotation

    writer = PdfWriter()
    for filename in ("en-scanned.pdf", "en-native.pdf"):
        writer.append(BytesIO((MEDICAL_FIXTURES / "bilingual" / filename).read_bytes()))
    combined = BytesIO()
    writer.write(combined)
    store = MemoryStore(content=combined.getvalue(), media_type="application/pdf")
    annotation = ResourceTemporalAnnotation(
        locator="pdf:page:0001:block:0001",
        role="date_reference",
        start="2026-10-07T00:00:00Z",
        end="2026-10-08T00:00:00Z",
        quote="Subject SYN-001",
    )
    metadata = store.resource_metadata().model_copy(update={"temporal_annotations": [annotation]})
    monkeypatch.setattr(store, "resource_metadata", lambda: metadata)

    with pytest.raises(RuntimeError, match="vision model unavailable"):
        index_source._resource(store, LocalModels(fail_vision=True))

    assert store.stages["failed_stage"] == "vision:pdf:page:0001"
    assert store.units == []


def test_interaction_locator_keeps_original_message_order_and_internal_id(monkeypatch):
    request = {
        "source_id": "document",
        "source_version": 3,
        "expected_active_version": 2,
        "messages": [
            {
                "message_id": "skipped",
                "role": "assistant",
                "content": "Report-derived answer.",
                "event_time": "2026-09-23T00:00:00Z",
                "learning_eligible": False,
            },
            {
                "message_id": "retained",
                "role": "user",
                "content": "A source statement.",
                "event_time": "2026-09-23T00:00:01Z",
                "learning_eligible": True,
            },
        ],
    }
    store = MemoryStore(content=json.dumps(request).encode(), input_role="interaction")
    store.config = store.config.model_copy(
        update={"extraction": store.config.extraction.model_copy(update={"reference_max_facts": 0})}
    )
    connection = SimpleNamespace(cursor=lambda: None)

    @contextmanager
    def connect(*args, **kwargs):
        yield connection

    monkeypatch.setattr(index_source.psycopg, "connect", connect)
    monkeypatch.setattr(
        index_source, "claim_one", lambda *args, **kwargs: SimpleNamespace(stage="index_source")
    )
    monkeypatch.setattr(index_source, "IndexStore", lambda *args, **kwargs: store)
    from oam.indexing import links

    monkeypatch.setattr(links, "build_temporal_links", lambda *args, **kwargs: {})
    reject_inline_linking(monkeypatch)

    assert index_source.process_one(
        store.config, "queue", "content", models=LocalModels(), worker_id="worker"
    )

    assert store.finished
    assert len(store.units) == 1
    assert store.units[0]["locator"]["message_index"] == 1
    assert store.units[0]["locator"]["message_id"] == "retained"


def test_partial_interaction_reuses_published_passage_boundaries():
    from oam.config import IngestionChunkConfig
    from oam.contracts.evidence import EvidenceAppendRequest

    request = EvidenceAppendRequest.model_validate(
        {
            "source_id": "document",
            "messages": [
                {
                    "message_id": "first",
                    "role": "user",
                    "content": "甲乙丙丁戊己庚辛壬癸子丑",
                    "event_time": "2026-09-23T00:00:01Z",
                    "learning_eligible": True,
                }
            ],
        }
    )
    store = MemoryStore(content=b"", input_role="interaction")
    limits = IngestionChunkConfig(
        target_estimated_tokens=4,
        max_estimated_tokens=6,
        extractable_overlap_estimated_tokens=0,
        previous_context_estimated_tokens=2,
    )
    store.config = store.config.model_copy(
        update={
            "chunk": store.config.chunk.model_copy(update={"ingestion": limits}),
            "extraction": store.config.extraction.model_copy(update={"reference_max_facts": 0}),
        }
    )
    evidence_id = index_source.stable_id("evidence", "generation", "document", 3, "first")
    store.resume_source = lambda: (
        {
            0: [
                (0, "甲乙", index_source.stable_id("passage", evidence_id, 0)),
                (1, "丙丁戊己", index_source.stable_id("passage", evidence_id, 1)),
            ]
        },
        {},
        [],
        [],
    )
    index_source._index_interaction(store.config, store, LocalModels(), request)
    assert [unit["text"] for unit in store.units[:2]] == ["甲乙", "丙丁戊己"]
    assert "".join(unit["text"] for unit in store.units) == request.messages[0].content


@pytest.mark.parametrize(
    "group_max_estimated_output_tokens",
    [300, 1200],
    ids=["separate-original-groups", "partially-published-group"],
)
def test_resume_reuses_extraction_checkpoints_across_a_completed_passage(
    group_max_estimated_output_tokens,
):
    from oam.contracts.evidence import EvidenceAppendRequest
    from oam.indexing.extraction import Fact, FactExtraction

    first = "Saved alpha. "
    middle = "The retained middle passage was already indexed. " * 8
    last = "Saved beta."
    texts = (first, middle, last)
    request = EvidenceAppendRequest(
        source_id="document",
        messages=[
            {
                "message_id": "statement",
                "role": "user",
                "content": "".join(texts),
                "event_time": "2026-09-23T00:00:01Z",
                "learning_eligible": True,
            }
        ],
    )
    evidence_id = index_source.stable_id("evidence", "generation", "document", 3, "statement")
    passage_ids = [index_source.stable_id("passage", evidence_id, i) for i in range(3)]
    published_id = "middle-fact"
    retained = {
        f"extract:{passage_ids[i]}": {
            **FactExtraction(
                facts=(Fact(output_index=0, text=text.strip(), quote=text.strip()),),
                outcome="facts",
                usage=Usage(),
            ).model_dump(mode="json"),
            "_passage_ids": [passage_ids[i]],
        }
        for i, text in ((0, first), (2, last))
    }

    class ResumingStore(MemoryStore):
        def resume_source(self):
            return (
                {0: [(i, text, passage_ids[i]) for i, text in enumerate(texts)]},
                {passage_ids[1]: {published_id}},
                [],
                [],
            )

        def checkpoint(self, stage, inputs, produce):
            if stage in retained:
                assert inputs["text"] in (first, last)
                return retained[stage]
            return super().checkpoint(stage, inputs, produce)

    store = ResumingStore(content=b"", input_role="interaction")
    config = store.config.model_copy(
        update={
            "extraction": store.config.extraction.model_copy(
                update={
                    "group_max_estimated_output_tokens": group_max_estimated_output_tokens,
                    "reference_max_facts": 0,
                }
            ),
        }
    )
    models = LocalModels()
    ids, _ = index_source._index_interaction(config, store, models, request)

    assert {unit["text"] for unit in store.units if unit["kind"] == "fact"} == {
        "Saved alpha.",
        "Saved beta.",
    }
    assert published_id in ids
    assert models.generated_roles == []


@pytest.mark.parametrize("resume", [False, True])
def test_interaction_preserves_assistant_attribution_at_fact_publication(resume):
    from oam.contracts.evidence import EvidenceAppendRequest
    from oam.indexing.extraction import Fact, FactExtraction

    texts = (
        "Consider reserving 20 minutes for the demonstration.",
        "I reserved 10 minutes for setup.",
        "I reproduced the timeout with two workers.",
    )
    roles = ("assistant", "user", "assistant")
    claims = (
        "The user will spend 20 minutes on the demonstration.",
        "The user reserved 10 minutes for setup.",
        "The timeout was reproduced with two workers.",
    )
    request = EvidenceAppendRequest(
        source_id="document",
        messages=[
            {
                "message_id": f"message-{i}",
                "role": role,
                "content": message,
                "event_time": "2026-09-23T00:00:01Z",
                "learning_eligible": True,
            }
            for i, (role, message) in enumerate(zip(roles, texts, strict=True))
        ],
    )
    passage_ids = [
        index_source.stable_id(
            "passage",
            index_source.stable_id("evidence", "generation", "document", 3, f"message-{i}"),
            0,
        )
        for i in range(len(texts))
    ]
    categories = ("preference", "experience", "fact")
    model_facts = [
        {"passage_id": f"p{i}", "text": text, "quote": quote, "category": category}
        for i, (text, quote, category) in enumerate(zip(claims, texts, categories, strict=True))
    ]
    retained = FactExtraction(
        facts=tuple(
            Fact.model_validate({**fact, "passage_id": passage_ids[i], "output_index": i})
            for i, fact in enumerate(model_facts)
        ),
        outcome="facts",
        usage=Usage(),
    ).model_dump(mode="json")

    class InteractionStore(MemoryStore):
        def checkpoint(self, stage, inputs, produce):
            if resume and stage.startswith("extract:"):
                assert len(inputs["passages"]) == 3
                return {**retained, "_passage_ids": passage_ids}
            return super().checkpoint(stage, inputs, produce)

    class InteractionModels(LocalModels):
        def generate(self, role, **kwargs):
            assert not resume and role == "extraction"
            self.generated_roles.append(role)
            return ModelResult(
                content=json.dumps({"outcome": "facts", "facts": model_facts}), usage=Usage()
            )

    store = InteractionStore(content=b"", input_role="interaction")
    config = store.config.model_copy(
        update={"extraction": store.config.extraction.model_copy(update={"reference_max_facts": 0})}
    )
    models = InteractionModels()
    fact_ids, _ = index_source._index_interaction(config, store, models, request)

    expected = [
        "Assistant: Consider reserving 20 minutes for the demonstration.",
        "The user reserved 10 minutes for setup.",
        "Assistant: I reproduced the timeout with two workers.",
    ]
    units = [unit for unit in store.units if unit["kind"] == "fact"]
    assert [unit["text"] for unit in units] == expected
    assert [unit["locator"]["role"] for unit in units] == list(roles)
    assert [unit["locator"]["quote"] for unit in units] == list(texts)
    assert models.embedded[-3:] == expected
    memories = [
        args for query, args in store.statements if query.startswith("INSERT INTO memories")
    ]
    assert [(args[3], args[4]) for args in memories] == list(zip(expected, categories, strict=True))
    assert fact_ids == [
        index_source.stable_id("memory", passage_id, i, claims[i])
        for i, passage_id in enumerate(passage_ids)
    ]
    assert models.generated_roles == ([] if resume else ["extraction"])


@pytest.mark.parametrize("grouped", [False, True])
def test_assistant_recap_stays_in_source_while_new_method_is_published(monkeypatch, grouped):
    from oam.contracts.evidence import EvidenceAppendRequest
    from oam.indexing.entities import EntityRepository

    intro = "Lena volunteers with Omar at the library"
    recap = intro + ", and she owns a cello."
    method = "I sort the photos by date before renaming them."
    passages = [("assistant", recap + " " + method)]
    if grouped:
        passages.insert(0, ("user", "What is your filing method?"))
    request = EvidenceAppendRequest(
        source_id="document",
        messages=[
            dict(
                message_id=str(i),
                role=role,
                content=text,
                learning_eligible=True,
                event_time="2026-09-23T00:00:01Z",
            )
            for i, (role, text) in enumerate(passages)
        ],
    )
    refs = [
        dict(
            id="r1",
            role="user",
            text="Lena asked about renting a cello.",
            entities=[dict(name="Lena", name_id="n1")],
        ),
        dict(
            id="r2",
            role="user",
            text="Lena volunteers with Omar at the library.",
            entities=[dict(name="Omar", name_id="n2")],
        ),
    ]
    mentions = [
        dict(
            name=name,
            quote=name,
            object=name,
            decision="same",
            reference_id=ref["id"],
            reference_name_id=ref["entities"][0]["name_id"],
        )
        for name, ref in zip(("Lena", "Omar"), refs, strict=True)
    ]
    claims = [
        dict(text="Lena volunteers with Omar.", quote=intro, entity_mentions=mentions),
        dict(
            text="Lena owns a cello.",
            quote=recap,
            entity_mentions=[
                *mentions,
                dict(name="cello", quote="cello", object="item", decision="new"),
            ],
        ),
        dict(text=method, quote=method),
    ]
    if grouped:
        for claim in claims:
            claim["passage_id"] = "p1"

    class Replies(LocalModels):
        def generate(self, role, **kwargs):
            self.generated_roles.append(role)
            return ModelResult(
                content=json.dumps(dict(outcome="facts", facts=claims)), usage=Usage()
            )

    monkeypatch.setattr(index_source, "freeze_extraction_references", lambda *a, **kw: refs)

    def publish_without_database(repository, *args, **kwargs):
        repository.diagnostics = []

    monkeypatch.setattr(EntityRepository, "publish_fact", publish_without_database)
    store = MemoryStore(content=b"", input_role="interaction")
    models = Replies()
    ids, diagnostics = index_source._index_interaction(store.config, store, models, request)
    assert not diagnostics
    assert models.generated_roles == ["extraction"]
    assert [u["text"] for u in store.units if u["kind"] == "passage"] == [
        text for _, text in passages
    ]
    facts = [u for u in store.units if u["kind"] == "fact"]
    assert [u["text"] for u in facts] == ["Assistant: " + method]
    assert facts[0]["ordinal"] == 2
    assert ids == [facts[0]["memory_id"]]
    assert list(models.embedding_batches[-1]) == ["Assistant: " + method]


@pytest.mark.parametrize("broken_log", [False, True], ids=["logged", "broken-pipe"])
def test_interaction_reports_contained_quotes_without_dropping_facts(
    capsys, monkeypatch, broken_log
):
    from oam.contracts.evidence import EvidenceAppendRequest

    read = "I read the manual."
    timing = read + " The retry is immediate."
    limit = timing + " The limit is three."
    unrelated = "The console is available offline."
    request = EvidenceAppendRequest(
        source_id="document",
        messages=[
            {
                "message_id": "reply",
                "role": "assistant",
                "content": f"{limit} {unrelated}",
                "event_time": "2026-09-23T00:00:00Z",
                "learning_eligible": True,
            },
            {
                "message_id": "request",
                "role": "user",
                "content": read,
                "event_time": "2026-09-23T00:00:01Z",
                "learning_eligible": True,
            },
        ],
    )
    records = (
        ("p0", read, "The assistant read the manual."),
        ("p0", timing, "The assistant reported an immediate retry."),
        ("p0", limit, "The assistant reported a limit of three."),
        ("p0", unrelated, "The assistant reported offline availability."),
        ("p1", read, "The user read the manual."),
    )

    class InteractionModels(LocalModels):
        def generate(self, role, **kwargs):
            assert role == "extraction"
            return ModelResult(
                content=json.dumps(
                    {
                        "outcome": "facts",
                        "facts": [
                            {"passage_id": owner, "quote": quote, "text": text}
                            for owner, quote, text in records
                        ],
                    }
                ),
                usage=Usage(),
            )

        def embed(self, texts, **kwargs):
            result = super().embed(texts, **kwargs)
            if len(texts) == len(records):
                return EmbeddingResult(
                    vectors=((1.0, 0.0), (0.6, 0.8), (0.8, 0.6), (0.6, 0.8), (0.6, 0.8)),
                    usage=Usage(),
                )
            return result

    store = MemoryStore(content=b"", input_role="interaction")
    config = store.config.model_copy(
        update={"extraction": store.config.extraction.model_copy(update={"reference_max_facts": 0})}
    )
    models = InteractionModels()
    if broken_log:

        def broken_overlap_log(message, **kwargs):
            if '"stage": "quote_overlap"' in message:
                raise BrokenPipeError("diagnostic output closed")
            print(message, **kwargs)

        monkeypatch.setattr(index_source, "print", broken_overlap_log, raising=False)
    fact_ids, _ = index_source._index_interaction(config, store, models, request)

    facts = [unit for unit in store.units if unit["kind"] == "fact"]
    assert len(fact_ids) == len(facts) == 5
    assert [fact["locator"]["quote"] for fact in facts] == [read, timing, limit, unrelated, read]
    assert len(models.embedding_batches) == 2
    stdout = capsys.readouterr().out
    reports = [
        json.loads(line) for line in stdout.splitlines() if '"stage": "quote_overlap"' in line
    ]
    if broken_log:
        assert reports == []
        return
    assert len(reports) == 1
    assert reports[0] == {
        "stage": "quote_overlap",
        "operation_id": "operation",
        "group_id": reports[0]["group_id"],
        "contained_pairs": 3,
        "top_pair": [1, 2],
        "cosine": 0.96,
    }
    assert reports[0]["group_id"].startswith("extraction_group_")
    assert read not in stdout


@pytest.mark.parametrize("source_kind", ["interaction", "text", "native_pdf"])
def test_existing_source_chunking_paths_prefer_embedding_counter(source_kind, monkeypatch):
    from oam.config import TokenizerConfig
    from oam.contracts.evidence import EvidenceAppendRequest
    from oam.models.embedding_inputs import configured_embedding_admission
    from oam.resources.pdf_isolated import InspectedPdfPage

    text = "x" * 80
    store = MemoryStore(content=text.encode())
    defaults = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config
    assert defaults.models.embedding is not None
    binding = defaults.models.embedding.model_copy(
        update={"tokenizer": TokenizerConfig(type="cl100k_base")}
    )
    store.config = store.config.model_copy(
        update={
            "tokenizer": TokenizerConfig(type="oam-unicode-quarter-v1"),
            "models": ModelsConfig(embedding=binding),
            "chunk": store.config.chunk.model_copy(
                update={
                    "ingestion": store.config.chunk.ingestion.model_copy(
                        update={"target_estimated_tokens": 12, "max_estimated_tokens": 12}
                    )
                }
            ),
            "extraction": store.config.extraction.model_copy(update={"reference_max_facts": 0}),
        }
    )
    models = LocalModels()
    models.embedding_admission = configured_embedding_admission(store.config)
    if source_kind == "interaction":
        request = EvidenceAppendRequest.model_validate(
            {
                "source_id": "document",
                "messages": [
                    {
                        "message_id": "first",
                        "role": "user",
                        "content": text,
                        "learning_eligible": True,
                        "event_time": "2026-11-07T00:00:00Z",
                    }
                ],
            }
        )
        index_source._index_interaction(store.config, store, models, request)
    else:
        if source_kind == "native_pdf":
            from oam.resources import pdf_isolated

            store.source.update(
                media_type="application/pdf",
                original_bytes=(MEDICAL_FIXTURES / "bilingual/en-native.pdf").read_bytes(),
            )
            monkeypatch.setattr(
                pdf_isolated,
                "inspect_pdf",
                lambda original, limits, **kwargs: (
                    InspectedPdfPage("pdf:page:0001", 1, text, needs_vision=False),
                ),
            )
        index_source._resource(store, models)
    assert [unit["text"] for unit in store.units] == [text]


def test_partial_interaction_does_not_extract_a_published_fact_again():
    from oam.contracts.evidence import EvidenceAppendRequest

    request = EvidenceAppendRequest.model_validate(
        {
            "source_id": "document",
            "messages": [
                {
                    "message_id": "first",
                    "role": "user",
                    "content": "A stored fact.",
                    "event_time": "2026-09-23T00:00:01Z",
                    "learning_eligible": True,
                }
            ],
        }
    )
    store = MemoryStore(content=b"", input_role="interaction")
    store.config = store.config.model_copy(
        update={"extraction": store.config.extraction.model_copy(update={"reference_max_facts": 0})}
    )
    evidence_id = index_source.stable_id("evidence", "generation", "document", 3, "first")
    passage_id = index_source.stable_id("passage", evidence_id, 0)
    diagnostic = {"passage_id": passage_id, "field": "quote", "code": "invalid_quote"}
    store.resume_source = lambda: (
        {0: [(0, "A stored fact.", passage_id)]},
        {passage_id: {"fact"}},
        [diagnostic],
        [],
    )
    models = LocalModels()
    fact_ids, diagnostics = index_source._index_interaction(store.config, store, models, request)
    assert fact_ids == ["fact"]
    assert models.generated_roles == []
    assert models.embedded == []
    assert diagnostics == [diagnostic]
    assert store.stages["extraction_diagnostics"] == [diagnostic]


@pytest.mark.parametrize("sibling", ["local_refusal", "paid_split", "unknown_response"])
def test_concurrent_extraction_refusals_report_zero_only_for_local_failures(sibling):
    from oam.contracts.evidence import EvidenceAppendRequest
    from oam.indexing.budget import GenerationBudgetExceeded

    request = EvidenceAppendRequest(
        source_id="document",
        messages=[
            {
                "message_id": text,
                "role": "user",
                "content": text,
                "event_time": "2026-09-23T00:00:00Z",
                "learning_eligible": True,
            }
            for text in ("First.", "Second.")
        ],
    )
    store = MemoryStore(content=b"", input_role="interaction")
    config = store.config.model_copy(
        update={
            "provider": store.config.provider.model_copy(update={"llm_concurrency": 2}),
            "extraction": store.config.extraction.model_copy(
                update={"group_max_passages": 1, "reference_max_facts": 0}
            ),
        }
    )
    rendezvous = threading.Barrier(2, timeout=3)

    class RefusingModels(LocalModels):
        def generate(self, role, **kwargs):
            rendezvous.wait()
            rejection = GenerationBudgetExceeded("source budget exhausted")
            if json.loads(kwargs["user"])["center"]["text"] == "Second.":
                if sibling == "unknown_response":
                    raise ModelOutputError("missing provider response")
                if sibling == "paid_split":
                    rejection.usage = Usage(total_tokens=27, coverage="complete")
            raise rejection

    expected = GenerationBudgetExceeded if sibling == "local_refusal" else RuntimeError
    with pytest.raises(expected) as caught:
        index_source._index_interaction(config, store, RefusingModels(), request)
    assert not rendezvous.broken
    if sibling == "local_refusal":
        assert caught.value.usage.total_tokens == 0
        assert caught.value.usage.coverage == "complete"


@pytest.mark.parametrize("role", ["user", "assistant"])
def test_fact_publication_persists_its_diagnostics_with_the_fact(monkeypatch, role):
    from oam.indexing.chunker import TextChunk
    from oam.indexing.extraction import Fact, FactExtraction

    store = MemoryStore(content=b"", input_role="interaction")
    message = SimpleNamespace(content="A stored fact.", event_time=None, temporal_annotations=[])
    chunk = TextChunk("A stored fact.", 0, 14, "", 4)
    result = FactExtraction(
        outcome="facts",
        facts=(
            Fact(
                output_index=0,
                text="A stored fact.",
                quote="A stored fact.",
                related_existing_ids=("unavailable", "prior"),
            ),
        ),
        usage=Usage(),
    )
    monkeypatch.setattr(index_source, "eligible_reference_ids", lambda *args: {"prior"})
    diagnostics = []
    index_source._publish_facts(
        store,
        {"passage": (message, "evidence", {"role": role}, chunk)},
        result,
        ((1.0, 0.0),),
        texts=("A stored fact.",),
        metadata=SimpleNamespace(source_created_at=None, source_updated_at=None),
        diagnostics=diagnostics,
    )
    assert diagnostics[0]["code"] == "ineligible_reference"
    assert store.stages["extraction_diagnostics"] == diagnostics
    expected = ["prior"] if role == "user" else None
    assert store.units[0]["locator"].get("related_existing_ids") == expected
    support = next(p[-1].obj for sql, p in store.statements if "INSERT INTO support" in sql)
    assert "related_existing_ids" not in support


def test_extraction_sliding_window_embeds_ready_facts_before_slow_sibling_finishes(monkeypatch):
    request = {
        "source_id": "document",
        "messages": [
            {
                "message_id": f"message-{index}",
                "role": "user",
                "content": f"Statement {index}.",
                "event_time": "2026-09-23T00:00:00Z",
                "learning_eligible": True,
            }
            for index in range(9)
        ],
    }
    fact_embedded = Event()
    sibling_started = Event()
    lock = Lock()
    active = maximum = 0
    published = []

    class InteractionStore(MemoryStore):
        def checkpoints(self, stages):
            with ThreadPoolExecutor(max_workers=len(stages)) as executor:
                futures = [executor.submit(self.checkpoint, *stage) for stage in stages]
                return [future.result() for future in futures]

    class PipelineModels(LocalModels):
        def generate(self, role, **kwargs):
            nonlocal active, maximum
            text = json.loads(kwargs["user"])["center"]["text"]
            with lock:
                active += 1
                maximum = max(maximum, active)
            try:
                if text == "Statement 0.":
                    assert sibling_started.wait(2), "extraction did not overlap"
                elif text == "Statement 1.":
                    sibling_started.set()
                    assert fact_embedded.wait(2), "ready facts waited for a slow extraction sibling"
                return ModelResult(
                    content=json.dumps(
                        {"outcome": "facts", "facts": [{"text": text, "quote": text}]}
                    ),
                    usage=Usage(),
                )
            finally:
                with lock:
                    active -= 1

        def embed(self, texts, **kwargs):
            if texts == ("Statement 0.",):
                assert len(store.units) <= 4, "source preparation exceeded the bounded window"
                fact_embedded.set()
            return super().embed(texts, **kwargs)

    store = InteractionStore(content=json.dumps(request).encode(), input_role="interaction")
    store.config = store.config.model_copy(
        update={
            "provider": store.config.provider.model_copy(update={"llm_concurrency": 2}),
            "extraction": store.config.extraction.model_copy(
                update={"group_max_passages": 1, "reference_max_facts": 0}
            ),
        }
    )
    connection = SimpleNamespace(cursor=lambda: None)

    @contextmanager
    def connect(*args, **kwargs):
        yield connection

    monkeypatch.setattr(index_source.psycopg, "connect", connect)
    monkeypatch.setattr(
        index_source, "claim_one", lambda *args, **kwargs: SimpleNamespace(stage="index_source")
    )
    monkeypatch.setattr(index_source, "IndexStore", lambda *args, **kwargs: store)
    from oam.indexing import links

    monkeypatch.setattr(links, "build_temporal_links", lambda *args, **kwargs: {})
    reject_inline_linking(monkeypatch)

    def publish(_store, _members, result, _vectors, **kwargs):
        published.extend(fact.text for fact in result.facts)
        return [fact.text for fact in result.facts]

    monkeypatch.setattr(index_source, "_publish_facts", publish)

    assert index_source.process_one(
        store.config, "queue", "content", models=PipelineModels(), worker_id="worker"
    )
    assert fact_embedded.is_set()
    assert maximum == 2 and active == 0
    assert sorted(published) == sorted(f"Statement {index}." for index in range(9))
    assert [unit["locator"]["message_id"] for unit in store.units] == [
        f"message-{index}" for index in range(9)
    ]
    assert store.finished and store.stages["extraction_coverage"] == "complete"


def test_ready_later_extraction_group_publishes_before_slow_earlier_group(monkeypatch):
    request = {
        "source_id": "document",
        "messages": [
            {
                "message_id": f"message-{index}",
                "role": "user",
                "content": f"Statement {index}.",
                "event_time": "2026-09-23T00:00:00Z",
                "learning_eligible": True,
            }
            for index in range(2)
        ],
    }
    first_started = Event()
    release_first = Event()
    later_fact_embedded = Event()

    class OutOfOrderModels(LocalModels):
        def generate(self, role, **kwargs):
            if role != "extraction":
                return super().generate(role, **kwargs)
            text = json.loads(kwargs["user"])["center"]["text"]
            if text == "Statement 0.":
                first_started.set()
                assert release_first.wait(2), "slow first extraction was not released"
            return ModelResult(
                content=json.dumps(
                    {
                        "outcome": "facts",
                        "facts": [{"text": f"Fact for {text}", "quote": text}],
                    }
                ),
                usage=Usage(),
            )

        def embed(self, texts, **kwargs):
            if texts == ("Fact for Statement 1.",):
                later_fact_embedded.set()
            return super().embed(texts, **kwargs)

    store = MemoryStore(content=json.dumps(request).encode(), input_role="interaction")
    store.config = store.config.model_copy(
        update={
            "provider": store.config.provider.model_copy(update={"llm_concurrency": 2}),
            "extraction": store.config.extraction.model_copy(
                update={"group_max_passages": 1, "reference_max_facts": 0}
            ),
        }
    )
    connection = SimpleNamespace(cursor=lambda: None)

    @contextmanager
    def connect(*args, **kwargs):
        yield connection

    monkeypatch.setattr(index_source.psycopg, "connect", connect)
    monkeypatch.setattr(
        index_source, "claim_one", lambda *args, **kwargs: SimpleNamespace(stage="index_source")
    )
    monkeypatch.setattr(index_source, "IndexStore", lambda *args, **kwargs: store)
    from oam.indexing import links

    monkeypatch.setattr(links, "build_temporal_links", lambda *args, **kwargs: {})
    reject_inline_linking(monkeypatch)
    published = []

    def publish(_store, owners, result, _vectors, **kwargs):
        owner = owners[next(iter(owners))][0].message_id
        published.extend((fact.text, owner) for fact in result.facts)
        return [fact.text for fact in result.facts]

    monkeypatch.setattr(index_source, "_publish_facts", publish)

    executor = ThreadPoolExecutor(max_workers=1)
    future = executor.submit(
        index_source.process_one,
        store.config,
        "queue",
        "content",
        models=OutOfOrderModels(),
        worker_id="worker",
    )
    try:
        assert first_started.wait(1), "first extraction did not start"
        assert later_fact_embedded.wait(1), (
            "a ready later extraction group waited for the slow earlier group"
        )
    finally:
        release_first.set()
        assert future.result(timeout=3)
        executor.shutdown(wait=True)

    assert sorted(published) == [
        ("Fact for Statement 0.", "message-0"),
        ("Fact for Statement 1.", "message-1"),
    ]


def test_interaction_pipeline_overlaps_next_extraction_with_previous_publish(monkeypatch):
    request = {
        "source_id": "document",
        "messages": [
            {
                "message_id": f"message-{index}",
                "role": "user",
                "content": f"Statement {index}.",
                "event_time": "2026-09-23T00:00:00Z",
                "learning_eligible": True,
            }
            for index in range(3)
        ],
    }

    class PipelineStore(MemoryStore):
        def checkpoints(self, stages):
            return [self.checkpoint(*stage) for stage in stages]

    store = PipelineStore(content=json.dumps(request).encode(), input_role="interaction")
    store.config = store.config.model_copy(
        update={
            "provider": store.config.provider.model_copy(update={"llm_concurrency": 2}),
            "extraction": store.config.extraction.model_copy(
                update={"group_max_passages": 1, "reference_max_facts": 0}
            ),
        }
    )
    second_extraction_started = threading.Event()
    embedding_started = threading.Event()
    overlap = threading.Event()
    extraction_count = 0
    extraction_lock = threading.Lock()
    active_calls = 0
    max_active_calls = 0
    active_lock = threading.Lock()

    class OverlapModels(LocalModels):
        def generate(self, role, **kwargs):
            nonlocal extraction_count, active_calls, max_active_calls
            with extraction_lock:
                extraction_count += 1
                call_number = extraction_count
            with active_lock:
                active_calls += 1
                max_active_calls = max(max_active_calls, active_calls)
            try:
                if call_number == 2:
                    second_extraction_started.set()
                    assert embedding_started.wait(1)
                if role == "extraction":
                    center = json.loads(kwargs["user"])["center"]
                    return ModelResult(
                        content=json.dumps(
                            {
                                "outcome": "facts",
                                "facts": [
                                    {
                                        "text": "The user made a concrete statement.",
                                        "quote": center["text"],
                                    }
                                ],
                            }
                        ),
                        usage=Usage(),
                    )
                return super().generate(role, **kwargs)
            finally:
                with active_lock:
                    active_calls -= 1

        def embed(self, texts, **kwargs):
            nonlocal active_calls, max_active_calls
            with active_lock:
                active_calls += 1
                max_active_calls = max(max_active_calls, active_calls)
            try:
                if (
                    texts == ("The user made a concrete statement.",)
                    and not embedding_started.is_set()
                ):
                    assert second_extraction_started.wait(1)
                    with active_lock:
                        assert 2 <= active_calls <= 3
                    overlap.set()
                    embedding_started.set()
                return super().embed(texts, **kwargs)
            finally:
                with active_lock:
                    active_calls -= 1

    connection = SimpleNamespace(cursor=lambda: None)

    @contextmanager
    def connect(*args, **kwargs):
        yield connection

    monkeypatch.setattr(index_source.psycopg, "connect", connect)
    monkeypatch.setattr(
        index_source, "claim_one", lambda *args, **kwargs: SimpleNamespace(stage="index_source")
    )
    monkeypatch.setattr(index_source, "IndexStore", lambda *args, **kwargs: store)
    from oam.indexing import links

    monkeypatch.setattr(links, "build_temporal_links", lambda *args, **kwargs: {})
    reject_inline_linking(monkeypatch)
    assert index_source.process_one(
        store.config, "queue", "content", models=OverlapModels(), worker_id="worker"
    )
    assert embedding_started.is_set()
    assert overlap.is_set()
    assert 2 <= max_active_calls <= 3
    assert active_calls == 0


def test_caller_quote_crossing_chunks_preserves_passage_time_without_coordinates():
    from oam.contracts.evidence import EvidenceAppendRequest

    content = "Apple harvest\nwas in 2025."
    request = EvidenceAppendRequest(
        source_id="document",
        messages=[
            {
                "message_id": "m",
                "role": "user",
                "content": content,
                "event_time": "2026-01-01T00:00:00Z",
                "learning_eligible": True,
                "temporal_annotations": [
                    {
                        "role": "event",
                        "start": "2025-01-01T00:00:00Z",
                        "end": "2026-01-01T00:00:00Z",
                        "quote": "harvest\nwas in 2025",
                    }
                ],
            }
        ],
    )
    store = MemoryStore(content=b"", input_role="interaction")
    store.config = store.config.model_copy(
        update={
            "chunk": store.config.chunk.model_copy(
                update={
                    "ingestion": store.config.chunk.ingestion.model_copy(
                        update={
                            "target_estimated_tokens": 4,
                            "max_estimated_tokens": 5,
                        }
                    ),
                }
            ),
            "extraction": store.config.extraction.model_copy(update={"reference_max_facts": 0}),
        }
    )
    recorded = []
    store.insert_annotation = lambda connection, unit_id, annotation, **kwargs: recorded.append(
        (unit_id, annotation.model_dump(mode="json"))
    )
    index_source._index_interaction(store.config, store, LocalModels(), request)
    assert len(recorded) >= 2
    assert all(detail["quote"] == "harvest\nwas in 2025" for _, detail in recorded)
    assert all({"span_start", "span_end"}.isdisjoint(detail) for _, detail in recorded)
    assert "".join(unit["text"] for unit in store.units) == content
    assert [unit["locator"]["passage_index"] for unit in store.units] == list(
        range(len(store.units))
    )
    assert all({"start", "end"}.isdisjoint(unit["locator"]) for unit in store.units)


def test_worker_indexes_new_resource_in_existing_namespace_after_recipe_change(monkeypatch):
    store = MemoryStore(content=b"A source remains indexable after an upgrade.")
    store.generation_id = "existing-user-namespace"
    store.require_source_recipe = lambda: pytest.fail(
        "namespace must not be used as a recipe fence"
    )
    connection = SimpleNamespace(cursor=lambda: None)

    @contextmanager
    def connect(*args, **kwargs):
        yield connection

    monkeypatch.setattr(index_source.psycopg, "connect", connect)
    monkeypatch.setattr(
        index_source, "claim_one", lambda *args, **kwargs: SimpleNamespace(stage="index_source")
    )
    monkeypatch.setattr(index_source, "IndexStore", lambda *args, **kwargs: store)

    assert index_source.process_one(
        store.config, "queue", "content", models=LocalModels(), worker_id="worker"
    )
    assert store.finished
    assert any(
        unit["text"] == "A source remains indexable after an upgrade." for unit in store.units
    )
    assert store.generation_id == "existing-user-namespace"


def test_resource_can_skip_abstract_without_skipping_searchable_evidence():
    from oam.config import ResourceConfig
    from oam.indexing.identity import index_generation

    store = MemoryStore(content=b"Full original document evidence.")
    original_identity = index_generation(store.config, {})
    resource = ResourceConfig.model_validate(
        {**store.config.resource.model_dump(), "generate_abstract": False}
    )
    store.config = store.config.model_copy(update={"resource": resource})
    models = LocalModels()

    index_source._resource(store, models)

    assert models.generated_roles == []
    assert models.embedded == ["Full original document evidence."]
    assert store.stages["source_searchable"] is True
    assert store.stages["parse_coverage"] == "complete"
    assert store.stages["abstract_state"] == "skipped"
    assert store.stages["abstract_coverage"] == "none"
    assert index_generation(store.config, {}) == original_identity


def test_worker_finishes_resource_with_intentionally_skipped_abstract(monkeypatch):
    store = MemoryStore(content=b"Searchable evidence without derivative metadata.")
    store.config = store.config.model_copy(
        update={"resource": store.config.resource.model_copy(update={"generate_abstract": False})}
    )
    connection = SimpleNamespace(cursor=lambda: None)

    @contextmanager
    def connect(*args, **kwargs):
        yield connection

    monkeypatch.setattr(index_source.psycopg, "connect", connect)
    monkeypatch.setattr(
        index_source, "claim_one", lambda *args, **kwargs: SimpleNamespace(stage="index_source")
    )
    monkeypatch.setattr(index_source, "IndexStore", lambda *args, **kwargs: store)
    models = LocalModels()

    assert index_source.process_one(
        store.config, "queue", "content", models=models, worker_id="worker"
    )
    assert store.finished
    assert store.stages["abstract_state"] == "skipped"
    assert store.stages["parse_coverage"] == "complete"
    assert models.generated_roles == []


def test_skipping_abstract_preserves_required_pdf_vision():
    store = MemoryStore(
        content=(MEDICAL_FIXTURES / "bilingual/en-scanned.pdf").read_bytes(),
        media_type="application/pdf",
    )
    store.config = store.config.model_copy(
        update={"resource": store.config.resource.model_copy(update={"generate_abstract": False})}
    )
    models = LocalModels()

    index_source._resource(store, models)

    assert models.generated_roles == ["extraction"]
    assert store.stages["abstract_state"] == "skipped"
    assert store.stages["parse_coverage"] == "complete"
    assert store.units and models.embedded


@pytest.mark.parametrize(
    ("filename", "body", "expected_heading", "support"),
    [
        (
            "digest.ts",
            "export function run() {\r\n    schedule('Friday');\r\n}\r\n",
            None,
            "    schedule('Friday');",
        ),
        (
            "README.md",
            "# Digest\nRun weekly.\n\n## Schedule\nEvery Friday.\n",
            "Schedule",
            "Every Friday.",
        ),
    ],
)
def test_uploaded_text_cites_original_location(filename, body, expected_heading, support):
    store = MemoryStore(content=body.encode())
    saved = store.resource_metadata().model_copy(update={"filename": filename, "file_upload": True})
    store.resource_metadata = lambda: saved
    models = LocalModels()
    index_source._resource(store, models)
    unit = next(item for item in store.units if support in item["text"])
    location = unit["locator"]
    assert location["filename"] == filename
    assert location["line_start"] <= body.splitlines().index(support) + 1 <= location["line_end"]
    assert body[location["start"] : location["end"]] == unit["text"]
    assert unit["heading"] == expected_heading


@pytest.mark.parametrize("enabled", [True, False])
def test_embedding_capability_selects_pixel_embedding_or_vision_text(enabled):
    png = BytesIO()
    Image.new("RGB", (20, 20), "red").save(png, "PNG")
    store = MemoryStore(content=png.getvalue(), media_type="image/png")
    store.config = store.config.model_copy(
        update={
            "models": IMAGE_EMBEDDING_MODELS if enabled else ModelsConfig(),
            "resource": store.config.resource.model_copy(update={"generate_abstract": False}),
        }
    )
    store.generation_id = index_generation(store.config, IMAGE_EMBEDDING_ENV)
    saved = store.resource_metadata().model_copy(update={"file_upload": True})
    store.resource_metadata = lambda: saved
    models = LocalModels()
    index_source._resource(store, models)
    if enabled:
        assert models.generated_roles == []
        assert len(models.embedded) == 1 and isinstance(models.embedded[0], ImageEmbeddingInput)
        assert store.units[0]["locator"]["asset"] == "image:0001"
    else:
        assert models.generated_roles == ["extraction"]
        assert models.embedded and all(isinstance(text, str) for text in models.embedded)
        assert store.units[0]["text"]
    assert store.units[0]["locator"]["source_version"] == 3


def test_csv_row_reaches_cited_search_unit():
    store = MemoryStore(content=b"Dept,Count\nResearch,41\n", media_type="text/csv")
    saved = store.resource_metadata().model_copy(update={"filename": "results.csv"})
    store.resource_metadata = lambda: saved
    index_source._resource(store, LocalModels())
    row = next(u for u in store.units if "41" in u["text"])
    assert "Count" in row["text"]
    assert row["locator"]["filename"] == "results.csv"


def test_uploaded_file_embedding_uses_selected_title_recipe():
    store = MemoryStore(content=b"run on Fridays\n")
    store.config = store.config.model_copy(
        update={
            "resource": store.config.resource.model_copy(
                update={"passage_embedding_format": "title_text"}
            )
        }
    )
    saved = store.resource_metadata().model_copy(
        update={"filename": "digest.py", "file_upload": True}
    )
    store.resource_metadata = lambda: saved
    models = LocalModels()
    index_source._resource(store, models)
    assert models.embedded == ["title: digest.py | text: run on Fridays\n"]
    assert store.units[0]["text"] == "run on Fridays\n"


@pytest.mark.parametrize("word_count", [400, 401])
@pytest.mark.parametrize("word_with_separator", ["中国", "word,"])
def test_titled_text_resource_reuses_only_abstracts_within_word_limit(
    word_count, word_with_separator
):
    source_text = "  " + word_with_separator * word_count + "\n\t"
    store = MemoryStore(content=source_text.encode())
    store.source["title"] = "Resource title"

    class AbstractModels(LocalModels):
        def generate(self, role, **kwargs):
            assert "at most 400 words" in kwargs["system"]
            result = super().generate(role, **kwargs)
            return result.model_copy(update={"content": json.dumps({"abstract": "word " * 401})})

    models = AbstractModels()
    index_source._resource(store, models)

    assert store.stages["abstract_state"] == "current"
    assert store.stages["abstract_coverage"] == "full"
    if word_count == 400:
        assert store.stages["abstract"] == source_text
        assert models.generated_roles == []
    else:
        assert store.stages["abstract"] == "word " * 401
        assert models.generated_roles == ["abstract"]


def test_resource_retry_preserves_a_published_abstract_after_title_generation():
    store = MemoryStore(content=b"Annual report: revenue increased.")
    store.source["title"] = "Annual report"
    previous = {"abstract_state": "current", "abstract_coverage": "full", "abstract": "Summary."}
    store.source["stage_state"] = previous.copy()
    store.stages.update(previous)
    models = LocalModels()

    index_source._resource(store, models)

    assert {key: store.stages[key] for key in previous} == previous
    assert models.generated_roles == []


def test_resource_generates_trimmed_title_in_existing_abstract_call():
    class TitledModels(LocalModels):
        def generate(self, role, **kwargs):
            result = super().generate(role, **kwargs)
            return result.model_copy(
                update={
                    "content": json.dumps({"abstract": "Summary", "title": "  Annual  report  "})
                }
            )

    store = MemoryStore(content=b"Annual report: revenue increased.")
    models = TitledModels()
    index_source._resource(store, models)
    writes = [
        (query, parameters)
        for query, parameters in store.statements
        if query.startswith("UPDATE sources SET title=")
    ]
    assert len(writes) == 1
    assert writes[0][1] == ("Annual  report", "tenant", "scope", "document", 3)
    assert "title IS NULL" in writes[0][0]
    assert models.generated_roles == ["abstract"]
    assert store.stages["abstract_state"] == "current"


def test_resource_abstract_only_cached_shape_still_names_resource():
    store = MemoryStore(content=b"Annual report.")
    index_source._resource(store, LocalModels())
    writes = [
        parameters
        for query, parameters in store.statements
        if query.startswith("UPDATE sources SET title=")
    ]
    assert writes[0][0] == "A document summary."
    assert store.stages["abstract_state"] == "current"


def test_collection_candidate_defers_generated_title_until_activation():
    store = MemoryStore(content=b"Annual report.")
    store.source["stage_state"] = {"resource_candidate": True}
    index_source._resource(store, LocalModels())
    assert store.stages["candidate_title"] == "A document summary."
    assert not any(sql.startswith("UPDATE sources SET title=") for sql, _ in store.statements)


@pytest.mark.parametrize("transcript", ["The blue folder is on shelf seven.", ""])
@pytest.mark.parametrize("indexing_mode", ["generative", "light"])
def test_audio_resource_worker_keeps_a_cited_clip_or_completes_silence(
    monkeypatch, transcript, indexing_mode
):
    from oam.resources import audio_passages

    class AudioModels(LocalModels):
        def transcribe_audio(self, wav_bytes, **kwargs):
            assert wav_bytes == b"decoded wav"
            return {"text": transcript, "duration_ms": 1800}

    store = MemoryStore(content=b"original audio", media_type="audio/wav")
    metadata = store.resource_metadata().model_copy(
        update={"filename": "meeting.wav", "file_upload": True, "indexing_mode": indexing_mode}
    )
    store.resource_metadata = lambda: metadata
    monkeypatch.setattr(
        audio_passages, "audio_clips", lambda *args: iter(((0, 2400, b"decoded wav"),))
    )
    models = AudioModels()
    index_source._resource(store, models)
    assert store.stages["parse_coverage"] == "complete"
    assert store.stages["source_searchable"] == bool(transcript)
    assert models.embedded == ([transcript] if transcript else [])
    assert models.generated_roles == (
        ["abstract"] if transcript and indexing_mode == "generative" else []
    )
    if transcript:
        unit = store.units[0]
        assert unit["kind"] == "resource_passage"
        assert unit["locator"]["source_version"] == 3
        assert unit["locator"]["start_ms"] == 0
        assert unit["locator"]["end_ms"] == 2400
    else:
        assert store.stages["abstract_state"] == "skipped"
        assert not store.units


@pytest.mark.parametrize("has_page_index", [True, False])
def test_light_scan_is_a_citable_pixel_passage_without_duplicate_embedding(has_page_index):
    class PageStore(MemoryStore):
        def publish_resource_page_embeddings(self, evidence, page, vectors, *, layout_blocks=None):
            self.projection = (evidence, page, vectors)

    store = PageStore(
        content=(MEDICAL_FIXTURES / "bilingual/en-scanned.pdf").read_bytes(),
        media_type="application/pdf",
    )
    store.config = store.config.model_copy(update={"models": IMAGE_EMBEDDING_MODELS})
    if has_page_index:
        store.generation_id = index_generation(store.config, IMAGE_EMBEDDING_ENV)
    saved = store.resource_metadata().model_copy(
        update={"indexing_mode": "light", "filename": "report.pdf"}
    )
    store.resource_metadata = lambda: saved
    models = LocalModels()
    index_source._resource(store, models)

    assert models.generated_roles == []
    [image] = models.embedded
    assert isinstance(image, ImageEmbeddingInput) and image.png.startswith(b"\x89PNG")
    [unit] = store.units
    assert unit["locator"]["page"] == 1
    assert unit["locator"]["content_kind"] == "image"
    assert unit["locator"]["source_version"] == 3
    assert store.stages["source_searchable"] is True
    assert store.stages["parse_coverage"] == "complete"
    assert store.stages["abstract_state"] == "skipped"
    if has_page_index:
        evidence, page, vectors = store.projection
        assert (evidence, page) == (unit["evidence_id"], 1)
        assert list(vectors) == [("image", 0, unit["vector"])]


def _light_visual_store(media_type):
    content = (
        (MEDICAL_FIXTURES / "bilingual/en-scanned.pdf").read_bytes()
        if media_type == "application/pdf"
        else base64.b64decode((MEDICAL_FIXTURES / "synthetic-lab-report.png.b64").read_text())
    )
    return MemoryStore(content=content, media_type=media_type)


@pytest.mark.parametrize("media_type", ["application/pdf", "image/png"])
def test_light_without_pixel_support_never_falls_back_to_vision(media_type):
    store = _light_visual_store(media_type)
    saved = store.resource_metadata().model_copy(update={"indexing_mode": "light"})
    store.resource_metadata = lambda: saved
    models = LocalModels()
    with pytest.raises(ResourceParseError, match="image embedding"):
        index_source._resource(store, models)
    assert not models.generated_roles and not store.units


def test_light_skips_abstract_even_when_configured_and_short_title_is_supplied():
    store = MemoryStore(content=b"A short titled resource.")
    store.source["title"] = "Caller title"
    saved = store.resource_metadata().model_copy(update={"indexing_mode": "light"})
    store.resource_metadata = lambda: saved
    models = LocalModels()
    index_source._resource(store, models)
    assert store.stages["abstract_state"] == "skipped"
    assert store.units[0]["text"] == "A short titled resource."
    assert not models.generated_roles


@pytest.mark.parametrize(
    "media_type, filename, locator, quote",
    [
        ("image/png", "friday.png", "image:0001", "friday.png"),
        ("application/pdf", "scan.pdf", "pdf:page:0001:image", "PDF page 1"),
    ],
)
def test_light_image_labels_cannot_support_a_source_quote(media_type, filename, locator, quote):
    from oam.contracts.resources import ResourceTemporalAnnotation

    store = _light_visual_store(media_type)
    store.config = store.config.model_copy(update={"models": IMAGE_EMBEDDING_MODELS})
    annotation = ResourceTemporalAnnotation(
        locator=locator,
        role="date_reference",
        start="2026-10-07T00:00:00Z",
        end="2026-10-08T00:00:00Z",
        quote=quote,
    )
    metadata = store.resource_metadata().model_copy(
        update={
            "indexing_mode": "light",
            "filename": filename,
            "file_upload": True,
            "temporal_annotations": [annotation],
        }
    )
    store.resource_metadata = lambda: metadata
    store.insert_annotation = lambda *args, **kwargs: None
    models = LocalModels()
    with pytest.raises(ValueError, match="annotation locator"):
        index_source._resource(store, models)
    assert not store.units and not models.embedded and not models.generated_roles
