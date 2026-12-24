"""Smoke-test a standalone image with isolated, disposable PostgreSQL storage."""

import argparse
import base64
import json
import math
import secrets
import struct
import subprocess
import sys
import tempfile
import time
import zlib
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

HTTP = build_opener(ProxyHandler({}))


def docker(*args: str) -> str:
    return subprocess.check_output(["docker", *args], text=True, timeout=120).strip()


@contextmanager
def running(image: str, env_file: Path, volume: str) -> Iterator[tuple[str, str]]:
    container = docker(
        "run",
        "--rm",
        "--detach",
        "--pull=never",
        "--publish",
        "127.0.0.1::17333",
        "--env-file",
        str(env_file),
        "--mount",
        f"type=volume,src={volume},dst=/var/lib/postgresql",
        image,
    )
    with tempfile.TemporaryFile(mode="w+b") as logs:
        logger = subprocess.Popen(
            ["docker", "logs", "--follow", container], stdout=logs, stderr=subprocess.STDOUT
        )
        try:
            address = docker("port", container, "17333/tcp")
            url = f"http://{address}"
            deadline = time.monotonic() + 75
            while time.monotonic() < deadline:
                try:
                    with HTTP.open(f"{url}/health/ready", timeout=2) as response:
                        health = json.load(response)
                        assert health["ready"] and health["database"] == "connected"
                        assert health["schema"] == "current" and health["embedded_worker_running"]
                        break
                except OSError as error:
                    if not docker("ps", "--quiet", "--filter", f"id={container}"):
                        raise RuntimeError(
                            "standalone container stopped before becoming ready"
                        ) from error
                    time.sleep(0.5)
            else:
                raise RuntimeError("standalone container did not become ready")
            yield url, container
            docker("stop", "--time", "120", container)
            logger.wait(timeout=5)
            logs.seek(0)
            assert b"database system is shut down" in logs.read()
        except Exception:
            logs.seek(0)
            print(logs.read().decode(errors="replace"), file=sys.stderr)
            raise
        finally:
            if docker("ps", "--quiet", "--filter", f"id={container}"):
                docker("stop", "--time", "120", container)
            if logger.poll() is None:
                logger.terminate()
                logger.wait(timeout=5)


def solid_png(color: bytes) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return (
            struct.pack("!I", len(data)) + kind + data + struct.pack("!I", zlib.crc32(kind + data))
        )

    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack("!2I5B", 64, 64, 8, 2, 0, 0, 0))
    png += chunk(b"IDAT", zlib.compress((b"\x00" + color * 64) * 64)) + chunk(b"IEND", b"")
    return png


def verify_bundled_embeddings(container: str) -> None:
    docker(
        "exec",
        container,
        "python",
        "-c",
        """
from oam.config import load_config
from oam.models.embedding_inputs import configured_embedding_admission

config = load_config("/etc/oam-standalone/embedding.yaml").config
assert config.resource_page_embeddings_enabled
admission = configured_embedding_admission(
    config, {"OAM_BUNDLED_EMBEDDING_TOKENIZER": "/opt/oam-embedding/tokenizer.json"}
)
assert admission.fits("literal <|image|>")
assert not admission.fits("<|image|>" * 3072)
""",
    )
    model = "embeddinggemma-2-onnx-q4"
    text = _embedding_request(
        container,
        {
            "model": model,
            "input": [
                "task: search result | query: a red image",
                "task: search result | query: a blue image",
                "The literal placeholder <|image|> appears in this sentence.",
            ],
        },
    )
    images = []
    for color in (b"\xff\x00\x00", b"\x00\x00\xff"):
        url = "data:image/png;base64," + base64.b64encode(solid_png(color)).decode("ascii")
        message = {
            "role": "user",
            "content": [{"type": "image_url", "image_url": {"url": url}}],
        }
        images.extend(
            _embedding_request(
                container, {"model": model, "messages": [message], "image_tokens": 70}
            )
        )
    assert all(
        len(v) == 768 and math.isclose(math.hypot(*v), 1, abs_tol=1e-4) for v in [*text, *images]
    )
    assert len(text) == 3 and len(images) == 2
    for i, query in enumerate(text[:2]):
        scores = [sum(a * b for a, b in zip(query, image, strict=True)) for image in images]
        assert scores[i] > scores[1 - i], scores


