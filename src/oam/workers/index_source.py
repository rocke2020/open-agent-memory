"""Process one durable source claim through compatible indexing checkpoints."""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import time
from collections import deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import suppress
from dataclasses import replace
from importlib.resources import files
from itertools import combinations, groupby, islice
from uuid import uuid4

import jieba
import psycopg
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from oam.config import OAMConfig
from oam.contracts.evidence import EvidenceAppendRequest, MessageRole, resource_user_index
from oam.governance.cleanup import cleanup_claim, cleanup_removal_claim
from oam.indexing.assistant_recaps import select_assistant_facts
from oam.indexing.budget import GenerationBudgetRejection
from oam.indexing.chunker import TextChunk, resume_chunks
from oam.indexing.entity_names import normalize_entity_text
from oam.indexing.extraction import (
    OPTIONAL_ENTITY_DIAGNOSTICS,
    ExtractionError,
    FactExtraction,
    extract_facts,
    extraction_envelope,
    model_input_tokens,
)
from oam.indexing.grouping import (
    ExtractionPassage,
    extract_group,
    group_envelope,
    plan_extraction_groups,
)
from oam.indexing.identity import (
    INDEX_RECIPE,
    PLAIN_TEXT_OPENING_GENERATION_PREFIX,
    PLAIN_TEXT_OPENING_WORDS,
    RESOURCE_PAGE_EMBEDDING_GENERATION_SUFFIX,
    TEXT_RESOURCE_PAGE_EMBEDDING_GENERATION_SUFFIX,
    index_generation,
    pdf_layout_enabled,
)
from oam.indexing.language import LANGUAGE_SAMPLE_CHARS, detect_source_language
from oam.indexing.references import eligible_reference_ids, freeze_extraction_references
from oam.indexing.resource_facts import extract_resource_facts
from oam.indexing.resource_support import (
    publish_subjects,
    published_reply,
    resolve_documents,
    supporting_spans,
    wait_for_resources,
)
from oam.indexing.store import (
    IndexStore,
    SourceStageFailures,
    extraction_group_id,
    input_digest,
    stable_id,
)
from oam.indexing.weekdays import resolve_weekdays
from oam.models.embedding_inputs import configured_embedding_admission
from oam.models.embedding_text import document_prefix, resource_title_hint
from oam.models.protocols import system_for_generation_input
from oam.models.runtime import ModelOutputError, RuntimeModels, retryable_model_http_error
from oam.workers.claims import claim_one

ABSTRACT_WORD_LIMIT = 400
# Segment Han runs separately and count contractions and hyphenated words as one word each.
_ABSTRACT_WORD_PARTS = re.compile(
    r"([\u3400-\u9fff]+)|[^\W_\u3400-\u9fff]+(?:['’-][^\W_\u3400-\u9fff]+)*"
)
ABSTRACT_SYSTEM = (
    files("oam.resources")
    .joinpath("abstract-prompt.txt")
    .read_text(encoding="utf-8")
    .rstrip("\n")
    .format(max_words=ABSTRACT_WORD_LIMIT)
)
PDF_VISION_SYSTEM = (
    files("oam.resources")
    .joinpath("pdf-vision-system-prompt.txt")
    .read_text(encoding="utf-8")
    .rstrip("\n")
)
PDF_VISION_USER_TEMPLATE = (
    files("oam.resources")
    .joinpath("pdf-vision-user-prompt.txt")
    .read_text(encoding="utf-8")
    .rstrip("\n")
)
IMAGE_VISION_SYSTEM = (
    files("oam.resources")
    .joinpath("image-vision-system-prompt.txt")
    .read_text(encoding="utf-8")
    .rstrip("\n")
)
IMAGE_VISION_USER = (
    files("oam.resources")
    .joinpath("image-vision-user-prompt.txt")
    .read_text(encoding="utf-8")
    .rstrip("\n")
)
PDF_NATIVE_PARSE_REVISION = 2
PDF_VECTOR_FIGURE_PARSE_REVISION = 3
PDF_VISUAL_PARSE_REVISION = 4
LEGACY_RESOURCE_PARSE_REVISION = 1
PASSAGE_EMBED_BATCH_SIZE = 16
EXTRACTION_WINDOW_BATCHES = 2


def _ingestion_counter(config, models):
    return _embedding_admission(config, models).counter


def _embedding_admission(config, models):
    admission = getattr(models, "embedding_admission", None)
    return admission if admission is not None else configured_embedding_admission(config)


def _embedding_fits(config, models, prefix: str = ""):
    admission = _embedding_admission(config, models)
    if admission.max_input_tokens is None and admission.max_request_tokens is None:
        return None
    if prefix:
        return lambda text: admission.fits(prefix + text)
    return admission.fits


def _indexing_snapshot(store):
    return store.source.get("stage_state", {}).get("indexing_settings", {})


def _embed_source_passages(store, models, texts, *, preserve_input=False):
    return models.embed(
        texts,
        timeout_seconds=store.config.model.attempt_timeout_seconds,
        preserve_input=preserve_input,
        legacy_passage_format="passage_prefix" not in _indexing_snapshot(store),
    )


def process_one(
    config: OAMConfig,
    queue_dsn: str,
    content_dsn: str,
    *,
    models,
    worker_id: str,
    queue_pool: ConnectionPool | None = None,
    content_pool: ConnectionPool | None = None,
) -> bool:
    started = time.monotonic()
    queue_connection = (
        queue_pool.connection(timeout=config.database.pool_acquire_timeout_seconds)
        if queue_pool is not None
        else psycopg.connect(queue_dsn)
    )
    with queue_connection as connection:
        claim = claim_one(
            connection.cursor(),
            worker_id=worker_id,
            attempt_id="attempt_" + uuid4().hex,
            lease_seconds=config.lease.seconds,
            user_concurrency=config.user.concurrency,
            claim_semantic_links=config.worker.claim_semantic_links,
            claim_consolidation_batches=True,
            settle_pdf_conversions=True,
        )
    if claim is None:
        return False
    if isinstance(models, RuntimeModels) and claim.permit_owner is not None:
        models = models.for_attempt(claim.permit_owner)
    if claim.stage == "convert_pdf_page":
        from oam.workers.pdf_conversion import process_pdf_conversion

        process_pdf_conversion(
            config, content_dsn, models=models, claim=claim, worker_id=worker_id, pool=content_pool
        )
        return True
    if claim.stage in {"schedule_collection", "discover_collection"}:
        from oam.resources.collection_imports import process_collection, process_remote_collection

        store = IndexStore(
            content_dsn,
            config,
            claim,
            worker_id,
            index_generation(config, os.environ),
            pool=content_pool,
        )
        try:
            if claim.stage == "discover_collection":
                process_remote_collection(store)
            else:
                process_collection(store)
        except BaseException as error:
            store.fail(error)
            raise
        return True
    if claim.stage == "consolidate_batch":
        from oam.indexing.batch import BatchStore, run_batch

        batch = BatchStore(
            content_dsn,
            config,
            claim,
            worker_id,
            index_generation(config, os.environ),
            pool=content_pool,
        )
        try:
            run_batch(batch, models)
        except BaseException as error:
            batch.fail(error)
            raise
        return True
    if claim.stage in {"cleanup_source", "cleanup_memory", "cleanup_insight"}:
        if content_pool is None:
            if claim.stage == "cleanup_source":
                cleanup_claim(content_dsn, claim, worker_id)
            else:
                cleanup_removal_claim(content_dsn, claim, worker_id)
        else:
            if claim.stage == "cleanup_source":
                cleanup_claim(content_dsn, claim, worker_id, pool=content_pool)
            else:
                cleanup_removal_claim(content_dsn, claim, worker_id, pool=content_pool)
        return True
    if claim.stage == "refresh_profile":
        from oam.profiles.worker import process_profile_claim

        profile_kwargs = {
            "models": models,
            "claim": claim,
            "worker_id": worker_id,
        }
        if content_pool is not None:
            profile_kwargs["pool"] = content_pool
        process_profile_claim(config, content_dsn, **profile_kwargs)
        return True
    store = IndexStore(
        content_dsn,
        config,
        claim,
        worker_id,
        index_generation(config, os.environ),
        pool=content_pool,
    )
    config = store.config
    if store.source["input_role"] == "interaction":
        from oam.indexing.budget import SourceBudgetModels

        models = SourceBudgetModels(store, models)
    try:
        if claim.stage == "index_semantic_links":
            from oam.workers.semantic_links import process_semantic_claim

            process_semantic_claim(store)
            return True
        if claim.stage == "consolidate":
            from oam.governance.repair import repair_insights

            if repair_insights(store, models):
                with store.transaction() as connection:
                    store.guard(connection)
                    store.readiness(connection, insights_ready=True)
                store.finish()
                return True
            with store.transaction() as connection:
                store.guard(connection)
                rows = connection.execute(
                    "SELECT DISTINCT m.memory_id FROM memories m "
                    "JOIN support s USING(tenant_id,user_id,memory_id) "
                    "JOIN evidence e USING(tenant_id,user_id,evidence_id) "
                    "WHERE m.tenant_id=%s AND m.user_id=%s AND e.source_id=%s "
                    "AND e.source_version=%s AND m.lifecycle_state='active' "
                    "ORDER BY m.memory_id",
                    (*store.key, store.source["source_id"], store.source["source_version"]),
                ).fetchall()
            new_fact_ids = [row[0] for row in rows]
            _insights(store, models, new_fact_ids)
            store.finish()
            return True
        if store.source["input_role"] == "evidence_resource":
            _resource(store, models)
            store.finish()
            return True
        if store.source["input_role"] == "profile_resource":
            store.finish()
            return True
        if store.source["input_role"] != "interaction":
            raise ValueError("this source processor requires eligible interactions")
        request = EvidenceAppendRequest.model_validate_json(bytes(store.source["original_bytes"]))
        inline_manifest = _read_inline_semantic_state(store)
        if inline_manifest is not None:
            from oam.workers.semantic_links import process_semantic_claim

            process_semantic_claim(store, inline=True)
            return True
        with store.model_pipeline():
            fact_ids, extraction_diagnostics = _index_interaction(config, store, models, request)
        linked = any(message.resource_refs for message in request.messages)
        if linked:
            if wait_for_resources(store, request):
                logging.getLogger(__name__).info(
                    "oam.index.resource_wait operation_id=%s elapsed_ms=%.1f",
                    claim.operation_id,
                    (time.monotonic() - started) * 1000,
                )
                return True
            _verify_replies(store, models, request, fact_ids, extraction_diagnostics)
        from oam.indexing.links import build_temporal_links

        with store.transaction() as connection:
            store.guard(connection)
            links = build_temporal_links(
                connection, store.authority, config, store.generation_id, fact_ids
            )
            from oam.indexing.links import SEMANTIC_LINK_RECIPE

            manifest = {
                "source_id": store.source["source_id"],
                "source_version": store.source["source_version"],
                "generation_id": store.generation_id,
                "seed_ids": sorted(set(fact_ids)),
                "recipe": SEMANTIC_LINK_RECIPE,
            }
            store.summarize_usage(connection)
            omissions = sum(
                (d.get("field"), d.get("code")) in OPTIONAL_ENTITY_DIAGNOSTICS
                for d in extraction_diagnostics
            )
            store.readiness(
                connection,
                memory_ready=True,
                **(
                    {
                        "resource_verification": "partial"
                        if any(d.get("field") == "resource_support" for d in extraction_diagnostics)
                        else "complete"
                    }
                    if linked
                    else {}
                ),
                extraction_coverage="partial"
                if len(extraction_diagnostics) > omissions
                else "complete",
                **({"entity_coverage": "partial"} if omissions else {}),
                extraction_diagnostics=extraction_diagnostics,
                temporal_links_ready=True,
                link_coverage=links,
                semantic_link_manifest=manifest,
                semantic_links_status="pending",
                links_ready=False,
            )
            store.finish(enqueue_semantic=True, connection=connection)
        print(
            json.dumps(
                {
                    "stage": "semantic_queued",
                    "operation_id": store.claim.operation_id,
                    "generation_id": store.generation_id,
                    "seeds": len(manifest["seed_ids"]),
                    "elapsed_ms": round((time.monotonic() - started) * 1000, 2),
                }
            ),
            flush=True,
        )
    except BaseException as error:
        print(
            json.dumps(
                {
                    "stage": "index_claim_failed",
                    "operation_id": store.claim.operation_id,
                    "claim_stage": claim.stage,
                    "error_type": type(error).__name__,
                    "elapsed_ms": round((time.monotonic() - started) * 1000, 2),
                }
            ),
            flush=True,
        )
        store.fail(error)
        raise
    return True


