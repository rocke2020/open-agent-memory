# Open Agent Memory documentation

English (default) · [简体中文](zh/README.md)

## Overview

Open Agent Memory (OAM) stores your conversations and documents, learns supported memories, and retrieves cited context for your agent. Start with a working memory example, then use the guides for your own application or deployment. The local Quick Start pulls the official standalone image and falls back to building it from the checkout. Use the API and configuration references to choose your recall mode and evidence limits.

## 1. Get started

- [Store and recall your first memory](start-here.md) walks through installation, selecting a user collection, cited recall, source inspection and a fresh agent session.
- [Authentication modes](authentication.md) explains which key your agent needs, who can open each collection and how to check access.
- [Retain and recall over HTTP](quickstart.md) gives you a copyable example for a running service and a user ID. Supply a key if the service requires authentication.
- [Memory Inspector](memory-web-ui.md) shows how to connect, browse memories and sources, manage documents and create and refresh named Profiles.

## 2. Connect an agent or application

- [Integration examples](../examples/README.md) show how to connect a custom agent, DSH or OpenClaw.
- [MCP for Claude Code, Cursor and compatible clients](../integrations/mcp/README.md)
- [OpenClaw plugin](../integrations/openclaw/README.md)
- [DeepSeek Harness plugin](../integrations/dsh/README.md)
- [Conversation batch indexing](conversation-batch-indexing.md) covers client and server setup, indexing timing, and delivery recovery.
- [HTTP API reference](api.md) covers retain, recall, Profiles, Resources and administration.

## 3. Understand memory and recall

- [Indexing and retrieval](indexing-retrieval.md) explains original evidence, learned memory, Insights and the recall pipeline.
- [Embedding format tips](embedding-format-tips.md) shows how to use model-specific query and passage formats.
- [Personal and custom Profiles](profiles.md) explains stored Profiles, automatic refresh and transient generation.
- [Decision model](decision-model.md) describes the optional client, proposed consumers and measured comparisons.
- [Evaluation results](benchmarks.md) explains the measured accuracy and context usage, with pinned results and reproduction details.

## 4. Deploy and operate

- [Docker Compose](../deploy/docker/README.md) covers installing, configuring and running one instance or local replicas.
- [Native Kubernetes YAML](../deploy/k8s/deploy.md) runs migrations on API startup.
- [Helm](../deploy/helm/README.md) runs migrations in a separate Job and supports single-node and multi-node deployments.
- [Operations](operations.md) covers model providers, credentials, database roles, migrations and failure handling.
- [Recall configuration](../configs/README.md) covers the default mode, per-mode presets, shared search settings and request overrides.

## 5. Develop and release

- [Architecture](architecture.md) and [runtime prompts](prompts.md) describe implementation details.
- [Acceptance](acceptance.md), [foundation evidence](foundation-evidence.md) and [candidate evidence](release-evidence.md) describe verification criteria, historical checks and measured limits.
- [Contributing](../CONTRIBUTING.md), [release procedure](releasing.md) and [version history](releases/README.md) cover development and publication.
