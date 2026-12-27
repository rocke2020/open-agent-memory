#!/usr/bin/env bash
set -euo pipefail

export PATH="/usr/lib/postgresql/18/bin:$PATH"
data=/var/lib/postgresql/18
socket=/run/postgresql
config=/etc/oam-standalone

as_postgres=(setpriv --reuid postgres --regid postgres --init-groups --no-new-privs --)
as_oam=(setpriv --reuid oam --regid oam --init-groups --no-new-privs --)

# Hold the lock until both services have stopped. Sharing a data volume across
# containers can otherwise let two PID namespaces mistake a live postmaster for a stale one.
exec 9>/var/lib/postgresql/.oam-standalone.lock
flock -n 9 || { echo 'The OAM database volume is already in use' >&2; exit 1; }

postgres_pid=
api_pid=
embedding_pid=
setup_pid=
initializing=
shutdown() {
    if [[ -n "$setup_pid" ]]; then
        kill -TERM "$setup_pid" 2>/dev/null || true
        wait "$setup_pid" || true
    fi
    if [[ -n "$api_pid" ]]; then
        kill -TERM "$api_pid" 2>/dev/null || true
        if ! timeout 90s tail --pid="$api_pid" -s 0.2 -f /dev/null; then
            echo 'OAM API is still stopping; closing it so PostgreSQL can shut down' >&2
            kill -KILL "$api_pid" 2>/dev/null || true
        fi
        wait "$api_pid" || true
    fi
    if [[ -n "$embedding_pid" ]]; then
        kill -TERM "$embedding_pid" 2>/dev/null || true
    fi
    if [[ -n "$postgres_pid" ]]; then
        kill -INT "$postgres_pid" 2>/dev/null || true
        wait "$postgres_pid" || true
    fi
    if [[ -n "$embedding_pid" ]]; then
        wait "$embedding_pid" || true
    fi
    if [[ -n "$initializing" ]]; then
        rm -rf -- "$initializing"
    fi
}
trap shutdown EXIT
trap 'exit 0' TERM INT

# Bash can handle a stop signal while waiting for a tracked asynchronous child.
run_setup() {
    "$@" <&0 9>&- &
    setup_pid=$!
    wait "$setup_pid"
    setup_pid=
}

await_ready() {
    local pid=$1 service=$2
    shift 2
    for ((attempt = 0; attempt < 60; attempt++)); do
        if "$@" 2>/dev/null; then
            return
        fi
        kill -0 "$pid" 2>/dev/null || { echo "$service stopped during startup" >&2; return 1; }
        sleep 0.5
    done
    echo "$service did not become ready" >&2
    return 1
}

embedding_endpoint="${OAM_EMBEDDING_URL:-}"
if [[ -z "$embedding_endpoint" && -n "${OAM_CONFIG:-}" ]]; then
    embedding_endpoint=$(python - <<'PY'
import os

from oam.config import ConfigurationError, load_config

try:
    binding = load_config(os.environ["OAM_CONFIG"]).config.models.embedding
except ConfigurationError:
    raise SystemExit("Invalid OAM configuration") from None
if binding is not None and os.environ.get(binding.endpoint_env, "").strip():
    print("configured")
PY
    )
fi
if [[ -z "$embedding_endpoint" ]]; then
    export OAM_EMBEDDING_URL=http://127.0.0.1:8080/v1
    export OAM_EMBEDDING_MODEL=embeddinggemma-2-onnx-q4
    export OAM_BUNDLED_EMBEDDING_TOKENIZER=/opt/oam-embedding/tokenizer.json
    export OAM_CONFIG="${OAM_CONFIG:-$config/embedding.yaml}"
    "${as_oam[@]}" python - 9>&- <<'PY'
import os

from oam.config import load_config
from oam.gemma_embeddings_api import DIMENSIONS

config = load_config(os.environ["OAM_CONFIG"]).config
if config.index.embedding_dimensions != DIMENSIONS:
    raise SystemExit(f"Bundled embeddings require index.embedding_dimensions: {DIMENSIONS}")