def _read_inline_semantic_state(store):
    with store.transaction() as connection:
        store.guard(connection)
        state = (
            connection.execute(
                "SELECT stage_state FROM operations WHERE tenant_id=%s AND user_id=%s "
                "AND operation_id=%s",
                (*store.key, store.claim.operation_id),
            ).fetchone()[0]
            or {}
        )
        if not state.get("memory_ready") or not state.get("temporal_links_ready"):
            return None
        # Older source claims committed temporal readiness before the semantic marker.
        if "semantic_link_manifest" not in state and "semantic_links_status" not in state:
            return None
        store.mark_inline_semantic()
        return store.semantic_seed_manifest(connection)


def _log_quote_overlap(operation_id, group_id, singleton_id, facts, vectors):
    if len(facts) < 2:
        return

    contained_pairs = 0
    best = None
    for (left, left_vector), (right, right_vector) in combinations(
        zip(facts, vectors, strict=True), 2
    ):
        if left_vector is None or right_vector is None:
            continue
        if (left.passage_id or singleton_id) != (right.passage_id or singleton_id):
            continue
        # Both quotes are unique in their owning passage. Substring containment
        # therefore means the shorter quote's entire source span is shared.
        if left.quote not in right.quote and right.quote not in left.quote:
            continue
        contained_pairs += 1
        left_norm, right_norm = math.hypot(*left_vector), math.hypot(*right_vector)
        if not left_norm or not right_norm:
            continue
        cosine = sum(
            (x / left_norm) * (y / right_norm)
            for x, y in zip(left_vector, right_vector, strict=True)
        )
        if best is None or cosine > best[0]:
            best = (cosine, left.output_index, right.output_index)

    if best is None:
        return
    report = json.dumps(
        {
            "stage": "quote_overlap",
            "operation_id": operation_id,
            "group_id": group_id,
            "contained_pairs": contained_pairs,
            "top_pair": best[1:],
            "cosine": round(best[0], 4),
        }
    )
    # A lost optional log must not interrupt indexing after fact publication.
    with suppress(OSError, ValueError):
        print(report, flush=True)


def _embed_facts(store, models, group_id, texts, checkpoint, replay=None):
    if not texts:
        return ()
    config = store.config
    prefix = _indexing_snapshot(store).get("passage_prefix") or ""
    admission = _embedding_admission(config, models)
    # Keep the ordinal key used by existing KinFRA checkpoints, even for a one-fact group.
    legacy_singleton_keys = (
        config.models.embedding is not None
        and config.models.embedding.protocol == "kinfra_multimodal"
    )
    vectors = []
    prefixed = (prefix + text for text in texts) if prefix else texts
    for offset, batch in admission.text_batches(prefixed, allow_trimming=True):
        key = [group_id, offset] if legacy_singleton_keys or len(batch) < len(texts) else [group_id]
        batch_id = stable_id("facts_batch", key)
        embedding_texts = (
            admission.prepare_passages(texts[offset : offset + len(batch)], prefix)
            if prefix
            else batch
        )
        embedded = checkpoint(
            "facts_embed:" + batch_id,
            embedding_texts,
            lambda inputs=embedding_texts: _embed_source_passages(
                store, models, inputs, preserve_input=bool(prefix)
            ),
            **({"replay": replay} if replay is not None else {}),
        )
        vectors.extend(embedded["vectors"])
    return vectors


def _verify_replies(store, models, request, fact_ids, diagnostics):
    for index, message in enumerate(request.messages):
        if not message.resource_refs:
            continue
        with store.transaction() as connection:
            store.guard(connection, require_active_generation=True)
            completed = published_reply(connection, store, message)
            if completed is not None:
                fact_ids.extend(completed)
                continue
            snapshot = resolve_documents(connection, store, request, index)
        user_index, offered, prior = snapshot
        result = (
            extract_resource_facts(
                store,
                models,
                request.messages[user_index],
                message,
                [p for _, p in offered.values()],
                prior,
            )
            if offered
            else None
        )
        if result is None:
            diagnostics.append(
                {
                    "message_id": message.message_id,
                    "field": "resource_support",
                    "code": "input_too_long" if offered else "resource_unavailable",
                }
            )
            continue
        diagnostics.extend(
            {"message_id": message.message_id, **d.model_dump()} for d in result.diagnostics
        )
        group_id = stable_id(
            "assisted_reply",
            store.generation_id,
            request.source_id,
            request.source_version,
            message.message_id,
        )
        texts = tuple(fact.text for fact in result.facts)
        vectors = _embed_facts(store, models, group_id, texts, store.checkpoint)
        fact_ids.extend(
            _publish_facts(
                store,
                {
                    group_id: (
                        message,
                        None,
                        None,
                        TextChunk(
                            message.content,
                            0,
                            len(message.content),
                            "",
                            0,
                        ),
                    )
                },
                result,
                vectors,
                texts=texts,
                metadata=request,
                diagnostics=diagnostics,
                linked=(index, snapshot),
            )
        )


