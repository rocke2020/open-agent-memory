# OAM 配置

[中文文档](../docs/zh/README.md) · [English](README.md) · 简体中文

## 概述

从[内置默认值](defaults.yaml)开始，通过环境变量设置凭据、端点和常用部署选项。其他设置可通过 [oam.yaml](oam.yaml) 自定义。OAM 先加载内置默认值，再应用发现的运维文件，然后应用通过 `--config` 或 `OAM_CONFIG` 另行选择的文件。OAM 依次在当前目录、源码检出目录和安装包中查找，选用第一份存在的 `configs/oam.yaml`。非空的[部署环境变量](#部署环境变量覆盖)优先于两层 YAML 中对应的字段。

可从[常见运维任务](#常见运维任务)、[生成协议与推理语义](#生成协议与推理语义)或[完整字段参考](#完整字段参考)开始阅读。[第 1–4 节](#1-图扩展模式)解释检索行为和调优实测结果，[第 5–8 节](#5-默认值与示例)介绍上下文组装、重排和请求覆盖。部署见[运维文档](../docs/zh/operations.md#1-配置)。

### 常见运维任务

1. 使用 `oam api --config /path/to/operator.yaml` 或 `OAM_CONFIG=/path/to/operator.yaml oam api` 选择配置。显式的 `--config` 优先。API、独立 worker 和维护命令应选择同一文件。CLI 加载当前目录的 `.env`，保留已继承的进程环境变量。
2. 在 `search.fast`、`search.normal` 或 `search.deep` 下调整召回。请求省略召回模式时使用 `search.default_recall_level`。部署设置可覆盖 YAML 中的召回模式和三种模式的上下文预算。[集合设置](../docs/zh/api.md#集合检索设置)优先于部署设置。显式请求选项优先于这两层设置。仅修改召回配置可复用现有索引。[Inspector 运维设置](../docs/zh/memory-web-ui.md#4-管理召回默认设置)
3. 通过 `models.vlm`、`models.embedding` 以及可选的 `models.reranker`、`models.decision` 选择模型路由。以 `_env` 结尾的字段填写环境变量名。VLM、向量模型和重排器必须在 `model` 与 `model_env` 中恰好设置一项。用固定模型标识替换继承的模型环境变量时，将 `model_env` 设为 `null`。
4. 在 `models.embedding.capabilities` 中声明 `image_embeddings`，即可为上传图像、支持的内嵌图像和符合索引代次要求的 PDF 页面建立像素索引。
5. 设置 `index.generation_token_budget` 可限制每个来源、版本与代次的 L1/L2 生成预算。Chat 和 Gemini 必须在 `models.vlm.provider_output_token_bound` 声明省略输出限制时服务商保证的最大生成量，包含推理。该值仅用于本地预留。请求已发出或结果未知时保留预留额度，实际用量单独计量。
6. 修改 YAML 或环境变量后，重启受影响的 API 和 worker 进程。可通过 `oam preflight --config /path/to/operator.yaml --json` 在本地解析 VLM 绑定，并探测已配置的向量、重排和决策模型端点。

**资料库上传策略。** `resource.library_modalities` 默认为 `[text, image]`。设置 `[text]` 后，资料库网页和 API 拒绝独立图像文件、图像 URL 和单独上传的 Markdown 配图。集合导入将图像成员标记为 `denied`，继续处理其他成员。PDF 页面和文档内嵌图像仍可建立像素索引。`OAM_LIBRARY_MODALITIES` 可设为 `text` 或 `text,image`，只覆盖上传策略，未设置或留空时沿用 YAML。轻量模式下，图像和没有可用文本的 PDF 页面需要图像嵌入。

空覆盖 `{}` 继承前面各层的配置。映射逐键递归合并，标量、列表和 `null` 替换继承值。只有 schema 允许的字段可设为 `null`，该值不会恢复默认设置。未知键无法通过校验。运维文件只填写所需的覆盖项，即可继续继承其余默认值。

会话采集默认使用 `ingest.conversation_batching.window_seconds: 180` 固定窗口。设置 `ingest.conversation_batching.enabled: true` 后改用轮次数、空闲时间及估算 token 阈值。已保存部署字段 `conversation_batching_<field>` 直接对应 `ingest.conversation_batching.<field>`，在新建批次时应用；既有批次保留记录的策略。此开关不关闭采集。[API 与已保存设置](../docs/zh/api.md#部署级记忆设置)

### 部署环境变量覆盖

OAM 0.4.0 支持以下部署环境变量。使用 0.3.9 时请参阅[对应版本的配置参考](https://github.com/rocke2020/open-agent-memory/tree/v0.3.9/configs)。

| 环境变量 | 配置字段 | 取值或示例 |
| --- | --- | --- |
| `OAM_AUTH_MODE` | `auth.mode` | `api_key`、`standalone` |
| `OAM_DATABASE_MIGRATE_ON_STARTUP` | `database.migrate_on_startup` | `true`、`false` |
| `OAM_DATABASE_REQUIRE_RLS` | `database.require_rls` | `true`、`false` |
| `OAM_WORKER_EMBEDDED_ENABLED` | `worker.embedded_enabled` | `true`、`false` |
| `OAM_EMBEDDING_DIMENSIONS` | `index.embedding_dimensions` | `1024` |
| `OAM_EMBEDDING_PROTOCOL` | `models.embedding.protocol` | `openai_compatible`、`kinfra_multimodal`、`gemini_embed_content` |
| `OAM_EMBEDDING_CAPABILITIES` | `models.embedding.capabilities` | `embeddings` 或 `embeddings,image_embeddings` |
| `OAM_LIBRARY_MODALITIES` | `resource.library_modalities` | `text` 或 `text,image` |

变量留空或未设置时继承 YAML 或内置默认值。API、工作进程和迁移进程应使用一致的向量维数、协议和能力设置。首次迁移前确认维数，升级时保留数据库的现有维数。独立镜像使用内置向量模型时，请沿用内置配置。仅在使用启动迁移或内嵌工作进程的部署角色中设置相应选项。

### 生成协议与推理语义

五个生成**角色**分别为 extraction、insights、abstract、profile 和 planner。它们共用 `models.vlm`，端点必须同时支持文本和图像输入。`models.reasoning_effort.<role>` 为任意非 `null` 值时启用该角色，`none` 也保留启用状态。`null` 禁用角色。启动时必须解析提取和向量绑定，以及已开启的 Insights、摘要和 Profile 对应的角色。禁用这些受可选功能控制的必需角色时，也要关闭对应的功能开关。planner 默认为 `null`。

| 协议 | 端点环境变量的值 | 追加路径 | 请求格式与输出上限 |
| --- | --- | --- | --- |
| `openai_chat` | API 基础 URL，通常以 `/v1` 结尾 | `/chat/completions` | 使用 Chat 消息与 JSON 对象格式。请求省略所有输出限制字段。 |
| `openai_responses` | API 基础 URL，通常以 `/v1` 结尾 | `/responses` | 指令与带类型的输入、JSON 对象格式及 `store: false`。省略输出 token 上限。 |
| `anthropic_messages` | 源站或基础 URL，避免重复 `/v1` | `/v1/messages` | 使用系统指令、Messages 内容、`anthropic-version: 2023-06-01` 和协议必需的 `max_tokens`。 |
| `gemini_generate_content` | 以 `/v1beta` 结尾的 Gemini Developer API 基址 | `/models/{model}:generateContent` | 原生文本和图像输入、JSON 输出，并沿用服务商默认推理设置。 |

Chat 和 Responses 使用 Bearer 凭据，Messages 使用 `x-api-key`，原生 Gemini 使用 `x-goog-api-key`。URL 必须使用 HTTP(S)，端口必须有效，且不得包含用户信息、查询参数或片段。运维人员需选择相互兼容的供应商、协议和推理强度。

| `models.vlm.reasoning_mode` | Chat | Responses | Messages | Gemini |
| --- | --- | --- | --- | --- |
| `legacy_chat`（默认） | `none` 发送 `thinking: {type: disabled}`，省略 `reasoning_effort`。`low`、`high` 和 `max` 发送 `thinking: {type: enabled}`，并原样发送 `reasoning_effort`。 | 拒绝。 | 拒绝。 | 拒绝。 |
| `effort` | 原样发送 `reasoning_effort`，包括 `none`，省略 `thinking`。 | 发送 `reasoning: {effort: <level>}`。 | 发送 `output_config: {effort: <level>}`，拒绝 `none`。 | 拒绝。 |
| `provider_default` | 省略 `thinking` 和 `reasoning_effort`。 | 省略 `reasoning`。 | 省略 `output_config`。 | 省略 `thinkingConfig`。 |

`reasoning_split: null` 会省略该字段。Chat 在所有推理模式下均原样发送显式的 `true` 或 `false`。Responses、Messages 和 Gemini 要求使用 `null`。在 `provider_default` 下，角色需配置非 `null` 的推理强度才会启用。向量模型和重排器要求 `legacy_chat` 和 `reasoning_split: null`，请求中省略生成控制参数。

每段协议示例均继承其余模型设置和各角色的推理强度。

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

向量模型使用 `openai_compatible` 时追加 `/embeddings`，OpenAI 兼容重排追加 `/rerank`。DashScope 追加 `/services/rerank/text-rerank/text-rerank`，URL 已以完整路径结尾时直接使用，并发送其原生的 input 和 parameters。Resource 的 `text_image` 模式还会发送选中的页面图像。决策模型使用独立的固定协议 `system_one`，默认禁用，模型环境变量为空时也不会启用。

使用 Google 原生 API 时，将 `VLM_BASE_URL` 和 `OAM_EMBEDDING_URL` 设为 `https://generativelanguage.googleapis.com/v1beta`，并分别配置两个绑定的模型和密钥。生成模型应同时支持文本和图像。需要嵌入图像时，可使用 `gemini-embedding-2` 并在向量绑定中声明 `image_embeddings`。`gemini_embed_content` 向 `/models/{model}:batchEmbedContents` 提交请求，每个文本段落或图像对应一条记录，并按 `index.embedding_dimensions` 请求向量维度。[Gemini 生成](https://ai.google.dev/api/generate-content) · [Gemini 嵌入](https://ai.google.dev/api/embeddings)

```yaml
models:
  vlm:
    protocol: gemini_generate_content
    reasoning_mode: provider_default
  embedding:
    protocol: gemini_embed_content
```

向量 tokenizer 设为 `auto` 时，识别到 Qwen 模型使用 Qwen 计数器，识别到 OpenAI 模型使用 `cl100k_base`，其余使用 `o200k_base`。标量 `openai` 和 `qwen` 分别选择对应计数器和 8,192、32,768 的单条输入自动上限。`null` 使用通用 tokenizer，对象形式使用通用 tokenizer 的字段。自动输入上限对 OpenAI 和未知模型为 8,192，对可识别的 Qwen3 和 Tencent KinFRA 文本模型为 32,768。整批请求的自动上限独立按模型标识确定。OpenAI 限 300,000 tokens、2,048 条，KinFRA 文本模型限 128 条，其余整批上限未设置。正整数覆盖对应上限，`null` 取消对应的本地上限。段落输入可能截断，但必须保留段落正文。召回对带前缀的完整查询生成向量。超出向量输入上限时，跳过向量请求并报告降级。索引和 CLI 预检按请求上限将有序文本分批。KinFRA 多模态每次只返回一个融合向量，因此条数上限固定为一。本地计数无法验证它与服务端计数一致。

## 完整字段参考

下表列出运维人员可调整的设置及其生效默认值，包括 [defaults.yaml](defaults.yaml) 未列出的配置模式默认值。对于默认未配置的可选绑定或对象，只有配置了父项，子字段的默认值才生效。「允许的类型或取值」列给出配置模式规定的边界，其他约束见表后。大小以字节为单位，时长以字段名所示单位为准。KB 和 MB 示例按 1,024 进位计算。Resource 开关、分词器的特殊 token 开关、`reasoning_split` 和 `decision.enabled` 必须使用 YAML 布尔值。向量输入和请求的数值上限以及相邻用户段落的字符数上限必须使用整数。OAM 使用公开 API 合约版本 `0.0.1`。

修改配置后，重启受影响的进程。召回设置、截止时间、容量和查询时的评分都不会补建索引。分段、提取、向量标识和准入，以及影响索引内容生成的设置，可能使系统选用另一个索引代次。变更投影开关需要包含相应投影的索引代次。已有证据会保留。[索引代次标识](../src/oam/indexing/identity.py) 定义了具体边界。仅修改 YAML 不会为旧代次补建内容。

按组查阅字段

[tokenizer](#tokenizer-字段) · [resource](#resource-字段) · [api](#api-字段) · [chunk](#chunk-字段) · [extraction](#extraction-字段) · [search](#search-字段) · [index](#index-字段) · [recall](#recall-字段) · [profile](#profile-字段) · [planner](#planner-字段) · [request](#request-字段) · [model](#model-字段) · [retry](#retry-字段) · [worker](#worker-字段) · [lease](#lease-字段) · [database](#database-字段) · [auth](#auth-字段) · [ingest](#ingest-字段) · [queue](#queue-字段) · [provider](#provider-字段) · [user](#user-字段) · [trace](#trace-字段) · [export](#export-字段) · [models](#models-字段)

### `tokenizer` 字段

| 字段 | 允许的类型或取值 | 生效默认值 | 用途或依赖 |
| --- | --- | --- | --- |
| `tokenizer` | 对象 | 映射 | 通用计数器，用于计算 Profile 预算，以及在嵌入模型未单独配置计数器时计算来源大小。提取仍按其自身策略估算。召回固定使用本地 `o200k_base` 计数。 |
| `tokenizer.type` | "oam-unicode-quarter-v1", "o200k_base", "cl100k_base", "tokenizer_json" | `"o200k_base"` | 本地计数器可使用指定词表、按 Unicode 字符数的四分之一估算，或读取本地 `tokenizer_json` 文件。 |
| `tokenizer.file_env` | 字符串长度 ≥ 1 或 null | `null` | tokenizer.json 路径所在环境变量名。仅 tokenizer_json 必填，其余类型不得设置。 |
| `tokenizer.add_special_tokens` | 布尔值 | `false` | 只有 `tokenizer_json` 可以加入特殊 token。使用指定词表或估算方式时必须为 `false`。 |

### `resource` 字段

**从 0.3.8 升级到 0.3.9。** 旧版 `OAM_LIBRARY_MODALITIES` 还会修改模型能力。请在 API 和 worker 的 `models.embedding.capabilities` 中明确保留原有生效值，纯文本用 `[embeddings]`，多模态用 `[embeddings, image_embeddings]`。删除 `resource.enable_img_embedding` 及其旧名 `resource.index_page_embeddings`。旧值 `true` 可省略，纯文本绑定仍兼容旧值 `false`。如果最终生效的绑定声明了 `image_embeddings`，旧值 `false` 会导致启动失败，以免意外启用像素索引。仍可用 `resource.pdf_layout_embeddings` 作为 `resource.pdf_layout_text_grouping` 的旧名。

轻量模式是内置默认值，跳过生成标题、摘要和视觉转录。在轻量模式下，继承的 PDF 阅读副本转换方法为 `vlm` 时改用 `local`，图片原件和没有可用文本的 PDF 页面需要像素向量。设置 `resource.indexing_mode: generative` 可为新版本默认启用生成。向量嵌入和语音转写仍可能使用外部服务。OAM 其他功能保留原有启动模型要求。升级时先停止旧的 API 和工作进程，将显式配置的 `resource.indexing_mode: default` 改为 `generative` 以保留生成行为，或移除该覆盖以继承轻量模式，再启动新版本。[文档覆盖选项](../docs/zh/api.md)

| 字段 | 允许的类型或取值 | 生效默认值 | 用途或依赖 |
| --- | --- | --- | --- |
| `resource` | 对象 | 映射 | 嵌套设置，子字段见下方。 |
| `resource.indexing_mode` | `light`、`generative` | `light` | 新版本的资料库索引策略。轻量模式跳过摘要及所有生成式索引调用。单份文档和批量导入均可覆盖此项。 |
| `resource.generate_abstract` | 布尔值 | `true` | 生成模式下根据符合条件的 Resource 提取文本生成摘要元数据。 |
| `resource.asr_endpoint_env` | 环境变量名 | `VLM_BASE_URL` | DeepSeek ASR 基础地址，例如 `https://api.deepseek.com`。允许带 `/v1` 后缀。 |
| `resource.asr_api_key_env` | 环境变量名 | `VLM_API_KEY` | 工作进程调用 ASR 所用凭证。聊天与转写使用不同提供方时，请同时设置两个 ASR 变量名。使用 Compose 时，通过服务环境将对应变量传给每个工作进程，包括启用了内嵌工作进程的 API。 |
| `resource.max_audio_seconds` | 整数 > 0 | `3600` | 每份录音允许的最长解码时长。每个 ASR 片段最长 120 秒。 |
| `resource.audio_decode_timeout_seconds` | 整数 > 0 | `60` | 工作进程探测并解码单份音频原件的总超时秒数。 |
| `resource.pdf_parser` | `builtin`、`mineru` | `builtin` | 选择新接收的 PDF 上传及 PDF URL 的页面内容抽取方式。 |
| `resource.pdf_markdown_method` | `local`、`vlm`、`mineru` | `local` | 自动转换新接收 PDF 全部物理页的方法。可在上传时用 `pdf_markdown_method` 覆盖。Local 不调用模型，VLM 使用视觉提取模型，MinerU 要求工作进程安装本地 Basic 引擎。原件版本保留接收时的选择。 |
| `resource.passage_embedding_format` | `plain`, `title_text` | `plain` | 新接收的轻量模式资料在输入长度允许时使用整理后的文件名或首段开头。`plain` 沿用模型格式，纯文本模型将提示单列在正文前。`title_text` 在切分段落时为原始文件名预留空间，随后使用 `title: TITLE &#124; text: PASSAGE`，无可用提示时使用 `none`。生成模式下 `title_text` 使用文件名。显式指定的前缀优先。 |
| `resource.plain_text_embedding_opening` | 布尔值 | `false` | 在新索引代次中，若开头和段落正文合计符合向量输入限制，则在纯文本 Resource 段落的向量输入前加上原文开头最多 40 个词。 |
| `resource.library_modalities` | `[text]` 或 `[text, image]` | `[text, image]` | 控制资料库网页和 API 的图像上传。`OAM_LIBRARY_MODALITIES` 优先生效。 |
| `resource.pdf_layout_text_grouping` | 布尔值 | `false` | 按检测到的版面结构（如表格行）对 PDF 原生文本分组，并为整页图像生成向量。需要配置具备 `image_embeddings` 能力的绑定。新接收的 PDF 使用集合当前的索引代次。内置 PDF 解析器提供版面分组，无可用版面结构时可使用普通文本单元。 |
| `resource.page_decision_enabled` | 布尔值 | `true` | 在 Normal 召回中使用已激活的决策路由为符合条件的 Resource 页面排序。 |
| `resource.page_reranker_enabled` | 布尔值 | `false` | 在 Normal 召回中，使用 `models.reranker` 为符合条件的 Resource 页面排序。页面决策评分未启用时提供主排序，启用时可辅助调整决策排序。 |
| `resource.page_reranker_mode` | "text", "text_image" | `"text"` | 控制 Resource 重排的输入。 `text` 仅发送文本，`text_image` 通过 DashScope 发送文本及选定的 PDF 页面图像。 |
| `resource.pdf_visual_rerank_gate` | 布尔值 | `false` | 同时启用决策评分和 `text_image` 辅助重排时，先检查图像排序的一致性，再决定是否发送 PDF 辅助重排请求。 |
| `resource.max_output_tokens` | 整数 ≥ 1024 或 null | `null` | Resource 摘要与视觉生成的提示词长度参考值。 |
| `resource.max_bytes` | 整数 > 0 | `104857600` | 每个 Resource 的原始文件大小上限为 100 MB，多图合计。 |
| `resource.url_fetch_timeout_seconds` | 整数 > 0 | `30` | URL 获取的总超时秒数，包含 DNS、连接和响应体。 |
| `resource.pdf_child_timeout_seconds` | 整数 > 0 | `30` | 独立 PDF 检查、渲染或 MinerU 进程各自的实际耗时上限。召回期间的渲染还受请求剩余时间限制。 |
| `resource.max_pdf_pages` | 整数 > 0 | `100` | 单个 PDF 的物理页数上限，包含原生文本页。 |
| `resource.max_images` | 整数 > 0 | `20` | 每个 Resource 的原始图像或受支持的内嵌图像数量上限。公开图像上传接口一次接受一张图像。 |
| `resource.max_input_pixels_per_image` | 整数 > 0 | `100000000` | 每张原始图像或受支持的内嵌图像的输入像素上限。超限图像在完整解码前被拒绝。 |
| `resource.max_pixels_per_image` | 整数 > 0 | `40000000` | 处理后的图像、提取出的内嵌图像或 PDF 渲染页的像素上限。超限时会缩小处理副本。 |
| `resource.max_total_pixels` | 整数 > 0 | `250000000` | 每个 Resource 的总像素预算。根据资源类型，计入原始图像、缩放后的内嵌图像，或用于视觉处理与页面索引的 PDF 渲染页像素。 |

#### 使用 MinerU 解析 PDF

启用前，将所有 OAM API 和工作进程副本升级到支持此选项的版本。在每个 Linux 或 macOS 工作进程环境安装 MinerU 4.2.3，包括 API 中的内嵌工作进程。执行 `uv tool install --python 3.12 'mineru==4.2.3'`，并将 `mineru-kit` 加入服务账户的 `PATH`。使用该账户执行 `mineru-kit models download --tier basic` 和 `mineru-kit models verify --tier basic`。自定义 MinerU 模型目录时，在工作进程环境中设置 `MINERU_CONFIG`。[MinerU 命令行文档](https://opendatalab.github.io/MinerU/usage/cli_tools/)

```yaml
resource:
  pdf_parser: mineru
```

使用该运维配置重启 API。每个接收的 PDF 版本记录所选解析器，已有集合中的新上传和新版本也可使用 MinerU。`builtin` 使用原生文本抽取及选定页面的视觉处理。`mineru` 使用本地 Basic 档位提取页面文本、OCR 和表格行，并关闭 MinerU 的大模型后处理。缺少本地模型、超时或输出无效会使索引失败。处理较长的 PDF 时，按负载设置 `resource.pdf_child_timeout_seconds`，并确保 `lease.seconds` 覆盖 PDF 检查和抽取的时间。引用指向 PDF 原件的物理页，并记录 `extraction_method: mineru`。

启用 PDF 页面向量时，MinerU 页面用抽取的页面文本生成文本单元向量，用原件渲染图生成页面图像向量。内置解析器还支持基于原生字形的版面单元向量。

OAM 在启动 MinerU 前校验原件大小和物理页数，MinerU 在抽取时使用自身的栅格化上限。OAM 的像素配置用于 OAM 自身的 PDF 渲染和图像处理。停止工作进程或取消操作时，进行中的抽取可能持续到进程超时。发布仍要求认领有效。

### `api` 字段

| 字段 | 允许的类型或取值 | 生效默认值 | 用途或依赖 |
| --- | --- | --- | --- |
| `api` | 对象 | 映射 | 嵌套设置，子字段见下方。 |
| `api.max_concurrent_requests` | 整数 > 0 | `10` | `/v1/` 请求的跨副本并发准入上限，包含写请求。 |
| `api.max_concurrent_writes` | 整数 > 0 | `6` | 写请求可占用的请求槽上限。召回等只读请求适用通用请求上限。此值必须小于 `max_concurrent_requests`。 |
| `api.max_request_bytes` | 整数 > 0 | `134217728` | 保留、对话轮次、Resource、Profile 数据及 memory-links 请求的请求体上限为 128 MB，包含 multipart 封装。 |

### `chunk` 字段

| 字段 | 允许的类型或取值 | 生效默认值 | 用途或依赖 |
| --- | --- | --- | --- |
| `chunk` | 对象 | 映射 | 嵌套设置，子字段见下方。 |
| `chunk.ingestion` | 对象 | 映射 | 在索引前将每条消息或文档切成不重叠的段落。普通源文本的段落大小按实际生效的向量 tokenizer 计量。 |
| `chunk.ingestion.target_estimated_tokens` | 整数 > 0 | `2048` | 单段的软目标。只要在上限内，完整的段落或句子可超过该目标。 |
| `chunk.ingestion.max_estimated_tokens` | 整数 > 0 | `4096` | 段落大小上限。向量模型的输入限制可进一步缩小段落。 |
| `chunk.ingestion.previous_context_estimated_tokens` | 整数 > 0 | `128` | 仅作为上下文传入的前文估算 token 上限。这部分文本不能作为新事实的证据。 |

### `extraction` 字段

| 字段 | 允许的类型或取值 | 生效默认值 | 用途或依赖 |
| --- | --- | --- | --- |
| `extraction` | 对象 | 映射 | 嵌套设置，子字段见下方。 |
| `extraction.max_input_tokens` | 整数 > 0 | `8192` | L1 提取与 L2 生成或修复的默认输入估算上限，计入系统指令和序列化输入。source 策略的 L2 批处理可改用 `index.insight_source_batch.input_max_tokens`。 |
| `extraction.group_max_estimated_output_tokens` | 整数 > 0 | `4096` | 分组规划的输出估算为 `3 × 来源 token 数 + 128 × 段落数`。多段组成的分组同时受此估算上限和 `max_input_tokens` 限制，段落数可变。 |
| `extraction.max_output_tokens` | 整数 ≥ 1024 或 null | `null` | L1 提取及 L2 修复的提示词长度参考值，包含推理和可见输出。 |
| `extraction.max_facts_per_group` | 整数 > 0 | `64` | 每个 L1 分组响应的提取事实总上限，由组内段落共享。也限制 L2 生成的输入事实数量。 |
| `extraction.group_max_passages` | 整数 > 0 | `64` | 默认将同一来源内相邻的合格段落合并到一次有上限的调用中。上限按段落数计算，设为 1 时每段调用一次。 |
| `extraction.reference_max_facts` | 整数 ≥ 0 | `10` | 用作上下文的既有记忆事实数上限。默认启用，设为 0 时禁用。 |
| `extraction.reference_max_input_tokens` | 整数 > 0 | `2048` | 按比例分配的参考预览软目标，完整句子或分句可超过它。完整模型请求仍以 `max_input_tokens` 为硬上限。 |

### `search` 字段

| 字段 | 允许的类型或取值 | 生效默认值 | 用途或依赖 |
| --- | --- | --- | --- |
| `search` | 对象 | 映射 | 嵌套设置，子字段见下方。 |
| `search.default_recall_level` | "fast", "normal", "deep" | `"fast"` | 请求省略 recall_level 时使用的模式。显式请求优先。 |
| `search.max_query_tokens` | 整数 > 0 | `512` | 单条查询本地估算 token 上限。 |
| `search.max_queries` | 整数 > 0 | `4` | 单次批量或查询分解请求的搜索数量上限。查询分解为原始查询保留一个名额，设为 1 时跳过规划器调用。 |
| `search.query_concurrency` | 整数 > 0 | `2` | 单次批量或查询分解请求内并行执行的搜索数量上限。 |
| `search.rrf_k` | 整数 > 0 | `60` | RRF 融合分母偏移。通道贡献为 weight / (rrf_k + rank)。 |
| `search.lexical_ranking` | "per_term", "whole_query" | `"whole_query"` | `whole_query` 在各预设中为完整查询生成并排序一个全文候选列表。`per_term` 融合各词项的列表。 |
| `search.resource_document_guidance` | 布尔值 | `false` | 在普通 Normal 重排中优先选取符合条件的纯文本 Resource 段落及其上下文。要求配置重排器、请求 chunks 或 ranked_pages，且没有时间窗口。 |
| `search.partial_match_gate` | "off", "user_fact_exchange" | `"user_fact_exchange"` | 三种召回模式共用。`"off"` 关闭过滤。向量检索成功时，`user_fact_exchange` 过滤较弱的对话匹配，保留独立满足条件的结果。间接命中的助手原文可使用前 `source_seed_results` 条向量结果作为依据，OAM 还支持通过词法匹配核实完整问答。一项 13 题 Fast 配对测试中，该过滤使渲染上下文 token 数减少 34.1%。 |
| `search.adjacent_user_context` | 布尔值 | `true` | 请求 chunks 且来源正文策略按 required 方式准入时，附加符合条件的相邻用户原文节选。 |
| `search.adjacent_user_context_max_chars` | 整数 > 0 | `1000` | 每个相邻段落的字符上限，保留前段尾或后段头。严格正整数。 |
| `search.causal_graph` | 布尔值 | `false` | 独立于 `entity_semantic_graph` 沿结果到原因的方向展开。图谱检索分支最多两跳。时间遍历采用独立限制。 |
| `search.fact_source_bodies` | "required", "ranked", "ranked_deduplicated", "assistant_deduplicated" | `"required"` | 请求原文段落时，各模式共享的上下文装配策略。`required` 为每条入选事实加入完整的支持段落。 |
| `search.lexical_ranker` | "bm25", "fts" | `"bm25"` | 普通全文匹配使用用户范围内的 BM25 和按词项位置计算的覆盖密度排序。`fts` 仅使用覆盖密度。 |
| `search.fts_rank_weights` | 四个数值 | `[0.1,0.2,0.4,1.0]` | PostgreSQL `ts_rank_cd` 按 D、C、B、A 顺序接收权重，分别对应正文、图注、章节标题和文档标题。D 适用于所有索引单元，当前的 HTML 段落还可能提供 C、B、A。存在相应结构字段时，提高权重会提升该字段的排序影响。 |
| `search.query_entity_boost` | 数值 ≥ 0 ≤ 1 | `0.5` | 受支持的查询实体最多按此比例提高词法相关性。设为 0 时跳过已存名称查找。仅凭名称的匹配始终排在具有正相关性得分的匹配之后。 |
| `search.normal_arm_weights` | 对象 | 映射 | Normal 和 Deep 使用此组通道权重，Fast 使用等权融合。 |
| `search.normal_arm_weights.lexical` | 数值 > 0 | `1.0` | 词法通道的 Normal/Deep RRF 正权重。Fast 使用等权。 |
| `search.normal_arm_weights.dense` | 数值 > 0 | `1.0` | 直接向量通道的 Normal/Deep RRF 正权重。Fast 使用等权。 |
| `search.normal_arm_weights.graph` | 数值 > 0 | `0.1` | Light、Full 与启用的因果遍历共用一个图通道，`corroborated` 补充的证据不参与投票，此权重只对合并后的图通道应用一次。低权重仍会提升获得其他通道印证的命中。`0.1` 是启发式默认值，最优权重尚未验证。 |
| `search.normal_arm_weights.temporal` | 数值 > 0 | `1.0` | 时间通道的 Normal/Deep RRF 正权重。Fast 使用等权。 |
| `search.graph_seed_min_similarity` | 数值 ≥ 0 ≤ 1 | `0.3` | 图种子与查询的最低余弦相似度，也适用于 full 模式从排名第一的原文中选出的事实。 |
| `search.graph_seed_max` | 整数 > 0 | `12` | 图种子数量上限，包含从原文中选出的事实。 |
| `search.relation_candidates` | 整数 > 0 | `32` | 实体、语义、因果扩展合并后的图通道候选上限。 |
| `search.entity_candidates_per_entity` | 整数 > 0 | `200` | 种子每有一个共享实体，检查的候选事实数上限。 |
| `search.entities_per_seed` | 整数 > 0 | `8` | 每个图种子检查的实体键数量。 |
| `search.links_per_seed` | 整数 > 0 | `16` | 限制图谱检索分支中语义链接各方向和因果链接各跳的链接数量。时间遍历使用 `temporal_neighbors`。 |
| `search.temporal_seed_max` | 整数 > 0 | `10` | 选取的时间种子数量上限，同时受当前预设的 `temporal_nodes` 限制。 |
| `search.temporal_coverage_buckets` | 整数 > 0 | `8` | 将时间种子分布到请求时间窗口的桶数。 |
| `search.temporal_neighbors` | 整数 > 0 | `10` | 每个时间节点最多返回的合格邻居候选数。 |
| `search.temporal_semantic_floor` | 数值 ≥ 0 ≤ 1 | `0.1` | 时间窗口内的 ANN 种子候选及符合条件的遍历邻居与查询之间的最低相似度。 |
| `search.ann_scan_max_tuples` | 整数 > 0 | `20000` | 召回阶段迭代 HNSW 扫描使用的 pgvector `hnsw.max_scan_tuples` 设置。 |
| `search.fast` | 对象 | 映射 | Fast 检索预设，采用直接检索和等权融合，跳过模型重排。 |
| `search.fast.context_max_tokens` | 整数 > 0 | `8000` | 完整渲染后的证据 token 上限，固定使用本地 `o200k_base` 计数。 |
| `search.fast.entity_semantic_graph` | "off", "light", "full", "corroborated" | `"off"` | `off` 关闭实体和语义扩展，`light` 扩展实体和别名，`full` 再加入语义链接。`corroborated` 在直接排序后核实后续陈述或别名关联。直接向量检索仍启用。 |
| `search.fast.channel_candidates` | 整数 > 0 | `64` | 每个检索通道的候选上限。 |
| `search.fast.personal_evidence_candidates` | 整数 ≥ 0 | `0` | 由有效的 L1 偏好或经历支持的额外用户原文证据通道。设为 0 时禁用，以 `channel_candidates` 为生效上限，且要求请求原文段落并具备查询向量。 |
| `search.fast.fused_candidates` | 整数 > 0 | `128` | 融合输出上限，必须覆盖 `max_results` 以及非 `null` 的 `rerank_candidates`。 |
| `search.fast.temporal_nodes` | 整数 > 0 | `64` | 时间遍历种子及访问节点总预算，独立于结果数。 |
| `search.fast.source_seed_results` | 整数 > 0 | `36` | 限制事实或原文种子数、找回的用户原文数，以及用于确认同一轮对话匹配的向量命中范围。 |
| `search.fast.max_results` | 整数 > 0 | `88` | 分别限制响应中的学习文本条目及原文条目。请求排序页面引用时，同一数值也单独限制该列表。 |
| `search.normal` | 对象 | 映射 | 嵌套设置，子字段见下方。 |
| `search.normal.context_max_tokens` | 整数 > 0 | `12000` | 完整渲染后的证据 token 上限，固定使用本地 `o200k_base` 计数。 |
| `search.normal.entity_semantic_graph` | "off", "light", "full", "corroborated" | `"corroborated"` | `off` 关闭实体和语义扩展。`light` 扩展实体和别名。`full` 额外使用已存储的语义链接。`corroborated` 在排序后核实后续陈述或别名关联。直接向量检索独立于此项。 |
| `search.normal.channel_candidates` | 整数 > 0 | `96` | 每个检索通道的候选上限。 |
| `search.normal.personal_evidence_candidates` | 整数 ≥ 0 | `16` | 由有效的 L1 偏好或经历支持的额外用户原文证据通道。设为 0 时禁用，以 `channel_candidates` 为生效上限，且要求请求原文段落并具备查询向量。 |
| `search.normal.fused_candidates` | 整数 > 0 | `128` | 融合输出上限，必须覆盖 `max_results` 以及非 `null` 的 `rerank_candidates`。 |
| `search.normal.temporal_nodes` | 整数 > 0 | `200` | 时间遍历种子及访问节点总预算，独立于结果数。 |
| `search.normal.source_seed_results` | 整数 > 0 | `36` | 限制事实或原文种子数、找回的用户原文数，以及用于确认同一轮对话匹配的向量命中范围。 |
| `search.normal.max_results` | 整数 > 0 | `128` | 分别限制响应中的学习文本条目及原文条目。请求排序页面引用时，同一数值也单独限制该列表。 |
| `search.normal.rerank_candidates` | 整数 > 0 或 null | `48` | 可选重排模型的候选上限，不得超过 fused_candidates。null 对有界融合列表全部评分。 |
| `search.deep` | 对象 | 映射 | 嵌套设置，子字段见下方。 |
| `search.deep.context_max_tokens` | 整数 > 0 | `16000` | 完整渲染后的证据 token 上限，固定使用本地 `o200k_base` 计数。 |
| `search.deep.entity_semantic_graph` | "off", "light", "full", "corroborated" | `"corroborated"` | `off` 关闭实体和语义扩展。`light` 扩展实体和别名。`full` 额外使用已存储的语义链接。`corroborated` 在排序后核实后续陈述或别名关联。直接向量检索独立于此项。 |
| `search.deep.channel_candidates` | 整数 > 0 | `96` | 每个检索通道的候选上限。 |
| `search.deep.personal_evidence_candidates` | 整数 ≥ 0 | `16` | 由有效的 L1 偏好或经历支持的额外用户原文证据通道。设为 0 时禁用，以 `channel_candidates` 为生效上限，且要求请求原文段落并具备查询向量。 |
| `search.deep.fused_candidates` | 整数 > 0 | `154` | 融合输出上限，必须覆盖 `max_results` 以及非 `null` 的 `rerank_candidates`。 |
| `search.deep.temporal_nodes` | 整数 > 0 | `200` | 时间遍历种子及访问节点总预算，独立于结果数。 |
| `search.deep.source_seed_results` | 整数 > 0 | `36` | 限制事实或原文种子数、找回的用户原文数，以及用于确认同一轮对话匹配的向量命中范围。 |
| `search.deep.max_results` | 整数 > 0 | `154` | 分别限制响应中的学习文本条目及原文条目。请求排序页面引用时，同一数值也单独限制该列表。 |
| `search.deep.rerank_candidates` | 整数 > 0 或 null | `48` | 可选重排模型的候选上限，不得超过 fused_candidates。null 对有界融合列表全部评分。 |

### `index` 字段

| 字段 | 允许的类型或取值 | 生效默认值 | 用途或依赖 |
| --- | --- | --- | --- |
| `index` | 对象 | 映射 | 嵌套设置，子字段见下方。 |
| `index.enable_causal_graph` | 布尔值 | `false` | 提取并存储明确的因果链接。`search.causal_graph` 单独控制召回时的因果遍历。 |
| `index.insights_enabled` | 布尔值 | `true` | 为该索引代次启用 L2 Insight 生成。Profile 生成可使用已发布的 Insight。 |
| `index.insight_review` | 布尔值 | `false` | 为新的自动 L2 批次启用[发布前复核（尚未发布）](../docs/zh/operations.md#洞察复核尚未发布)。每组可能增加一次生成调用。按来源回填和删除后的修复不受影响。 |
| `index.insight_review_effort` | "low"、"high" | `"high"` | 草稿和已发布洞察的复核推理强度。采用服务商默认值的模式不显式指定推理强度。 |
| `index.insight_review_max_facts` | 1–1024 的整数 | `64` | 每次回顾性复核允许的完整事实数上限，包含用于判断归属的上下文。 |
| `index.insight_review_max_input_tokens` | 整数 > 0 | `8192` | 每次回顾性复核的估算输入 token 上限。超限时推迟整个候选项。 |
| `index.generation_token_budget` | 整数 > 0 或 null | `null` | 交互来源按版本和索引代次计算的 L1 与 L2 可选预算。预留量包括整个文本请求的 UTF-8 字节数及输出上限。单来源工作在租约有效且确认未发送请求后可释放预留量。Profile、向量和文档 Resource 使用独立预算。null 关闭此限制。 |
| `index.insight_consolidation_delay_hours` | 数值 > 0 | `24.0` | 从某用户某索引代次的 L2 批次开放起到可执行的小时数。之后加入开放批次的来源沿用原定时间。 |
| `index.insight_generation_concurrency` | 整数 > 0 | `1` | 每个已领取的整合任务内，独立 Insight 组的生成并发上限。 |
| `index.insight_seed_policy` | "related", "source" | `"related"` | `related` 分组沿用余弦相似度聚类。`source` 批次保留各个种子按相关性排序的目标。 |
| `index.insight_source_batch` | 对象 或 null | `null` | 只适用于 `source` 批次的可选设置，可限制种子数、完整输入 token 数和合并后的目标数。三个字段必须同时配置，例如 `{seed_max: 32, input_max_tokens: 32768, target_max: 64}`。设为 `null` 时沿用下方的共享限制。每个种子查找目标时仍受自身上限限制。 |
| `index.insight_source_batch.seed_max` | 整数 > 0 ≤ 64 | 配置父项时必填 | source 批次的 L2 种子数上限，1–64。 |
| `index.insight_source_batch.input_max_tokens` | 整数 > 0 | 配置父项时必填 | source 批次完整 L2 输入 token 上限，不改变 L1 输入限制。 |
| `index.insight_source_batch.target_max` | 整数 > 0 ≤ 128 | 配置父项时必填 | source 批次的 L2 合并目标数上限，1–128。单种子目标查找另有上限。 |
| `index.insight_seed_max` | 整数 > 0 ≤ 64 | `8` | 每次 L2 请求的种子事实数量默认上限。source 策略可通过 `index.insight_source_batch` 覆盖此值。 |
| `index.insight_candidate_max` | 整数 > 0 ≤ 64 | `8` | 每个 L2 请求可作为候选提交的既有 Insight 完整正文的数量上限。 |
| `index.insight_max_output_tokens` | 整数 ≥ 1024 或 null | `null` | L2 巩固的提示词长度参考值，包含推理。 |
| `index.embedding_dimensions` | 整数 1–16000 | `1024` | 必须与模型输出和已初始化的数据库一致。2,000 维以内使用 FP32 HNSW，2,001 至 4,000 维使用 FP16 HNSW，更高维使用 FP32 精确扫描。 |
| `index.semantic_link_min_similarity` | 数值 ≥ 0 ≤ 1 | `0.7` | 索引时生成语义链接所需的最低余弦相似度，相似度还必须为正。 |
| `index.semantic_link_max_neighbors` | 整数 > 0 | `20` | 每个事实的出向语义邻居上限，含已存在链接。 |
| `index.semantic_link_ann_scan_max_tuples` | 整数 > 0 | `20000` | 语义链接索引阶段迭代 HNSW 扫描使用的 pgvector `hnsw.max_scan_tuples` 设置。 |
| `index.temporal_link_max_neighbors` | 整数 > 0 | `20` | 每个新事实、每种时间基准选择的时间邻居数上限。 |
| `index.temporal_link_horizon_seconds` | 数值 > 0 | `86400.0` | 允许建立时间链接的事实时间差秒数上限。 |
| `index.entity_name_max_bytes` | 整数 > 0 | `1024` | 原始实体名和规范化查找键的 UTF-8 字节上限。 |
| `index.entity_resolution_candidates` | 整数 > 0 | `32` | 名称匹配向提取参考提供的既有实体数上限。 |
| `index.entity_search_names_per_entity` | 整数 > 0 | `4` | 每个实体用于匹配和参考组装的受支持名称/别名数上限。 |
| `index.entity_search_rank_normalization` | 0, 1, 2 | `0` | 实体名称排序的归一化方式。0 保持原分数，1 除以 `1 + log(名称长度)`，2 除以名称长度。按索引文本的长度计算，UTF-8 字节数不参与计算。 |

### `recall` 字段

| 字段 | 允许的类型或取值 | 生效默认值 | 用途或依赖 |
| --- | --- | --- | --- |
| `recall` | 对象 | 映射 | 嵌套设置，子字段见下方。 |
| `recall.turn_deadline_seconds` | 数值 > 0 | `10.0` | 供内部可信轮次截止时间协调器使用的共享预算。当前 HTTP 召回使用单次检索及请求的截止时间。 |
| `recall.fast_deadline_seconds` | 数值 > 0 | `3.0` | Fast 单次检索的时间预算，可由调用方、批量或查询分解请求的截止时间缩短。 |
| `recall.normal_deadline_seconds` | 数值 > 0 | `5.0` | Normal 单次检索的时间预算，可由调用方、批量或查询分解请求的截止时间缩短。 |
| `recall.deep_deadline_seconds` | 数值 > 0 | `5.0` | Deep 单次检索的时间预算，可由调用方、批量或查询分解请求的截止时间缩短。 |

### `profile` 字段

| 字段 | 允许的类型或取值 | 生效默认值 | 用途或依赖 |
| --- | --- | --- | --- |
| `profile` | 对象 | 映射 | 嵌套设置，子字段见下方。 |
| `profile.enabled` | 布尔值 | `true` | 启用已保存 Profile 的读取和管理、临时生成及自动刷新。启用后必须配置 Profile 模型角色。 |
| `profile.refresh_mode` | 字符串：`incremental`、`full` | `incremental` | 常规自动刷新的默认模式。用户策略和已保存的 Profile 策略可覆盖。 |
| `profile.refresh_after_consolidation` | 布尔值 | `true` | 所需索引和洞察完成后自动刷新变化的合格输入；与 `refresh_cron` 互斥。 |
| `profile.refresh_cron` | 五字段 UTC cron 字符串或 null | `null` | 普通自动刷新计划；未变化或空白输入不生成。 |
| `profile.full_refresh_cron` | 五字段 UTC cron 字符串或 null | `null` | 独立完整重建计划，以成功完整发布时间计时；可与任一普通触发共存。 |
| `profile.min_refresh_interval_seconds` | 整数 ≥ 0 | `86400` | 自动刷新之间的默认最短间隔，可由更具体的策略覆盖。显式刷新不受此间隔限制。零表示无间隔限制。 |
| `profile.schedule_poll_seconds` | 整数 ≥ 1 ≤ 3600 | `30` | worker 检查待自动刷新 Profile 的轮询间隔。 |
| `profile.schedule_batch_size` | 整数 ≥ 1 ≤ 1000 | `100` | 每批发现的画像数量上限，仅包括活跃用户未暂停的画像。 |
| `profile.max_input_tokens` | 整数 > 0 | `1000000` | 使用所配 tokenizer 计数的完整刷新输入预算。 |
| `profile.max_memory_tokens` | 整数 > 0 | `32768` | 选中的记忆证据及来源预算，不含指令和精确字段。 |
| `profile.evidence_packing` | `standard`, `compact` | `compact` | 内置用户画像按默认指令增量或全量刷新时的证据打包方式。紧凑模式仅在能够节省 token 并保留每条事实的独立引用时合并重复片段。[部署、用户、画像及单次刷新设置](../docs/zh/profiles.md) |
| `profile.max_response_tokens` | 整数 > 0 | `18000` | Profile 读取和无需更新的刷新结果中，返回正文的估算 token 上限。正文超限时省略正文，仍返回元数据。 |
| `profile.max_content_bytes` | 整数 > 0 | `16384` | 接受的 Profile UTF-8 内容上限为 16 KB，独立于模型 token 上限。 |
| `profile.max_output_tokens` | 整数 ≥ 1024 或 null | `4096` | 画像刷新和临时生成仅使用提示词控制长度，目标最多为 3,300 个 token。 |
| `profile.attempt_timeout_seconds` | 数值 > 0 | `180.0` | Profile 刷新的模型调用超时，包括查询向量调用。也是同步 `/profile/generate` 的总时间上限。 |

全局 `profile` 设置是自动策略的默认值。用户级 `/profile/policy` 及画像级 `/profiles/{profile_id}/policy` 可逐层覆盖，响应区分生效 `policy` 和显式 `overrides`。PATCH 省略字段保留，`null` 清除覆盖，`false` 和 `0` 保留显式含义；空 cron 字符串关闭继承计划。较窄层级启用普通 cron 或整合后刷新时，会优先于继承的另一触发。默认持久化画像 ID 为 `user`，其他具名画像拥有各自指令和刷新状态；见[画像指南](../docs/zh/profiles.md)。

### `planner` 字段

| 字段 | 允许的类型或取值 | 生效默认值 | 用途或依赖 |
| --- | --- | --- | --- |
| `planner` | 对象 | 映射 | 查询分解最多调用一次生成式规划模型。 |
| `planner.max_context_tokens` | 整数 > 0 | `2048` | 规划模型的输入 token 预算，包括指令和问题。输出另行限制。 |

### `request` 字段

| 字段 | 允许的类型或取值 | 生效默认值 | 用途或依赖 |
| --- | --- | --- | --- |
| `request` | 对象 | 映射 | 嵌套设置，子字段见下方。 |
| `request.batch_deadline_seconds` | 数值 > 0 | `10.0` | search-many 中所有搜索共享的截止秒数。 |
| `request.delegated_deadline_seconds` | 数值 > 0 | `10.0` | decompose-and-search 中规划及全部搜索共享的截止秒数。 |

### `model` 字段

| 字段 | 允许的类型或取值 | 生效默认值 | 用途或依赖 |
| --- | --- | --- | --- |
| `model` | 对象 | 映射 | 嵌套设置，子字段见下方。 |
| `model.attempt_timeout_seconds` | 数值 > 0 | `600.0` | 默认模型尝试超时秒数，含容量等待。请求截止可缩短。 |

### `retry` 字段

| 字段 | 允许的类型或取值 | 生效默认值 | 用途或依赖 |
| --- | --- | --- | --- |
| `retry` | 对象 | 映射 | 嵌套设置，子字段见下方。 |
| `retry.max_attempts` | 整数 > 0 | `4` | 每个持久化工作项的尝试总次数，包含首次尝试及最多三次符合条件的重试。 |

### `worker` 字段

| 字段 | 允许的类型或取值 | 生效默认值 | 用途或依赖 |
| --- | --- | --- | --- |
| `worker` | 对象 | 映射 | 嵌套设置，子字段见下方。 |
| `worker.embedded_enabled` | 布尔值 | `true` | 在 API 进程内运行 worker。 |
| `worker.max_tasks` | 整数 > 0 | `10` | 每个 worker 运行实例的同时工作项上限。模型调用有单独的并发上限。 |
| `worker.claim_semantic_links` | 布尔值 | `true` | 允许此 worker 领取已排队的语义链接索引工作。 |
| `worker.daily_insight_reviews` | 对象列表 | `[]` | [每日复核（尚未发布）](../docs/zh/operations.md#洞察复核尚未发布)。每个 `tenant_id` 和 `user_id` 组合只能出现一次，须为每个 24 小时周期指定正整数预留上限 `token_budget`。可选的 `soft_token_budget` 默认为每次实际生成 100,000 个 token，包含推理和重试。只复核列出的范围，列表不对外公开。 |

### `lease` 字段

| 字段 | 允许的类型或取值 | 生效默认值 | 用途或依赖 |
| --- | --- | --- | --- |
| `lease` | 对象 | 映射 | 嵌套设置，子字段见下方。 |
| `lease.seconds` | 整数 > 0 | `90` | 工作租约有效秒数，心跳可以续租。 |
| `lease.heartbeat_seconds` | 整数 > 0 | `20` | worker 续租心跳间隔秒数。 |
| `lease.shutdown_seconds` | 整数 > 0 | `90` | worker 停机等待在途工作秒数。 |

### `database` 字段

在托管 PostgreSQL 上使用**全新独立数据库**时，给 API、worker 和迁移命令设置同一个密钥变量 `OAM_DATABASE_URL`。普通登录账号只需能连接数据库并对当前模式 `public` 有 `USAGE, CREATE` 权限。请提前在该模式安装 pgvector 0.8.x。无需 `CREATEROLE`、`SUPERUSER`、`BYPASSRLS` 或预建 OAM 角色。运行 `oam migrate`，或在 API 设置 `OAM_DATABASE_MIGRATE_ON_STARTUP=true`。模型与认证配置保持不变。

该账号拥有全部 OAM 对象。租户和用户隔离依赖应用层授权和查询条件。持有数据库凭据的人可以访问所有租户。变量名 `OAM_DATABASE_URL` 会为所有角色选择单账号模式。若旧版 YAML 仅为某个角色使用此变量名，请在升级前同时修改变量名及 YAML 中的引用。请勿同时设置四个分角色 DSN，并保持 `database.require_rls` 为 false。已有分角色数据库须沿用原配置，迁移校验和会阻止原地切换。普通账号仍无法运行特权运维命令 `oam l2-hold`、`oam l2-index`、`oam l2-review`、`oam l2-review-log` 和 `oam vector-indexes`。

| 字段 | 允许的类型或取值 | 生效默认值 | 用途或依赖 |
| --- | --- | --- | --- |
| `database` | 对象 | 映射 | 嵌套设置，子字段见下方。 |
| `database.migrate_on_startup` | 布尔值 | `false` | API 启动时使用 `database.migration_dsn_env` 指定的连接执行迁移和凭据初始化。独立工作进程不执行迁移。 |
| `database.require_rls` | 布尔值 | `false` | 为 `true` 时，在启动时要求 API 和 worker 内容连接强制执行 PostgreSQL 行级安全（RLS）。`false` 允许运行期只依赖应用层隔离。两种设置下，PostgreSQL 都按运行期角色决定是否执行 RLS 策略。 |
| `database.migration_dsn_env` | 字符串长度 ≥ 1 | `"OAM_MIGRATION_DSN"` | 保存数据库模式迁移及特权向量索引维护所用 DSN 的环境变量名。 |
| `database.api_dsn_env` | 字符串长度 ≥ 1 | `"OAM_API_DSN"` | API 内容访问 DSN 的环境变量名。 |
| `database.worker_queue_dsn_env` | 字符串长度 ≥ 1 | `"OAM_WORKER_QUEUE_DSN"` | worker 队列准入 DSN 的环境变量名。 |
| `database.worker_content_dsn_env` | 字符串长度 ≥ 1 | `"OAM_WORKER_CONTENT_DSN"` | 保存 worker 内容访问角色 DSN 的环境变量名称。 |
| `database.api_pool_max` | 整数 > 0 | `10` | 每个 API 进程的连接池可用的 PostgreSQL 连接数上限，按进程计算。 |
| `database.worker_pool_max` | 整数 > 0 | `10` | 每个 worker 队列池或内容池的连接数上限。 |
| `database.pool_min_size` | 整数 > 0 | `1` | 每个进程内的连接池保留的最小连接数。 |
| `database.pool_acquire_timeout_seconds` | 数值 > 0 | `5.0` | 常驻进程等待从连接池获取 PostgreSQL 连接的最长时间。 |
| `database.indexing_concurrency` | 整数 > 0 | `4` | 跨副本索引数据库事务并发上限。 |
| `database.vector_index_mode` | "small", "large", "growing" | `"small"` | `small` 按共享 HNSW 规划查询。`large` 和 `growing` 可使用已建立的用户专属 HNSW。特权维护命令在 `large` 模式下为有向量数据的用户建索引，在 `growing` 模式下按配置阈值建索引。 |
| `database.vector_index_min_rows` | 整数 > 0 | `10000` | 在 `growing` 模式下，维护命令建立用户专属 HNSW 索引所需的最少带向量检索单元数。 |
| `database.vector_index_poll_seconds` | 整数 > 0 | `900` | `oam vector-indexes` 使用运维 DSN 持续运行时，两轮维护之间的等待秒数。 |

### `auth` 字段

在 `shared_key` 模式下，可为 [Inspector 单独设置登录密钥](../docs/zh/authentication.md#单独设置-inspector-登录密钥)。在每个 API 副本中同时提供有效的根密钥和 `OAM_WEB_ACCESS_KEY`。网页访问密钥可访问该租户的所有集合。网页用户还可以创建空集合。

| 字段 | 允许的类型或取值 | 生效默认值 | 用途或依赖 |
| --- | --- | --- | --- |
| `auth` | 对象 | 映射 | 嵌套设置，子字段见下方。 |
| `auth.mode` | "standalone"、"api_key" 或 null | `null` | 省略字段时继承镜像或源码的默认值。`standalone` 解析为 `none` 或 `shared_key`。标准镜像采用 `api_key`。设为 `null` 时，全新无密钥数据库使用仅限环回地址的 `none`，已有活跃根密钥时使用 `api_key`。[认证模式](../docs/zh/authentication.md) |
| `auth.root_key_env` | 字符串长度 ≥ 1 | `"OAM_ROOT_API_KEY"` | 根 API 凭据所在环境变量名，用于引导和管理。 |
| `auth.memory_settings_administrator` | `{tenant_id, credential_id}` 或 null | `null` | 授权一把有效的管理员密钥编辑整个部署的召回设置。每个 API 副本均需设置这两个 ID。 |
| `auth.cache_ttl_seconds` | 整数 > 0 | `30` | 进程内凭据缓存秒数，也限制缓存撤销传播延迟。 |
| `auth.cache_max_entries` | 整数 > 0 | `4096` | 每个进程内缓存的凭据数量上限。 |
| `auth.credential_page_size` | 整数 > 0 | `50` | 凭据列表的默认及最大页大小。 |

### `ingest` 字段

| 字段 | 允许的类型或取值 | 生效默认值 | 用途或依赖 |
| --- | --- | --- | --- |
| `ingest` | 对象 | 映射 | 嵌套设置，子字段见下方。 |
| `ingest.max_bytes` | 整数 > 0 | `131072` | 单次 interaction retain 请求的消息正文合计最多 128 KB，按 UTF-8 字节计，排除 JSON 结构和元数据。 |
| `ingest.max_messages` | 整数 > 0 | `128` | 单次 interaction retain 的消息条数上限。 |
| `ingest.conversation_batching.enabled` | 布尔值 | `false` | true 选择阈值策略，false 选择固定窗口策略；不关闭轮次接收。 |
| `ingest.conversation_batching.window_seconds` | 整数 > 0 | `180` | 从批次首个已接收轮次起计算的固定窗口秒数。 |
| `ingest.conversation_batching.max_turns` | 整数 > 0 | `30` | 触发阈值批次的轮次数。 |
| `ingest.conversation_batching.idle_seconds` | 整数 > 0 | `1800` | 阈值批次距最后一个已接收轮次的空闲秒数。 |
| `ingest.conversation_batching.max_estimated_tokens` | 整数 > 0 | `100000` | 批次内已接收轮次按固定规则估算的 token 总量阈值。 |

### `queue` 字段

| 字段 | 允许的类型或取值 | 生效默认值 | 用途或依赖 |
| --- | --- | --- | --- |
| `queue` | 对象 | 映射 | 嵌套设置，子字段见下方。 |
| `queue.max_pending_per_user` | 整数 > 0 | `1000` | 跨副本每用户待处理根工作上限，不计依赖子工作。 |

### `provider` 字段

| 字段 | 允许的类型或取值 | 生效默认值 | 用途或依赖 |
| --- | --- | --- | --- |
| `provider` | 对象 | 映射 | 嵌套设置，子字段见下方。 |
| `provider.llm_concurrency` | 整数 > 0 | `32` | 生成、决策及语音识别调用的跨副本并发准入上限。 |
| `provider.embedding_concurrency` | 整数 > 0 | `8` | 跨副本向量调用并发上限。 |
| `provider.embedding_search_reserved` | 整数 ≥ 0 | `0` | 从后台向量调用并发上限中扣除此数量，为前台搜索保留空间。前台仍受向量调用总上限约束。 |
| `provider.rerank_concurrency` | 整数 > 0 | `4` | 每个模型客户端的重排并发上限，没有部署共享许可。 |

### `user` 字段

| 字段 | 允许的类型或取值 | 生效默认值 | 用途或依赖 |
| --- | --- | --- | --- |
| `user` | 对象 | 映射 | 嵌套设置，子字段见下方。 |
| `user.concurrency` | 整数 > 0 | `2` | 跨副本每用户同时领取的 worker 工作上限。 |

### `trace` 字段

| 字段 | 允许的类型或取值 | 生效默认值 | 用途或依赖 |
| --- | --- | --- | --- |
| `trace` | 对象 | 映射 | 嵌套设置，子字段见下方。 |
| `trace.content_retention_days` | 整数 > 0 | `7` | 记录的上下文和重放产物超过此天数后不可用，系统不会自动清除。 |
| `trace.metadata_retention_days` | 整数 > 0 | `30` | trace 记录在此期限内可查询，系统不会自动从数据库删除该记录。 |

### `export` 字段

| 字段 | 允许的类型或取值 | 生效默认值 | 用途或依赖 |
| --- | --- | --- | --- |
| `export` | 对象 | 映射 | 嵌套设置，子字段见下方。 |
| `export.retention_hours` | 整数 > 0 | `24` | 导出下载/访问有效小时数。过期不清除存储分块。 |

### `models` 字段

| 字段 | 允许的类型或取值 | 生效默认值 | 用途或依赖 |
| --- | --- | --- | --- |
| `models` | 对象 | 映射 | 嵌套设置，子字段见下方。 |
| `models.vlm` | 对象 或 null | 映射 | 所有生成式角色共用此 VLM 绑定。 |
| `models.vlm.protocol` | "openai_chat", "openai_responses", "anthropic_messages", "gemini_generate_content" | `"openai_chat"` | 选择生成请求和响应格式。 |
| `models.vlm.provider_output_token_bound` | 整数 ≥ 1024 或 null | `null` | Chat 和 Gemini 的严格预算要求声明服务商保证的输出上限，仅做本地预留。Messages 将其作为必填 `max_tokens`，默认 128,000。请根据服务商与模型支持的上限设置。 |
| `models.vlm.reasoning_split` | 布尔值 或 null | `null` | 仅 Chat 协议支持此扩展。`null` 时省略，`true` 和 `false` 原样发送。 |
| `models.vlm.reasoning_mode` | "legacy_chat", "effort", "provider_default" | `"legacy_chat"` | `legacy_chat` 沿用现有请求方式，`effort` 发送协议原生的推理强度设置，`provider_default` 省略推理控制参数。 |
| `models.vlm.model` | 字符串长度 ≥ 1 或 null | `null` | 直接指定供应商模型标识。`model` 和 `model_env` 必须且只能配置一项。将继承的 `model_env` 设为 `null` 可清除该值。 |
| `models.vlm.model_env` | 字符串长度 ≥ 1 或 null | `"VLM_MODEL"` | 保存共享生成模型标识的环境变量。 |
| `models.vlm.endpoint_env` | 字符串长度 ≥ 1 | `"VLM_BASE_URL"` | 保存协议基础 URL 的环境变量。路径规则见 [运维指南](../docs/zh/operations.md)。 |
| `models.vlm.api_key_env` | 字符串长度 ≥ 1 或 null | `"VLM_API_KEY"` | 保存 API 凭据的环境变量。 |
| `models.reasoning_effort` | 对象 | 映射 | 各角色的推理强度。角色设为 `null` 时禁用。请求中发送的参数由 `reasoning_mode` 决定。 |
| `models.reasoning_effort.extraction` | "none", "low", "high", "max" 或 null | `"low"` | 非 null 值启用事实提取及 Resource 视觉处理。请求参数由 `models.vlm.reasoning_mode` 决定。 |
| `models.reasoning_effort.insights` | "none", "low", "high", "max" 或 null | `"low"` | 使用 `none`、`low`、`high` 或 `max` 启用L2 Insight 合成，设为 `null` 时禁用。请求中发送的参数由 VLM 的 `reasoning_mode` 决定。 |
| `models.reasoning_effort.abstract` | "none", "low", "high", "max" 或 null | `"low"` | 使用 `none`、`low`、`high` 或 `max` 启用Resource 摘要，设为 `null` 时禁用。请求中发送的参数由 VLM 的 `reasoning_mode` 决定。 |
| `models.reasoning_effort.profile` | "none", "low", "high", "max" 或 null | `"low"` | 非 null 值启用 Profile 生成，包括显式和自动刷新。请求参数由 `models.vlm.reasoning_mode` 决定。 |
| `models.reasoning_effort.planner` | "none", "low", "high", "max" 或 null | `null` | 使用 `none`、`low`、`high` 或 `max` 启用查询分解，设为 `null` 时禁用。请求中发送的参数由 VLM 的 `reasoning_mode` 决定。 |
| `models.embedding` | 对象 或 null | 映射 | 文本向量绑定，可选启用图像向量。 |
| `models.embedding.protocol` | "openai_compatible", "kinfra_multimodal", "gemini_embed_content" | `"openai_compatible"` | 分别使用 `/embeddings`、`/embeddings/multimodal` 或 `/models/{model}:batchEmbedContents`。[Kinfra 配置](../docs/zh/operations.md#向量索引策略) |
| `models.embedding.model` | 字符串长度 ≥ 1 或 null | `null` | 直接指定供应商模型标识。`model` 和 `model_env` 必须且只能配置一项。将继承的 `model_env` 设为 `null` 可清除该值。 |
| `models.embedding.model_env` | 字符串长度 ≥ 1 或 null | `"OAM_EMBEDDING_MODEL"` | 保存供应商模型标识的环境变量名称，与 `model` 互斥。 |
| `models.embedding.endpoint_env` | 字符串长度 ≥ 1 | `"OAM_EMBEDDING_URL"` | 保存 HTTP(S) 基础 URL 的环境变量名称。协议路径按上文说明追加。 |
| `models.embedding.api_key_env` | 字符串长度 ≥ 1 或 null | `"OAM_EMBEDDING_KEY"` | 凭据环境变量名称。设为 `null` 时省略凭据，否则该变量必须解析为非空白值。 |
| `models.embedding.capabilities` | 能力列表 | `["embeddings"]` | 用 `[embeddings, image_embeddings]` 启用同一向量空间中的 PNG 输入。向量维度必须符合 `index.embedding_dimensions`。 |
| `models.embedding.query_prefix` | 字符串或 null | `null` | 查询向量编码使用的指令，包含尾部分隔符。null 继承模型默认格式。EmbeddingGemma 2 使用完整搜索前缀，其他模型默认使用空前缀。 |
| `models.embedding.passage_prefix` | 字符串或 null | `null` | 写入文本向量时使用的字面前缀。null 继承模型或 Resource 格式，`""` 直接发送原始文本。 |
| `models.embedding.tokenizer` | 对象 或 "auto", "openai", "qwen" 或 null | `"auto"` | `auto` 选择对应的模型配置。标量预设包括 `openai`（8192）和 `qwen`（32768）。配置分词器对象可选择本地计数器。`null` 沿用通用计数器。 |
| `models.embedding.tokenizer.type` | "oam-unicode-quarter-v1", "o200k_base", "cl100k_base", "tokenizer_json" | 配置父项时必填 | 本地计数器可使用指定词表、按 Unicode 字符数的四分之一估算，或读取本地 `tokenizer_json` 文件。 |
| `models.embedding.tokenizer.file_env` | 字符串长度 ≥ 1 或 null | `null`（已配置父项时） | 保存本地 tokenizer JSON 文件路径的环境变量。仅在类型为 `tokenizer_json` 时必填，其他类型不得设置。 |
| `models.embedding.tokenizer.add_special_tokens` | 布尔值 | `false`（已配置父项时） | 只有 `tokenizer_json` 可以加入特殊 token。使用指定词表或估算方式时必须为 `false`。 |
| `models.embedding.max_input_tokens` | 整数 > 0 或 "auto" 或 null | `"auto"` | 单条输入上限。`auto` 优先采用标量 tokenizer 预设，否则按模型标识选择。OpenAI 或未知模型为 8192，Qwen3 或腾讯 KinFRA 文本模型为 32768。null 移除本地单条输入上限。段落输入可能截短。召回查询超限时跳过向量检索。 |
| `models.embedding.max_request_tokens` | 整数 > 0 或 "auto" 或 null | `"auto"` | 整个请求的 token 上限。`auto` 依据模型标识选择，与 tokenizer 预设无关。OpenAI 为 300000，其余模型无额外限制。null 关闭此上限。超限请求在发送 HTTP 前被拒绝。 |
| `models.embedding.max_request_items` | 整数 > 0 或 "auto" 或 null | `"auto"` | `auto` 为 OpenAI 设定 2048 条、为腾讯 KinFRA 文本模型设定 128 条，其他模型不加本地条数上限。原生多模态协议每次请求只发送一个独立输入。 |
| `models.reranker` | 对象 或 null | `null` | 可供 Normal 和 Deep 召回使用的可选重排器。 |
| `models.reranker.protocol` | "openai_compatible", "dashscope_rerank" | 配置父项时必填 | `openai_compatible` 追加 `/rerank`，`dashscope_rerank` 使用 DashScope 原生路径。Resource 的 `text_image` 模式要求使用 DashScope。 |
| `models.reranker.model` | 字符串长度 ≥ 1 或 null | `null`（已配置父项时） | 直接指定供应商模型标识。`model` 和 `model_env` 必须且只能配置一项。将继承的 `model_env` 设为 `null` 可清除该值。 |
| `models.reranker.model_env` | 字符串长度 ≥ 1 或 null | `null`（已配置父项时） | 保存供应商模型标识的环境变量名称，与 `model` 互斥。 |
| `models.reranker.endpoint_env` | 字符串长度 ≥ 1 | 配置父项时必填 | 保存 HTTP(S) 基础 URL 的环境变量名称。协议路径按上文说明追加。 |
| `models.reranker.api_key_env` | 字符串长度 ≥ 1 或 null | `null`（已配置父项时） | 凭据环境变量名称。设为 `null` 时省略凭据，否则该变量必须解析为非空白值。 |
| `models.decision` | 对象 或 null | 映射 | 仅当 `enabled` 开启且 `model_env` 包含非空白的模型标识时生效。该绑定独立于 VLM 路由，且不会启用自动 L2 或 Profile 策略。 |
| `models.decision.enabled` | 布尔值 | `false` | 启用独立的决策路由。模型变量为空白时仍无法解析该路由。对页面评分还要求启用 `page_decision_enabled`。 |
| `models.decision.model_env` | 字符串长度 ≥ 1 | `"DECISION_MODEL"` | 保存模型标识的环境变量。变量为空白时禁用决策路由。 |
| `models.decision.endpoint_env` | 字符串长度 ≥ 1 | `"DECISION_BASE_URL"` | 保存决策服务 HTTP(S) 基础 URL 的环境变量。 |
| `models.decision.api_key_env` | 字符串长度 ≥ 1 | `"DECISION_API_KEY"` | 必填的凭据环境变量。路由启用时，该变量必须解析为非空白值。 |

### 跨字段与运维约束

写入容量必须小于请求容量，写入会占用请求名额。为搜索预留的向量并发数必须小于向量总并发数。连接池最小值不能超过 API 或 worker 的最大值，获取连接的超时必须有限。连接池大小按进程计算。请求与索引准入以及 LLM 与向量调用的并发名额在副本之间共享。重排并发上限按客户端计算。

切段目标大小不能超过最大值。每个预设的 `max_results` 和非 `null` 的 `rerank_candidates` 都不能超过 `fused_candidates`。四个 FTS 权重必须为 [0, 1] 区间内的有限数值，按 D/C/B/A 排列。各检索通道的权重必须为正值。通过开关禁用相应的图检索路径。

使用 EmbeddingGemma 2 时，请配置兼容的 768 维索引。模型默认使用 `"task: search result | query: "` 编码查询，使用 `"title: none | text: "` 编码文本。新接收的轻量模式资料会在条件允许时自动填充段落向量输入中的标题。可设置 `passage_prefix: ""` 使用原始文本。如需索引图像，请启用文本和图像两种嵌入能力。分词器和输入上限应与服务端模型一致。[向量格式建议](../docs/embedding-format-tips.md)

根据供应商支持的输入格式配置 `models.embedding.capabilities`。Resource 的 `text_image` 模式要求 DashScope 重排器，即使页面重排开关为 `false`。PDF 页面和版面单元的向量需要支持图像的向量模型。纯文本向量模型仍支持普通 PDF 段落检索。

工作负载中的 `max_output_tokens` 只用于提示词，目标为参考值的 85%，向下取整，保留更短的任务要求。Chat、Responses 和 Gemini 省略输出长度参数。Messages 使用单独的服务端上限。严格索引预算按请求字节数和服务端上限预留，Chat 或 Gemini 未声明上限时拒绝派发。Responses 暂不支持严格索引预算。预算不足时保留已完成的检查点。

从 `GET /v1/capabilities` 可查看生效模式 `none`、`shared_key` 或 `api_key`。无密钥服务仅限私有环境访问。共享根密钥可访问所属租户内的用户，个人密钥仅绑定一个用户。详见[初始化与凭据](../docs/zh/operations.md#3-初始化与凭据)。

Profile 刷新间隔设为 0 会移除间隔，但不会关闭自动刷新；触发时机由全局、用户及画像层级的生效策略决定。`retry.max_attempts` 统计持久化任务的尝试次数，包含首次尝试。每次 HTTP 调用内部的重试单独计算。来源批次覆盖设为非 `null` 时，必须提供全部三个子字段，仅影响按来源策略组装的 L2 批次，并保留 L1 上限。关闭 Insights 会保留 L1 证据。

运维人员负责备份及存储数据的保留策略。跟踪的保留期限决定能否查询和重放，导出的保留期限决定能否下载。

实现见[配置 schema 与合并](../src/oam/config.py)、[CLI 配置选择](../src/oam/cli.py)、[模型绑定解析](../src/oam/models/bindings.py)、[请求格式](../src/oam/models/protocols.py)、[向量准入](../src/oam/models/embedding_inputs.py)、[来源归属](../src/oam/indexing/chunker.py)和[索引代次标识](../src/oam/indexing/identity.py)。

## 1. 图扩展模式

检索 **通道（arm）** 负责生成一个排好序的候选列表。直接向量检索通过语义相似度查找证据；图检索通道则从已匹配的事实出发，通过已存储的实体、语义链接或因果链接扩展到相关事实。

**语义图扩展与直接向量检索是两个不同的步骤。** 直接向量检索比较完整查询的向量与已索引证据的向量。语义链接扩展则从直接向量检索已经找到的事实出发，沿着已存储的链接查找相似事实：

| 路径 | 比较对象 | 候选发现方式 |
|---|---|---|
| 直接向量检索 | 查询与已索引证据 | `查询 → 匹配证据` |
| 语义链接扩展 | 已召回的种子事实与其他事实 | `查询 → 种子事实 → 已存储的语义邻居` |

三种召回模式都在查询向量生成成功时使用直接向量检索，独立于图扩展设置。可选的语义链接扩展可以找回间接证据。与种子事实相似的事实也可能引入相邻话题的噪声。

`search.fast.entity_semantic_graph`、`search.normal.entity_semantic_graph` 和 `search.deep.entity_semantic_graph` 分别为三种召回模式选择实体图扩展和语义图扩展：

| `entity_semantic_graph` 值 | 实体及别名扩展 | 已存储的语义链接扩展 |
|---|---|---|
| `"off"` | 关闭 | 关闭 |
| `light` | 启用 | 关闭 |
| `full` | 启用 | 启用 |
| `corroborated` | 排序后核实共同实体或唯一的别名关联 | 补入后续事实时核实同一种子事实的语义链接 |

三种模式均可通过预设或 `overrides.entity_semantic_graph` 选择 `corroborated`。该选项保留直接排序，最多补充一处有独立依据的后续用户原文、别名关联原文或明确引用的早期用户陈述。需要返回原文，且 `fact_source_bodies` 为 `required`。时间窗口、因果遍历、页面排序或包含其他结果类型时跳过补充。启用 `query_entity_boost` 后，唯一且无歧义的别名命中可利用剩余预算。需要更广泛的别名扩展时可选择 `light`。[证据选择规则](../docs/zh/indexing-retrieval.md)

实体图扩展查找与已召回事实共享同一已存储实体 ID 的其他事实，包括有来源支持的该实体别名。各模式的设置键为 `entity_semantic_graph`。未知键无法通过校验。

实体图扩展和语义图扩展可按需配置，不必始终同时启用。在 YAML 中必须给 `"off"` 加引号。设置 `entity_semantic_graph: "off"` 后，仍保留直接向量检索、词法检索及其配置的实体名加权，以及适用时间窗口时的时间检索。

在 Fast 模式下，`fast_graph: true` 选择 `light`，`false` 选择 `"off"`。省略或设为 null 时，优先采用请求的 `overrides.entity_semantic_graph`，其次采用已配置的预设值。因果遍历有独立设置。参见[召回 API](../docs/zh/api.md#召回)。

## 2. 独立的因果控制

因果链接表示明确的“结果 → 原因”关系，以 `caused_by` 存储。语义扩展和因果扩展使用不同的关系：

| 方面 | 语义链接扩展 | 因果扩展 |
|---|---|---|
| 关系 | 含义相似，不表达因果判断。 | 来源明确说明某个结果有特定原因。 |
| 链接创建 | 事实之间的向量相似度。 | 模型提取并验证有来源支持的 `caused_by` 字段。 |
| 遍历 | 从种子事实出发，双向各一跳。 | 沿“结果 → 原因”方向，最多两跳。 |
| 召回控制 | 每种模式的 `entity_semantic_graph: full`。 | 共用的 `search.causal_graph: true`，独立于 `entity_semantic_graph`。 |

对于来源中的“因为房租上涨，我推迟了搬家”，因果扩展可以沿着 `推迟搬家 → 房租上涨` 查找。语义扩展则可能把搬家事实连接到另一条关于找公寓的事实。后者是相关信息，不是已经确立的原因。仅有时间先后、共同提及或相似性，不能建立因果链接。

因果开关将链接创建与链接使用分开：

| 设置 | 阶段 | 设为 `true` 时的作用 |
|---|---|---|
| `index.enable_causal_graph` | 索引 | 提取并存储通过验证的因果链接。 |
| `search.causal_graph` | Fast、Normal 和 Deep 召回 | 沿现有的出向因果链接查找。 |

图检索通道沿出向因果路径最多遍历两跳。共用的 `search.causal_graph` 开关也允许时间遍历使用出向因果链接，受各项时间预算约束。关闭此开关后，普通时间链接和日期处理仍可用。

这些开关相互独立。`entity_semantic_graph: "off"` 配合 `causal_graph: true` 可以只启用因果图扩展。启用因果索引不会自动启用因果召回，启用因果召回也不会创建缺失的链接。即使因果索引当前关闭，召回仍可使用先前已存储的因果链接。仅修改召回开关不需要重新索引；修改索引开关会改变提取配方，且不会为旧事实补建链接。

关闭因果索引时，提取仍保留有来源支持的事实、实体、时间标注、文本中的明确原因和状态更新，但会丢弃结构化的 `caused_by` 值。

## 3. 图检索的融合权重

`search.normal_arm_weights.graph` 控制 Normal 和 Deep 在排名融合时为合并后的图检索通道赋予的权重。已启用的实体、语义和因果邻居共同贡献给这个通道，不会分别获得三个融合票。该权重适用于 `light`、`full` 和因果遍历，不影响 `corroborated` 的排序后检查。

每个已执行的通道为候选贡献 `weight / (search.rrf_k + rank)`，其中排名从 1 开始。当前 Normal 和 Deep 模式中，词法、直接向量和时间通道的权重为 `1.0`，图检索通道为 `0.1`。在排名相同时，图检索的贡献是直接向量或词法检索的十分之一。被多个通道找到的候选会累加各通道的贡献。可选的 Normal 和 Deep 模式重排在融合之后执行。

Fast 召回为各通道使用相同权重，启用图扩展时也使用相同权重。`normal_arm_weights` 仅适用于 Normal 和 Deep。Fast 始终跳过模型重排。图权重 `0.1` 既不是相似度阈值，也不表示图结果占 10% 的配额。

`search.lexical_ranker` 对三种召回模式默认使用 `bm25`，以数据所有者范围内的 BM25 得分加上两倍的位置覆盖密度得分（cover density）对普通全文匹配排序。设置为 `fts` 时仅使用覆盖密度。两种设置都通过 `search.fts_rank_weights` 配置正文、图注、标题层级和文档标题的权重，并沿用相同的排序模式和候选上限。PostgreSQL 在两种设置下都会维护 BM25 索引数据。[索引与检索](../docs/zh/indexing-retrieval.md#6-候选检索与排序)

`search.lexical_ranking` 对三种召回模式均默认为 `whole_query`，将命中任一所选查询词项的候选统一排序。设为 `per_term` 时，每个词项分别排序后再融合。三种模式也默认启用相邻用户上下文，每段可选相邻原文最多保留 1,000 个字符。这三个字段共用于 `search` 下。单次请求的 `overrides` 对象也可以覆盖这三个字段。

```yaml
search:
  lexical_ranking: whole_query
  adjacent_user_context: true
  adjacent_user_context_max_chars: 1000
```

## 4. 为什么已测试的配置关闭语义图扩展和因果扩展

LME-500 的 8k Fast FTS+BM25 和 18k Normal FTS 评测均关闭图扩展。11 月 19 日的 BEAM-10M 评测保留实体及别名扩展。三组评测均关闭语义链接扩展和因果扩展。[11 月 19 日 BEAM-10M 评测配置](../docs/zh/benchmarks.md#november-19-oam-and-hindsight-comparison)

| 评测负载 | 召回模式 | `entity_semantic_graph` | `causal_graph` | 使用的图扩展 |
|---|---|---|---|---|
| LME-500，8k FTS+BM25 | `fast` | `"off"` | `false` | 无。 |
| LME-500，18k FTS | `normal` | `"off"` | `false` | 无。 |
| 11 月 19 日 BEAM-10M | `normal` | `light` | `false` | 仅实体及别名扩展。 |

这些配置也都关闭因果索引。它们保留直接向量语义检索、词法检索、适用时的时间检索、原始来源证据，以及事实文本中保留的明确原因。关于原因的问题仍可直接检索这些原因；已存储的因果边是额外的检索路径，不是回答“为什么”的前提。

调优先将图权重从 `1.0` 降至 `0.1`，随后关闭语义链接扩展和因果扩展。BEAM 保留的实体及别名扩展使用 `0.1`；两种 LME 配置均关闭图扩展。

调优观察支持保守扩展：范围较广的图邻居可能加入偏离主题的上下文，并挤占有用证据。尚未对各类扩展分别验证的候选解释是：事实之间的相似性可能偏离查询，而明确记录的原因也可能与当前问题无关。额外候选会竞争有限的检索和上下文容量，因此连接更多证据并不自动意味着回答更好。

已评测的配置能够说明当时选择了哪些路径，但不能分别确定关闭语义链接与关闭因果链接对噪声、上下文 token、准确率和延迟的独立影响。一项图权重实验观察到较广的邻居挤占有用证据，这支持保守赋权，但不等于分别完成了两种扩展的开关对照测试。应区分特定负载下的调优结论与“某类关系普遍有害”这样的判断。

设计优先级是在索引 token 预算内，通过相关且有来源支持的上下文提供准确回答。好的智能体记忆不需要最大限度的图复杂度。保留简单且有效的检索路径；只有在条件一致的对照测试证明额外扩展能够找回所需证据，且不会带来不可接受的噪声、延迟或成本时，才启用它。更丰富的图结构是实现目标的手段，本身不是成功标准。

### 4.1. 由智能体决定何时追查原因

**DNOE（do not overengineer，不过度设计）：** 保持日常召回简单，复用智能体现有的 ReAct 推理与工具调用循环。

- **智能体记忆：** 在上下文和延迟预算内检索相关且有来源支持的证据。
- **ReAct 循环：** 判断任务是否需要因果推理或补充证据，再发起有针对性的后续调用。

1. 通过 `fast`、`normal` 或 `deep` 获取初始证据；基础的直接向量语义检索始终启用。
2. 如果重要原因缺失或含糊，发起有针对性的后续召回查询，并检查支持它的来源证据。
3. 根据有证据支持的原因组织解释；当来源只能证明时间先后或相关性时，保留不确定性。

智能体可在任一召回模式的后续请求中设置 `overrides.causal_graph: true`，沿已存储的因果链接查找。省略该请求字段时，三种模式均使用运维配置中的共用默认值。

预期收益是在保护回答准确率和召回延迟的同时，减少无关上下文与不必要的上下文 token。是否进一步追查因果取决于实际任务，由智能体工作流负责。

## 5. 默认值与示例

Fast、Normal 和 Deep 使用下表中的数值预设。OAM 按显式请求参数、集合设置、运维设置、YAML 的优先顺序确定 `recall_level` 和上下文预算。内置 YAML 的 `search.default_recall_level` 为 `fast`。上下文上限统计完整渲染后的证据。完整证据组超出剩余预算时会被跳过，后续较小的组仍可进入上下文。

| 模式 | 上下文 tokens | 通道候选 | 融合候选 | 时间节点 | 来源种子 | 每个结果池上限 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Fast | 8,000 | 64 | 128 | 64 | 36 | 88 |
| Normal | 12,000 | 96 | 128 | 200 | 36 | 128 |
| Deep | 16,000 | 96 | 154 | 200 | 36 | 154 |

单次直接召回的默认截止时间为 Fast 3 秒、Normal 和 Deep 5 秒。批量和规划召回将所选模式的一份上下文预算分给各个子查询。运维 YAML 中通过校验的预设数值优先于默认值。仅修改召回预设不会改变索引代次。[运维配置](../docs/zh/operations.md#1-配置)

11 月 19 日的 BEAM-10M 评测使用原 Normal 24k 配置和 FTS 排序。11 月 27 日的评测使用 12,000 tokens 上限，并在评测程序中加入实验性的原文恢复步骤。每项成绩对应各自的评测配置。[BEAM-10M 评测配置](../docs/zh/benchmarks.md#3-beam-10m)

Normal 和 Deep 默认在排序后核实补充证据。Fast 使用直接检索路径。

| 模式 | `entity_semantic_graph` | `causal_graph` | 已启用的图扩展 |
|---|---|---|---|
| `fast` | `"off"` | `false` | 无，除非请求覆盖配置。 |
| `normal` | `corroborated` | `false` | 排序后核实后续陈述或别名关联，不参与图投票。 |
| `deep` | `corroborated` | `false` | 排序后核实后续陈述或别名关联，不参与图投票。 |

默认配置在 `search` 下定义共用召回策略，并为每种模式分别指定实体图选项。[完整默认值](defaults.yaml)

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

要恢复 Normal 和 Deep 之前的行为，请分别选择 `light`。实体及别名命中以 `0.1` 的权重参与图投票。因果遍历和因果提取默认关闭。要关闭某种模式的全部图扩展，将该模式的 `entity_semantic_graph` 设为 `"off"`，并将三种模式共用的 `search.causal_graph` 设为 `false`。

召回诊断将选定的 `entity_semantic_graph` 值记录为 `graph`，并同时报告 `causal_graph` 和 `executed_arms`；检查这些字段可以区分已配置的路径与实际执行的通道。实现入口：[召回服务](../src/oam/retrieval/service.py)、[图检索仓储](../src/oam/retrieval/repository.py)、[语义链接构建](../src/oam/indexing/links.py)、[提取](../src/oam/indexing/extraction.py)和[配置模型](../src/oam/config.py)。

### 5.1. 部分匹配筛选

Fast、Normal 和 Deep 共用 `search.partial_match_gate`。默认值 `user_fact_exchange` 在组装上下文前筛除相关性证据较弱的对话候选。`"off"` 会关闭该筛选。三种召回模式均支持这两个值。可通过 `overrides.partial_match_gate` 为单次请求选择值。[完整默认值](defaults.yaml)

假设查询是“我付过研讨会的费用吗？”。一条排名靠后的助手回复讲的是如何报名，也可能因为包含“研讨会”而被召回。如果这条回复仅属于部分词项匹配，并且向量检索没有找到引用同一对话版本中紧邻其前的那条用户消息的事实，筛选就可以将它排除，为付款证据留出空间。筛除一条派生事实，还可能省下该事实所需来源原文占用的空间。

筛选在直接向量检索成功后执行。若限定范围内的向量结果同时包含由用户原文支持的事实及其引用的确切用户原文，间接匹配的助手原文便可通过该轮对话的证据获得准入。若向量检索命中用户事实，且词法种子前缀同时包含该事实及其引用的原文，对应的助手事实也可以通过。OAM 还支持回复本身有词法匹配事实的情况。词法排名第一的用户事实必须引用词法来源候选前列的用户原文，且该原文还需命中向量检索或个人证据通道。紧随该用户消息的助手原文及引用它的事实都要命中词法检索，且只能有一个符合条件的回复段落。为减少话题切换造成的误召回，用户消息紧前方的助手原文须同时命中向量和词法检索。回复事实的一条已核验引文须与该原文的同一段落有两处独立的词项匹配。三条消息须属于同一来源的同一版本。回复原文仍按自身排名参与装配。该规则不会额外放行助手事实或相邻回复。直接向量、严格词项、图检索和实体名命中均可独立通过筛选，符合条件的词项命中用户原文、个人证据用户原文、恢复的用户原文及首条符合条件的词项匹配对话原文也可通过。上下文预算与必需支持规则仍然适用。[局部证据逻辑](../src/oam/retrieval/local_context.py) · [召回选择](../src/oam/retrieval/service.py)

此前对同一组 13 道题进行 Fast 对照测试时，开启筛选后，渲染后的上下文 token 数减少了 34.1%，保留的跟踪证据段落从 9/16 增至 12/16。平均检索延迟接近，开启时约为 410 毫秒，关闭时约为 412 毫秒。单次请求可查看 `diagnostics.local_context.gate_status` 和 `diagnostics.local_context.filtered_roots`，确认筛选是否执行以及移除了多少候选。

## 6. 来源正文与重排

Fast、Normal 和 Deep 共用 `search.fact_source_bodies`。可通过 `overrides.fact_source_bodies` 为单次请求选择策略。默认值 `required` 在启用 chunks 时保留每个已选事实的完整来源正文。`ranked` 验证相同的完整持久化来源，保留完整事实、真实引用和来源信息，但完整正文必须在恢复和局部证据筛选后，作为独立且合格的原文候选参与竞争。引用所属来源的扩展、仅来源细节和附属可选邻居不会单独插入正文。完整 Insight 组保留其必需支持。`include.chunks: false` 时，三种模式均省略完整原文。去重依据完整且已验证的支持证据。

三种模式均支持实验策略 `fact_source_bodies: assistant_deduplicated`。它先完成普通 `required` 策略的准入、生命周期检查和 token 修剪。只有以下条件同时满足时才移除事实。事实由助手原文支持且未截断，对应的精确完整原文已经选中，时间证据完全一致，并且事实不带检索路径。保留全部原文、用户／混合／未知来源事实及 Insight 必需成员。此策略保留准入和条目顺序，不补入其他候选。若精确 token 数反而增加，则回退到完整 required 表示。被移除事实的 ID 记录于 `diagnostics.context_budget.assistant_deduplicated_fact_ids`；此实验策略没有通用准确率保证。

实验值 `ranked_deduplicated` 使用相同的 ranked 准入，仅当精确来源定位与唯一引用均有效、全部时间证据一致且事实不带检索路径时，用已选中的完整原文替换普通事实。节选和截断原文不能替代事实。原文保留其来源组的相关性位置及完整文本；未匹配事实与 Insight 必需支持保持不变。去重仅释放渲染 token 空间，仍预留原有的 learned/original 池配额。`diagnostics.context_budget.source_deduplicated_fact_ids` 记录替换事实。此策略没有已测得的准确率保证。

Normal 和 Deep 可使用 `models.reranker`，在组装上下文前对融合后的候选文本评分。当符合条件的页面检索返回 Resource 候选时，Normal 使用下文的页面排序流程，即使两个页面模型排序开关都已关闭。两种模式的 `rerank_candidates` 默认均为 48。普通重排时，设为 null 会发送完整的有界融合列表。Fast 跳过模型重排。

整篇文本及 PDF 页面投影需要配置具备 `image_embeddings` 能力的向量绑定。启用了页面投影的索引代次支持这两类投影。设置 `resource.pdf_layout_text_grouping: true` 也可为既有集合中新接收的 PDF 建立页面投影。整篇文本格式化后还须符合向量限制。普通段落检索仍可用。像素索引未启用时，生成模式下独立上传的 PNG 和 JPEG 使用视觉模型生成的文本。其他仅含图像的格式需要像素索引才能生成可检索的证据。

召回对带有效前缀的完整查询生成向量。带前缀的查询超出向量输入上限时，继续词法召回，并在诊断中报告向量检索降级。

`search.resource_document_guidance` 默认为 `false`。开启后，普通 Normal 重排可在选定的纯文本 Resource 内补充相关段落，并在上下文预算内附加符合条件的相邻段落。该路径要求配置重排器、请求 `include.chunks` 或 `include.ranked_pages`、没有时间窗口，且候选列表由符合条件的纯文本 Resource 段落组成。可使用现有索引。

PDF 段落及页面文本单元的向量请求按已配置的条目数和 token 上限分批。重试复用段落标识和文本匹配的已完成向量检查点；渲染页面的图像向量保留独立检查点。分批不改变引用的原文。[向量工作进程](../src/oam/workers/index_source.py) · [页面投影](../src/oam/resources/page_embeddings.py)

### Resource 排序流水线选项

Normal 召回找到符合条件的 Resource 页面，且请求设置了 `include.chunks: true` 或 `include.ranked_pages: true` 时，以下配置生效。页面排序需要配置具备 `image_embeddings` 能力的绑定，并存在符合条件的页面向量。调整任一排序开关时，可复用该代次。

所有配置都先融合可用的检索结果，包括词法和向量匹配。排序阶段的开关开启且模型路由已激活时，该阶段才参与排序。

| 页面排序 | 实际决策阶段 | 实际重排阶段 | 页面排序规则 |
|---|---|---|---|
| 检索融合 | 未启用 | 未启用 | 使用融合后的页面排序。 |
| 决策模型 | 已启用 | 未启用 | 决策模型为符合条件的页面打分，并判断 PDF 的适用性。本地 PDF 文本单元排序可进一步调整排名较低的结果。 |
| 决策模型加辅助重排 | 已启用 | 已启用 | 决策模型提供主排序并判断 PDF 的适用性。辅助重排分数可进一步调整排序。 |
| 重排器主排序 | 未启用 | 已启用 | 重排器为检索得到的页面候选排序。 |

`resource.page_decision_enabled` 默认为 `true`。决策模型为页面打分还需要设置 `models.decision.enabled: true` 并配置决策路由。默认绑定分别从 `DECISION_MODEL`、`DECISION_BASE_URL` 和 `DECISION_API_KEY` 读取模型标识、端点和 API 密钥。`resource.page_reranker_enabled` 默认为 `false`。开启此开关时，请配置 `models.reranker`。同一绑定也可用于 Resource 页面搜索之外的普通 Normal 和 Deep 候选重排。

重排器用于主排序或辅助排序时，`resource.page_reranker_mode: text`（默认值）发送提取出的页面文本。`text_image` 同时发送页面文本与选定的 PDF 渲染页图像，要求 `models.reranker.protocol: dashscope_rerank`。在 `text_image` 模式下启用两个排序阶段并设置 `resource.pdf_visual_rerank_gate: true` 后，如果排名靠前的引用页面与仅按图像检索的排序有足够重合，OAM 可跳过 PDF 辅助重排请求。该开关默认为 `false`。

以下示例使用重排器作为页面主排序器，并传入 PDF 页面图像。请使用支持图像输入的向量模型端点，以及已构建 PDF 页面向量的索引代次。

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

请在部署环境或密钥存储中设置示例引用的环境变量，并填写重排服务商提供的模型标识、基础 URL 和 API 密钥。

独立配置 `resource.plain_text_embedding_opening` 默认为 `false`。在新索引代次中，如果原文开头与段落合计符合向量输入限制，则在纯文本段落的向量输入前加上原文开头最多 40 个词。已有代次沿用原方案。返回的段落及引用仍使用原始证据。

## 7. 时间遍历预算与请求覆盖

只有在请求指定时间窗口，或 OAM 从问题中推断出时间窗口时，才会执行时间遍历。以“去年有哪些变化？”为例，`temporal_nodes` 限制遍历过程中访问的不同节点总数，包括作为起点的事实（种子）。没有可继续扩展的邻居时，遍历就会结束。提高未触及的上限不会增加遍历工作量。

| 预设 | 默认值 | 选择依据 |
| --- | ---: | --- |
| `search.fast.temporal_nodes` | 64 | Fast 控制日常查询的遍历开销。在一次 LME-500 回放中，触发时间遍历的 14 个问题都在访问满 64 个节点前结束。将节点上限从 96 降至 64，同时将每个结果池的上限从 96 降至 88，全部 500 个问题的回答上下文均逐字节一致。 |
| `search.normal.temporal_nodes` | 200 | 较长的时间窗口可能关联大量事实。11 月 27 日的 BEAM-10M 评测中，200 个问题有 40 个触发了时间遍历，其中一个访问了 200 个节点。若将上限设为 100，该次遍历就会提前结束。 |
| `search.deep.temporal_nodes` | 200 | Deep 与 Normal 使用相同的遍历上限。在较早的一次 BEAM-10M 对比中，触及 200 个节点上限的三个问题使用更宽的 300 节点预设后，回答上下文均保持不变。Deep 仍可通过更高的融合候选上限（154 对 128）和更大的上下文预算（16,000 对 12,000 个词元）保留更多证据。 |

调参前先查看 `diagnostics.temporal_stop`。`frontier_exhausted` 表示已无可继续扩展的节点。`node_budget` 表示已达到节点上限。此时提高上限可能增加数据库读取次数，也可能改变证据排名，进而影响哪些证据进入回答上下文。请用相同的问题比较返回的证据和检索延迟。直接时间匹配、`max_results` 和 `context_max_tokens` 均独立于遍历上限。

以下运维配置将 Fast 的遍历预算设为与 Normal 相同。

```yaml
search:
  fast:
    temporal_nodes: 200
```

单次召回可传入 `"recall_level": "fast", "overrides": {"temporal_nodes": 200}`。同一对象也可覆盖所选预设的其他字段及 `causal_graph`、`fact_source_bodies` 等共用设置。未指定字段继承配置。合并后的值复用现有校验，包括候选上限关系；支持 null 的字段可显式清空。未知字段或无效组合会在检索 I/O 前被拒绝。在 Fast 中，旧的非 null `fast_graph` 选项优先于 `overrides.entity_semantic_graph`。直接、批量和规划召回均保留覆盖值。响应的 `diagnostics.search_config` 记录生效预设和共享召回设置。

修改这些召回限制后，既有索引内容继续可用。

## 8. 个人证据候选

`search.fast.personal_evidence_candidates` 默认为 `0`，`search.normal.personal_evidence_candidates` 和 `search.deep.personal_evidence_candidates` 均默认为 `16`。设为 `0` 可关闭该模式的额外检索。启用 `include.chunks` 且存在查询向量时，该通道检索支持当前 L1 偏好或经历的用户原文。候选数不超过 `channel_candidates`，返回的段落与其他证据共用上下文预算。

单次 Fast 请求可用 `"include": {"chunks": true}, "overrides": {"personal_evidence_candidates": 16}` 启用该通道。单次 Normal 或 Deep 请求可用 `"overrides": {"personal_evidence_candidates": 0}` 关闭。当新段落进入融合时，召回跟踪会显示 `personal_evidence` 通道。该选项复用既有查询向量、存储支持和搜索索引。[API 参考](../docs/zh/api.md#3-保存与召回)
