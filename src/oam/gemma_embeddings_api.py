"""OpenAI-compatible text and PNG transport shared by the Gemma encoders."""

import base64
import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from io import BytesIO
from typing import Annotated, Literal

from fastapi import FastAPI, HTTPException
from PIL import Image
from pydantic import BaseModel, ConfigDict, Field

DIMENSIONS = 768
PNG_DATA_URL = "data:image/png;base64,"
IMAGE_PLACEHOLDER = "<|image|>"
DEFAULT_IMAGE_TOKENS = 280

ModelInput = str | dict[str, str | Image.Image]
ImageTokens = Annotated[int, Field(gt=0, strict=True)]


@dataclass(frozen=True)
class EncodedBatch:
    vectors: list[list[float]]
    prompt_tokens: int


Encode = Callable[[list[ModelInput], int | None], Sequence[Sequence[float]] | EncodedBatch]


class InvalidEmbeddingInput(ValueError):
    """An input cannot be encoded by this embedding model."""


class EmbeddingRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model: str
    dimensions: Literal[768] | None = None
    encoding_format: Literal["float"] = "float"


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
    input: str | Annotated[list[str | ImageMessage], Field(min_length=1)]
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


def create_app(encode: Encode, *, model: str, strict_model: bool = False) -> FastAPI:
    app = FastAPI()

    @app.get("/health/ready")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/v1/embeddings")
    def embeddings(request: BatchRequest | ImageRequest) -> dict[str, object]:
        if strict_model and request.model != model:
            raise HTTPException(422, "Unknown embedding model")
        if isinstance(request, ImageRequest):
            items: list[str | ImageMessage] = list(request.messages)
        elif isinstance(request.input, str):
            items = [request.input]
        else:
            items = request.input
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
        try:
            result = encode(inputs, image_tokens)
        except InvalidEmbeddingInput as exc:
            raise HTTPException(422, str(exc)) from exc
        vectors = result.vectors if isinstance(result, EncodedBatch) else result
        if len(vectors) != len(inputs) or any(
            len(vector) != DIMENSIONS or not any(vector) or not all(map(math.isfinite, vector))
            for vector in vectors
        ):
            raise HTTPException(502, "Gemma returned invalid embedding vectors")
        body: dict[str, object] = {
            "object": "list",
            "model": model,
            "data": [
                {"object": "embedding", "index": index, "embedding": list(vector)}
                for index, vector in enumerate(vectors)
            ],
        }
        if isinstance(result, EncodedBatch):
            body["usage"] = {
                "prompt_tokens": result.prompt_tokens,
                "total_tokens": result.prompt_tokens,
            }
        return body

    return app