def _index_interaction(config, store, models, request):
    prefix = _indexing_snapshot(store).get("passage_prefix") or ""
    saved_passages, saved_facts, extraction_diagnostics, unfinished = store.resume_source()
    if extraction_diagnostics:
        with store.transaction() as connection:
            store.guard(connection)
            store.readiness(connection, extraction_diagnostics=extraction_diagnostics)
    fact_ids = sorted({fact for values in saved_facts.values() for fact in values})
    pending_extractions = []
    extraction_failures = []
    capacity = config.provider.llm_concurrency
    window = EXTRACTION_WINDOW_BATCHES * capacity
    current_stage = "extraction_pipeline"

    def checkpoint(stage, inputs, produce, **options):
        nonlocal current_stage
        current_stage = stage
        return store.checkpoint(stage, inputs, produce, **options)

    def submit_extraction(members):
        passages = tuple(by_passage[item[0]] for item in members)
        group_id = extraction_group_id([item[0] for item in members])
        if len(members) == 1:
            passage_id, chunk, message, _, _, extraction_input, vector = members[0]
            extraction_envelope(
                chunk=chunk,
                config=config,
                message_role=message.role.value,
                mentioned_at=message.event_time,
                reference_timezone=request.reference_timezone,
            )
        else:
            envelope = group_envelope(passages, config, request.reference_timezone)
            extraction_input = dict(envelope)
            vector = members[0][-1]
        references = []
        if config.extraction.reference_max_facts:
            options = (
                {}
                if len(members) == 1
                else {
                    "vectors": tuple(item[-1] for item in members),
                }
            )
            # Offer identity context using existing passage vectors; recall ranking
            # and answer-context assembly are separate consumers of stored evidence.
            references = freeze_extraction_references(
                store,
                group_id,
                vector,
                extraction_input,
                (members[0][4]["message_index"], members[0][4]["passage_index"]),
                **options,
            )
            extraction_input["reference_facts"] = references
        if len(members) == 1:

            def produce(chunk=chunk, message=message, references=references):
                return extract_facts(
                    models,
                    chunk=chunk,
                    config=config,
                    message_role=message.role.value,
                    complete_message=passages[0].complete_message,
                    mentioned_at=message.event_time,
                    reference_timezone=request.reference_timezone,
                    timeout_seconds=config.model.attempt_timeout_seconds,
                    references=tuple(references),
                    check_retry_claim=store.check_retry_claim,
                )
        else:

            def produce(passages=passages, references=references):
                return extract_group(
                    models,
                    passages=passages,
                    config=config,
                    reference_timezone=request.reference_timezone,
                    timeout_seconds=config.model.attempt_timeout_seconds,
                    references=tuple(references),
                    check_retry_claim=store.check_retry_claim,
                )

        def produce_with_passages(produce=produce, passages=passages):
            owners = {
                p.passage_id if len(passages) > 1 else None: request.messages[p.message_index]
                for p in passages
                if p.complete_message
            }
            result = resolve_weekdays(produce(), owners, request.reference_timezone)
            result = select_assistant_facts(result, owners, references)
            return {
                **result.model_dump(mode="json"),
                "_passage_ids": [passage.passage_id for passage in passages],
            }

        future = extraction_executor.submit(
            store.checkpoint, "extract:" + group_id, extraction_input, produce_with_passages
        )
        pending_extractions.append((members, group_id, future))
        if len(pending_extractions) >= window:
            publish_extractions(wait_for_one=True)

    def publish_group(group_id, owners, result, *, replay=None, already_published=()):
        first_passage_id = next(iter(owners))
        texts = tuple(
            f"Assistant: {fact.quote}"
            if owners[fact.passage_id or first_passage_id][0].role == MessageRole.ASSISTANT
            else fact.text
            for fact in result.facts
        )
        # An overlapping result may add links between facts already restored by another group.
        if replay is not None and replay.fact_ids <= already_published:
            vectors = (None,) * len(texts)
        else:
            vectors = _embed_facts(store, models, group_id, texts, checkpoint, replay)
        published_ids = _publish_facts(
            store,
            owners,
            result,
            vectors,
            texts=texts,
            metadata=request,
            diagnostics=extraction_diagnostics,
            replay=replay,
            already_published=already_published,
        )
        _log_quote_overlap(
            store.claim.operation_id, group_id, first_passage_id, result.facts, vectors
        )
        fact_ids.extend(published_ids)
        return published_ids

    def claims_earlier_name(output, earlier):
        # An earlier user may have declared a name that a later response echoes.
        # This is only a publication dependency. The repository still decides identity.
        if not earlier:
            return False
        names = {
            normalize_entity_text(m["name"])
            for fact in output["facts"]
            for m in fact.get("entity_mentions", ())
            if m["decision"] == "new"
        }
        return bool(names) and any(
            name in text
            for members, _, _ in earlier
            for _, chunk, message, *_ in members
            if message.role == MessageRole.USER
            for text in (normalize_entity_text(chunk.text),)
            for name in names
        )

    def publish_extractions(*, wait_for_one=False):
        while True:
            ready = []
            deferred = []
            waiting = []
            for item in pending_extractions:
                future = item[2]
                if not future.done():
                    waiting.append(future)
                elif future.exception() is not None or not claims_earlier_name(
                    future.result(), deferred
                ):
                    ready.append(item)
                    if len(ready) == capacity:
                        break
                    continue
                deferred.append(item)
            if ready:
                break
            if not wait_for_one or not waiting:
                return
            # Waiting on an already complete dependent would spin.
            wait(waiting, return_when=FIRST_COMPLETED)
        ready_futures = {item[2] for item in ready}
        pending_extractions[:] = [
            item for item in pending_extractions if item[2] not in ready_futures
        ]
        extracted = []
        for _, group_id, future in ready:
            try:
                extracted.append(future.result())
            except BaseException as error:
                extraction_failures.append(("extract:" + group_id, error))
                extracted.append(error)
        failures = []
        publishable = []
        for members, group_id, output in zip(
            [item[0] for item in ready], [item[1] for item in ready], extracted, strict=True
        ):
            if isinstance(output, BaseException):
                failures.append((group_id, output))
                continue
            result = FactExtraction.model_validate(
                {key: value for key, value in output.items() if key != "_passage_ids"}
            )
            extraction_diagnostics.extend(
                {"passage_id": group_id, **diagnostic.model_dump(mode="json")}
                for diagnostic in (*result.diagnostics, *result.entity_omissions)
            )
            if result.facts:
                publishable.append((group_id, members, result))
        if failures:
            raise failures[0][1]
        for group_id, members, result in publishable:
            owners = {item[0]: (item[2], item[3], item[4], item[1]) for item in members}
            publish_group(group_id, owners, result)

    def passage_locator(message, message_index, passage_index):
        return {
            "source_id": store.source["source_id"],
            "source_version": store.source["source_version"],
            "message_id": message.message_id,
            "message_index": message_index,
            "role": message.role.value,
            "passage_index": passage_index,
        }

    prepared = []
    chunking_started = time.monotonic()
    total_chunks = 0
    previous = ""
    assisted = {
        position
        for index, message in enumerate(request.messages)
        if message.resource_refs
        for position in range(resource_user_index(request.messages, index) + 1, index + 1)
    }
    for message_index, message in enumerate(request.messages):
        # Assisted replies are immutable transcript material. Only individually verified
        # spans may enter the index, including the preceding context of the next message.
        if not message.learning_eligible or message_index in assisted:
            previous = ""
            continue
        evidence_id = stable_id(
            "evidence",
            store.generation_id,
            store.source["source_id"],
            store.source["source_version"],
            message.message_id,
        )
        saved = saved_passages.get(message_index, [])
        if [item[0] for item in saved] != list(range(len(saved))):
            raise ValueError("published passage order is incomplete")
        chunks = resume_chunks(
            message.content,
            [item[1] for item in saved],
            config.chunk.ingestion,
            previous_context=previous,
            counter=_ingestion_counter(config, models),
            embedding_fits=_embedding_fits(config, models, prefix),
        )
        total_chunks += len(chunks)
        for passage_index, chunk in enumerate(chunk for chunk in chunks if chunk.text.strip()):
            passage_id = stable_id("passage", evidence_id, passage_index)
            if passage_index < len(saved) and saved[passage_index][2] != passage_id:
                raise ValueError("published passage identity does not match source")
            prepared.append((passage_id, chunk, message, evidence_id, message_index, passage_index))
        previous = message.content
    logging.getLogger(__name__).info(
        "oam.index.chunking source_id=%s generation=%s recipe=%s messages=%d "
        "chunks=%d blank_chunks_skipped=%d target_tokens=%d max_tokens=%d duration_ms=%.1f",
        store.source["source_id"],
        store.generation_id,
        INDEX_RECIPE,
        len(request.messages),
        len(prepared),
        total_chunks - len(prepared),
        config.chunk.ingestion.target_estimated_tokens,
        config.chunk.ingestion.max_estimated_tokens,
        (time.monotonic() - chunking_started) * 1000,
    )
    by_passage = {
        item[0]: ExtractionPassage(
            item[0],
            item[1],
            item[2].role.value,
            item[2].event_time,
            item[4],
            complete_message=item[1].text == item[2].content,
        )
        for item in prepared
    }
    replays = {}
    if unfinished:
        from oam.indexing.store import StaleIndexWork

        prepared_owners = {
            passage_id: (message, evidence_id, passage_locator(message, index, ordinal), chunk)
            for passage_id, chunk, message, evidence_id, index, ordinal in prepared
        }
        active_ids = set(fact_ids)
        for saved in unfinished:
            if not set(saved.members) <= prepared_owners.keys():
                raise StaleIndexWork("saved extraction passage is incompatible with its source")
            replays.setdefault(saved.members[0], []).append(saved)
            for passage in saved.members:
                saved_facts.setdefault(passage, set())

    def publish_replays(passage_id):
        # Checkpoints are read by stage key, which carries no source ordering.
        for saved in replays.pop(passage_id, ()):
            while claims_earlier_name(saved.output, pending_extractions):
                publish_extractions(wait_for_one=True)
            owners = {passage: prepared_owners[passage] for passage in saved.members}
            result = FactExtraction.model_validate(
                {key: value for key, value in saved.output.items() if key != "_passage_ids"}
            )
            group_id = extraction_group_id(list(saved.members))
            active_ids.update(
                publish_group(group_id, owners, result, replay=saved, already_published=active_ids)
            )

    # Checkpoint keys include the original group membership. Removing completed passages
    # before planning can change the boundaries of wholly unfinished groups.
    groups = plan_extraction_groups(tuple(by_passage.values()), config, request.reference_timezone)
    ending_groups = {}
    for group in groups:
        for completed, run in groupby(group, lambda passage: passage.passage_id in saved_facts):
            if completed:
                continue
            pending = tuple(run)
            pending_groups = (
                (group,)
                if len(pending) == len(group)
                else plan_extraction_groups(pending, config, request.reference_timezone)
            )
            for pending_group in pending_groups:
                ids = tuple(passage.passage_id for passage in pending_group)
                ending_groups[ids[-1]] = ids
    published = {}
    extraction_executor = ThreadPoolExecutor(max_workers=capacity, thread_name_prefix="oam-extract")
    try:
        admission = _embedding_admission(config, models)
        texts = (prefix + chunk.text for _, chunk, _, _, _, _ in prepared)
        for offset, embedding_texts in admission.text_batches(
            texts, max_items=PASSAGE_EMBED_BATCH_SIZE, allow_trimming=not prefix
        ):
            batch = prepared[offset : offset + len(embedding_texts)]
            if all(item[0] in saved_facts for item in batch):
                for item in batch:
                    publish_replays(item[0])
                continue
            batch_id = stable_id("passage_batch", [item[0] for item in batch])
            embedded = checkpoint(
                "passage:" + batch_id,
                embedding_texts,
                lambda inputs=embedding_texts: _embed_source_passages(
                    store, models, inputs, preserve_input=bool(prefix)
                ),
            )
            for (
                passage_id,
                chunk,
                message,
                evidence_id,
                message_index,
                passage_index,
            ), vector in zip(batch, embedded["vectors"], strict=True):
                if passage_id in saved_facts:
                    publish_replays(passage_id)
                    continue
                locator = passage_locator(message, message_index, passage_index)
                with store.transaction() as connection:
                    store.guard(connection)
                    connection.execute(
                        "INSERT INTO evidence(tenant_id,user_id,evidence_id,source_id,"
                        "source_version,"
                        "accepted_seq,content_text,event_time,learning_eligible,status) "
                        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,true,'active') ON CONFLICT DO NOTHING",
                        (
                            *store.key,
                            evidence_id,
                            store.source["source_id"],
                            store.source["source_version"],
                            store.source["accepted_seq"],
                            message.content,
                            message.event_time,
                        ),
                    )
                    connection.execute(
                        "INSERT INTO passages(tenant_id,user_id,passage_id,evidence_id,"
                        "parse_revision,"
                        "locator,normalized_text,generation_id,visible_from) "
                        "VALUES (%s,%s,%s,%s,1,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                        (
                            *store.key,
                            passage_id,
                            evidence_id,
                            Jsonb(locator),
                            chunk.text,
                            store.generation_id,
                            store.source["accepted_seq"],
                        ),
                    )
                    store.insert_unit(
                        connection,
                        unit_id=passage_id,
                        kind="passage",
                        text=chunk.text,
                        vector=vector,
                        locator=locator,
                        evidence_id=evidence_id,
                        passage_id=passage_id,
                        mentioned_at=message.event_time,
                        source_created_at=request.source_created_at,
                        source_updated_at=request.source_updated_at,
                        ordinal=passage_index,
                    )
                    for index, annotation in enumerate(message.temporal_annotations):
                        first = message.content.index(annotation.quote)
                        if first < chunk.end and chunk.start < first + len(annotation.quote):
                            store.insert_annotation(
                                connection,
                                passage_id,
                                annotation,
                                origin="caller",
                                ordinal=index,
                                reference_timezone=request.reference_timezone,
                            )
                    store.readiness(connection, source_searchable=True)
                extraction_input = {
                    "text": chunk.text,
                    "context": chunk.previous_context,
                    "role": message.role.value,
                    "mentioned_at": message.event_time.isoformat(),
                }
                if request.reference_timezone is not None:
                    extraction_input["reference_timezone"] = request.reference_timezone
                published[passage_id] = (
                    passage_id,
                    chunk,
                    message,
                    evidence_id,
                    locator,
                    extraction_input,
                    vector,
                )
                if passage_id not in ending_groups:
                    continue
                submit_extraction(
                    [published.pop(identifier) for identifier in ending_groups[passage_id]]
                )
            publish_extractions()
        while pending_extractions:
            publish_extractions(wait_for_one=True)
    except BaseException as error:
        for _, _, future in pending_extractions:
            future.cancel()
        extraction_executor.shutdown(wait=True, cancel_futures=True)
        for _, group_id, future in pending_extractions:
            if not future.cancelled() and future.exception() is not None:
                extraction_failures.append(("extract:" + group_id, future.exception()))
        if not any(failure is error for _, failure in extraction_failures):
            extraction_failures.append((current_stage, error))
        stage, failure = extraction_failures[0]
        store.mark_deferred_failure_stage(stage)
        if len(extraction_failures) > 1:
            if all(retryable_model_http_error(error) for _, error in extraction_failures) or all(
                isinstance(error, GenerationBudgetRejection)
                and not error.has_prior_generation_usage
                for _, error in extraction_failures
            ):
                raise failure from None
            raise SourceStageFailures(tuple(error for _, error in extraction_failures)) from failure
        raise
    else:
        extraction_executor.shutdown(wait=True)
    return fact_ids, extraction_diagnostics


