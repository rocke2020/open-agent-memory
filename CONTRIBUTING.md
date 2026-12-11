# Contributing to Open Agent Memory

## Overview

Changes should improve one observable product path without weakening evidence, authorization, source lineage, or release claims. Start from a failing behavior test, implement the minimum, and keep public contracts and documentation synchronized.

## Development

```bash
uv sync --locked
uv run pytest -q
uv run ruff check .
uv run ruff format --check .
```

Use isolated synthetic fixtures. Do not read private `.env`, call paid providers, write/delete real service data, or run destructive container cleanup in default tests.

Run the Inspector browser tests with Playwright’s headless Chromium. Each test uses a temporary browser profile. Install the matching browser once, then run the suite.

```bash
uv run --with playwright playwright install --only-shell chromium
uv run --with playwright pytest -q tests/browser
```

## Documentation consistency

Run `python tools/check_docs.py` from the repository root. The checker scans regular Git-tracked Markdown, MDX, reStructuredText and AsciiDoc files. It matches `_CN` and `_JA` files and files under `docs/zh/` and `docs/ja/` to their English counterparts. Existing translations must have equal physical line counts and matching Markdown structure. English-only documents can be checked before translations exist.

The local [pre-commit hook](tools/hooks/pre-commit) checks the staged snapshot when a commit changes documentation. It needs Python and Git. Install both files once per clone to share the check across its linked worktrees. If you already have a pre-commit hook, add the documentation command to it.

```bash
hooks=$(git rev-parse --path-format=absolute --git-path hooks)
install -d "$hooks"
install -m 0644 tools/check_docs.py "$hooks/oam-check-docs.py"
install -m 0755 tools/hooks/pre-commit "$hooks/pre-commit"
```

After installing the pre-commit hook, remove the documentation check from any previous pre-push hook. When the new hook reports a mismatch, compare the affected translations with the English source, stage the correction, and retry the commit.

## Change Boundaries

- Public request/response behavior changes update OpenAPI contracts, conformance fixtures, and `docs/api.md` together.
- Packaged defaults have one owner in `configs/defaults.yaml` and tests proving precedence and fresh-process behavior.
- Schema changes use versioned migrations and preserve non-bypass RLS.
- Cross-cutting worker/retry/publication changes update `docs/architecture.md` and failure tests.
- Generated memories and Profiles are not directly editable; exact typed memory/Insight removal and source/Resource lifecycle use their public API contracts.
- Product version bumps require versioned release notes and a completed review of every documentation file; follow [the release documentation gate](docs/releasing.md#1-review-release-notes-and-documentation).
