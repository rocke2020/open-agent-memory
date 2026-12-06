"""Owner-side cloud snapshot acquisition and explicit OAM submission."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote, urlsplit

import httpx
from cloud_budget import AcquisitionBudget, BudgetExceeded, read_response


class ImportFailure(ValueError):
    pass


@dataclass(frozen=True)
class Snapshot:
    content: bytes
    filename: str
    media_type: str
    cloud_source: dict

    def __post_init__(self):
        if len(self.content) > 16 * 1024 * 1024:
            raise BudgetExceeded("cloud artifact exceeds 16 MiB limit")


def source_parts(url: str, provider: str):
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        raise ImportFailure("use a clean HTTPS source URL without query or credentials")
    host = parsed.hostname or ""
    domains = {"feishu": "feishu.cn", "lark": "larksuite.com", "dingtalk": "dingtalk.com"}
    domain = domains[provider]
    if host != domain and not host.endswith("." + domain):
        raise ImportFailure("source URL does not match provider")
    parts = parsed.path.strip("/").split("/")
    if len(parts) < 2 or not all(parts):
        raise ImportFailure("source URL must identify an object")
    if not re.fullmatch(r"[A-Za-z0-9_-]+", parts[-1]):
        raise ImportFailure("invalid cloud object identifier")
    return parts[-2], parts[-1]


def provenance(provider, url, object_id):
    return {
        "provider": provider,
        "source_url": url,
        "object_id": object_id,
        "fetched_at": datetime.now(UTC).isoformat(),
    }


def fetch_feishu(
    url: str,
    user_token: str,
    *,
    client: httpx.Client,
    provider="feishu",
    native_blocks=False,
    filename=None,
    budget=None,
) -> Snapshot:
    budget = budget or AcquisitionBudget()
    kind, token = source_parts(url, provider)
    origin = "https://open.feishu.cn" if provider == "feishu" else "https://open.larksuite.com"

    def get(path, **params):
        response = read_response(
            client,
            "GET",
            origin + "/open-apis/" + path,
            params=params,
            headers={"Authorization": "Bearer " + user_token},
            budget=budget,
        )
        if response.status_code != 200:
            raise ImportFailure("cloud request failed HTTP " + str(response.status_code))
        data = response.json()
        if data.get("code") != 0 or not isinstance(data.get("data"), dict):
            raise ImportFailure("cloud provider rejected the operation")
        return data["data"]

    if kind == "wiki":
        node = get("wiki/v2/spaces/get_node", token=token)["node"]
        kind, token = node["obj_type"], node["obj_token"]
        if not re.fullmatch(r"[A-Za-z0-9_-]+", token):
            raise ImportFailure("invalid resolved object identifier")
    if kind in {"doc", "docs"}:
        from time import sleep

        response = read_response(
            client,
            "POST",
            origin + "/open-apis/drive/v1/export_tasks",
            budget=budget,
            headers={"Authorization": "Bearer " + user_token},
            json={"file_extension": "docx", "token": token, "type": "doc"},
        )
        payload = response.json()
        if response.status_code != 200 or payload.get("code") != 0:
            raise ImportFailure("legacy document export denied")
        ticket = payload["data"]["ticket"]
        for attempt in range(30):
            result = get(f"drive/v1/export_tasks/{ticket}", token=token)["result"]
            status = result.get("job_status")
            if status == 0:
                file_token = result["file_token"]
                artifact = read_response(
                    client,
                    "GET",
                    origin + f"/open-apis/drive/v1/export_tasks/file/{file_token}/download",
                    budget=budget,
                    headers={"Authorization": "Bearer " + user_token},
                )
                if (
                    artifact.status_code != 200
                    or type(result.get("file_size")) is not int
                    or len(artifact.content) != result["file_size"]
                    or not artifact.content
                ):
                    raise ImportFailure("export artifact does not match completed job")
                return Snapshot(
                    artifact.content,
                    "document.docx",
                    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                    provenance(provider, url, token),
                )
            if status not in {1, 2}:
                raise ImportFailure("legacy document export did not succeed")
            if attempt < 29:
                sleep(min(1, budget.remaining()))
        raise ImportFailure("legacy document export remains unfinished")
    if kind in {"base", "bitable"}:

        def pages(path, page_size):
            page_token = None
            seen = set()
            while True:
                params = {"page_size": page_size}
                if page_token:
                    params["page_token"] = page_token
                data = get(path, **params)
                budget.consume_items(len(data["items"]))
                yield from data["items"]
                if not data.get("has_more"):
                    break
                page_token = data.get("page_token")
                if not page_token or page_token in seen:
                    raise ImportFailure("invalid table pagination")
                seen.add(page_token)

        lines = []
        for table in pages(f"bitable/v1/apps/{token}/tables", 100):
            table_id = table["table_id"]
            lines.extend([f"# {table['name']} [table:{table_id}]", ""])
            for record in pages(f"bitable/v1/apps/{token}/tables/{table_id}/records", 500):
                lines.extend(
                    [
                        f"[table:{table_id} record:{record['record_id']}] "
                        + json.dumps(record["fields"], ensure_ascii=False),
                        "",
                    ]
                )
        return Snapshot(
            "\n".join(lines).encode(),
            "records.md",
            "text/markdown",
            provenance(provider, url, token),
        )
    if kind in {"sheet", "sheets"}:
        from urllib.parse import quote

        def column(number):
            result = ""
            while number:
                number, rem = divmod(number - 1, 26)
                result = chr(65 + rem) + result
            return result

        lines = []
        for sheet in get(f"sheets/v3/spreadsheets/{token}/sheets/query")["sheets"]:
            sheet_id = sheet["sheet_id"]
            grid = sheet["grid_properties"]
            rows, cols = grid["row_count"], grid["column_count"]
            if rows * cols > 1_000_000:
                raise ImportFailure(
                    "sheet exceeds client snapshot cell limit; export selected range"
                )
            lines.extend([f"# {sheet['title']} [sheet:{sheet_id}]", ""])
            for start in range(1, rows + 1, 200):
                cell_range = f"{sheet_id}!A{start}:{column(cols)}{min(rows, start + 199)}"
                values = get(
                    f"sheets/v2/spreadsheets/{token}/values/{quote(cell_range, safe='')}",
                    valueRenderOption="ToString",
                )["valueRange"]["values"]
                budget.consume_items(sum(len(row) for row in values))
                for offset, row in enumerate(values):
                    for index, value in enumerate(row, 1):
                        if value is not None:
                            lines.append(
                                f"[sheet:{sheet_id} cell:{column(index)}{start + offset}] "
                                + json.dumps(value, ensure_ascii=False)
                            )
            lines.append("")
        return Snapshot(
            "\n".join(lines).encode(),
            "sheets.md",
            "text/markdown",
            provenance(provider, url, token),
        )
    if kind == "file":
        if not filename or Path(filename).name != filename:
            raise ImportFailure("selected file download requires original --filename")
        response = read_response(
            client,
            "GET",
            origin + f"/open-apis/drive/v1/files/{token}/download",
            headers={"Authorization": "Bearer " + user_token},
            budget=budget,
        )
        if response.status_code != 200 or not response.content:
            raise ImportFailure("selected file download failed")
        import mimetypes

        return Snapshot(
            response.content,
            filename,
            mimetypes.guess_type(filename)[0] or "application/octet-stream",
            provenance(provider, url, token),
        )
    if kind == "docx" and native_blocks:
        lines = []
        page_token = None
        seen = set()
        while True:
            params = {"page_size": 500}
            if page_token:
                params["page_token"] = page_token
            data = get(f"docx/v1/documents/{token}/blocks", **params)
            budget.consume_items(len(data["items"]))
            for block in data["items"]:
                block_id = block["block_id"]
                for name, value in block.items():
                    if not isinstance(value, dict) or "elements" not in value:
                        continue
                    text = "".join(
                        element.get("text_run", {}).get("content", "")
                        for element in value["elements"]
                    )
                    if not text.strip():
                        continue
                    prefix = (
                        "#" * int(name[-1]) + " " if re.fullmatch(r"heading[1-9]", name) else ""
                    )
                    lines.extend([f"{prefix}{text} [block:{block_id}]", ""])
            if not data.get("has_more"):
                break
            page_token = data.get("page_token")
            if not page_token or page_token in seen:
                raise ImportFailure("invalid block pagination")
            seen.add(page_token)
        content = "\n".join(lines)
        if not content.strip():
            raise ImportFailure("document contains no supported native text blocks")
        return Snapshot(
            content.encode(), "document.md", "text/markdown", provenance(provider, url, token)
        )
    if kind != "docx":
        raise ImportFailure("this client currently supports docx and wiki nodes resolving to docx")
    content = get(f"docx/v1/documents/{token}/raw_content").get("content")
    if not isinstance(content, str) or not content.strip():
        raise ImportFailure("cloud document returned empty or malformed content")
    return Snapshot(
        content.encode(), "document.txt", "text/plain", provenance(provider, url, token)
    )


def from_exported_file(
    path: Path, *, provider: str, source_url: str, object_id: str, fetched_at: str, media_type: str
) -> Snapshot:
    source_parts(source_url, provider)
    try:
        timestamp = datetime.fromisoformat(fetched_at)
    except ValueError as exc:
        raise ImportFailure("invalid fetched_at timestamp") from exc
    if timestamp.utcoffset() is None or not object_id.strip():
        raise ImportFailure("timezone-aware fetched_at and object_id are required")
    content = path.read_bytes()
    if not content:
        raise ImportFailure("owner-exported artifact is empty")
    cloud = provenance(provider, source_url, object_id)
    cloud["fetched_at"] = fetched_at
    return Snapshot(content, path.name, media_type, cloud)


def validate_dws_result(result):
    if (
        result.get("ok") is not True
        or result.get("complete") is not True
        or result.get("status") != "success"
    ):
        raise ImportFailure(
            "DingTalk export did not report complete success; retain connector job for recovery"
        )


def fetch_dingtalk(url: str, *, run=subprocess.run, filename=None) -> Snapshot:
    _, object_id = source_parts(url, "dingtalk")
    with tempfile.TemporaryDirectory(prefix="oam-cloud-") as directory:
        result = run(
            (
                [
                    "dws",
                    "drive",
                    "+download",
                    "--node",
                    object_id,
                    "--output",
                    "./snapshot.md",
                    "--format",
                    "json",
                ]
                if filename
                else [
                    "dws",
                    "doc",
                    "+export",
                    "--node",
                    url,
                    "--export-format",
                    "markdown",
                    "--output",
                    "./snapshot.md",
                    "--format",
                    "json",
                ]
            ),
            cwd=directory,
            capture_output=True,
            timeout=300,
            check=False,
        )
        if result.returncode:
            raise ImportFailure("DingTalk export failed; inspect local connector job state")
        reported = json.loads(result.stdout)
        validate_dws_result(reported)
        data = reported.get("data", {})
        expected_path = Path(directory, "snapshot.md").resolve()
        local_path = Path(data.get("localPath", ""))
        local_path = local_path if local_path.is_absolute() else Path(directory, local_path)
        if local_path.resolve() != expected_path:
            raise ImportFailure("DingTalk reported a different local artifact")
        content = expected_path.read_bytes()
        if type(data.get("sizeBytes")) is not int or data["sizeBytes"] != len(content):
            raise ImportFailure("DingTalk reported a different artifact size")
    if not content.strip():
        raise ImportFailure("DingTalk export produced an empty snapshot")
    import mimetypes

    return Snapshot(
        content,
        filename or "document.md",
        (mimetypes.guess_type(filename)[0] or "application/octet-stream")
        if filename
        else "text/markdown",
        provenance("dingtalk", url, object_id),
    )


def atomic_write(path: Path, content: bytes):
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".pending-", delete=False) as output:
        pending = Path(output.name)
        try:
            output.write(content)
            output.flush()
            os.fsync(output.fileno())
            os.replace(pending, path)
        finally:
            pending.unlink(missing_ok=True)


def save_snapshot(snapshot: Snapshot, directory: Path):
    directory.mkdir(parents=True, exist_ok=False)
    directory.chmod(0o700)
    atomic_write(directory / "original", snapshot.content)
    metadata = {
        "filename": snapshot.filename,
        "media_type": snapshot.media_type,
        "cloud_source": snapshot.cloud_source,
        "sha256": hashlib.sha256(snapshot.content).hexdigest(),
    }
    atomic_write(directory / "snapshot.json", json.dumps(metadata, ensure_ascii=False).encode())


def load_snapshot(directory: Path) -> Snapshot:
    data = json.loads((directory / "snapshot.json").read_text())
    content = (directory / "original").read_bytes()
    if hashlib.sha256(content).hexdigest() != data["sha256"]:
        raise ImportFailure("saved snapshot checksum mismatch")
    return Snapshot(content, data["filename"], data["media_type"], data["cloud_source"])


def submit(
    snapshot: Snapshot,
    *,
    client: httpx.Client,
    target: str,
    oam_token: str,
    user_id: str,
    document_id: str | None,
    idempotency_key: str,
):
    parsed = urlsplit(target)
    if (
        parsed.scheme not in {"https", "http"}
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        raise ImportFailure("invalid OAM target")
    if parsed.scheme == "http" and parsed.hostname not in {"localhost", "127.0.0.1", "::1"}:
        raise ImportFailure("remote OAM target must use HTTPS")
    if snapshot.media_type == "application/vnd.oam.cloud-collection+zip":
        if not document_id:
            raise ImportFailure("collection import requires --document-id")
        response = client.post(
            target.rstrip("/")
            + f"/v1/users/{quote(user_id, safe='')}/resource-collections/"
            + f"{quote(document_id, safe='')}/imports",
            headers={
                "Authorization": "Bearer " + oam_token,
                "Idempotency-Key": idempotency_key,
                "Content-Type": snapshot.media_type,
            },
            content=snapshot.content,
            follow_redirects=False,
        )
    else:
        metadata = {
            "input_type": "document",
            "update_mode": "replace",
            **({"document_id": document_id} if document_id is not None else {}),
            "cloud_source": snapshot.cloud_source,
        }
        response = client.post(
            target.rstrip("/") + f"/v1/users/{quote(user_id, safe='')}/resources",
            headers={"Authorization": "Bearer " + oam_token, "Idempotency-Key": idempotency_key},
            data={"metadata": json.dumps(metadata)},
            files={"original": (snapshot.filename, snapshot.content, snapshot.media_type)},
            follow_redirects=False,
        )
    if response.status_code != 202:
        raise ImportFailure("OAM submission failed HTTP " + str(response.status_code))
    receipt = response.json()
    if not isinstance(receipt, dict) or not receipt.get("operation_id"):
        raise ImportFailure("OAM returned no operation receipt")
    return receipt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--provider", choices=["dingtalk", "feishu", "lark"])
    parser.add_argument("--source-url")
    parser.add_argument("--snapshot-dir", type=Path, required=True)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--exported-file", type=Path)
    parser.add_argument("--object-id")
    parser.add_argument("--fetched-at")
    parser.add_argument("--media-type")
    parser.add_argument("--filename")
    parser.add_argument("--include-descendants", action="store_true")
    parser.add_argument("--max-nodes", type=int, default=100)
    parser.add_argument("--max-depth", type=int, default=3)
    parser.add_argument("--target", required=True)
    parser.add_argument("--user-id", required=True)
    parser.add_argument("--document-id", help="Existing resource to update, or collection ID")
    parser.add_argument("--idempotency-key", required=True)
    args = parser.parse_args()
    try:
        with httpx.Client(timeout=60, trust_env=False) as client:
            if args.resume:
                snapshot = load_snapshot(args.snapshot_dir)
            else:
                if not args.provider or not args.source_url:
                    parser.error("--provider and --source-url required for acquisition")
                if args.exported_file:
                    if not all((args.object_id, args.fetched_at, args.media_type)):
                        parser.error("owner export requires --object-id --fetched-at --media-type")
                    snapshot = from_exported_file(
                        args.exported_file,
                        provider=args.provider,
                        source_url=args.source_url,
                        object_id=args.object_id,
                        fetched_at=args.fetched_at,
                        media_type=args.media_type,
                    )
                elif args.provider in {"feishu", "lark"} and (
                    args.include_descendants
                    or source_parts(args.source_url, args.provider)[0] == "folder"
                ):
                    if not args.document_id:
                        parser.error("collection import requires --document-id")
                    from cloud_collection import fetch_collection

                    snapshot = fetch_collection(
                        args.source_url,
                        os.environ["CLOUD_USER_ACCESS_TOKEN"],
                        client=client,
                        provider=args.provider,
                        include_descendants=args.include_descendants,
                        max_nodes=args.max_nodes,
                        max_depth=args.max_depth,
                    )
                else:
                    snapshot = (
                        fetch_dingtalk(args.source_url, filename=args.filename)
                        if args.provider == "dingtalk"
                        else fetch_feishu(
                            args.source_url,
                            os.environ["CLOUD_USER_ACCESS_TOKEN"],
                            client=client,
                            provider=args.provider,
                            native_blocks=True,
                            filename=args.filename,
                        )
                    )
                save_snapshot(snapshot, args.snapshot_dir)
            if (
                snapshot.media_type == "application/vnd.oam.cloud-collection+zip"
                and not args.document_id
            ):
                parser.error("collection import requires --document-id")
            identity = {
                "target": args.target,
                "user_id": args.user_id,
                "document_id": args.document_id,
                "idempotency_key": args.idempotency_key,
            }
            identity_path = args.snapshot_dir / "submission.json"
            if identity_path.exists():
                if json.loads(identity_path.read_text()) != identity:
                    raise ImportFailure("resume submission identity differs from saved target")
            else:
                atomic_write(identity_path, json.dumps(identity).encode())
            print(
                json.dumps(
                    submit(
                        snapshot,
                        client=client,
                        target=args.target,
                        oam_token=os.environ["OAM_API_KEY"],
                        user_id=args.user_id,
                        document_id=args.document_id,
                        idempotency_key=args.idempotency_key,
                    )
                )
            )
    except (
        ImportFailure,
        BudgetExceeded,
        KeyError,
        OSError,
        httpx.HTTPError,
        subprocess.SubprocessError,
    ) as exc:
        # Connector/provider payloads and credentials must never be printed.
        parser.exit(1, f"import failed: {type(exc).__name__}; saved snapshot can be resumed\n")


if __name__ == "__main__":
    main()