def _resource_embedding_batch(store, models, batch):
    members = [(passage_id, digest) for passage_id, digest, _ in batch]
    texts = tuple(text for _, _, text in batch)

    def embed():
        result = _embed_source_passages(store, models, texts)
        if len(result.vectors) != len(members):
            raise ModelOutputError("Resource embedding batch length mismatch", usage=result.usage)
        return {**result.model_dump(mode="json"), "resource_passages": members}

    stage = "passage:" + stable_id("resource_batch", members)
    return store.checkpoint(stage, texts, embed)["vectors"]


def _resource_passage_vectors(
    store,
    models,
    passages,
    *,
    plain_text_source: str | None,
    prefix: str,
    require_full_text: bool,
    hinted_prefix: str = "",
):
    cached = {}
    for stage, digest, output in store.resource_embedding_checkpoints():
        members = output.get("resource_passages")
        if members is None:
            passage_id = stage.removeprefix("passage:").split(":recipe=", 1)[0]
            members = [(passage_id, digest.hex())]
        for (passage_id, text_digest), vector in zip(members, output["vectors"], strict=True):
            cached.setdefault((passage_id, text_digest), vector)

    admission = _embedding_admission(store.config, models)
    max_items = min(
        PASSAGE_EMBED_BATCH_SIZE, admission.max_request_items or PASSAGE_EMBED_BATCH_SIZE
    )
    max_tokens = admission.max_request_tokens
    input_limit = min(
        (limit for limit in (admission.max_input_tokens, max_tokens) if limit is not None),
        default=None,
    )
    opening = ""
    # Admission keeps the owner's saved generation when runtime settings change.
    if plain_text_source is not None and store.generation_id.startswith(
        PLAIN_TEXT_OPENING_GENERATION_PREFIX
    ):
        words = islice(re.finditer(r"\S+", plain_text_source), PLAIN_TEXT_OPENING_WORDS)
        opening = " ".join(word.group() for word in words) + "\n\n"
        if input_limit is not None and admission.counter.count(opening) >= input_limit:
            opening = ""
    batch = []
    batch_tokens = 0
    opening_prefix = opening if require_full_text else prefix + opening
    for passage_id, block in passages:
        text = prefix + block.text
        if opening:
            opened = opening_prefix + block.text
            if input_limit is not None:
                opened = admission.counter.truncate(opened, input_limit)
            if opened[len(opening_prefix) :].strip():
                text = prefix + opened if require_full_text else opened
        if hinted_prefix and admission.fits(hinted := hinted_prefix + block.text):
            text = hinted
        elif require_full_text:
            admission.validate((text,))
        elif prefix:
            (text,) = admission.prepare_passages((text[len(prefix) :],), prefix)
        digest = input_digest(text).hex()
        saved = cached.get((passage_id, digest))
        tokens = admission.counter.count(text) if max_tokens is not None and saved is None else 0
        if batch and (
            saved is not None
            or len(batch) == max_items
            or (max_tokens is not None and batch_tokens + tokens > max_tokens)
        ):
            yield from _resource_embedding_batch(store, models, batch)
            batch, batch_tokens = [], 0
        if saved is not None:
            yield saved
        else:
            batch.append((passage_id, digest, text))
            batch_tokens += tokens
    if batch:
        yield from _resource_embedding_batch(store, models, batch)


