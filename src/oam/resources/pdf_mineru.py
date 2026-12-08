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
from typing import Any

from bs4 import BeautifulSoup

from oam.resources.pdf_markdown_format import literal_markdown, markdown_table
from oam.resources.types import PdfConversionUnavailable, ResourceLimitError, ResourceParseError

_BLOCK_CONTAINERS = {"list", "index", "table", "image", "chart", "code"}


def extract_mineru_pages(
    content: bytes, *, page_count: int, timeout_seconds: int, max_output_bytes: int
) -> tuple[str, ...]:
    result = _run_mineru(content, timeout_seconds, max_output_bytes)
    return tuple(
        "\n\n".join(filter(None, (_block_text(block).strip() for block in blocks)))
        for blocks in _read_page_blocks(result, page_count)
    )


def extract_mineru_markdown(content: bytes, *, timeout_seconds: int, max_output_bytes: int) -> str:
    result = _run_mineru(content, timeout_seconds, max_output_bytes)
    (blocks,) = _read_page_blocks(result, page_count=1)
    return "\n\n".join(filter(None, (_block_markdown(block).strip() for block in blocks)))


def require_mineru() -> str:
    executable = shutil.which("mineru-kit")
    if executable is None:
        raise PdfConversionUnavailable("MinerU requires mineru-kit on the worker PATH")
    return os.path.abspath(executable)


def _run_mineru(content: bytes, timeout_seconds: int, max_output_bytes: int) -> object:
    executable = require_mineru()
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
            return json.loads(output.read_bytes())
    except subprocess.TimeoutExpired as exc:
        raise ResourceParseError("MinerU PDF parse timed out") from exc
    except (OSError, UnicodeError, json.JSONDecodeError, RecursionError) as exc:
        raise ResourceParseError("MinerU could not produce readable PDF output") from exc


def _read_page_blocks(result: object, page_count: int) -> tuple[list[object], ...]:
    if (
        not isinstance(result, dict)
        or result.get("schema") != "docvortex.middle"
        or result.get("schema_version") != "2.0"
        or result.get("is_full_document") is not True
        or not isinstance(result.get("pages"), list)
        or len(result["pages"]) != page_count
    ):
        raise ResourceParseError("MinerU returned invalid PDF output")
    pages = []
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
        pages.append(blocks)
    return tuple(pages)


def _block_content(block: object) -> tuple[str, str | list[Any]]:
    if not isinstance(block, dict) or not isinstance(block.get("type"), str):
        raise ResourceParseError("MinerU returned invalid PDF block data")
    kind, content = block["type"], block.get("content")
    if not isinstance(content, (str, list)):
        raise ResourceParseError("MinerU returned invalid PDF block content")
    return kind, content


def _block_text(block: object) -> str:
    kind, content = _block_content(block)
    if isinstance(content, list):
        separator = "\n" if kind in _BLOCK_CONTAINERS else ""
        return separator.join(_block_text(child) for child in content)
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


def _table_markdown(content: str) -> str:
    document = BeautifulSoup(content, "html.parser")
    table = document.find("table")
    if table is None:
        raise ResourceParseError("MinerU returned invalid PDF table data")
    rows = [row for row in table.find_all("tr") if row.find_parent("table") is table]
    cells = [row.find_all(("th", "td"), recursive=False) for row in rows]
    values = [[cell.get_text(" ", strip=True) for cell in row] for row in cells]
    caption = table.find("caption")
    title = literal_markdown(caption.get_text(" ", strip=True)) if caption else ""
    if (
        len(cells) >= 2
        and len(cells[0]) >= 2
        and all(cell.name == "th" for cell in cells[0])
        and all(len(row) == len(cells[0]) for row in cells)
        and not any(
            cell.has_attr("rowspan") or cell.has_attr("colspan") for row in cells for cell in row
        )
    ):
        body = markdown_table(values[0], values[1:])
    else:
        body = "\n".join(
            "- " + " · ".join(literal_markdown(cell) for cell in row if cell)
            for row in values
            if any(row)
        )
    return "\n\n".join(filter(None, (title, body)))


def _block_markdown(block: object) -> str:
    kind, content = _block_content(block)
    if kind in {"image_body", "chart_body"}:
        return ""
    if kind == "table_body" and isinstance(content, str):
        return _table_markdown(content)
    if isinstance(content, list):
        if kind in {"table", "image", "chart"}:
            return "\n\n".join(filter(None, map(_block_markdown, content)))
        if kind in {"list", "index"}:
            return "\n".join(f"- {body}" for child in content if (body := _block_markdown(child)))
    text = literal_markdown(_inline_text(content))
    return f"## {text}" if kind == "title" and text else text


def _inline_text(content: str | list[object]) -> str:
    return (
        content
        if isinstance(content, str)
        else "".join(_inline_text(_block_content(child)[1]) for child in content)
    )


if __name__ == "__main__":
    # Apply limits in a fresh interpreter, then replace it with the CLI in the same process group.
    output_limit = int(sys.argv[1])
    _, hard_limit = resource.getrlimit(resource.RLIMIT_FSIZE)
    if hard_limit != resource.RLIM_INFINITY:
        output_limit = min(output_limit, hard_limit)
    resource.setrlimit(resource.RLIMIT_FSIZE, (output_limit, output_limit))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    os.execv(sys.argv[2], sys.argv[2:])
