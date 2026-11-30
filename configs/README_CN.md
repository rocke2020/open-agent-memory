# OAM 配置

[中文文档](../docs/zh/README.md) · [English](README.md)

## 概述

[oam.yaml](oam.yaml) 是公开行为配置的权威来源。本文说明图扩展、因果索引和召回权重之间的关系。模型绑定、环境变量和服务启动方式见[运维文档](../docs/zh/operations.md)。

下列设置适用于 v0.2.1。已有运维 YAML 的升级步骤见[升级运维 YAML](../docs/zh/operations.md#升级运维-yaml)。

## 1. 图扩展模式

检索**通道（arm）**负责生成一个排好序的候选列表。直接向量检索通过语义相似度查找证据；图检索通道则从已匹配的事实出发，通过已存储的实体、语义链接或因果链接扩展到相关事实。

**语义图扩展与直接向量检索是两个不同的步骤。** 直接向量检索比较完整查询的向量与已索引证据的向量。语义链接扩展则从直接向量检索已经找到的事实出发，沿着已存储的链接查找相似事实：

| 路径 | 比较对象 | 候选发现方式 |
|---|---|---|
| 直接向量检索 | 查询与已索引证据 | `查询 → 匹配证据` |
| 语义链接扩展 | 已召回的种子事实与其他事实 | `查询 → 种子事实 → 已存储的语义邻居` |

`fast`、`normal` 和 `deep` 始终启用基础的直接向量语义检索，不受图扩展设置影响。语义链接扩展是可选的额外检索步骤：它可以找回有用的间接证据，但与种子事实相似的事实不一定回答原始问题，也可能引入相邻话题的噪声。

`search.fast.entity_semantic_graph`、`search.normal.entity_semantic_graph` 和 `search.deep.entity_semantic_graph` 分别为三种召回模式选择实体图扩展和语义图扩展：

| `entity_semantic_graph` 值 | 实体及别名扩展 | 已存储的语义链接扩展 |
|---|---|---|
| `"off"` | 关闭 | 关闭 |
| `light` | 启用 | 关闭 |
| `full` | 启用 | 启用 |

实体图扩展查找与已召回事实共享同一已存储实体 ID 的其他事实，包括有来源支持的该实体别名。在运维覆盖配置中，将原先每种模式下的 `graph` 键改为 `entity_semantic_graph`；旧键会被拒绝。此次重命名不需要重新索引。

实体图扩展和语义图扩展可按需配置，不必始终同时启用。在 YAML 中必须给 `"off"` 加引号。设置 `entity_semantic_graph: "off"` 后，仍保留直接向量检索、词法检索及其配置的实体名加权，以及适用时间窗口时的时间检索。

仅适用于 fast 的请求字段 `fast_graph` 可以覆盖配置选择：`true` 选择 `light`，`false` 选择 `"off"`，省略或设为 null 则继承 YAML 值。它不覆盖因果遍历。参见[召回 API](../docs/zh/api.md#召回)。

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

召回沿出向因果路径最多遍历两跳。`search.relation_hops` 仅支持 `2`。共用的 `search.causal_graph` 开关也控制时间检索中使用的因果边。关闭它仍会保留普通时间链接和日期处理。

这些开关相互独立。`entity_semantic_graph: "off"` 配合 `causal_graph: true` 可以只启用因果图扩展。启用因果索引不会自动启用因果召回，启用因果召回也不会创建缺失的链接。即使因果索引当前关闭，召回仍可使用先前已存储的因果链接。仅修改召回开关不需要重新索引；修改索引开关会改变提取配方，且不会为旧事实补建链接。

关闭因果索引时，提取仍保留有来源支持的事实、实体、时间标注、文本中的明确原因和状态更新，但会丢弃结构化的 `caused_by` 值。

## 3. 图检索的融合权重

`search.normal_arm_weights.graph` 控制 Normal 和 Deep 在排名融合时为合并后的图检索通道赋予的权重。已启用的实体、语义和因果邻居共同贡献给这个通道，不会分别获得三个融合票。该权重不负责启用任何扩展路径。

每个已执行的通道为候选贡献 `weight / (search.rrf_k + rank)`，其中排名从 1 开始。当前 Normal 和 Deep 模式中，词法、直接向量和时间通道的权重为 `1.0`，图检索通道为 `0.1`。在排名相同时，图检索的贡献是直接向量或词法检索的十分之一。被多个通道找到的候选会累加各通道的贡献。可选的 Normal 和 Deep 模式重排在融合之后执行。

Fast 召回为各通道使用相同权重，即使启用了图扩展也是如此。Fast 始终跳过模型重排。图权重 `0.1` 既不是相似度阈值，也不表示图结果占 10% 的配额。

`search.lexical_ranker` 对三种召回模式默认使用 `bm25`，以用户范围内的 BM25 得分加上两倍的词项邻近度得分（cover density）对普通全文匹配排序。设置为 `fts` 时仅使用词项邻近度。两种设置都通过 `search.fts_rank_weights` 配置正文、图注、标题层级和文档标题的权重，并沿用相同的排序模式和候选上限。PostgreSQL 在两种设置下都会维护 BM25 索引数据。[索引与检索](../docs/zh/indexing-retrieval.md#6-候选检索与排序)

`search.lexical_ranking` 对三种召回模式均默认为 `whole_query`，将命中任一所选查询词项的候选统一排序。设为 `per_term` 时，每个词项分别排序后再融合。三种模式也默认启用相邻用户上下文，每段可选相邻原文最多保留 1,000 个字符。这三个字段共用于 `search` 下。单次请求的 `overrides` 对象也可以覆盖这三个字段。

```yaml
search:
  lexical_ranking: whole_query
  adjacent_user_context: true
  adjacent_user_context_max_chars: 1000
```

## 4. 为什么已测试的配置关闭语义图扩展和因果扩展

LME-500 的 8k Fast FTS+BM25 和 18k Normal FTS 评测均关闭图扩展。11 月 19 日的 BEAM-10M 评测保留实体及别名扩展。三组评测均关闭语义链接扩展和因果扩展。[11 月 19 日 BEAM-10M 评测配置](../docs/zh/benchmarks.md#november-19-beam-10m)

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

Fast、Normal 和 Deep 使用下表中的数值预设。请求省略 `recall_level` 时，运维配置的 `search.default_recall_level` 选择 `fast`、`normal` 或 `deep`，默认是 `fast`。请求显式指定的 `recall_level` 优先。上下文上限统计完整渲染后的证据。完整证据组超出剩余预算时会被跳过，后续较小的组仍可进入上下文。

| 模式 | 上下文 tokens | 通道候选 | 融合候选 | 时间节点 | 来源种子 | 每个结果池上限 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Fast | 8,000 | 64 | 128 | 64 | 36 | 88 |
| Normal | 16,000 | 64 | 128 | 200 | 36 | 128 |
| Deep | 24,000 | 64 | 154 | 300 | 36 | 154 |

单次直接召回的默认截止时间为 Fast 3 秒、Normal 和 Deep 5 秒。批量和规划召回将所选模式的一份上下文预算分给各个子查询。运维 YAML 中通过校验的预设数值优先于默认值。仅修改召回预设不会改变索引代次。[运维配置](../docs/zh/operations.md#1-配置)

11 月 19 日的 BEAM-10M 评测使用原 Normal 24k 配置和 FTS 排序。11 月 27 日的评测使用 12,000 tokens 上限，并在评测程序中加入实验性的原文恢复步骤。每项成绩对应各自的评测配置。[BEAM-10M 评测配置](../docs/zh/benchmarks.md#3-beam-10m)

Normal 和 Deep 默认启用实体扩展。Fast 使用直接检索路径。

| 模式 | `entity_semantic_graph` | `causal_graph` | 已启用的图扩展 |
|---|---|---|---|
| `fast` | `"off"` | `false` | 无，除非请求覆盖配置。 |
| `normal` | `light` | `false` | 仅实体及别名扩展。 |
| `deep` | `light` | `false` | 仅实体及别名扩展。 |

默认配置在 `search` 下定义共用召回策略，并为每种模式分别指定实体图选项。[默认配置](oam.yaml)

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

Normal 和 Deep 召回启用实体及别名扩展，图融合权重为 `0.1`。语义链接扩展、因果遍历和因果提取均关闭。三种模式都始终启用基础的直接向量语义检索。要关闭某种模式的全部图扩展，将该模式的 `entity_semantic_graph` 设为 `"off"`，并将三种模式共用的 `search.causal_graph` 设为 `false`。

召回诊断将选定的 `entity_semantic_graph` 值记录为 `graph`，并同时报告 `causal_graph` 和 `executed_arms`；检查这些字段可以区分已配置的路径与实际执行的通道。实现入口：[召回服务](../src/oam/retrieval/service.py)、[图检索仓储](../src/oam/retrieval/repository.py)、[语义链接构建](../src/oam/indexing/links.py)、[提取](../src/oam/indexing/extraction.py)和[配置模型](../src/oam/config.py)。

### 5.1. 部分匹配筛选

Fast、Normal 和 Deep 共用 `search.partial_match_gate`。默认值 `user_fact_exchange` 在组装上下文前筛除相关性证据较弱的对话候选。`"off"` 会关闭该筛选。三种召回模式均支持这两个值。可通过 `overrides.partial_match_gate` 为单次请求选择值。[默认配置](oam.yaml)

假设查询是“我付过研讨会的费用吗？”。一条排名靠后的助手回复讲的是如何报名，也可能因为包含“研讨会”而被召回。如果这条回复仅属于部分词项匹配，并且向量检索没有找到引用同一对话版本中紧邻其前的那条用户消息的事实，筛选就可以将它排除，为付款证据留出空间。筛除一条派生事实，还可能省下该事实所需来源原文占用的空间。

间接匹配的助手原文可通过同一轮问答的证据取得准入资格，条件是限定范围内的向量检索结果同时包含一条由用户消息支持的事实，以及该事实所引用的确切用户原文。直接向量命中、严格词项匹配、通过词项检索直接命中的用户原文，以及词项候选中排名第一且符合条件的对话原文，都可以独立通过筛选。上下文预算和必需支持仍按原有规则处理。[局部证据逻辑](../src/oam/retrieval/local_context.py) · [召回选择](../src/oam/retrieval/service.py)

此前对同一组 13 道题进行 Fast 对照测试时，开启筛选后，渲染后的上下文 token 数减少了 34.1%，保留的跟踪证据段落从 9/16 增至 12/16。平均检索延迟接近，开启时约为 410 毫秒，关闭时约为 412 毫秒。单次请求可查看 `diagnostics.local_context.gate_status` 和 `diagnostics.local_context.filtered_roots`，确认筛选是否执行以及移除了多少候选。

## 6. 来源正文与重排

Fast、Normal 和 Deep 共用 `search.fact_source_bodies`。可通过 `overrides.fact_source_bodies` 为单次请求选择策略。默认值 `required` 在启用 chunks 时保留每个已选事实的完整来源正文。`ranked` 验证相同的完整持久化来源，保留完整事实、真实引用和来源信息，但完整正文必须在恢复和局部证据筛选后，作为独立且合格的原文候选参与竞争。引用所属来源的扩展、仅来源细节和附属可选邻居不会单独插入正文。完整 Insight 组保留其必需支持。`include.chunks: false` 时，三种模式均省略完整原文。去重依据完整且已验证的支持证据。

实验值 `assistant_deduplicated` 先完成普通 required 策略的准入、生命周期检查和 token 修剪，再仅移除由助手来源支持、未截断且冗余的事实：其对应的精确完整原文必须已经选中，时间证据完全一致，且该事实不带检索路径。保留全部原文、用户／混合／未知来源事实及 Insight 必需成员。此策略保留准入和条目顺序，不补入其他候选。若精确 token 数反而增加，则回退到完整 required 表示。被移除事实的 ID 记录于 `diagnostics.context_budget.assistant_deduplicated_fact_ids`；此实验策略没有通用准确率保证。

实验值 `ranked_deduplicated` 使用相同的 ranked 准入，仅当精确来源定位与唯一引用均有效、全部时间证据一致且事实不带检索路径时，用已选中的完整原文替换普通事实。节选和截断原文不能替代事实。原文保留其来源组的相关性位置及完整文本；未匹配事实与 Insight 必需支持保持不变。去重仅释放渲染 token 空间，仍预留原有的 learned/original 池配额。`diagnostics.context_budget.source_deduplicated_fact_ids` 记录替换事实。此策略没有已测得的准确率保证。

Normal 和 Deep 可配置具有 `rerank` 能力的 `models.reranker`，在组装上下文前对融合后的候选文本评分。两者各自的 `rerank_candidates` 均默认为 48。上限设为 null 时，对融合后的有界候选列表全部评分。模型绑定设为 null 时按融合相关性排序。Fast 跳过模型重排。重排候选上限由 Normal 和 Deep 各自配置。

v0.2.1 之后的开发版本将 `search.resource_document_guidance` 默认设为 `false`。开启后，Normal 召回可在选定的纯文本 Resource 内补充相关段落，并在上下文预算内附加符合条件的相邻段落。该路径要求已配置重排模型、请求包含 chunks、请求无时间窗口，且候选均为符合条件的纯文本 Resource 段落。此检索选项可使用现有索引。

`resource.page_decision_enabled` 默认为 `true`，控制决策模型对 Resource 页面排序及 PDF 适用性评分。`resource.page_reranker_enabled` 默认为 `false`，控制是否使用 `models.reranker` 对 Resource 页面排序。`resource.page_reranker_mode` 默认为 `text`，明确选择 `text` 或 `text_image` 输入。`text_image` 要求 `models.reranker.protocol: dashscope_rerank`，并在主排序和辅助排序中随页面文本发送选定的 PDF 渲染页图像。两个排序开关都启用时，决策模型提供主顺序，配置的重排器作为可选辅助步骤。`resource.pdf_visual_rerank_gate` 默认为 `false`；两阶段都启用时，可先将 PDF 图像排序与决策模型顺序比较，再延迟 PDF 辅助请求。

### Resource 排序流水线选项

流水线对比中的五个选项属于实验方案，并非五种运行时模式。当前开发实现中，Normal 召回请求 `include.chunks: true` 或 `include.ranked_pages: true`，且启用了 Resource 页面向量后，可通过以下配置选择已接入的路径：

| 设计选项 | 运行时配置 | 当前行为 |
|---|---|---|
| 1. 决策模型 + VL 向量 | 设置 `page_decision_enabled: true`，`page_reranker_enabled: false` | Jev 为合格 Resource 页面打分。PDF 本地文本单元排序可调整尾部顺序。 |
| 2. 决策模型 + VL 向量 + VL 重排 | 两个开关都设为 `true` 并配置 `models.reranker`；DashScope 图像输入需设 `page_reranker_mode: text_image` | Jev 为页面排序，配置的重排器作为可选辅助步骤。使用 `text_image` 时，DashScope 原生绑定会收到选定 PDF 页面图像。 |
| 3. 仅 VL 向量 | 两个开关都设为 `false` | Resource 页面候选使用本地融合顺序，不调用托管页面打分模型。 |
| 4. VL 向量 + VL 重排器作为主排序器 | 设置 `page_decision_enabled: false`、`page_reranker_enabled: true` 并配置 `models.reranker`；DashScope 图像输入需设 `page_reranker_mode: text_image` | 配置的重排器为 Resource 页面候选排序。`text` 只处理提取的页面文本；`text_image` 通过 DashScope 原生协议同时发送页面文本和选定 PDF 渲染页图像。关闭决策开关后，决策模型也不会执行 PDF 适用性评分。 |
| 5. VL 向量 + listwise VLM 排序器 | 这些开关不支持 | Resource 页面列表的 listwise VLM 排序尚未接入配置。 |

选项 1–4 要求 `resource.index_page_embeddings: true`，以及按照该方案建立的 Resource 索引代次。已有的页面索引代次可在调整这些查询时排序开关后继续复用。Markdown 页面投影支持纯文本向量绑定；PDF 页面投影要求向量绑定支持 `image_embeddings`。仅修改运行时 YAML 不会为已有索引补建页面向量。启用 Jev 页面打分需同时设置 `models.decision.enabled: true` 和 `page_decision_enabled: true`。规范决策绑定使用 `DECISION_MODEL`、`DECISION_BASE_URL` 和 `DECISION_API_KEY`。重排阶段使用现有 `models.reranker` 绑定，支持任意已支持的 `rerank` 协议。以下片段展示选项 4 的相关字段，其余必需配置沿用规范配置：

```yaml
resource:
  index_page_embeddings: true
  page_decision_enabled: false
  page_reranker_enabled: true
  page_reranker_mode: text_image
  pdf_visual_rerank_gate: false
models:
  reranker:
    protocol: dashscope_rerank
    model_env: RESOURCE_RERANKER_MODEL
    endpoint_env: RESOURCE_RERANKER_BASE_URL
    api_key_env: RESOURCE_RERANKER_API_KEY
    capabilities: [rerank]
```

选项 1 需启用 `models.decision.enabled` 和 `page_decision_enabled: true`。选项 2 再将 `page_reranker_enabled` 设为 `true`。使用 `page_reranker_mode: text` 仅发送文本；使用 `text_image` 时，必须选择 `protocol: dashscope_rerank`，主排序及辅助排序会将选定 PDF 渲染页图像与页面文本一并发送。`page_reranker_enabled` 为 `false` 时，Resource 页面搜索跳过该模型；`models.reranker` 仍可用于页面搜索之外的普通 Normal 召回和 Deep 候选重排。选项 5 需要单独实现 listwise VLM 排序路径。

```yaml
models:
  reranker:
    protocol: dashscope_rerank
    model_env: RERANKER_MODEL
    endpoint_env: RERANKER_BASE_URL
    api_key_env: RERANKER_API_KEY
    capabilities: [rerank]
```

这些环境变量名称仅为示例。请在运维密钥或环境配置中定义相应变量，并填写该绑定要求的准确供应商模型标识和端点。

独立配置 `resource.plain_text_embedding_opening` 默认为 `false`，控制新建索引是否将原文开头的前 40 个词与各纯文本段落一起送入向量模型。运行配置改变后，已有索引继续使用创建时的方案。升级 API 和处理该索引的全部 worker 后，可在新建索引上开启此配置。返回的段落及引用仍使用原始证据。

## 7. 时间遍历预算与请求覆盖

Fast、Normal 和 Deep 是可自定义的配置预设。`search.fast.temporal_nodes`、`search.normal.temporal_nodes` 和 `search.deep.temporal_nodes` 分别默认为 64、200 和 300。该正整数预算统计时间遍历的种子节点和后续访问节点；直接时间匹配与最终结果池分别控制。`max_results` 不会限制此遍历预算。

要让 fast 使用与 normal 默认值相同的遍历预算，可使用以下配置覆盖：

```yaml
search:
  fast:
    temporal_nodes: 200
```

单次召回可传入 `"recall_level": "fast", "overrides": {"temporal_nodes": 200}`。同一对象也可覆盖所选预设的其他字段及 `causal_graph`、`fact_source_bodies` 等共用设置。未指定字段继承配置。合并后的值复用现有校验，包括候选上限关系；支持 null 的字段可显式清空。未知字段或无效组合会在检索 I/O 前被拒绝。在 Fast 中，旧的非 null `fast_graph` 选项优先于 `overrides.entity_semantic_graph`。直接、批量和规划召回均保留覆盖值。响应的 `diagnostics.search_config` 记录生效预设和共享召回设置。

每种预设独立拥有时间遍历预算和结果限制。修改这些召回限制后，既有索引内容继续可用。

## 8. 个人证据候选

在 `search.fast`、`search.normal` 或 `search.deep` 中，将 `personal_evidence_candidates` 设为正数，可检索当前有效 L1 偏好或经历所引用的用户原始段落。默认值是 0，候选数受 `channel_candidates` 上限约束。启用 `include.chunks` 且存在查询向量时才执行额外通道。返回段落与其他证据在所选模式的普通上下文预算下竞争。

单次请求可使用 `"include": {"chunks": true}, "overrides": {"personal_evidence_candidates": 16}`。当新段落进入融合时，召回跟踪会显示 `personal_evidence` 通道。该选项复用既有查询向量、存储支持和搜索索引。[API 参考](../docs/zh/api.md#3-保存与召回)