if config.models.embedding is None or config.models.embedding.protocol != "openai_compatible":
    raise SystemExit("Bundled embeddings require models.embedding.protocol: openai_compatible")
PY
    env -i "PATH=$PATH" "LANG=$LANG" "${as_oam[@]}" python - 9>&- <<'PY' &
import uvicorn

from oam.gemma_embeddings_api import create_app
from oam.standalone_embeddings import MODEL, MODEL_PATH, LocalEncoder

uvicorn.run(
    create_app(LocalEncoder(MODEL_PATH), model=MODEL, strict_model=True), host="127.0.0.1", port=8080,
    access_log=False, timeout_graceful_shutdown=5,
)
PY
    embedding_pid=$!
    await_ready "$embedding_pid" 'Bundled embeddings' \
        python -c "from urllib.request import ProxyHandler, build_opener; build_opener(ProxyHandler({})).open('http://127.0.0.1:8080/health/ready', timeout=1).close()"
fi

if [[ ! -e "$data" ]]; then
    initializing=$(mktemp -d "${data}.init.XXXXXXXX")
    chown postgres:postgres "$initializing"
    run_setup "${as_postgres[@]}" initdb -D "$initializing" \
        --auth-local=peer --auth-host=reject --username=postgres
    mv -T "$initializing" "$data"
    initializing=
fi
install -d -o postgres -g postgres -m 0755 "$socket"

env -i "PATH=$PATH" "LANG=$LANG" "${as_postgres[@]}" postgres -D "$data" \
    -c jit=off -c listen_addresses= -c "unix_socket_directories=$socket" \
    -c "hba_file=$config/pg_hba.conf" -c "ident_file=$config/pg_ident.conf" 9>&- &
postgres_pid=$!

await_ready "$postgres_pid" PostgreSQL \
    "${as_postgres[@]}" pg_isready -q -t 1 -h "$socket" -U postgres -d postgres

run_setup "${as_postgres[@]}" psql -X -v ON_ERROR_STOP=1 -h "$socket" -U postgres -d postgres <<'SQL'
SELECT 'CREATE DATABASE oam' WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = 'oam') \gexec
SQL
export OAM_MIGRATION_DSN="host=$socket dbname=oam user=postgres"
run_setup "${as_postgres[@]}" oam migrate

# PostgreSQL peer authentication binds these roles to the non-root OAM OS account.
OAM_API_DB_PASSWORD='' OAM_QUEUE_DB_PASSWORD='' OAM_CONTENT_DB_PASSWORD='' \
    run_setup "${as_postgres[@]}" psql -X -h "$socket" -U postgres -d oam -f /app/runtime-roles.sql
unset OAM_MIGRATION_DSN
# A custom operator file can override the image's standalone authentication mode.
web_login=
if [[ -n "${OAM_WEB_ACCESS_KEY:-}" ]]; then
    web_login=$(python - <<'PY'
import os

from oam.config import load_config
from oam.paths import default_config_path
from oam.startup import inspector_key

config = load_config(os.environ.get("OAM_CONFIG", default_config_path())).config
if inspector_key(config, os.environ):
    print("enabled")
PY
    )
fi
if [[ "$web_login" != enabled ]]; then
    unset OAM_ROOT_API_KEY OAM_WEB_ACCESS_KEY
fi

export OAM_API_DSN="host=$socket dbname=oam user=oam_api_login"
export OAM_WORKER_QUEUE_DSN="host=$socket dbname=oam user=oam_queue_login"
export OAM_WORKER_CONTENT_DSN="host=$socket dbname=oam user=oam_content_login"
"${as_oam[@]}" oam api --host 0.0.0.0 9>&- &
api_pid=$!
service_pids=("$postgres_pid" "$api_pid")
if [[ -n "$embedding_pid" ]]; then
    service_pids+=("$embedding_pid")
fi
for pid in "${service_pids[@]}"; do
    kill -0 "$pid" 2>/dev/null || { echo 'An OAM service process stopped during startup' >&2; exit 1; }
done
wait -n "${service_pids[@]}" || true
echo 'An OAM service process stopped' >&2
exit 1
