"""Transcribe decoded clips through fenced checkpoints and keep playback intervals."""

import hashlib
import json
import time
from contextlib import suppress
from functools import partial

from oam.indexing.chunker import resume_chunks
from oam.resources.audio import audio_clips
from oam.resources.types import ParsedBlock

ASR_RECIPE = "deepseek-clip-v1"


def audio_passages(store, models, original, filename, saved, *, counter, fits):
    blocks = []
    spans = {}
    limits = store.config.resource
    for ordinal, (start_ms, end_ms, wav_bytes) in enumerate(
        audio_clips(original.content, original.media_type.value, limits), start=1
    ):
        stage = f"asr:{ordinal:04d}"
        interval = {"start_ms": start_ms, "end_ms": end_ms}
        result = store.checkpoint(
            stage,
            {**interval, "recipe": ASR_RECIPE, "wav_sha256": hashlib.sha256(wav_bytes).hexdigest()},
            partial(_transcribe, store, models, stage, wav_bytes, submitted_ms=end_ms - start_ms),
        )
        prefix = f"{stage}:span:"
        published = sorted(
            (int(locator[len(prefix) :]), text)
            for locator, text in saved.items()
            if locator.startswith(prefix)
        )
        for chunk in resume_chunks(
            result["text"],
            [text for _, text in published],
            store.config.chunk.ingestion,
            counter=counter,
            embedding_fits=fits,
        ):
            if not chunk.text.strip():
                continue
            key = f"{prefix}{chunk.start}"
            blocks.append(ParsedBlock(key, chunk.text, filename))
            spans[key] = {
                **interval,
                "filename": filename,
                "extraction_method": "asr",
                "start": chunk.start,
                "end": chunk.end,
            }
    return tuple(blocks), spans


def _transcribe(store, models, stage, wav_bytes, *, submitted_ms):
    started = time.monotonic()
    recognized_ms = None
    outcome = "failed"
    try:
        result = models.transcribe_audio(
            wav_bytes,
            resource=store.config.resource,
            timeout_seconds=store.config.model.attempt_timeout_seconds,
        )
        recognized_ms = result["duration_ms"]
        outcome = "completed"
        return {**result, "submitted_ms": submitted_ms}
    finally:
        # A lost log must not interfere with checkpointing a successful response.
        with suppress(OSError, ValueError):
            print(
                json.dumps(
                    {
                        "stage": "resource_asr",
                        "operation_id": store.claim.operation_id,
                        "clip": stage,
                        "outcome": outcome,
                        "clip_ms": submitted_ms,
                        "recognized_ms": recognized_ms,
                        "elapsed_ms": round((time.monotonic() - started) * 1000, 2),
                    }
                ),
                flush=True,
            )
