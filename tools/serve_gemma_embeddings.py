"""Serve a local BF16 EmbeddingGemma 2 checkpoint through the text and PNG embedding API."""

import argparse
import sys
from importlib import import_module
from pathlib import Path
from threading import Lock

import uvicorn

if __name__ == "__main__":
    # The checkpoint can run in a separate inference environment without OAM installed.
    sys.path.append(str(Path(__file__).resolve().parents[1] / "src" / "oam"))
    from gemma_embeddings_api import DEFAULT_IMAGE_TOKENS, Encode, ModelInput, create_app
else:
    from oam.gemma_embeddings_api import DEFAULT_IMAGE_TOKENS, Encode, ModelInput, create_app

MODEL_BATCH_SIZE = 8


def local_encoder(checkpoint: Path, device: str | None) -> Encode:
    sentence_transformers = import_module("sentence_transformers")
    torch = import_module("torch")
    encoder = sentence_transformers.SentenceTransformer(
        str(checkpoint),
        device=device,
        local_files_only=True,
        model_kwargs={"torch_dtype": torch.bfloat16},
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
                    batch,
                    batch_size=len(batch),
                    normalize_embeddings=True,
                    show_progress_bar=False,
                    convert_to_tensor=True,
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
