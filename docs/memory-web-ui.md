# Memory Web UI

[Documentation](README.md) · [简体中文](zh/memory-web-ui.md)

## Overview

Memory Inspector is the memory web UI bundled with the OAM API. Start the API, then open `http://127.0.0.1:17333/ui/` in a browser. A user connection opens personal memory. An optional operator connection manages deployment-wide retrieval defaults.

## 1. Start the API

Run these commands from the repository root after preparing PostgreSQL with pgvector and separate migration and API database credentials. Set `OAM_MIGRATION_DSN` and `OAM_API_DSN` to real connection strings in your environment or in `./.env`; the CLI loads `./.env` without replacing inherited variables. The values in `.env.example` are placeholders. [Operations](operations.md) explains database credentials and authentication bootstrap.

```bash
uv sync --locked
uv run oam migrate --config configs/oam.yaml
uv run oam api --config configs/oam.yaml --host 127.0.0.1
```

Keep the API command running and open `http://127.0.0.1:17333/ui/`. For a new local `dev` database, leave both `OAM_ROOT_API_KEY` and `OAM_BOOTSTRAP_OUTPUT` unset, including in `./.env`, before migration. An existing keyed database remains keyed; removing a shell variable does not switch its authentication mode. If port 17333 is occupied, choose another `--port` and use that port in the browser URL.

## 2. Connect to your memory

The form asks for the tenant, user ID and optional API credential. Use the values for the same personal memory collection:

| Authentication mode | Tenant and user ID | API credential |
|---|---|---|
| Local `dev` | An active tenant, normally `default`, and the user ID you want to inspect | Leave blank. This loopback-only mode has no privacy boundary. |
| `api_key` | The tenant and user ID bound to your user key | Enter the **user key**. A root administrator key cannot open personal memory. |
| Local `trusted` | The active tenant and asserted user ID | Leave blank; the UI sends the entered identity as local assertion headers. |
| Nonlocal `trusted` | The identity supplied by the authenticated gateway | Open the UI through that gateway; it must replace identity headers and supply the required root-key proof. Do not expose the root key in the browser. |

