ARG OAM_IMAGE=open-agent-memory:0.3.10
FROM ${OAM_IMAGE}

ARG DEBIAN_MIRROR=https://deb.debian.org
ARG POSTGRESQL_APT_MIRROR=https://apt.postgresql.org/pub/repos/apt
USER root
ADD --chmod=644 --checksum=sha256:0144068502a1eddd2a0280ede10ef607d1ec592ce819940991203941564e8e76 \
    https://www.postgresql.org/media/keys/ACCC4CF8.asc /etc/apt/keyrings/postgresql.asc
RUN printf 'deb [signed-by=/etc/apt/keyrings/postgresql.asc] %s trixie-pgdg main\n' "$POSTGRESQL_APT_MIRROR" \
        > /etc/apt/sources.list.d/postgresql.list \
    && sed -i "s|http://deb.debian.org|${DEBIAN_MIRROR%/}|g" /etc/apt/sources.list.d/debian.sources \
    && apt-get -o Acquire::Retries=2 update \
    && apt-get install -y --no-install-recommends postgresql-common \
    && printf 'create_main_cluster = false\n' > /etc/postgresql-common/createcluster.conf \
    && apt-get install -y --no-install-recommends postgresql-18 postgresql-18-pgvector tini \
    && rm -rf /var/lib/apt/lists/*

COPY deploy/embedding/requirements.txt /opt/oam-embedding/requirements.txt
RUN /usr/local/bin/python -m pip --python /opt/venv/bin/python install --no-cache-dir \
    --only-binary :all: --no-deps --require-hashes -r /opt/oam-embedding/requirements.txt
ARG GEMMA_ONNX=https://huggingface.co/onnx-community/embeddinggemma-2-ONNX/resolve/daa72c51243991dfcaf9f9137d2c573d8f7790c0
ADD --chmod=644 --checksum=sha256:f9eeba97acddf139b8ee2ddf04bc30dceafa88de93fadf74d7644e0d61a477a9 \
    ${GEMMA_ONNX}/onnx/model_q4.onnx /opt/oam-embedding/model_q4.onnx
ADD --chmod=644 --checksum=sha256:c3975f2d1ab7a1878ae31a7d7a9b7804a827aff3800b60dfceafce21cac3df49 \
    ${GEMMA_ONNX}/onnx/model_q4.onnx_data /opt/oam-embedding/model_q4.onnx_data
ADD --chmod=644 --checksum=sha256:7ea284226d4938f0ad921ab091f1d80a9ca699aa802984ef5cd5eec4f4761d96 \
    ${GEMMA_ONNX}/onnx/vision_encoder_q4.onnx /opt/oam-embedding/vision_encoder_q4.onnx
ADD --chmod=644 --checksum=sha256:0a9d6c927334f152a33dd90874f65d6ea5228999abe6a450d3f7813677fa704c \
    ${GEMMA_ONNX}/onnx/vision_encoder_q4.onnx_data /opt/oam-embedding/vision_encoder_q4.onnx_data
ADD --chmod=644 --checksum=sha256:4d777ef5bdc1aa36227abdfb77c3e49e7b9c892d16e1b6bda41c393504828be4 \
    ${GEMMA_ONNX}/tokenizer.json /opt/oam-embedding/tokenizer.json
# Count literal media markers as ordinary text in both admission and inference.
RUN python - <<'PY'
import json
from pathlib import Path

path = Path("/opt/oam-embedding/tokenizer.json")
tokenizer = json.loads(path.read_text())
tokenizer["added_tokens"] = [token for token in tokenizer["added_tokens"] if not token["special"]]
path.write_text(json.dumps(tokenizer, ensure_ascii=False, separators=(",", ":")))
PY
# EmbeddingGemma and the bundled Qwen tokenizers share this Apache-2.0 text.
COPY third_party_licenses/qwen-tokenizer-Apache-2.0.txt /opt/oam-embedding/LICENSE
# The versioned base provides OAM; the embedding server ships with this variant.
COPY src/oam/gemma_embeddings_api.py src/oam/standalone_embeddings.py /opt/venv/lib/python3.12/site-packages/oam/

COPY deploy/runtime-roles.sql /app/runtime-roles.sql
COPY deploy/standalone/oam.yaml /app/configs/oam.yaml
COPY deploy/standalone/pg_hba.conf deploy/standalone/pg_ident.conf deploy/standalone/embedding.yaml /etc/oam-standalone/
COPY --chmod=755 deploy/standalone/start.sh /usr/local/bin/oam-standalone

VOLUME ["/var/lib/postgresql"]
STOPSIGNAL SIGTERM
HEALTHCHECK CMD ["python", "-c", "from urllib.request import ProxyHandler, build_opener; build_opener(ProxyHandler({})).open('http://127.0.0.1:17333/health/ready', timeout=3).close()"]
ENTRYPOINT ["tini", "--", "/usr/local/bin/oam-standalone"]
CMD []