def _resource(store, models):
    from pydantic import ValidationError

    from oam.contracts.resources import MAX_RESOURCE_TITLE_CHARS, RESOURCE_TITLE, ResourceMediaType
    from oam.resources.audio import AUDIO_TYPES
    from oam.resources.html import parse_html
    from oam.resources.images import prepare_image_for_vision
    from oam.resources.limits import enforce_byte_limit
    from oam.resources.originals import OriginalDescriptor
    from oam.resources.pdf_isolated import inspect_page_figures, inspect_pdf, render_page
    from oam.resources.types import ParsedBlock, ResourceParseError

    content = bytes(store.source["original_bytes"])
    original = OriginalDescriptor.from_bytes(media_type=store.source["media_type"], content=content)
    metadata = store.resource_metadata()
    light = metadata.indexing_mode == "light"
    saved_passages = store.resource_passages()
    abstract_current = store.source.get("stage_state", {}).get("abstract_state") == "current"
    annotated_locators = {annotation.locator for annotation in metadata.temporal_annotations}
    title_aware = store.config.resource.passage_embedding_format == "title_text"
    snapshot = _indexing_snapshot(store)
    literal_prefix = snapshot.get("passage_prefix")
    titles = literal_prefix is None and title_aware
    # Keep the accepted format's split points. Annotations can name an exact block offset.
    prefix = document_prefix(metadata.filename) if titles else literal_prefix or ""
    fit = _embedding_fits(store.config, models, prefix)

    spans = {}
    visual_inputs = {}
    scan_pages: dict[str, int] = {}
    scan_vectors = {}
    partial_file = False
    pages = ()
    rendered_pixels = 0
    page_embeddings_enabled = store.config.resource_page_embeddings_enabled
    page_generation = store.generation_id.endswith(RESOURCE_PAGE_EMBEDDING_GENERATION_SUFFIX)
    pdf_layout = pdf_layout_enabled(
        store.generation_id,
        opted_in=_indexing_snapshot(store).get("pdf_layout_text_grouping") is True,
    )
    pdf_page_embeddings = page_embeddings_enabled and (
        pdf_layout
        or (
            page_generation
            and not store.generation_id.endswith(TEXT_RESOURCE_PAGE_EMBEDDING_GENERATION_SUFFIX)
        )
    )
    if light and original.media_type.value.startswith("image/") and not page_embeddings_enabled:
        raise ResourceParseError("Light image indexing requires image embeddings")
    legacy_image = (
        not light
        and original.media_type in {ResourceMediaType.PNG, ResourceMediaType.JPEG}
        and (not metadata.file_upload or not page_embeddings_enabled)
    )
    processing_error = None
    processing_error_stage = None
    is_audio = original.media_type.value in AUDIO_TYPES.values()
    if is_audio:
        from oam.resources.audio_passages import audio_passages

        blocks, spans = audio_passages(
            store,
            models,
            original,
            metadata.filename,
            saved_passages,
            counter=_ingestion_counter(store.config, models),
            fits=fit,
        )
        source_text = "\n".join(block.text for block in blocks)
    elif original.media_type is ResourceMediaType.TEXT and metadata.file_upload:
        from oam.resources.text_files import text_file_blocks

        enforce_byte_limit(original, store.config.resource)
        source_text = content.decode("utf-8")
        blocks, spans = text_file_blocks(
            source_text,
            metadata.filename,
            saved_passages,
            store.config.chunk.ingestion,
            counter=_ingestion_counter(store.config, models),
            embedding_fits=fit,
        )
    elif original.media_type is ResourceMediaType.TEXT:
        enforce_byte_limit(original, store.config.resource)
        source_text = content.decode("utf-8")
        published = [saved_passages.get(f"text:{index}") for index in range(len(saved_passages))]
        if any(chunk is None for chunk in published):
            raise ResourceParseError("published text Resource passage order is incomplete")
        chunks = tuple(
            chunk
            for chunk in resume_chunks(
                source_text,
                published,
                store.config.chunk.ingestion,
                counter=_ingestion_counter(store.config, models),
                embedding_fits=fit,
            )
            if chunk.text.strip()
        )
        if not chunks:
            raise ResourceParseError("text Resource contains no extractable text")
        blocks = tuple(
            ParsedBlock(locator=f"text:{index}", text=chunk.text)
            for index, chunk in enumerate(chunks)
        )
    elif original.media_type is ResourceMediaType.PDF:
        from oam.db.pdf_renditions import register_pdf_page_count

        parse_started = time.monotonic()
        pdf_limits = store.config.resource.model_copy(update={"pdf_parser": metadata.pdf_parser})
        needs_plan = (
            store.source.get("pdf_markdown_method") is not None
            and store.source.get("pdf_markdown_page_count") is None
        )

        def register_pages(page_count):
            with store.transaction() as connection:
                store.guard(connection)
                register_pdf_page_count(
                    connection, *store.key, store.claim.operation_id, page_count
                )

        try:
            pages = inspect_pdf(
                original,
                pdf_limits,
                include_layout=pdf_page_embeddings and pdf_layout,
            )
        except ResourceParseError:
            if needs_plan:
                from oam.resources.assets_isolated import count_resource_pages

                try:
                    page_count = count_resource_pages(content, original.media_type, pdf_limits)
                except (ResourceParseError, OSError):
                    pass  # The existing indexing error records failed page discovery.
                else:
                    register_pages(page_count)
            raise
        if needs_plan:
            register_pages(len(pages))
        if metadata.pdf_parser == "mineru":
            logging.getLogger(__name__).info(
                "MinerU PDF parsed operation_id=%s pages=%d elapsed_ms=%.0f",
                store.claim.operation_id,
                len(pages),
                (time.monotonic() - parse_started) * 1000,
            )
        resolved_pages = []
        native_blocks_by_page: dict[int, list[ParsedBlock]] = {}
        known_bases = {
            locator.split(":span:", 1)[0] for locator in (*saved_passages, *annotated_locators)
        }
        for page in pages:
            body_locator = page.locator + ":body"
            figure_locator = page.locator + ":figure:1"
            prose_locator = page.locator + ":prose"
            visual_locator = page.locator + ":visual:1"
            legacy_figure = not known_bases.isdisjoint((body_locator, figure_locator))
            saved_visual = not known_bases.isdisjoint((prose_locator, visual_locator))
            if (legacy_figure and page.vector_figure is None) or (
                saved_visual and page.vector_figure is None and page.equation is None
            ):
                # Bulk inspection may omit optional crop data to stay within its transfer limit.
                _, figure, equation, _ = inspect_page_figures(
                    original, page.page_number, pdf_limits, include_text=True
                )
                if figure is None and (legacy_figure or equation is None):
                    raise ResourceParseError("published PDF crop text is unavailable")
                page = replace(page, vector_figure=figure, equation=equation)
            resolved_pages.append(page)
            native_blocks: list[ParsedBlock] = []
            native_blocks_by_page[page.page_number] = native_blocks
            if page.text:
                page_span = {
                    "page": page.page_number,
                    "extraction_method": "mineru"
                    if metadata.pdf_parser == "mineru"
                    else "native_text",
                }
                if page.locator in annotated_locators:
                    # Caller quotes address the original flattened whole-page representation.
                    text = re.sub(r"\s+", " ", page.text).strip()
                    native_blocks.append(ParsedBlock(locator=page.locator, text=text))
                    spans[page.locator] = {
                        **page_span,
                        "parse_revision": LEGACY_RESOURCE_PARSE_REVISION,
                    }
                else:
                    figure = page.vector_figure
                    equation = page.equation
                    sections = [(page.locator, page.text, page_span, None)]
                    revision = PDF_NATIVE_PARSE_REVISION
                    if page.locator not in known_bases and legacy_figure and figure is not None:
                        revision = PDF_VECTOR_FIGURE_PARSE_REVISION
                        sections = [
                            (body_locator, figure.body, page_span, None),
                            (
                                figure_locator,
                                figure.text,
                                {**page_span, "figure": 1},
                                figure.caption,
                            ),
                        ]
                    elif page.locator not in known_bases and (
                        equation is not None or (figure is not None and figure.prose is not None)
                    ):
                        revision = PDF_VISUAL_PARSE_REVISION
                        if equation is not None:
                            prose, visual, visual_kind, caption = (
                                equation.body,
                                equation.evidence,
                                "equation",
                                None,
                            )
                        else:
                            assert figure is not None and figure.prose is not None
                            prose, visual, visual_kind, caption = (
                                figure.prose,
                                figure.caption,
                                "figure",
                                figure.caption,
                            )
                        sections = [
                            (prose_locator, prose, page_span, None),
                            (
                                visual_locator,
                                visual,
                                {**page_span, "figure": 1, "visual_kind": visual_kind},
                                caption,
                            ),
                        ]
                    for base, text, span, caption in sections:
                        published = []
                        span_pattern = re.compile(re.escape(base) + r":span:(\d+):(\d+)")
                        for locator, saved in saved_passages.items():
                            if locator == base:
                                published.append((0, saved))
                            elif match := span_pattern.fullmatch(locator):
                                published.append((int(match.group(1)), saved))
                        chunks = tuple(
                            chunk
                            for chunk in resume_chunks(
                                text,
                                [saved for _, saved in sorted(published)],
                                store.config.chunk.ingestion,
                                counter=_ingestion_counter(store.config, models),
                                embedding_fits=fit,
                            )
                            if chunk.text.strip()
                        )
                        for chunk in chunks:
                            chunk_locator = f"{base}:span:{chunk.start}:{chunk.end}"
                            locator = (
                                base
                                if len(chunks) == 1 and chunk_locator not in saved_passages
                                else chunk_locator
                            )
                            native_blocks.append(
                                ParsedBlock(locator=locator, text=chunk.text, caption=caption)
                            )
                            spans[locator] = {
                                **span,
                                "parse_revision": revision,
                                "start": chunk.start,
                                "end": chunk.end,
                            }
        pages = tuple(resolved_pages)
        blocks = []
        for page in pages:
            native_blocks = native_blocks_by_page[page.page_number]
            blocks.extend(native_blocks)
            if light:
                if not native_blocks:
                    if not page_embeddings_enabled:
                        raise ResourceParseError(
                            "Light PDF pages without text require image embeddings"
                        )
                    # The label locates the original. Only pixels supply the embedding.
                    locator = page.locator + ":image"
                    scan_pages[locator] = page.page_number
                    blocks.append(
                        ParsedBlock(locator=locator, text=f"PDF page {page.page_number} (image)")
                    )
                    spans[locator] = {"page": page.page_number, "content_kind": "image"}
                continue
            if not page.needs_vision or processing_error is not None:
                continue
            vision_stage = None
            try:
                image, pixels = render_page(
                    original,
                    page.page_number,
                    store.config.resource,
                    remaining_pixels=store.config.resource.max_total_pixels - rendered_pixels,
                )
                rendered_pixels += pixels
                vision_stage = "vision:" + page.locator
                generated = store.checkpoint(
                    vision_stage,
                    {
                        "sha256": original.sha256,
                        "page": page.page_number,
                        "vision_sha256": hashlib.sha256(image).hexdigest(),
                    },
                    lambda image=image, current_page=page: _validated_vision_result(
                        models.generate_vision(
                            image,
                            media_type="image/png",
                            system=PDF_VISION_SYSTEM,
                            user=PDF_VISION_USER_TEMPLATE.format(
                                page_number=current_page.page_number
                            ),
                            max_output_tokens=store.config.resource.max_output_tokens,
                            timeout_seconds=store.config.model.attempt_timeout_seconds,
                        ),
                        current_page.locator,
                        {"page": current_page.page_number},
                    ),
                )
                visual_blocks, visual_spans = _visual_blocks(
                    generated["content"], page.locator, {"page": page.page_number}
                )
            except Exception as error:
                processing_error = error
                processing_error_stage = vision_stage
                continue
            for block in visual_blocks:
                if page.text and _native_contains_visual_observation(page.text, block.text):
                    continue
                blocks.append(block)
                spans[block.locator] = visual_spans[block.locator]
        blocks = tuple(blocks)
        source_text = "\n".join(block.text for block in blocks if block.locator not in scan_pages)
    elif original.media_type is ResourceMediaType.HTML:
        blocks = parse_html(original, store.config.resource).blocks
        source_text = "\n".join(block.text for block in blocks)
    elif legacy_image:
        vision_content = prepare_image_for_vision(original, store.config.resource)
        generated = store.checkpoint(
            "vision:image:0001",
            {
                "sha256": original.sha256,
                "vision_sha256": hashlib.sha256(vision_content).hexdigest(),
            },
            lambda: _validated_vision_result(
                models.generate_vision(
                    vision_content,
                    media_type=original.media_type.value,
                    system=IMAGE_VISION_SYSTEM,
                    user=IMAGE_VISION_USER,
                    max_output_tokens=store.config.resource.max_output_tokens,
                    timeout_seconds=store.config.model.attempt_timeout_seconds,
                ),
                "image:0001",
                {"image": 1},
            ),
        )
        blocks, spans = _visual_blocks(generated["content"], "image:0001", {"image": 1})
        source_text = "\n".join(block.text for block in blocks)
    else:
        from oam.resources.file_passages import file_passages

        blocks, spans, visual_inputs, partial_file = file_passages(
            original,
            metadata.filename,
            store.config,
            saved_passages,
            counter=_ingestion_counter(store.config, models),
            fits=fit,
            include_images=page_embeddings_enabled,
            annotated_locators=annotated_locators,
        )
        source_text = "\n".join(
            block.text for block in blocks if block.locator not in visual_inputs
        )
    if is_audio and not blocks and not saved_passages:
        metadata.validate_source_quotes({})
        with store.transaction() as connection:
            store.guard(connection)
            store.readiness(
                connection,
                source_searchable=False,
                parse_coverage="complete",
                abstract_state="skipped",
                abstract_coverage="none",
            )
        return
    if not blocks:
        with store.transaction() as connection:
            store.guard(connection)
            store.readiness(connection, source_searchable=False, parse_coverage="none")
        if processing_error is not None:
            if processing_error_stage is not None:
                store.mark_deferred_failure_stage(processing_error_stage)
            raise processing_error
        raise ResourceParseError("Resource contains no extractable detail")
    current_blocks = {block.locator: block.text for block in blocks}
    if any(current_blocks.get(locator) != text for locator, text in saved_passages.items()):
        raise ResourceParseError("published Resource passages differ from the current parse")
    if processing_error is not None and not annotated_locators.issubset(current_blocks):
        if processing_error_stage is not None:
            store.mark_deferred_failure_stage(processing_error_stage)
        raise processing_error
    image_locators = visual_inputs.keys() | scan_pages.keys()
    if light:
        # A filename or page label is not a quote from the depicted content.
        for locator in annotated_locators & image_locators:
            current_blocks.pop(locator)
    metadata.validate_source_quotes(current_blocks)
    evidence_id = stable_id(
        "resource_evidence",
        store.generation_id,
        store.source["source_id"],
        store.source["source_version"],
    )
    passages = [
        (stable_id("resource_passage", evidence_id, block.locator), block) for block in blocks
    ]
    plain_text_source = source_text if original.media_type is ResourceMediaType.TEXT else None
    batch_text = original.media_type is not ResourceMediaType.HTML and not legacy_image
    text_passages = [(key, block) for key, block in passages if block.locator not in image_locators]
    hinted_prefix = ""
    source_opening = plain_text_source is not None and store.generation_id.startswith(
        PLAIN_TEXT_OPENING_GENERATION_PREFIX
    )
    if light and snapshot.get("light_embedding_hint") and text_passages and not source_opening:
        if titles:
            prefix = document_prefix()
        # Pasted revisions and URLs without a basename can carry a synthetic filename.
        filename = "" if metadata.filename == metadata.resource_id else metadata.filename
        hint = resource_title_hint(
            filename, text_passages[0][1].text, single_passage=len(text_passages) == 1
        )
        if hint:
            hinted_prefix = document_prefix(hint) if prefix else hint + "\n\n"
    batched_vectors = (
        _resource_passage_vectors(
            store,
            models,
            text_passages,
            plain_text_source=plain_text_source,
            prefix=prefix,
            require_full_text=titles,
            hinted_prefix=hinted_prefix,
        )
        if batch_text or prefix or hinted_prefix
        else None
    )
    for ordinal, (passage_id, block) in enumerate(passages):
        if block.locator in scan_pages:
            from oam.resources.page_embeddings import embed_pdf_page_image

            number = scan_pages[block.locator]
            vector, pixels = embed_pdf_page_image(
                store,
                models,
                original,
                number,
                metadata.filename,
                store.config.resource.max_total_pixels - rendered_pixels,
            )
            rendered_pixels += pixels
            scan_vectors[number] = vector
        elif block.locator in visual_inputs:
            from oam.models.runtime import ImageEmbeddingInput
            from oam.resources.page_embeddings import PDF_IMAGE_TOKENS

            png = visual_inputs[block.locator]
            vector = store.checkpoint(
                "passage:asset:" + passage_id,
                {"sha256": hashlib.sha256(png).hexdigest(), "image_tokens": PDF_IMAGE_TOKENS},
                lambda png=png: models.embed(
                    (ImageEmbeddingInput(png, PDF_IMAGE_TOKENS),),
                    timeout_seconds=store.config.model.attempt_timeout_seconds,
                ),
            )["vectors"][0]
        elif batched_vectors is None:
            vector = store.checkpoint(
                "passage:" + passage_id,
                block.text,
                lambda text=block.text: _embed_source_passages(store, models, (text,)),
            )["vectors"][0]
        else:
            vector = next(batched_vectors)
        locator = {
            "source_id": store.source["source_id"],
            "source_version": store.source["source_version"],
            "document_id": store.source["source_id"],
            "revision": store.source["source_version"],
            "block": block.locator,
            **spans.get(block.locator, {}),
            **(
                {
                    "collection_source": metadata.collection_source.model_dump(
                        mode="json", exclude_none=True
                    ),
                    "snapshot_sha256": metadata.sha256,
                }
                if metadata.collection_source
                else {}
            ),
            **(
                {
                    "cloud_source": metadata.cloud_source.model_dump(
                        mode="json", exclude_none=True
                    ),
                    "snapshot_sha256": metadata.sha256,
                }
                if metadata.cloud_source
                else {}
            ),
        }
        with store.transaction() as connection:
            store.guard(connection)
            connection.execute(
                "INSERT INTO evidence(tenant_id,user_id,evidence_id,source_id,source_version,"
                "accepted_seq,content_text,learning_eligible,status) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,false,'active') "
                "ON CONFLICT (tenant_id,user_id,evidence_id) DO UPDATE "
                "SET content_text=EXCLUDED.content_text",
                (
                    *store.key,
                    evidence_id,
                    store.source["source_id"],
                    store.source["source_version"],
                    store.source["accepted_seq"],
                    source_text,
                ),
            )
            connection.execute(
                "INSERT INTO passages(tenant_id,user_id,passage_id,evidence_id,parse_revision,"
                "locator,normalized_text,generation_id,visible_from) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                (
                    *store.key,
                    passage_id,
                    evidence_id,
                    locator.get("parse_revision", LEGACY_RESOURCE_PARSE_REVISION),
                    Jsonb(locator),
                    block.text,
                    store.generation_id,
                    store.source["accepted_seq"],
                ),
            )
            store.insert_unit(
                connection,
                unit_id=passage_id,
                kind="resource_passage",
                text=block.text,
                vector=vector,
                locator=locator,
                evidence_id=evidence_id,
                passage_id=passage_id,
                source_created_at=metadata.source_created_at,
                source_updated_at=metadata.source_updated_at,
                ordinal=ordinal,
                title=block.title,
                heading=block.heading,
                caption=block.caption,
            )
            for index, annotation in enumerate(metadata.temporal_annotations):
                if annotation.locator == block.locator:
                    store.insert_annotation(
                        connection,
                        passage_id,
                        annotation,
                        origin="caller",
                        ordinal=index,
                        reference_timezone=metadata.reference_timezone,
                    )
            readiness = {"source_searchable": True}
            if not abstract_current:
                readiness["abstract_state"] = "pending"
            if original.media_type is ResourceMediaType.PDF:
                readiness["parse_coverage"] = "partial"
            store.readiness(connection, **readiness)
    if processing_error is not None:
        with store.transaction() as connection:
            store.guard(connection)
            store.readiness(
                connection,
                parse_coverage="partial",
                abstract_state="pending",
                abstract_coverage="none",
            )
        if processing_error_stage is not None:
            store.mark_deferred_failure_stage(processing_error_stage)
        raise processing_error
    if (pdf_page_embeddings and original.media_type is ResourceMediaType.PDF) or (
        page_embeddings_enabled
        and page_generation
        and original.media_type is ResourceMediaType.TEXT
    ):
        from oam.resources.page_embeddings import index_resource_page_embeddings

        index_resource_page_embeddings(
            store,
            models,
            original,
            evidence_id,
            filename=metadata.filename,
            pages=pages,
            blocks=blocks,
            spans=spans,
            pixels_remaining=store.config.resource.max_total_pixels - rendered_pixels,
            scan_vectors=scan_vectors,
            admission=_embedding_admission(store.config, models),
            passage_prefix=literal_prefix,
        )
    abstract_requested = (
        not light and store.config.resource.generate_abstract and bool(source_text.strip())
    )
    reuse_abstract = (
        not abstract_current
        and abstract_requested
        and store.source.get("title") is not None
        and plain_text_source is not None
        and _text_fits_reused_abstract(plain_text_source)
    )
    with store.transaction() as connection:
        store.guard(connection)
        store.readiness(connection, parse_coverage="partial" if partial_file else "complete")
        if abstract_current:
            return
        if not abstract_requested:
            store.readiness(connection, abstract_state="skipped", abstract_coverage="none")
            return
        if reuse_abstract:
            store.readiness(
                connection, abstract_state="current", abstract=source_text, abstract_coverage="full"
            )
            return
    language = _abstract_language(source_text)
    system = ABSTRACT_SYSTEM
    if language:
        system += f"\nOutput language: {language}."
    texts = _select_abstract_passages(
        [{"locator": block.locator, "text": block.text} for block in blocks],
        store.config.extraction.max_input_tokens,
        system_for_generation_input(
            store.config.models,
            "abstract",
            system,
            store.config.resource.max_output_tokens,
        ),
    )
    try:
        if not texts:
            raise ValueError("abstract input has no passages within the complete prompt bound")

        def generate_abstract():
            generated = models.generate(
                "abstract",
                system=system,
                user=json.dumps({"passages": texts}, ensure_ascii=False, separators=(",", ":")),
                max_output_tokens=store.config.resource.max_output_tokens,
                timeout_seconds=store.config.model.attempt_timeout_seconds,
            )
            try:
                result = json.loads(generated.content)
                abstract = result.get("abstract") if isinstance(result, dict) else None
                if not isinstance(abstract, str) or not abstract.strip():
                    raise ValueError("Resource abstract is not valid nonempty text")
                actual = _abstract_language(abstract, source_language=language)
                shared_script = {language, actual} in ({"zh", "zh-Hans"}, {"zh", "zh-Hant"})
                if language and actual and language != actual and not shared_script:
                    raise ValueError(f"Resource abstract language {actual} differs from {language}")
            except ValueError as error:
                raise ExtractionError(str(error), usage=generated.usage, retryable=True) from error
            return generated

        generated = store.checkpoint("abstract", (system, texts), generate_abstract)
        value = json.loads(generated["content"])
    except Exception:
        with store.transaction() as connection:
            store.guard(connection)
            store.readiness(connection, abstract_state="failed", abstract_coverage="none")
        raise
    with store.transaction() as connection:
        store.guard(connection)
        try:
            title = RESOURCE_TITLE.validate_python(value.get("title"))
        except ValidationError:
            first_line = next(
                line.strip() for line in value["abstract"].splitlines() if line.strip()
            )
            title = first_line[:MAX_RESOURCE_TITLE_CHARS].rstrip()
        if store.source.get("stage_state", {}).get("resource_candidate"):
            store.readiness(connection, candidate_title=title)
        else:
            connection.execute(
                "UPDATE sources SET title=%s WHERE tenant_id=%s AND user_id=%s "
                "AND source_id=%s AND active_version=%s AND title IS NULL",
                (
                    title,
                    *store.key,
                    store.source["source_id"],
                    store.source["source_version"],
                ),
            )
        store.readiness(
            connection,
            abstract_state="current",
            abstract=value["abstract"],
            abstract_coverage="full" if len(texts) == len(blocks) else "partial",
        )


