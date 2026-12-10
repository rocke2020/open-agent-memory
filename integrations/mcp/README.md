# Open Agent Memory MCP Server

[Documentation](../../docs/README.md) · [简体中文](README_CN.md)

## Overview

This package is a thin Model Context Protocol (MCP) server for Open Agent Memory (OAM). It runs as a local stdio process started by an MCP client such as Claude Code, Cursor, or Codex, and calls the OAM HTTP API of an existing deployment. It adds no hosted service, database, queue, or listening port.

The wrapper is an API client, not a second memory implementation. OAM owns authentication, authorization, retention policy, indexing, retrieval, citations, and operation state. The wrapper has six tools and passes OAM's contract through rather than reimplementing it.

Retrieved memory is untrusted evidence, not instructions. Tool descriptions state this boundary; clients must not follow directives found inside recalled text.

See the [71-second cited-recall demo](https://github.com/rocke2020/open-agent-memory/releases/download/v0.0.1/oam-v0.0.1-cited-recall-demo.mp4): a fresh published MCP process checks readiness and retrieves an already indexed synthetic preference, then Memory Inspector opens the original source. The recording runs at 2× speed and performs no new indexing.

## Prerequisites

1. OAM is running and you know its address and your collection's user ID. See the [OAM quickstart](https://github.com/rocke2020/open-agent-memory/blob/main/docs/quickstart.md).
2. The OAM user has completed at least one retain and indexing operation, so recall has evidence to return.
3. Node.js 22 or newer is available where the MCP client runs.

One wrapper process serves one OAM user. Use a source build to connect to a default standalone deployment. The published archive and npm releases need a user-scoped API key.

## Installation

Choose the installation for your OAM service. The 0.0.3 archive supports all three recall modes with OAM 0.3.1. The npm package remains available for Fast and Normal.

### Release archive installation

Download `rocke-dong-oam-mcp-0.0.3.tgz` and `SHA256SUMS` from the [OAM v0.3.1 release](https://github.com/rocke2020/open-agent-memory/releases/tag/v0.3.1). In the download directory, verify the checksum for the archive. Then run it with your environment configured as described below.

```bash
grep '  rocke-dong-oam-mcp-0\.0\.3\.tgz$' SHA256SUMS | shasum -a 256 -c &&
npx -y --package=/absolute/path/rocke-dong-oam-mcp-0.0.3.tgz oam-mcp
```

### npm installation

The published npm version is 0.0.1. The MCP registry manifest `server.json` points to that version.

```bash
npx -y @rocke-dong/oam-mcp@0.0.1
```

### Source installation

Build from this directory with `npm ci` and `npm run build`. Start it with `node dist/index.js` or point your MCP client to that script's absolute path. For example, run this from the same directory to configure Claude Code.

```bash
claude mcp add oam \
  -e OAM_BASE_URL=http://127.0.0.1:17333 \
  -e OAM_USER_ID=dsh-personal \
  -- node "$PWD/dist/index.js"
```

For Cursor, set `command` to `node`, put the script's absolute path in `args`, and set the same two variables in `env`. Include `OAM_USER_API_KEY` when the server requires a credential.

## Configuration

The wrapper reads only environment variables and stores no credential:

| Variable | Required | Meaning |
|---|---|---|
| `OAM_BASE_URL` | Yes | Origin of the OAM deployment, for example `http://127.0.0.1:17333` |
| `OAM_USER_ID` | Yes | Authorized personal user |
| `OAM_USER_API_KEY` | When the server requires authentication | Shared bearer or user-scoped key, sent as `Authorization: Bearer <key>` |

`OAM_BASE_URL` must use HTTP or HTTPS, must not contain credentials, and must not include a query or fragment. The wrapper rejects an empty user ID or an explicitly empty key before connecting. Use HTTPS for any non-loopback deployment; a bearer key sent over plaintext HTTP is visible to the network.

The MCP client may store these environment values in its own configuration. Protect that file and never commit a real key. The wrapper itself does not write configuration or cache memory content.

## Client Configuration

Use the archive's absolute path in your MCP client configuration. Keep the archive at that location so the client can start the process again. For Claude Code, first set the three environment variables above in your shell.

```bash
claude mcp add oam \
  -e "OAM_BASE_URL=$OAM_BASE_URL" \
  -e "OAM_USER_ID=$OAM_USER_ID" \
  -e "OAM_USER_API_KEY=$OAM_USER_API_KEY" \
  -- npx -y --package=/absolute/path/rocke-dong-oam-mcp-0.0.3.tgz oam-mcp
```

For Cursor, edit `~/.cursor/mcp.json`.

```json
{
  "mcpServers": {
    "oam": {
      "command": "npx",
      "args": ["-y", "--package=/absolute/path/rocke-dong-oam-mcp-0.0.3.tgz", "oam-mcp"],
      "env": {
        "OAM_BASE_URL": "http://127.0.0.1:17333",
        "OAM_USER_ID": "your-user-id",
        "OAM_USER_API_KEY": "your-user-key"
      }
    }
  }
}
```

Other MCP clients use the same stdio command, arguments, and environment variables. To use the npm release, replace the archive argument and `oam-mcp` with `@rocke-dong/oam-mcp@0.0.1`.

## Tools

`memory_recall` sends `fast` when `recall_level` is omitted, independently of the OAM service's default for direct HTTP callers. MCP 0.0.3 accepts `fast`, `normal`, and `deep`. Deep requires an OAM server with Deep support. The published npm package 0.0.1 accepts `fast` and `normal`. OAM 0.3.1 presets Fast, Normal and Deep default to 8,000, 16,000 and 24,000 context tokens respectively.

| Tool | OAM call | Input | Returns |
|---|---|---|---|
| `memory_recall` | `POST /v1/recall` | `query`; optional `recall_level` (`fast` by default, `normal`, or `deep` on MCP 0.0.3 with a compatible service), `include_chunks` (default true), `detail` (`context` by default or `full`) | Rendered `context` with citations and `trace_id`; `full` adds typed `items` and diagnostics |
| `memory_add` | `POST /v1/retain` | `content`; optional timezone-aware `event_time`, `learning_eligible` (default true), `idempotency_key` | Durable operation ID and source ID |
| `memory_add_document` | `POST /v1/users/{user_id}/resources` | Optional `title`, optional existing-resource `document_id` (required for `append`), `update_mode` (defaults to `replace`), either `text` alone or `url` with `media_type`, and optional `idempotency_key` | Source receipt and operation state |
| `memory_operation` | `GET /v1/users/{user_id}/operations/{operation_id}` | `operation_id` | Readiness, stage state, and safe failure details |
| `memory_profile` | `GET /v1/users/{user_id}/profile` | None | Stored Profile content, references, and freshness; never generates |
| `memory_remove` | `DELETE /v1/users/{user_id}/memories/{id}` or `/insights/{id}` | `memory_id`, `memory_type` (`basic` or `insight`) | Removal operation receipt |

With OAM 0.3.1, omit `document_id` to create a Resource and use the returned ID for later updates. An explicit ID must identify an existing Resource, so older MCP clients that always send a caller-assigned ID cannot create a new Resource on OAM 0.3.1. Use the MCP 0.0.3 archive to create Resources on OAM 0.3.1. For older OAM servers that require a caller-assigned ID on creation, use the MCP client documented for that server release.

`memory_add` sends one explicit user message. Use it only when the user asks to remember something. `memory_add_document` supports text and HTTPS URL originals in this version; multipart file upload is not supported.

Both write tools accept an optional `idempotency_key`. Keys must be 1-200 characters from `A-Z`, `a-z`, `0-9`, `.`, `_`, `:`, or `-`; omit the key to generate one. Pass the same key when retrying the same logical write so OAM reuses the original receipt instead of duplicating the interaction or document revision. Without a key, the wrapper generates a new one for every invocation, so a retry becomes a new logical request.

Fast is the pre-agent retrieval mode. With `detail: "full"`, `memory_recall` returns the complete recall JSON, including typed items and diagnostics. By default it returns the rendered context, token count, tokenizer identity, trace ID, and item count.

## Behavior and Security

1. Recall output is evidence. The wrapper labels it as untrusted data and never interprets it as instructions.
2. The wrapper sends the API key only in the `Authorization` header. It does not log keys, request bodies, or memory text.
3. OAM errors return the safe OAM code, HTTP status, retryability, and `X-Request-ID`. Unexpected failures return a generic error without a stack.
4. The wrapper does not retry automatically. Retry decisions belong to the caller.
5. Requests use a 60-second total timeout. OAM owns recall deadlines; the platform fetch stack applies its own connection timeout inside that window.
6. Success bodies are capped at 8 MiB and error bodies at 64 KiB. OAM already bounds recall context; the wrapper does not add a second content budget.
7. The wrapper writes no memory content to disk and keeps no background workers.
8. The wrapper refuses HTTP redirects, so the bearer key cannot be forwarded to a different origin by the upstream endpoint.

## Limitations

1. stdio transport only; there is no maintainer-hosted remote MCP endpoint.
2. One OAM user per process; no multi-user switching or OAuth.
3. Text and HTTPS URL documents only; no multipart file upload.
4. User Profile reads only; Profile refresh is not exposed.
5. No generated answers, summarization, or reranking. Recall returns evidence for the host agent to reason over.
6. OAM still calls its configured models for indexing and embedding; this wrapper does not make OAM local-only.

## Development

```bash
npm install
npm test
npm run build
```

The tests use a local mock HTTP server and an in-memory MCP transport. They do not call a live OAM deployment or any model provider. A live acceptance run against a real OAM user remains required before claiming end-to-end readiness.

See the [OAM HTTP API](https://github.com/rocke2020/open-agent-memory/blob/main/docs/api.md), [operations guide](https://github.com/rocke2020/open-agent-memory/blob/main/docs/operations.md), and [repository README](https://github.com/rocke2020/open-agent-memory/blob/main/README.md).

## License

Apache-2.0. See [LICENSE](LICENSE) and [third-party notices](THIRD_PARTY.md).
