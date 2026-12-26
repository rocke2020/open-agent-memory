FROM python:3.12-slim@sha256:4840d514c583a4d3d8cad3940e68dee6f0f6f3635c12fcd0a3d74c21a5b93a54 AS builder

ARG UV_VERSION=0.9.28
RUN apt-get update \
    && apt-get install -y --no-install-recommends g++ \
    && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir "uv==${UV_VERSION}"
WORKDIR /build
COPY pyproject.toml uv.lock README.md LICENSE THIRD_PARTY.md ./
COPY third_party_licenses/ third_party_licenses/
COPY src/ src/
COPY migrations/ migrations/
COPY configs/defaults.yaml configs/oam.yaml configs/
ENV UV_PROJECT_ENVIRONMENT=/opt/venv UV_LINK_MODE=copy
RUN uv sync --locked --no-dev --no-editable

FROM python:3.12-slim@sha256:4840d514c583a4d3d8cad3940e68dee6f0f6f3635c12fcd0a3d74c21a5b93a54 AS runtime-base
RUN apt-get update \
    && apt-get install -y --no-install-recommends libpq5 ca-certificates fonts-dejavu-core ffmpeg \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --uid 10001 --create-home oam
COPY --from=builder /opt/venv /opt/venv
ENV PATH="/opt/venv/bin:${PATH}" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
USER oam
EXPOSE 17333
ENTRYPOINT ["oam"]
CMD ["api", "--host", "0.0.0.0"]

FROM runtime-base AS personal
USER root
COPY deploy/embedding/requirements.txt /opt/oam-embedding/requirements.txt
RUN --mount=type=bind,from=builder,source=/usr/local/bin/uv,target=/usr/local/bin/uv \
    uv --no-cache pip install --python /opt/venv/bin/python --only-binary :all: \
    --no-deps --require-hashes -r /opt/oam-embedding/requirements.txt
ADD --checksum=sha256:f80102d3f2a1229f387d3c81909990d8945513e347b0eab049f7de3c6f98c193 \
    --chmod=644 \
    https://huggingface.co/Xenova/multilingual-e5-small/resolve/761b726dd34fb83930e26aab4e9ac3899aa1fa78/onnx/model_quantized.onnx \
    /opt/oam-embedding/model_quantized.onnx
ADD --checksum=sha256:0b44a9d7b51c3c62626640cda0e2c2f70fdacdc25bbbd68038369d14ebdf4c39 \
    --chmod=644 \
    https://huggingface.co/Xenova/multilingual-e5-small/resolve/761b726dd34fb83930e26aab4e9ac3899aa1fa78/tokenizer.json \
    /opt/oam-embedding/tokenizer.json
COPY deploy/embedding/multilingual-e5-MIT.txt /opt/oam-embedding/LICENSE
COPY deploy/runtime-roles.sql /app/runtime-roles.sql
USER oam

FROM runtime-base AS runtime
COPY deploy/docker/runtime.yaml /app/configs/oam.yaml