def _abstract_language(text: str, *, source_language: str | None = None) -> str | None:
    if len(text) > LANGUAGE_SAMPLE_CHARS:
        part = (LANGUAGE_SAMPLE_CHARS - 2) // 3
        middle = (len(text) - part) // 2
        text = " ".join((text[:part], text[middle : middle + part], text[-part:]))
    prose = re.sub(r"https?://[^\s)\]>，。；！？]+", " ", text, flags=re.I)
    language = detect_source_language(prose)
    # Short Han-only text can be either Japanese or Chinese. Avoid forcing a
    # Japanese prompt, and use a known Chinese source to interpret a summary.
    if (
        language == "ja"
        and re.search(r"[\u3400-\u9fff]", prose)
        and not re.search(r"[\u3040-\u30ff\uff66-\uff9f]", prose)
    ):
        if not source_language:
            return None
        if source_language.startswith("zh"):
            language = "zh"
    if language not in {"zh", "zh-Hant"}:
        return language
    # Compare only Han characters. Shared characters contribute equally to both
    # repertoires and cannot by themselves establish a script mismatch.
    han = re.sub(r"[^\u3400-\u9fff]", "", prose)
    simplified = len(han.encode("gb2312", errors="ignore"))
    traditional = len(han.encode("big5", errors="ignore"))
    if simplified == traditional:
        return "zh"
    return "zh-Hans" if simplified > traditional else "zh-Hant"


