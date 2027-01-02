# Open Agent Memory 运维

[中文文档](README.md) · [English](../operations.md)

## 概述

OAM 先加载内置默认值，再应用运维覆盖。必需的模型角色不会静默回退到其他服务商或模型；已经接收的异步写入不依赖客户端保持连接。

来源分段和最终向量输入接收共用 `models.embedding.tokenizer`，默认为 `auto`。精确匹配的模型名称会选择 OpenAI `cl100k_base` 计数器或内置的官方 Qwen3-Embedding 分词器。未知名称使用近似的 `o200k_base`。标量预设 `openai` 选择 `cl100k_base`，并将自动单条输入上限设为 8192；`qwen` 选择对应的已识别 Qwen3-Embedding 资源，无法识别时使用近似的 0.6B 资源，自动单条输入上限为 32768。对于名称不含已公布尺寸标签的在线 Qwen 模型，可设置 `tokenizer: qwen` 使用该近似预设。显式数值 `max_input_tokens` 始终优先，显式 null 表示不设本地上限。请求总量和条数限制仍由模型规则或显式覆盖决定。分词器对象选择配置好的本地计数器；显式 `null` 保留通用 `tokenizer.type`。抽取估算、画像计数和实时召回继续使用各自独立的计数策略。

向量绑定的 `max_input_tokens`、`max_request_tokens` 和 `max_request_items` 各自默认为 `auto`，可以覆盖为严格正整数，或使用兼容的 `null` 表示不设本地上限。解析器使用配置中的模型字面值，或从传入进程环境读取其 `model_env`，不会根据端点或凭据推断。运行时在构造时保存环境快照，因此更换模型后需要重启进程。未配置向量绑定时，保留通用计数器及无本地上限的旧行为。选择某个计数器不能证明其与远端服务分词一致；当前所有本地向量 token 计数均标记为估算。

| 精确模型规则（不区分大小写） | 计数器 | 单条输入 tokens | 每次请求总 tokens | 每次请求条数 |
| --- | --- | --- | --- | --- |
| `text-embedding-ada-002`、`text-embedding-3-small`、`text-embedding-3-large` | `cl100k_base` | 8192 | 300000 | 2048 |
| `Qwen/Qwen3-Embedding-0.6B`、`-4B`、`-8B`；不带命名空间的 `Qwen3-Embedding-<size>`；本地 `qwen3-embedding:<size>` | 对应的内置分词器，包含 EOS | 32768 | 未知 | 未知 |
| `kinfra-text-embedding-0.6b`、`kinfra-text-embedding-4b` | 近似 `o200k_base` | 32768 | 未知 | 128 |
| 其他模型标识 | 近似 `o200k_base` | 8192 | 未知 | 未知 |

