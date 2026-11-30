# OAM 配置

## 概述

[oam.yaml](oam.yaml) 是简短的运维起始配置，只填写需要覆盖的值。[defaults.yaml](defaults.yaml) 是随产品打包的完整 YAML 默认基线。本文先列常见任务和全部配置字段，再保留第 1–8 节的检索解释与已发表测试证据。[中文文档](../docs/zh/README.md) · [English](README.md)

## 常见任务与加载规则

| 任务 | 配置位置 |
| --- | --- |
| 切换生成协议、模型或推理控制 | [生成协议与推理](#生成协议与推理语义) · `models.vlm` · `models.reasoning_effort`。模型标识、端点和密钥放入对应环境变量。 |
| 调整默认模式、证据长度或重排 | `search.default_recall_level`、`search.fast/normal/deep`、`models.reranker`。Fast 始终跳过模型重排。 |
| 控制 L1/L2 预算和分组 | `chunk.ingestion`、`extraction`、`index`。输入、分组估算和 completion 上限各有职责。 |
| 调整 Profile 或 Resource | `profile`、`resource`。它们的 completion 预算独立于 L1/L2。 |
| 调整吞吐与数据库连接 | `provider`、`worker`、`database`、`api`。区分单进程与跨副本上限。 |
| 查找任一键、默认值与约束 | [完整字段参考](#完整字段参考)。后续 [图扩展模式](#1-图扩展模式)至[个人证据候选](#8-个人证据候选)解释检索行为。 |

加载顺序为打包的完整默认基线 → 自动发现的默认运维文件 → 单独指定的运维 YAML（若路径不同）递归覆盖 → schema 校验。默认运维文件依次从当前工作目录、源码检出目录、安装包发现。使用 `--config` 或 `OAM_CONFIG` 指向另一文件时仍继承默认运维文件的站点设置。嵌套对象逐键合并，列表与标量替换。显式 null 也会替换默认值，只有可空字段接受它。未知键会报错。`deploy/oam.yaml` 是稀疏部署覆盖文件，不是另一份默认基线。不要通过修改打包默认文件维护部署差异。

使用 `OAM_CONFIG` 选择覆盖文件，或以命令的 `--config` 显式指定。显式 CLI 选择优先。未显式选择时使用仓库/安装包默认运维配置。CLI 加载当前目录 `.env`，但不覆盖已继承的进程环境变量。行为选项由 YAML 管理。环境变量承载密钥、DSN、端点及经 `model_env` 引用的模型标识，不能任意覆盖 YAML 行为字段。路径与完整命令见[运维文档](../docs/zh/operations.md#1-配置)。

```bash
OAM_CONFIG=/etc/oam/operator.yaml oam api
oam api --config /etc/oam/operator.yaml
```

配置在进程启动时读取，修改后应重启受影响的 API 和 worker，没有自动热加载。仅修改召回排序、预算和模式可复用已有索引。切段、提取、页面向量或向量输入方案改变不自动回填旧内容，应在需要时显式建立新代次。向量维度、模型或 tokenizer 的更改需同时确认既有向量兼容性、数据库 schema 和输入预算。单纯重启不会重算已存向量。不要为启用 L2 重复提取已经完成的 L1。

## 完整字段参考

表中默认值是完整基线合并 schema 默认后的有效值，不是最短运维文件的内容。`整数 > 0`、`数值 > 0` 分别表示正整数、正数。`null` 与省略不同。标记“基线未设”表示可选对象尚未启用，其子键仅在启用对象时适用。`*_bytes` 以字节计，注释中的 KB/MB 按 1024 计算。秒、小时、天分别按字段后缀读取。完整约束以[配置 schema](../src/oam/config.py)为准。


### contract_version

| 字段 | 类型与允许值 | 有效默认值 | 作用及依赖 |
| --- | --- | --- | --- |
| `contract_version` | `0.0.1` | `"0.0.1"` | 公开 API 合约版本，固定字符串 0.0.1。 |

### tokenizer

| 字段 | 类型与允许值 | 有效默认值 | 作用及依赖 |
| --- | --- | --- | --- |
| `tokenizer.type` | `oam-unicode-quarter-v1`、`o200k_base`、`cl100k_base`、`tokenizer_json` | `"o200k_base"` | 本地计数器：oam-unicode-quarter-v1、o200k_base、cl100k_base 或 tokenizer_json。 |
| `tokenizer.file_env` | 字符串或 null | `null` | tokenizer.json 路径所在环境变量名。仅 tokenizer_json 必填，其余类型不得设置。 |
| `tokenizer.add_special_tokens` | 布尔值 | `false` | 是否加入特殊 token。仅 tokenizer_json 可为 true。 |

### resource

| 字段 | 类型与允许值 | 有效默认值 | 作用及依赖 |
| --- | --- | --- | --- |
| `resource.generate_abstract` | 布尔值 | `true` | 为 Resource 生成摘要元数据。关闭后不要求 abstract 角色。 |
| `resource.plain_text_embedding_opening` | 布尔值 | `false` | 为新代次纯文本段落向量加入原文开头前 40 个词。原始引用不变。 |
| `resource.index_page_embeddings` | 布尔值 | `false` | 为新 Resource 代次建立页面向量。PDF 需要 image_embeddings 能力。 |
| `resource.pdf_layout_embeddings` | 布尔值 | `false` | 为 PDF 提取版面信息用于页面向量。已有代次不会自动补建。 |
| `resource.page_decision_enabled` | 布尔值 | `true` | Normal 页面排序及 PDF 适用性评分使用可用的 decision 绑定。 |
| `resource.page_reranker_enabled` | 布尔值 | `false` | 使用可用的 reranker 对 Resource 页面排序。不影响普通候选重排的绑定。 |
| `resource.page_reranker_mode` | `text`、`text_image` | `"text"` | 页面重排输入。text_image 必须配合 dashscope_rerank，发送选定 PDF 页图像。 |
| `resource.pdf_visual_rerank_gate` | 布尔值 | `false` | 决策及辅助重排同时启用时，先检查图像排序一致性再延迟 PDF 辅助请求。 |
| `resource.max_output_tokens` | 整数、> 0 | `4096` | Resource 摘要和视觉调用的 completion 预算，独立于事实提取。 |
| `resource.max_bytes` | 整数、> 0 | `104857600` | 每个 Resource 原始字节总量上限，多图合计。 |
| `resource.url_fetch_timeout_seconds` | 整数、> 0 | `30` | URL 获取的总超时秒数，包含 DNS、连接和响应体。 |
| `resource.pdf_child_timeout_seconds` | 整数、> 0 | `30` | PDF 隔离子进程超时秒数，超时终止处理。 |
| `resource.max_pdf_pages` | 整数、> 0 | `100` | 单个 PDF 的物理页数上限，包含原生文本页。 |
| `resource.max_images` | 整数、> 0 | `20` | Resource 原始图片数上限。公开图片上传当前仅接收一张。 |
| `resource.max_input_pixels_per_image` | 整数、> 0 | `100000000` | 原始图像像素上限。完整解码前拒绝超限图像。 |
| `resource.max_pixels_per_image` | 整数、> 0 | `40000000` | 视觉副本或 PDF 渲染单页像素上限，超限缩小。 |
| `resource.max_total_pixels` | 整数、> 0 | `250000000` | 每个 Resource 原图或 PDF 渲染图的合计像素上限，超限拒绝。 |

### api

| 字段 | 类型与允许值 | 有效默认值 | 作用及依赖 |
| --- | --- | --- | --- |
| `api.max_concurrent_requests` | 整数、> 0 | `10` | API 副本共享的请求准入上限，写请求也占请求槽。 |
| `api.max_concurrent_writes` | 整数、> 0 | `6` | 共享写准入上限。必须小于 max_concurrent_requests，为读取留容量。 |
| `api.max_request_bytes` | 整数、> 0 | `134217728` | HTTP 请求体字节上限，包含上传封装。 |

### chunk

| 字段 | 类型与允许值 | 有效默认值 | 作用及依赖 |
| --- | --- | --- | --- |
| `chunk.ingestion.target_estimated_tokens` | 整数、> 0 | `2048` | 单段软目标，完整句段可在硬上限内超过目标。不得大于 max_estimated_tokens。 |
| `chunk.ingestion.max_estimated_tokens` | 整数、> 0 | `4096` | 单段硬上限，使用本地 token 估算。不是提取分组大小。 |
| `chunk.ingestion.extractable_overlap_estimated_tokens` | 整数、≥ 0 | `0` | schema 接受非负整数，但当前切段实现拒绝非零值。来源段不重叠。 |
| `chunk.ingestion.previous_context_estimated_tokens` | 整数、> 0 | `128` | 前一段尾部的上下文预算。只能作上下文，不能支持新事实。 |

### extraction

| 字段 | 类型与允许值 | 有效默认值 | 作用及依赖 |
| --- | --- | --- | --- |
| `extraction.max_input_tokens` | 整数、> 0 | `8192` | L1 提取和 L2 合成/修复的完整请求输入上限，含系统指令和序列化数据。 |
| `extraction.group_max_estimated_output_tokens` | 整数、> 0 | `4096` | 分组规划输出估算上限，估算为来源 tokens 的 3 倍加每段 128。不同于 completion 上限。 |
| `extraction.max_output_tokens` | 整数、> 0 | `64000` | Chat/Messages completion 预算，含推理和可见 JSON。Responses 请求不发送此上限。 |
| `extraction.max_facts_per_group` | 整数、> 0 | `64` | 单次模型响应中所有段落合计的事实数上限。 |
| `extraction.group_max_passages` | 整数、> 0 | `64` | 同一来源可合并的相邻合格段落数上限。1 表示每段一次调用。 |
| `extraction.reference_max_facts` | 整数、≥ 0 | `10` | 提供的既有记忆事实数上限。0 禁用参考记忆。 |
| `extraction.reference_max_input_tokens` | 整数、> 0 | `2048` | 参考预览软目标，完整句/分句可超过它。完整请求仍受 max_input_tokens 限制。 |

### search

| 字段 | 类型与允许值 | 有效默认值 | 作用及依赖 |
| --- | --- | --- | --- |
| `search.default_recall_level` | `fast`、`normal`、`deep` | `"fast"` | 请求省略 recall_level 时使用的模式。显式请求优先。 |
| `search.max_query_tokens` | 整数、> 0 | `512` | 单条查询本地估算 token 上限。 |
| `search.max_queries` | 整数、> 0 | `4` | 批量召回或规划分解的查询条数上限。 |
| `search.query_concurrency` | 整数、> 0 | `2` | 单个批量请求内部并行搜索上限。 |
| `search.rrf_k` | 整数、> 0 | `60` | RRF 融合分母偏移。通道贡献为 weight / (rrf_k + rank)。 |
| `search.lexical_ranking` | `per_term`、`whole_query` | `"whole_query"` | whole_query 排统一候选列表。per_term 分词项排序再融合。 |
| `search.resource_document_guidance` | 布尔值 | `false` | 为 Normal 添加来源聚焦的纯文本 Resource 候选。需要重排、chunks、无时间窗口，详见第 6 节。 |
| `search.partial_match_gate` | `off`、`user_fact_exchange` | `"user_fact_exchange"` | user_fact_exchange 筛除较弱的对话部分匹配。off 关闭。详见第 5.1 节。 |
| `search.adjacent_user_context` | 布尔值 | `true` | 请求原文时加入合格的相邻用户段落。 |
| `search.adjacent_user_context_max_chars` | 整数、> 0 | `1000` | 每个相邻段落的字符上限，保留前段尾或后段头。严格正整数。 |
| `search.causal_graph` | 布尔值 | `false` | 所有模式的出向结果到原因遍历开关，也控制时间检索中的因果边。 |
| `search.fact_source_bodies` | `required`、`ranked`、`ranked_deduplicated`、`assistant_deduplicated` | `"required"` | 来源正文装配策略。required 为默认，实验去重策略和 ranked 的确切差别见第 6 节。 |
| `search.lexical_ranker` | `bm25`、`fts` | `"bm25"` | bm25 使用用户内 BM25 加邻近度。fts 仅使用邻近度。 |
| `search.fts_rank_weights` | 4 项数值数组 | `[0.1, 0.2, 0.4, 1.0]` | 四个有限数值，依次为 PostgreSQL D/C/B/A：正文、图注、标题层级、文档标题，各在 [0,1]。 |
| `search.query_entity_boost` | 数值、≥ 0, ≤ 1 | `0.5` | 查询中受支持实体名的最大词法加权比例。0 跳过名称查找。 |
| `search.normal_arm_weights.lexical` | 数值、> 0 | `1.0` | 词法通道的 Normal/Deep RRF 正权重。Fast 使用等权。 |
| `search.normal_arm_weights.dense` | 数值、> 0 | `1.0` | 直接向量通道的 Normal/Deep RRF 正权重。Fast 使用等权。 |
| `search.normal_arm_weights.graph` | 数值、> 0 | `0.1` | 合并后的实体/语义/因果图通道的 Normal/Deep RRF 正权重。Fast 使用等权。 |
| `search.normal_arm_weights.temporal` | 数值、> 0 | `1.0` | 时间通道的 Normal/Deep RRF 正权重。Fast 使用等权。 |
| `search.graph_seed_min_similarity` | 数值、≥ 0, ≤ 1 | `0.3` | 直接向量事实成为图扩展种子的最低余弦相似度。 |
| `search.graph_seed_max` | 整数、> 0 | `12` | 图扩展使用的合格向量事实种子数上限。 |
| `search.relation_hops` | 2 | `2` | 固定为 2。因果扩展最多两跳。 |
| `search.relation_candidates` | 整数、> 0 | `32` | 实体、语义、因果扩展合并后的图通道候选上限。 |
| `search.entity_candidates_per_entity` | 整数、> 0 | `200` | 每个共享实体检查的事实候选数。 |
| `search.entities_per_seed` | 整数、> 0 | `8` | 每个图种子检查的实体键数量。 |
| `search.links_per_seed` | 整数、> 0 | `16` | 每个语义方向和因果跳检查的链接数上限。 |
| `search.temporal_seed_max` | 整数、> 0 | `10` | 扩散前选择的时间种子数上限。 |
| `search.temporal_coverage_buckets` | 整数、> 0 | `8` | 将时间种子分布到请求时间窗口的桶数。 |
| `search.temporal_neighbors` | 整数、> 0 | `10` | 每个时间节点访问的邻居数上限。 |
| `search.temporal_semantic_floor` | 数值、≥ 0, ≤ 1 | `0.1` | 经时间链接找到的事实与查询的最低相似度。 |
| `search.ann_iterative_scan` | `strict_order` | `"strict_order"` | 固定 strict_order，保持 pgvector 迭代 ANN 距离顺序。 |
| `search.ann_scan_max_tuples` | 整数、> 0 | `20000` | ANN 迭代扫描访问的 tuple 上限。 |
| `search.fast.context_max_tokens` | 整数、> 0 | `8000` | 完整渲染证据的 token 上限，批量/分解共享分配。跳过放不下的完整证据组。 |
| `search.fast.entity_semantic_graph` | `off`、`light`、`full` | `"off"` | off 关闭实体/语义扩展。light 实体及别名。full 再加已存语义链接。不控制直接向量或因果遍历。 |
| `search.fast.channel_candidates` | 整数、> 0 | `64` | 每个检索通道的候选上限。 |
| `search.fast.personal_evidence_candidates` | 整数、≥ 0 | `0` | 个人偏好/经历支持的用户原文候选数。0 关闭，受 channel_candidates 限制且要求 chunks 和查询向量。 |
| `search.fast.fused_candidates` | 整数、> 0 | `128` | RRF 融合后候选上限。 |
| `search.fast.temporal_nodes` | 整数、> 0 | `64` | 时间遍历种子及访问节点总预算，独立于结果数。 |
| `search.fast.source_seed_results` | 整数、> 0 | `36` | 事实/原文种子及恢复用户原文上限，同时限制间接助手回复的向量证据范围。 |
| `search.fast.max_results` | 整数、> 0 | `88` | learned-text 和 original-text 各自结果池上限，合计可达两倍。不得超过 fused_candidates。 |
| `search.normal.context_max_tokens` | 整数、> 0 | `16000` | 完整渲染证据的 token 上限，批量/分解共享分配。跳过放不下的完整证据组。 |
| `search.normal.entity_semantic_graph` | `off`、`light`、`full` | `"light"` | off 关闭实体/语义扩展。light 实体及别名。full 再加已存语义链接。不控制直接向量或因果遍历。 |
| `search.normal.channel_candidates` | 整数、> 0 | `64` | 每个检索通道的候选上限。 |
| `search.normal.personal_evidence_candidates` | 整数、≥ 0 | `0` | 个人偏好/经历支持的用户原文候选数。0 关闭，受 channel_candidates 限制且要求 chunks 和查询向量。 |
| `search.normal.fused_candidates` | 整数、> 0 | `128` | RRF 融合后候选上限。 |
| `search.normal.temporal_nodes` | 整数、> 0 | `200` | 时间遍历种子及访问节点总预算，独立于结果数。 |
| `search.normal.source_seed_results` | 整数、> 0 | `36` | 事实/原文种子及恢复用户原文上限，同时限制间接助手回复的向量证据范围。 |
| `search.normal.max_results` | 整数、> 0 | `128` | learned-text 和 original-text 各自结果池上限，合计可达两倍。不得超过 fused_candidates。 |
| `search.normal.rerank_candidates` | 正整数或 null | `48` | 可选重排模型的候选上限，不得超过 fused_candidates。null 对有界融合列表全部评分。 |
| `search.deep.context_max_tokens` | 整数、> 0 | `24000` | 完整渲染证据的 token 上限，批量/分解共享分配。跳过放不下的完整证据组。 |
| `search.deep.entity_semantic_graph` | `off`、`light`、`full` | `"light"` | off 关闭实体/语义扩展。light 实体及别名。full 再加已存语义链接。不控制直接向量或因果遍历。 |
| `search.deep.channel_candidates` | 整数、> 0 | `64` | 每个检索通道的候选上限。 |
| `search.deep.personal_evidence_candidates` | 整数、≥ 0 | `0` | 个人偏好/经历支持的用户原文候选数。0 关闭，受 channel_candidates 限制且要求 chunks 和查询向量。 |
| `search.deep.fused_candidates` | 整数、> 0 | `154` | RRF 融合后候选上限。 |
| `search.deep.temporal_nodes` | 整数、> 0 | `300` | 时间遍历种子及访问节点总预算，独立于结果数。 |
| `search.deep.source_seed_results` | 整数、> 0 | `36` | 事实/原文种子及恢复用户原文上限，同时限制间接助手回复的向量证据范围。 |
| `search.deep.max_results` | 整数、> 0 | `154` | learned-text 和 original-text 各自结果池上限，合计可达两倍。不得超过 fused_candidates。 |
| `search.deep.rerank_candidates` | 正整数或 null | `48` | 可选重排模型的候选上限，不得超过 fused_candidates。null 对有界融合列表全部评分。 |

### index

| 字段 | 类型与允许值 | 有效默认值 | 作用及依赖 |
| --- | --- | --- | --- |
| `index.enable_causal_graph` | 布尔值 | `false` | 提取并存储受支持的 caused_by 链接。独立于召回开关，旧事实不会补建。 |
| `index.insights_enabled` | 布尔值 | `true` | L2 Insight 合成开关，可基于已有 L1 构建。关闭时不要求 insights 角色。 |
| `index.generation_token_budget` | 正整数或 null | `null` | 每个 interaction 来源/版本/代次的 L1+L2 生成预算。null 关闭。按完整文本请求 UTF-8 字节加输出上限预留，不退款。不包含 Profile、向量和文档 Resource。 |
| `index.insight_consolidation_delay_hours` | 数值、> 0 | `24.0` | 来源索引完成到新 L2 consolidation 入队的延迟小时数。 |
| `index.insight_generation_concurrency` | 整数、> 0 | `1` | 一个已拥有 consolidation 工作项内独立 Insight 组的并发数。 |
| `index.insight_seed_policy` | `related`、`source` | `"related"` | related 使用相似度聚类。source 按来源批次保护各种子的排序目标。 |
| `index.insight_source_batch` | 对象或 null | `null` | 可选 source 批次专用对象。null 使用共享限制。设置时须同时给出全部三个子键。 |
| `index.insight_source_batch.seed_max` | 整数、≤ 64, > 0 | `基线未设` | source 批次种子上限，1–64。 |
| `index.insight_source_batch.input_max_tokens` | 整数、> 0 | `基线未设` | source 批次完整 L2 输入 token 上限，不改变 L1 输入限制。 |
| `index.insight_source_batch.target_max` | 整数、≤ 128, > 0 | `基线未设` | source 批次合并目标数上限，1–128。单种子目标查找另有上限。 |
| `index.insight_seed_max` | 整数、≤ 64, > 0 | `8` | 每个 L2 请求包含的新事实数上限，最多 64。 |
| `index.insight_candidate_max` | 整数、≤ 64, > 0 | `8` | 每个 L2 请求包含的既有完整 Insight 数上限，最多 64。 |
| `index.insight_max_output_tokens` | 整数、≥ 1024 | `64000` | L2 completion 上限，含推理，至少 1024。 |
| `index.embedding_dimensions` | 整数、≤ 2000, > 0 | `1024` | 向量维度，最多 2000。必须与模型输出及数据库向量 schema 一致，变更不能直接复用旧维度向量。 |
| `index.semantic_link_min_similarity` | 数值、≥ 0, ≤ 1 | `0.7` | 索引期建立语义链接的最低余弦相似度。 |
| `index.semantic_link_max_neighbors` | 整数、> 0 | `20` | 每个事实的出向语义邻居上限，含已存在链接。 |
| `index.semantic_link_ann_iterative_scan` | `strict_order` | `"strict_order"` | 索引期语义链接 ANN 模式，固定 strict_order，独立于召回。 |
| `index.semantic_link_ann_scan_max_tuples` | 整数、> 0 | `20000` | 每次索引期语义链接 ANN 扫描的 tuple 上限。 |
| `index.temporal_link_max_neighbors` | 整数、> 0 | `20` | 每个新事实、每种时间基准选择的时间邻居数上限。 |
| `index.temporal_link_horizon_seconds` | 数值、> 0 | `86400.0` | 允许建立时间链接的事实时间差秒数上限。 |
| `index.entity_name_max_bytes` | 整数、> 0 | `1024` | 原始实体名和规范化查找键的 UTF-8 字节上限。 |
| `index.entity_resolution_candidates` | 整数、> 0 | `32` | 名称匹配向提取参考提供的既有实体数上限。 |
| `index.entity_search_names_per_entity` | 整数、> 0 | `4` | 每个实体用于匹配和参考组装的受支持名称/别名数上限。 |
| `index.entity_search_rank_normalization` | 0, 1, 2 | `0` | 名称排序长度归一化：0 无、1 除以 1+log(长度)、2 除以长度。长度不是字节数。 |

### recall

| 字段 | 类型与允许值 | 有效默认值 | 作用及依赖 |
| --- | --- | --- | --- |
| `recall.turn_deadline_seconds` | 数值、> 0 | `10.0` | 可信 turn 共享截止秒数。 |
| `recall.fast_deadline_seconds` | 数值、> 0 | `3.0` | Fast 单次搜索截止秒数，调用方/turn 可进一步缩短。 |
| `recall.normal_deadline_seconds` | 数值、> 0 | `5.0` | Normal 单次搜索截止秒数，调用方/turn 可进一步缩短。 |
| `recall.deep_deadline_seconds` | 数值、> 0 | `5.0` | Deep 单次搜索截止秒数，调用方/turn 可进一步缩短。 |

### profile

| 字段 | 类型与允许值 | 有效默认值 | 作用及依赖 |
| --- | --- | --- | --- |
| `profile.enabled` | 布尔值 | `true` | Profile 生成开关。关闭不要求 profile 模型角色。 |
| `profile.min_refresh_interval_seconds` | 整数、≥ 0 | `0` | 默认自动刷新间隔秒数，0 为关闭。用户策略 null 时继承。 |
| `profile.schedule_poll_seconds` | 整数、≥ 1, ≤ 3600 | `30` | worker 发现自动刷新策略的轮询秒数，1–3600。 |
| `profile.schedule_batch_size` | 整数、≥ 1, ≤ 1000 | `100` | 每次发现策略的批量大小，1–1000。 |
| `profile.max_input_tokens` | 整数、> 0 | `49152` | 使用所配 tokenizer 计数的完整刷新输入预算。 |
| `profile.max_memory_tokens` | 整数、> 0 | `32768` | 选中的记忆证据及来源预算，不含指令和精确字段。 |
| `profile.max_response_tokens` | 整数、> 0 | `18000` | 存储 Profile 在读取/未变化响应中的本地估算内容 token 预算。 |
| `profile.max_content_bytes` | 整数、> 0 | `16384` | 接受的 Profile UTF-8 内容字节上限，独立于模型 token 上限。 |
| `profile.max_output_tokens` | 整数、> 0 | `4096` | Profile 刷新 completion token 上限。 |
| `profile.attempt_timeout_seconds` | 数值、> 0 | `180.0` | Profile 单次调用超时秒数，覆盖 model.attempt_timeout_seconds。 |

### planner

| 字段 | 类型与允许值 | 有效默认值 | 作用及依赖 |
| --- | --- | --- | --- |
| `planner.max_calls` | 1 | `1` | 固定为 1，仅允许一次生成式分解规划调用。 |
| `planner.max_context_tokens` | 整数、> 0 | `2048` | 规划输入预算，含指令和问题，不是输出上限。 |

### request

| 字段 | 类型与允许值 | 有效默认值 | 作用及依赖 |
| --- | --- | --- | --- |
| `request.batch_deadline_seconds` | 数值、> 0 | `10.0` | search-many 中所有搜索共享的截止秒数。 |
| `request.delegated_deadline_seconds` | 数值、> 0 | `10.0` | decompose-and-search 中规划及全部搜索共享的截止秒数。 |

### model

| 字段 | 类型与允许值 | 有效默认值 | 作用及依赖 |
| --- | --- | --- | --- |
| `model.attempt_timeout_seconds` | 数值、> 0 | `600.0` | 默认模型尝试超时秒数，含容量等待。请求截止可缩短。 |

### retry

| 字段 | 类型与允许值 | 有效默认值 | 作用及依赖 |
| --- | --- | --- | --- |
| `retry.max_attempts` | 整数、> 0 | `3` | 持久化工作总尝试次数，包含首次。不是每次模型调用的额外重试数。 |

### worker

| 字段 | 类型与允许值 | 有效默认值 | 作用及依赖 |
| --- | --- | --- | --- |
| `worker.embedded_enabled` | 布尔值 | `true` | 在 API 进程内运行 worker。 |
| `worker.max_tasks` | 整数、> 0 | `10` | 同时运行的工作项上限，与模型调用并发分开。 |
| `worker.claim_semantic_links` | 布尔值 | `true` | 允许领取语义链接工作。闭合导入可等待声明事实就绪。 |

### lease

| 字段 | 类型与允许值 | 有效默认值 | 作用及依赖 |
| --- | --- | --- | --- |
| `lease.seconds` | 整数、> 0 | `90` | 工作租约有效秒数，心跳可以续租。 |
| `lease.heartbeat_seconds` | 整数、> 0 | `20` | worker 续租心跳间隔秒数。 |
| `lease.shutdown_seconds` | 整数、> 0 | `90` | worker 停机等待在途工作秒数。 |

### database

| 字段 | 类型与允许值 | 有效默认值 | 作用及依赖 |
| --- | --- | --- | --- |
| `database.migration_dsn_env` | 字符串 | `"OAM_MIGRATION_DSN"` | 迁移数据库 DSN 的环境变量名。 |
| `database.api_dsn_env` | 字符串 | `"OAM_API_DSN"` | API 内容访问 DSN 的环境变量名。 |
| `database.worker_queue_dsn_env` | 字符串 | `"OAM_WORKER_QUEUE_DSN"` | worker 队列准入 DSN 的环境变量名，和内容角色分离。 |
| `database.worker_content_dsn_env` | 字符串 | `"OAM_WORKER_CONTENT_DSN"` | worker 内容访问 DSN 的环境变量名。 |
| `database.api_pool_max` | 整数、> 0 | `10` | 每个 API 进程的连接池上限，不是整个部署的总数。 |
| `database.worker_pool_max` | 整数、> 0 | `10` | 每个 worker 队列/内容池的容量上限，两者角色独立。 |
| `database.pool_min_size` | 整数、> 0 | `1` | 每个进程池保留的最小连接数。不得超过 API 或 worker 池上限。 |
| `database.pool_acquire_timeout_seconds` | 数值、> 0 | `5.0` | 长期进程等待连接池连接的秒数，必须为有限正数。 |
| `database.indexing_concurrency` | 整数、> 0 | `4` | 跨副本索引数据库事务并发上限。 |
| `database.vector_index_mode` | `small`、`large`、`growing` | `"small"` | small 使用共享 HNSW。large 使用用户专属 HNSW。growing 达阈值后配置专属 HNSW。不改变提取身份。 |
| `database.vector_index_min_rows` | 整数、> 0 | `10000` | growing 专属索引的初始行数阈值，不是实测性能交叉点。 |
| `database.vector_index_poll_seconds` | 整数、> 0 | `900` | 特权向量索引维护轮询秒数。内容角色不能执行 DDL。 |

### auth

| 字段 | 类型与允许值 | 有效默认值 | 作用及依赖 |
| --- | --- | --- | --- |
| `auth.mode` | `dev`、`api_key`、`trusted` 或 null | `null` | dev、api_key 或 trusted。null 根据根密钥/引导状态选择，详见运维认证说明。 |
| `auth.root_key_env` | 字符串 | `"OAM_ROOT_API_KEY"` | 根 API 凭据所在环境变量名，用于引导和管理。 |
| `auth.cache_ttl_seconds` | 整数、> 0 | `30` | 进程内凭据缓存秒数，也限制缓存撤销传播延迟。 |
| `auth.cache_max_entries` | 整数、> 0 | `4096` | 每个进程内缓存的凭据数量上限。 |
| `auth.credential_page_size` | 整数、> 0 | `50` | 凭据列表的默认及最大页大小。 |

### ingest

| 字段 | 类型与允许值 | 有效默认值 | 作用及依赖 |
| --- | --- | --- | --- |
| `ingest.max_bytes` | 整数、> 0 | `131072` | 单次 interaction retain 的消息正文 UTF-8 合计字节上限，不含 JSON 结构和元数据。 |
| `ingest.max_messages` | 整数、> 0 | `128` | 单次 interaction retain 的消息条数上限。 |

### queue

| 字段 | 类型与允许值 | 有效默认值 | 作用及依赖 |
| --- | --- | --- | --- |
| `queue.max_pending_per_user` | 整数、> 0 | `1000` | 跨副本每用户待处理根工作上限，不计依赖子工作。 |

### provider

| 字段 | 类型与允许值 | 有效默认值 | 作用及依赖 |
| --- | --- | --- | --- |
| `provider.llm_concurrency` | 整数、> 0 | `32` | 跨副本生成模型调用并发上限。 |
| `provider.embedding_concurrency` | 整数、> 0 | `8` | 跨副本向量调用并发上限。 |
| `provider.embedding_search_reserved` | 整数、≥ 0 | `0` | 为前台搜索保留的向量许可数。必须小于 embedding_concurrency。 |
| `provider.rerank_concurrency` | 整数、> 0 | `4` | 每个模型客户端的重排并发上限，没有部署共享许可。 |

### user

| 字段 | 类型与允许值 | 有效默认值 | 作用及依赖 |
| --- | --- | --- | --- |
| `user.max_reports` | 整数、> 0 | `100` | 保留字段，当前未实施的每用户报告数限制。 |
| `user.max_chats` | 整数、> 0 | `1000` | 保留字段，当前未实施的每用户聊天数限制。 |
| `user.concurrency` | 整数、> 0 | `2` | 跨副本每用户同时领取的 worker 工作上限。 |

### trace

| 字段 | 类型与允许值 | 有效默认值 | 作用及依赖 |
| --- | --- | --- | --- |
| `trace.content_retention_days` | 整数、> 0 | `7` | 记录上下文及 replay 产物可用的天数，不自动清理数据库。 |
| `trace.metadata_retention_days` | 整数、> 0 | `30` | trace 查询记录可用的天数，不自动删除数据库记录。 |

### evidence

| 字段 | 类型与允许值 | 有效默认值 | 作用及依赖 |
| --- | --- | --- | --- |
| `evidence.default_retention_days` | 整数、> 0 | `365` | 保留字段。尚未实现 Evidence 自动过期。 |

### audit

| 字段 | 类型与允许值 | 有效默认值 | 作用及依赖 |
| --- | --- | --- | --- |
| `audit.retention_days` | 整数、> 0 | `90` | 保留字段。尚未实现 audit 自动过期。 |

### export

| 字段 | 类型与允许值 | 有效默认值 | 作用及依赖 |
| --- | --- | --- | --- |
| `export.retention_hours` | 整数、> 0 | `24` | 导出下载/访问有效小时数。过期不清除存储分块。 |

### backup

| 字段 | 类型与允许值 | 有效默认值 | 作用及依赖 |
| --- | --- | --- | --- |
| `backup.retention_days` | 整数、> 0 | `30` | 保留字段。OAM 尚未自动创建或过期备份。 |

### models

| 字段 | 类型与允许值 | 有效默认值 | 作用及依赖 |
| --- | --- | --- | --- |
| `models.vlm.protocol` | `openai_chat`、`openai_responses`、`anthropic_messages` | `"openai_chat"` | 绑定协议。VLM 为 openai_chat/openai_responses/anthropic_messages，embedding 仅 openai_compatible，reranker 为 openai_compatible/dashscope_rerank。 |
| `models.vlm.reasoning_split` | 布尔值或 null | `null` | 仅 VLM 的 openai_chat 可设严格布尔值。null 省略，false 与 true 均原样发送。非生成绑定须为 null。 |
| `models.vlm.reasoning_mode` | `legacy_chat`、`effort`、`provider_default` | `"legacy_chat"` | VLM 推理控制模式，详见协议表。非生成绑定只接受默认 legacy_chat 且不发送生成参数。 |
| `models.vlm.model` | 字符串或 null | `null` | 直接模型标识，非空字符串。与 model_env 必须且只能设置一个。覆盖默认 model_env 时须同时将其设为 null。 |
| `models.vlm.model_env` | 字符串或 null | `"VLM_MODEL"` | 模型标识所在环境变量名。与 model 二选一，标识原样发送。 |
| `models.vlm.endpoint_env` | 字符串 | `"VLM_BASE_URL"` | 服务基础 URL 所在环境变量名，不能为空。 |
| `models.vlm.api_key_env` | 字符串或 null | `"VLM_API_KEY"` | API 密钥所在环境变量名。通用绑定 schema 允许 null，实际服务认证要求仍需满足。 |
| `models.vlm.capabilities` | 能力字符串数组 | `["text", "vision"]` | 兼容旧声明，固定使用 `[text, vision]`。旧列表中的多余条目可能改变解析后的配置哈希。 |
| `models.reasoning_effort.extraction` | `none`、`low`、`high`、`max` 或 null | `"low"` | 来源事实提取角色：null 禁用角色，none/low/high/max 启用并选择推理设置。wire 语义取决于 reasoning_mode。 |
| `models.reasoning_effort.insights` | `none`、`low`、`high`、`max` 或 null | `"low"` | L2 Insight 合成角色：null 禁用角色，none/low/high/max 启用并选择推理设置。wire 语义取决于 reasoning_mode。 |
| `models.reasoning_effort.abstract` | `none`、`low`、`high`、`max` 或 null | `"low"` | Resource 摘要角色：null 禁用角色，none/low/high/max 启用并选择推理设置。wire 语义取决于 reasoning_mode。 |
| `models.reasoning_effort.profile` | `none`、`low`、`high`、`max` 或 null | `"low"` | Profile 刷新角色：null 禁用角色，none/low/high/max 启用并选择推理设置。wire 语义取决于 reasoning_mode。 |
| `models.reasoning_effort.planner` | `none`、`low`、`high`、`max` 或 null | `null` | 查询分解角色：null 禁用角色，none/low/high/max 启用并选择推理设置。wire 语义取决于 reasoning_mode。 |
| `models.embedding.protocol` | `openai_compatible` | `"openai_compatible"` | 绑定协议。VLM 为 openai_chat/openai_responses/anthropic_messages，embedding 仅 openai_compatible，reranker 为 openai_compatible/dashscope_rerank。 |
| `models.embedding.reasoning_split` | 固定 null | `null` | 仅 VLM 的 openai_chat 可设严格布尔值。null 省略，false 与 true 均原样发送。非生成绑定须为 null。 |
| `models.embedding.reasoning_mode` | 固定 `legacy_chat` | `"legacy_chat"` | VLM 推理控制模式，详见协议表。非生成绑定只接受默认 legacy_chat 且不发送生成参数。 |
| `models.embedding.model` | 字符串或 null | `null` | 直接模型标识，非空字符串。与 model_env 必须且只能设置一个。覆盖默认 model_env 时须同时将其设为 null。 |
| `models.embedding.model_env` | 字符串或 null | `"OAM_EMBEDDING_MODEL"` | 模型标识所在环境变量名。与 model 二选一，标识原样发送。 |
| `models.embedding.endpoint_env` | 字符串 | `"OAM_EMBEDDING_URL"` | 服务基础 URL 所在环境变量名，不能为空。 |
| `models.embedding.api_key_env` | 字符串或 null | `"OAM_EMBEDDING_KEY"` | API 密钥所在环境变量名。通用绑定 schema 允许 null，实际服务认证要求仍需满足。 |
| `models.embedding.capabilities` | 能力字符串数组 | `["embeddings"]` | 能力列表，允许 text、vision、embeddings、image_embeddings、rerank、decision。须满足该角色要求。 |
| `models.embedding.query_prefix` | 字符串 | `""` | 查询专用编码前缀，包含供应商要求的语法和尾部分隔符。文档向量不加此前缀。 |
| `models.embedding.tokenizer` | 对象、`auto`、`openai`、`qwen` 或 null | `"auto"` | auto 按模型选择。openai/qwen 为标量预设。对象选择本地计数器，null 使用通用计数器。 |
| `models.embedding.max_input_tokens` | 严格正整数、`auto` 或 null | `"auto"` | 严格正整数、auto 或 null。auto 按标量 tokenizer 预设优先，否则按模型。一般输入可裁剪，页面搜索完整前缀查询不裁剪。 |
| `models.embedding.max_request_tokens` | 严格正整数、`auto` 或 null | `"auto"` | 严格正整数、auto 或 null。整批 token 上限在 HTTP 前校验，auto 独立按模型识别。null 不加本地整批上限。 |
| `models.embedding.max_request_items` | 严格正整数、`auto` 或 null | `"auto"` | 严格正整数、auto 或 null。整批条数上限在 HTTP 前校验，auto 独立按模型识别。null 不加本地条数上限。 |
| `models.reranker` | 对象或 null | `null` | 嵌套配置对象。子键见下表。 |
| `models.reranker.protocol` | `openai_compatible`、`dashscope_rerank` | `基线未设` | 绑定协议。VLM 为 openai_chat/openai_responses/anthropic_messages，embedding 仅 openai_compatible，reranker 为 openai_compatible/dashscope_rerank。 |
| `models.reranker.reasoning_split` | 固定 null | `null` | 仅 VLM 的 openai_chat 可设严格布尔值。null 省略，false 与 true 均原样发送。非生成绑定须为 null。父绑定默认 null。 |
| `models.reranker.reasoning_mode` | 固定 `legacy_chat` | `"legacy_chat"` | VLM 推理控制模式，详见协议表。非生成绑定只接受默认 legacy_chat 且不发送生成参数。父绑定默认 null。 |
| `models.reranker.model` | 字符串或 null | `null` | 直接模型标识，非空字符串。与 model_env 必须且只能设置一个。覆盖默认 model_env 时须同时将其设为 null。父绑定默认 null。 |
| `models.reranker.model_env` | 字符串或 null | `null` | 模型标识所在环境变量名。与 model 二选一，标识原样发送。父绑定默认 null。 |
| `models.reranker.endpoint_env` | 字符串 | `基线未设` | 服务基础 URL 所在环境变量名，不能为空。 |
| `models.reranker.api_key_env` | 字符串或 null | `null` | API 密钥所在环境变量名。通用绑定 schema 允许 null，实际服务认证要求仍需满足。父绑定默认 null。 |
| `models.reranker.capabilities` | 能力字符串数组 | `基线未设` | 能力列表，允许 text、vision、embeddings、image_embeddings、rerank、decision。须满足该角色要求。 |
| `models.decision.enabled` | 布尔值 | `false` | 严格布尔开关，且 model_env 必须解析为非空模型标识才激活。 |
| `models.decision.protocol` | `system_one` | `"system_one"` | 固定 system_one，独立于 VLM 生成协议。 |
| `models.decision.model_env` | 字符串 | `"DECISION_MODEL"` | 决策模型标识所在非空环境变量名，不支持直接 model 字段。 |
| `models.decision.endpoint_env` | 字符串 | `"DECISION_BASE_URL"` | 决策服务 URL 所在非空环境变量名。 |
| `models.decision.api_key_env` | 字符串 | `"DECISION_API_KEY"` | 决策服务密钥所在非空环境变量名。 |
| `models.decision.capabilities` | 能力字符串数组 | `["decision"]` | 允许能力枚举列表。启用绑定需要包含 decision。 |

### 可选 tokenizer 对象

`models.embedding.tokenizer` 还接受与顶层 `tokenizer` 相同的对象，全部子键为 `models.embedding.tokenizer.type`、`models.embedding.tokenizer.file_env`、`models.embedding.tokenizer.add_special_tokens`。对象中的 `type` 必填，`file_env` 默认 null、`add_special_tokens` 默认 false，约束与顶层完全相同。通用 tokenizer 服务 Profile 预算和未覆盖的来源计量。提取保留其本地估算策略，召回使用固定本地 o200k_base 计数。

向量模型 auto 配置：OpenAI 输入上限 8192、整批 token 300000、整批条数 2048。Qwen3 输入 32768，整批无额外本地上限。Tencent KinFRA text 输入 32768、条数 128，整批无额外 token 上限。未知模型输入回退 8192、整批无额外本地上限。标量 `tokenizer: openai` / `qwen` 分别提供输入预设 8192 / 32768，但不会改变按模型识别的整批限制。`max_input_tokens: null` 不提供显式本地输入上限。实际供应商限制仍然存在。

### 生成协议与推理语义

角色的 `null` 禁用调用角色。`none` 仍启用角色。`models.vlm`、`models.embedding` 和 `models.decision` 接受 null。完整基线配置了这三个对象，但 decision 默认禁用。任何非 null 角色 effort 均要求存在 VLM。默认必需角色为 extraction、insights、embedding、abstract、profile。关闭 Insights、摘要、Profile 对应功能可移除相应必需角色。planner 默认 null，启用分解搜索时需显式配置。决策模型使用独立绑定，不会自动开启 L2 或 Profile 策略。

| `reasoning_mode` | `openai_chat` | `openai_responses` | `anthropic_messages` |
| --- | --- | --- | --- |
| `legacy_chat` | 发送 `thinking: {type: enabled}`，effort=none 时为 disabled、仅非 none 发送 `reasoning_effort`。 | 不允许。 | 不允许。 |
| `effort` | 发送 `reasoning_effort`，包括字面值 none、不发送 thinking。 | 发送 `reasoning: {effort: <值>}`。 | 发送 `output_config: {effort: <值>}`。none 不允许。 |
| `provider_default` | 不发送 thinking 或 reasoning_effort。 | 不发送 reasoning 控制。 | 不发送 output_config 推理控制。 |

`reasoning_split` 是独立的 Chat 扩展：null 省略、true 和 false 原样发送，即使选择 provider_default 也如此。其他两个生成协议拒绝非 null 的 split。这里不会把 low/high/max 转换成供应商 thinking token 数，也不会推断模型别名。供应商是否支持选定 effort 由运维者确认。Responses 省略 completion token 上限。Chat 使用 `max_tokens`，Messages 也使用 `max_tokens`。输出必须包含完整可见内容，达到长度上限、拒答、空内容或只有推理的响应不视为有效完成。[协议实现](../src/oam/models/protocols.py) · [Chat 参数](../src/oam/models/bindings.py)

以下是互相独立的稀疏覆盖示例，继承完整默认基线和已有环境变量名。选择与实际服务相符的一段，不要合并三个 protocol 值：

```yaml
models:
  vlm:
    protocol: openai_chat
    reasoning_mode: effort
    reasoning_split: null
  reasoning_effort:
    extraction: low
```

```yaml
models:
  vlm:
    protocol: openai_responses
    reasoning_mode: effort
    reasoning_split: null
```

```yaml
models:
  vlm:
    protocol: anthropic_messages
    reasoning_mode: provider_default
    reasoning_split: null
```

基础 URL 的路径规则：Chat 追加 `/chat/completions`，Responses 追加 `/responses`，Messages 追加 `/v1/messages`。因此典型 OpenAI 基础 URL 带 `/v1`，典型 Messages 基础 URL 不带 `/v1`。embedding 追加 `/embeddings`，OpenAI-compatible 重排追加 `/rerank`。DashScope 使用原生 `/services/rerank/text-rerank/text-rerank`，该路径已在端点末尾时不会重复添加。认证密钥应由环境注入，不要写入 YAML。[运维端点说明](../docs/zh/operations.md)

## 检索策略详解

下列第 1–8 节保留检索配置的解释、示例和已测证据。测试成绩只适用于注明的负载及配置，不能视为所有查询的准确率保证。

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

实体图扩展查找与已召回事实共享同一已存储实体 ID 的其他事实，包括有来源支持的该实体别名。键名为 `entity_semantic_graph`，不接受 `graph`；修改召回图模式不需要重新索引。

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
    entity_semantic_graph: light
  deep:
    entity_semantic_graph: light
```

Normal 和 Deep 召回启用实体及别名扩展，图融合权重为 `0.1`。语义链接扩展、因果遍历和因果提取均关闭。三种模式都始终启用基础的直接向量语义检索。要关闭某种模式的全部图扩展，将该模式的 `entity_semantic_graph` 设为 `"off"`，并将三种模式共用的 `search.causal_graph` 设为 `false`。

召回诊断将选定的 `entity_semantic_graph` 值记录为 `graph`，并同时报告 `causal_graph` 和 `executed_arms`；检查这些字段可以区分已配置的路径与实际执行的通道。实现入口：[召回服务](../src/oam/retrieval/service.py)、[图检索仓储](../src/oam/retrieval/repository.py)、[语义链接构建](../src/oam/indexing/links.py)、[提取](../src/oam/indexing/extraction.py)和[配置模型](../src/oam/config.py)。

### 5.1. 部分匹配筛选

Fast、Normal 和 Deep 共用 `search.partial_match_gate`。默认值 `user_fact_exchange` 在组装上下文前筛除相关性证据较弱的对话候选。`"off"` 会关闭该筛选。三种召回模式均支持这两个值。可通过 `overrides.partial_match_gate` 为单次请求选择值。[完整默认值](defaults.yaml)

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
