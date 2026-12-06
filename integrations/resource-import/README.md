# Owner-side cloud Resource import

This client fetches a snapshot with the submitting owner's cloud identity, saves the original and provenance locally, then submits a multipart file to OAM. Cloud credentials never enter OAM. Requires Python 3.12 and `httpx` (included in the OAM development environment). DingTalk additionally requires the official [DingTalk Workspace CLI](https://github.com/DingTalk-Real-AI/dingtalk-workspace-cli), authenticated locally as the owner.

1. Set `OAM_API_KEY` locally for the explicit OAM target. For Feishu/Lark, also set `CLOUD_USER_ACCESS_TOKEN` to the owner's authorized OAuth user access token; the client does not mint application or tenant credentials.
2. Run the command below with an unused private snapshot directory. DingTalk uses `--provider dingtalk` and its authorized document URL. Lark uses `--provider lark`.
3. For a single file, omit `--document-id` to create a resource. To update it later, pass the returned `source_id` as `--document-id`. Follow the returned OAM operation receipt to completion before treating the Resource as searchable. An accepted submission is not indexing success.
4. Retry OAM submission with `--resume` and the same snapshot directory, target, owner, document and idempotency key. The client reuses the exact original, fetched timestamp and submission identity without another cloud fetch.

```sh
uv run python integrations/resource-import/cloud_import.py \
  --provider feishu --source-url https://tenant.feishu.cn/wiki/NODE \
  --snapshot-dir /private/path/new-snapshot \
  --target http://127.0.0.1:8000 --user-id owner \
  --idempotency-key stable-import-key
```

```sh
uv run python integrations/resource-import/cloud_import.py \
  --resume --snapshot-dir /private/path/new-snapshot \
  --target http://127.0.0.1:8000 --user-id owner \
  --idempotency-key stable-import-key
```

DingTalk uses `dws doc +export --node URL --export-format markdown --output ./snapshot.md --format json` in an isolated directory and requires `ok=true`, `complete=true`, `status=success` plus a nonempty downloaded file. On December 6, 2026, the authorized local connector sample observed this response shape with `data.jobId`, `data.localPath` and `data.sizeBytes`. The client does not log document titles, body text or connector payloads.

Feishu and Lark support direct Docx, Sheets, Base/Bitable and selected Drive files, including Wiki nodes resolving to those types. Native Docx reads paginated blocks and writes retained Markdown with headings and `[block:ID]` markers. Sheets snapshots include sheet IDs and A1 cell coordinates with displayed values. Base snapshots include table IDs, record IDs and fields. These native coordinates remain visible in the cited retained snapshot. Images and unsupported nontext Docx blocks are omitted; this is not a complete native-format export. Use an owner export when full document formatting or figures matter. Drive downloads require `--filename` with the original suffix; DingTalk `--filename` selects `dws drive +download` instead of online Doc export. DingTalk selected file response shape still needs live validation; unsuccessful business outcomes fail explicitly.

The official contracts are [Wiki resolution](https://open.feishu.cn/document/server-docs/docs/wiki-v2/wiki-overview), [Docx blocks](https://open.feishu.cn/document/ukTMukTMukTM/uUDN04SN0QjL1QDN/docs), [Sheets metadata](https://open.feishu.cn/document/server-docs/docs/sheets-v3/spreadsheet-sheet/query), [Sheets range values](https://open.feishu.cn/document/server-docs/docs/sheets-v3/data-operation/reading-a-single-range), [Base tables and records](https://open.larkoffice.com/document/server-docs/docs/bitable-v1/bitable-overview) and [selected Drive file download](https://open.larkenterprise.com/document/uAjLw4CM/ukTMukTMukTM/reference/drive-v1/file/download). Live Feishu/Lark acquisition remains unverified; connector/network tests cover contract decoding and business denial despite HTTP 200.

For an already authorized browser or official-client export, use the same staged submission with no cloud token:

```sh
uv run python integrations/resource-import/cloud_import.py \
  --provider feishu --source-url https://tenant.feishu.cn/sheets/OBJECT \
  --exported-file /private/path/export.xlsx --object-id OBJECT \
  --fetched-at 2026-12-06T08:00:00+08:00 \
  --media-type application/vnd.openxmlformats-officedocument.spreadsheetml.sheet \
  --snapshot-dir /private/path/new-snapshot \
  --target http://127.0.0.1:8000 --user-id owner \
  --idempotency-key stable-sheet-key
```

This exported-file path accepts supported original formats from Docx, Sheets, Bitable, Mindnote, Slides, Drive and DingTalk, preserving the exact bytes and owner-supplied provenance. It also permits individual files downloaded from a selected folder. Explicit Drive folders and opt-in Wiki descendants use the bounded collection flow below. Native Mindnote/Slides acquisition requires an authorized owner export.

Saved directories contain private document bytes and must remain outside tracked repositories. They retain no provider or OAM credentials. A snapshot's SHA-256 is checked on resume; the server assigns accepted-original digest identity. Target mismatch on resume is rejected. HTTP is allowed only for loopback OAM targets; cloud and remote OAM requests use HTTPS and do not follow redirects.

Explicit Drive folder URLs enumerate child originals using the owner's token. Wiki descendants require `--include-descendants`; a lone Wiki URL retains single-object behavior. `--max-nodes` defaults to 100 (maximum 1,000) and `--max-depth` defaults to 3 (maximum 10). The client stages a cloud collection ZIP with stable provider object IDs and pending, denied, unsupported or limited child outcomes, then submits it to `POST /v1/users/{user_id}/resource-collections/{document_id}/imports` with the same idempotency key. Follow the parent receipt and member outcomes; parent acceptance alone does not establish child indexing success.

```sh
uv run python integrations/resource-import/cloud_import.py \
  --provider feishu --source-url https://tenant.feishu.cn/wiki/ROOT \
  --include-descendants --max-nodes 100 --max-depth 3 \
  --snapshot-dir /private/path/wiki-snapshot \
  --target http://127.0.0.1:8000 --user-id owner \
  --document-id wiki-collection --idempotency-key stable-wiki-key
```

Acquisition shares a 16 MiB decoded response/artifact limit, 100,000 native-item limit, 1,000 request limit and 300-second deadline across enumeration and all children. JSON and binary responses are read incrementally; requests inherit the remaining deadline. Budget exhaustion aborts the package without submitting truncated content. Files and snapshot metadata publish through atomic local replacement. Node/depth bounds are reported as limited outcomes. Provider messages and credentials never enter the child error report.

Legacy Feishu Docs use the documented export task to DOCX: completion requires `data.result.job_status=0`, then the downloaded bytes must match `file_size`. The supported public export-task types do not establish a Slides export API, so Slides uses the owner's authorized desktop/web export. The [official Docx Open Platform capability table](https://open.feishu.cn/document/ukTMukTMukTM/uUDN04SN0QjL1QDN/docs) explicitly marks Mindnote blocks unsupported; this client does not invent a Mindnote OpenAPI. Mindnote uses an owner-supplied authorized export. [Official desktop/web export instructions](https://www.feishu.cn/hc/en-US/articles/360049067463-download-documents-or-folders-to-your-device) describe Slides/Mindnote and folder downloads.
