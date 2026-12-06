"""Serve a local EmbeddingGemma 2 checkpoint through the text and PNG embedding API.

The input array accepts text strings and PNG messages in the same request. Each
array item gets one vector. The single-image messages envelope is also accepted.
"""

import argparse
import base64
import math
from collections.abc import Callable, Sequence
from importlib import import_module
from io import BytesIO
from pathlib import Path
from threading import Lock
from typing import Annotated, Literal

import uvicorn
from fastapi import FastAPI, HTTPException
from PIL import Image
from pydantic import BaseModel, ConfigDict, Field

DIMENSIONS = 768
PNG_DATA_URL = "data:image/png;base64,"
IMAGE_PLACEHOLDER = "<|image|>"
DEFAULT_IMAGE_TOKENS = 280
MODEL_BATCH_SIZE = 8

ModelInput = str | dict[str, str | Image.Image]
Encode = Callable[[list[ModelInput], int | None], Sequence[Sequence[float]]]
ImageTokens = Annotated[int, Field(gt=0, strict=True)]


class EmbeddingRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model: str
    dimensions: Literal[768] | None = None


class Caption(BaseModel):
    type: Literal["text"]
    text: str


class ImageURL(BaseModel):
    url: str


class ImagePart(BaseModel):
    type: Literal["image_url"]
    image_url: ImageURL


class ImageMessage(BaseModel):
    role: Literal["user"]
    content: tuple[ImagePart] | tuple[Caption, ImagePart]


class BatchRequest(EmbeddingRequest):
    input: Annotated[list[str | ImageMessage], Field(min_length=1)]
    image_tokens: ImageTokens = DEFAULT_IMAGE_TOKENS


class ImageRequest(EmbeddingRequest):
    messages: tuple[ImageMessage]
    image_tokens: ImageTokens = DEFAULT_IMAGE_TOKENS


def image_input(message: ImageMessage) -> dict[str, str | Image.Image]:
    url = message.content[-1].image_url.url
    if not url.startswith(PNG_DATA_URL):
        raise HTTPException(422, "Embedding image must be an inline PNG")
    try:
        raw = base64.b64decode(url.removeprefix(PNG_DATA_URL), validate=True)
        with Image.open(BytesIO(raw), formats=("PNG",)) as source:
            image = source.convert("RGB")
    except (ValueError, OSError, Image.DecompressionBombError) as exc:
        raise HTTPException(422, "Invalid embedding PNG") from exc

    item: dict[str, str | Image.Image] = {"image": image}
    if len(message.content) == 2:
        item["text"] = message.content[0].text + IMAGE_PLACEHOLDER
    return item


def create_app(encode: Encode, *, model: str) -> FastAPI:
    app = FastAPI()

    @app.post("/v1/embeddings")
    def embeddings(request: BatchRequest | ImageRequest) -> dict:
        items = request.input if isinstance(request, BatchRequest) else list(request.messages)
        inputs: list[ModelInput] = []
        image_tokens = None
        for item in items:
            if isinstance(item, ImageMessage):
                inputs.append(image_input(item))
                image_tokens = request.image_tokens
            elif not item.strip():
                raise HTTPException(422, "Embedding text must be nonempty")
            else:
                inputs.append(item)
        vectors = encode(inputs, image_tokens)
        if len(vectors) != len(inputs) or any(
            len(vector) != DIMENSIONS or not any(vector) or not all(map(math.isfinite, vector))
            for vector in vectors
        ):
            raise HTTPException(502, "Gemma returned invalid embedding vectors")
        return {
            "object": "list",
            "model": model,
            "data": [
                {"object": "embedding", "index": index, "embedding": list(vector)}
                for index, vector in enumerate(vectors)
            ],
        }

    return app


def local_encoder(checkpoint: Path, device: str | None) -> Encode:
    sentence_transformers = import_module("sentence_transformers")
    torch = import_module("torch")
    if device is None:
        device = sentence_transformers.util.get_device_name()
    dtype = torch.bfloat16 if device.partition(":")[0] == "mps" else torch.float32
    encoder = sentence_transformers.SentenceTransformer(
        str(checkpoint),
        device=device,
        local_files_only=True,
        model_kwargs={"torch_dtype": dtype},
    )
    processor = encoder[0].processor.image_processor
    lock = Lock()

    def encode(inputs: list[ModelInput], image_tokens: int | None) -> list[list[float]]:
        vectors = []
        for first in range(0, len(inputs), MODEL_BATCH_SIZE):
            batch = inputs[first : first + MODEL_BATCH_SIZE]
            # One process serves both indexing and queries. The image budget is mutable model state.
            with lock:
                processor.max_soft_tokens = processor.image_seq_length = (
                    image_tokens or DEFAULT_IMAGE_TOKENS
                )
                encoded = encoder.encode(
                    batch, batch_size=len(batch), normalize_embeddings=True, show_progress_bar=False
                )
                vectors.extend(encoded.tolist())
        return vectors

    return encode


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("checkpoint", type=Path, help="local EmbeddingGemma 2 snapshot directory")
    parser.add_argument("--model", default="google/embeddinggemma-2")
    parser.add_argument("--device", help="inference device such as mps or cpu")
    parser.add_argument("--port", type=int, default=8001)
    args = parser.parse_args()
    if not args.checkpoint.is_dir():
        parser.error("checkpoint must be a local directory")
    app = create_app(local_encoder(args.checkpoint.resolve(), args.device), model=args.model)
    uvicorn.run(app, host="127.0.0.1", port=args.port)


if __name__ == "__main__":
    main()