表中列出 `tokenizer: auto`、分词器对象及兼容 null 设置使用的模型默认值。标量 `openai` 和 `qwen` 仅按上述规则覆盖自动单条输入上限，不改变请求总量或条数上限。只有这些精确名称会被识别；其他命名空间、后缀、生成、重排及多模态模型名称均按未知处理。请求上限未知表示没有额外的本地限制，不代表服务商容量无限。OpenAI 规则依据其[向量 API 限制](https://developers.openai.com/api/reference/resources/embeddings/methods/create)。内置 Qwen 文件离线加载、验证固定哈希，并保留精确的内容计数器身份；来源记录见[第三方声明（英文）](../../THIRD_PARTY.md)。运维配置的别名只声明本地模型身份，不能证明远端服务与之相同。

发起 HTTP 请求前，运行时和预检可在 Unicode 字符边界截短普通超长向量输入，以满足 `max_input_tokens`，计数包含分词器特殊 token。带前缀的段落输入必须保留部分正文。召回验证带前缀的完整查询，超出向量输入上限时跳过向量检索。告警记录条目下标、原始和保留的 token 数、上限及分词器身份，不记录来源正文。存储的来源、事实和原始查询保持完整，仅向量表示保留的前缀。若非空前缀也无法放入，则在 HTTP 前失败。显式 `max_input_tokens: null` 关闭该裁减。索引和 CLI 预检按生效的条数与 token 总量限制分成有序请求。每次段落向量请求最多包含 16 条输入，工作进程会为每批结果保存检查点。每个请求在 HTTP 发送前均须通过限额检查。来源分段在遵守有效单条上限的同时，仍保留完整来源覆盖。

托管的 `text-embedding-v4` 不属于原始 Qwen 规则，按未知模型处理。其[托管 API](https://www.alibabacloud.com/help/en/model-studio/embedding-interfaces-compatible-with-openai)记录上限为 8192 tokens 和 10 条。自动配置不识别此托管模型，需要显式设置对应上限。腾讯[模型列表](https://cloud.tencent.com/document/product/1823/130051#vec-model-list-section)为已识别的 KinFRA 文本模型标注 32K 上下文，OAM 使用 32768-token 输入上限。其[向量 API](https://cloud.tencent.com/document/product/1823/133515)建议每次最多 128 条。OAM 将 128 作为默认产品限制，不将其宣称为服务端硬上限。KinFRA 4B 文本模型返回 2,560 维向量。OAM 以 FP32 保存向量，用 FP16 HNSW 召回候选。文本端点沿用默认协议。[Kinfra 多模态配置](#向量索引策略)使用单独的端点。

实时召回使用缓存的本地 `o200k_base`，统计完整候选及返回上下文，与向量绑定无关。计数包括引用、引文、别名、日期、格式和分隔符。现有渲染字节以及紧凑或完整格式选项保持与记录回放兼容。旧轨迹按其记录的 Unicode 估算器重新计数，原生轨迹按 `o200k_base` 计数；不改写历史上下文和计数。该词表下的精确计数不等于回答模型的 token 用量。

使用本地分词器资源时，在 `models.embedding.tokenizer` 下设置 `{type: tokenizer_json, file_env: OAM_EMBEDDING_TOKENIZER_FILE, add_special_tokens: false}`，再用该环境变量指向本地 `tokenizer.json`。特殊 token 策略应匹配已验证的实际服务。OAM 仅加载指定文件，关闭其中保存的截断和填充，并对文件字节及特殊 token 策略计算哈希，不下载资源或静默更换词表。资源缺失或无效时，运行时和预检均失败。已发布的证据及用户命名空间继续合格。恢复工作保留已经发布的段落边界，输入匹配时复用检查点；保存的输入超限时，仍可能在向量接收阶段明确失败。

启动升级后的工作进程前应用所有迁移。会话索引先发布抽取事实和时间链接，再原子保存与来源、版本、索引代次对应的语义种子清单，完成直接工作单元，并在同一来源操作下排队依赖它的 `index_semantic_links` 工作单元。直接记忆此时已经可检索，`memory_ready=true`、`temporal_links_ready=true`，但 `links_ready=false`，来源操作仍为 `processing`。语义工作进程在共享用户行锁之外读取有界候选，重新检查来源资格、代次、租约和栅栏后受控分批发布。成功后设置 `links_ready=true`，完成来源操作，并在启用洞察时按配置延迟安排独立整合。空种子集合仍经过语义任务认领并完成，无需读取邻居。`worker.claim_semantic_links` 可暂停队列中的语义任务而不消耗认领次数。既有内联语义阶段及队列语义单元仍可恢复，兼容的事实、向量和检查点会复用。语义失败不会清除已经发布的直接记忆；应检查操作的就绪状态和失败详情，不能将直接记忆就绪等同于链接全部就绪。需要完整图覆盖时，应等待 `links_ready=true`。

模型正常停止但没有可见答案时，OAM 将本次尝试记为失败。正文为空、仅含空白、为 null 或响应只有推理内容时，都按此规则处理。内容索引可在 `retry.max_attempts` 额度内重试未完成的工作，默认含首次在内共四次。OAM 复用已完成的检查点并记录每次尝试的用量。额度耗尽后，操作状态为失败或部分完成。显式返回 `{"outcome":"no_facts","facts":[]}` 表示成功，无需重试。响应体不是合法的 JSON 对象或生成响应的外层结构损坏时，也可在剩余额度内重试。服务商明确返回错误、拒答、工具调用、用量数据无效和达到输出长度上限的情况不走此重试路径。模型客户端不额外重试，语义链接重试策略不变。详见[模型错误与自动重试清单](model-retries.md)。

发布运行时需要在安装 OAM 前提供系统 PostgreSQL 客户端库 `libpq`。本地开发依赖组安装自带依赖的 Psycopg 二进制扩展，发布安装不包括该组。发布镜像必须保留系统库许可证声明。

Fast、Normal 和 Deep 在 `search` 下共用 `lexical_ranking: whole_query`、`partial_match_gate: user_fact_exchange`、`adjacent_user_context: true` 及 `adjacent_user_context_max_chars: 1000`。将 `search.partial_match_gate` 设为 `"off"` 可在三个模式中关闭筛选。来源种子上限也限制用于间接助手回复交叉验证的原始向量候选前缀，但不会将可选用户上下文限制为最早放入的事实。这些流程复用已有向量、词法和来源数据。Fast 始终跳过模型重排。直接词法用户原文，以及词法记忆候选中排名第一、已加载且保存为用户或助手角色的合格原文，可以无需另一个召回事实而通过局部证据检查。排名第一的用户原文会占用此例外；较弱的助手原文仍需既有的独立或局部证据。此资格不改变相关性顺序和预算，也不赋予见证或来源发现权限。启用筛选时，补充用户原文在独立用户事实的来源版本中发现，并共用全局来源种子上限；这些原文在所属事实之后竞争，不得为助手回复或进一步恢复提供资格。检查 `diagnostics.local_context`、`local_context_selection` 耗时及对应召回日志，可确认配置的筛选实际执行。`recovery_sources`、`recovered_user_originals`、`selected_recovered_user_originals` 和 `source_user_context` 分别标识合格来源、发现的完整原文、最终完整原文及所属事实；节选不计入完整原文数。向量检索不可用的部分召回报告 `dense_unavailable` 并保留词法结果。可选相邻用户上下文使用权威配置中的 `search.adjacent_user_context_max_chars` 字符上限，取前一用户段落的尾部及后一用户段落的头部。句子边界优先于分句，并防止错误处理数字或缩写；没有适合且可信的边界时省略可选内容。必需的被引用正文保持完整。节选携带字符范围元数据和可见上下文标记，共用已有条目和 token 上限；关闭 chunks 或节选放不下时跳过。诊断和关联召回日志报告生效字符上限。更改召回配置后应重启 API。修改这些检索字段不会重建或改写已有索引。[权威配置](../../configs/defaults.yaml)

每个模式独立选择 `entity_semantic_graph`。Fast 默认为 `"off"`，跳过实体图扩展。Normal 和 Deep 默认使用 `corroborated`，在排序后核实补充证据。要在排序时通过共享的已存储实体 ID 扩展，请选择 `light`。任一模式均可选 `full`，额外沿已保存的语义链接扩展。共享的 `search.causal_graph` 默认为 `false`，控制普通及时间检索的出向因果链接。关闭两类图控制后，时间日期筛选和时间链接仍然有效。单请求可通过 `overrides.causal_graph` 更改因果遍历。旧的 Fast 专用 `fast_graph` 请求字段控制实体和语义扩展。比较配置时，检查 `diagnostics.graph`（选中的 `entity_semantic_graph` 值）、`diagnostics.causal_graph` 及关联召回日志。

## 1. 配置

在 YAML 中设置 `search.default_recall_level` 和三种模式的 `search.<mode>.context_max_tokens`，重启 API 后生效。管理员可在 **Configuration（配置）** 中覆盖这四个部署默认值。`GET /v1/capabilities` 报告部署级设置。用户可在 **配置** 中单独覆盖当前集合的检索设置。排查差异时，先查请求中的显式值，再查[集合设置](api.md#集合检索设置)中的 `overrides` 和 `baseline`。保存的更改对各 API 副本上新的直接、批量和规划召回请求生效，无需重建索引。[Inspector 配置](memory-web-ui.md#4-管理召回默认设置)

### 可选决策模型

决策客户端默认关闭。在运维 YAML 设置 `models.decision.enabled: true` 并提供非空模型标识后才会启用。标准绑定使用 `DECISION_MODEL`、`DECISION_BASE_URL` 和 `DECISION_API_KEY`，独立于 VLM 设置。模型标识缺失或为空时保持关闭。启用的绑定需要有效 HTTP(S) 端点和非空凭据。预检验证所配置的路由。

支持的协议为兼容 Jev 的 `system_one`：OAM 通过 Bearer 认证向 `POST {base_url}/systemone` 发送 `model`、文本 `state` 和具名 `questions`。基础 URL 已以 `/systemone` 结尾时直接使用。选择题使用标签到说明的非空映射；`noul` 返回是或否的概率；评分题使用至少两个等级的有序列表，返回从零到末级索引之间的小数。`oam.models.decision.DecisionQuestion` 定义这些输入；`RuntimeModels.decide(state, questions, timeout_seconds=...)` 返回类型化答案、服务商报告的模型来源及用量。选择和置信概率必须有限且在范围内；提供的分布不能替代服务商选定的标签。缺失用量保持未知。

绑定启用时，`oam preflight` 测试已知选择、正负概率及评分判断；决策探针失败会使预检失败。启动和就绪检查验证启用配置但不推理。运行时复用既有模型期限和 LLM 容量准入，仅尝试一次传输，并将无效、缺失或拒答结果作为错误报告。调用方负责语义不确定性、回退及花费准入；直接决策调用不会自动计入来源生成预算。修改后重启 API 和工作进程。此客户端本身不会启用 L2 捷径、画像更新筛选、自动刷新或检索重排；这些策略需要独立的使用方接入及验收证据。

### 向量索引策略

OAM 支持 1 至 16,000 维向量。首次迁移时按 `index.embedding_dimensions` 固定数据库维数，完整向量以 FP32 保存。更换维数时请在新数据库中重新索引，已有数据库会拒绝维数不一致的配置。2,000 维以内使用 FP32 HNSW。2,001 至 4,000 维使用 `halfvec` 表达式索引，并将查询和候选向量转换为 FP16。相似度接近时，候选及排序可能变化。4,000 维以上迁移会提示采用精确扫描，维护命令返回 `exact`，大集合检索可能变慢。

接入腾讯 TokenHub 时，将 `OAM_EMBEDDING_URL` 设为与 API 密钥配套的基础 URL。腾讯文档使用 `https://tokenhub.tencentmaas.com/v1`。如果密钥配置使用 `https://tokenhub.tencentcloudmaas.com/v1`，请使用该地址。OAM 会在基础 URL 后追加 `/embeddings/multimodal`。设置 `OAM_EMBEDDING_MODEL=kinfra-vl-embedding-2b`，并通过 `OAM_EMBEDDING_KEY` 提供配套密钥。该模型固定输出 2,048 维向量，请在初始化数据库前应用以下配置。[腾讯 TokenHub 多模态向量](https://cloud.tencent.com/document/product/1823/133515#c30cbb81-601e-4937-9c9d-894fd7ecabe2)

```yaml
index:
  embedding_dimensions: 2048
models:
  embedding:
    protocol: kinfra_multimodal
    capabilities: [embeddings, image_embeddings]
```

该协议发送一段文本，或一张附带可选说明的 PNG。TokenHub 将请求内容融合成一个向量。OAM 分开发送独立输入，索引时逐项保存检查点。运行 `oam preflight --config <operator.yaml>`，用配置的端点、密钥和维数验证文本与图像向量。用量中的 `image_tokens` 已计入 `input_tokens`。

使用 HNSW 时，`database.vector_index_mode` 选择 `small`（默认，共享 HNSW）、`large`（每个租户和用户一份部分 HNSW），或 `growing`（达到 `database.vector_index_min_rows` 前共享，初始阈值为 10,000 个带向量的搜索单元）。这些物理策略与召回模式无关。修改策略保留事实、向量、内容生成身份及已完成模型检查点。向量发现使用近似最近邻搜索（ANN）；图或支持候选的有界集合仍可能用精确分数排序。在严格的归属者筛选下，共享图可能返回较少匹配，应按预期用户分布评估候选覆盖和延迟。

运行 `oam vector-indexes --config <operator.yaml> --once --tenant-id <tenant> --user-id <user>` 为一个归属者创建或验证索引。省略 `--user-id` 选择该租户，两个都省略则选择数据库中的活跃用户。命令使用配置的迁移 DSN，需要不受行级筛选的运维权限。标准部署中的非所有者运行期角色没有建索引权限。维护通过数据库会话锁串行执行，因此需要直连或会话池运维连接。系统目录检查验证精确的表、归属谓词、余弦运算符类和 ready/valid 状态。遇到名称冲突时，命令会退出。中断留下的无效索引可以直接修复，无需重新抽取。

自动创建时，将 `oam vector-indexes --config <operator.yaml>` 作为独立特权维护进程监管。它每隔 `database.vector_index_poll_seconds` 检查一次，默认 900 秒，用 `CREATE INDEX CONCURRENTLY` 创建索引，集合缩小时保留有效专用索引。计数到所需阈值即停止，不在召回路径中执行。SIGINT/SIGTERM 阻止下一个归属者的创建，并等待当前操作结束；维护 SQL 有 15 分钟语句超时。创建后须验证实际使用了共享或归属者索引；系统目录中存在索引不能证明查询计划选择了它。自动切换和运维失败不会解除内容任务暂停或重置模型尝试次数。

### 洞察调度

`index.insights_enabled` 启用自动 L2 洞察合成。`index.insight_consolidation_delay_hours: 24` 为每个租户、用户和索引代次定义自动整合窗口。首个完成必需索引阶段的来源开启窗口，截止前就绪的后续来源共享截止时间。时长必须为正数，如 `0.5` 表示 30 分钟。旧 `insight_consolidation_delay_seconds` 除以 3,600 后改用小时设置。更改后重启 API 和工作进程。已经排队的窗口及旧任务保留保存的到期时间，既有索引仍可用。

默认关闭的用户级整合认领暂停仅供受控评测使用，普通 L2 索引无需运维操作。显式开启后，暂停跨工作进程重启保留，阻止排队的 L2 任务开始。它不停止正在运行的任务，不改变到期时间或消耗尝试次数；应在任务开始前设置，或先等待现有任务结束。解除后，已到期任务可以被普通工作进程接收。暂停是数据库状态，不是索引或召回配置项。

用 `oam l2-hold --config <operator.yaml> hold --tenant-id <tenant> --user-id <user>` 暂停，将 `hold` 替换为 `status` 或 `release` 可查看或解除。命令只使用运维配置选择的迁移 DSN，要求其有效 PostgreSQL 角色具有 `BYPASSRLS` 或超级用户权限，以免运行中的任务被行级安全隐藏。状态报告持久暂停及正在运行的整合任务数。只要存在运行中的整合，包括仍需恢复的过期认领，就拒绝设置暂停。命令不会取消任务或让未来到期的任务立即到期。

在已完成 L1 的集合上启用洞察后，运行 `oam l2-index --config <operator.yaml> --tenant-id <tenant> --user-id <user> --limit <source-count>`。此仅供运维使用的命令，最多为指定数量的活跃当前会话来源排队任务；这些来源须具有合格的已完成 L1，并保留原始代次和已有整合身份。命令不调用模型，也不修改 L1。新任务立即到期，遵守用户暂停及普通工作进程限制，并报告 `scheduled`、`scheduled_count` 和 `queue_full`。已有整合任务会跳过，包括失败任务；失败任务应使用原有重试路径，不能另建替代任务。工作进程处理队列后可再次运行命令，接收更多来源。

受预算约束的会话索引开始前，将 `index.generation_token_budget` 设为正整数。`null` 关闭新来源的预算限制。原始来源操作为每个来源、版本和代次固定预算，涵盖 L1、L2 文本生成、失败及重试调用。画像、向量和文档资源独立计量。每次可能发出生成请求前，包括抽取拆分重试，工作进程在用户锁内预留序列化文本请求的 UTF-8 字节数和完整输出 token 上限。模型运行时确认 HTTP 请求从未发出时，仍持有效租约的单来源任务释放该调用的预留额度。Chat 和 Gemini 以 `models.vlm.provider_output_token_bound` 声明的服务端最大生成量为预留依据，不向服务商发送限制。该值须覆盖省略输出上限时服务商允许的全部推理和可见输出，未知时拒绝派发受预算限制的请求。Messages 按实际发送的上限预留。已发出的请求、结果未知的请求以及未经确认的释放继续占用额度。已有 L1 启用预算时，使用完整的历史生成用量初始化计数。历史用量无法确认时阻止新调用。当前 Responses 请求缺少输出上限，无法用于受预算约束的生成。检查 `index_generation_budget` 日志和来源操作的 `index_generation_budget` 状态，分别报告预留额度与服务商实测用量。预算拒绝保留已完成的检查点，未完成工作按来源恢复流程处理。

`chunk.ingestion` 将每条消息或文档切为段落，目标为估算 2,048 tokens，硬上限 4,096，归属内容不重叠，并保留前置 128 tokens 仅供上下文使用。单段和分组抽取均遵守这些限制。空行定义段落，普通换行不会强制切分。能够容纳时保留完整段落，否则依次按多语言句子标点、分句、空白及有界字符切分。贪心组装可以为完成一个单元超过软目标，但不能超过硬上限。分段器以连续、不重叠的区间覆盖每个输入字符；纯空白片段不进入模型输入，已接收的原文不变。溢出重试使用同一标点检测器在中点附近拆分，保留两个精确来源子串。修改分段设置不影响已有合格记录的读取。会话、纯文本资源及原生 PDF 的重试保留已发布的分段边界，并处理余下来源文本。资源重试拒绝与既有发布结果冲突的解析。每个召回模式共用一份完整渲染上限，`search.fast.context_max_tokens`、`search.normal.context_max_tokens`、`search.deep.context_max_tokens` 默认分别为 8,000、12,000、16,000。默认包含 chunks，严格布尔值 `include.chunks: false` 排除所有完整来源正文，但保留合格学习条目、必需支持事实和引用。两种表示均校验来源资格及完整支持。共享 chunks 只计一次，放不下的完整组直接省略，不裁剪。只有一个合格 L1 事实时，其完整支持也受该上限约束。省略过大的组后，后续较小的组仍可入选。`search.<mode>.max_results` 分别限制学习条目池和完整原文池。召回专用设置不影响索引。应移除旧 `context` 配置及 `chunk.recall` 设置；没有独立的召回分词器选项或文本预算默认值。能力接口公布各模式上下文上限，运行时在召回响应中标识计数实现，精确模型输入计数由调用方负责。画像预览使用独立的 `profile.max_response_tokens: 18000` 默认值及上限。`profile.max_memory_tokens: 32768` 独立限制序列化后的所选记忆及来源信息，不含系统提示词、精确字段和指令。`profile.max_input_tokens: 1000000` 另用配置的分词器限制完整系统提示词及序列化用户负载。对于服务商上限更小的部署，应按实际上限配置。适用限制中更严格的一项决定候选能否放入；工作进程同时记录两种 token 数及上限。该计数未必与服务商模型相同，也不保证实际上下文一定容纳；运维方应选择适合的分词器和预算，并为输出和推理留出空间。

消息分组通过 `extraction.group_max_passages: 64` 默认开启。短来源的完整序列化输入及估计输出在限制内时，一次调用完成抽取；较长来源按来源顺序分组，不跨越不合格消息。设为 1 可逐段抽取。`extraction.group_max_estimated_output_tokens: 4096` 独立限制分组规划估算。调整抽取提示词中的输出目标不会改变该估算。长度截断响应会触发递归拆分重试，先在段落边界，再在单个来源区间的句子边界附近拆分。被截断正文绝不发布。不可继续拆分的溢出仍失败；错误 JSON 和其他服务商失败不触发拆分。每个子调用重新检查取消、来源资格，并在发出前续租带栅栏的认领。子调用按来源顺序在现有外层检查点内执行，用量与溢出尝试汇总；不完整拆分树会整体重试。更改分组设置会改变新任务的索引方案。既有完成投影仍可读。默认设置减少短来源调用，但真实模型覆盖、生成 tokens 及第一阶段延迟仍需评测。

抽取提示词选择重要且可复用的陈述，同时保留有实际影响的一次性事件、实体、状态更新链接、限定条件及日期证据，排除套话、通用建议和仅表示知悉的承诺。来源支持采用稳定的段落、来源和消息身份，以及一处未改动的唯一引文。分组抽取中，仅当未改动、非空的引文在所有提供段落正文中恰好出现一次时，才恢复缺失或无效的段落标识。仅供上下文的文本及既有事实引用不能确立归属；歧义匹配和与有效给定归属矛盾的引文仍拒绝。恢复保留输出下标并记录 `recovered_passage` 诊断，来源继续标记为部分完成，普通事实及元数据校验仍适用。抽取封装、调用方或模型产生的时间标注，以及存储的段落和事实定位符均不含字符坐标；引文有歧义时需要更长的精确上下文。时间标注共用角色、含时区的起止时间及精确引文。点或区间的范围包含规则及来源由服务端确定，参考时区由来源或请求元数据提供。精度、不确定性和持续时长保留在事实文字及引文中。版本化索引方案见[索引身份实现](../../src/oam/indexing/identity.py)。已有完成投影仍可读，启动不会改写或删除存储数据。升级前应按原契约处理完已接收的待处理任务。含已移除字符或时间分类、来源字段的原始标注封装不能由新严格契约回放；生成方案不会改写已接收的原文。既有数据不会自动迁移或删除。提示词示例和确定性测试不能证明完整历史质量或索引延迟一致。

`index.enable_causal_graph` 默认为 `false`，抽取使用共享实体、时间、更新提示词，不包含结构化因果链接。设为 `true` 后附加因果指令及共享示例的链接字段，保存通过校验的结果指向原因的链接。关闭时丢弃模型自行返回的 `caused_by`，但不会丢弃其他有效事实。此索引选择会改变生成代次。任何模式均可用 `search.causal_graph: true` 遍历已有因果链接，包括时间传播。只启用因果扩展时，配合 `entity_semantic_graph: "off"`。这些召回设置无需重新索引。

既有事实上下文和消息分组默认同时启用：`extraction.reference_max_facts: 10` 最多允许十条事实，`reference_max_input_tokens: 2048` 是可配置的估算 token 软目标。工作进程固定完整合格候选，为抽取请求派生同比例文本预览。计入序列化元数据后，所有长度的文本使用相同比例，不预留短文本或重新分配额度。预览在附近句子或逗号边界结束，因此总量可能超过目标。缩短的预览带 `text_truncated: true`，保留 ID、发言角色及时间元数据，其缺失限定条件仍未知。存储事实和完整新来源不变。`max_input_tokens` 仍对完整序列化模型输入施加硬上限；引用接收保留相关性顺序的前缀，不跳过较大的高排名记录填入低排名记录。将事实条数设为 0 可关闭引用上下文。选择复用段落向量，不增加生成调用。更改引用设置或索引方案不要求重建已经完成的集合。质量提升和第一阶段耗时需同条件真实评测，向量 tokens 应单独报告。

### 洞察复核（尚未发布）

**每份证据复核一次，相关证据变化后才重新考虑。** 即使没有新数据写入，运维人员也可复核已发布的 L2 洞察。先等待旧 worker 完成工作，再以兼容的配置启动升级后的 API 和 worker。启用洞察，为有预算约束的 Chat 或 Gemini 调用设置服务商输出上界，并使用与 `l2-hold` 相同的特权迁移角色。默认不执行定时复核。

```bash
oam l2-review --config operator.yaml --tenant-id "$TENANT" --user-id "$USER_ID" \
  --limit 4 --token-budget 16777216
```

将 `--limit 4` 换成 `--insight-id "$INSIGHT_ID"` 即可核查一条已报告的冲突。两种选择方式都会跳过不符合条件、正在处理或已复核的证据。指定数量时，优先选择多次被引用的洞察，再按修订次数从多到少、当前版本创建时间从早到晚排序。保留或修正决定覆盖处理后的支持事实集合和同一消息中可用于判断归属的事实。仅有措辞、时间、引用次数或推理强度变化不会触发再次复核。

命令将任务加入队列。先检查 `queue_full`。当它为 false 且 `operation_id` 为空时，表示未选中任务。否则通过 `GET /v1/users/{user_id}/operations/{operation_id}` 跟踪任务直至完成，并按洞察 ID 查看 `stage_state.review_results`。操作成功时仍可能有候选项被推迟。保留决定不改变版本。修正会更新版本，也可能断开归属错误的支持链接，原始事实仍然保留。每条候选洞察都必须有明确决定。每项文本修改必须定位唯一的原文片段，并直接引用与该洞察关联的来源段落。缺少决定或引文无效时按常规策略重试。这些检查可验证证据出处，无法保证模型对证据的理解正确。

示例预算是整次复核的预留额度。每次生成尝试都按请求字节数和服务商输出上界预留，重试同样计入。可对比 `stage_state.review_reserved` 和实际 `usage`。因预算或容量不足而推迟的项目可在条件满足后继续。归属不明或证据不受支持时等待相关证据变化。旧提议无法覆盖更新的版本。复核遵循常规 worker 的重试和暂停设置。

[复核设置](../../configs/README_CN.md#index-字段)默认使用高推理强度，每次回顾性复核最多包含 64 条事实，估算输入上限为 8,192 个 token。普通生成保留自身的推理设置。独立开关 `index.insight_review` 默认为 false。启用后，新的自动合并窗口会在发布前复核草稿，沿用现有的来源预算和分组限制。已检查的草稿会跳过对相同证据的再次复核。关闭该开关后仍可手动或定时复核已发布的洞察。

**可选的每日复核。** 启动升级后的 worker 之前，先应用[迁移 0071](../../migrations/0071_daily_insight_review.sql)。在 worker 配置中添加以下条目，并在所有副本上使用相同的策略。默认列表为空。嵌入式和独立运行的常驻 worker 均支持每日复核。单次执行的 worker 只处理已入队的任务。使用 Chat 或 Gemini 时，请将 `models.vlm.provider_output_token_bound` 设为未指定输出限制时服务商允许的保守上界，包含推理 token。示例假定已完成该配置。

```yaml
worker:
  daily_insight_reviews:
    - tenant_id: example-team
      user_id: example-user
      soft_token_budget: 100000
      token_budget: 16777216
```

尚无每日检查记录的用户在启用后即可接受检查。worker 可用时每分钟轮询一次。数据库时间戳确保每位用户在 24 小时内最多接受一次检查，重启后仍然有效。错过检查时，worker 恢复后只补做一次。即使没有候选项或队列已满，也会更新检查时间。入队事务失败时，检查时间保持不变。手动复核不重置计时。移除条目并重启 worker 可停止后续定时入队，已入队任务继续执行。

每日复核按优先级考虑所有符合条件的洞察，不限制条数。可选的 `soft_token_budget` 默认为每位用户每次复核实际报告的 100,000 个生成 token。输出已包含推理，失败和重试中已知的用量也计入总数。达到或超过目标时完成当前洞察，剩余候选项留到次日。独立的严格预算 `token_budget` 按上界预留，可能提前阻止调用，包括重试。两种预算均不改变发给服务商的请求，也不计入向量化 token。

`daily_insight_review` 日志记录操作 ID、选中数量和队列压力。`retrospective_review` 事件记录单个目标的复核决定。超出输入或预算上限的目标可直接推迟，无需调用模型。

**查看修正记录。** 使用与手动复核相同的特权运维环境。以下只读命令报告最近一次回顾性复核。添加 `--operation-id "$OPERATION_ID"` 可通过原始或重试操作 ID 选择一次复核。报告跟踪最近一次重试并保留原始预算。

```bash
oam l2-review-log --config operator.yaml --tenant-id "$TENANT" --user-id "$USER_ID"
```

JSON 报告包含各类决定的数量、推迟原因、预留 token 数和实际生成用量。`reviews` 数组记录每条洞察的结果、各次尝试的生成用量及最终作出决定的那次尝试耗时（毫秒）。尚未开始就被推迟的候选项消耗零个 token。两个版本都可用时，`corrections` 数组包含修正前后的版本以及新增和移除的支持 ID。任务执行中可能还没有用量统计。每个版本包含正文、标题、检索标签和排序后的支持 ID。证据不再符合条件或历史记录已清理时，不可用的版本显示为 `null`。报告可能含有私人记忆，请妥善保护。常规 worker 日志省略记忆正文。修正记录展示存储内容的变化，答案质量须另行评估。

### 模型生成

OAM 先加载[内置默认值](../../configs/defaults.yaml)，再应用默认运维文件和另行指定的 YAML。默认运维文件依次从工作目录下的 `configs/oam.yaml`、源码目录和已安装的包中查找。可通过 `--config` 或 `OAM_CONFIG` 另选 YAML。后加载的文件逐键覆盖，省略的键继承此前的值。在 0.4.0 中，非空的[部署环境变量](../../configs/README_CN.md#部署环境变量覆盖)覆盖 YAML 中对应的字段。CLI 启动时，继承的进程变量优先，`./.env` 只补充缺失变量。环境变量提供 PostgreSQL DSN、`OAM_ROOT_API_KEY` 和 `OAM_OPERATOR_API_KEY` 等部署凭据、通过 `model_env` 选择的模型名、选定绑定引用的端点及密钥、运维密钥交付目的地和可选配置路径。0.3.9 中的 `OAM_LIBRARY_MODALITIES` 只覆盖资料库上传策略，0.3.8 版本还会修改嵌入能力。[配置参考](../../configs/README_CN.md#常见运维任务)

API 和工作进程启动服务前，拒绝缺失或无效的必需 PostgreSQL 连接串，以及无法解析的已启用模型绑定。迁移只检查迁移连接，不要求模型凭据。启动检查不调用模型。可选的 `oam preflight` 解析 VLM 配置，并探测已配置的向量、重排和决策模型端点。

默认配置要求抽取、洞察、向量、资源摘要及画像生成。将 `resource.generate_abstract` 设为 `false` 会关闭资源摘要生成，并将该角色移出启动要求。生成角色共享 `models.vlm`，默认该端点支持文本和图像输入。向量及可选重排各有独立绑定。VLM 协议包括 `openai_chat`（`/chat/completions`）、`openai_responses`（`/responses`）、`anthropic_messages`（`/v1/messages`）和 `gemini_generate_content`（`/models/{model}:generateContent`）。应配置与协议匹配的基地址。Messages 使用 `x-api-key` 和 `anthropic-version`，OpenAI 协议使用 Bearer。原生 Gemini 使用 `x-goog-api-key`，并要求 `reasoning_mode: provider_default`。`models.reasoning_effort` 中 `null` 表示角色关闭，其他值启用角色。`reasoning_mode: legacy_chat` 保留既有 Chat thinking 和 effort 字段，`effort` 发送协议专用 effort，`provider_default` 显式省略推理控制。新的非 Chat 绑定必须显式选择非 legacy 模式。`reasoning_split` 仅支持 Chat。`null` 不发送，`false` 和 `true` 原样发送。请选择能在所设协议及参数下处理文本和图像的 VLM 端点。OAM 会记录实际请求中的服务商错误。Chat 响应开头完整的推理块会在 JSON 校验前分离，不完整或仅推理内容的响应判定为失败。Messages 响应报告的缓存和未缓存输入 token 均计入总量。服务商报告时，用量及日志提供缓存、未缓存及创建缓存的输入数。未知明细为 `null`，输入总量始终包含这些部分。OAM 不存储价格或计算费用。

Chat、Responses 和 Gemini 请求省略所有输出长度限制字段，覆盖文本、视觉、预检、重试和严格预算路径。提示词要求模型将推理和可见答案的总长度控制在工作负载 `max_output_tokens` 设置值的 85% 以内，向下取整。任务另有更短要求时以更短要求为准，画像目标最多 3,300 个 token。Messages 协议要求发送 `max_tokens`，默认 128,000。请按实际服务端与模型支持的值设置 `models.vlm.provider_output_token_bound`，并保留各任务的简短提示。所有协议仍受请求截止时间约束。

用 `models.embedding` 配置向量协议、模型标识、端点和可选密钥。默认协议 `openai_compatible` 在基础 URL 后追加 `/embeddings`。`index.embedding_dimensions: 1024` 决定数据库初始化及运行校验的向量维数，端点必须返回相同维数。无认证的向量端点可在运维 YAML 中设置 `models.embedding.api_key_env: null`。`models.reranker` 配置可选 Normal 和 Deep 评分，该绑定默认为 null。通过 `models.reasoning_effort.planner` 选择 effort 可启用可选规划器，它复用同一 VLM。

旧 `models.roles` 和 `models.bindings` 别名映射已不接受。应将共享生成定义移到 `models.vlm`，角色 effort 移到 `models.reasoning_effort`，向量和重排定义移到对应命名字段，并移除每个绑定下的 `thinking`、`reasoning_effort`。配置的向量维数必须匹配数据库 schema。维数相同不保证不同向量模型兼容；更换模型时，运维方应按需要安排重新生成向量。模型及生成方案变更不会自动重建已完成集合。

### 升级运维 YAML

[资料和画像数据列表](api.md#3-保存与召回)需要 PostgreSQL 16 或更高版本。升级前请先核对数据库版本并备份，保留原有数据库卷、凭据和嵌入设置。使用请求头身份认证或插件租户设置的部署，先按[认证升级步骤](#3-初始化与凭据)处理，再停旧服务。等待旧版本处理完已接收的任务，停止所有 API 和工作进程副本。检查[模型输出设置](#模型生成)，启用严格索引预算时尤其要核对 `models.vlm.provider_output_token_bound`。更新运维 YAML，使用 v0.4.0 执行 `oam migrate` 或启用 API 启动迁移。确认已迁移至 0070，再启动独立工作进程。

从 v0.3.5 升级时，[迁移 0067](../../migrations/0067_embedding_dimensions.sql)提高允许的向量维数上限，不修改已有向量，也不重建索引。请保留原有的 `index.embedding_dimensions`。如需更换维数，请使用新值初始化新数据库并在其中重新索引。各维数范围的检索方式见[向量索引策略](#向量索引策略)。

迁移 0063–0066 分别增加[集合检索设置](../../migrations/0063_user_retrieval_settings.sql)、[Markdown 图片存储](../../migrations/0064_resource_markdown_images.sql)、[中断推理恢复](../../migrations/0065_interrupted_inference.sql)及[有证据支持的名称变更索引](../../migrations/0066_entity_name_changes.sql)。已有原件和已完成的 L1/L2 仍可读取。迁移不会重跑抽取，也不会从历史段落中补推别名和名称更正。

对于仍使用 v0.2.0 模式的运维 YAML，从各模式下移除原有的 `causal_graph`、`fact_source_bodies`、`lexical_ranking`、`partial_match_gate`、`adjacent_user_context` 和 `adjacent_user_context_max_chars`，然后在 `search` 下设置所需共享值。各进程应加载同一份运维配置。旧预设值不同时，可在需要不同共享值的请求中使用 `overrides`。`entity_semantic_graph` 和数值限制仍按模式设置。Fast 跳过模型评分，运维 YAML 和 Fast 请求覆盖不再接受 `search.fast.rerank_candidates`、`search.fast.rerank_min_score` 所对应的字段。Normal 和 Deep 分别接受 `rerank_candidates`，配置了 `models.reranker` 时可调用评分模型。[权威配置](../../configs/defaults.yaml)

比较召回结果前，请检查已保存的部署和集合覆盖值。Fast、Normal、Deep 的上下文预算默认分别为 8,000、12,000、16,000 个 token。Normal 和 Deep 默认每个通道最多 96 个候选，个人证据最多 16 个候选，时间遍历最多 200 个节点，均采用 `corroborated` 在排序后核实补充证据。要保留原来的实体扩展方式，请在这两种预设下分别设置 `entity_semantic_graph: light`。[预设上限](../../configs/README_CN.md#5-默认值与示例)

## 2. 命令

- `oam preflight` 解析 VLM 配置、隐藏密钥，并探测已配置的向量、重排和决策模型。
- `oam migrate` 使用配置的迁移 DSN 应用版本化 PostgreSQL 迁移。
- `oam api` 运行 FastAPI、内置 Inspector，以及默认启用的嵌入式后台执行器。嵌入模式除 API DSN 外，还需要队列和工作内容 DSN。纯 API 进程应设置 `worker.embedded_enabled: false`。
- `oam worker` 使用配置的队列和内容 DSN 运行同一组后台处理器。`--once` 最多处理一个队列工作单元后退出。每个执行器最多有 `worker.max_tasks` 个并发任务，用户级认领、生成、向量和索引数据库事务各有独立上限。嵌入开关不会关闭显式启动的工作进程。
- `oam model-permits --config <operator.yaml> list` 使用迁移 DSN 的运维权限检查结果未确认的模型调用元数据。标准运行期角色无权直接修改许可记录。
- `oam model-permits --config <operator.yaml> reconcile <permit-id> --reason <text> --known-completed` 在独立确认远端已完成后释放许可。`--force-unknown` 则明确接受远端结果未确认，实际物理并发仍未验证。
- `oam model-permits --config <operator.yaml> configure` 在停止 API 和工作进程后应用 YAML 容量变更。活跃 HTTP 请求及运行中或结果不明的模型许可会阻止更改。
- `oam recover-bootstrap` 使用独立数据库管理权限，替换已经提交但一次性交付失败的初始化密钥。
- `oam validate-export <directory>` 无需数据库或模型，校验下载的格式 1 清单、每份声明的 JSONL 和原文、条数、哈希及来源和支持身份。

`GET /health/live` 报告进程存活。`GET /health/ready` 仅在以下有界检查通过时返回 `200`：API 数据库连接可读取所有必需迁移版本、已启用模型配置能解析、嵌入工作进程健康且其配置的队列和内容数据库可连接，以及模型接收可用。否则返回 `503`、原因及数据库和 schema 状态。就绪检查不调用模型，也不能证明服务商可达。部署此检查前应用 `0025_readiness_metadata.sql`，授予运行角色对迁移注册表的只读权限。

## 3. 初始化与凭据

独立镜像默认从数据库的引导状态确定认证方式。全新无密钥的安装会向任何能访问该端口的人开放默认租户的用户目录和集合。本地部署请将 Docker 端口绑定到环回地址。若要启用共享密钥，请在运行迁移时设置 `OAM_ROOT_API_KEY`，然后重启 API。为已初始化的无密钥部署添加首个根密钥后，现有集合会保留。数据库中已有密钥时，重启并省略环境变量仍要求凭据。标准镜像和 Compose 默认使用每用户密钥。

默认在启动 API 或工作副本前运行 `oam migrate`。0.3.9 标准镜像也支持设置 `database.migrate_on_startup: true`。API 将在打开运行期连接池前执行相同的迁移和凭据初始化。向 API 注入迁移连接（默认 `OAM_MIGRATION_DSN`），确保它和 `OAM_API_DSN` 指向同一数据库。若有意复用登录，可设置 `database.migration_dsn_env: OAM_API_DSN`。提前授予运行期权限，等 API 就绪后再启动独立工作进程。缺少迁移连接、迁移失败或凭据初始化失败时，API 不会启动。参阅[原生 Kubernetes 部署指南](../../deploy/k8s/deploy_CN.md)。

独立镜像已在入口脚本中执行迁移，应保持默认值 `false`。需要将迁移凭据与 API 隔离的部署也应保持默认值。应用 0017–0021 前，先处理完并停止旧 API 和工作进程，运行 `oam migrate` 后再启动新版。旧工作进程无法处理 0018 中具有依赖的画像任务，也无法写入 0020 要求的复数洞察子类型；新 API 需要 0019 的发布时间及 0021 的画像文档列。

当 `auth.mode` 的最终配置值为 `null`，且未设置 `OAM_ROOT_API_KEY` 和 `OAM_BOOTSTRAP_OUTPUT` 时，迁移会在全新数据库中创建活跃的 `default` 租户。API 选择 `none`，且必须监听环回地址。已有活跃根密钥的数据库选择 `api_key`。初始化未完成时拒绝启动。镜像默认值与访问验证步骤见[认证模式](authentication.md)。

`OAM_ROOT_API_KEY` 应为首尾无空白的单行密钥。迁移时只将摘要写入数据库，不写交付文件。另一方式是通过 `OAM_BOOTSTRAP_OUTPUT` 指定新的仅运维可读文件，接收生成的管理员密钥。OAM 先提交身份，再以严格的文件权限写入一次密钥。普通日志中不会记录该密钥。仅一个初始化进程获胜，生成密钥交付中断后需要显式恢复。空密钥或同时配置给定密钥和交付路径均失败。应用连接的角色要求见[运行期行级安全](authentication.md#运行期行级安全)。启用 [Inspector 网页登录](authentication.md#单独设置-inspector-登录密钥)时，还需向每个 API 副本提供根密钥和网页访问密钥。管理员通过 `POST /v1/users` 创建用户，一次性收到首个用户密钥，再使用该密钥访问个人数据。`api_key` 模式下，管理员凭据本身不能访问个人路由。

**从请求头身份认证升级。** 服务会拒绝 `auth.mode: dev`、`auth.mode: trusted` 和 `auth.dev_inspector_collections`。切换前备份数据库并核对每个集合的归属。对于已有密钥的租户，可以在 `api_key` 下使用个人密钥，或在 `standalone` 下由应用保管根密钥并核验每位用户的访问权限。确认目标集合后再移除身份请求头和旧插件租户设置。检查[生效模式](api.md#2-管理)，并打开每个租户的一份已知文档。

如果 DSH 或 OpenClaw 配置过租户，升级插件或服务端前先暂停新对话。保持旧插件和旧服务运行，直到 OAM 接收队列中所有待发送的对话轮次，并在原集合中核对。新插件无法续传按租户区分的旧队列。确认目标集合后，移除 `tenantId` 或 `OAM_DSH_TENANT_ID`，再启动新插件。

对于此前无密钥的数据库，管理员可以在升级前执行 `SELECT oam_is_unkeyed();`。结果为真时，可通过独立部署访问默认租户。如果库中已有用户，却没有凭据和自动初始化标记，启动时会拒绝匿名访问。此时添加根密钥可能创建新租户。请先在副本上显式迁移相应集合，确认归属后再切换。切勿仅因用户 ID 相同就合并用户。

成功的凭据验证可按完整密钥摘要缓存固定的 30 秒，命中不会延长时间。无效密钥不缓存。撤销先提交，阻止旧查询重新填充缓存，并报告跨进程生效的最晚时间。

在 `committed` 交付中断后，重新运行 `oam migrate` 记录 `recovery_required`，再用新的恢复交付路径显式运行 `oam recover-bootstrap`。恢复先提交旧密钥撤销及替代密钥，再交付；再次中断仍需要显式恢复，不会静默创建另一位管理员。

迁移 0040 需要能绕过强制行级安全的迁移凭据。它读取所有归属者的存储词法字段，并在一个事务内回填 BM25 投影。回填期间阻塞 `search_units` 写入，应在升级副本启动前安排写维护窗口。输入来自现有内容、事实和向量，模型调用为零。可设 `search.lexical_ranker: fts`，在已迁移的数据库上使用覆盖密度排序。[词法排序配置](../../configs/README_CN.md#3-图检索的融合权重)

迁移 0057 将每个活跃文档的原标识复制为初始显示标题。执行迁移的角色须能在强制行级安全策略下读取所有来源记录。如果策略会过滤回填的数据，迁移事务将回滚。

如果目标版本需要执行[迁移 0061](../../migrations/0061_japanese_korean_lexical.sql) 或 [0062](../../migrations/0062_chinese_lexical.sql)，请为 `search_units` 和 `entity_names` 安排写入维护窗口。先让旧版本完成已接收的任务并停止写入进程。使用在强制行级安全下能读取所有归属者数据的角色，运行新版本的 `oam migrate`。迁移成功后再启动新版 API 和工作进程。

[迁移程序](../../src/oam/db/migrations.py)刷新检索单元正文和实体名称的词法索引。迁移 0061 处理假名和韩文。迁移 0062 处理经 NFKC 规范化后含有汉字的文本，包括汉字和假名混排的日文。PostgreSQL 在同一事务中更新受影响的 BM25 倒排项。迁移无需重新提取或调用嵌入模型。检索单元没有单独保存标题、小标题和图表说明的原文，因此这些字段保留原有词项和权重。如需在这些字段中使用新的匹配规则，请重新处理相应资源。请为倒排索引预留额外空间，并考虑常见字符对带来的查询耗时。

## 4. 限制与失败责任

画像调用在 `profile.attempt_timeout_seconds` 下有独立 180 秒超时，工作进程仅为该调用延长画像认领租约；刷新在生成前返回持久回执。每项资源最多接受 100 MiB 原始字节，以及 100 页 PDF 或 20 张原图；当前公开图片路由一次仅接受一张。`resource.max_input_pixels_per_image` 在完整解码前拒绝超过 100 百万像素的原图。`resource.max_pixels_per_image` 将视觉副本及 PDF 渲染图缩到每张最多 40 百万像素，保留原图。`resource.max_total_pixels` 对原图或渲染 PDF 页施加 250 百万像素总硬上限，可容纳普通渲染比例下 100 页 Legal 尺寸页面，但不保证任意 100 页文档均能放入。报告及会话集合条数设置仍属保留配置，未执行；部署允许 10 个同时 API 请求。HTTPS 证据 URL 也有 100 MiB 内容上限，以及 `resource.url_fetch_timeout_seconds` 管理的 30 秒总抓取期限，DNS、连接及正文传输共用。PDF 本地解析和渲染具有 `resource.pdf_child_timeout_seconds` 管理的独立 30 秒子进程期限，结果传输另有界限。模型发出前仍执行各项硬限制。

权威容量默认值如下。

| 设置 | 默认值 | 范围 |
| --- | ---: | --- |
| `api.max_concurrent_requests` | 10 | 跨副本共享的已接收业务 HTTP 请求 |
| `api.max_concurrent_writes` | 6 | 共享变更请求；其余四个总槽位留给读取 |
| `worker.max_tasks` | 10 | 每个执行器的任务 |
| `database.indexing_concurrency` | 4 | 跨副本共享索引事务；模型 I/O 不占数据库槽位 |
| `user.concurrency` | 2 | 所有执行器中每个租户和用户的有效认领 |
| `queue.max_pending_per_user` | 1,000 | 未完成的根接收请求，含延迟的必需子任务 |
| `provider.llm_concurrency` | 32 | 共享文本和视觉生成调用 |
| `provider.embedding_concurrency` | 8 | 共享向量调用 |
| `provider.embedding_search_reserved` | 0 | 可选的向量预留容量，不供后台使用；检索可以使用任意空闲槽位 |
| `provider.rerank_concurrency` | 4 | 每个前台模型客户端的本地重排调用 |

HTTP 接收限制覆盖 `/v1/` 路由，存活、就绪和静态资源不占业务槽位。POST 搜索按读取处理。超载时在读取请求体或接收来源前返回可重试 `429` 及 `Retry-After`。每个已接收 HTTP 请求为接收槽位持有独立 PostgreSQL 会话；规划连接时，除内容连接池外，还须计入整个部署最多十个此类会话及短模型接收事务。运行 DSN 必须直连或使用会话池，事务池无法维持会话级 advisory lock 的归属。

如果从连接池获取的 PostgreSQL 内容连接已断开，导致 `BEGIN` 失败，[工作进程](../../src/oam/db/pools.py)会关闭该连接并检查连接池。若获取连接的时限尚未用完，工作进程会再尝试一次启动事务。此恢复过程不会重复执行业务语句，也不会重试提交。

首个 API 或工作进程启动时将共享容量固定到 PostgreSQL，其他副本的共享限制冲突时启动失败。运维 YAML 对生成、向量、工作任务及索引事务分别限流，旧 `worker.max_model_calls`、`database.worker_pool_max`、`provider.global_concurrency` 必须移除。升级到迁移 0024 或修改共享限制时，先停止 API 和工作进程、处理结果不明的许可，运行 `oam migrate`，再运行 `oam model-permits --config <operator.yaml> configure`，最后以一致配置重启全部副本。配置器拒绝活跃模型许可、HTTP 接收及索引事务槽位。数值默认值是初始容量，不代表吞吐量或延迟保证。

接收先检查幂等性，再检查根请求数。运行任务、自动重试及洞察窗口中每个尚未结束的来源继续占据根槽位；显式重试需要新槽位。到达接收上限后，精确回执复用及未变化画像刷新仍可执行。来源删除清理豁免，避免队列满时无法删除来源。URL 路径在抓取前进行轻量队列预检，接收字节时重复权威检查。

后台模型请求在 `model.attempt_timeout_seconds` 下默认超时 600 秒，包含等待容量。索引延长带栅栏的租约，以覆盖超时及续租余量。被捕获的传输错误，包括读写超时和断开连接、HTTP 429 及服务端错误，在 `retry.max_attempts` 内重试未完成工作，默认共四次工作尝试，不额外增加模型客户端循环。兼容的完成检查点会复用，失败调用用量未知时保持部分已知，不按零计数。捕获到传输失败时释放本地模型容量，但服务商仍可能完成并收费，因此该限制约束本地运行中调用，不是不可见的远端计算。

来源任务的最后一次租约过期后，队列会将操作标记为部分失败。`SourceLeaseExhausted` 表示来源索引未完成，`SemanticLeaseExhausted` 表示语义链接未完成。就绪标记、检查点和已记录的服务商调用结果都会保留。`SourceLeaseExhausted` 回执中的生成和向量用量标为部分已知，因为租约过期前，工作进程可能已写入更多检查点。显式重试前需要核实仍未确认的服务商调用结果。

升级到包含[迁移 0065](../../migrations/0065_interrupted_inference.sql) 的版本时，先排空并停止旧工作进程，包括内置工作线程的 API 进程。运行 `oam migrate` 后再启动新副本。两种部署方式都会在轮询队列时恢复中断的推理，替换进程可使用任意 ID。恢复需要等待当前租约到期。按随包默认值，索引在调用前续租后，租约可持续 620 秒。

来源索引、洞察生成或画像刷新期间工作进程退出时，操作仍有效且有剩余尝试次数即可用新栅栏值恢复，并复用兼容的检查点。服务商仍可能对中断的请求收费。用量保持部分统计，已预留的 token 继续计入预算，重复调用需要新的额度。预算不足可能导致操作部分失败。耗尽尝试次数后不会自动追加次数。画像刷新或来源独立整合在最后一次尝试中断后报告 `InferenceLeaseExhausted`。已终止操作的未知结果、单次 PDF 页面转换和升级前的未知尝试仍需按原流程对账。

每次新尝试独立持有后台模型许可。工作进程通过 `X-Request-ID` 发送许可 ID。许可已过期且该尝试已失去有效认领时，轮询流程会记录 `forced_release` 并释放本地容量。确认远端调用已结束前，服务商实际并发仍无法核实。可用 `oam model-permits list` 查看未结清的许可，包括未绑定的旧许可和前台调用。应依据证据对账。释放许可不会结算尝试。

工作进程在后续依赖任务前保留兼容检查点和用量。关闭时停止认领和新模型调用，最多等待 `lease.shutdown_seconds`；同步任务仍未完成时报告未完全结束。客户端继续由任务持有直至最终完成，限时等待不会强行终止 Python 线程。工作租约、栅栏和未知结果记账仍是恢复依据。

API 在返回操作回执前提交资源修订或来源全版本排除。删除取消未完成索引认领，并排队独立 `cleanup_source` 工作单元；工作进程移除活跃存储中受影响的派生内容、原始字节及保留的导出部分，再完成清理操作。清理失败持续显示待处理或部分失败，绝不恢复资格。新的召回、检查、轨迹和导出读取会重新检查当前策略；运行中读取跨越来源变更时返回具名的不可用或已隐藏结果。备份到期和恢复验证属于后续发布运维验收，因此清理成功只描述当前 PostgreSQL 活跃存储。

## 5. 当前实现状态

已实现的核心包括合格会话及文档索引、有支持的 L1/L2 发布、fast/normal/deep 带引用召回、默认及具名持久化画像、显式刷新及继承的自动刷新（默认在索引稳定后增量刷新，最短间隔 24 小时）、临时自定义画像、带类型的记忆和来源生命周期、诊断记录、可移植导出及 Memory Inspector。从 v0.1.0 升级时，启动新版 API 和工作进程前应用包括 0038、0039 在内的全部待处理迁移。[评测证据](benchmarks.md)记录 LongMemEval S 和 BEAM-10M 所评估的版本。本版变更与升级步骤见 [v0.4.0 发布记录（英文）](../releases/0.4.0.md)，早期服务商检查见 [v0.0.1 候选证据（英文）](../release-evidence.md)。物理多机故障、数据库高可用、备份恢复，以及达到采用规模时的用户列表查询成本，均是独立且尚未验证的边界。