def _embedding_request(container: str, payload: dict) -> list[list[float]]:
    output = subprocess.check_output(
        [
            "docker",
            "exec",
            "-i",
            container,
            "python",
            "-c",
            "\n".join(
                (
                    "import sys",
                    "from urllib.request import Request, urlopen",
                    "url = 'http://127.0.0.1:8080/v1/embeddings'",
                    "headers = {'Content-Type': 'application/json'}",
                    "request = Request(url, data=sys.stdin.buffer.read(), headers=headers)",
                    "with urlopen(request, timeout=30) as response:",
                    "    print(response.read().decode())",
                )
            ),
        ],
        input=json.dumps(payload),
        text=True,
        timeout=35,
    )
    return [row["embedding"] for row in json.loads(output)["data"]]


def verify_original(
    url: str, user: str, auth: dict[str, str], source_id: str, original: bytes
) -> None:
    request = Request(
        f"{url}/v1/users/{user}/resources/{source_id}/original",
        headers=auth,
    )
    with HTTP.open(request, timeout=5) as response:
        assert response.read() == original


def verify_image_recall(url: str, user: str, auth: dict[str, str]) -> dict[str, tuple[str, bytes]]:
    originals = {}
    for name, color in (("red", b"\xff\x00\x00"), ("blue", b"\x00\x00\xff")):
        original = solid_png(color)
        boundary = secrets.token_hex(12)
        parts = [
            f'--{boundary}\r\nContent-Disposition: form-data; name="metadata"\r\n\r\n'.encode(),
            b'{"input_type":"document","title":"Sample","update_mode":"replace"}\r\n',
            f'--{boundary}\r\nContent-Disposition: form-data; name="original"; '.encode(),
            b'filename="sample.png"\r\nContent-Type: image/png\r\n\r\n',
            original,
            f"\r\n--{boundary}--\r\n".encode(),
        ]
        request = Request(
            f"{url}/v1/users/{user}/resources",
            data=b"".join(parts),
            headers={
                **auth,
                "Idempotency-Key": name,
                "Content-Type": f"multipart/form-data; boundary={boundary}",
            },
        )
        with HTTP.open(request, timeout=15) as response:
            assert response.status == 202
            receipt = json.load(response)
        originals[name] = (receipt["source_id"], original)
        operation_url = f"{url}/v1/users/{user}/operations/{receipt['operation_id']}"
        deadline = time.monotonic() + 180
        while True:
            with HTTP.open(Request(operation_url, headers=auth), timeout=5) as response:
                operation = json.load(response)
            assert operation["status"] not in {"failed", "cancelled", "partial"}, operation
            if operation["status"] == "succeeded":
                assert operation["readiness"]["source_searchable"], operation
                break
            assert time.monotonic() < deadline, operation
            time.sleep(0.5)

    for color_name, (source_id, original) in originals.items():
        request = Request(
            f"{url}/v1/recall",
            data=json.dumps(
                {"user_id": user, "query": f"Locate solid {color_name} color"}
            ).encode(),
            headers={**auth, "Content-Type": "application/json"},
        )
        with HTTP.open(request, timeout=20) as response:
            result = json.load(response)
        citations = [c for item in result["items"] for c in item.get("citations", [])]
        assert citations and citations[0]["source_id"] == source_id, citations
        verify_original(url, user, auth, source_id, original)
    return originals


