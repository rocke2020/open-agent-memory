# OAM configuration

[Documentation](../docs/README.md) · English · [简体中文](README_CN.md)

## Overview

Start with [packaged defaults](defaults.yaml) and set credentials, endpoints and common deployment options in the environment. Use [oam.yaml](oam.yaml) when you need to customize other settings. OAM loads packaged defaults, overlays the discovered operator file, then overlays a separate `--config` or `OAM_CONFIG` file when selected. The first existing `configs/oam.yaml` in the working directory, checkout or installed distribution supplies the discovered settings. Nonblank deployment variables override their corresponding fields after both YAML layers.

Start with [common tasks](#common-operator-tasks), [protocols and reasoning](#model-protocols-and-reasoning), or the [complete field reference](#complete-field-reference). Sections [1–4](#1-graph-expansion-modes) retain retrieval guidance and measured tuning evidence. Sections [5–8](#5-defaults-and-example) cover packing, reranking and overrides. See [operations](../docs/operations.md#1-configuration) for deployment.

### Common operator tasks

1. Select your file with `oam api --config /path/to/operator.yaml` or `OAM_CONFIG=/path/to/operator.yaml oam api`. Explicit `--config` wins. Select the same file for API, standalone workers and maintenance. The CLI loads the current directory's `.env` without replacing inherited process variables.
2. Tune recall under `search.fast`, `search.normal` or `search.deep`. Use `search.default_recall_level` for omitted request modes. Deployment settings can override the YAML recall mode and three context budgets. [Collection settings](../docs/api.md#collection-retrieval-settings) take priority over deployment settings. Explicit request options take precedence over both. Recall-only changes reuse existing indexes. [Inspector operator settings](../docs/memory-web-ui.md#4-manage-retrieval-defaults)
3. Select model routes with `models.vlm`, `models.embedding` and optional `models.reranker`/`models.decision`. Fields ending in `_env` name environment variables. VLM, embedding and reranker require exactly one `model` or `model_env`. Set `model_env: null` when replacing an inherited variable with a literal model.
4. Add `image_embeddings` to `models.embedding.capabilities` for pixel indexing of uploaded images, supported figures and eligible PDF pages.
5. Set `index.generation_token_budget` for bounded L1/L2 indexing. For Chat and Gemini, declare the maximum output the provider enforces when no output limit is sent, including reasoning, in `models.vlm.provider_output_token_bound`. OAM uses it only for local reservations. Dispatched and uncertain calls keep their reservation. Report measured usage separately.
6. Restart affected API and worker processes after YAML or environment changes. The optional `oam preflight --config /path/to/operator.yaml --json` resolves VLM bindings locally and probes configured embedding, reranking and decision endpoints.

**Library upload policy.** `resource.library_modalities` defaults to `[text, image]`. With `[text]`, the Inspector and API reject standalone images, image URLs and separately uploaded Markdown images. Collection imports mark image members `denied` and continue with other members. PDF pages and embedded figures remain eligible for pixel indexing. Set `OAM_LIBRARY_MODALITIES` to `text` or `text,image` to override only this policy. Unset or blank uses YAML. In Light mode, images and PDF pages without usable text require image embeddings.

An empty override `{}` inherits prior layers. Mappings merge recursively. Scalar, list and null values replace inherited values. Null works only where schema permits it and does not restore a default. Unknown keys fail validation. Sparse operator files avoid pinning unrelated defaults.

Conversation capture defaults to a fixed window of `ingest.conversation_batching.window_seconds: 180`. Set `ingest.conversation_batching.enabled: true` to select turn-count, idle-time and estimated-token thresholds instead. Saved deployment fields `conversation_batching_<field>` map directly to `ingest.conversation_batching.<field>` and apply when a batch opens; existing batches retain their recorded policy. The switch does not disable capture. [API and saved settings](../docs/api.md#deployment-memory-settings)

### Deployment environment overrides

OAM 0.4.0 supports these deployment overrides. For 0.3.9, use the [versioned configuration reference](https://github.com/rocke2020/open-agent-memory/tree/v0.3.9/configs).

| Environment variable | Configuration field | Values or example |
| --- | --- | --- |
| `OAM_AUTH_MODE` | `auth.mode` | `api_key`, `standalone` |
| `OAM_DATABASE_MIGRATE_ON_STARTUP` | `database.migrate_on_startup` | `true`, `false` |
| `OAM_DATABASE_REQUIRE_RLS` | `database.require_rls` | `true`, `false` |
| `OAM_WORKER_EMBEDDED_ENABLED` | `worker.embedded_enabled` | `true`, `false` |
| `OAM_EMBEDDING_DIMENSIONS` | `index.embedding_dimensions` | `1024` |
| `OAM_EMBEDDING_PROTOCOL` | `models.embedding.protocol` | `openai_compatible`, `kinfra_multimodal`, `gemini_embed_content` |
| `OAM_EMBEDDING_CAPABILITIES` | `models.embedding.capabilities` | `embeddings` or `embeddings,image_embeddings` |
| `OAM_LIBRARY_MODALITIES` | `resource.library_modalities` | `text` or `text,image` |

Blank or unset variables inherit YAML or packaged defaults. Set matching embedding dimensions, protocol and capabilities across the API, workers and migration process. Confirm dimensions before the first migration and preserve the existing embedding width on upgrades. For the standalone image's bundled encoder, use the bundled embedding profile. Scope startup migration and embedded-worker settings to the deployment roles that use them.

### Model protocols and reasoning

The five generative **roles** are extraction, insights, abstract, profile and planner. They share `models.vlm`, which requires an endpoint that accepts both text and images. A non-null `models.reasoning_effort.<role>` enables each role. `none` keeps the role enabled. Null disables it. Extraction/embedding and enabled Insights, abstract and Profile roles must resolve at startup. Disable the corresponding feature switch when disabling one of those optional required roles. Planner defaults to null.

| Protocol | Endpoint environment value | Appended path | Wire format / output ceiling |
| --- | --- | --- | --- |
| `openai_chat` | API base, commonly ending in `/v1` | `/chat/completions` | Chat messages and JSON-object format. The request omits all output-limit fields. |
| `openai_responses` | API base, commonly ending in `/v1` | `/responses` | Instructions plus typed input, JSON-object format, `store: false`. No output-token ceiling is sent. |
| `anthropic_messages` | Origin/base without duplicate `/v1` | `/v1/messages` | System and Messages content, `anthropic-version: 2023-06-01`, and the required `max_tokens`. |
| `gemini_generate_content` | Gemini Developer API base ending in `/v1beta` | `/models/{model}:generateContent` | Native text and image parts, JSON output and provider-default reasoning. |

Chat/Responses use Bearer credentials. Messages uses `x-api-key` and native Gemini uses `x-goog-api-key`. URLs must be HTTP(S), with valid ports and no userinfo, query or fragment. Operators select compatible providers, protocols and effort levels.

| `models.vlm.reasoning_mode` | Chat | Responses | Messages | Gemini |
| --- | --- | --- | --- | --- |
| `legacy_chat` (default) | `none` sends `thinking: {type: disabled}` and omits `reasoning_effort`. The `low`, `high` and `max` levels send `thinking: {type: enabled}` plus exact `reasoning_effort`. | Rejected. | Rejected. | Rejected. |
| `effort` | Sends exact `reasoning_effort`, including `none`. Omits `thinking`. | Sends `reasoning: {effort: <level>}`. | Sends `output_config: {effort: <level>}`. `none` is rejected. | Rejected. |
| `provider_default` | Omits `thinking` and `reasoning_effort`. | Omits `reasoning`. | Omits `output_config`. | Omits `thinkingConfig`. |

`reasoning_split: null` omits the field. Chat sends explicit `true` or `false` unchanged in every reasoning mode. Responses, Messages and Gemini require `null`. A role needs non-null effort to run under `provider_default`. Embedding and reranker bindings require `legacy_chat` and null split. They omit generation controls.

Each protocol example inherits the other model settings and the role effort levels.

```yaml
models:
  vlm:
    protocol: openai_chat
    reasoning_mode: effort
    reasoning_split: null
```

```yaml
models:
  vlm:
    protocol: openai_responses
    reasoning_mode: provider_default
    reasoning_split: null
```

```yaml
models:
  vlm:
    protocol: anthropic_messages
    reasoning_mode: effort
    reasoning_split: null
```

Embedding openai_compatible appends `/embeddings`. Compatible reranking appends `/rerank`. DashScope appends `/services/rerank/text-rerank/text-rerank` unless the URL already ends in that full path and sends native input/parameters. Resource text_image additionally sends selected page images. Decision uses separate fixed system_one protocol. It defaults inactive and also resolves inactive if its model variable is blank.

For Google’s native API, set `VLM_BASE_URL` and `OAM_EMBEDDING_URL` to `https://generativelanguage.googleapis.com/v1beta`. Set each binding’s model and key independently. Use a text-and-image Gemini generation model and an embedding model such as `gemini-embedding-2` for image inputs. `gemini_embed_content` sends one request entry per text passage or image to `/models/{model}:batchEmbedContents` and requests `index.embedding_dimensions` for each vector. Declare `image_embeddings` on the embedding binding for a multimodal model. [Gemini generation](https://ai.google.dev/api/generate-content) · [Gemini embeddings](https://ai.google.dev/api/embeddings)

```yaml
models:
  vlm:
    protocol: gemini_generate_content
    reasoning_mode: provider_default
  embedding:
    protocol: gemini_embed_content
```

Embedding tokenizer auto selects a recognized Qwen counter, OpenAI cl100k_base, or otherwise o200k_base. Scalar openai/qwen select counters and auto per-input caps of 8,192/32,768. Null uses the general tokenizer. Object form uses the general tokenizer fields. Auto input caps are 8,192 for OpenAI/unknown models and 32,768 for recognized Qwen3/Tencent KinFRA text models. Auto request bounds independently follow model ID: OpenAI gets 300,000 tokens/2,048 items. KinFRA text gets 128 items. Other request bounds remain unset. Positive integers override caps. Null removes that local cap. Passage inputs can trim while retaining passage text. Recall embeds the complete query with its prefix. When it exceeds the embedding limit, recall skips the embedding request and reports degradation. Indexing and CLI preflight split ordered texts at the request bounds. KinFRA multimodal returns one fused vector per request, so its effective item limit is always one. Local counters do not prove serving parity.

## Complete field reference

The tables list settings operators can tune and their effective defaults, including schema defaults omitted from [defaults.yaml](defaults.yaml). Child defaults of absent optional bindings/objects apply only when their parent is configured. Types show schema bounds. Additional constraints follow the tables. Sizes are bytes and durations use their named units. KB/MB examples use 1,024-based units. Resource switches, tokenizer special tokens, reasoning_split and decision.enabled require actual YAML booleans. Embedding numeric caps and adjacent-user character caps require actual integers. OAM uses public API contract version `0.0.1`.

Restart affected processes after changes. Recall, deadlines, capacities and query-time scoring do not backfill indexes. Chunking, extraction, embedding identity/admission and content-producing index settings can select another generation. Projection switches require a generation containing those projections. Existing evidence is retained. [Generation identity](../src/oam/indexing/identity.py) defines the exact boundary. YAML alone does not populate older generations.

Fields by group

[tokenizer](#tokenizer-fields) · [resource](#resource-fields) · [api](#api-fields) · [chunk](#chunk-fields) · [extraction](#extraction-fields) · [search](#search-fields) · [index](#index-fields) · [recall](#recall-fields) · [profile](#profile-fields) · [planner](#planner-fields) · [request](#request-fields) · [model](#model-fields) · [retry](#retry-fields) · [worker](#worker-fields) · [lease](#lease-fields) · [database](#database-fields) · [auth](#auth-fields) · [ingest](#ingest-fields) · [queue](#queue-fields) · [provider](#provider-fields) · [user](#user-fields) · [trace](#trace-fields) · [export](#export-fields) · [models](#models-fields)

### `tokenizer` fields

| Key | Allowed type / values | Effective default | Purpose / dependencies |
| --- | --- | --- | --- |
| `tokenizer` | object | mapping | General counter for Profile budgets and source sizing without an embedding override. Extraction estimates keep their policy. Recall uses fixed local o200k_base counting. |
| `tokenizer.type` | "oam-unicode-quarter-v1", "o200k_base", "cl100k_base", "tokenizer_json" | `"o200k_base"` | Local counter: named vocabulary, Unicode-quarter estimate, or local tokenizer_json asset. |
| `tokenizer.file_env` | string length ≥ 1 or null | `null` | Variable containing local tokenizer JSON path. Required exactly for tokenizer_json, forbidden otherwise. |
| `tokenizer.add_special_tokens` | boolean | `false` | Include special tokens only for tokenizer_json. Named counters require false. |

### `resource` fields

**Upgrading from 0.3.8 to 0.3.9.** In 0.3.8, `OAM_LIBRARY_MODALITIES` also changed model capabilities. Preserve the effective configuration on API and workers by setting `models.embedding.capabilities` explicitly to `[embeddings]` for text only or `[embeddings, image_embeddings]` for both. Remove `resource.enable_img_embedding` and its alias `resource.index_page_embeddings`. Legacy `true` is redundant. Legacy `false` is compatible with text-only bindings. If the effective binding declares `image_embeddings`, a legacy `false` stops startup to prevent unintended pixel indexing. The alias `resource.pdf_layout_embeddings` still maps to `resource.pdf_layout_text_grouping`.

Light is the packaged default and skips generated titles, abstracts and visual transcription. In Light mode, an inherited `vlm` PDF reading method becomes `local`, and image originals and PDF pages without usable text require pixel embeddings. Set `resource.indexing_mode: generative` to allow generation by default for new versions. Embeddings and audio transcription can still use external services. Other OAM features retain their startup model requirements. Stop older API and worker replicas during an upgrade. Replace an explicit `resource.indexing_mode: default` override with `generative` to retain generation, or remove the override to inherit Light before starting the new replicas. [Document overrides](../docs/api.md#3-retain-and-recall)

| Key | Allowed type / values | Effective default | Purpose / dependencies |
| --- | --- | --- | --- |
| `resource` | object | mapping | Nested settings. Child fields follow. |
| `resource.indexing_mode` | `light`, `generative` | `light` | Library policy for new versions. Light skips abstracts and all generative indexing calls. Document and import requests can override this setting. |
| `resource.generate_abstract` | boolean | `true` | Generate abstract metadata from eligible extracted Resource text in Generative mode. |
| `resource.asr_endpoint_env` | environment variable name | `VLM_BASE_URL` | DeepSeek ASR base URL, for example `https://api.deepseek.com`. A trailing `/v1` is accepted. |
| `resource.asr_api_key_env` | environment variable name | `VLM_API_KEY` | Worker credential for the ASR endpoint. For a separate transcription provider, set both ASR variable names. In Compose, pass the corresponding values through the service environment of each worker, including an API with an embedded worker. |
| `resource.max_audio_seconds` | integer > 0 | `3600` | Maximum decoded duration per recording. ASR receives clips of up to 120 seconds. |
| `resource.audio_decode_timeout_seconds` | integer > 0 | `60` | Wall-clock limit for probing and decoding an audio original in the worker. |
| `resource.pdf_parser` | `builtin`, `mineru` | `builtin` | Choose how workers extract pages from newly accepted PDF uploads and PDF URLs. |
| `resource.pdf_markdown_method` | `local`, `vlm`, `mineru` | `local` | Automatic Markdown method for every page of a newly accepted PDF. A PDF upload may override it with `pdf_markdown_method`. Local needs no model, VLM uses the extraction vision binding, and MinerU requires its local Basic installation on workers. Each source version retains its selection. |
| `resource.passage_embedding_format` | `plain`, `title_text` | `plain` | New Light passages use a cleaned filename or bounded opening when it fits. `plain` follows the model format, placing the hint on a separate line for raw-text models. `title_text` reserves the original filename when splitting passages, then uses `title: TITLE &#124; text: PASSAGE`, with `none` for missing hints. Generative mode uses the filename with `title_text`. Literal prefixes take precedence. |
| `resource.plain_text_embedding_opening` | boolean | `false` | On a new index generation, prepend up to the first 40 words of a plain-text Resource to passage embedding input when the opening and passage text fit the embedding limits. |
| `resource.library_modalities` | `[text]` or `[text, image]` | `[text, image]` | Image upload policy for the Inspector and API. `OAM_LIBRARY_MODALITIES` takes precedence. |
| `resource.pdf_layout_text_grouping` | boolean | `false` | Group native PDF text by detected layout, such as table rows, and embed the full-page image. Requires an embedding binding with `image_embeddings`. Newly accepted PDFs use the collection's current generation. The built-in parser supplies layout, with ordinary text units as a fallback. |
| `resource.page_decision_enabled` | boolean | `true` | Use an active decision route to rank eligible Resource pages in Normal recall. |
| `resource.page_reranker_enabled` | boolean | `false` | Use `models.reranker` to rank eligible Resource pages in Normal recall. It supplies the primary order when page decision scoring is inactive and may refine the decision order when it is active. |
| `resource.page_reranker_mode` | "text", "text_image" | `"text"` | Resource reranker input: text only, or text plus selected PDF page images with DashScope. |
| `resource.pdf_visual_rerank_gate` | boolean | `false` | With decision scoring and the `text_image` companion reranker active, check image-ranking agreement before dispatching the optional PDF companion request. |
| `resource.max_output_tokens` | integer ≥ 1024 or null | `null` | Soft guidance for Resource abstracts and vision. |
| `resource.max_bytes` | integer > 0 | `104857600` | Maximum original file size per Resource: 100 MB, combined when there are multiple images. |
| `resource.url_fetch_timeout_seconds` | integer > 0 | `30` | Total URL-fetch deadline, including DNS, connection and body transfer. |
| `resource.pdf_child_timeout_seconds` | integer > 0 | `30` | Wall-clock limit per isolated PDF inspection, rendering, or MinerU process. Rendering during recall is also bounded by the time remaining in the request. |
| `resource.max_pdf_pages` | integer > 0 | `100` | Maximum physical pages accepted in one PDF Resource, including native-text pages. |
| `resource.max_images` | integer > 0 | `20` | Maximum image originals or supported embedded figures per Resource. The public image upload accepts one image. |
| `resource.max_input_pixels_per_image` | integer > 0 | `100000000` | Maximum input pixels per image original or supported embedded figure. Oversized inputs are rejected before full decoding. |
| `resource.max_pixels_per_image` | integer > 0 | `40000000` | Maximum pixels in a processed image, extracted figure, or rendered PDF page. Larger copies are downscaled. |
| `resource.max_total_pixels` | integer > 0 | `250000000` | Total pixel budget per Resource. Counts original image pixels, resized embedded figures, or rendered PDF pixels for vision and page indexing, depending on the Resource type. |

#### Use MinerU for PDFs

Before enabling this option, upgrade all OAM API and worker replicas to a version that supports it. Install MinerU 4.2.3 on each Linux or macOS worker, including workers embedded in the API process. Run `uv tool install --python 3.12 'mineru==4.2.3'` and put `mineru-kit` on the service account's `PATH`. Under that account, run `mineru-kit models download --tier basic` and `mineru-kit models verify --tier basic`. Set `MINERU_CONFIG` on the worker if it uses a custom MinerU model directory. [MinerU CLI guide](https://opendatalab.github.io/MinerU/usage/cli_tools/)

```yaml
resource:
  pdf_parser: mineru
```

Restart the API with this operator configuration. Each accepted PDF revision records its parser, so new uploads and revisions can use MinerU in existing collections. `builtin` uses native extraction and selected-page vision. `mineru` uses the local Basic tier for page text, OCR, and table rows, with MinerU's LLM post-processing disabled. Missing local models, timeout, or invalid output fail indexing. For longer PDFs, set `resource.pdf_child_timeout_seconds` to fit the workload and give `lease.seconds` enough time for both PDF inspection and extraction. Citations use the original physical PDF page and show `extraction_method: mineru`.

When PDF page embeddings are enabled, MinerU pages use their extracted page text for text units and the original PDF renders for image vectors. The built-in parser also supports its native glyph-based layout units.

OAM validates the original byte size and physical page count before starting MinerU, whose extraction uses its own raster limits. OAM's pixel settings apply to its own PDF rendering and image processing. On worker shutdown or operation cancellation, an in-flight extraction can run until the process deadline. Publication still requires an active claim.

### `api` fields

| Key | Allowed type / values | Effective default | Purpose / dependencies |
| --- | --- | --- | --- |
| `api` | object | mapping | Nested settings. Child fields follow. |
| `api.max_concurrent_requests` | integer > 0 | `10` | Shared concurrent admission limit for `/v1/` requests. Writes count toward this total. |
| `api.max_concurrent_writes` | integer > 0 | `6` | Maximum request slots that writes may occupy. Read-only calls such as recall use the general request limit. Must be below `max_concurrent_requests`. |
| `api.max_request_bytes` | integer > 0 | `134217728` | 128 MB body cap for retain, conversation-turn, Resource, Profile data, and memory-links requests. Includes multipart framing when present. |

### `chunk` fields

| Key | Allowed type / values | Effective default | Purpose / dependencies |
| --- | --- | --- | --- |
| `chunk` | object | mapping | Nested settings. Child fields follow. |
| `chunk.ingestion` | object | mapping | Split each message or document into nonoverlapping passages before indexing. For ordinary source text, passage sizes use the effective embedding tokenizer. |
| `chunk.ingestion.target_estimated_tokens` | integer > 0 | `2048` | Soft packing target. Complete paragraphs/sentences may exceed it within max. |
| `chunk.ingestion.max_estimated_tokens` | integer > 0 | `4096` | Maximum passage size. The embedding input limit can further reduce it. |
| `chunk.ingestion.previous_context_estimated_tokens` | integer > 0 | `128` | Maximum estimated tokens of preceding nearby text carried as context only. This text cannot supply evidence for new facts. |

### `extraction` fields

| Key | Allowed type / values | Effective default | Purpose / dependencies |
| --- | --- | --- | --- |
| `extraction` | object | mapping | Nested settings. Child fields follow. |
| `extraction.max_input_tokens` | integer > 0 | `8192` | Default estimated input ceiling for L1 extraction and L2 synthesis or repair, including system instructions and serialized input. Source-policy L2 packing may use `index.insight_source_batch.input_max_tokens`. |
| `extraction.group_max_estimated_output_tokens` | integer > 0 | `4096` | Group planning estimates output as 3 * source tokens + 128 * passage count. Multi-passage groups must fit this estimate and max_input_tokens. Size is not fixed. |
| `extraction.max_output_tokens` | integer ≥ 1024 or null | `null` | Soft guidance for L1 extraction and L2 repair, including reasoning and visible output. |
| `extraction.max_facts_per_group` | integer > 0 | `64` | Maximum extracted facts per grouped L1 response, shared across its passages. Also caps the input fact count for L2 synthesis. |
| `extraction.group_max_passages` | integer > 0 | `64` | Adjacent eligible passages within one source share a bounded call by default. This is a passage cap, not a turn count. 1 restores one call per passage. |
| `extraction.reference_max_facts` | integer ≥ 0 | `10` | Existing-memory context is enabled by default. Zero disables it. |
| `extraction.reference_max_input_tokens` | integer > 0 | `2048` | Soft target for proportional reference previews. Complete sentences/clauses may exceed it. max_input_tokens remains the hard limit for the full model request. |

### `search` fields

| Key | Allowed type / values | Effective default | Purpose / dependencies |
| --- | --- | --- | --- |
| `search` | object | mapping | Nested settings. Child fields follow. |
| `search.default_recall_level` | "fast", "normal", "deep" | `"fast"` | Used when recall_level is omitted. Explicit request modes take precedence. |
| `search.max_query_tokens` | integer > 0 | `512` | Per-query limit measured with the local token estimate. |
| `search.max_queries` | integer > 0 | `4` | Maximum searches per batch or decomposition request. Decomposition reserves one slot for the original query and skips the planner call at 1. |
| `search.query_concurrency` | integer > 0 | `2` | Maximum searches running in parallel within a batch or decomposition request. |
| `search.rrf_k` | integer > 0 | `60` | Rank-fusion denominator offset: each arm contributes weight / (rrf_k + rank). |
| `search.lexical_ranking` | "per_term", "whole_query" | `"whole_query"` | Rank one full-text candidate list in every preset. per_term fuses term lists. |
| `search.resource_document_guidance` | boolean | `false` | Guide ordinary Normal reranking toward eligible plain-text Resource passages and their surrounding context. Requires a reranker, chunks or ranked pages, and no time window. |
| `search.partial_match_gate` | "off", "user_fact_exchange" | `"user_fact_exchange"` | Shared across recall presets. `"off"` disables the filter. With successful dense retrieval, `user_fact_exchange` filters weak conversation matches while preserving independently eligible hits. The dense witness for an indirect assistant reply uses the first `source_seed_results` hits. A leading lexical user fact can also support a directly matched reply. In a matched 13-question Fast test, the filter reduced rendered context tokens by 34.1%. |
| `search.adjacent_user_context` | boolean | `true` | Include eligible neighboring user excerpts when chunks are requested and the source packing policy uses required-style admission. |
| `search.adjacent_user_context_max_chars` | integer > 0 | `1000` | Per-neighbor character cap. Keep the previous passage's tail or the next passage's head. |
| `search.causal_graph` | boolean | `false` | Follow outgoing effect-to-cause edges independently of `entity_semantic_graph`. The graph arm follows at most two hops. Temporal traversal uses its own limits. |
| `search.fact_source_bodies` | "required", "ranked", "ranked_deduplicated", "assistant_deduplicated" | `"required"` | Shared context packing policy when original chunks are requested. required packs the complete supporting passages with each admitted fact. |
| `search.lexical_ranker` | "bm25", "fts" | `"bm25"` | Rank ordinary full-text matches with owner-local BM25 and positional cover density. Use fts to select cover density alone. |
| `search.fts_rank_weights` | four numbers | `[0.1,0.2,0.4,1.0]` | PostgreSQL ts_rank_cd expects D, C, B, A: content, caption, heading, title. D applies to all indexed units. Current HTML passages may also supply C/B/A. Higher weights favor those structural fields when present. |
| `search.query_entity_boost` | number ≥ 0 ≤ 1 | `0.5` | Supported query entities increase lexical relevance by at most this fraction. Zero skips the stored-name lookup. Names alone never outrank positive relevance. |
| `search.normal_arm_weights` | object | mapping | Normal and deep use these arm weights. Fast uses equal fusion weights. |
| `search.normal_arm_weights.lexical` | number > 0 | `1.0` | Normal/Deep lexical fusion weight. Positive only. Fast uses equal weights. |
| `search.normal_arm_weights.dense` | number > 0 | `1.0` | Normal/Deep dense fusion weight. Positive only. Fast uses equal weights. |
| `search.normal_arm_weights.graph` | number > 0 | `0.1` | Light, Full and enabled causal traversal share one graph arm. Corroborated evidence contributes no vote. Apply this weight once to the combined graph arm. A low weight still boosts hits corroborated by other arms. 0.1 is a heuristic default, not a validated optimum. |
| `search.normal_arm_weights.temporal` | number > 0 | `1.0` | Normal/Deep temporal fusion weight. Positive only. Fast uses equal weights. |
| `search.graph_seed_min_similarity` | number ≥ 0 ≤ 1 | `0.3` | Minimum query cosine similarity for graph seeds, including a fact supported by the top passage in full mode. |
| `search.graph_seed_max` | integer > 0 | `12` | Maximum graph seed count, including any passage-supported fact. |
| `search.relation_candidates` | integer > 0 | `32` | Maximum graph-arm results after entity, semantic, and causal expansion. |
| `search.entity_candidates_per_entity` | integer > 0 | `200` | Candidate facts examined for each entity shared with a seed. |
| `search.entities_per_seed` | integer > 0 | `8` | Entity keys examined per graph seed. |
| `search.links_per_seed` | integer > 0 | `16` | In the graph arm, cap links per semantic direction and per causal hop. Temporal traversal uses `temporal_neighbors`. |
| `search.temporal_seed_max` | integer > 0 | `10` | Maximum temporal seeds selected, also bounded by the preset's `temporal_nodes`. |
| `search.temporal_coverage_buckets` | integer > 0 | `8` | Spread temporal seeds across the requested time window. |
| `search.temporal_neighbors` | integer > 0 | `10` | Maximum eligible neighbor candidates returned per temporal node. |
| `search.temporal_semantic_floor` | number ≥ 0 ≤ 1 | `0.1` | Minimum query similarity for in-window ANN seed candidates and eligible traversal neighbors. |
| `search.ann_scan_max_tuples` | integer > 0 | `20000` | pgvector `hnsw.max_scan_tuples` setting for iterative HNSW scans during recall. |
| `search.fast` | object | mapping | Fast retrieval preset. Direct retrieval, equal fusion weights and no model reranking. |
| `search.fast.context_max_tokens` | integer > 0 | `8000` | Complete rendered evidence ceiling, counted with fixed local o200k_base. |
| `search.fast.entity_semantic_graph` | "off", "light", "full", "corroborated" | `"off"` | off disables entity/semantic expansion. Light expands entities/aliases. Full adds semantic links. Corroborated checks for a supported update or alias after direct ranking. Direct dense retrieval remains enabled. |
| `search.fast.channel_candidates` | integer > 0 | `64` | Maximum candidates per retrieval channel. |
| `search.fast.personal_evidence_candidates` | integer ≥ 0 | `0` | Extra user-original evidence channel backed by active L1 preferences/experiences. 0 disables. Effective cap is channel_candidates. Requires chunks and query embedding. |
| `search.fast.fused_candidates` | integer > 0 | `128` | Maximum fusion output. Must cover max_results and non-null rerank_candidates. |
| `search.fast.temporal_nodes` | integer > 0 | `64` | Traversal budget including seeds, independently of result-pool caps. |
| `search.fast.source_seed_results` | integer > 0 | `36` | Cap on fact/original seeds, recovered user originals and bounded dense exchange witnesses. |
| `search.fast.max_results` | integer > 0 | `88` | Separate caps for learned-text items and original-text items in the response. The same value separately caps the ranked-page reference list when requested. |
| `search.normal` | object | mapping | Nested settings. Child fields follow. |
| `search.normal.context_max_tokens` | integer > 0 | `12000` | Complete rendered evidence ceiling, counted with fixed local o200k_base. |
| `search.normal.entity_semantic_graph` | "off", "light", "full", "corroborated" | `"corroborated"` | `off` disables entity and semantic expansion. `light` expands entities and aliases. `full` adds stored semantic links. `corroborated` checks for a supported update or alias after ranking. Direct dense retrieval is independent. |
| `search.normal.channel_candidates` | integer > 0 | `96` | Maximum candidates per retrieval channel. |
| `search.normal.personal_evidence_candidates` | integer ≥ 0 | `16` | Extra user-original evidence channel backed by active L1 preferences/experiences. 0 disables. Effective cap is channel_candidates. Requires chunks and query embedding. |
| `search.normal.fused_candidates` | integer > 0 | `128` | Maximum fusion output. Must cover max_results and non-null rerank_candidates. |
| `search.normal.temporal_nodes` | integer > 0 | `200` | Traversal budget including seeds, independently of result-pool caps. |
| `search.normal.source_seed_results` | integer > 0 | `36` | Cap on fact/original seeds, recovered user originals and bounded dense exchange witnesses. |
| `search.normal.max_results` | integer > 0 | `128` | Separate caps for learned-text items and original-text items in the response. The same value separately caps the ranked-page reference list when requested. |
| `search.normal.rerank_candidates` | integer > 0 or null | `48` | Optional model input cap. Null sends full bounded fused list. Must not exceed fused_candidates. |
| `search.deep` | object | mapping | Nested settings. Child fields follow. |
| `search.deep.context_max_tokens` | integer > 0 | `16000` | Complete rendered evidence ceiling, counted with fixed local o200k_base. |
| `search.deep.entity_semantic_graph` | "off", "light", "full", "corroborated" | `"corroborated"` | `off` disables entity and semantic expansion. `light` expands entities and aliases. `full` adds stored semantic links. `corroborated` checks for a supported update or alias after ranking. Direct dense retrieval is independent. |
| `search.deep.channel_candidates` | integer > 0 | `96` | Maximum candidates per retrieval channel. |
| `search.deep.personal_evidence_candidates` | integer ≥ 0 | `16` | Extra user-original evidence channel backed by active L1 preferences/experiences. 0 disables. Effective cap is channel_candidates. Requires chunks and query embedding. |
| `search.deep.fused_candidates` | integer > 0 | `154` | Maximum fusion output. Must cover max_results and non-null rerank_candidates. |
| `search.deep.temporal_nodes` | integer > 0 | `200` | Traversal budget including seeds, independently of result-pool caps. |
| `search.deep.source_seed_results` | integer > 0 | `36` | Cap on fact/original seeds, recovered user originals and bounded dense exchange witnesses. |
| `search.deep.max_results` | integer > 0 | `154` | Separate caps for learned-text items and original-text items in the response. The same value separately caps the ranked-page reference list when requested. |
| `search.deep.rerank_candidates` | integer > 0 or null | `48` | Optional model input cap. Null sends full bounded fused list. Must not exceed fused_candidates. |

### `index` fields

| Key | Allowed type / values | Effective default | Purpose / dependencies |
| --- | --- | --- | --- |
| `index` | object | mapping | Nested settings. Child fields follow. |
| `index.enable_causal_graph` | boolean | `false` | Extract and store explicit causal links. search.causal_graph controls recall separately. |
| `index.insights_enabled` | boolean | `true` | Enable L2 Insight synthesis for the index generation. Profile generation can use published Insights when available. |
| `index.insight_review` | boolean | `false` | [Unreleased review](../docs/operations.md#reviewing-insights-unreleased) of supported drafts in new automatic L2 windows. Can add one generation call per group before publication. Ignores source-owned backfills and removal repairs. |
| `index.insight_review_effort` | "low", "high" | `"high"` | Reasoning for draft and retrospective review. Provider-default mode omits explicit reasoning controls. |
| `index.insight_review_max_facts` | integer 1–1024 | `64` | Maximum complete facts including attribution context per retrospective request. |
| `index.insight_review_max_input_tokens` | integer > 0 | `8192` | Estimated input ceiling for retrospective review. A larger input defers the whole candidate. |
| `index.generation_token_budget` | integer > 0 or null | `null` | Optional per-interaction-source/version/generation allowance for L1 and L2. Reservations use full text-request UTF-8 bytes plus the output ceiling. A live single-source claim can release a reservation after confirmed non-dispatch. Profile, embeddings, and document Resources use separate budgets. Null disables this guard. |
| `index.insight_consolidation_delay_hours` | number > 0 | `24.0` | Hours from opening a user's L2 batch for an index generation until it is due. Sources that join this open batch keep its due time. |
| `index.insight_generation_concurrency` | integer > 0 | `1` | Parallel independent Insight groups within one owned consolidation job. |
| `index.insight_seed_policy` | "related", "source" | `"related"` | Related groups preserve cosine clustering. Source batches protect ranked targets per seed. |
| `index.insight_source_batch` | object or null | `null` | Optional source-batch-only seed, full-input token and combined target caps. Set all three together: {seed_max: 32, input_max_tokens: 32768, target_max: 64}. Null preserves the shared limits below. Per-seed target lookup keeps its own cap. |
| `index.insight_source_batch.seed_max` | integer > 0 ≤ 64 | required when parent is configured | Source-policy L2 seed cap, 1–64. |
| `index.insight_source_batch.input_max_tokens` | integer > 0 | required when parent is configured | Source-policy full L2 input ceiling. Leaves L1 limits unchanged. |
| `index.insight_source_batch.target_max` | integer > 0 ≤ 128 | required when parent is configured | Source-policy combined L2 target cap, 1–128. Individual target lookups retain their own caps. |
| `index.insight_seed_max` | integer > 0 ≤ 64 | `8` | Default maximum seed facts per L2 request. `index.insight_source_batch` can override it for the source policy. |
| `index.insight_candidate_max` | integer > 0 ≤ 64 | `8` | Maximum existing complete Insight bodies proposed per L2 request. |
| `index.insight_max_output_tokens` | integer ≥ 1024 or null | `null` | Soft guidance for L2 consolidation, including reasoning. |
| `index.embedding_dimensions` | integer 1–16000 | `1024` | Must match the model output and the initialized database. Search uses FP32 HNSW through 2,000, FP16 HNSW through 4,000, then exact FP32 scans. |
| `index.semantic_link_min_similarity` | number ≥ 0 ≤ 1 | `0.7` | Minimum cosine similarity for index-time semantic links. Similarity must also be positive. |
| `index.semantic_link_max_neighbors` | integer > 0 | `20` | Maximum outgoing semantic neighbors stored per fact, including existing links. |
| `index.semantic_link_ann_scan_max_tuples` | integer > 0 | `20000` | pgvector `hnsw.max_scan_tuples` setting for iterative HNSW scans during semantic-link indexing. |
| `index.temporal_link_max_neighbors` | integer > 0 | `20` | Maximum temporal neighbors selected per new fact for each time basis. |
| `index.temporal_link_horizon_seconds` | number > 0 | `86400.0` | Only facts within this many seconds can receive temporal links at indexing. |
| `index.entity_name_max_bytes` | integer > 0 | `1024` | Maximum UTF-8 bytes for both the original entity name and its normalized lookup key. |
| `index.entity_resolution_candidates` | integer > 0 | `32` | Maximum existing entities proposed by name matching for extraction references. |
| `index.entity_search_names_per_entity` | integer > 0 | `4` | Supported names/aliases offered per entity during candidate selection and reference assembly. |
| `index.entity_search_rank_normalization` | 0, 1, 2 | `0` | Entity-name rank normalization: 0 = none, 1 = divide by 1 + log(name length), 2 = divide by name length. Length is indexed text length, not UTF-8 bytes. |

### `recall` fields

| Key | Allowed type / values | Effective default | Purpose / dependencies |
| --- | --- | --- | --- |
| `recall` | object | mapping | Nested settings. Child fields follow. |
| `recall.turn_deadline_seconds` | number > 0 | `10.0` | Shared budget for the internal trusted-turn deadline coordinator. HTTP recall currently uses the per-search and request deadlines instead. |
| `recall.fast_deadline_seconds` | number > 0 | `3.0` | Per-search Fast budget. Caller, batch, or decomposition deadlines may shorten it. |
| `recall.normal_deadline_seconds` | number > 0 | `5.0` | Per-search Normal budget. Caller, batch, or decomposition deadlines may shorten it. |
| `recall.deep_deadline_seconds` | number > 0 | `5.0` | Per-search Deep budget. Caller, batch, or decomposition deadlines may shorten it. |

### `profile` fields

| Key | Allowed type / values | Effective default | Purpose / dependencies |
| --- | --- | --- | --- |
| `profile` | object | mapping | Nested settings. Child fields follow. |
| `profile.enabled` | boolean | `true` | Enable saved Profile reads and management, transient generation, and automatic refresh. When enabled, the Profile model role is required. |
| `profile.refresh_mode` | `incremental` or `full` | `incremental` | Default mode for ordinary automatic refresh. User and saved-Profile policy may override it. |
| `profile.refresh_after_consolidation` | boolean | `true` | Refresh changed eligible inputs after required indexing/Insights settle; mutually exclusive with `refresh_cron`. |
| `profile.refresh_cron` | five-field UTC cron string or null | `null` | Ordinary automatic schedule; unchanged or blank inputs cause no generation. |
| `profile.full_refresh_cron` | five-field UTC cron string or null | `null` | Independent full schedule using successful full-publication time; can accompany either ordinary trigger. |
| `profile.min_refresh_interval_seconds` | integer ≥ 0 | `86400` | Default minimum interval between automatic refreshes. Narrower policy may override it. Explicit refresh bypasses this interval. Zero removes the interval. |
| `profile.schedule_poll_seconds` | integer ≥ 1 ≤ 3600 | `30` | Worker polling interval for automatic Profile refresh discovery. |
| `profile.schedule_batch_size` | integer ≥ 1 ≤ 1000 | `100` | Maximum unpaused Profiles of active users discovered per batch. |
| `profile.max_input_tokens` | integer > 0 | `1000000` | Complete input budget counted with the configured tokenizer. |
| `profile.max_memory_tokens` | integer > 0 | `32768` | Selected memory evidence and provenance, separate from instructions and exact fields. |
| `profile.evidence_packing` | `standard`, `compact` | `compact` | Incremental and full refreshes of the built-in Profile with default instructions. Compact groups repeated passages only when this saves tokens and preserves each fact’s citation. [Deployment, user, Profile and per-refresh settings](../docs/profiles.md) |
| `profile.max_response_tokens` | integer > 0 | `18000` | Estimated content limit for Profile reads and unchanged refresh results. Oversized content is omitted and metadata is still returned. |
| `profile.max_content_bytes` | integer > 0 | `16384` | Maximum accepted UTF-8 Profile content: 16 KB. Separate from the model's token cap. |
| `profile.max_output_tokens` | integer ≥ 1024 or null | `4096` | Profile refresh and transient generation use soft guidance with a target of at most 3,300 tokens. |
| `profile.attempt_timeout_seconds` | number > 0 | `180.0` | Timeout for refresh model calls, including query embedding, and total deadline for synchronous `/profile/generate`. |

Global `profile` settings provide automatic-policy defaults. User `/profile/policy` and saved-Profile `/profiles/{profile_id}/policy` overrides inherit in that order; responses distinguish effective `policy` from explicit `overrides`. PATCH omission retains a field, `null` clears its override, and `false` and `0` remain explicit; an empty cron string disables an inherited schedule. Activating ordinary cron or consolidation refresh at a narrower level takes precedence over the inherited alternative. The default saved Profile ID is `user`; other named Profiles have separate instructions and refresh state. See the [Profile guide](../docs/profiles.md).

### `planner` fields

| Key | Allowed type / values | Effective default | Purpose / dependencies |
| --- | --- | --- | --- |
| `planner` | object | mapping | Query decomposition uses up to one generative planner call. |
| `planner.max_context_tokens` | integer > 0 | `2048` | Planner input budget, including instructions and the question. Not an output limit. |

### `request` fields

| Key | Allowed type / values | Effective default | Purpose / dependencies |
| --- | --- | --- | --- |
| `request` | object | mapping | Nested settings. Child fields follow. |
| `request.batch_deadline_seconds` | number > 0 | `10.0` | One shared deadline for all searches in a search-many request. |
| `request.delegated_deadline_seconds` | number > 0 | `10.0` | One shared deadline for planning and all resulting searches in decompose-and-search. |

### `model` fields

| Key | Allowed type / values | Effective default | Purpose / dependencies |
| --- | --- | --- | --- |
| `model` | object | mapping | Nested settings. Child fields follow. |
| `model.attempt_timeout_seconds` | number > 0 | `600.0` | Default model-call timeout, including capacity wait. Request deadlines may shorten it. |

### `retry` fields

| Key | Allowed type / values | Effective default | Purpose / dependencies |
| --- | --- | --- | --- |
| `retry` | object | mapping | Nested settings. Child fields follow. |
| `retry.max_attempts` | integer > 0 | `4` | Total attempts per durable work item, including the initial attempt and up to three retries for eligible failures. |

### `worker` fields

| Key | Allowed type / values | Effective default | Purpose / dependencies |
| --- | --- | --- | --- |
| `worker` | object | mapping | Nested settings. Child fields follow. |
| `worker.embedded_enabled` | boolean | `true` | Run a worker inside the API process when enabled. |
| `worker.max_tasks` | integer > 0 | `10` | Maximum simultaneous work items per worker runner. Model calls have separate concurrency limits. |
| `worker.claim_semantic_links` | boolean | `true` | Allow this worker to claim queued semantic-link indexing work. |
| `worker.daily_insight_reviews` | list of objects | `[]` | [Unreleased daily review](../docs/operations.md#reviewing-insights-unreleased). Each unique pair of `tenant_id` and `user_id` requires a positive strict reservation `token_budget` per 24-hour pass. The optional `soft_token_budget` defaults to 100,000 actual generation tokens per pass, including reasoning and retries. Only listed scopes participate. The list stays private. |

### `lease` fields

| Key | Allowed type / values | Effective default | Purpose / dependencies |
| --- | --- | --- | --- |
| `lease` | object | mapping | Nested settings. Child fields follow. |
| `lease.seconds` | integer > 0 | `90` | Work-claim lifetime unless renewed by worker heartbeats. |
| `lease.heartbeat_seconds` | integer > 0 | `20` | Interval between worker claim renewals. |
| `lease.shutdown_seconds` | integer > 0 | `90` | Time to wait for in-flight tasks during worker shutdown. |

### `database` fields

For a **new dedicated database** on managed PostgreSQL, set one secret `OAM_DATABASE_URL` on the API, worker and migration command. Use a normal login with `USAGE, CREATE` on the current schema `public` and pgvector 0.8.x preinstalled there. No `CREATEROLE`, `SUPERUSER`, `BYPASSRLS` or pre-created OAM roles are needed. Run `oam migrate` or set `OAM_DATABASE_MIGRATE_ON_STARTUP=true` on the API. Keep model and authentication settings as usual.

The login owns all OAM objects. Tenant and user isolation relies on application authorization and scoped queries. Anyone with this database credential can access all tenants. The name `OAM_DATABASE_URL` selects this layout for every role. If an older YAML file uses that name for just one DSN, rename the variable and its YAML reference before upgrading. Leave the four role-specific DSNs unset and `database.require_rls` false. Existing role-based databases must keep their original configuration. Migration checksums prevent switching layouts in place. The privileged maintenance commands `oam l2-hold`, `oam l2-index`, `oam l2-review`, `oam l2-review-log` and `oam vector-indexes` remain unavailable to this ordinary login.

| Key | Allowed type / values | Effective default | Purpose / dependencies |
| --- | --- | --- | --- |
| `database` | object | mapping | Nested settings. Child fields follow. |
| `database.migrate_on_startup` | boolean | `false` | Run migrations and bootstrap before API startup using `database.migration_dsn_env`. Dedicated workers never migrate. |
| `database.require_rls` | boolean | `false` | Require forced PostgreSQL row-level security on API and worker-content connections at startup. `false` allows application-only isolation. PostgreSQL applies its policies according to the runtime role in both modes. |
| `database.migration_dsn_env` | string length ≥ 1 | `"OAM_MIGRATION_DSN"` | Environment variable holding the DSN for schema migrations and privileged vector-index maintenance. |
| `database.api_dsn_env` | string length ≥ 1 | `"OAM_API_DSN"` | Environment-variable name holding API database DSN. |
| `database.worker_queue_dsn_env` | string length ≥ 1 | `"OAM_WORKER_QUEUE_DSN"` | Environment-variable name holding the worker queue DSN. |
| `database.worker_content_dsn_env` | string length ≥ 1 | `"OAM_WORKER_CONTENT_DSN"` | Environment-variable name holding worker content-role DSN. |
| `database.api_pool_max` | integer > 0 | `10` | Maximum PostgreSQL connections in each API process's pool, not across the deployment. |
| `database.worker_pool_max` | integer > 0 | `10` | Maximum connections in each worker queue or content pool. |
| `database.pool_min_size` | integer > 0 | `1` | Minimum connections kept by each process-local pool. |
| `database.pool_acquire_timeout_seconds` | number > 0 | `5.0` | Maximum time a long-lived process waits for a pooled PostgreSQL connection. |
| `database.indexing_concurrency` | integer > 0 | `4` | Limit indexing database transactions across replicas. |
| `database.vector_index_mode` | "small", "large", "growing" | `"small"` | `small` plans queries for shared HNSW. `large` and `growing` allow queries to use per-user HNSW when available. The privileged maintenance command provisions per-user indexes for `large` when embedded rows exist and for `growing` at the configured threshold. |
| `database.vector_index_min_rows` | integer > 0 | `10000` | In `growing` mode, minimum number of a user's search units with embeddings before the maintenance command provisions a per-user HNSW index. |
| `database.vector_index_poll_seconds` | integer > 0 | `900` | Wait between passes when `oam vector-indexes` runs in continuous mode with the operator DSN. |

### `auth` fields

For [separate Inspector sign-in](../docs/authentication.md#separate-inspector-sign-in) in `shared_key` mode, supply the optional `OAM_WEB_ACCESS_KEY` alongside the active root key on every API replica. The web key grants access to all collections in the tenant. Web users can also create empty collections.

| Key | Allowed type / values | Effective default | Purpose / dependencies |
| --- | --- | --- | --- |
| `auth` | object | mapping | Nested settings. Child fields follow. |
| `auth.mode` | "standalone", "api_key" or null | `null` | Omitting the field inherits the image or checkout default. `standalone` selects `none` or `shared_key`. The standard image uses `api_key`. With `null`, a fresh keyless database selects loopback-only `none` and an active root selects `api_key`. [Authentication modes](../docs/authentication.md) |
| `auth.root_key_env` | string length ≥ 1 | `"OAM_ROOT_API_KEY"` | Environment variable holding the root API credential for bootstrap and administration. |
| `auth.memory_settings_administrator` | `{tenant_id, credential_id}` or null | `null` | Grants one active administrator credential access to the deployment-wide recall settings editor. Set both IDs on each API replica. |
| `auth.cache_ttl_seconds` | integer > 0 | `30` | Process-local credential-cache lifetime. Bounds cached revocation delay. |
| `auth.cache_max_entries` | integer > 0 | `4096` | Maximum credentials retained in each process-local cache. |
| `auth.credential_page_size` | integer > 0 | `50` | Default and maximum page size for credential-listing requests. |

### `ingest` fields

| Key | Allowed type / values | Effective default | Purpose / dependencies |
| --- | --- | --- | --- |
| `ingest` | object | mapping | Nested settings. Child fields follow. |
| `ingest.max_bytes` | integer > 0 | `131072` | Maximum combined UTF-8 message content per interaction retain request: 128 KB. Excludes JSON structure and metadata. |
| `ingest.max_messages` | integer > 0 | `128` | Maximum messages accepted in one interaction retain request. |
| `ingest.conversation_batching.enabled` | boolean | `false` | Selects the threshold policy when true and the fixed-window policy when false; does not disable turn capture. |
| `ingest.conversation_batching.window_seconds` | integer > 0 | `180` | Fixed window measured from the first accepted turn in the conversation batch. |
| `ingest.conversation_batching.max_turns` | integer > 0 | `30` | Turn count that triggers a threshold batch. |
| `ingest.conversation_batching.idle_seconds` | integer > 0 | `1800` | Time since the last accepted turn that triggers a threshold batch. |
| `ingest.conversation_batching.max_estimated_tokens` | integer > 0 | `100000` | Threshold for the sum of fixed token estimates across accepted turns in the batch. |

### `queue` fields

| Key | Allowed type / values | Effective default | Purpose / dependencies |
| --- | --- | --- | --- |
| `queue` | object | mapping | Nested settings. Child fields follow. |
| `queue.max_pending_per_user` | integer > 0 | `1000` | Pending root work per user, shared across replicas. Dependent child work is not counted. |

### `provider` fields

| Key | Allowed type / values | Effective default | Purpose / dependencies |
| --- | --- | --- | --- |
| `provider` | object | mapping | Nested settings. Child fields follow. |
| `provider.llm_concurrency` | integer > 0 | `32` | Shared admission cap for generation, decision, and speech-recognition calls. |
| `provider.embedding_concurrency` | integer > 0 | `8` | Simultaneous embedding calls admitted across replicas. |
| `provider.embedding_search_reserved` | integer ≥ 0 | `0` | Subtract this many permits from the background embedding limit to favor foreground search. Foreground search is still subject to the total embedding limit. |
| `provider.rerank_concurrency` | integer > 0 | `4` | Simultaneous reranker calls per model-client instance. No shared deployment permit. |

### `user` fields

| Key | Allowed type / values | Effective default | Purpose / dependencies |
| --- | --- | --- | --- |
| `user` | object | mapping | Nested settings. Child fields follow. |
| `user.concurrency` | integer > 0 | `2` | Concurrent worker claims allowed for one user, across replicas. |

### `trace` fields

| Key | Allowed type / values | Effective default | Purpose / dependencies |
| --- | --- | --- | --- |
| `trace` | object | mapping | Nested settings. Child fields follow. |
| `trace.content_retention_days` | integer > 0 | `7` | Age after which recorded context and replay artifacts are unavailable. No automatic purge. |
| `trace.metadata_retention_days` | integer > 0 | `30` | Lifetime of the trace record for lookup. No automatic database deletion. |

### `export` fields

| Key | Allowed type / values | Effective default | Purpose / dependencies |
| --- | --- | --- | --- |
| `export` | object | mapping | Nested settings. Child fields follow. |
| `export.retention_hours` | integer > 0 | `24` | Download/access lifetime of a generated export. Expiry does not purge stored parts. |

### `models` fields

| Key | Allowed type / values | Effective default | Purpose / dependencies |
| --- | --- | --- | --- |
| `models` | object | mapping | Nested settings. Child fields follow. |
| `models.vlm` | object or null | mapping | Every generative role uses this shared VLM binding. |
| `models.vlm.protocol` | "openai_chat", "openai_responses", "anthropic_messages", "gemini_generate_content" | `"openai_chat"` | Selects the generation request and response format. |
| `models.vlm.provider_output_token_bound` | integer ≥ 1024 or null | `null` | Strict Chat and Gemini indexing requires a provider-enforced bound for accounting only. Messages sends this as the required `max_tokens`, defaulting to 128,000. Set it to a supported value for the selected endpoint and model. |
| `models.vlm.reasoning_split` | boolean or null | `null` | Chat-only extension: null omits it. True and false are sent exactly. |
| `models.vlm.reasoning_mode` | "legacy_chat", "effort", "provider_default" | `"legacy_chat"` | legacy_chat preserves existing requests. Effort sends protocol-native effort. Provider_default omits controls. |
| `models.vlm.model` | string length ≥ 1 or null | `null` | Literal provider model identifier. Exactly one model/model_env required. Clear inherited model_env with null. |
| `models.vlm.model_env` | string length ≥ 1 or null | `"VLM_MODEL"` | Environment variable holding the shared generative model identifier. |
| `models.vlm.endpoint_env` | string length ≥ 1 | `"VLM_BASE_URL"` | Environment variable holding the protocol base URL. See the [operations guide](../docs/operations.md) for path rules. |
| `models.vlm.api_key_env` | string length ≥ 1 or null | `"VLM_API_KEY"` | Environment variable holding the API credential. |
| `models.reasoning_effort` | object | mapping | Role effort. Null disables the role. Its wire meaning depends on reasoning_mode. |
| `models.reasoning_effort.extraction` | "none", "low", "high", "max" or null | `"low"` | Enable fact extraction and Resource vision with a non-null effort. Wire behavior follows `models.vlm.reasoning_mode`. |
| `models.reasoning_effort.insights` | "none", "low", "high", "max" or null | `"low"` | Enable insights with none/low/high/max, or disable with null. Wire behavior follows VLM reasoning_mode. |
| `models.reasoning_effort.abstract` | "none", "low", "high", "max" or null | `"low"` | Enable abstract with none/low/high/max, or disable with null. Wire behavior follows VLM reasoning_mode. |
| `models.reasoning_effort.profile` | "none", "low", "high", "max" or null | `"low"` | Enable Profile generation, including explicit and automatic refresh, with a non-null effort. Wire behavior follows `models.vlm.reasoning_mode`. |
| `models.reasoning_effort.planner` | "none", "low", "high", "max" or null | `null` | Enable planner with none/low/high/max, or disable with null. Wire behavior follows VLM reasoning_mode. |
| `models.embedding` | object or null | mapping | Text and optional image embedding binding. |
| `models.embedding.protocol` | "openai_compatible", "kinfra_multimodal", "gemini_embed_content" | `"openai_compatible"` | Selects `/embeddings`, `/embeddings/multimodal` or `/models/{model}:batchEmbedContents`. [Kinfra setup](../docs/operations.md#vector-index-policy) |
| `models.embedding.model` | string length ≥ 1 or null | `null` | Literal provider model identifier. Exactly one model/model_env required. Clear inherited model_env with null. |
| `models.embedding.model_env` | string length ≥ 1 or null | `"OAM_EMBEDDING_MODEL"` | Environment-variable name holding provider model identifier. Mutually exclusive with model. |
| `models.embedding.endpoint_env` | string length ≥ 1 | `"OAM_EMBEDDING_URL"` | Environment-variable name holding HTTP(S) base URL. Protocol paths are appended as described above. |
| `models.embedding.api_key_env` | string length ≥ 1 or null | `"OAM_EMBEDDING_KEY"` | Credential variable name. Null omits credentials, otherwise value must resolve nonblank. |
| `models.embedding.capabilities` | capability list | `["embeddings"]` | Use `[embeddings, image_embeddings]` to enable PNG inputs in the same vector space. Dimensions must match `index.embedding_dimensions`. |
| `models.embedding.query_prefix` | string or null | `null` | Query-only encoder instruction, including its trailing separator. Null inherits the model default. EmbeddingGemma 2 uses its full search query prefix. Other bindings use an empty prefix by default. |
| `models.embedding.passage_prefix` | string or null | `null` | Literal prefix for indexed text. Null inherits the model or Resource format, and `""` sends raw text. |
| `models.embedding.tokenizer` | object or "auto", "openai", "qwen" or null | `"auto"` | auto selects the model profile. Scalar presets are openai (8192) and qwen (32768). A tokenizer object selects a local counter. Null retains the general counter. |
| `models.embedding.tokenizer.type` | "oam-unicode-quarter-v1", "o200k_base", "cl100k_base", "tokenizer_json" | required when parent is configured | Local counter: named vocabulary, Unicode-quarter estimate, or local tokenizer_json asset. |
| `models.embedding.tokenizer.file_env` | string length ≥ 1 or null | `null` (when parent is configured) | Variable containing local tokenizer JSON path. Required exactly for tokenizer_json, forbidden otherwise. |
| `models.embedding.tokenizer.add_special_tokens` | boolean | `false` (when parent is configured) | Include special tokens only for tokenizer_json. Named counters require false. |
| `models.embedding.max_input_tokens` | integer > 0 or "auto" or null | `"auto"` | Per-input cap. `auto` follows a scalar tokenizer preset first, otherwise the model ID. Defaults by model are 8192 for OpenAI or unknown models and 32768 for Qwen3 or Tencent KinFRA text. Null removes the local per-input cap. Passage inputs may trim. Recall queries that exceed the bound skip dense retrieval. |
| `models.embedding.max_request_tokens` | integer > 0 or "auto" or null | `"auto"` | Whole-request token cap. `auto` follows the model ID independently of the tokenizer preset. OpenAI uses 300000 and other models have no additional cap. Null disables this cap. Oversized requests fail before HTTP dispatch. |
| `models.embedding.max_request_items` | integer > 0 or "auto" or null | `"auto"` | Auto selects 2048 for OpenAI, 128 for KinFRA text and no additional limit otherwise. The native multimodal protocol always sends one independent input per request. |
| `models.reranker` | object or null | `null` | Optional reranker for normal and deep recall. |
| `models.reranker.protocol` | "openai_compatible", "dashscope_rerank" | required when parent is configured | openai_compatible appends /rerank. Dashscope_rerank uses native DashScope path. Resource text_image requires DashScope. |
| `models.reranker.model` | string length ≥ 1 or null | `null` (when parent is configured) | Literal provider model identifier. Exactly one model/model_env required. Clear inherited model_env with null. |
| `models.reranker.model_env` | string length ≥ 1 or null | `null` (when parent is configured) | Environment-variable name holding provider model identifier. Mutually exclusive with model. |
| `models.reranker.endpoint_env` | string length ≥ 1 | required when parent is configured | Environment-variable name holding HTTP(S) base URL. Protocol paths are appended as described above. |
| `models.reranker.api_key_env` | string length ≥ 1 or null | `null` (when parent is configured) | Credential variable name. Null omits credentials, otherwise value must resolve nonblank. |
| `models.decision` | object or null | mapping | Active only when enabled AND model_env contains a nonblank model identifier. This binding is independent of the VLM route. No automatic L2/Profile policy is enabled. |
| `models.decision.enabled` | boolean | `false` | Enable separate decision route. Blank model variable still disables resolution. Page scoring also requires page_decision_enabled. |
| `models.decision.model_env` | string length ≥ 1 | `"DECISION_MODEL"` | Variable holding model ID. Blank disables the resolved route. |
| `models.decision.endpoint_env` | string length ≥ 1 | `"DECISION_BASE_URL"` | Variable holding decision-service HTTP(S) base URL. |
| `models.decision.api_key_env` | string length ≥ 1 | `"DECISION_API_KEY"` | Required credential variable. Must resolve nonblank for an active route. |

### Cross-field and operational constraints

Write capacity must be below request capacity. Writes consume request slots. Embedding search reservation must be below total embedding concurrency. Pool minimum must not exceed either API/worker maximum. Acquire timeout must be finite. Pool sizes are per process. Request/indexing admission and LLM/embedding permits are shared across replicas. Rerank concurrency is per client.

Chunk target must not exceed maximum. Per preset, max_results and non-null rerank_candidates must not exceed fused_candidates. All four FTS weights must be finite in [0,1], ordered D/C/B/A. Arm weights must be positive. Disable graph paths through switches.

For EmbeddingGemma 2, use a 768-dimensional compatible index. Its model defaults use `"task: search result | query: "` for queries and `"title: none | text: "` for text. New Light Resource passages fill the title slot automatically when possible. Set `passage_prefix: ""` to request raw text. For image indexing, enable both embedding capabilities. Configure the tokenizer and input limit for the served checkpoint. [Embedding format tips](../docs/embedding-format-tips.md)

Configure `models.embedding.capabilities` for the embedding formats your provider supports. Resource `text_image` requires a DashScope reranker even when the page switch is false. PDF page/layout vectors require image-capable embeddings. Ordinary PDF passage search also works with text-only embeddings.

Workload `max_output_tokens` settings guide the prompt at 85% of the value, rounded down. Shorter task targets still apply. Chat, Responses and Gemini omit hard output limits. Messages uses its separate provider bound. Strict indexing reserves request bytes plus the provider bound, rejects Chat and Gemini without a declared bound and does not support Responses. The source operation pins its budget and preserves completed checkpoints on refusal.

The API reports `none`, `shared_key` or `api_key` in `GET /v1/capabilities`. Keep keyless access private. Shared root credentials authorize access within their tenant. Personal keys bind a single user. See [bootstrap and authentication](../docs/operations.md#3-bootstrap-and-credentials).

A zero Profile refresh interval removes the interval without disabling automatic refresh. Effective global/user/Profile policy owns triggers. retry.max_attempts counts durable attempts including the first, rather than per-call HTTP retries. Source-batch overrides require all three child fields when non-null and apply only to source-policy L2 packing, preserving L1 limits. Disabling Insights preserves L1 evidence.

Operators manage backups and stored-data retention. Trace retention sets lookup and replay availability. Export retention sets download access.

Source authority: [schema and merge](../src/oam/config.py), [CLI selection](../src/oam/cli.py), [model resolution](../src/oam/models/bindings.py), [wire formats](../src/oam/models/protocols.py), [embedding admission](../src/oam/models/embedding_inputs.py), [source ownership](../src/oam/indexing/chunker.py) and [generation identity](../src/oam/indexing/identity.py).

## 1. Graph expansion modes

A retrieval **arm** produces a ranked candidate list. Direct dense retrieval finds evidence by semantic similarity; the graph arm expands from matching facts to related facts through stored entities, semantic links or causal links.

**Semantic graph expansion differs from direct dense search.** Dense search compares the complete query's embedding with indexed evidence. Semantic-link expansion starts from a fact already retrieved by dense search and follows stored links to similar facts:

| Path | Comparison | Candidate discovery |
|---|---|---|
| Direct dense search | Query to indexed evidence | `query → matching evidence` |
| Semantic-link expansion | Retrieved seed fact to another fact | `query → seed fact → stored semantic neighbor` |

All three recall modes use direct dense search when query embedding succeeds, independently of graph expansion. Optional semantic-link expansion can recover indirect evidence. A fact similar to a seed can also introduce nearby-topic noise.

`search.fast.entity_semantic_graph`, `search.normal.entity_semantic_graph` and `search.deep.entity_semantic_graph` select entity and semantic expansion independently for each recall mode:

| `entity_semantic_graph` value | Entity and alias expansion | Stored semantic-link expansion |
|---|---|---|
| `"off"` | Disabled | Disabled |
| `light` | Enabled | Disabled |
| `full` | Enabled | Enabled |
| `corroborated` | Verify a shared entity or a unique alias match after ranking | Check for a semantic link from the same seed for a later fact |

Every mode accepts `corroborated` in the preset or `overrides.entity_semantic_graph`. It preserves direct ranking and can add one user source with a supported update, a verified alias match or an explicitly referenced earlier statement. It requires chunks and `fact_source_bodies: required`. Time windows, causal traversal, ranked pages or result types beyond memory facts and passages disable the supplement. With `query_entity_boost` enabled, one unambiguous alias match can use spare capacity. Select `light` for broader alias expansion. [Evidence selection](../docs/indexing-retrieval.md)

Entity graph expansion finds other facts sharing a stored entity ID with a retrieved fact, including supported aliases of that entity. The per-mode key is `entity_semantic_graph`; unknown keys are rejected.

Entity and semantic expansion are therefore configurable, rather than always required together. Quote `"off"` in YAML. Setting `entity_semantic_graph: "off"` preserves direct dense retrieval, lexical retrieval and its configured entity-name boost, and temporal retrieval when a time window applies.

In Fast, `fast_graph: true` selects `light` and `false` selects `"off"`. If omitted or null, recall uses `overrides.entity_semantic_graph` when provided, then the configured preset. Causal traversal uses its own setting. See the [recall API](../docs/api.md#recall).

## 2. Independent causal controls

Causal links represent explicit effect-to-cause relationships, stored as `caused_by`. Semantic and causal expansion use different relationships:

| Aspect | Semantic-link expansion | Causal expansion |
|---|---|---|
| Relationship | Similar meaning; no causal assertion. | A source explicitly states that an effect has a particular cause. |
| Link creation | Embedding similarity between facts. | Model extraction and validation of source-supported `caused_by` fields. |
| Traversal | Both directions, one hop from a seed fact. | Outgoing effect → cause, up to two hops. |
| Recall control | Per-mode `entity_semantic_graph: full`. | Shared `search.causal_graph: true`, independently of `entity_semantic_graph`. |

For the source statement "I postponed moving because my rent increased," causal expansion can follow `postponed moving → rent increased`. Semantic expansion might connect the moving fact to another fact about looking for an apartment. The latter is related information, not an established cause. Chronology, co-mention and similarity alone cannot create a causal link.

The causal switches separate link creation from link consumption:

| Setting | Stage | Effect when `true` |
|---|---|---|
| `index.enable_causal_graph` | Indexing | Extract and store validated causal links. |
| `search.causal_graph` | Fast, Normal and Deep recall | Follow existing outgoing causal links. |

The graph arm follows outgoing causal paths for up to two hops. The shared `search.causal_graph` switch also makes outgoing causal links available to temporal traversal, which uses the temporal budgets. Ordinary temporal links and date handling remain available when the switch is off.

These switches are independent. `entity_semantic_graph: "off"` with `causal_graph: true` enables causal-only graph expansion. Enabling causal indexing does not enable causal recall, and enabling causal recall does not create missing links. Recall can consume previously stored causal links even while causal indexing is disabled. Changing only recall switches requires no reindexing; changing the indexing switch changes the extraction recipe and does not retroactively populate old facts.

With causal indexing disabled, extraction retains supported facts, entities, temporal annotations, explicit reasons in text and state updates, while discarding structured `caused_by` values.

## 3. Graph fusion weight

`search.normal_arm_weights.graph` weights the combined graph arm during Normal and Deep rank fusion. Entity, semantic and causal neighbors that are enabled contribute to this one arm; they do not receive three separate fusion votes. The weight applies to `light`, `full` and causal traversal. It has no effect on the post-ranking check in `corroborated`.

Each executed arm contributes `weight / (search.rrf_k + rank)` for a candidate, with ranks starting at 1. The shared Normal and Deep weights are `1.0` for lexical, dense and temporal, and `0.1` for graph. At the same rank, the graph vote is one tenth of a direct dense or lexical vote. A candidate found in multiple arms receives their summed votes. Optional Normal and Deep reranking happens afterward.

Fast recall uses equal arm weights, including when graph expansion is enabled; it does not use `normal_arm_weights`. Fast always skips model reranking. A graph weight of `0.1` is neither a similarity threshold nor a 10% result quota.

`search.lexical_ranker` defaults to `bm25` for all three recall modes. It ranks ordinary full-text matches with owner-local BM25 plus twice the positional cover-density score. Set it to `fts` to use cover density alone. Both settings use `search.fts_rank_weights` for content, caption, heading and title. The same ranking mode and candidate limits apply in either setting, and PostgreSQL maintains the BM25 projection for either setting. [Indexing and retrieval](../docs/indexing-retrieval.md#6-candidate-retrieval-and-ranking)

`search.lexical_ranking` defaults to `whole_query` for all three modes. It ranks one list of lexical candidates matching any selected query term. Set `per_term` to rank a list per term and fuse those lists. All three modes also enable adjacent user context with a cap of 1,000 characters per optional neighboring passage. These three settings are shared under `search`, and the request `overrides` object accepts them.

```yaml
search:
  lexical_ranking: whole_query
  adjacent_user_context: true
  adjacent_user_context_max_chars: 1000
```

## 4. Why the tested presets keep both expansions off

The 8k Fast FTS+BM25 and 18k Normal FTS LME-500 runs disabled graph expansion. The November 19 BEAM-10M run retained entity and alias expansion. All three disabled semantic-link and causal expansion. [November 19 BEAM-10M settings](../docs/benchmarks.md#november-19-oam-and-hindsight-comparison)

| Evaluated workload | Recall mode | `entity_semantic_graph` | `causal_graph` | Graph expansion used |
|---|---|---|---|---|
| LME-500, 8k FTS+BM25 | `fast` | `"off"` | `false` | None. |
| LME-500, 18k FTS | `normal` | `"off"` | `false` | None. |
| BEAM-10M, November 19 | `normal` | `light` | `false` | Entity and alias only. |

These configurations also disable causal indexing. They retain direct dense semantic search and lexical retrieval, temporal retrieval when applicable, original source evidence and explicit reasons preserved in fact text. Questions about causes can still retrieve those reasons directly; a stored causal edge is an additional retrieval route, not a prerequisite for answering "why."

Tuning progressed from graph weight `1.0` to `0.1`, then to disabling semantic-link and causal expansion. BEAM's retained entity/alias expansion uses `0.1`; the LME presets have graph expansion off.

Our tuning observations favored conservative expansion: broad graph neighbors could add off-topic context and displace useful support. Candidate explanations, unverified separately for each expansion, are that fact-to-fact similarity can drift away from the query and that an explicitly recorded cause can still be irrelevant to the current question. Additional candidates compete for finite retrieval and context capacity, so more connected evidence does not automatically mean better answers.

The evaluated configurations establish which paths were selected; their results do not isolate the independent effects on noise, context tokens, accuracy and latency of disabling semantic links versus causal links. A graph-weight experiment observed useful evidence being displaced by broader neighbors, which supports conservative weighting but is not a separate on/off test of either expansion. Keep the workload-specific tuning conclusion distinct from a universal claim that either relationship type is harmful.

The design priority is accurate answers from relevant, source-backed context within the indexing-token budget. A good agent memory does not require maximum graph complexity. Keep the simpler working retrieval path and enable additional expansion only when matched tests show that it recovers needed evidence without unacceptable noise, latency or cost. Richer graph structure is a means to that outcome, not a success criterion itself.

### 4.1. Let the agent decide when to investigate causes

**DNOE (do not overengineer):** keep routine recall simple and reuse the agent's existing ReAct loop of reasoning and tool calls.

- **Agent memory:** retrieve relevant, source-backed evidence within context and latency budgets.
- **ReAct loop:** decide whether the task needs causal reasoning or additional evidence, then make targeted follow-up calls.

1. Retrieve the initial evidence through `fast`, `normal` or `deep`; basic direct dense semantic search remains enabled.
2. If an important cause is missing or ambiguous, issue a targeted follow-up recall query and inspect the supporting source evidence.
3. Build the explanation from supported reasons, preserving uncertainty where the sources establish only chronology or correlation.

An agent can choose any recall mode and set `overrides.causal_graph: true` on a targeted follow-up request to traverse stored causal links. The shared operator setting supplies the default when the request omits the override.

The intended benefits are less irrelevant context and fewer unnecessary context tokens while protecting answer accuracy and recall latency. Whether the agent needs further causal investigation depends on the actual task and belongs to the agent's workflow.

## 5. Defaults and example

Fast, Normal and Deep use the following numeric presets. OAM resolves `recall_level` and context budgets in order of priority from explicit request options, collection settings, operator settings and YAML. The packaged `search.default_recall_level` is `fast`. Each context ceiling counts the complete rendered evidence. A complete group that exceeds the remaining budget is skipped, and smaller later groups can still fit.

| Mode | Context tokens | Channel candidates | Fused candidates | Temporal nodes | Source seeds | Results per pool |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Fast | 8,000 | 64 | 128 | 64 | 36 | 88 |
| Normal | 12,000 | 96 | 128 | 200 | 36 | 128 |
| Deep | 16,000 | 96 | 154 | 200 | 36 | 154 |

The canonical direct-recall deadlines are 3 seconds for Fast and 5 seconds for Normal and Deep. Batch and planned recall split one selected context total across their child searches. Valid numeric preset overrides in operator YAML take precedence over the defaults. Recall-only preset changes preserve the indexed generation. [Operator configuration](../docs/operations.md#1-configuration)

The November 19 BEAM-10M run used the former Normal 24k recipe with FTS ranking. The November 27 evaluation used a 12,000-token cap and an experimental source recovery step in the evaluation harness. Each score applies to its recorded configuration. [BEAM-10M evaluation settings](../docs/benchmarks.md#3-beam-10m)

Normal and Deep check for corroborating evidence by default. Fast uses its direct retrieval path.

| Mode | `entity_semantic_graph` | `causal_graph` | Enabled graph expansion |
|---|---|---|---|
| `fast` | `"off"` | `false` | None, unless overridden by the request. |
| `normal` | `corroborated` | `false` | Check for a supported update or alias after ranking, without a graph vote. |
| `deep` | `corroborated` | `false` | Check for a supported update or alias after ranking, without a graph vote. |

The defaults configure the recall policies under `search` and the entity graph separately for each mode. [Default configuration](defaults.yaml)

```yaml
index:
  enable_causal_graph: false

search:
  default_recall_level: fast
  causal_graph: false
  fact_source_bodies: required
  normal_arm_weights:
    graph: 0.1
  fast:
    entity_semantic_graph: "off"
  normal:
    entity_semantic_graph: corroborated
  deep:
    entity_semantic_graph: corroborated
```

To restore the previous Normal and Deep behavior, select `light` for each mode. Its entity and alias matches contribute a graph vote with weight `0.1`. Causal traversal and causal extraction default to off. To disable graph expansion for a mode, use `entity_semantic_graph: "off"` for that mode and `search.causal_graph: false` for all three modes.

Recall diagnostics report the selected `entity_semantic_graph` value as `graph`, alongside `causal_graph` and `executed_arms`; inspect them to distinguish a configured path from an arm that actually ran. Implementation references: [recall service](../src/oam/retrieval/service.py), [graph repository](../src/oam/retrieval/repository.py), [semantic-link construction](../src/oam/indexing/links.py), [extraction](../src/oam/indexing/extraction.py) and [configuration schema](../src/oam/config.py).

### 5.1. Partial-match gate

Fast, Normal and Deep share `search.partial_match_gate`. The default `user_fact_exchange` filters weaker conversation matches before context assembly. The value `"off"` disables that filter. Both values are available in any recall mode. Use `overrides.partial_match_gate` to select a value for a single request. [Default configuration](defaults.yaml)

Suppose the query is “Did I pay for the workshop?” A lower-ranked assistant reply about registration can match the word “workshop.” If the reply has only a partial lexical match and dense retrieval found no fact citing the exact preceding user message in the same conversation revision, the gate can drop it. This leaves room for payment evidence. Filtering a derived fact can also save the space its required source passages would occupy.

The filter runs after successful dense retrieval. An indirectly matched assistant original can qualify through the exchange when the bounded dense results contain both the user-backed fact and the exact user passage it cites. An assistant fact can also qualify if the user fact is a dense hit and both it and its cited passage appear in the lexical seed prefix. The leading lexical user fact can support the next reply in the same source revision when its cited user passage is in the lexical seed prefix and matches dense search or personal evidence. This route requires lexical matches for one unambiguous reply and a fact citing it. The immediately preceding assistant message before the user turn must match both dense and lexical search in that same source revision. One verified quote from the reply must share two separate term matches with a passage of that earlier message. Direct dense, strict lexical, graph and entity-name hits can pass independently, as can eligible lexical, personal-evidence or recovered user originals and the first eligible lexical conversation original. The context budget and required support rules still apply. [Local evidence logic](../src/oam/retrieval/local_context.py) · [Recall selection](../src/oam/retrieval/service.py)

In an earlier matched 13-question Fast comparison, enabling it reduced rendered context tokens by 34.1% and retained 12 of 16 tracked evidence passages, up from 9 of 16. Mean retrieval latency was roughly the same at 410 ms with the gate enabled and 412 ms with it off. For an individual request, check `diagnostics.local_context.gate_status` and `diagnostics.local_context.filtered_roots` to see whether the gate ran and how many candidates it removed.

## 6. Source bodies and reranking

Fast, Normal and Deep share `search.fact_source_bodies`. Use `overrides.fact_source_bodies` to choose a policy for one request. `required` is the default and includes each admitted fact's complete source bodies when chunks are enabled. `ranked` validates the same complete persisted sources and retains complete facts, genuine citation quotes and provenance, but full bodies must compete as standalone eligible original roots after existing recovery and local selection. Citation-owner expansion, source-only detail and attached optional neighbors do not independently insert bodies. Complete Insight groups retain their required support. With `include.chunks: false`, recall omits full originals regardless of this setting. Deduplication uses complete validated support.

All three modes accept the experimental `fact_source_bodies: assistant_deduplicated` policy. It completes ordinary required admission, lifecycle checks and token trimming first, then removes only nontruncated assistant-supported facts that have an exact complete selected source with identical time evidence and no retrieval path on the fact. Every original, user/mixed/unknown-supported fact and required Insight member remains. It preserves admission and item order, adds no replacement roots, and falls back to the full required rendering if exact tokens grow. Removed fact IDs appear in `diagnostics.context_budget.assistant_deduplicated_fact_ids`; this experimental policy has no general accuracy guarantee.

The additional experimental value `ranked_deduplicated` uses the same ranked admission and replaces an ordinary fact with its complete selected original only when its exact source locator and unique quotes validate, all time evidence matches, and the fact carries no retrieval path. Excerpts and truncated originals cannot replace facts. The original keeps its existing source-group relevance position and complete text; unmatched facts and required Insight support remain. Deduplication frees rendered-token space but reserves the original learned/original pool slots. `diagnostics.context_budget.source_deduplicated_fact_ids` records replaced facts. This policy has no measured accuracy guarantee.

Normal and Deep can use `models.reranker` to score fused candidate texts before context assembly. Normal recall uses the page-ranking path below when eligible page search returns Resource candidates, even when both page-ranking model switches are off. `rerank_candidates` defaults to 48 for each preset. For ordinary reranking, null sends the full bounded fused list. Fast skips model reranking.

Whole-text and PDF page projections require an embedding binding with `image_embeddings`. A page-enabled generation supports both kinds of projections. Setting `resource.pdf_layout_text_grouping: true` also enables projections for new PDFs in existing collections. A whole-text vector also requires the formatted document to fit the embedding limits. Ordinary passage search remains available. Generative mode uses vision-generated text for standalone PNG and JPEG uploads when pixel indexing is inactive. Other image-only formats need pixel indexing to produce searchable evidence.

Recall embeds the complete query with its effective prefix. When the formatted query exceeds the embedding limit, lexical recall continues and diagnostics report embedding degradation.

`search.resource_document_guidance` defaults to `false`. When enabled, ordinary Normal reranking can find additional clauses in selected plain-text Resources and attach adjacent eligible passages within the context budget. It requires a reranker, `include.chunks` or `include.ranked_pages`, no time window, and an eligible plain-text Resource slate. It can use an existing index.

PDF passage and page text-unit embeddings are batched within the configured request item and token limits. Retries reuse completed embedding checkpoints whose passage identity and text match; rendered page-image embeddings retain separate checkpoints. This batching does not change cited original text. [Embedding worker](../src/oam/workers/index_source.py) · [Page projections](../src/oam/resources/page_embeddings.py)

### Resource ranking pipeline choices

These settings apply when Normal recall finds eligible Resource pages and the request sets `include.chunks: true` or `include.ranked_pages: true`. Page ranking requires a binding with `image_embeddings` and eligible page embeddings. A suitable generation can be reused when either ranking switch changes.

All configurations start by fusing the available retrieval results, including lexical and vector matches. A stage participates when its switch is on and its model route is active.

| Page ranking | Effective decision stage | Effective reranker stage | What orders the pages |
|---|---|---|---|
| Fused retrieval | Inactive | Inactive | Use the fused page order. |
| Decision model | Active | Inactive | The decision model scores eligible pages and checks PDF applicability. Local PDF text-unit ranking can refine lower-ranked results. |
| Decision model with companion reranker | Active | Active | The decision model supplies the primary order and checks PDF applicability. Companion scores may refine that order. |
| Reranker as primary | Inactive | Active | The reranker orders the retrieved page candidates. |

`resource.page_decision_enabled` defaults to `true`. Decision-model page scoring also needs `models.decision.enabled: true` and a configured decision route. The default binding reads the model ID, endpoint and API key from `DECISION_MODEL`, `DECISION_BASE_URL` and `DECISION_API_KEY`. `resource.page_reranker_enabled` defaults to `false`. To enable it, configure `models.reranker`. The same binding is available for ordinary Normal and Deep candidate reranking outside Resource page search.

For either reranker role, `resource.page_reranker_mode: text` (the default) sends extracted page text. `text_image` sends page text and selected rendered PDF page images and requires `models.reranker.protocol: dashscope_rerank`. With both ranking stages active in `text_image` mode, `resource.pdf_visual_rerank_gate: true` can skip the companion PDF request when the top cited pages sufficiently agree with the image-only ranking. The gate defaults to `false`.

This example configures the reranker as the primary page ranker with PDF image inputs. Use an image-capable embedding endpoint and an index generation built with PDF page embeddings.

```yaml
resource:
  page_decision_enabled: false
  page_reranker_enabled: true
  page_reranker_mode: text_image
models:
  embedding:
    capabilities: [embeddings, image_embeddings]
  reranker:
    protocol: dashscope_rerank
    model_env: RESOURCE_RERANKER_MODEL
    endpoint_env: RESOURCE_RERANKER_BASE_URL
    api_key_env: RESOURCE_RERANKER_API_KEY
```

Set the example environment variables in your deployment environment or secret store. Use the model ID, base URL and API key for your reranker provider.

The independent `resource.plain_text_embedding_opening` setting defaults to `false`. On a new generation, it prepends up to 40 opening words to plain-text passage inputs when the combined text fits the embedding limits. Existing generations keep their recipe. Returned passage text and citations use the original evidence.

## 7. Temporal traversal budgets and request overrides

OAM skips temporal traversal unless the request supplies a time window or OAM infers one from the query. For a search such as “What changed last year?”, `temporal_nodes` caps the number of distinct nodes visited, including the starting facts (seeds). OAM stops early when it runs out of eligible neighbors. Raising an unused limit adds no traversal work.

| Preset | Default | Why we chose it |
| --- | ---: | --- |
| `search.fast.temporal_nodes` | 64 | Fast limits work on routine queries. In an LME-500 replay, all 14 searches that used temporal traversal finished below 64 nodes. Reducing the node limit from 96 to 64 and the result limit per pool from 96 to 88 preserved all 500 answer contexts byte for byte. |
| `search.normal.temporal_nodes` | 200 | Long time windows can connect many facts. In the November 27 BEAM-10M run, 40 of 200 questions used temporal traversal. One reached 200 nodes, so a 100-node limit would have stopped that search earlier. |
| `search.deep.temporal_nodes` | 200 | Deep shares Normal’s traversal limit. In an earlier BEAM-10M comparison, the three searches that reached 200 nodes returned the same answer contexts with the wider 300-node preset. Deep can still retain more evidence through its larger fusion limit (154 vs. 128 candidates) and context budget (16,000 vs. 12,000 tokens). |

Check `diagnostics.temporal_stop` before tuning. `frontier_exhausted` means there was nothing left to expand. `node_budget` means the search reached its limit. In that case, a higher limit can add database reads and change which evidence ranks high enough to enter the answer context. Compare the returned evidence and latency on the same queries. Direct time matches, `max_results` and `context_max_tokens` remain independent of the traversal limit.

This operator override gives Fast the same traversal budget as Normal.

```yaml
search:
  fast:
    temporal_nodes: 200
```

For one recall request, use `"recall_level": "fast", "overrides": {"temporal_nodes": 200}`. The same object accepts other selected-preset fields and shared settings such as `causal_graph` and `fact_source_bodies`. Unspecified fields inherit configuration. Existing validation applies to the merged values, including candidate-cap relationships. Explicit supported nulls clear optional fields. Unknown fields and invalid combinations fail before retrieval I/O. In Fast, the legacy non-null `fast_graph` option takes precedence over `overrides.entity_semantic_graph`. Direct, batch and planned recall preserve overrides; the response reports the effective preset and shared recall settings in `diagnostics.search_config`.

Changing these recall limits preserves existing indexed content.

## 8. Personal evidence candidates

`personal_evidence_candidates` defaults to `0` in `search.fast` and `16` in `search.normal` and `search.deep`. Set it to `0` to disable this additional search for a mode. With `include.chunks` enabled and a query embedding available, the channel retrieves original user passages that support current L1 preferences or experiences. The count is capped by `channel_candidates`, and the passages share the context budget with other evidence.

For one Fast request, enable the channel with `"include": {"chunks": true}, "overrides": {"personal_evidence_candidates": 16}`. For one Normal or Deep request, disable it with `"overrides": {"personal_evidence_candidates": 0}`. When novel passages enter fusion, the recall trace shows a `personal_evidence` arm. This option reuses the existing embedding, stored support and search indexes. [API reference](../docs/api.md#3-retain-and-recall)
