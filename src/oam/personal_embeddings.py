"""Offline text embeddings for the personal deployment."""

from collections.abc import Callable
from importlib import import_module
from pathlib import Path
from threading import Lock
from typing import Literal

import uvicorn
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field
from tokenizers import Tokenizer

MODEL = "oam-local"
DIMENSIONS = 384
MODEL_PATH = Path("/opt/oam-embedding")
CONTEXT_TOKENS = 512
PREFIX = "query:"


class EmbeddingRequest(BaseModel):
    model: Literal["oam-local"]
    input: str | list[str] = Field(min_length=1)
    dimensions: Literal[384] | None = None
    encoding_format: Literal["float"] = "float"


def create_app(embed: Callable[[list[str]], tuple[list[list[float]], int]]) -> FastAPI:
    app = FastAPI()

    @app.get("/health/ready")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/v1/embeddings")
    def embeddings(request: EmbeddingRequest) -> dict[str, object]:
        texts = [request.input] if isinstance(request.input, str) else request.input
        if any(not text.strip() for text in texts):
            raise HTTPException(status_code=422, detail="input texts must not be blank")

        vectors, tokens = embed(texts)
        return {
            "object": "list",
            "model": MODEL,
            "data": [
                {"object": "embedding", "index": index, "embedding": vector}
                for index, vector in enumerate(vectors)
            ],
            "usage": {"prompt_tokens": tokens, "total_tokens": tokens},
        }

    return app


class LocalEncoder:
    def __init__(self, path: Path) -> None:
        # These dependencies live only in the personal image.
        ort = import_module("onnxruntime")
        self._np = import_module("numpy")
        self._tokenizer = Tokenizer.from_file(str(path / "tokenizer.json"))
        self._bos = self._tokenizer.token_to_id("<s>")
        self._eos = self._tokenizer.token_to_id("</s>")
        self._prefix = self._tokenizer.encode(PREFIX, add_special_tokens=False).ids

        options = ort.SessionOptions()
        options.intra_op_num_threads = 2
        options.inter_op_num_threads = 1
        options.enable_cpu_mem_arena = False
        self._session = ort.InferenceSession(
            str(path / "model_quantized.onnx"),
            sess_options=options,
            providers=["CPUExecutionProvider"],
        )
        self._lock = Lock()

    def __call__(self, texts: list[str]) -> tuple[list[list[float]], int]:
        np = self._np
        vectors = []
        token_count = 0
        window_size = CONTEXT_TOKENS - len(self._prefix) - 2
        for text in texts:
            encoded = self._tokenizer.encode(f"{PREFIX} {text}", add_special_tokens=False).ids
            content = encoded[len(self._prefix) :]
            vector = np.zeros(DIMENSIONS, dtype=np.float32)
            for start in range(0, max(1, len(content)), window_size):
                window = content[start : start + window_size]
                ids = np.asarray([[self._bos, *self._prefix, *window, self._eos]], dtype=np.int64)
                # Single-window inference bounds memory and makes dynamic quantization
                # independent of the other inputs in an HTTP batch.
                with self._lock:
                    (states,) = self._session.run(
                        ["last_hidden_state"],
                        {
                            "input_ids": ids,
                            "attention_mask": np.ones_like(ids),
                            "token_type_ids": np.zeros_like(ids),
                        },
                    )
                vector += states[0].mean(axis=0) * max(1, len(window))
                token_count += ids.size

            norm = np.linalg.norm(vector)
            if not np.isfinite(norm) or norm == 0:
                raise RuntimeError("local embedding model produced an invalid vector")
            vectors.append((vector / norm).tolist())
        return vectors, token_count


def main() -> None:
    uvicorn.run(create_app(LocalEncoder(MODEL_PATH)), host="0.0.0.0", port=8080, access_log=False)


if __name__ == "__main__":
    main()