def _text_fits_reused_abstract(text: str) -> bool:
    remaining = ABSTRACT_WORD_LIMIT
    for part in _ABSTRACT_WORD_PARTS.finditer(text):
        if part[1]:
            words = jieba.cut(part[1], HMM=False)
            remaining -= sum(1 for _ in islice(words, remaining + 1))
        else:
            remaining -= 1
        if remaining < 0:
            return False
    return True


def _select_abstract_passages(
    passages: list[dict[str, str]], max_input_tokens: int, system: str
) -> list[dict[str, str]]:
    """Keep complete input when possible; otherwise cover the source with complete passages."""
    if model_input_tokens(system, {"passages": passages}) <= max_input_tokens:
        return passages
    order = [0] if passages else []
    if len(passages) > 1:
        order.append(len(passages) - 1)
    intervals = deque([(1, len(passages) - 2)])
    while intervals:
        start, end = intervals.popleft()
        if start > end:
            continue
        middle = (start + end) // 2
        order.append(middle)
        intervals.extend(((start, middle - 1), (middle + 1, end)))
    selected = []
    chosen = []
    for index in order:
        candidate = [*selected, passages[index]]
        if model_input_tokens(system, {"passages": candidate}) <= max_input_tokens:
            selected = candidate
            chosen.append(index)
    return [passages[index] for index in sorted(chosen)]


def _validated_vision_result(generated, prefix: str, base_locator: dict):
    from oam.models.runtime import ModelOutputError
    from oam.resources.types import ResourceParseError

    try:
        _visual_blocks(generated.content, prefix, base_locator)
    except ResourceParseError as exc:
        raise ModelOutputError(str(exc), usage=generated.usage) from exc
    return generated


def _native_contains_visual_observation(native_text: str, visual_text: str) -> bool:
    def comparable(text: str) -> str:
        return " ".join(re.sub(r":(?=\s)", "", text.casefold()).split())

    visual = comparable(visual_text)
    if len(visual) < 8:
        return False
    native = comparable(native_text)
    offset = 0
    while (start := native.find(visual, offset)) >= 0:
        end = start + len(visual)
        if (start == 0 or native[start - 1].isspace()) and (
            end == len(native) or native[end].isspace()
        ):
            return True
        offset = start + 1
    return False


def _visual_blocks(content: str, prefix: str, base_locator: dict):
    from oam.resources.types import ParsedBlock, ResourceParseError

    try:
        value = json.loads(content)
    except (TypeError, ValueError) as exc:
        raise ResourceParseError("visual extraction must be valid JSON") from exc
    raw = value.get("blocks") if isinstance(value, dict) else None
    if not isinstance(raw, list) or not raw:
        raise ResourceParseError("visual extraction requires detailed blocks")
    blocks, spans = [], {}
    for index, item in enumerate(raw, start=1):
        if not isinstance(item, dict) or not isinstance(item.get("text"), str):
            raise ResourceParseError("visual extraction block requires text")
        extracted = item["text"].strip()
        if not extracted:
            raise ResourceParseError("visual extraction block is empty")
        region = item.get("region")
        locator = f"{prefix}:block:{index:04d}"
        detail = {**base_locator, "parse_revision": 1, "extraction_method": "vision"}
        if (
            isinstance(region, list)
            and len(region) == 4
            and all(type(value) in (int, float) for value in region)
            and 0 <= region[0] < region[2] <= 1
            and 0 <= region[1] < region[3] <= 1
        ):
            locator = f"{prefix}:region:{index:04d}"
            detail["region"] = region
        blocks.append(ParsedBlock(locator=locator, text=extracted))
        spans[locator] = detail
    return tuple(blocks), spans


