# Open Agent Memory HTTP API

[中文文档](README.md) · [English](../api.md)

## 概述

HTTP/OpenAPI 是 OAM 的核心接入契约。MCP 和宿主插件是可选客户端。`auth.mode` 可选 `standalone` 或 `api_key`。通过 `GET /v1/capabilities` 可查看生效的认证模式。在 `api_key` 模式下，用户密钥绑定租户和 `user_id`，管理员密钥用于管理。保存接口接收会话，资源集合接收文档，画像资料集合接收结构化用户信息。普通召回返回带引用的上下文，答案由调用方生成。本参考描述 OAM v0.4.0 的 API。HTTP 请求省略 `recall_level` 时采用集合默认值，未设置时继承服务器默认值。内置 YAML 选择 Fast。本版变更与升级步骤见[发布记录（英文）](../releases/0.4.0.md)。

## 1. 全局路由

以下路由提供服务状态、能力和界面资源。

- `GET /health/live` 报告 API 进程存活。
- `GET /health/ready` 执行有界的数据库和模式检查、已启用角色的模型配置检查、模型容量接收检查以及适用的内嵌工作进程检查。通过返回 `200`，失败返回 `503` 及脱敏原因。该检查不调用模型。
- `GET /v1/capabilities` 返回契约、配置和当前索引方案标识，以及实现的功能和有效限制。在 `limits.search.default_recall_level` 和 `limits.search` 中的各档预设查看部署默认值。集合的覆盖值由集合检索设置接口提供。`features.deep_recall` 标明支持 Deep。`models.vlm` 和 `models.embedding` 返回此部署解析后的模型标识和协议，绑定无法解析时为 `null`；响应不包含端点、环境变量名或凭据。`models.embedding.modalities` 按生效的向量能力返回 `["text"]` 或 `["text", "image"]`。实际访问能力通过授权的数据操作验证。
- `GET /ui/` 提供同源 Inspector 客户端，网页资源不内嵌用户内容或 API 密钥。可通过 `GET /v1/capabilities` 返回的 `features.inspector_web_login` 查看是否启用[独立的 Inspector 登录密钥](authentication.md#单独设置-inspector-登录密钥)。网页会话使用 HttpOnly Cookie，无权管理凭据、授权或部署设置。

## 2. 管理

选择凭据前，先读取 `GET /v1/capabilities` 返回的 `auth_mode`。镜像默认值、配置方法与访问验证步骤见[认证模式](authentication.md)。在独立模式下，OAM 在无密钥或使用共享根密钥的情况下接收首个会话或资源时创建集合。对未知用户发起召回会返回 HTTP 404（`UserUnavailable`）。

| 配置（`auth.mode`） | 运行时（`auth_mode`） | OAM 如何选择集合 |
| --- | --- | --- |
| `standalone`，无密钥 | `none` | 请求在默认租户中指定用户。任何能访问服务的人都可以该用户的身份操作。 |
| `standalone`，有活跃根密钥 | `shared_key` | 根密钥确定租户。应用负责认证调用者并指定获授权的用户 ID。个人密钥仍绑定对应用户。 |
| `api_key` | `api_key` | 个人密钥同时确定租户和用户。根密钥可管理用户和凭据，无权直接打开个人内容。 |

当 `auth.mode` 的最终配置值为 `null` 时，全新无密钥数据库使用仅限环回地址的 `none`，有活跃根密钥的数据库使用 `api_key`。初始化未完成或已有密钥却没有活跃根密钥时，服务会拒绝启动。详见[初始化与升级](operations.md#3-初始化与凭据)。

OAM 忽略 `X-OAM-Tenant`、`X-OAM-User` 和 `X-OAM-Role`。例如，甲乙两家公司都可以有用户 `1001`。采用共享密钥时，应用须根据已认证的企业选择对应凭据，再根据会话权限设置路径或正文中的用户 ID。根密钥只保存在服务端。持有根密钥的个人可以选择该租户的其他用户。

`POST /v1/collections` 接收 `{"user_id":"test-bank"}`，支持无密钥模式、共享根密钥和 Inspector 网页会话。它在调用方所属租户中创建带默认用户权限的空集合，返回 HTTP 201 和仅含 `user_id` 的响应，不签发凭据。ID 已存在时返回 HTTP 409（`CollectionAlreadyExists`）。ID 不能为空，最多 256 个字符，须能作为单个 URL 路径段使用。请避开斜杠、反斜杠、控制字符、`.`、`..` 和 Inspector 静态文件名。个人密钥和 `api_key` 部署无法使用此接口。

`POST /v1/users` 接收租户管理员的 `{"user_id":"lin"}`，原子创建个人集合、绑定用户主体、权限和首个用户密钥。提交后返回 `user_id`、`credential_id` 及仅返回一次的密钥。在 `api_key` 模式下，创建用户不会赋予管理员个人内容访问权。在 `none` 模式下，该接口返回 `503 CapabilityUnavailable`，首次接收会话或资源时也可注册该用户。用户密钥只可保存、召回和查看对应用户的操作。

`GET /v1/users` 列出活跃用户 ID 及最近接收输入时间。在 `none` 模式下使用默认租户，密钥认证时使用管理员所属的租户。可用 `limit`（默认 100，最大 10,000）、从 0 开始的 `offset`（默认 0）、包含边界的 `last_write_at_gte`（带明确 UTC 偏移的 RFC 3339 时间）。先筛选和精确计数，再分页。响应含 `items`、`total`、`limit`、`offset`。每项含 `user_id` 和可为 null 的 `last_write_at`。接收新会话、证据资源或画像资料版本（包括修订）会推进时间，幂等重放、读取、生成画像和后台索引不推进。历史值从已接收来源版本的回执时间回填。同步画像资料的应用应把自己的写入也算入扫描水位。

结果按 `user_id` 字节升序。无已接收输入的用户时间为 null，仅在无时间过滤时匹配。页面与总数共用数据库快照，即使偏移返回空页。不同请求各自读取当前状态，写入可能造成跨页重复或遗漏。`offset` 为非负 PostgreSQL 有符号 64 位整数，最大 9,223,372,036,854,775,807。在 `api_key` 和 `shared_key` 模式中，有效用户凭据返回 `403`，缺少管理员凭据或凭据无效时返回 `401`。用户目录在 `none` 模式下接受匿名请求。无效时间或分页返回 `422`。

所有无效用户列表查询参数使用 OpenAPI 的 `HTTPValidationError` 响应：`detail` 数组的各项用 `loc` 标识查询参数，并提供 `msg` 和 `type`。时间参数声明为 `format: date-time`，且必须携带显式 UTC 偏移。

凭据管理签发额外的不透明凭据、列出凭据元数据并撤销凭据。每个密钥仅在签发时返回一次；存储记录仅包含 SHA-256 摘要和不可变的租户及主体绑定。

拒绝根密钥直接读取不意味着对根运维人员保密：签发并获得用户密钥的运维人员可以使用该用户密钥认证。

已实现的凭据路由为 `GET /v1/credentials`、`POST /v1/credentials` 和 `DELETE /v1/credentials/{credential_id}`。签发必须在同租户 `principal_id` 与 `user_id` 中恰选一个，可附带有时区的 `expires_at`；`user_id` 为已有用户签发同级密钥。提交后才返回新密钥。列表接受 `after` 和正整数 `limit`，上限为配置的 `auth.credential_page_size`，返回元数据及 `next_after`。撤销幂等，返回 `revocation_effective_by`，提交后清除本地缓存；不存在和外租户凭据 ID 的响应一致。每次管理请求直接在 PostgreSQL 核验当前凭据。

### 部署级记忆设置

`GET /v1/operator/memory-settings` 返回 `revision`、`baseline`、`overrides` 和 `effective`。三个映射分别给出 `default_recall_level`、`fast_context_max_tokens`、`normal_context_max_tokens`、`deep_context_max_tokens`、`chunk_ingestion_target_estimated_tokens`、`chunk_ingestion_max_estimated_tokens` 和 `index_generation_token_budget` 的 YAML 默认值、已保存覆盖值与生效值。`GET /v1/capabilities` 在 `limits.search` 下公开部署级召回默认值，其中 `config_sha256` 标识启动配置。 即使运维登录未启用，能力接口仍公开生效召回设置。

画像默认值使用 `profile_` 前缀，对应服务器配置文件中 `profile` 下的字段。例如，`profile_max_input_tokens` 表示完整模型输入的 Token 上限，默认值为 1,000,000。可在 `GET /v1/capabilities` 的 `limits.profile` 查看全部生效值。`profile_max_output_tokens` 为输出指导值，设置时不得小于 1,024。清空定时计划会停用它，传入 `null` 会恢复配置文件中的值。新请求和下一轮调度会使用新设置，已接收的刷新任务及其重试保留接收时记录的部署级画像默认值。运维接口要求单次尝试超时大于 0 秒，且不超过 PostgreSQL 语句超时上限 2,147,483.647 秒。升级前未记录设置的任务使用启动配置。用户和单个画像的刷新策略响应通过 `baseline` 返回上一级设置。

`PATCH /v1/operator/memory-settings` 接收变更字段及最近一次读取所得的 `expected_revision`。Token 数值须为不超过 9,007,199,254,740,991 的正整数，生效的切块目标不能超过生效上限。模式须为 `fast`、`normal` 或 `deep`。值为 `null` 时恢复 YAML 默认值，省略字段时保留已保存的值。过期修订返回 `409 MemorySettingsConflict`，无效值返回 `422`。召回覆盖对新请求生效。新接收的来源版本会记录索引设置，供工作进程及重试使用。已完成的索引仍可搜索，先前任务沿用已记录的设置，旧版任务沿用启动默认值。

OAM 通过 `conversation_batching_enabled` 选择阈值策略。默认值为 `false`，会使用 `conversation_batching_window_seconds` 指定的固定窗口，默认 180 秒。开启后使用轮次数、空闲时长和估算 token 三个阈值，对应的 `conversation_batching_max_turns`、`conversation_batching_idle_seconds` 和 `conversation_batching_max_estimated_tokens` 默认分别为 30、1800 和 100000。YAML 基准来自 `ingest.conversation_batching`：将 API 字段前缀 `conversation_batching_` 替换为 `ingest.conversation_batching.` 即为对应配置。此开关选择策略，不关闭采集。新建批次时应用最新设置；已打开批次保留记录的策略。

`GET /v1/operator/monitoring` 返回观测时间、部署级队列计数、最早到期任务的等待时间及最近接收的 20 项操作。队列计数最多采样 10,000 项活跃任务，`has_more` 表示采样已截断。到期任务已达到计划时间，仍须满足准入限制。最近操作只显示类型、状态、时间戳及已记录的生成和嵌入用量总计。响应不包含用户、租户或操作标识及请求内容。

这些路由均接受 `Authorization: Bearer <key>`。凭据可以是部署专用的 `OAM_OPERATOR_API_KEY`，也可以是通过 `auth.memory_settings_administrator` 的 `tenant_id` 和 `credential_id` 指定的有效管理员密钥。请求通过 HTTP 准入后，PostgreSQL 核对指定管理员的当前角色及凭据有效性。凭据无效或未获授权时返回 `401`。角色查询无法访问 PostgreSQL 时返回 `503 CapacityUnavailable`。两种授权方式均未配置时，路由返回 `503`，且 `features.operator_memory_settings` 为 false。`features.administrator_memory_settings` 表示是否已配置管理员授权。[Inspector 配置](memory-web-ui.md#4-管理召回默认设置)

## 3. 保存与召回

使用密钥时发送 `Authorization: Bearer <key>`。无密钥访问时省略此请求头。保存需要 `Idempotency-Key` 唯一标识一次逻辑请求，使用同一键及完全相同的输入重试可复用回执。

独立部署自动注册的用户具有与新建密钥用户相同的资源、来源控制、调试及导出权限。迁移 0012 为新注册用户提供这些权限。0013 仅升级权限完全匹配旧默认的已有断言用户，保留密钥用户和自定义授权。0014 限制注册函数的所有者和执行权限。运维确认既有用户用途后可补足其权限。

写入先解析模式对应的身份，再读取请求体。`api.max_request_bytes` 限制完整编码体，包含 JSON 转义或 multipart 头与元数据，独立于会话文本及资源原件上限。规范默认值为 128 MiB，以能力响应报告的有效值为准。即使无 `Content-Length` 也计入实际字节，超限在进一步缓冲或解析前返回 `413 RequestTooLarge`，并关闭未完成的 multipart 文件。读取有界请求体确认用户和输入类型后，检查用户绑定、权限和输入内容限制，再接收工作或调用模型。

| 路由 | 契约 |
| --- | --- |
| `POST /v1/retain` | 接收 JSON 会话，返回 `202`、持久操作及服务端分配的来源 |
| `POST /v1/users/{user_id}/resources` | 接收文本文档、HTTPS URL 或 multipart 原件，要求 `Idempotency-Key`，返回持久 `202` 来源回执 |
| `POST /v1/users/{user_id}/profile-data` | 接收已注册的 `profile_data_id`、`subtype`、`content`，要求 `Idempotency-Key`，返回 `202` |
| `POST /v1/recall` | 接收 `user_id` 和 `query`，使用显式或配置的`fast`、`normal` 或 `deep` 预设召回，不生成最终回答 |
| `POST /v1/users/{user_id}/memory-citations` | 宿主可[上报回答中的引用](#上报记忆引用)，供后续默认画像刷新时选取证据。 |
| `GET /v1/users/{user_id}/profile` | 读取已保存的默认 `user` 画像正文、引用、发布时间和处理元数据，无需生成 |
| `GET /v1/users/{user_id}/profile/history` 和 `/profiles/{profile_id}/history` | 使用 `memory:read` 权限按版本从新到旧读取[画像历史](profiles.md#画像历史)。将 `next_after` 作为下一页的 `after`。 |
| `POST /v1/users/{user_id}/profile/refresh` | 接受 `mode` 与可选 `instruction` 或 `reset_instruction`，返回 `200` 并零调用复用，或返回 `202` 及持久刷新操作 |
| `POST /v1/users/{user_id}/search-many` | 接收 `queries`，按一个模式共享绝对期限并分配上下文总量，按输入顺序返回每个查询结果 |
| `POST /v1/users/{user_id}/decompose-and-search` | 接收一个查询。使用一次配置的规划器调用产生有界子查询，或说明回退至原始查询，之后运行相同批量路径 |
| `GET /v1/users/{user_id}/resources` and `/resources/{resource_id}` | 列出或检查文档资源、当前版本、段落、摘要状态及操作状态。列表按首次创建时间倒序排列，时间相同则按资源 ID 倒序排列。将返回的 `next_after` 作为下一页的 `after`。有页码或幻灯片编号时，详情按其物理顺序排列段落。传入 `?page=N` 可查看指定页或幻灯片的段落，编号从 1 开始。传入 `?include_page_count=true` 时，原件可读取的 PDF 和演示文稿也会返回 `page_count`，包含空白页或幻灯片。`passages_truncated` 表示是否还有符合条件的段落。 |
| `GET /v1/users/{user_id}/profile-data` and `/profile-data/{profile_data_id}` | 仅列出或检查结构化画像资料、当前版本和精确映射字段 |
| `GET /v1/users/{user_id}/resources/{resource_id}/pages/{page}?version=N` | 读取活跃 PDF 版本指定物理页当前发布的 Markdown，包括实际方法、页码和总页数、状态、正文与替换进度。页面已就绪且含受支持的插图时，`reading_markdown` 在 `markdown` 正文后附上插图链接。自动转换尚未完成时可返回待处理或失败状态。旧 PDF 可继续使用本地阅读。 |
| `GET /v1/users/{user_id}/resources/{resource_id}/pages/{page}/image?version=N` | 读取限定像素的原页 PNG。可选参数 `figure` 从 1 起计，用于读取受支持的裁剪区域，包括符合条件的独立公式。 |
| `POST /v1/users/{user_id}/resources/{resource_id}/conversions?version=N` | 通过 `{"method":"local"}`、`{"method":"vlm"}` 或 `{"method":"mineru"}` 替换整份 PDF 的 Markdown。需要资源读写权限。待处理任务返回 202，可通过资源详情的 `pdf_markdown` 查看进度。全部页面转换成功后才切换正文。 |
| `GET /v1/users/{user_id}/resources/{resource_id}/original` and `/profile-data/{profile_data_id}/original` | 下载相应集合中活跃版本的原件。原始 HTML 不作为网页执行 |
| `POST /v1/users/{user_id}/evidence/search` | 浏览可检索的对话来源，按原文或来源 ID 搜索，包括没有关联记忆的来源。 |
| `GET /v1/users/{user_id}/evidence/{source_id}` | 依当前用户策略查看活跃会话原始请求及引用的 L0 段落 |
| `PUT /v1/users/{user_id}/resources/{resource_id}` and `/profile-data/{profile_data_id}` | 使用 `Idempotency-Key` 和正整数 `If-Match` 创建不可变修订版，返回 `202` |
| `DELETE /v1/users/{user_id}/memories/{memory_id}` and `/insights/{insight_id}` | 依据 `source:delete` 精确移除一个带类型的学习记录，提交排除状态并返回 `202`。重复调用返回最初回执 |
| `DELETE /v1/users/{user_id}/resources/{resource_id}`, `/profile-data/{profile_data_id}` and `/evidence/{source_id}` | 立即排除该来源的所有版本，返回持久清理回执。集合与 ID 类型不匹配返回 `404` |
| `GET /v1/users/{user_id}/memories` | 列出当前 L1 或 L2，可按 `memory_type=basic` 或 `memory_type=insight` 筛选，使用 `limit`、`offset` 或 `after` 分页 |
| `GET /v1/users/{user_id}/memories/{memory_id}` | 读取一个合格 L1 或当前 L2 版本，要求 `memory_type=basic` 或 `memory_type=insight` |
| `GET /v1/users/{user_id}/operations/{operation_id}` | 按相同用户权限查看已接收任务、就绪、失败及用量 |
| `POST /v1/users/{user_id}/operations/{operation_id}/{action}` | 在操作权限和策略检查下使用 `cancel`、`retry` 或 `reconcile-attempt` |
| `POST /v1/users/{user_id}/operations/{operation_id}/recover` | 使用 `source:delete` 恢复原移除操作中失败的清理或修复，保留原回执、排除状态和依赖 |

重试集合导入还需要当前用户拥有 `resource:write` 权限。工作进程会在调度新成员前核对该权限。重试为失败或取消工作创建关联回执，复用兼容的完成检查点。以同一重试幂等键可查回执。外部尝试结果未核对时返回 `409 RetryRequiresReconciliation`，先凭已验证的结果执行对账。重试无需重新保存已接收来源。

### 会话

OAM 通过 `POST /v1/users/{user_id}/conversation-turns` 接收已完成轮次。请求包含不透明的 `conversation_id`、该轮次的有序 `messages` 和稳定的 `Idempotency-Key`。返回 `202` 且含 `status: "buffered"` 和 `turn_id` 说明轮次已持久化。默认由每个会话的首个已接收轮次开启固定 180 秒窗口。窗口关闭后，批次即可进入索引队列。启用阈值策略后，轮次数、估算 token 或空闲时长中任一项达到配置上限后，批次即可入队。`/v1/capabilities` 的 `conversation_batching.default_capture` 表示服务端支持插件默认提交轮次。通过 `GET /v1/users/{user_id}/conversation-turns/{turn_id}` 查询状态以及生成的来源和操作 ID。相同路径的 `DELETE` 可撤回尚未接收为来源的轮次。直接调用 `/v1/retain` 和资源写入仍使用各自的索引流程。

要启用插件的默认提交方式，请先[排空旧租户队列并应用全部待处理迁移](operations.md#3-初始化与凭据)，升级该 OAM 地址后的所有 API 副本，再更新插件。该地址下的每个副本都需要能接收已声明支持的会话轮次。

使用直接写入时，宿主向 `/v1/retain` 提交每条消息的角色、原始正文、有时区的 `event_time` 和显式的 `learning_eligible`。OAM 分配会话来源标识，并以消息顺序定位。只有服务器通过 `GET /v1/capabilities` 声明 `features.resource_backed_facts: true`，并且宿主可以追溯本轮使用的文档时，才能将文档辅助的助手回答标为可学习。否则保留原文并设置 `learning_eligible: false`。

**文档引用。** 直接写入和缓冲轮次使用同一消息格式。在可学习的助手消息上添加 `"resource_refs": [{"source_id":"res_report","source_version":3}]`。上传新文件时，使用已接受的资源回执中的 `source_id` 和 `revision`，无需等待解析。召回原文段落时，在引用中增加 `"passage_id":"resource_passage_42"`，取值为实际提供给模型的段落 ID。已验证的记忆引用用 `support_kind: "resource"` 标记，请继续传递其中的资源 ID、版本和段落 ID。

调用方需要 `memory:append` 和 `memory:read`。同一轮中须有一条可学习的用户消息，二者之间只允许可学习的工具消息。每个引用必须指向当前用户可读取的有效资源版本，段落必须属于这个版本。数组不能为空或含有重复项，不能提交引文、路径或自定义定位信息。重试须保留原始引用和幂等键。宿主无法确认附件、轮次或检索结果时，应禁止从该回答学习。

操作的 `stage_state.resource_verification` 为 `waiting` 时，工作进程正在等待文档索引，独立的用户事实可以先供召回。状态为 `partial` 时，可在 `extraction_diagnostics` 中查看缺失依赖或未通过验证的候选项。`complete` 表示检查结束，可能没有任何可发布的事实。

直接写入、创建资源或更新资源版本时，可用 `passage_prefix` 设置该来源生成文本嵌入时使用的前缀。省略该字段或传入 `null` 会继承默认配置。传入 `""` 会清除前缀，也可传入 `"text: "` 等字符串按原样替换前缀。使用 multipart 上传时，把该字段放在 `metadata` 部分的 JSON 中。操作接收时会保存该设置，重试时继续使用。证据和引用保留原文。[嵌入格式指南（英文）](../embedding-format-tips.md)

```json
{
  "user_id": "lin",
  "input_type": "interaction",
  "messages": [
    {"role": "user", "content": "Please keep my checkup summaries concise.", "event_time": "2026-09-23T10:00:00+08:00", "learning_eligible": true},
    {"role": "assistant", "content": "The report lists a September checkup.", "event_time": "2026-09-23T10:00:02+08:00", "learning_eligible": false}
  ]
}
```

可选 `temporal_annotations` 包含四个语义字段，分别是 `role`（`event` 或 `date_reference`）、有时区的 `start` 和 `end`、以及原样 `quote`。引用须在所属消息中只出现一次。有重复日期时可提供更长引用。相等边界表示有证据的时间点，分钟、小时、天或其他时间段使用递增边界。精度、不确定性和时长措辞保留于事实和引文。时间点保存为 `[]`，时间段保存为 `[)`，服务确定来源，并保留来源或请求的 `reference_timezone`。各注释没有额外的瞬时、粒度、含义、开闭边界、来源、参考时区或字符坐标字段。资源注释另外指定解析后的 `locator`，引用在该块内须唯一。段落引用标识来源、版本、消息和段落序号，事实引用另有规范段落 ID 和精确原文。检查、导出、洞察和画像使用同一证据标识。

### 文本或文件文档

使用 `POST /v1/users/lin/resources` 创建文档时省略 `document_id`；OAM 生成标识并通过回执 `source_id` 返回。可选的 `title` 为显示标题，允许重复。OAM 去除首尾空白，保留词间空格，全空白标题按未填写处理。轻量模式下，新上传的资料默认使用带扩展名的文件名，粘贴的文本使用首个非空行，最多保留 256 个字符。生成模式下，生成摘要的同一次调用会补充缺失的标题。等待生成、跳过生成或生成失败时，列表和详情的 `title` 返回文件名，没有文件名时返回资料 ID。此规则也适用于标题为 `null` 的旧资料。修订时可提供新标题，省略则保留当前标题。旧资源以原标识作为初始显示标题。新资源的 `update_mode` 默认为 `replace`。更新已有资源时，通过 `document_id` 指定其标识，选择 `replace` 或仅限文本的 `append`。追加逐字拼接，不插入分隔符，并原子分配下一个不可变版本。

每个新版本都可在文档 JSON 或 multipart 的 `metadata` 中设置 `"indexing_mode":"light"` 或 `"indexing_mode":"generative"`。省略时沿用[集合资料库设置](#集合资料库设置)，未保存覆盖值时使用 `resource.indexing_mode`（内置默认值为 `light`）。新写入的资源详情通过 `metadata.indexing_mode` 返回生效模式。重试沿用接收时的选择。将客户端发送的 `default` 改为 `generative`。如果旧请求可能已经被接收，请先检查其操作状态再提交新请求。切换模式时使用新的幂等键。要为轻量文档补充生成内容，可使用 `indexing_mode: generative` 替换原件。

轻量模式不调用模型生成标题，跳过摘要及生成式视觉调用。仍会按需生成文本和图像向量并转写音频。图片和没有可用文本的 PDF 页面需要图像向量。对于带有 `content_kind: image` 的 PDF 扫描页段落，使用引用中的页码和版本请求 `GET /v1/users/{user_id}/resources/{resource_id}/pages/{page}/image?version=N` 查看原图。段落标签仅标明页面，不含转录文本。

```json
{
    "input_type": "document",
  "title": "Annual checkup",
  "update_mode": "replace",
  "text": "Checkup date: 2026-09-20."
}
```

文档的 JSON 请求或 multipart 元数据可以包含可选的 `labels` 数组，例如 `["deep-learning","algorithm"]`。每份文档最多 32 个标签，每个标签最多 128 个字符，区分大小写。OAM 去除首尾空白并去重。标签不能为空，也不能包含逗号或控制字符。`source:` 和 `owner:` 命名空间要求冒号后有非空值。`owner:` 命名空间的标签不能通过公开资料写入接口设置，仅可作为列表过滤值以检查已存储的标签。`source:` 标签是可扩展的调用方声明来源，提交集成的调用方负责使用已登记的来源值并完成归属授权。标签不授予访问权限。修订时省略此字段会保留已有标签。持有 `resource:write` 权限的用户可以向 `PUT /v1/users/lin/resources/{resource_id}/labels` 提交 `{"labels":["deep-learning","algorithm"]}` 来替换标签，或提交 `{"labels":[]}` 清空。修改立即生效，沿用当前文档版本和索引。在检查器的“添加资料”表单中，标签可用英文逗号（`,`）或中文逗号（`，`）分隔。

资源列表和详情都返回 `labels`，无标签文档返回空数组。例如，`GET /v1/users/lin/resources?label=deep-learning&label=algorithm&q=attention` 匹配同时具有这两个标签、且标题、文件名或当前已发布段落中包含 “attention” 的文档。查询对这些字段进行不区分大小写的字面子串匹配，也可以精确匹配当前已发布段落的 ID。所有条件先组合筛选，再分页。上传成功后即可按标签和保存的文件名筛选，正文则随段落发布逐步可查。资料和画像数据的列表接口使用 PostgreSQL 16 或更高版本。

还可以使用 `file_type` 和 `status` 筛选资源列表，例如 `GET /v1/users/lin/resources?file_type=pdf&status=succeeded`。`file_type` 按保存的媒体类型分为 `pdf`（`application/pdf`）、`text`（`text/*`）、`image`（`image/*`）、`audio`（`audio/*`）和 `other`（其余类型）。`status` 精确匹配当前活跃版本最近一次索引操作的 `operation_status`，取值为 `accepted`、`running`、`succeeded`、`partial_failed`、`failed_terminal` 或 `cancelled`。使用 `after` 翻页时请保留相同的筛选条件。

资源列表响应中的 `total` 表示所有页面中符合当前筛选条件的文档总数。`after` 游标只决定当前页返回哪些文档。

资源列表的每一项都包含首次添加时间 `added_at` 和当前活跃版本的可见段落总数 `passage_count`。修订文档不会改变 `added_at`。即使详情响应截断了段落列表，或只有一个段落匹配 `q`，段落计数仍涵盖全部可见段落。

持有 `resource:write` 权限的用户可向 `PUT /v1/users/lin/resources/{resource_id}/title` 提交 `{"title":"新标题"}` 来编辑显示标题，或提交 `{"title":""}` 清空。响应包含保存后的 `title`。OAM 去除首尾空白，接受最多 256 个字符。此操作保留资源 ID、原始字节、版本和索引。后台索引完成后，已清空的标题仍为空。如果编辑后工作进程才开始索引不超过 400 词的纯文本资源，则可复用原文作为摘要。

文件以 `multipart/form-data` 提交到 `/v1/users/lin/resources`。在 `metadata` 中提供 `{"input_type":"document","title":"Report","update_mode":"replace"}`，在 `original` 中提供带文件名的完整文件。响应包含操作 ID，可轮询就绪状态，再执行普通召回。OAM 保存原始字节，修订会替换整个文件。DOCX 和 DOCM 按接受修订后的可见文本建立索引，保留制表符与换行。演示文稿按物理幻灯片合并文本，较长的幻灯片仍遵循常规分块限制。PowerPoint Open XML 格式保留软换行。将演示文稿重新上传为新版本可重建其段落。索引续跑时，已发布的文本块保留原有位置，精确指向文本块的标注也保留原有位置。

应用[迁移 0064](../../migrations/0064_resource_markdown_images.sql) 后，创建或修订 Markdown 文件（`.md`、`.markdown`、`.mdown` 或 `.mkd`）时，可为每张 PNG、JPEG、GIF 或 WebP 图片各提交一个 `image` 文件字段。例如，文档中写有 `![图表](figs/chart.png)` 时，上传的文件名可用 `figs/chart.png`，也可在检查器的“Markdown 图片（可选）”中选择 `chart.png`。只提供文件名时，必须能唯一匹配一个相对路径。OAM 拒绝重复或无法匹配的附件，并检查文档与附件的总字节数、图片数量和像素上限。可用 `./chart.png` 明确指定文档所在目录。服务端不会读取客户端路径或访问图片网址。未提供的图片保留原文引用。Markdown 原文及其哈希值保持不变。

资源详情的 `markdown_images` 列出已附加的图片路径。使用当前版本号和经过 URL 编码的资源标识即可读取图片原始字节，例如 `GET /v1/users/lin/resources/{resource_id}/original?version=1&asset=markdown%3Afigs%2Fchart.png`。检查器在 Markdown 正文中显示图片，搜索索引使用文档文本。追加文本会保留附件，替换文档时需重新提交所有想保留的图片。下载原件和格式版本为 1 的导出仅包含 Markdown 文件，图片需单独下载。

| 原件 | 可检索的位置 |
| --- | --- |
| UTF-8 纯文本、Markdown、源代码 | 文件名、从 1 开始且含首尾的行号，以及从 0 开始且不含结束位置的字符范围。Markdown 段落保留标题。对于扩展名未知的源文件，可显式指定 `text/plain`。 |
| HTML、PDF、Word（DOC/DOCX/DOCM）、RTF、EPUB、ODT、ODG | HTML 文本块、PDF 物理页、文档块、电子书章节或绘图页面。 |
| CSV、XLS、XLSX、XLSM、XLSB、ODS | CSV 记录或工作表单元格范围。可索引缓存值和可用的公式表达式，无需执行公式。 |
| PPT、PPTX、PPTM、PPS、PPSX、PPSM、POT、ODP | 物理幻灯片及其中的文本范围或插图。 |
| PNG、JPEG、GIF、BMP、WebP、SVG、TIFF、ICO、DIB、ICNS、SGI、JP2 | 图像、代表帧或图标，或 TIFF 物理页。像素索引需要嵌入绑定声明 `image_embeddings`。系统拒绝 SVG 外部资源与活动内容。 |
| MP3、WAV、Ogg、FLAC、AAC、M4A、Opus、AC-3 | 语音转写段落携带原录音上的毫秒范围，包含 `start_ms`，不含 `end_ms`。同一音频片段拆出的文本块共享此范围。 |

在 0.3.9 中，资料库上传策略为 `[text]` 时，新建或修订独立图像、图像 URL 或附带配图文件的 Markdown 会返回 HTTP 422。集合中的图像文件标记为 `denied`。文档内嵌图像和 PDF 页面仍可建立索引。

PDF 上传后会自动转换。可在 multipart 的 `metadata` JSON 或 PDF URL 请求中添加 `"pdf_markdown_method":"vlm"`（也可选 `"local"` 或 `"mineru"`）。所选方法应用于全部物理页。未指定时采用当前集合的 PDF 读取设置，未保存覆盖值时使用 `resource.pdf_markdown_method`，内置默认值为 `local`。轻量模式将继承的 `vlm` 改为 `local`，并拒绝上传时显式指定的 `vlm`。日后的手动转换是独立请求。OAM 按原件版本记录方法，返回接收回执，并在后台处理各页。资源详情中的 `pdf_markdown` 用于查看页数发现、进度和失败状态。

以页面读取端点为基准解析 `reading_markdown` 中的相对图片链接。插图和整页 PNG 共用访问权限和活跃版本检查。OAM 按 PDF 绘制顺序查找最多八个顶层栅格插图在页面上的可见区域，并从合成页面渲染裁剪图，保留叠在插图上的内容。对于无栅格插图的正向页面，OAM 可根据单个编号图注及同栏内附近的矢量图形定位插图。较早上传的 PDF 也可按需读取插图。已就绪的本地提取页还可返回 `display_markdown`，其中正文已与图内标签分离。裁剪图加载后可显示这份正文，裁剪图不可用时可显示已保存的 `markdown`。扫描页、原始版式、矢量图和嵌套表单对象中的图像均可通过整页 PNG 查看。

按引文中的 `source_version` 请求 `GET /v1/users/{user_id}/resources/{resource_id}/original?version=N`。若引文是图像单元，再传入定位信息中经 URL 编码的 `asset` 即可获得对应 PNG。目标版本不可用时返回 404。播放音频时，将引文的 `start_ms` 作为 `audio_start_ms` 与 `version` 一起传入，即可获得单声道 PCM WAV。播放器从片段零点开始，引文保留该片段在原录音中的位置。省略衍生文件参数即可下载原始字节。

PDF 段落可以使用 `page`、`figure` 和 `source_version` 引用原页裁剪图。若有 `visual_kind`，其值为 `figure` 或 `equation`。例如，第 7 版第 3 页的第 1 张裁剪图可通过 `/v1/users/lin/resources/report/pages/3/image?version=7&figure=1` 打开。省略 `figure` 可读取整页。裁剪图保留原 PDF 的版式，段落包含图注或公式附近的说明。阅读器可在就绪响应中返回 `visual_kind: equation` 及 `display_markdown`，后者可在裁剪图加载后显示。

当公式、表格、算法或图内标签无法可靠地用文本呈现时，本地阅读响应可设置 `prefer_original_page: true`。客户端可优先打开指定版本的整页图像，同时保留可用的文本和裁剪图。此提示只影响阅读视图，已存储的段落和引文继续可用。

音频上传支持 `.mp3`、`.wav`、`.ogg`、`.flac`、`.aac`、`.m4a`、`.opus` 和 `.ac3`。HTTPS 请求对应的媒体类型为 `audio/mpeg`、`audio/wav`、`audio/ogg`、`audio/flac`、`audio/aac`、`audio/mp4`、`audio/opus` 和 `audio/ac3`。API 使用 FFprobe 校验。工作进程与 API 均使用 FFprobe 和 FFmpeg 解码，分别用于建立索引与播放引用片段。容器镜像已内置两者，本机安装需要支持 `fd` 协议的 FFmpeg。工作进程将首条音轨混合为单声道后提交给配置的 DeepSeek ASR 服务。成功返回空转写的片段不生成可检索段落。集合导入会跳过录音。[音频配置](../../configs/README_CN.md#resource-字段) · [服务接口](https://api-docs.deepseek.com/zh-cn/guides/asr/)

单个公开 HTTPS 文件可通过 JSON 提交，例如 `{"input_type":"document_url","title":"Report","update_mode":"replace","media_type":"application/pdf","url":"https://reports.example.org/report.pdf"}`。声明的媒体类型必须与受支持的格式匹配。抓取会校验目标、字节上限与返回内容。单文件请求拒绝重定向，已提交的相同请求复用回执。

将文件夹打包为 ZIP，携带 `Content-Type: application/zip` 和 `Idempotency-Key`，将字节发送到 `POST /v1/users/{user_id}/resource-collections/{collection_id}/imports`。同一路由支持含 `source_url`、`mode` 与可选 `options` 的 JSON。单页使用 `web`，递归抓取使用 `crawl`，站点地图或 RSS/Atom 使用 `site`，固定 GitHub、GitLab 或 Bitbucket 快照使用 `git`。例如 `{"source_url":"https://github.com/example/project","mode":"git","options":{"ref":"main"}}` 会一次性解析引用。其他托管平台可由客户端打包后上传。轮询 `GET /v1/users/{user_id}/resource-collection-imports/{operation_id}` 查看各成员结果。可在导入地址后添加 `?indexing_mode=light` 或 `?indexing_mode=generative`，为整批文件覆盖集合默认值。该参数与发现方式 `mode` 相互独立。原件字节和索引模式都未变更的成员可复用，已变更的成员在候选版本就绪后替换旧的可检索版本。

云文档使用提交者的提供方身份导入。导出文件可在 multipart 元数据中携带 `cloud_source`，包含 `provider`、无凭证的 HTTPS `source_url`、`object_id`、带时区的 `fetched_at` 和可选的 `revision`。引文包含这些快照信息及摘要。授权获取方式、导出格式和集合选项见[云文档导入客户端](../../integrations/resource-import/README.md)。

保存格式由 OAM 分配 `source_id`、`message_id`、`source_version`，也不接收调用方填入的 `expected_active_version`、`byte_length` 或 `sha256`。接收新文档版本时立即排除旧派生内容，新索引可随后完成。比较并修改使用 `PUT /resources/{resource_id}` 及同形状的 JSON 或 multipart，请求体中 `user_id` 必须匹配，`document_id` 可省略（由路径标识资源）或提供匹配值，设置 `update_mode: "replace"`、`Idempotency-Key` 和 `If-Match: <active-version>`。读文件或抓取前先核对当前版本，接收事务中再原子检查。相同键的精确重试在其标签仍满足当前校验策略时复用回执。文档始终属于证据资源。

### 集合资料库设置

`GET /v1/users/{user_id}/library-settings` 返回该用户的修订号 `revision`、YAML 基准值 `baseline`、已保存的覆盖值 `overrides` 和生效值 `effective`。读取需要 `memory:read`。响应中的 `can_write` 表示当前凭据是否也拥有 `resource:write`。

`PATCH /v1/users/{user_id}/library-settings` 需要以上两项权限。将最近读取的修订号作为 `expected_revision` 提交，并携带需要更新的字段。可更新 `indexing_mode`（`light` 或 `generative`）、`generate_abstract`（布尔值）和 `pdf_markdown_method`（`local`、`vlm` 或 `mineru`）。省略字段保留原值，传入 `null` 恢复 YAML 默认值。过期修订返回 `409 MemorySettingsConflict`。服务器移除摘要模型时会保留已保存的偏好，新任务的生效值变为关闭。

上传、修订和导入时，由服务器决定的选项沿用当前集合设置。客户端仍可显式指定索引模式，并为 PDF 原件指定读取方式。轻量模式跳过摘要，继承到 VLM 读取方式时改用本地读取。已接收的任务及其重试使用接收时记录的设置。使用此接口前，请应用迁移并升级 API 和工作进程副本。

### 集合检索设置

`GET /v1/users/{user_id}/retrieval-settings` 需要该集合的 `memory:read` 权限。响应包含集合修订号 `revision`、部署默认值 `baseline`、集合已保存的覆盖值 `overrides` 和合并后的 `effective`。三个映射都使用 `search` 下的扁平键名，嵌套字段用点分隔。可调整各模式预设、候选与结果数量、图扩展和融合权重等。比如 `normal_arm_weights.graph` 同时影响 Normal 和 Deep。集合不能更改 `max_query_tokens`、`max_queries`、`query_concurrency`、固定常量或近似最近邻（ANN）扫描参数。

`PATCH /v1/users/{user_id}/retrieval-settings` 还需要 `memory:append` 权限。将最近读取的 `revision` 作为 `expected_revision` 发送。以下示例在修订号为 0 时将默认模式改为 Normal，并将该模式的上下文上限设为 5,000 token。

```json
{"expected_revision":0,"overrides":{"default_recall_level":"normal","normal.context_max_tokens":5000}}
```

保存后返回更新后的四个字段。省略的键保留原值，传入 `null` 则删除该项覆盖，恢复继承当前部署默认值。修订冲突返回 `409 MemorySettingsConflict`，请重新读取并核对变更后再提交。无效键、值或合并后不合法的组合返回 `422`。如果重置或部署默认值变更使结果数或重排候选数上限超过融合候选数，`effective` 和实际召回会将该上限限制在融合候选数以内。`overrides` 中保存的偏好保持不变。

### 召回

Fast、Normal 和 Deep 均默认使用 `search.fact_source_bodies: required`，在包含正文时纳入每条已入选事实的支持原文。实验性的 `ranked` 保留完整事实、真实引文、来源及时间，而在恢复和本地筛选后，让符合条件的完整原文作为独立候选参与竞争。引用来源扩展、仅用于来源详情和附属可选邻居不强制带入全文，因此可能省略有用的未引用文字。洞察引用与证据资源独立执行资格校验。设置 `include.chunks: false` 可省略原文全文。两种策略均验证来源、按支持证据去重，并遵守完整上下文预算。`diagnostics.context_budget.fact_source_bodies` 报告生效的排名策略。

实验性的 `ranked_deduplicated` 在 ranked 基础上，只有来源和唯一引文校验通过、完整时间证据相同、且事实无检索路径时，用已选择的精确完整原文替换普通事实。原文保留其来源组排序位置及完整文字。不匹配、节选或截断的原文不替换，具有不同时间证据或检索路径的事实及必需洞察支持均保留。槽位在替换前计数，token 计数和最终重建使用投影结果。`diagnostics.context_budget.source_deduplicated_fact_ids` 列出被替换事实。任一模式在包含正文时均可使用此策略。

最小请求为 `{"user_id":"lin","query":"How should I summarize the checkup?"}`，使用集合默认模式。单次可明确指定 `"recall_level":"fast"`、`"recall_level":"normal"` 或 `"recall_level":"deep"`。每种模式有一个完整渲染上下文上限。Fast、Normal 和 Deep 分别通过对应的 `search.<mode>.context_max_tokens` 默认使用 8,000、12,000 和 16,000 token。预算包含学习正文、完整原文、引用文字、别名、日期、标签和分隔符。外层 JSON 不计入预算。单次请求可用 `overrides.context_max_tokens` 覆盖所选模式的上限。

**按源更新时间排序。** 当 `GET /v1/capabilities` 声明 `features.resource_update_order` 时，直接调用 `POST /v1/recall` 可以浏览有更新时间的证据资源。省略 `order_by` 或指定 `relevance` 继续使用常规相关性检索。查询指定范围内最新更新的文档时，可使用以下请求。

```json
{
  "user_id": "lin",
  "query": "Which build report was updated most recently?",
  "order_by": "source_updated_at_desc",
  "resource_labels": ["series:build-reports"],
  "include": {"chunks": true}
}
```

资源必须同时精确匹配全部 `resource_labels`。省略该字段时，范围为当前授权集合。写入文档时，用带时区的时间戳填写 `source_updated_at`。服务先在符合条件的有效资源中比较源更新时间，再应用数量和上下文限制。时间相同时按源 ID 升序排列。每份文档返回首个符合条件的段落、引用和 UTC 时间。必填的 `query` 用于追踪请求，不参与主题筛选。此路径无需调用嵌入、重排或生成模型。

`diagnostics.resource_order` 返回有时间的文档数 `dated`、无时间的文档数 `undated`、已省略的有时间文档数 `omitted` 和 `status`。无可用日期时状态为 `empty`。最新文档的首段超出上下文预算时，状态为 `budget`，结果为空。其余情况为 `ok`，按时间降序依次返回能放入预算的文档，遇到放不下的段落即停止。就绪状态和文件解析完整性检查只涵盖同时匹配全部指定标签的有效证据资源，包括仍在索引中的文档。若匹配的文件只完成部分解析，设置 `allow_partial: true` 可读取结果，此时 `diagnostics.partial` 为 true。判断覆盖范围时还需检查 `partial`、就绪状态和无时间的文档数。此选项仅用于直接召回，要求包含原文段落，不能与页面排名或日历条件组合。标签过滤仅适用于该排序。预设的预算和超时仍然生效。

可用顶层字段 `query_prefix` 覆盖本次请求的查询嵌入前缀，批量或规划检索的各个子请求也沿用该设置。省略该字段或传入 `null` 会继承默认配置。传入 `""` 会直接对原始查询生成嵌入。词法检索、时间推断和查询规划使用原始查询文本。如果格式化后的完整查询超出嵌入模型的输入上限，检索会跳过稠密向量检索，并报告嵌入降级。[嵌入格式指南（英文）](../embedding-format-tips.md)

省略 `include`，发送 `"include": {}` 或 `"include": {"chunks": true}`，都会包含合格原文。`"include": {"chunks": false}` 排除所有完整正文项和正文块，包括洞察的支持原文，同时保留合格的学习条目及其引用。Fast 和 Normal 可返回洞察、完整的结构化支持列表及预算内的支持事实。Deep 要求纳入全部支持事实。已保存的支持和别名引用仍保留，即使短原文与引用完全相同。两种选项均校验来源及支持。`include: null`、非布尔 `chunks`、旧对象式 chunks 以及移除的 `max_tokens`、`fact_max_tokens`、`max_context_tokens` 都会被拒绝。直接、批量和规划召回均遵循此契约。召回不会读取或注入已保存的画像。`allow_partial` 默认 false，`include_profile` 不受支持。个性化应用可另行读取 `GET /v1/users/{user_id}/profile`，并自行合并输入预算。

Normal 直接召回可设置 `include.ranked_pages: true`，返回按序排列的证据资源引用。文本资源在 `ranked_pages` 中按不同的 `source_id` 和 `source_version` 对列出；PDF 还包含从 1 开始的物理 `page`。数组受现有 `max_results` 限制。证据正文放不下时仍可返回引用。启用此选项后，即使集合设置了 Normal 预算，渲染证据仍默认使用 8,000 token 上限。设置 `overrides.context_max_tokens: 16000` 可保留 8,000-token 基础证据，并追加能够放入预算的合格资源段落。预算在排序后应用。用 `include.chunks: false` 可只接收引用而不接收完整段落正文。

```json
{
  "user_id": "lin",
  "query": "Find the annual report page that describes the redemption amount.",
  "recall_level": "normal",
  "include": {"ranked_pages": true},
  "overrides": {"context_max_tokens": 16000}
}
```

`context` 用 `[n]` 标识第 n 个结构化项，用 `S<n>` 标识来源，另外显示版本。完整 ID、精确位置、引用、图见证和时间证据保留于 `items`。事实在核对来源、版本、消息及引用后可引用已选原始段落。完整且非空的时间证据相同才写 `time=source`。等价 UTC 时间可显示为 `Z`。已有格式对照支持完整 ID 形式。实时直接和批量响应报告 `tokenizer: "o200k_base"`，`context_tokens` 统计完整文本，包括每次显示的引用及元数据。批量总值为各子上下文计数之和。回答模型的确切 token 由调用方统计。记录重放沿用原跟踪的分词器和计数规则。

合格事实、洞察和独立原文依最终相关性顺序竞争。即使未抽取出事实、事实无关或完整学习组超限，原文仍可独立入选。事实条目与必需证据一起接收。Fast 和 Normal 按相关性先接收主要洞察及其引用，再用剩余预算装配支持事实和请求的原文。共同条目只返回和统计一次。每次尝试加入后的完整渲染都须符合总量，放不下的组跳过，后续较小的组仍可参与。单条 L1 事实也受限制。`max_results` 分别限制学习条目和原文全文，必需事实占学习槽位，禁用全文时不占原文槽位。

三档共用 `search.lexical_ranking`。默认 `whole_query` 按 OR 全文表达式排名一份候选列表，`per_term` 分别排序再融合。共用的 `search.partial_match_gate` 默认为 `user_fact_exchange`，可设 `"off"`。直接向量、严格全文或主词项、字面锚点和配置的图候选保持独立资格。词法通道短名单中的用户原文直接参与。该短名单中取回正文的首个合格用户或助手原文也可独立参与，包括助手先开口的会话。首个为用户原文时同样占用这项例外。较弱助手原文仍需独立或局部证据。词法直接命中的助手回复还可通过与词法排名第一的用户事实组成的[已核实问答](indexing-retrieval.md#6-候选检索与排序)获得资格。这些例外不产生图见证或来源扩展权。其他会话事实或原文需要一个直接向量命中的用户事实，在同一来源版本中准确引用目标用户消息或紧随其后的助手回复。间接助手原文扩展还要求该用户事实和确切用户原文都位于原始向量结果的前 `source_seed_results` 条。普通来源发现另按融合与多样性顺序使用同一限制。开启筛选时，补充发现限于有独立用户事实命中的确切来源版本。全局种子上限选出最接近查询的用户原文，其内容作为附加上下文排在最相关用户事实锚点及其必需支持之后。锚点不入选时保留其稍后位置；该原文不能作为向量见证、独立见证、助手回复或递归发现依据。筛选不改变必需支持，也不筛除证据资源或洞察。允许部分召回且向量不可用时，保留词法召回并在诊断报告跳过筛选。 `search.adjacent_user_context` 默认开启。启用 chunks 时，入选普通事实可附加已发现的前一或后一用户段落，限 `search.adjacent_user_context_max_chars` Unicode 字符，默认每段 1,000。使用前段末尾或后段开头。优先按 Unicode 句末标点及希腊问号保留整句，无完整句才尝试逗号、分号和冒号等分句标点。小数分隔符、紧凑首字母和常见缩写点不结束句子，带上紧随的闭引号。丢弃段落边缘无法确认的片段，两种边界都找不到合适内容则省略可选邻居。标点规则无法识别所有语法情形。取到完整原文时才表示完整。`adjacent_user_context_max_tokens` 已由字符设置取代，需手动改值。节选保留来源并附 `excerpt: {start, end, original_length}`，零基字符坐标且右端不包含，渲染标题也标明范围。它属于可选上下文，引用的必需支持仍保持完整。有独立资格的完整原文或支持组能放入时才可升级节选，仅依靠来源窗口回退无法升级。所有渲染一起计入预算，放不下邻居时仍可接收事实。时间搜索沿用这些规则。 Fast 始终跳过模型重排。

三档复用在完整查询中出现且有当前来源支持的实体名和别名，包括普通 64 词项截断后的名称。完整规范化名称匹配提供候选提示，仍保留同名歧义。名称词项在有限词项列表内获得位置，匹配事实使用 `search.query_entity_boost` 取得有限加分，默认 0.5（50%），范围 0%–100%。严格全文与主词项优先，名称不能单独压过正相关词法命中。`per_term` 同时调整词项列表顺序和既有融合分，无额外通道票。实体提示选中的事实可独立通过部分匹配筛选，保留严格匹配状态和必需引用。编号和引号查询沿用字面路径。诊断 `diagnostics.local_context.query_entity_boost` 和 `query_entity_matches` 报告值及词法命中事实数。设为 0 跳过实体查找。配置仅影响召回，不需再索引或生成。

当 `include.chunks=true` 且存在查询向量时，个人证据通道对支持当前 L1 偏好或经历的用户原文进行排名。`personal_evidence_candidates` 在 Normal 和 Deep 下默认为 16，在 Fast 下默认为 0。单次请求可将 `overrides.personal_evidence_candidates` 设为 0 关闭该通道，或设为正数指定候选数。实际数量受 `channel_candidates` 限制，与其他通道共用召回期限和上下文预算。[个人证据设置和示例](../../configs/README_CN.md#8-个人证据候选)

时间窗口没有直接命中和合格时间种子时，可先在窗口内寻找有相关性的合格事实，再跟随时间关联，保留时间依据和现有候选、截止和预算限制。

直接、批量、规划召回接受 `fast`、`normal`、`deep`。模式和上下文预算按请求、集合覆盖、运维覆盖、YAML 的优先顺序取值。打包 YAML 默认使用 Fast，上下文上限 8,000 token，关闭图扩展。Normal 和 Deep 的 YAML 上限分别为 12,000 和 16,000 token。Deep 与 Normal 共享词法归一化、图权重和可选重排路径，保留独立的候选与上下文上限。直接请求默认期限为 Fast 3 秒、Normal 和 Deep 5 秒，调用方设定更早的期限时仍以该期限为准。未知值（包括 `mid`）返回 `422`。三档复用现有索引代次，并可召回有支撑的 L2 洞察。

每种模式独立选择 `entity_semantic_graph`。Fast 默认为 `"off"`，跳过实体与语义图扩展。Normal 和 Deep 默认选择 `corroborated`。选择 `light` 可沿共享实体 ID 扩展，包括有支撑的别名。任何模式均可选择 `full`，进一步沿已存语义链接扩展。共享 `search.causal_graph` 默认为 `false`。启用时，普通与时间检索增加有界的出向结果到原因遍历。关闭时，日期过滤和时间关联仍可用。将 `entity_semantic_graph: "off"` 和 `causal_graph: false` 同时设置可禁用全部普通图扩展。三种模式仍保留直接向量与词法检索、时间检索，以及原有上限、期限和上下文预算。在 YAML 中给 "off" 加引号。[配置模型](../../src/oam/config.py)拒绝非法图值及已移除的全局 `search.fast_graph` 键。Fast 专用的严格布尔请求字段 `fast_graph` 为 `true` 时选择 `light`，为 `false` 时选择 `off`，省略或为 `null` 时继承模式配置。使用 `overrides.causal_graph` 可独立选择任何模式的因果遍历。[直接、批量和规划搜索处理器](../../src/oam/api/search.py)遵守此行为。Normal 或 Deep 带 `true` 返回 422，带 `false` 保持原模式不变。诊断和相关日志将选择的 `entity_semantic_graph` 显示为 `graph`，并记录 `causal_graph`、执行通道和降级。关闭因果遍历时会省略对应的 SQL 扩展分支。实体、语义与因果结果共用一个图融合通道，不重复投票。查询措辞不改变图选项。

三种模式均支持 `"overrides":{"entity_semantic_graph":"corroborated"}`。直接检索与排序后，系统可在原有预算内补入一处有独立依据的后续用户原文、别名关联原文或明确引用的早期陈述。该选项不参与图通道投票。生效条件见[索引与检索](indexing-retrieval.md)。

Fast、Normal 和 Deep 均提供可配置预设。可选 `overrides` 仅在本次请求中覆盖所选预设（`search.fast`、`search.normal` 或 `search.deep`）的指定字段和共享的 `lexical_ranking`、`partial_match_gate`、`adjacent_user_context`、`adjacent_user_context_max_chars`、`causal_graph`、`fact_source_bodies`。省略字段继承配置，支持可空的字段可显式清空。例如 `{"user_id":"alice","query":"What happened last month?","recall_level":"fast","overrides":{"temporal_nodes":300}}` 将 Fast 遍历调至 300 节点并沿用 `max_results: 88`。直接和批量及规划的各子查询继承覆盖，覆盖后的上下文总额在子查询间分配。未知字段、非法值和合并后的非法组合在检索前返回 422。模型、凭据、超时和准入限制由运维控制。Fast 的非 null `fast_graph` 优先于 `overrides.entity_semantic_graph`。`diagnostics.search_config` 记录有效预设和共享覆盖，子查询最终上限取其预算份额。[配置参考](../../configs/README_CN.md#7-时间遍历预算与请求覆盖)

Normal 和 Deep 可用 `models.reranker` 根据原始查询为已加载正文的候选评分。各自 `rerank_candidates` 默认为 48，可单次覆盖，null 选择完整的有界融合列表。通过 `allow_partial` 允许评分失败降级时，保留融合相关性，并在 `diagnostics.degraded` 标记 `rerank`。[重排设置](../../configs/README_CN.md#6-来源正文与重排)

### 上报记忆引用

同时拥有 `memory:read` 和 `memory:append` 权限的宿主可以在回答完成后，为每条召回记录上报一次引用。使用召回返回的 `trace_id`，仅上报回答引用的事实或洞察在 `items` 中的 `unit_id`。数字引用按原始数组位置对应，无法确认时跳过。OAM 默认接收报告，[OpenClaw、DeepSeek Harness 和 Hermes](profiles.md#引用反馈) 默认上报引用。自定义客户端可以跳过此步骤。

```http
POST /v1/users/lin/memory-citations HTTP/1.1
Content-Type: application/json

{"trace_id":"trace_42","unit_ids":["memory_17","insight_unit_9"]}
```

以上 ID 仅作示例。每次提交 1–200 个 ID，成功返回 `200` 和 `{"status":"recorded","credited_units":2}`。排序和重复 ID 不影响结果。重复提交同一有效集合返回原回执，不延长有效期。同一记录改报其他有效集合返回 `409`。格式错误返回 `422`。记录不可用、首次上报时内容已过期、引用未返回或失去资格的条目时，整次上报返回 `404`。

去重后的 ID 与上报时间保存在召回记录的元数据中。首次上报需要可读的召回内容。已记录的引用随元数据过期或脱敏而失效。上报不会触发刷新或改变搜索结果。详见[默认画像的引用反馈](profiles.md#引用反馈)。

### 画像资料与刷新

OAM 支持在自定义画像注册、刷新和一次性生成时提交可选的 `response_schema`。校验、继承、自动重试和失败处理见[结构化输出](profiles.md#结构化输出)。

画像读响应的 `default_prompt` 是未设置自定义指令时采用的[画像提示词](../../src/oam/profiles/prompt.txt)，无画像或因预览预算省略正文时也可获取。已保存的自定义 `instruction` 全文用于检索，并指定生成内容的主题和格式。Inspector 使用完整服务预览限额直接打开已保存画像，普通刷新复用已保存指令。自定义面板提供指令输入、应用并刷新、恢复默认，以及可展开的只读默认提示词。

`POST /v1/users/lin/profile-data` 接受 `{"profile_data_id":"basic","subtype":"basic-profile/v1","content":{"date_of_birth":"1990-05-10","interests":["hiking"]}}`，或已注册的 `preferences/v1` 资料及 `example_language`、`domain`。要求 `resource:write` 和 `Idempotency-Key`。修订使用带 `If-Match` 的 `PUT /profile-data/basic`。已知字段确定性地映射至画像，保持在普通召回之外。非法映射在激活前拒绝。保存完整接收的 JSON，活跃新版替代旧精确值。资料和文档通过各自路由管理，无 `resource_type` 选择器。各自集合保留可读的原件。

如需自定义字段，可提交 `{"profile_data_id":"directory","subtype":"structured/v1","content":{"person":{"name":"Lin","family":[{"relationship":"father","name":"","age":null}]}}}`。调用方负责校验业务字段。OAM 要求 `content` 为非空对象，各层键名均非空且不能只有空白字符，数值必须有限。每个顶层键映射为一个精确字段。例如，`content.person` 的值保留整个家庭成员数组、空字符串和 `null`，并附带来源版本和字段路径。

为每个独立来源使用固定 ID。替换整条记录时，向 `PUT /v1/users/lin/profile-data/directory` 提交完整内容，`If-Match` 填写当前 `active_version`，并使用新的 `Idempotency-Key`。`202` 表示已受理。通过 `GET /v1/users/lin/operations/{operation_id}` 查询处理结果，再通过 `GET /v1/users/lin/profile-data/directory` 核对生效版本和 `mapped_fields`。即使用户尚未对话，后续刷新也可基于这些字段生成带引用的画像。

`GET /v1/users/{user_id}/profile` 返回存储的 `content` 字符串、独立 `references`、可选 `instruction`、最近发布的 `updated_at`、机器可读 `freshness` 与处理计数。合格学习条目未经检查或放不进输入时计入 `uncovered_inputs`。`selection_coverage` 分别报告发布版本已选、未检查和因预算省略的数量，旧版本可为 null。旧字段式版本仅在所有证据仍合格且有当前引用时，在读取时渲染为同样文档格式，不调用生成模型或写库，并保留原输入身份及发布时间。无可读版本时 `content: null`。可选非负 `max_tokens` 受 `profile.max_response_tokens` 限制，默认 18,000。超过预览预算时省略整个文档。默认 Markdown 包括 `## Main content` 与 `## References`，使用选中的 L1、L2 和精确资料值，L0 验证引文，衍生洞察与其事实共用证据。合格 L1 变化影响生成输入身份，可读的已有版本继续使用直到刷新替代。画像概括当前长期状态，使用已解决纠正后的最终证据，略去临时测试标识，简要概括有用的更广泛活动；未知性别省略，陈述的既往年龄保留来源日期，生成用 “the user”。 Inspector 将覆盖计数保留在默认收起的生成详情中；预览预算从不将主张与 References 分割。 `POST /v1/users/{user_id}/profile/refresh` 可提供自定义指令，指定主题和格式（例如 JSON），或以 `reset_instruction:true` 恢复默认。省略则用已保存指令。提示词、输入预算和指令参与输入身份，之后不同指令或重置会先取消冲突中的画像任务，再返回当前画像或接收新操作。增量刷新时，输入和指令未变且没有启动洞察重试则返回 `200`，生成调用为零。启动洞察重试、输入变化或要求完整重建时返回 `202` 和操作 ID。启用洞察时会推进待处理洞察，仅 L1 时无需等待洞察。刷新等待活跃的初始索引和洞察任务，对符合条件的失败来源索引最多重试一次，并可为每个符合条件的失败洞察操作发起一次关联重试。同一批次的失败输入共用这次重试。工作进程推进初始索引后新排队的洞察时不会占用画像生成尝试。洞察终止失败时，画像可使用合格证据发布并报告部分覆盖。画像失败后，洞察仍可独立处理。兼容检查点可复用。必需的来源索引耗尽重试、需要重新规划或外部结果需核对时返回 `409 ProfileInputsNotReady`。 默认 Markdown 引用为生成支持列表的位置，重复 ID 去重并重新对应编号，未支持 ID 和越界编号被拒绝。事实或洞察只有省去原段落才能放入预算时，可保留来源标识和日期，而不把段落正文送给模型。没有可容纳的支持或精确字段时，在生成前失败。发布前校验引用支持及来源。还持有尝试所有权时记录已完成向量调用与失败生成用量。引用来源撤回或被替代后旧自由文档整体停止返回，直到重建。生成失败仍保留有资格的旧版本。模型调用中断时，请检查操作的[自动恢复状态](operations.md#4-限制与失败责任)。操作终止后若外部调用结果仍不明，再次刷新将返回 `409 ProfileRefreshUnresolved`，直至核对。仅写入证据资源不改画像输入身份。

配对的可选 `time_basis` 与 `time_window` 显式覆盖查询日期解析。`time_basis` 支持 `event`、`referenced`、`mentioned`、`created`、`updated`，窗口 `start` 与 `end` 必须有时区且开始早于结束。半开窗口只改变时间排序，其他通道和最终接收可使用窗口外证据。若没有显式窗口，使用本次捕获的 UTC 参考时刻，或提供带时区的 `reference_time` 和 IANA `reference_timezone`。受支持的英语、中文和部分日语日期可在任一模式启用时间传播。两个绝对日历端点经 `to`、`from … till/until …`、`between … and`、范围标点、到、至或 から … まで 连接时，半开区间包含最后的日、月或年，本地边界遵循夏令时。独立日期、反转端点、紧邻的 `compare`、`compared` 或 `comparing A to B` 及钟点或相对时间范围视为有歧义。裸 `A to B` 可作为范围，解析器不分类更广的自然语言比较意图。歧义、无效和不支持的隐式日期保留普通召回并报告诊断，非法显式窗口拒绝。权限来自用户绑定，无独立租户或集合选择器。召回的生成模型调用次数为零。

批量将同一模式和时间选项用于每条调用方查询，无显式窗口时按共享冻结时刻分别解析。开始前校验 `search.max_queries` 和每条查询 token 上限。一个模式总额平均分配，余数分给前几条，未用预算不再分配。按默认配置，批量请求包含两条查询时，Fast、Normal、Deep 模式下每条查询分别获得 4,000、6,000、8,000 token。每条继承 `include.chunks`，独立保留 `items`、完整 `context`、诊断和完整计数，只入选可放入份额的组。结果报告 `ok` 或 `partial`、按序索引、合计 `context_tokens` 以及各失败码。全部失败则请求不可用。期限到后运行中的子查询标为超时，排队查询取消，已运行的只读查询可在自身超时内完成。能力接口提供并发和共享期限。批量编排用 `request.batch_deadline_seconds`。

规划搜索要求可选规划模型已启用。规划器保留完整原始查询为首项，在共享时限内生成互补证据查询。原始与去重后的扩展共用 `search.max_queries`。只允许一项时直接搜索原始查询，规划状态 `skipped`，调用为零。统一参考时刻及原查询显式或可无歧义推断的窗口适用于所有子项。原查询日期有歧义时，不会生成共享窗口。响应报告已执行计划、实际调用数、模型用量及回退原因。价格无权威绑定，`cost` 为 null，服务商未报的用量为未知。模型失败或计划无效时，在剩余时间内使用原查询，不重试规划。规划与所有子查询共享 `request.delegated_deadline_seconds`，子项保留所选模式自身期限。批量搜索同样通过 `request.batch_deadline_seconds` 限制编排时间，更短的调用方期限优先。未完成规划请求可能在超时返回后继续排空，期限后不会派发子查询。规划角色未配置时能力显示禁用，路由返回能力不可用。子查询仍执行普通召回。

## 4. 来源控制、调试和导出

### 读取各层记忆

使用 `POST /v1/users/{user_id}/evidence/search` 浏览原始记录（L0）。发送 `{}` 可查看最新来源，也可发送 `{"query":"车票","limit":20}` 等 JSON 请求。该只读操作需要 `memory:read` 权限，无需调用模型。搜索内容放在请求体中，避免出现在 URL 访问日志里。可选的 `query` 最长 1,024 个字符，支持精确匹配来源 ID，或在可检索的对话段落内查找不区分大小写的连续原文。系统去掉首尾空白后，空查询匹配所有包含可检索对话段落的来源。筛选在分页前执行。

`items` 中每条记录对应一个当前来源，包含 `source_id`、`active_version`、`created_at`、`passage_id`、从零开始的消息序号 `message_index`、`role`、最长 240 个字符的纯文本预览 `preview` 及 `memory_count`。预览按消息顺序选取首个匹配段落。浏览或按 ID 匹配时优先展示首个用户段落。计数按引用该来源的当前 L1 记忆去重。使用 `GET /v1/users/{user_id}/evidence/{source_id}` 阅读原始对话，使用 `GET /v1/users/{user_id}/memories?memory_type=basic&source_id={source_id}` 查看关联记忆。

结果按来源创建时间、来源 ID 依次降序排列。每页默认返回 50 条，允许 1 至 200 条。翻页时保持查询不变，将返回的 `next_after` 作为 `after` 传入。游标为 null 表示已到末页。若返回的 `policy_epoch` 发生变化或游标失效（422），请从第一页重新读取。

用 `GET /v1/users/{user_id}/memories` 直接读取 L1/L2，用 `GET /v1/users/{user_id}/profile` 读取 L3。L1 列表的每条记录包含当前证据支持的 `entities` 数组，每个实体含 `entity_id`、`name` 和 `mention`。三者要求认证租户和用户范围内的 `memory:read`，均不调用模型，只返回当前合格内容。资源和画像资料属各自集合。L3 是一份存储文档。画像缺失、支持失效或因预算省略时，`content: null`。检查 `freshness` 与 `omitted`，读取不会刷新画像。

洞察列表项和详情包含非空 `title`，最多 120 字符，完整正文仍在 `text`。标题表示长期主题，通常会在增加事件或状态时保持不变。当证据改变或澄清主题时，合成可修订标题。仅更新支持证据时保留标题。可移植导出包含同一标题。旧记录直接使用存储的主题标签或长度受限的正文预览，无需调用模型。

`POST /v1/users/{user_id}/profile/refresh` 接受完整的 `instruction`，例如 `{"instruction":"Return a JSON profile emphasizing ongoing projects and communication preferences."}`。完整指令用于检索证据，并在[按主题生成提示词](../../src/oam/profiles/reflect-prompt.txt)下指定回答的主题和格式。刷新同时要求 `memory:append` 和 `memory:read`，可异步生成画像。`GET /profile` 同时返回已有的 `instruction`、内置 `default_prompt` 和正文。`{}` 复用现有指令，`{"reset_instruction":true}` 恢复默认。显式指令和 true 重置不能同时提交。

[画像调度和自定义生成](profiles.md)说明用户级 `GET`/`PATCH /v1/users/{user_id}/profile/policy`、通过 `POST`/`GET /v1/users/{user_id}/profiles` 注册和列出持久化画像、具名 `GET`/`DELETE /profiles/{profile_id}` 与 `POST /profiles/{profile_id}/refresh`，以及画像级 `GET`/`PATCH /profiles/{profile_id}/policy`。调度设置按全局 → 用户 → 画像继承。仅画像级策略支持保存 `instruction` 和 `response_schema`，保存后等到后续刷新时才生成画像。策略响应包含生效 `policy` 和显式 `overrides`。更新需要读取及追加权限。单数画像路由指向持久化 `user` 画像。所选画像有刷新记录时，读取响应包含 `refresh_operation`。同步 `POST /profile/generate` 要求读取权限，返回带引用的结果和 `Cache-Control: no-store`，不保存画像或自定义输出正文。

刷新 `mode` 默认 `incremental`，也可选 `full`。`full` 总会安排重建。增量刷新保留当前受支持的主张，应用新增或变化的合格事实和洞察，并删除支持被撤回的主张。此前完整重建省略且未变化的输入仍显示为未覆盖，需再次完整重建才能重新考虑。待处理增量输入可在后续增量中考虑。旧版不兼容、自定义格式、指令变化或精确画像资料可能要求完整重建。`stage_state` 记录请求模式、实际模式和回退原因。增量更新超过最大存储大小时失败并保留先前版本，可用完整重建压缩。

L1 列表及详情返回已存储的 `category`（`fact`、`preference` 或 `experience`）；L2 返回 null。读取已有索引，不生成也不重新索引。

`GET /v1/users/{user_id}/memory-stats` 需要 `memory:read` 权限，统计当前授权用户的全部合格记录。`resource_count` 为活跃证据资源数，`memory_categories` 包含 `fact`、`preference`、`experience` 各类别的记忆数，`link_types` 包含 `temporal`、`semantic`、`entity`、`causal` 各类关联数。关联采用与 `memory-links` 相同的资格判定和去重方式。语义和因果关联按存储方向对记录对计数，时间关联和共享实体关联按无序记录对计数，每对在同类型中计一次。关闭因果索引时，因果关联数为零。

同一接口加上 `?count_only=true` 时返回[集合选择器](memory-web-ui.md#2-连接到你的记忆)使用的两项计数，跳过图谱统计。例如，响应为 `{"memory_count": 8, "resource_count": 2}` 时，集合共 10 项。`memory_count` 统计通过 `GET /v1/users/{user_id}/memories?memory_type=basic` 可见的事实、偏好和经历。`resource_count` 统计资料库中的活跃资料，每份资料只计一次，与页数和段落数无关。

`POST /v1/users/{user_id}/memory-links` 在 `memory:read` 权限下接收 `{"unit_ids": ["unit-id"]}`，最多 200 个 ID。返回最多 2,000 条 `edges`，含 `source`、`target`、`kind`（`semantic`、`temporal`、`entity` 或 `causal`），以及 `truncated`。两端须为传入集合中、当前认证用户范围内的合格记录；读取不调用模型。

| 列表参数 | 契约 |
| --- | --- |
| `memory_type` | `basic` 为 L1 事实、偏好和经历，`insight` 为 L2 洞察。省略返回两者 |
| `category` | 可选已存储 L1 类别：`fact`、`preference` 或 `experience`。在计数及分页前筛选；省略包含所有类别。 |
| `source_role` | 可选来源消息角色 `assistant` 或 `user`，取自 L1 记录的 `locator.role`。在计数及分页前筛选，仅返回具有该角色的 L1 记录。 |
| `source_id` | 可选来源 ID，精确匹配。仅返回有有效引用指向该来源的 L1 记录，在计数及分页前筛选。 |
| `limit` | 每页数量，默认 50，范围 1–200 |
| `offset` | 从 0 开始，最大 `9223372036854775807`，默认 0。每页 50 条时依次用 0、50、100 |
| `after` | 可选，取自 `next_after` 的 `unit_id`，不能与非零 `offset` 合用。跨页保持 `memory_type`、`category`、`source_role`、`source_id` 及 `limit` 不变 |

响应包括 `items`、`total`、`limit`、`offset`、`next_offset`、`next_after`、`updated_at`、`policy_epoch`。`updated_at` 是所有符合所选筛选条件的当前合格记录中最新的 `created_at`，与分页无关，集合为空时为 null，描述发布时间。`total` 统计所有符合所选筛选条件的合格记录，即使当前页为空或超出末尾。末页或游标模式的 `next_offset` 为 null，游标模式也返回 `offset: null`。按 `display_time DESC, unit_id DESC` 排序，时间相同时有稳定顺序。同一数据库语句给出计数和本页。后续请求读取即时状态，索引、移除与修订可能使偏移变化。浏览变化中的集合可用游标，需要固定快照时使用导出。已撤回内容不会因游标保留，清理后游标可能失效。

[列表和详情](../../src/oam/db/inspection.py)通过 `display_time` 返回用于排序和分页的时间。优先采用[来源消息](../../src/oam/workers/index_source.py)的时间（`mentioned_at`），其次是来源创建时间（`source_created_at`），最后是索引时间（`created_at`）。`source_created_at` 优先使用调用方提供的时间，未提供时使用 OAM 首次收录该来源的时间。没有关联来源的洞察通常使用索引时间。补索引保留消息的原始时间，`created_at` 仍记录索引写入时间。

`occurred_start` 单独表示记忆中最早的事件开始时间。只作为参考提到的日期不计入事件。时间戳采用 RFC 3339 格式，未知的 `occurred_start`、`mentioned_at` 和 `source_created_at` 返回 null。

每项包含 `memory_type`（L1 为 `basic`、L2 为 `insight`）、`unit_id`、`kind`（`fact` 或 `insight`）、规范 `memory_id` 或 `insight_id`、完整 `text`、`created_at`、`locator`、`citations`、`supports`、`affected_insight_ids`。L2 另有当前 `insight_revision` 和描述性 `subtype`，只返回当前版本。详情通过 `GET /memories/{memory_id}?memory_type=basic` 或 `GET /memories/{insight_id}?memory_type=insight` 读取，返回列表项字段和 `policy_epoch`。路径使用规范 ID，区别于检索 `unit_id`。`memory_type` 缺失或未知、分页值非法时返回 `422`。缺失、类型错误或不合格的记录返回 `404 MemoryUnavailable`，无用户权限时返回不可枚举的 `404 UserUnavailable`。读操作完成日志关联响应的 `X-Request-ID`，记录类型、分页、数量、结果和耗时，省略凭据及记忆正文。

列表和单项读取各输出一条完成日志，以响应的 `X-Request-ID` 关联，包含记忆类型、分页元数据、返回数量、结果及耗时。日志不含凭据和记忆正文。

类型详情还返回 `entities`、`relationships` 和 `relationships_truncated`。实体含有来源支持的 `entity_id`、规范 `name` 与已观察到的 `mention`。洞察列出其支持事实中的实体。关系包括已保存的 `caused_by`、`updates`、`semantic`、`temporal`、`shared_entity`，带当前合格记录的规范 ID 和可读 `text`。有向关系的 `direction: outgoing` 表示选中记忆是起点，`incoming` 表示终点。时间关联无向，包含 `time_basis`、`gap_seconds`，可用时另有 `time` 中的 `memory_start`、`memory_end`、`related_start`、`related_end`。ID 顺序不代表时间。实体共同出现或身份相同与带类型的实体关系分开。详情最多 50 条关系，依次优先因果、更新、时间、共享实体、语义，由 `relationships_truncated` 标记省略。关系两端均检查来源策略和名称支持。

`GET /v1/users/{user_id}/entities?query=Atlas` 列出最多 50 个当前有支持的实体。可选 `query` 匹配规范名称或别名的大小写不敏感子串。每项含 `entity_id`、`name`、`memory_count`、`first_mentioned_at` 和 `last_mentioned_at`，提及时间缺失时以记忆创建时间回退。响应另有匹配 `total`。分页前按 `memory_count DESC, entity_id ASC` 排序，使用 `after` 传入 `next_after`。 `GET /v1/users/{user_id}/entities/{entity_id}/memories` 返回名称及最多 50 条支持 L1，按 `(mention_time, unit_id)` 升序。提及时间缺失时用创建时间，`after` 使用返回的 `unit_id`。每项的 `source_chunks` 有真实 `text`、`source_id`、`source_version`、`passage_id`、已记录的 `mentions` 和支持 `quote`。原文与当前合格事实、实体归属、段落、代次和活跃版本绑定。两类实体响应均含 `policy_epoch`，缺失或不合格实体返回 `404 MemoryUnavailable`，计数、名称和支持记忆均依据当前来源及名称资格。

新实体以用户范围内唯一的规范化导航名称标识。来源识别为同一对象的提及复用 ID，有原文区分的同名对象使用 `Alex-1`、`Alex-2` 等显示标签，仍保留原写法 `Alex`。未解决身份时可保留事实，省略无法证实的成员关系。有用户证据支持的名称更正或改名可以更新 `name`，实体 ID 保持不变。当前的 `original_names` 和 `aliases` 列表省略已被替换的名称，引用原文保留原来的写法。迁移不会自动合并历史实体。

实体详情还返回有界 `original_names`、`aliases`、`original_names_total`、`aliases_total`、`names_next_after`。用 `names_after` 继续名称分页，只提供该游标时返回名称页与空 `items`，无需重新加载记忆页。记忆游标独立使用 `after` 与 `next_after`。可用时 `source_chunks.mention_spans` 含原段落 Unicode 码点坐标 `[start,end]`，右端排除。范围和名称需有当前原文支持，歧义旧记录不会高亮。Inspector 将 `memory_count` 标为「关联记忆」，按不同的 L1 记忆项计数。同一条记忆中多次出现同一名称也只计一次。

`GET /v1/users/{user_id}/entities/graph?query=Atlas` 返回最多 500 个合格 `nodes` 及匹配元数据，以及最多 5,000 条 `edges`，按共享事实计数及实体 ID 排序。每条无向边含 `source`、`target` 和 `weight`，权重是同时提及两实体的不同当前合格事实数。共现图只表达共同提及。`total`、`truncated`、`edges_truncated`、`policy_epoch` 描述覆盖和当前策略。

`GET /v1/users/{user_id}/request-logs` 按时间倒序返回已授权个人请求的 `items`、过滤后的 `total`、`next_after`、`limit`、`offset` 和 `next_offset`。默认 `limit` 为 50，范围 1–500，`offset` 从 0 开始。可选 `operation` 按方法及路由模板不区分大小写匹配子串，`errors_only=true` 选 HTTP 状态至少 400 的记录，`status_code`（100–599）与 `request_id` 精确匹配。可以用 `after` 原值游标分页，或用 `limit`、`offset` 翻页，非零偏移不能同用游标。`summary` 含未筛选的授权 `total_calls` 和 `success_rate`，后者指 HTTP 状态小于 400 的比例，无请求时为 null。`scope` 标识授权租户和用户。摘要、过滤计数及本页共用 SQL 快照。 日志项有 `time`、`request_id`、`operation`、`status`、`duration_ms`、`error_code` 和 `operation_id`。耗时覆盖响应准备，日志持久化与后台工作另计。HTTP `202` 表示接收，完成状态查看关联操作。日志仅记录授权成功后进入个人路径的请求，排除健康检查、静态资源和日志读取，并省去凭据、请求响应正文、查询参数、原始 URL 标识及异常文本。PostgreSQL 在副本间共享记录，重启保留，目前无自动过期。日志在响应后写入并在正常停机时等待完成；日志失败发出关联警告，业务响应继续按原结果返回。此诊断历史只能用于排查部分问题，完整的安全审计还需其他记录。

在 `api_key` 模式中，将 `OAM_BASE_URL` 设为服务地址、`OAM_USER_ID` 设为已授权用户，通过安全方式注入 `OAM_USER_KEY`。以下是只读调用。

```bash
curl --fail-with-body --silent --show-error --connect-timeout 5 --max-time 30 \
  "${OAM_BASE_URL}/v1/users/${OAM_USER_ID}/memories?memory_type=basic&limit=50&offset=0" \
  -H "Authorization: Bearer ${OAM_USER_KEY}"
```

沿 `next_offset` 读到 null 可遍历所有 L1 页，改用 `memory_type=insight` 可读取 L2。使用返回的规范 ID 读单项，并单独读取 L3。

```text
GET /v1/users/{user_id}/memories/{memory_id}?memory_type=basic
GET /v1/users/{user_id}/memories/{insight_id}?memory_type=insight
GET /v1/users/{user_id}/profile
```

### 控制来源及检查处理

用规范 `memory_id` 或 `insight_id` 精确移除指定单元。检查和召回中的这两个字段独立于检索 `unit_id` 和洞察版本。路由决定目标类型。未知、其他用户或类型不符的 ID 返回 `404 MemoryUnavailable`，权限不足走现有不可用响应。移除不生成，返回 `target_kind`、相应类型 ID、`operation_id`、已提交的 `policy_epoch`、`cleanup_status` 和 `reused`。重复同一类型及 ID 返原有操作和当前清理状态。通用取消或重试不能撤销或复制已提交的移除。

L1 移除立即排除选中条目及受影响洞察。已存画像在手动或已配置的自动刷新发布新版本前不可读。原来源、段落和其他记录保留。清理先删除所属投影、索引、链接及失效洞察版本，然后依赖整合可开始。证据充分则用相同洞察 ID 和下一版本重新发布，否则可记录有效删除结果。格式错误或拒答仍为失败。直接移除 L2 会清理其各版本、保留事实，并且不会为重建该洞察安排任务。回执在 `stage_state` 列出关联整合操作 ID，分别检查清理与修复。所属语义向量和词法索引存于 `search_units`，在清理删除对应记录时移除。保留来源及无关条目的向量继续可用。SQL 删除不会立即擦除磁盘上的底层字节。备份和已下载导出继续遵循现有保留及归属规则。

恢复维护使用 `POST /v1/users/{user_id}/operations/{original_removal_operation_id}/recover`，返回原操作的 `200` 响应，只在原地重新激活 `failed_terminal` 清理或已登记的关联修复。保留操作及工作 ID、已提交策略代号、排除状态、支持输入、清理依赖、完成结果、兼容检查点和历史尝试。成功清理不再运行，排队或运行工作及余量不变。目标失败项取得配置的尝试额度、新栅栏值并清除旧所有者和租约。按现有整组待处理根任务容量接收，超限返回 `429` 且不更改状态。未知或外用户操作返回 `404 OperationNotFound`。非移除、已取消、来源已失效或外部结果不明时返回 `409 RemovalRecoveryConflict`。不明结果先用受所有权约束的 `reconcile-attempt`。仍标为运行的过期项、已取消工作、已移除内容、重新抽取、画像及备份有各自处理流程。

生命周期、调试和导出采用凭据所绑定的用户范围。默认用户密钥分别获 `resource:write`、`source:delete`、`debug:read` 和 `export:read`。在按用户分发密钥的 `api_key` 模式下，根密钥无法直接使用这些个人路由。`GET /resources`、`GET /profile-data`、`GET /memories`和资源详情或原件读取应用当前来源资格，响应组装期间策略变化时拒绝旧视图。列表含当前条目、用于下一实时页的稳定 ID `next_after` 和 `policy_epoch`。洞察 `subtype` 为 `preferences`、`patterns`、`projects`、`relationships`、`experiences` 或 `general_insights`，事实为 null。资源和画像资料列表的 `updated_at` 是当前活跃来源版本中的最新接收时间，空集合为 null。它跨越所有页，只度量接收。被撤回的内容不能通过游标访问。

删除来源返回 `202` 及 `source_id`、`excluded_versions`、已提交 `policy_epoch`、`cleanup_operation_id`、`cleanup_status`。服务端召回和检查读取会立即排除该来源，之后工作进程删除派生物及原始字节。重复删除复用清理回执。修订或删除若在发布结果前改变来源策略，相关的进行中召回可能不可用。新请求仍可召回其他活跃来源。

每次成功直接召回返回 `trace_id`。只有所有引用单元、图路径中间节点、已记录的别名见证均合格时，`GET /v1/users/{user_id}/debug/traces/{trace_id}` 才返回有界的已记录通道、查询摘要及选项、最终 ID、诊断和确切结果。`POST /v1/users/{user_id}/replays` 接受 `{"trace_id":"trace_...","mode":"inspect_recorded"}` 或 `"reassemble_recorded"`，两种模式都不再调用模型，报告一致、不同、过期或因策略遮盖。`GET /v1/users/{user_id}/debug/diff?before=trace_a&after=trace_b` 比较当前仍合格的已记录结果 ID 及上下文。候选或别名支持失效时返回 `policy_redacted`，不输出历史内容。模型重跑和画像快照差异需独立支持。

对于已记录的追踪，同时拥有 `debug:read` 和 `memory:read` 权限的调用方还可能收到 `candidate_previews`。该字段按单元 ID 提供未进入最终结果的检索候选项当前有效文本的前 160 个字符。没有预览时省略此字段。预览在查看时读取，不会改变已记录的结果或回放。

`POST /v1/users/{user_id}/exports` 捕获当前来源集，返回 `202`、就绪 `export_id` 和操作回执。`GET /exports/{export_id}` 返回格式 1 的清单，含来源版本、策略及代次、投影变更代号、各类数量、部分覆盖、SHA-256 校验和及安全相对成员路径。`GET /exports/{export_id}/records/{index}` 下载有界 JSONL 分片，`GET /exports/{export_id}/originals/{index}` 下载授权原件。记录区分来源、L0 证据与段落、L1 记忆及支持、合格实体及名称与支持和成员关系、L2 洞察及支持、资源摘要和当前合格的 L3 画像及版本与新鲜度。按清单路径将所有成员下载到 `manifest.json` 旁，再离线运行 `oam validate-export <directory>` 验证格式、数量、路径、大小、校验和、来源和原件身份以及 L1 到 L3 支持关系。捕获后新接收、发布索引、修订或删除会使后续服务器下载返回 `409 ExportPolicyChanged`，直至清理移除旧导出。请新建导出。已下载文件由调用方控制。

内置 `/ui/` Inspector 使用公开路由查看 L1 和 L2 的来源、读取和刷新默认画像及额外的具名画像、管理资源，以及查看任务就绪状态和直接召回的跟踪记录。用户凭据仅保存在当前页面内存中。来源和生成内容按纯文本显示，页面使用同源资源和内容安全策略（CSP）。[持久化画像路由](profiles.md)

记忆视图包含**原始记录**（`?view=memories&type=original`）、**来自消息**和**洞察**三个标签页。不带参数的 UI URL 打开记忆视图，`?view=memories` 打开 **来自消息**，`?view=memories&type=insight` 打开“洞察”，`?view=insights` 仍可作为别名。首页（`?view=home`）显示用户范围内的总数和最近学习的记录，个人侧栏各视图也有各自的 `view` URL。表格、时间线和来源图展示已加载记录，时间线按展示时间的本地日期分组，来源图将记忆连接到实际引用的来源 ID。快速筛选在已加载记录中查找文字和来源 ID。来源 ID 由服务端在分页前精确筛选。选择记录会重新读取类型化详情，打开详情及原始来源消息。记忆详情显示实体标签和可筛选的因果、时间、共享实体、更新及相似关系。聚焦关系图每页展示所选记忆和最多六条相邻记忆，有向链接以箭头表示，选择节点会重新读取对应的类型化详情。列表视图保留准确的关系和时间信息。检索视图向 `/v1/recall` 提交原始查询、`allow_partial: true` 及所选的 `fast`、`normal` 或 `deep` 模式。选择 **使用记忆集合默认值** 时省略模式。视图显示耗时、上下文 token 数及前 10 条结果。上下文和追踪中的**检索状态**只反映当前显示的这次检索。`diagnostics.degraded` 列表为空时显示**已完成**，有降级阶段时显示**已降级**并列出相关阶段。缺少该列表时显示**状态未知**。选择加载更多可查看同一响应中的其余结果。打开结果可查看引用证据及其标识。回答由调用方生成。请求失败时会显示错误，并保留上次成功的结果。查询成功时，即使返回空结果，也会替换旧结果。通过环回地址访问时，Inspector 可以在本地浏览器中保存最近一次成功查询时返回的证据快照。其中可能包含后来已修改或排除的来源摘录。打开引用的记忆、洞察或资源时，仍会向服务器请求符合当前来源资格的详情。类别筛选在服务端分页前执行。星图显示前 200 条已加载且匹配的记录之间最多 2,000 条关联，提供语义、时间、实体和因果开关。

画像资料通过 `/profile-data` API 管理，无独立的 Inspector 视图。API 接受按子类型定义的 JSON 值、可选的来源修订及截至时间元数据，保留原始信封，并要求修订时提供预期的活跃版本。手动或配置的自动用户画像刷新可纳入资料变更。生成的正文为只读。

实体视图先显示列表，显示关联记忆数及首次和最近提及日期。关系图可缩放、平移、按时效用色、按共现显示大小，支持悬停、暂停、全屏和本地 SVG 导出。点击节点或列表项打开侧栏，显示实体元数据及按提及时刻排序的原始段落，缺失时用记忆创建时间。原文中已记录的提及和别名在支持引用内以文本节点高亮，重复段落合并，并可跳转到学习记忆。导航和退出关闭图动画。请求日志有调用数、成功比例、全部或错误、状态、API、请求 ID 筛选、重置、可复制 ID 和分页。HTTP 成功比例包含 `202`；完成情况查看操作状态。两个视图均使用登录用户权限，退出即清除页面数据。

## 5. 响应语义

每个响应带请求 ID 和契约版本。异步工作区分 `accepted`、`source_searchable`、`memory_ready`、`insights_ready` 与画像新鲜度，后续阶段各自报告就绪。

召回返回带类型 `items`、完整 `context`、本地 `o200k_base` 的整数 `context_tokens`、`tokenizer`、`trace_id`，以及查询时间、执行或省略阶段、融合通道、部分覆盖、用量和耗时诊断。每条洞察保留子类型以及完整的 `supports` 和 `citations`。Fast 和 Normal 可在条目上返回 `citation_mode: references`，紧凑上下文中的引用给出洞察 ID、版本及从 1 计数的引用位置。空结果不会编造证据。事实保留引用、时间证据和图路径。设置 `include.chunks: false` 时省略原文正文。一个 `resource_passage` 条目可以包含多个段落。`unit_id` 标识最初参与排序的命中段落，`resource_window` 路径按引用顺序列出所有纳入的段落 ID。纳入 PDF 同页文本和相邻段落的规则见[资料库上下文扩展](indexing-retrieval.md#7-上下文组装)。带确证共同段落的事实在最早成员排名处与该段落合并显示，原文在事实前。其他会话引用显示来源版本、角色、消息 ID 和准确引文，未知引用形状保留完整 JSON。抽取的明确时刻与参考时区偏移量不同时，OAM 将当地时刻和原文中的时间表述一起展示。完成选取后，首组来源可以分别展示用户陈述的日期和推算出的事件日期或月份。只有用户原文完整、事实仅有一条支持引文、时间表述在引文中仅出现一次、事实与原文的陈述时间一致，且事件覆盖不含陈述日的完整当地自然日或自然月时，才进行这一展示。若完整上下文的 token 数增加，仍保留原展示。无法识别的元数据保留原有表示。完整非空时间一致时事实继承来源时间。重复时间列表可以共享 `Time: Tn` 及同一上下文内的完整 `Time Tn: ...` 定义，仅在底层时间证据完全一致且能降低完整计数时共享。结构化证据保留时间角色、范围、精度和时区。重放组装采用同样规则。计数纳入所有块、引用、限定词、定义及分隔符，须符合总预算或子项份额。此计数衡量 OAM 渲染后的文本。调用方用自身模型的分词器统计最终输入。

错误详情经过脱敏，外部获取和模型调用发生在授权后。无效凭据返回 `401`，请求体过大为 `413`，过期 `If-Match`、幂等输入变化、未解决画像刷新或导出策略变化为 `409`，显式输入或 URL 内容无效为 `422`，URL 来源不可用为 `502`，能力、必需召回阶段或检查进行时策略不可用为 `503`，召回期限耗尽为 `504`。需要隐藏的权限、来源、跟踪或导出 ID 使用不可枚举的 `404`。

## 6. 当前实现与验证

带用户资格的保存、召回、批量、规划、分开的资源和画像资料接收及生命周期、存储画像、已记录调试、导出和 Inspector 均已实现。隔离 PostgreSQL 验证涵盖资源修订删除、持久清理、活跃来源检查、记录策略遮盖、L3 导出与失效、基于 L2 的刷新、输入不变复用、失败保留以及证据排除。浏览器检查涵盖资源操作、画像状态及刷新、原文呈现安全、窄屏、凭据清除。画像资料接收与生命周期另有 API 检查。日期化的[发布证据（英文）](../release-evidence.md)记录具体服务商、应用多副本恢复和候选产物范围。

`GET /v1/users/{user_id}/profile/diff` 是保留且不可用的路径，不是受支持功能。OpenAPI 声明不证明可用性。可选规划端点需要显式配置并启用规划器绑定。

任一模式均可使用实验性的 `fact_source_bodies: assistant_deduplicated` 策略。它先完成普通 required 准入、生命周期检查及 token 裁减，再仅移除未截断、由助手支持的事实，前提是已选入准确完整原文、时间证据完全一致且事实无检索路径。保留全部原文、用户或混合或未知来源支持的事实及必需洞察成员。策略保持准入及条目顺序，不增加替代根候选，精确 token 数增加时回退到完整 required 渲染。仅在包含正文时生效。移除 ID 记录于 `diagnostics.context_budget.assistant_deduplicated_fact_ids`；此实验策略没有普遍准确率保证。
