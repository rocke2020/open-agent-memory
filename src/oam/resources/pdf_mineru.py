"""Read page-local text from the standalone, local MinerU 4 CLI."""

from __future__ import annotations

import json
import os
import resource
import shutil
import signal
import subprocess
import sys
from contextlib import suppress
from pathlib import Path
from tempfile import TemporaryDirectory

from bs4 import BeautifulSoup

from oam.resources.types import ResourceLimitError, ResourceParseError

_BLOCK_CONTAINERS = {"list", "index", "table", "image", "chart", "code"}


def extract_mineru_pages(
    content: bytes, *, page_count: int, timeout_seconds: int, max_output_bytes: int
) -> tuple[str, ...]:
    executable = shutil.which("mineru-kit")
    if executable is None:
        raise ResourceParseError("MinerU requires mineru-kit on the worker PATH")
    executable = os.path.abspath(executable)
    environment = {
        name: os.environ[name]
        for name in ("HOME", "PATH", "MINERU_CONFIG", "CUDA_VISIBLE_DEVICES")
        if name in os.environ
    }
    if config_path := environment.get("MINERU_CONFIG"):
        environment["MINERU_CONFIG"] = str(Path(config_path).expanduser().resolve())
    environment.update(
        MINERU_MODEL_SOURCE="local",
        MINERU_LLM_AIDED_FEATURES_TITLE_LEVELING="false",
        MINERU_LLM_AIDED_FEATURES_CROSS_PAGE_TABLE_CELL_MERGE="false",
    )
    try:
        with TemporaryDirectory(prefix="oam-mineru-") as directory:
            source = Path(directory) / "input.pdf"
            output = Path(directory) / "result.json"
            source.write_bytes(content)
            with subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "oam.resources.pdf_mineru",
                    str(max_output_bytes),
                    executable,
                    "parse",
                    str(source),
                    "--output",
                    str(output),
                    "--format",
                    "middle_json",
                    "--tier",
                    "basic",
                    "--pages",
                    "all",
                    "--disable-image-analysis",
                ],
                cwd=directory,
                env={**environment, "TMPDIR": directory},
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            ) as process:
                try:
                    returncode = process.wait(timeout=timeout_seconds)
                except BaseException:
                    with suppress(ProcessLookupError):
                        os.killpg(process.pid, signal.SIGKILL)
                    raise
            if returncode != 0:
                raise ResourceParseError("MinerU PDF parse failed; check the local Basic models")
            if output.stat().st_size > max_output_bytes:
                raise ResourceLimitError("MinerU PDF result exceeds transfer limit")
            return _read_pages(json.loads(output.read_bytes()), page_count)
    except subprocess.TimeoutExpired as exc:
        raise ResourceParseError("MinerU PDF parse timed out") from exc
    except (OSError, UnicodeError, json.JSONDecodeError, RecursionError) as exc:
        raise ResourceParseError("MinerU could not produce readable PDF output") from exc


def _read_pages(result: object, page_count: int) -> tuple[str, ...]:
    if (
        not isinstance(result, dict)
        or result.get("schema") != "docvortex.middle"
        or result.get("schema_version") != "2.0"
        or result.get("is_full_document") is not True
        or not isinstance(result.get("pages"), list)
        or len(result["pages"]) != page_count
    ):
        raise ResourceParseError("MinerU returned invalid PDF output")
    texts = []
    for index, page in enumerate(result["pages"]):
        if (
            not isinstance(page, dict)
            or type(page.get("page_idx")) is not int
            or page["page_idx"] != index
        ):
            raise ResourceParseError("MinerU returned invalid PDF page data")
        # Middle JSON omits the blocks field for a blank page.
        blocks = page.get("blocks", [])
        if not isinstance(blocks, list):
            raise ResourceParseError("MinerU returned invalid PDF page blocks")
        blocks_text = (_block_text(block).strip() for block in blocks)
        texts.append("\n\n".join(text for text in blocks_text if text))
    return tuple(texts)


def _block_text(block: object) -> str:
    if not isinstance(block, dict) or not isinstance(block.get("type"), str):
        raise ResourceParseError("MinerU returned invalid PDF block data")
    kind, content = block["type"], block.get("content")
    if isinstance(content, list):
        separator = "\n" if kind in _BLOCK_CONTAINERS else ""
        return separator.join(_block_text(child) for child in content)
    if not isinstance(content, str):
        raise ResourceParseError("MinerU returned invalid PDF block content")
    if kind in {"image_body", "chart_body"}:
        return ""
    if kind == "table_body":
        table = BeautifulSoup(content, "html.parser")
        rows = [
            " | ".join(cell.get_text(" ", strip=True) for cell in row.find_all(("th", "td")))
            for row in table.find_all("tr")
        ]
        return "\n".join(rows) if rows else table.get_text(" ", strip=True)
    return content


if __name__ == "__main__":
    # Apply limits in a fresh interpreter, then replace it with the CLI in the same process group.
    output_limit = int(sys.argv[1])
    _, hard_limit = resource.getrlimit(resource.RLIMIT_FSIZE)
    if hard_limit != resource.RLIM_INFINITY:
        output_limit = min(output_limit, hard_limit)
    resource.setrlimit(resource.RLIMIT_FSIZE, (output_limit, output_limit))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    os.execv(sys.argv[2], sys.argv[2:])