def verify(image: str, *, no_auth: bool = False) -> None:
    root = None if no_auth else secrets.token_hex(24)
    expected_mode = "none" if no_auth else "shared_key"
    directory_auth = {"Authorization": f"Bearer {root}"} if root is not None else {}
    user_id = "standalone-smoke"
    with tempfile.TemporaryDirectory(prefix="oam-standalone-") as scratch:
        env_file = Path(scratch) / "test.env"
        env_file.write_text(
            (f"OAM_ROOT_API_KEY={root}\n" if root else "")
            + "VLM_BASE_URL=http://127.0.0.1:9/v1\nVLM_API_KEY=fixture\nVLM_MODEL=fixture\n"
        )
        volume = docker("volume", "create", "--label", "org.openagentmemory.test=standalone")
        try:
            with running(image, env_file, volume) as (url, container):
                with HTTP.open(f"{url}/v1/capabilities", timeout=5) as response:
                    assert json.load(response)["auth_mode"] == expected_mode
                version, vector_version, jit = docker(
                    "exec",
                    "--user",
                    "postgres",
                    container,
                    "/usr/lib/postgresql/18/bin/psql",
                    "-XAt",
                    "-d",
                    "oam",
                    "-c",
                    "SELECT current_setting('server_version_num'), extversion, "
                    "current_setting('jit') FROM pg_extension WHERE extname = 'vector'",
                ).split("|")
                major, minor = divmod(int(version), 10000)
                assert major == 18 and vector_version
                assert jit == "off", jit
                print(f"PostgreSQL {major}.{minor} / pgvector {vector_version}")
                verify_bundled_embeddings(container)
                auth: dict[str, str] = {}
                if root is not None:
                    request = Request(
                        f"{url}/v1/users",
                        data=json.dumps({"user_id": user_id}).encode(),
                        headers={**directory_auth, "Content-Type": "application/json"},
                    )
                    with HTTP.open(request, timeout=10) as response:
                        user = json.load(response)
                        assert response.status == 201 and user["user_id"] == user_id
                        assert user["secret"]
                    auth = {"Authorization": f"Bearer {user['secret']}"}
                originals = verify_image_recall(url, user_id, auth)
            with running(image, env_file, volume) as (url, _):
                directory = Request(f"{url}/v1/users", headers=directory_auth)
                with HTTP.open(directory, timeout=5) as response:
                    users = json.load(response)["items"]
                    assert any(user["user_id"] == user_id for user in users), users
                for source_id, original in originals.values():
                    verify_original(url, user_id, auth, source_id, original)
                    if root is not None:
                        verify_original(url, user_id, directory_auth, source_id, original)
                path = f"{url}/v1/users/{user_id}/memories"
                if root is not None:
                    try:
                        HTTP.open(path, timeout=5).close()
                    except HTTPError as error:
                        assert error.code == 401
                    else:
                        raise AssertionError("unauthenticated memory request succeeded")
                request = Request(path, headers=auth)
                with HTTP.open(request, timeout=10) as response:
                    assert response.status == 200 and json.load(response)["items"] == []
                recall = Request(
                    f"{url}/v1/recall",
                    data=json.dumps(
                        {"user_id": user_id, "query": "Where did I leave my bike?"}
                    ).encode(),
                    headers={**auth, "Content-Type": "application/json"},
                )
                with HTTP.open(recall, timeout=15) as response:
                    diagnostics = json.load(response)["diagnostics"]
                    assert "embedding" in diagnostics["executed_stages"]
                    assert "dense" in diagnostics["executed_stages"]
        finally:
            deadline = time.monotonic() + 5
            while docker("ps", "--all", "--quiet", "--filter", f"volume={volume}"):
                if time.monotonic() >= deadline:
                    raise RuntimeError("Standalone test volume is still attached")
                time.sleep(0.1)
            docker("volume", "rm", volume)
    mode = "no API authentication" if no_auth else "keyed authentication"
    print(f"Standalone {mode}, text-to-image embeddings, dense recall, and persistence passed")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("image")
    parser.add_argument("--no-auth", action="store_true", help="start without an API key")
    args = parser.parse_args()
    verify(args.image, no_auth=args.no_auth)