In `api_key` mode, a tenant administrator creates a user with `POST /v1/users` and receives that user's first key once. Ask the operator for the user key if you do not have it. Use **Show API credential** to check the entered key before pressing **Connect**. Submitting clears and masks the field. A successful connection loads the user's current Memories and Resources, and keeps the key in page memory until sign-out or reload. [HTTP API administration](api.md#2-administration)

## 3. Use the views

The compact header contains the OAM logo, current collection, language selector and GitHub repository link. Use the labeled sidebar to choose a view; on narrow screens it becomes horizontal navigation. Use **Language** to select English, Español, Français, Deutsch, Português, 日本語, 한국어, 简体中文 or 繁體中文. The page initially follows the browser's first supported language and remembers an explicit choice. Switching updates labels, accessible names, status messages and date/time displays without clearing the current connection, selected memory, form entries or retrieved results. Memories, original messages and retrieved content retain their stored language.

**Memories** lists current facts and Insights newest by added time, shows each Insight subtype in the list and details, and lets the user inspect supporting source messages. **User Profile** shows one read-only document: default Markdown displays Main content with headings and bold text rendered safely, while all numbered References, source dates and identifiers stay inside the collapsed Reference details panel; parseable custom JSON is pretty-printed, and other formats display safely as text. The page shows the last recorded User Profile refresh time and keeps detailed source identifiers in a collapsed Reference details panel. An optional custom instruction sets the User Profile topic and format and is shown with its stored revision; **Use default instructions** restores the default. **Create/Refresh User Profile** reuses unchanged content or returns an operation that prepares unfinished memory inputs, retries recoverable failed inputs once, and runs pending Insights before building the document. No separate recovery button is needed. Exhausted retries or unresolved external outcomes require operator attention. Failed Insight or initial processing inputs and eligible items beyond the User Profile input limit remain visible as actionable counts, while routine machine freshness labels stay out of the primary view. **Resources** manages document originals and passages through `/resources`, including create, revise, inspect and delete actions. Deleting a source excludes all its versions and dependent output immediately; a separate cleanup operation reports later removal from active storage.

Memories, Insights and Resources automatically select and open the first available item when entered. Refreshing or loading more keeps the current selection while it remains in the list; an empty collection shows an explicit empty state. **Entities** opens as a list, with **Relationships** available for exploring connections.

**OAM Configs** shows the server's current default recall mode and rendered-context token budget for each mode. **Retrieve** starts with **Use server default**. Users can select Fast, Normal or Deep for a particular request. Results show the mode the server used.

**Reflect** generates a response from the connected user's currently eligible memories and Profile Data. Enter a question or describe the perspective you want, then choose **Reflect**. Reflect can answer while other inputs are still being indexed. The result shows supporting references and counts of memories selected, left unexamined, or omitted by the budget. The result is transient, and signing out clears the draft and result. Reflect requires eligible evidence and configured model roles. [Custom Profile generation API](profiles.md)

Every Insight has a concise title naming its enduring subject, shown in the list and detail heading with the subtype beneath the list title. Titles normally stay stable as the body gains new events or status; synthesis can revise a title when evidence changes or clarifies the subject. The complete Insight text, canonical ID, revision and supporting sources remain in the details. Existing records receive a title from their saved subject label or a bounded content preview. Browsing does not generate or rewrite content.

Open **User Profile** to see the saved Profiles by name. Select a name to read its content and manage its refresh settings. Use **Add Profile** to enter a name in any language and optional custom instructions. OAM assigns the ID when it saves the Profile. If the name is already in use, enter another name in the same form. Select the saved Profile and click **Create profile** to generate its first version. **Automatic refresh settings** selects either **Selected Profile** or **All user Profiles**: **Load settings** shows effective `policy`, explicit `overrides` and status, and **Apply settings** submits a partial JSON override then reloads the result. Omitted fields stay unchanged; `null` restores inheritance, `false` and `0` are explicit, and an empty cron string disables the inherited schedule. Packaged defaults are incremental refresh after indexing/Insights settle with a minimum 24-hour interval; user and Profile settings inherit them. Set `refresh_after_consolidation` to `false` at the desired scope to disable that inherited trigger. Switching Profile discards stale reads and clears the previous instruction before loading; sign-out clears Profile selections and draft policy content. The header shows the selected Profile's publication time after it loads.

Select a Memory Unit or Insight to inspect its canonical typed ID, revision, content, provenance and dependent Insights before using **Remove Memory Unit** or **Remove Insight**. The action submits only that selected ID, preserves the source and refreshes the list after exclusion. The receipt exposes cleanup separately from linked consolidation; use operation status to follow maintenance. Removing a learned record withholds affected stored Profile content until a supported refresh publishes.

A new collection can show empty views. The API can serve the UI without a worker. Indexing interactions and Resources, or completing a changed User Profile refresh, requires `uv run oam worker --config configs/oam.yaml` in another terminal, its queue/content DSNs, and the configured model roles. Packaged model bindings read endpoints and credentials from the environment, so model-backed indexing and refresh need operator configuration; see [Operations](operations.md#1-configuration).

The site header shows the connected scope and the active collection's latest recorded update in the browser's local time; hover over the time for the full date and time. Memories and Retrieve use the newest currently eligible memory publication, Insights uses the newest eligible Insight publication, User Profile uses its recorded publication time, and Resources uses the latest receipt time among current active Resource revisions. These collection times cover all pages, remain unchanged by search results, and are hidden when no timestamp is available. They describe current content rather than a history of deletions or indexing completion. Profile Data is managed through the upload, revise, download and delete APIs rather than a separate Inspector view; see [Profile Data](api.md#profile-data-and-refresh). The User Profile view shows a compact freshness status. Older field-based revisions display their existing content when all references remain eligible, without regeneration. An older revision without a publication timestamp says **Profile update time not recorded**. If no readable document exists, use **Create/Refresh User Profile** to build one from current sources. If the document exceeds the preview token budget, increase or clear that budget to view it. A processing cutoff is not shown because the current User Profile contract does not record one.

## 4. Manage retrieval defaults

Apply the database migrations and upgrade all API replicas. To let an existing administrator edit deployment settings, set `auth.memory_settings_administrator` on each replica to a mapping containing that administrator credential's `tenant_id` and `credential_id`. Open the Inspector over HTTPS or loopback, choose **Administrator sign-in**, and enter the matching API key. For independent operator access, generate a dedicated key with `openssl rand -hex 32` and provide it as `OAM_OPERATOR_API_KEY` to each replica. The entry is labeled **Operator sign-in** when only that path is configured. For a trusted gateway that replaces `Authorization`, use a restricted route that forwards the bearer or connect through loopback.

Choose **Configuration** to change the default recall mode, the Fast, Normal and Deep context token budgets, or the indexing chunk limits and generation budget. Recall edits apply to new recall requests. Indexing edits apply to source versions accepted after the save. Previously queued jobs and retries keep their original settings, and completed indexes remain searchable. Reset a field to inherit its YAML value. If another operator saved first, reload the current settings before editing. [Operator API](api.md#deployment-memory-settings)

Choose **Monitoring** for readiness, model capacity, and queue activity. **Model usage** shows recorded generation and embedding token totals for recent operations. The admin view uses deployment-wide status and usage summaries.

In the current development version, **Configuration → Conversation batching** lets administrators enable server batching and set the turn count, idle time in minutes, and estimated token threshold. Server batching is off by default. New batches use saved thresholds. Disabling stops new turn admission while the worker finishes previously accepted work. DSH and OpenClaw use server settings when configured for server mode. [Operator API](api.md#deployment-memory-settings)

## 5. If the page or connection fails

If `/ui/` does not open, confirm the API process is still running on the chosen host and port; `GET /health/live` checks the process. If **Connect** fails, check the tenant/user pair, user-key type and permissions, and the API database connection. The UI loads Memories and Resources during connection, so a working HTML page alone does not prove that personal data access works. For accepted work that is still pending or missing from a view, inspect its operation status and confirm a worker is running. `GET /health/ready` returns `200` when its bounded database/schema, model-configuration, capacity and applicable worker checks pass, otherwise `503` with a reason. It makes no model calls; use an authorized data operation to check the capability you need.