def _fact_search_locator(support: dict, references: tuple[str, ...], eligible: set[str]) -> dict:
    """Keep reference candidates off the public citation and out of the entity graph."""
    if references and support.get("role") == "user":
        related = [key for key in references if key in eligible]
        if related:
            return {**support, "related_existing_ids": related}
    return support


def _publish_facts(
    store,
    owners,
    result,
    vectors,
    *,
    texts,
    metadata,
    diagnostics,
    replay=None,
    already_published=(),
    linked=None,
):
    from oam.indexing.entities import EntityRepository

    singleton_id = next(iter(owners))
    # Keep identities tied to the extraction checkpoint used by resume_source().
    identifiers = {
        fact.output_index: stable_id(
            "memory", fact.passage_id or singleton_id, fact.output_index, fact.text
        )
        for fact in result.facts
    }
    published_ids = []
    prepared_entities = {}
    if any(
        (fact.entities or fact.entity_aliases) and fact.entity_mentions is None
        for fact in result.facts
    ):
        with store.transaction() as connection:
            entity_repository = EntityRepository(
                connection, store.config, generation_id=store.generation_id, key=store.key
            )
            prepared_entities = {
                fact.output_index: entity_repository.prepare_fact(
                    fact.entities,
                    tuple(alias.model_dump() for alias in fact.entity_aliases),
                    tuple(reference.model_dump() for reference in fact.entity_references),
                )
                for fact in result.facts
                if fact.entity_mentions is None
            }
    objects = {}
    with store.transaction() as connection:
        if linked is None:
            store.guard(connection)
        else:
            store.guard(connection, require_active_generation=True)
            linked_index, snapshot = linked
            subjects = publish_subjects(connection, store, metadata, linked_index, result, snapshot)
        if replay is not None:
            store.guard_extraction_replay(connection, replay)
        offered_ids = list(
            {target for fact in result.facts for target in fact.related_existing_ids}
        )
        eligible_ids = eligible_reference_ids(connection, store.generation_id, offered_ids)
        for fact, text, vector in zip(result.facts, texts, vectors, strict=True):
            memory_id = identifiers[fact.output_index]
            if memory_id in already_published:
                continue
            passage_id = fact.passage_id or singleton_id
            message, evidence_id, locator, chunk = owners[passage_id]
            if any(target not in eligible_ids for target in fact.related_existing_ids):
                diagnostics.append(
                    {
                        "passage_id": passage_id,
                        "output_index": fact.output_index,
                        "field": "related_existing_ids",
                        "code": "ineligible_reference",
                    }
                )
            excluded = connection.execute(
                "SELECT 1 FROM memories WHERE tenant_id=%s AND user_id=%s AND memory_id=%s "
                "AND lifecycle_state='excluded' UNION ALL SELECT 1 FROM operations "
                "WHERE tenant_id=%s AND user_id=%s AND removal_target_kind='memory' "
                "AND removal_target_id=%s LIMIT 1",
                (*store.key, memory_id, *store.key, memory_id),
            ).fetchone()
            if excluded:
                continue
            extra_spans = []
            if linked is not None:
                verified = supporting_spans(
                    connection,
                    store,
                    metadata,
                    linked_index,
                    fact,
                    subjects,
                    snapshot[1],
                )
                if verified is None:
                    diagnostics.append(
                        {
                            "output_index": fact.output_index,
                            "field": "resource_support",
                            "code": "stale_dependency",
                        }
                    )
                    continue
                (evidence_id, passage_id, locator), extra_spans = verified
            published_ids.append(memory_id)
            support_locator = {**locator, "passage_id": passage_id, "quote": fact.quote}
            connection.execute(
                "INSERT INTO memories(tenant_id,user_id,memory_id,canonical_claim,assertion_kind,"
                "category,generation_id,visible_from) VALUES (%s,%s,%s,%s,'stated',%s,%s,%s) "
                "ON CONFLICT DO NOTHING",
                (
                    *store.key,
                    memory_id,
                    text,
                    fact.category,
                    store.generation_id,
                    store.source["accepted_seq"],
                ),
            )
            connection.execute(
                "INSERT INTO support(tenant_id,user_id,memory_id,evidence_id,passage_id,"
                "support_kind,span) VALUES (%s,%s,%s,%s,%s,'source',%s) ON CONFLICT DO NOTHING",
                (*store.key, memory_id, evidence_id, passage_id, Jsonb(support_locator)),
            )
            for kind, dependency, support_id, span in extra_spans:
                connection.execute(
                    "INSERT INTO support(tenant_id,user_id,memory_id,evidence_id,passage_id,"
                    "support_kind,span) VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                    (*store.key, memory_id, dependency, support_id, kind, Jsonb(span)),
                )
            store.insert_unit(
                connection,
                unit_id=memory_id,
                kind="fact",
                text=text,
                vector=vector,
                locator=_fact_search_locator(
                    support_locator, fact.related_existing_ids, eligible_ids
                ),
                evidence_id=evidence_id,
                memory_id=memory_id,
                mentioned_at=message.event_time,
                source_created_at=metadata.source_created_at,
                source_updated_at=metadata.source_updated_at,
                ordinal=fact.output_index,
            )
            if fact.entities or fact.entity_aliases or fact.entity_mentions is not None:
                entity_repository = EntityRepository(
                    connection, store.config, generation_id=store.generation_id, key=store.key
                )
                entity_repository.publish_fact(
                    memory_id,
                    fact.entities,
                    fact.quote,
                    aliases=tuple(alias.model_dump() for alias in fact.entity_aliases),
                    references=tuple(
                        reference.model_dump() for reference in fact.entity_references
                    ),
                    prepared=prepared_entities.get(fact.output_index),
                    entity_mentions=tuple(mention.model_dump() for mention in fact.entity_mentions)
                    if fact.entity_mentions is not None
                    else None,
                    objects=objects,
                    name_change=fact.name_change.model_dump() if fact.name_change else None,
                    candidates=tuple(
                        candidate
                        for candidate in result.entity_candidates
                        if candidate["output_index"] == str(fact.output_index)
                    ),
                )
                diagnostics.extend(
                    {
                        "passage_id": passage_id,
                        "output_index": fact.output_index,
                        "field": "entities",
                        "code": code,
                    }
                    for code in dict.fromkeys(entity_repository.diagnostics)
                )
            support_first = chunk.start + chunk.text.index(fact.quote)
            support_last = support_first + len(fact.quote)
            for index, annotation in enumerate(message.temporal_annotations):
                first = message.content.index(annotation.quote)
                if support_first <= first and first + len(annotation.quote) <= support_last:
                    store.insert_annotation(
                        connection,
                        memory_id,
                        annotation,
                        origin="caller",
                        ordinal=index,
                        reference_timezone=metadata.reference_timezone,
                    )
            for index, annotation in enumerate(fact.annotations):
                authoritative = [
                    supplied
                    for supplied in message.temporal_annotations
                    if support_first + fact.quote.index(annotation.quote)
                    < message.content.index(supplied.quote) + len(supplied.quote)
                    and message.content.index(supplied.quote)
                    < support_first + fact.quote.index(annotation.quote) + len(annotation.quote)
                ]
                if authoritative:
                    fields = ("role", "start", "end")
                    if any(
                        any(
                            getattr(annotation, field) != getattr(supplied, field)
                            for field in fields
                        )
                        for supplied in authoritative
                    ):
                        diagnostics.append(
                            {
                                "passage_id": passage_id,
                                "output_index": fact.output_index,
                                "field": "annotations",
                                "code": "caller_annotation_precedence",
                            }
                        )
                    continue
                store.insert_annotation(
                    connection,
                    memory_id,
                    annotation,
                    origin="generative_extraction",
                    ordinal=index,
                    reference_timezone=metadata.reference_timezone,
                )
        for fact in result.facts:
            for kind in ("caused_by", "updates"):
                for target in getattr(fact, kind):
                    connection.execute(
                        "INSERT INTO unit_links SELECT %s,%s,%s,%s,%s,1 "
                        "WHERE EXISTS(SELECT 1 FROM search_units WHERE tenant_id=%s "
                        "AND user_id=%s AND unit_id=%s) AND EXISTS(SELECT 1 FROM search_units "
                        "WHERE tenant_id=%s AND user_id=%s AND unit_id=%s) ON CONFLICT DO NOTHING",
                        (
                            *store.key,
                            identifiers[fact.output_index],
                            identifiers[target],
                            kind,
                            *store.key,
                            identifiers[fact.output_index],
                            *store.key,
                            identifiers[target],
                        ),
                    )
        if diagnostics:
            store.readiness(connection, extraction_diagnostics=diagnostics)
    return published_ids


def _insights(store, models, new_fact_ids):
    from oam.indexing.consolidation import consolidate_source

    consolidate_source(store, models, new_fact_ids)
