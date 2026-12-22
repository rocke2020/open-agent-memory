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

One wrapper process serves one OAM user. MCP 0.3.3 supports both default keyless standalone deployments and deployments that require an API key.

## Installation

### npm installation

Configure the environment variables below, then start the MCP server. This example pairs MCP 0.3.3 with OAM 0.3.6.

```bash
npx -y @rocke-dong/oam-mcp@0.3.3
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
| `OAM_USER_API_KEY` | When the server requires authentication | Use the personal key issued for `OAM_USER_ID`, including on keyed standalone OAM. The wrapper sends `Authorization: Bearer <key>`. Keep the root key out of the wrapper. |

`OAM_BASE_URL` must use HTTP or HTTPS, must not contain credentials, and must not include a query or fragment. The wrapper rejects an empty user ID or an explicitly empty key before connecting. Use HTTPS for any non-loopback deployment; a bearer key sent over plaintext HTTP is visible to the network.

The MCP client may store these environment values in its own configuration. Protect that file and never commit a real key. The wrapper itself does not write configuration or cache memory content.

## Client Configuration

Run this command to configure Claude Code with a keyless standalone deployment.

```bash
claude mcp add oam \
  -e OAM_BASE_URL=http://127.0.0.1:17333 \
  -e OAM_USER_ID=dsh-personal \
  -- npx -y @rocke-dong/oam-mcp@0.3.3
```

For Cursor, edit `~/.cursor/mcp.json`.

```json
{
  "mcpServers": {
    "oam": {
      "command": "npx",
      "args": ["-y", "@rocke-dong/oam-mcp@0.3.3"],
      "env": {
        "OAM_BASE_URL": "http://127.0.0.1:17333",
        "OAM_USER_ID": "dsh-personal"
      }
    }
  }
}
```

For authenticated deployments, also set `OAM_USER_API_KEY` in the client's environment. Other MCP clients use the same stdio command, arguments, and environment variables.

## Tools

`memory_recall` sends `fast` when `recall_level` is omitted, independently of the OAM service's default for direct HTTP callers. OAM 0.3.6 defaults to 8,000 tokens for Fast, 12,000 for Normal and 16,000 for Deep. The published MCP 0.3.3 tool description lists earlier limits. The OAM server sets the actual limits.

| Tool | OAM call | Input | Returns |
|---|---|---|---|
| `memory_recall` | `POST /v1/recall` | `query`; optional `recall_level` (`fast` by default, `normal`, or `deep`), `include_chunks` (default true), `detail` (`context` by default or `full`) | Rendered `context` with citations and `trace_id`; `full` adds typed `items` and diagnostics |
| `memory_add` | `POST /v1/retain` | `content`; optional timezone-aware `event_time`, `learning_eligible` (default true), `idempotency_key` | Durable operation ID and source ID |
| `memory_add_document` | `POST /v1/users/{user_id}/resources` | Optional `title`, optional existing-resource `document_id` (required for `append`), `update_mode` (defaults to `replace`), either `text` alone or `url` with `media_type`, and optional `idempotency_key` | Source receipt and operation state |
| `memory_operation` | `GET /v1/users/{user_id}/operations/{operation_id}` | `operation_id` | Readiness, stage state, and safe failure details |
| `memory_profile` | `GET /v1/users/{user_id}/profile` | None | Stored Profile content, references, and freshness; never generates |
| `memory_remove` | `DELETE /v1/users/{user_id}/memories/{id}` or `/insights/{id}` | `memory_id`, `memory_type` (`basic` or `insight`) | Removal operation receipt |

With OAM 0.3.6, omit `document_id` to create a Resource and use the returned source ID as `document_id` for later updates. For older OAM servers that require a caller-assigned ID on creation, use the MCP client documented for that server release.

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

[MIT License](LICENSE). See [third-party notices](THIRD_PARTY.md).
