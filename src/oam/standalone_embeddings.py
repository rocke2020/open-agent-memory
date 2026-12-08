"""CPU embedding for the pinned EmbeddingGemma 2 text and vision ONNX export."""

import math
from importlib import import_module
from pathlib import Path
from threading import Lock
from typing import Any

from PIL import Image
from tokenizers import Tokenizer

from oam.gemma_embeddings_api import (
    DEFAULT_IMAGE_TOKENS,
    IMAGE_PLACEHOLDER,
    EncodedBatch,
    InvalidEmbeddingInput,
    ModelInput,
)

MODEL = "embeddinggemma-2-onnx-q4"
MODEL_PATH = Path("/opt/oam-embedding")
CONTEXT_TOKENS = 8192
FEATURE_DIMENSIONS = 512
IMAGE_TOKEN_BUDGETS = {70, 140, 280, 560, 1120}
PATCH_SIZE = 16
POOL_SIZE = 3

# Special-token IDs supplied by the pinned export's configuration and tokenizer.
BOS, EOS = 2, 1
IMAGE_START, IMAGE_TOKEN, IMAGE_END = 255999, 258880, 258882


def _image_patches(np: Any, image: Image.Image, budget: int) -> dict[str, Any]:
    """Resize and patchify a single Gemma 4 vision input without batch padding."""
    width, height = image.size
    tile = PATCH_SIZE * POOL_SIZE
    scale = tile * math.sqrt(budget / (width * height))
    cols, rows = int(width * scale / tile), int(height * scale / tile)
    if cols == 0:
        cols, rows = 1, min(budget, height // width)
    elif rows == 0:
        cols, rows = min(budget, width // height), 1
    # Make the bound robust to floating-point rounding at an exact tile boundary.
    if cols * rows > budget:
        cols = budget // rows

    resized = image.resize((cols * tile, rows * tile), Image.Resampling.BICUBIC)
    pixels = np.asarray(resized, dtype=np.float32) * np.float32(1 / 255)
    patch_rows, patch_cols = rows * POOL_SIZE, cols * POOL_SIZE
    values = pixels.reshape(patch_rows, PATCH_SIZE, patch_cols, PATCH_SIZE, 3)
    values = values.transpose(0, 2, 1, 3, 4).reshape(1, patch_rows * patch_cols, -1)
    x, y = np.meshgrid(np.arange(patch_cols), np.arange(patch_rows), indexing="xy")
    positions = np.stack((x, y), axis=-1).reshape(1, -1, 2).astype(np.int64)
    return {"pixel_values": values, "pixel_position_ids": positions}


class LocalEncoder:
    def __init__(self, model_path: Path) -> None:
        # The embedding image supplies these optional inference wheels.
        self._np = import_module("numpy")
        self._ort = import_module("onnxruntime")
        self._path = model_path
        self._tokenizer = Tokenizer.from_file(str(model_path / "tokenizer.json"))
        # Media IDs are inserted only after encoding a real PNG.
        self._tokenizer.encode_special_tokens = True
        self._no_media = self._np.empty((0, FEATURE_DIMENSIONS), dtype=self._np.float32)
        self._lock = Lock()
        self._text = self._session("model_q4.onnx")
        self._vision: Any = None

    def _session(self, name: str) -> Any:
        options = self._ort.SessionOptions()
        options.intra_op_num_threads = 2
        options.inter_op_num_threads = 1
        options.enable_cpu_mem_arena = False
        return self._ort.InferenceSession(
            str(self._path / name), sess_options=options, providers=["CPUExecutionProvider"]
        )

    def __call__(self, inputs: list[ModelInput], image_tokens: int | None) -> EncodedBatch:
        budget = DEFAULT_IMAGE_TOKENS if image_tokens is None else image_tokens
        if budget not in IMAGE_TOKEN_BUDGETS:
            raise InvalidEmbeddingInput("Unsupported Gemma vision token budget")

        vectors, total_tokens = [], 0
        for item in inputs:
            if isinstance(item, str):
                text = (
                    item
                    if item.startswith(("task: ", "title: "))
                    else f"title: none | text: {item}"
                )
                image = None
            else:
                provided_image, caption = item["image"], item.get("text", "")
                assert isinstance(provided_image, Image.Image) and isinstance(caption, str)
                image = provided_image
                text = caption.removesuffix(IMAGE_PLACEHOLDER)

            content = self._tokenizer.encode(text, add_special_tokens=False).ids
            ids = [BOS, *content]
            features = self._no_media
            patches = _image_patches(self._np, image, budget) if image is not None else None
            media_tokens = 2 + patches["pixel_values"].shape[1] // POOL_SIZE**2 if patches else 0
            if len(ids) + media_tokens + 1 > CONTEXT_TOKENS:
                raise InvalidEmbeddingInput("Embedding input exceeds the 8192-token context")

            with self._lock:
                if patches is not None:
                    if self._vision is None:
                        self._vision = self._session("vision_encoder_q4.onnx")
                    (features,) = self._vision.run(["image_features"], patches)
                    ids.extend([IMAGE_START, *([IMAGE_TOKEN] * len(features)), IMAGE_END])
                ids.append(EOS)
                tokens = self._np.asarray([ids], dtype=self._np.int64)
                (embedding,) = self._text.run(
                    ["sentence_embedding"],
                    {
                        "input_ids": tokens,
                        "attention_mask": self._np.ones_like(tokens),
                        "image_features": features,
                        "video_features": self._no_media,
                        "audio_features": self._no_media,
                    },
                )
            vectors.append(embedding[0].tolist())
            total_tokens += len(ids)
        return EncodedBatch(vectors, total_tokens)
