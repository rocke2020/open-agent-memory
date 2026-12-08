# OAM configuration

[Documentation](../docs/README.md) · English · [简体中文](README_CN.md)

## Overview

Use [oam.yaml](oam.yaml) as a short operator override and [defaults.yaml](defaults.yaml) for packaged settings. OAM loads packaged defaults, recursively overlays the discovered operator file, then overlays a separately selected `--config`/`OAM_CONFIG` file when different. Operator discovery selects the first existing `configs/oam.yaml` in the current directory, checkout or installed distribution. Alternate files inherit those site choices. [deploy/oam.yaml](../deploy/oam.yaml) is a sparse container override. Keep credentials and endpoint values in the environment.

Start with [common tasks](#common-operator-tasks), [protocols and reasoning](#model-protocols-and-reasoning), or the [complete field reference](#complete-field-reference). Sections [1–4](#1-graph-expansion-modes) retain retrieval guidance and measured tuning evidence. Sections [5–8](#5-defaults-and-example) cover packing, reranking and overrides. See [operations](../docs/operations.md#1-configuration) for deployment.

### Common operator tasks

1. Select your file with `oam api --config /path/to/operator.yaml` or `OAM_CONFIG=/path/to/operator.yaml oam api`. Explicit `--config` wins. Select the same file for API, standalone workers and maintenance. The CLI loads the current directory's `.env` without replacing inherited process variables.
2. Tune recall under `search.fast`, `search.normal` or `search.deep`. Use `search.default_recall_level` for omitted request modes. Live settings can override the YAML recall mode and three rendered-context budgets. Explicit request options take precedence. Recall-only changes reuse existing indexes. [Inspector operator settings](../docs/memory-web-ui.md#4-manage-retrieval-defaults)
3. Select model routes with `models.vlm`, `models.embedding` and optional `models.reranker`/`models.decision`. Fields ending in `_env` name environment variables. VLM, embedding and reranker require exactly one `model` or `model_env`. Set `model_env: null` when replacing an inherited variable with a literal model.
4. Resource page vectors are enabled by default when the embedding binding supports `image_embeddings`. Use `resource.index_page_embeddings` to override the default. Page and layout projections and the plain-text opening recipe need a suitable fresh generation. Query-time page ranking can reuse a suitable existing generation.
5. Set `index.generation_token_budget` for bounded L1/L2 indexing. Null disables it. Reservations count full text-request UTF-8 bytes plus output ceilings per interaction source/version/generation. Dispatched or uncertain calls keep their reservation. A live single-source claim can release an allowance only after confirming HTTP never started. This conservative admission allowance differs from measured token usage. Profile, embeddings and document Resources are separate.
6. Restart affected API and worker processes after YAML or environment changes. The optional `oam preflight --config /path/to/operator.yaml --json` resolves VLM bindings locally and probes configured embedding, reranking and decision endpoints.

An empty override `{}` inherits prior layers. Mappings merge recursively. Scalar, list and null values replace inherited values. Null works only where schema permits it and does not restore a default. Unknown keys fail validation. Sparse operator files avoid pinning unrelated defaults.

Conversation capture defaults to a fixed window of `ingest.conversation_batching.window_seconds: 180`. Set `ingest.conversation_batching.enabled: true` to select turn-count, idle-time and estimated-token thresholds instead. Saved deployment fields `conversation_batching_<field>` map directly to `ingest.conversation_batching.<field>` and apply when a batch opens; existing batches retain their recorded policy. The switch does not disable capture. [API and saved settings](../docs/api.md#deployment-memory-settings)

### Model protocols and reasoning

The five generative **roles** are extraction, insights, abstract, profile and planner. They share `models.vlm`, which requires an endpoint that accepts both text and images. A non-null `models.reasoning_effort.<role>` enables each role. `none` keeps the role enabled. Null disables it. Extraction/embedding and enabled Insights, abstract and Profile roles must resolve at startup. Disable the corresponding feature switch when disabling one of those optional required roles. Planner defaults to null.

| Protocol | Endpoint environment value | Appended path | Wire format / output ceiling |
| --- | --- | --- | --- |
| `openai_chat` | API base, commonly ending in `/v1` | `/chat/completions` | Chat messages, JSON-object format, workload `max_tokens`. |
| `openai_responses` | API base, commonly ending in `/v1` | `/responses` | Instructions plus typed input, JSON-object format, `store: false`. No output-token ceiling is sent. |
| `anthropic_messages` | Origin/base without duplicate `/v1` | `/v1/messages` | System and Messages content, `anthropic-version: 2023-06-01`, workload `max_tokens`. |

Chat/Responses use Bearer credentials. Messages uses `x-api-key`. URLs must be HTTP(S), with valid ports and no userinfo, query or fragment. Model identifiers pass through unchanged. Operators select compatible providers, protocols and effort levels.

| `models.vlm.reasoning_mode` | Chat | Responses | Messages |
| --- | --- | --- | --- |
| `legacy_chat` (default) | `none` sends `thinking: {type: disabled}` and omits `reasoning_effort`. The `low`, `high` and `max` levels send `thinking: {type: enabled}` plus exact `reasoning_effort`. | Rejected. | Rejected. |
| `effort` | Sends exact `reasoning_effort`, including `none`. Omits `thinking`. | Sends `reasoning: {effort: <level>}`. | Sends `output_config: {effort: <level>}`. `none` is rejected. |
| `provider_default` | Omits `thinking` and `reasoning_effort`. | Omits `reasoning`. | Omits `output_config`. |

`reasoning_split: null` omits the field. Chat sends explicit `true` or `false` unchanged in every reasoning mode. Responses and Messages require `null`. A role still needs non-null effort under `provider_default`, although its level is not sent. Embedding/reranker inherit reasoning fields but require legacy_chat and null split. They send no generation controls.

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

Embedding tokenizer auto selects a recognized Qwen counter, OpenAI cl100k_base, or otherwise o200k_base. Scalar openai/qwen select counters and auto per-input caps of 8,192/32,768. Null uses the general tokenizer. Object form uses the general tokenizer fields. Auto input caps are 8,192 for OpenAI/unknown models and 32,768 for recognized Qwen3/Tencent KinFRA text models. Auto request bounds independently follow model ID: OpenAI gets 300,000 tokens/2,048 items. KinFRA text gets 128 items. Other request bounds remain unset. Positive integers override caps. Null removes that local cap. Ordinary inputs can trim. Resource page search embeds the complete prefixed query and rejects oversize before HTTP. Whole batches reject before HTTP when request bounds are exceeded. Local counters do not prove serving parity.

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

| Key | Allowed type / values | Effective default | Purpose / dependencies |
| --- | --- | --- | --- |
| `resource` | object | mapping | Nested settings. Child fields follow. |
| `resource.generate_abstract` | boolean | `true` | Generate optional abstract metadata in each Resource indexing operation. |
| `resource.asr_endpoint_env` | environment variable name | `VLM_BASE_URL` | DeepSeek ASR base URL, for example `https://api.deepseek.com`. A trailing `/v1` is accepted. |
| `resource.asr_api_key_env` | environment variable name | `VLM_API_KEY` | Worker credential for the ASR endpoint. For a separate transcription provider, set both ASR variable names. In Compose, pass the corresponding values through the service environment of each worker, including an API with an embedded worker. |
| `resource.max_audio_seconds` | integer > 0 | `3600` | Maximum decoded duration per recording. ASR receives clips of up to 120 seconds. |
| `resource.audio_decode_timeout_seconds` | integer > 0 | `60` | Wall-clock limit for probing and decoding an audio original in the worker. |
| `resource.pdf_parser` | `builtin`, `mineru` | `builtin` | Choose how workers extract pages from newly accepted PDF uploads and PDF URLs. |
| `resource.passage_embedding_format` | `plain`, `title_text` | `plain` | Use `title_text` for Resource passages formatted as `title: TITLE &#124; text: PASSAGE`; this changes the index recipe. Set the matching query prefix on the embedding binding. Quoted evidence retains the original text. |
| `resource.plain_text_embedding_opening` | boolean | `false` | For new index generations, add the original document opening to plain-text embedding inputs. |
| `resource.index_page_embeddings` | boolean | `true` with `image_embeddings` | Index derived page vectors. Text-only bindings can explicitly enable plain-text page vectors. Image Resources and PDF page vectors require `image_embeddings`. |
| `resource.pdf_layout_embeddings` | boolean | `false` | Build PDF layout-unit vectors. Requires page embeddings and image_embeddings on a suitable fresh generation. |
| `resource.page_decision_enabled` | boolean | `true` | Use the configured decision model to rank Resource pages in Normal recall. |
| `resource.page_reranker_enabled` | boolean | `false` | Use models.reranker to rank Resource pages. False leaves it available for general Normal/Deep reranking. |
| `resource.page_reranker_mode` | "text", "text_image" | `"text"` | Resource reranker input: text only, or text plus selected PDF page images with DashScope. |
| `resource.pdf_visual_rerank_gate` | boolean | `false` | Defer optional PDF companion reranking until image agreement is checked. |
| `resource.max_output_tokens` | integer > 0 | `4096` | Resource abstracts and vision keep a separate completion budget from learned-memory extraction. |
| `resource.max_bytes` | integer > 0 | `104857600` | Maximum original file size per Resource: 100 MB, combined when there are multiple images. |
| `resource.url_fetch_timeout_seconds` | integer > 0 | `30` | Total URL-fetch deadline, including DNS, connection and body transfer. |
| `resource.pdf_child_timeout_seconds` | integer > 0 | `30` | Per-process deadline for isolated PDF inspection, rendering, and MinerU extraction. |
| `resource.max_pdf_pages` | integer > 0 | `100` | Maximum physical pages accepted in one PDF Resource, including native-text pages. |
| `resource.max_images` | integer > 0 | `20` | Maximum image originals per Resource. The public image upload currently accepts one image. |
| `resource.max_input_pixels_per_image` | integer > 0 | `100000000` | Maximum original image: 100 million pixels, e.g., 10000 x 10000. Larger originals are rejected before full decoding. |
| `resource.max_pixels_per_image` | integer > 0 | `40000000` | Maximum vision copy or rendered PDF page: 40 million pixels, e.g., 8000 x 5000. Larger images are downscaled. |
| `resource.max_total_pixels` | integer > 0 | `250000000` | Maximum total original-image or rendered-PDF pixels per Resource: 250 million. Exceeding this rejects the Resource. For example, 10 photos at 6000 x 4000 use 240 million pixels. 11 exceed the budget. Image-count and file-size limits also apply. |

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
| `api.max_concurrent_requests` | integer > 0 | `10` | Admission limits shared across API replicas. Writes also consume request slots. |
| `api.max_concurrent_writes` | integer > 0 | `6` | Concurrent write admission. Writes also consume request slots. Must be below max_concurrent_requests. |
| `api.max_request_bytes` | integer > 0 | `134217728` | HTTP request-body cap, including upload framing: 128 MB. |

### `chunk` fields

| Key | Allowed type / values | Effective default | Purpose / dependencies |
| --- | --- | --- | --- |
| `chunk` | object | mapping | Nested settings. Child fields follow. |
| `chunk.ingestion` | object | mapping | Split each message or document into nonoverlapping passages before indexing. These limits apply to individual passages and use the local token estimate. |
| `chunk.ingestion.target_estimated_tokens` | integer > 0 | `2048` | Soft packing target. Complete paragraphs/sentences may exceed it within max. |
| `chunk.ingestion.max_estimated_tokens` | integer > 0 | `4096` | Maximum passage size measured with the local token estimate. |
| `chunk.ingestion.previous_context_estimated_tokens` | integer > 0 | `128` | The prior passage's tail is context only. It cannot support a new fact. |

### `extraction` fields

| Key | Allowed type / values | Effective default | Purpose / dependencies |
| --- | --- | --- | --- |
| `extraction` | object | mapping | Nested settings. Child fields follow. |
| `extraction.max_input_tokens` | integer > 0 | `8192` | Shared input ceiling (estimated tokens) for L1 extraction and L2 Insight synthesis/repair. Includes system instructions and the complete serialized input. |
| `extraction.group_max_estimated_output_tokens` | integer > 0 | `4096` | Group planning estimates output as 3 * source tokens + 128 * passage count. Multi-passage groups must fit this estimate and max_input_tokens. Size is not fixed. |
| `extraction.max_output_tokens` | integer > 0 | `64000` | Chat/Messages completion budget, leaving room for reasoning and visible JSON. Responses omits it. This is separate from the group-planning estimate above. |
| `extraction.max_facts_per_group` | integer > 0 | `64` | Maximum extracted facts in one model response, shared by all passages in the group. |
| `extraction.group_max_passages` | integer > 0 | `64` | Adjacent eligible passages within one source share a bounded call by default. This is a passage cap, not a turn count. 1 restores one call per passage. |
| `extraction.reference_max_facts` | integer ≥ 0 | `10` | Existing-memory context is enabled by default. Zero disables it. |
| `extraction.reference_max_input_tokens` | integer > 0 | `2048` | Soft target for proportional reference previews. Complete sentences/clauses may exceed it. max_input_tokens remains the hard limit for the full model request. |

### `search` fields

| Key | Allowed type / values | Effective default | Purpose / dependencies |
| --- | --- | --- | --- |
| `search` | object | mapping | Nested settings. Child fields follow. |
| `search.default_recall_level` | "fast", "normal", "deep" | `"fast"` | Used when recall_level is omitted. Explicit request modes take precedence. |
| `search.max_query_tokens` | integer > 0 | `512` | Per-query limit measured with the local token estimate. |
| `search.max_queries` | integer > 0 | `4` | Maximum queries in a batch or generated decomposition plan. |
| `search.query_concurrency` | integer > 0 | `2` | Parallel searches within one batch request. |
| `search.rrf_k` | integer > 0 | `60` | Rank-fusion denominator offset: each arm contributes weight / (rrf_k + rank). |
| `search.lexical_ranking` | "per_term", "whole_query" | `"whole_query"` | Rank one full-text candidate list in every preset. per_term fuses term lists. |
| `search.resource_document_guidance` | boolean | `false` | In Normal recall with a reranker, add source-focused text Resource candidates and their context. |
| `search.partial_match_gate` | "off", "user_fact_exchange" | `"user_fact_exchange"` | Shared by all recall presets. "off" disables the partial-match filter. In a matched 13-question Fast test, filtering weaker conversation matches with user_fact_exchange reduced rendered context tokens by 34.1% versus "off". user_fact_exchange keeps direct dense, strict lexical, lexical user originals, and the leading lexical memory original with a stored user/assistant role. Other memory matches need a dense user fact in their exchange. Indirect assistant replies use only the first source_seed_results dense hits for both a user fact and its exact cited original. |
| `search.adjacent_user_context` | boolean | `true` | Include eligible neighboring user passages when original chunks are requested. |
| `search.adjacent_user_context_max_chars` | integer > 0 | `1000` | Per-neighbor character cap. Keep the previous passage's tail or the next passage's head. |
| `search.causal_graph` | boolean | `false` | Shared effect-to-cause traversal of up to two hops, including within temporal retrieval. Independent of the selected mode's entity_semantic_graph. |
| `search.fact_source_bodies` | "required", "ranked", "ranked_deduplicated", "assistant_deduplicated" | `"required"` | Shared context packing policy when original chunks are requested. required packs the complete supporting passages with each admitted fact. |
| `search.lexical_ranker` | "bm25", "fts" | `"bm25"` | Rank ordinary full-text matches with owner-local BM25 and positional cover density. Use fts to select cover density alone. |
| `search.fts_rank_weights` | four numbers | `[0.1,0.2,0.4,1.0]` | PostgreSQL ts_rank_cd expects D, C, B, A: content, caption, heading, title. D applies to all indexed units. Current HTML passages may also supply C/B/A. Higher weights favor those structural fields when present. |
| `search.query_entity_boost` | number ≥ 0 ≤ 1 | `0.5` | Supported query entities increase lexical relevance by at most this fraction. Zero skips the stored-name lookup. Names alone never outrank positive relevance. |
| `search.normal_arm_weights` | object | mapping | Normal and deep use these arm weights. Fast uses equal fusion weights. |
| `search.normal_arm_weights.lexical` | number > 0 | `1.0` | Normal/Deep lexical fusion weight. Positive only. Fast uses equal weights. |
| `search.normal_arm_weights.dense` | number > 0 | `1.0` | Normal/Deep dense fusion weight. Positive only. Fast uses equal weights. |
| `search.normal_arm_weights.graph` | number > 0 | `0.1` | Enabled entity_semantic_graph and causal_graph paths automatically feed one combined graph arm. Apply this weight once to the combined graph arm. A low weight still boosts hits corroborated by other arms. 0.1 is a heuristic default, not a validated optimum. |
| `search.normal_arm_weights.temporal` | number > 0 | `1.0` | Normal/Deep temporal fusion weight. Positive only. Fast uses equal weights. |
| `search.graph_seed_min_similarity` | number ≥ 0 ≤ 1 | `0.3` | Only sufficiently similar dense fact hits become graph expansion seeds. |
| `search.graph_seed_max` | integer > 0 | `12` | Maximum sufficiently similar dense fact hits used as graph-expansion seeds. |
| `search.relation_candidates` | integer > 0 | `32` | Maximum graph-arm results after entity, semantic, and causal expansion. |
| `search.entity_candidates_per_entity` | integer > 0 | `200` | Candidate facts examined for each entity shared with a seed. |
| `search.entities_per_seed` | integer > 0 | `8` | Entity keys examined per graph seed. |
| `search.links_per_seed` | integer > 0 | `16` | Cap each semantic direction and causal hop at this many links. |
| `search.temporal_seed_max` | integer > 0 | `10` | Maximum temporal seeds selected before spreading. |
| `search.temporal_coverage_buckets` | integer > 0 | `8` | Spread temporal seeds across the requested time window. |
| `search.temporal_neighbors` | integer > 0 | `10` | Maximum neighbors visited from each temporal node. |
| `search.temporal_semantic_floor` | number ≥ 0 ≤ 1 | `0.1` | Minimum query similarity for a fact reached through temporal links. |
| `search.ann_scan_max_tuples` | integer > 0 | `20000` | Upper bound on tuples visited by strict-order iterative ANN scans at recall time. |
| `search.fast` | object | mapping | Fast retrieval preset. Direct retrieval, equal fusion weights and no model reranking. |
| `search.fast.context_max_tokens` | integer > 0 | `8000` | Complete rendered evidence ceiling, counted with fixed local o200k_base. |
| `search.fast.entity_semantic_graph` | "off", "light", "full" | `"off"` | off disables entity/semantic expansion. Light expands entities/aliases. Full adds semantic links. Direct dense retrieval remains enabled. |
| `search.fast.channel_candidates` | integer > 0 | `64` | Maximum candidates per retrieval channel. |
| `search.fast.personal_evidence_candidates` | integer ≥ 0 | `0` | Extra user-original evidence channel backed by active L1 preferences/experiences. 0 disables. Effective cap is channel_candidates. Requires chunks and query embedding. |
| `search.fast.fused_candidates` | integer > 0 | `128` | Maximum fusion output. Must cover max_results and non-null rerank_candidates. |
| `search.fast.temporal_nodes` | integer > 0 | `64` | Traversal budget including seeds, independently of result-pool caps. |
| `search.fast.source_seed_results` | integer > 0 | `36` | Cap on fact/original seeds, recovered user originals and bounded dense exchange witnesses. |
| `search.fast.max_results` | integer > 0 | `88` | Independent learned-text/original-text pool caps. Combined response may reach twice this value. |
| `search.normal` | object | mapping | Nested settings. Child fields follow. |
| `search.normal.context_max_tokens` | integer > 0 | `16000` | Complete rendered evidence ceiling, counted with fixed local o200k_base. |
| `search.normal.entity_semantic_graph` | "off", "light", "full" | `"light"` | off disables entity/semantic expansion. Light expands entities/aliases. Full adds semantic links. Direct dense retrieval remains enabled. |
| `search.normal.channel_candidates` | integer > 0 | `64` | Maximum candidates per retrieval channel. |
| `search.normal.personal_evidence_candidates` | integer ≥ 0 | `0` | Extra user-original evidence channel backed by active L1 preferences/experiences. 0 disables. Effective cap is channel_candidates. Requires chunks and query embedding. |
| `search.normal.fused_candidates` | integer > 0 | `128` | Maximum fusion output. Must cover max_results and non-null rerank_candidates. |
| `search.normal.temporal_nodes` | integer > 0 | `200` | Traversal budget including seeds, independently of result-pool caps. |
| `search.normal.source_seed_results` | integer > 0 | `36` | Cap on fact/original seeds, recovered user originals and bounded dense exchange witnesses. |
| `search.normal.max_results` | integer > 0 | `128` | Independent learned-text/original-text pool caps. Combined response may reach twice this value. |
| `search.normal.rerank_candidates` | integer > 0 or null | `48` | Optional model input cap. Null sends full bounded fused list. Must not exceed fused_candidates. |
| `search.deep` | object | mapping | Nested settings. Child fields follow. |
| `search.deep.context_max_tokens` | integer > 0 | `24000` | Complete rendered evidence ceiling, counted with fixed local o200k_base. |
| `search.deep.entity_semantic_graph` | "off", "light", "full" | `"light"` | off disables entity/semantic expansion. Light expands entities/aliases. Full adds semantic links. Direct dense retrieval remains enabled. |
| `search.deep.channel_candidates` | integer > 0 | `64` | Maximum candidates per retrieval channel. |
| `search.deep.personal_evidence_candidates` | integer ≥ 0 | `0` | Extra user-original evidence channel backed by active L1 preferences/experiences. 0 disables. Effective cap is channel_candidates. Requires chunks and query embedding. |
| `search.deep.fused_candidates` | integer > 0 | `154` | Maximum fusion output. Must cover max_results and non-null rerank_candidates. |
| `search.deep.temporal_nodes` | integer > 0 | `300` | Traversal budget including seeds, independently of result-pool caps. |
| `search.deep.source_seed_results` | integer > 0 | `36` | Cap on fact/original seeds, recovered user originals and bounded dense exchange witnesses. |
| `search.deep.max_results` | integer > 0 | `154` | Independent learned-text/original-text pool caps. Combined response may reach twice this value. |
| `search.deep.rerank_candidates` | integer > 0 or null | `48` | Optional model input cap. Null sends full bounded fused list. Must not exceed fused_candidates. |

### `index` fields

| Key | Allowed type / values | Effective default | Purpose / dependencies |
| --- | --- | --- | --- |
| `index` | object | mapping | Nested settings. Child fields follow. |
| `index.enable_causal_graph` | boolean | `false` | Extract and store explicit causal links. search.causal_graph controls recall separately. |
| `index.insights_enabled` | boolean | `true` | L2 Insight synthesis is independently configurable. Profile may consume L2 when enabled. |
| `index.generation_token_budget` | integer > 0 or null | `null` | Optional per-interaction-source/version/generation allowance for L1 and L2 together. Reservations use full text-request UTF-8 bytes plus the output ceiling. Dispatched/uncertain calls retain their allowance, while confirmed non-dispatch can release it. Profile, embeddings and document Resources are separate. Null leaves the guard disabled. |
| `index.insight_consolidation_delay_hours` | number > 0 | `24.0` | Delay in hours from completed source indexing to newly queued L2 consolidation. |
| `index.insight_generation_concurrency` | integer > 0 | `1` | Parallel independent Insight groups within one owned consolidation job. |
| `index.insight_seed_policy` | "related", "source" | `"related"` | Related groups preserve cosine clustering. Source batches protect ranked targets per seed. |
| `index.insight_source_batch` | object or null | `null` | Optional source-batch-only seed, full-input token and combined target caps. Set all three together: {seed_max: 32, input_max_tokens: 32768, target_max: 64}. Null preserves the shared limits below. Per-seed target lookup keeps its own cap. |
| `index.insight_source_batch.seed_max` | integer > 0 ≤ 64 | required when parent is configured | Source-policy L2 seed cap, 1–64. |
| `index.insight_source_batch.input_max_tokens` | integer > 0 | required when parent is configured | Source-policy full L2 input ceiling. Leaves L1 limits unchanged. |
| `index.insight_source_batch.target_max` | integer > 0 ≤ 128 | required when parent is configured | Source-policy combined L2 target cap, 1–128. Individual target lookups retain their own caps. |
| `index.insight_seed_max` | integer > 0 ≤ 64 | `8` | L2 input uses extraction.max_input_tokens above, shared with L1 extraction. Maximum related new facts and existing complete Insight bodies per L2 request. |
| `index.insight_candidate_max` | integer > 0 ≤ 64 | `8` | Maximum existing complete Insight bodies proposed per L2 request. |
| `index.insight_max_output_tokens` | integer ≥ 1024 | `64000` | Dedicated L2 completion ceiling, including provider reasoning tokens. |
| `index.embedding_dimensions` | integer > 0 ≤ 2000 | `1024` | Vector length required from the embedding model. Must match the database schema. |
| `index.semantic_link_min_similarity` | number ≥ 0 ≤ 1 | `0.7` | Create index-time semantic links only above this cosine similarity. |
| `index.semantic_link_max_neighbors` | integer > 0 | `20` | Maximum outgoing semantic neighbors stored per fact, including existing links. |
| `index.semantic_link_ann_scan_max_tuples` | integer > 0 | `20000` | Maximum tuples visited by each strict-order ANN scan for index-time semantic links. |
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
| `recall.turn_deadline_seconds` | number > 0 | `10.0` | Shared trusted-turn deadline. The mode deadline also applies to each request. |
| `recall.fast_deadline_seconds` | number > 0 | `3.0` | Maximum fast-search duration. Caller and trusted-turn deadlines may shorten it. |
| `recall.normal_deadline_seconds` | number > 0 | `5.0` | Maximum normal-search duration. Caller and trusted-turn deadlines may shorten it. |
| `recall.deep_deadline_seconds` | number > 0 | `5.0` | Maximum deep-search duration. Caller and trusted-turn deadlines may shorten it. |

### `profile` fields

| Key | Allowed type / values | Effective default | Purpose / dependencies |
| --- | --- | --- | --- |
| `profile` | object | mapping | Nested settings. Child fields follow. |
| `profile.enabled` | boolean | `true` | Enable Profile generation and its required role. |
| `profile.refresh_mode` | `incremental` or `full` | `incremental` | Ordinary automatic refresh mode for all users. |
| `profile.refresh_after_consolidation` | boolean | `true` | Refresh changed eligible inputs after required indexing/Insights settle; mutually exclusive with `refresh_cron`. |
| `profile.refresh_cron` | five-field UTC cron string or null | `null` | Ordinary automatic schedule; unchanged or blank inputs cause no generation. |
| `profile.full_refresh_cron` | five-field UTC cron string or null | `null` | Independent full schedule using successful full-publication time; can accompany either ordinary trigger. |
| `profile.min_refresh_interval_seconds` | integer ≥ 0 | `86400` | Global minimum automatic interval; explicit refresh bypasses it. Zero removes the interval without disabling an enabled trigger. |
| `profile.schedule_poll_seconds` | integer ≥ 1 ≤ 3600 | `30` | Worker discovery cadence for all existing and new users; settled indexing triggers incremental refresh by default. |
| `profile.schedule_batch_size` | integer ≥ 1 ≤ 1000 | `100` | Maximum unpaused Profiles of active users discovered per batch. |
| `profile.max_input_tokens` | integer > 0 | `49152` | Complete input budget counted with the configured tokenizer. |
| `profile.max_memory_tokens` | integer > 0 | `32768` | Selected memory evidence and provenance, separate from instructions and exact fields. |
| `profile.max_response_tokens` | integer > 0 | `18000` | Stored Profile content budget for read/unchanged responses, using the local token estimate. |
| `profile.max_content_bytes` | integer > 0 | `16384` | Maximum accepted UTF-8 Profile content: 16 KB. Separate from the model's token cap. |
| `profile.max_output_tokens` | integer > 0 | `4096` | Completion-token cap for Profile refresh generation. |
| `profile.attempt_timeout_seconds` | number > 0 | `180.0` | Per-call generation timeout for Profile refresh, overriding model.attempt_timeout_seconds. |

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
| `retry.max_attempts` | integer > 0 | `3` | Total durable work attempts, including the first attempt. Not extra retries per model call. |

### `worker` fields

| Key | Allowed type / values | Effective default | Purpose / dependencies |
| --- | --- | --- | --- |
| `worker` | object | mapping | Nested settings. Child fields follow. |
| `worker.embedded_enabled` | boolean | `true` | Run a worker inside the API process when enabled. |
| `worker.max_tasks` | integer > 0 | `10` | Limit running work items separately from simultaneous model calls. |
| `worker.claim_semantic_links` | boolean | `true` | Closed imports can hold queued semantic work until their declared facts are ready. |

### `lease` fields

| Key | Allowed type / values | Effective default | Purpose / dependencies |
| --- | --- | --- | --- |
| `lease` | object | mapping | Nested settings. Child fields follow. |
| `lease.seconds` | integer > 0 | `90` | Work-claim lifetime unless renewed by worker heartbeats. |
| `lease.heartbeat_seconds` | integer > 0 | `20` | Interval between worker claim renewals. |
| `lease.shutdown_seconds` | integer > 0 | `90` | Time to wait for in-flight tasks during worker shutdown. |

### `database` fields

| Key | Allowed type / values | Effective default | Purpose / dependencies |
| --- | --- | --- | --- |
| `database` | object | mapping | Nested settings. Child fields follow. |
| `database.migration_dsn_env` | string length ≥ 1 | `"OAM_MIGRATION_DSN"` | Environment-variable names holding DSNs for schema migrations and API access. |
| `database.api_dsn_env` | string length ≥ 1 | `"OAM_API_DSN"` | Environment-variable name holding API database DSN. |
| `database.worker_queue_dsn_env` | string length ≥ 1 | `"OAM_WORKER_QUEUE_DSN"` | Worker queue admission and content access use separate database roles. |
| `database.worker_content_dsn_env` | string length ≥ 1 | `"OAM_WORKER_CONTENT_DSN"` | Environment-variable name holding worker content-role DSN. |
| `database.api_pool_max` | integer > 0 | `10` | Maximum PostgreSQL connections in each API process's pool, not across the deployment. |
| `database.worker_pool_max` | integer > 0 | `10` | Per-worker queue/content pool capacity. Worker pools use separate database roles. |
| `database.pool_min_size` | integer > 0 | `1` | Minimum connections kept by each process-local pool. |
| `database.pool_acquire_timeout_seconds` | number > 0 | `5.0` | Maximum time a long-lived process waits for a pooled PostgreSQL connection. |
| `database.indexing_concurrency` | integer > 0 | `4` | Limit indexing database transactions across replicas. |
| `database.vector_index_mode` | "small", "large", "growing" | `"small"` | Physical vector policy: small=shared HNSW, large=per-user HNSW, growing=provision per-user HNSW after the row threshold. Never changes extraction identity. |
| `database.vector_index_min_rows` | integer > 0 | `10000` | Initial provisioning policy, not a measured performance crossover. |
| `database.vector_index_poll_seconds` | integer > 0 | `900` | Privileged vector-index maintenance interval. Content roles cannot run DDL. |

### `auth` fields

| Key | Allowed type / values | Effective default | Purpose / dependencies |
| --- | --- | --- | --- |
| `auth` | object | mapping | Nested settings. Child fields follow. |
| `auth.mode` | "dev", "api_key", "trusted" or null | `null` | Authentication mode: dev, api_key or trusted. Null selects from root-key/bootstrap state. |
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
| `ingest.conversation_batching.max_estimated_tokens` | integer > 0 | `100000` | Estimated token count that triggers a threshold batch. |

### `queue` fields

| Key | Allowed type / values | Effective default | Purpose / dependencies |
| --- | --- | --- | --- |
| `queue` | object | mapping | Nested settings. Child fields follow. |
| `queue.max_pending_per_user` | integer > 0 | `1000` | Pending root work per user, shared across replicas. Dependent child work is not counted. |

### `provider` fields

| Key | Allowed type / values | Effective default | Purpose / dependencies |
| --- | --- | --- | --- |
| `provider` | object | mapping | Nested settings. Child fields follow. |
| `provider.llm_concurrency` | integer > 0 | `32` | Simultaneous generative model calls admitted across replicas. |
| `provider.embedding_concurrency` | integer > 0 | `8` | Simultaneous embedding calls admitted across replicas. |
| `provider.embedding_search_reserved` | integer ≥ 0 | `0` | Keep this many embedding permits available to foreground search. |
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
| `models.vlm.protocol` | "openai_chat", "openai_responses", "anthropic_messages" | `"openai_chat"` | Generative protocol: openai_chat, openai_responses or anthropic_messages. |
| `models.vlm.reasoning_split` | boolean or null | `null` | Chat-only extension: null omits it. True and false are sent exactly. |
| `models.vlm.reasoning_mode` | "legacy_chat", "effort", "provider_default" | `"legacy_chat"` | legacy_chat preserves existing requests. Effort sends protocol-native effort. Provider_default omits controls. |
| `models.vlm.model` | string length ≥ 1 or null | `null` | Literal provider model identifier. Exactly one model/model_env required. Clear inherited model_env with null. |
| `models.vlm.model_env` | string length ≥ 1 or null | `"VLM_MODEL"` | Environment variable holding the shared generative model identifier. |
| `models.vlm.endpoint_env` | string length ≥ 1 | `"VLM_BASE_URL"` | Environment variable holding the protocol base URL. See docs/operations.md for path rules. |
| `models.vlm.api_key_env` | string length ≥ 1 or null | `"VLM_API_KEY"` | Environment variable holding the API credential. |
| `models.reasoning_effort` | object | mapping | Role effort. Null disables the role. Its wire meaning depends on reasoning_mode. |
| `models.reasoning_effort.extraction` | "none", "low", "high", "max" or null | `"low"` | Enable extraction with none/low/high/max, or disable with null. Wire behavior follows VLM reasoning_mode. |
| `models.reasoning_effort.insights` | "none", "low", "high", "max" or null | `"low"` | Enable insights with none/low/high/max, or disable with null. Wire behavior follows VLM reasoning_mode. |
| `models.reasoning_effort.abstract` | "none", "low", "high", "max" or null | `"low"` | Enable abstract with none/low/high/max, or disable with null. Wire behavior follows VLM reasoning_mode. |
| `models.reasoning_effort.profile` | "none", "low", "high", "max" or null | `"low"` | Enable profile with none/low/high/max, or disable with null. Wire behavior follows VLM reasoning_mode. |
| `models.reasoning_effort.planner` | "none", "low", "high", "max" or null | `null` | Enable planner with none/low/high/max, or disable with null. Wire behavior follows VLM reasoning_mode. |
| `models.embedding` | object or null | mapping | OpenAI-compatible embedding binding. OAM appends `/embeddings` to the base URL. |
| `models.embedding.model` | string length ≥ 1 or null | `null` | Literal provider model identifier. Exactly one model/model_env required. Clear inherited model_env with null. |
| `models.embedding.model_env` | string length ≥ 1 or null | `"OAM_EMBEDDING_MODEL"` | Environment-variable name holding provider model identifier. Mutually exclusive with model. |
| `models.embedding.endpoint_env` | string length ≥ 1 | `"OAM_EMBEDDING_URL"` | Environment-variable name holding HTTP(S) base URL. Protocol paths are appended as described above. |
| `models.embedding.api_key_env` | string length ≥ 1 or null | `"OAM_EMBEDDING_KEY"` | Credential variable name. Null omits credentials, otherwise value must resolve nonblank. |
| `models.embedding.capabilities` | capability list | `["embeddings"]` | Use `[embeddings, image_embeddings]` to enable PNG inputs in the same vector space. Dimensions must match `index.embedding_dimensions`. |
| `models.embedding.query_prefix` | string | `""` | Optional query-only encoder instruction, including syntax and trailing separator. |
| `models.embedding.tokenizer` | object or "auto", "openai", "qwen" or null | `"auto"` | auto selects the model profile. Scalar presets are openai (8192) and qwen (32768). A tokenizer object selects a local counter. Null retains the general counter. |
| `models.embedding.tokenizer.type` | "oam-unicode-quarter-v1", "o200k_base", "cl100k_base", "tokenizer_json" | required when parent is configured | Local counter: named vocabulary, Unicode-quarter estimate, or local tokenizer_json asset. |
| `models.embedding.tokenizer.file_env` | string length ≥ 1 or null | `null` (when parent is configured) | Variable containing local tokenizer JSON path. Required exactly for tokenizer_json, forbidden otherwise. |
| `models.embedding.tokenizer.add_special_tokens` | boolean | `false` (when parent is configured) | Include special tokens only for tokenizer_json. Named counters require false. |
| `models.embedding.max_input_tokens` | integer > 0 or "auto" or null | `"auto"` | Input auto follows a scalar preset first, otherwise the recognized model ID. Request auto always follows the model ID, independently of the scalar preset. Strict positive integers override each bound. Ordinary inputs may trim. Resource page search submits its complete prefixed query. Whole-batch bounds reject before HTTP. Unknown request bounds and explicit null do not add a local bound. auto: OpenAI 8192. Qwen3 32768. Tencent KinFRA text 32768. Unknown model 8192. |
| `models.embedding.max_request_tokens` | integer > 0 or "auto" or null | `"auto"` | auto: OpenAI 300000. All other models have no additional local request-token cap. |
| `models.embedding.max_request_items` | integer > 0 or "auto" or null | `"auto"` | auto: OpenAI 2048. Tencent KinFRA text 128. All others have no additional local item cap. |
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

For EmbeddingGemma 2, use a 768-dimensional compatible index and enable both embedding capabilities to index pixels by default. Configure `resource.passage_embedding_format: title_text` and `models.embedding.query_prefix: "task: search result | query: "`. Configure `models.embedding.tokenizer` for the served checkpoint and `max_input_tokens` for the actual server limit. The Resource worker sends a text batch or one PNG message per request.

Configure `models.embedding.capabilities` for the embedding formats your provider supports. Resource `text_image` requires a DashScope reranker even when the page switch is false. PDF page/layout vectors require image-capable embeddings. Ordinary PDF passage search also works with text-only embeddings.

Bounded generation budgeting requires an enforceable output ceiling and rejects Responses generation, whose current wire path omits that ceiling. The source operation pins its limit. Changing YAML does not redefine existing source-operation budgets. Budget refusals preserve completed checkpoints.

Authentication dev mode is for loopback-only development. Api_key validates database-backed credentials. Trusted accepts gateway identity headers. Null chooses from root-key/bootstrap/database state and does not silently downgrade an existing keyed database. Rootless trusted mode is local. Nonlocal trusted startup requires an active root key. See [bootstrap and authentication](../docs/operations.md#3-bootstrap-and-credentials) for administrative setup.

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

Basic direct dense semantic search is always enabled in `fast`, `normal` and `deep`, independently of the graph expansion settings. Semantic-link expansion is an optional additional retrieval step: it can recover useful indirect evidence, but a fact can resemble a seed without answering the original query and introduce nearby-topic noise.

`search.fast.entity_semantic_graph`, `search.normal.entity_semantic_graph` and `search.deep.entity_semantic_graph` select entity and semantic expansion independently for each recall mode:

| `entity_semantic_graph` value | Entity and alias expansion | Stored semantic-link expansion |
|---|---|---|
| `"off"` | Disabled | Disabled |
| `light` | Enabled | Disabled |
| `full` | Enabled | Enabled |

Entity graph expansion finds other facts sharing a stored entity ID with a retrieved fact, including supported aliases of that entity. The per-mode key is `entity_semantic_graph`; unknown keys are rejected.

Entity and semantic expansion are therefore configurable, rather than always required together. Quote `"off"` in YAML. Setting `entity_semantic_graph: "off"` preserves direct dense retrieval, lexical retrieval and its configured entity-name boost, and temporal retrieval when a time window applies.

The fast-only request field `fast_graph` can override the configured selection: `true` selects `light`, `false` selects `"off"`, and omission or null inherits the YAML value. It does not override causal traversal. See the [recall API](../docs/api.md#recall).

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

Recall follows outgoing causal paths for up to two hops. The shared `search.causal_graph` switch also controls causal edges used in temporal retrieval. Disabling it preserves ordinary temporal links and date handling.

These switches are independent. `entity_semantic_graph: "off"` with `causal_graph: true` enables causal-only graph expansion. Enabling causal indexing does not enable causal recall, and enabling causal recall does not create missing links. Recall can consume previously stored causal links even while causal indexing is disabled. Changing only recall switches requires no reindexing; changing the indexing switch changes the extraction recipe and does not retroactively populate old facts.

With causal indexing disabled, extraction retains supported facts, entities, temporal annotations, explicit reasons in text and state updates, while discarding structured `caused_by` values.

## 3. Graph fusion weight

`search.normal_arm_weights.graph` weights the combined graph arm during Normal and Deep rank fusion. Entity, semantic and causal neighbors that are enabled contribute to this one arm; they do not receive three separate fusion votes. The weight does not enable any expansion path.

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

Fast, Normal and Deep use the following numeric presets. If a request omits `recall_level`, the API uses the saved operator override for the default mode when present and otherwise uses `search.default_recall_level` from YAML. The canonical YAML sets it to `fast`. An explicit `recall_level` takes precedence. Saved operator budgets likewise override the YAML context ceilings unless the request provides its own budget. Each context ceiling counts the complete rendered evidence. A complete group that exceeds the remaining budget is skipped, and smaller later groups can still fit.

| Mode | Context tokens | Channel candidates | Fused candidates | Temporal nodes | Source seeds | Results per pool |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Fast | 8,000 | 64 | 128 | 64 | 36 | 88 |
| Normal | 16,000 | 64 | 128 | 200 | 36 | 128 |
| Deep | 24,000 | 64 | 154 | 300 | 36 | 154 |

The canonical direct-recall deadlines are 3 seconds for Fast and 5 seconds for Normal and Deep. Batch and planned recall split one selected context total across their child searches. Valid numeric preset overrides in operator YAML take precedence over the defaults. Recall-only preset changes preserve the indexed generation. [Operator configuration](../docs/operations.md#1-configuration)

The November 19 BEAM-10M run used the former Normal 24k recipe with FTS ranking. The November 27 evaluation used a 12,000-token cap and an experimental source recovery step in the evaluation harness. Each score applies to its recorded configuration. [BEAM-10M evaluation settings](../docs/benchmarks.md#3-beam-10m)

Normal and Deep enable entity expansion by default. Fast uses its direct retrieval path.

| Mode | `entity_semantic_graph` | `causal_graph` | Enabled graph expansion |
|---|---|---|---|
| `fast` | `"off"` | `false` | None, unless overridden by the request. |
| `normal` | `light` | `false` | Entity and alias only. |
| `deep` | `light` | `false` | Entity and alias only. |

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
    entity_semantic_graph: light
  deep:
    entity_semantic_graph: light
```

Normal and Deep use entity and alias expansion with a graph fusion weight of `0.1`. Semantic-link expansion, causal traversal and causal extraction are disabled. Basic direct dense semantic search is always enabled in all three modes. To disable graph expansion for a mode, use `entity_semantic_graph: "off"` for that mode and `search.causal_graph: false` for all three modes.

Recall diagnostics report the selected `entity_semantic_graph` value as `graph`, alongside `causal_graph` and `executed_arms`; inspect them to distinguish a configured path from an arm that actually ran. Implementation references: [recall service](../src/oam/retrieval/service.py), [graph repository](../src/oam/retrieval/repository.py), [semantic-link construction](../src/oam/indexing/links.py), [extraction](../src/oam/indexing/extraction.py) and [configuration schema](../src/oam/config.py).

### 5.1. Partial-match gate

Fast, Normal and Deep share `search.partial_match_gate`. The default `user_fact_exchange` filters weaker conversation matches before context assembly. The value `"off"` disables that filter. Both values are available in any recall mode. Use `overrides.partial_match_gate` to select a value for a single request. [Default configuration](defaults.yaml)

Suppose the query is “Did I pay for the workshop?” A lower-ranked assistant reply about registration can match the word “workshop.” If the reply has only a partial lexical match and dense retrieval found no fact citing the exact preceding user message in the same conversation revision, the gate can drop it. This leaves room for payment evidence. Filtering a derived fact can also save the space its required source passages would occupy.

An indirectly matched assistant original can qualify through the exchange when the bounded dense results contain both the user-backed fact and the exact user passage it cites. Direct dense and strict lexical hits, directly retrieved lexical user originals, and the first eligible lexical conversation original can pass independently. The context budget and required support rules still apply. [Local evidence logic](../src/oam/retrieval/local_context.py) · [Recall selection](../src/oam/retrieval/service.py)

In an earlier matched 13-question Fast comparison, enabling it reduced rendered context tokens by 34.1% and retained 12 of 16 tracked evidence passages, up from 9 of 16. Mean retrieval latency was roughly the same at 410 ms with the gate enabled and 412 ms with it off. For an individual request, check `diagnostics.local_context.gate_status` and `diagnostics.local_context.filtered_roots` to see whether the gate ran and how many candidates it removed.

## 6. Source bodies and reranking

Fast, Normal and Deep share `search.fact_source_bodies`. Use `overrides.fact_source_bodies` to choose a policy for one request. `required` is the default and includes each admitted fact's complete source bodies when chunks are enabled. `ranked` validates the same complete persisted sources and retains complete facts, genuine citation quotes and provenance, but full bodies must compete as standalone eligible original roots after existing recovery and local selection. Citation-owner expansion, source-only detail and attached optional neighbors do not independently insert bodies. Complete Insight groups retain their required support. With `include.chunks: false`, recall omits full originals regardless of this setting. Deduplication uses complete validated support.

All three modes accept the experimental `fact_source_bodies: assistant_deduplicated` policy. It completes ordinary required admission, lifecycle checks and token trimming first, then removes only nontruncated assistant-supported facts that have an exact complete selected source with identical time evidence and no retrieval path on the fact. Every original, user/mixed/unknown-supported fact and required Insight member remains. It preserves admission and item order, adds no replacement roots, and falls back to the full required rendering if exact tokens grow. Removed fact IDs appear in `diagnostics.context_budget.assistant_deduplicated_fact_ids`; this experimental policy has no general accuracy guarantee.

The additional experimental value `ranked_deduplicated` uses the same ranked admission and replaces an ordinary fact with its complete selected original only when its exact source locator and unique quotes validate, all time evidence matches, and the fact carries no retrieval path. Excerpts and truncated originals cannot replace facts. The original keeps its existing source-group relevance position and complete text; unmatched facts and required Insight support remain. Deduplication frees rendered-token space but reserves the original learned/original pool slots. `diagnostics.context_budget.source_deduplicated_fact_ids` records replaced facts. This policy has no measured accuracy guarantee.

Normal and Deep can use an optional `models.reranker` with the `rerank` capability to score fused candidate texts before context assembly. Their per-preset `rerank_candidates` values both default to 48. A null cap sends the full bounded fused list. Keep the model binding null to use fused relevance order. Fast skips model reranking. Reranker candidate limits belong to Normal and Deep.

Resource page projections require a fresh eligible index generation. Whole-text projections use the configured embedding input limit. Longer text remains searchable through its original indexed passages. PDF page projections and their optional layout units require the `image_embeddings` capability on the same embedding binding. A text-only embedding binding keeps ordinary PDF passage search.

Page search embeds the complete query, including the configured embedding prefix. Size the embedding input allowance for these requests. When an oversized query cannot be embedded, `allow_partial: true` can preserve lexical recall with an embedding degradation diagnostic.

In v0.3.0, `search.resource_document_guidance` defaults to `false`. When enabled, Normal recall can find additional clauses within selected plain-text Resources, then attach adjacent eligible passages within the context budget. The guided path requires a reranker, requested chunks and no time window. Its candidate list must consist of eligible plain-text Resource passages. This retrieval setting can use an existing index.

PDF passage and page text-unit embeddings are batched within the configured request item and token limits. Retries reuse completed embedding checkpoints whose passage identity and text match; rendered page-image embeddings retain separate checkpoints. This batching does not change cited original text. [Embedding worker](../src/oam/workers/index_source.py) · [Page projections](../src/oam/resources/page_embeddings.py)

### Resource ranking pipeline choices

These settings apply when Normal recall finds eligible Resource pages and the request sets `include.chunks: true` or `include.ranked_pages: true`. Use an index generation built with page embeddings. You can reuse a page-enabled generation when changing either ranking switch. Text-only bindings can index Markdown pages when `resource.index_page_embeddings` is explicitly enabled. PDF page embeddings require the `image_embeddings` capability on `models.embedding`.

All configurations start by fusing the available retrieval results, including lexical and vector matches. Set both switches below to `false` to use the fused order directly for page candidates.

| Model-based page ranking | `resource.page_decision_enabled` | `resource.page_reranker_enabled` | What orders the pages |
|---|---|---|---|
| Decision model | `true` | `false` | The configured decision model scores eligible pages and checks PDF applicability. Local PDF text-unit ranking can refine lower-ranked results. |
| Decision model with companion reranker | `true` | `true` | The decision model supplies the primary order and checks PDF applicability. The configured reranker can refine the ordering in a second stage. |
| Reranker as primary | `false` | `true` | The configured reranker orders the retrieved page candidates. |

`resource.page_decision_enabled` defaults to `true`. Decision-model page scoring also needs `models.decision.enabled: true` and a configured decision route. The default binding reads the model ID, endpoint and API key from `DECISION_MODEL`, `DECISION_BASE_URL` and `DECISION_API_KEY`. `resource.page_reranker_enabled` defaults to `false`. To enable it, configure `models.reranker`. The same binding is available for ordinary Normal and Deep candidate reranking outside Resource page search.

For either reranker role, `resource.page_reranker_mode: text` (the default) sends extracted page text. `text_image` sends page text and selected rendered PDF page images and requires `models.reranker.protocol: dashscope_rerank`. With both ranking stages active in `text_image` mode, `resource.pdf_visual_rerank_gate: true` can skip the companion PDF request when the top cited pages sufficiently agree with the image-only ranking. The gate defaults to `false`.

This example configures the reranker as the primary page ranker with PDF image inputs. Use an image-capable embedding endpoint and an index generation built with PDF page embeddings.

```yaml
resource:
  index_page_embeddings: true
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

The independent `resource.plain_text_embedding_opening` setting defaults to `false`. It selects whether a newly initialized index embeds each plain-text passage with the first 40 words of its document. Existing indexes retain their admitted recipe when the runtime setting changes. Enable the setting on a fresh index after upgrading the API and every worker that processes its sources. Returned passage text and citations continue to use original evidence.

## 7. Temporal traversal budgets and request overrides

Fast, Normal and Deep are configurable presets. `search.fast.temporal_nodes`, `search.normal.temporal_nodes` and `search.deep.temporal_nodes` default to 64, 200 and 300. Each positive traversal budget counts seeds and subsequently visited nodes. Direct temporal matches and final result pools have separate admission. `max_results` does not clamp this budget.

To give fast the same traversal budget as the normal default, use this operator override:

```yaml
search:
  fast:
    temporal_nodes: 200
```

For one recall request, use `"recall_level": "fast", "overrides": {"temporal_nodes": 200}`. The same object accepts other selected-preset fields and shared settings such as `causal_graph` and `fact_source_bodies`. Unspecified fields inherit configuration. Existing validation applies to the merged values, including candidate-cap relationships. Explicit supported nulls clear optional fields. Unknown fields and invalid combinations fail before retrieval I/O. In Fast, the legacy non-null `fast_graph` option takes precedence over `overrides.entity_semantic_graph`. Direct, batch and planned recall preserve overrides; the response reports the effective preset and shared recall settings in `diagnostics.search_config`.

Each preset owns its temporal traversal budget independently of its result limits. Changing these recall limits preserves existing indexed content.

## 8. Personal evidence candidates

Set `personal_evidence_candidates` in `search.fast`, `search.normal` or `search.deep` to a positive count to search user passages backed by active L1 preferences and experiences. The default is zero. The count is capped by `channel_candidates`, and search runs the additional channel when `include.chunks` is true and the query embedding is available. The returned passages compete under the selected mode's ordinary context budget.

For one recall request, set `"include": {"chunks": true}, "overrides": {"personal_evidence_candidates": 16}`. When novel passages enter fusion, the recall trace shows a `personal_evidence` arm. This option reuses the existing embedding, stored support and search indexes. [API reference](../docs/api.md#3-retain-and-recall)
