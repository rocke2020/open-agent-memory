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

The optional local [pre-push hook](tools/hooks/pre-push) runs these rules against the outgoing commit when docs change on remote `main`. It needs Python and Git and works without `.env` or model credentials. If a hook already exists, add the documentation check to it.

```bash
install -m 0755 tools/hooks/pre-push "$(git rev-parse --git-path hooks)/pre-push"
```

When the hook reports a mismatch, compare the affected translations with the English source, commit the correction, and retry the push.

## Change Boundaries

- Public request/response behavior changes update OpenAPI contracts, conformance fixtures, and `docs/api.md` together.
- Packaged defaults have one owner in `configs/defaults.yaml` and tests proving precedence and fresh-process behavior.
- Schema changes use versioned migrations and preserve non-bypass RLS.
- Cross-cutting worker/retry/publication changes update `docs/architecture.md` and failure tests.
- Generated memories and Profiles are not directly editable; exact typed memory/Insight removal and source/Resource lifecycle use their public API contracts.
- Product version bumps require versioned release notes and a completed review of every documentation file; follow [the release documentation gate](docs/releasing.md#1-review-release-notes-and-documentation).
