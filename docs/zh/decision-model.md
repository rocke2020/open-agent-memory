# OAM 决策模型

[中文文档](README.md) · [English](../decision-model.md)

## 概述

OAM 支持可选的决策模型，用于返回限定范围内的判断，例如新证据是否需要修改个人画像。设计上的选择是直接执行普通生成，或先询问 Jev，仅在需要时生成。Jev 的决策速度快于评估对照所用的精简 DeepSeek 提示词。在已测试的案例中，Jev 加上仍然需要的生成调用，总耗时比直接普通生成更长。因此保留客户端的显式启用方式，暂缓接入主动生效的 L2 和个人画像捷径。

本文介绍 v0.3.2 中的决策模型实现及拟议的使用方。**影子测试**是在已保存的输入上运行决策，并与普通生成比较。任何发布结果仍由生成器负责。

## 1. 已实现的客户端

共享客户端在权威 YAML 配置中默认关闭。通过 `models.decision.enabled: true` 和非空的 `DECISION_MODEL` 启用。所配置的 `DECISION_BASE_URL` 和 `DECISION_API_KEY` 独立于生成模型选择决策端点。API 和工作进程部署可接收相同设置。[配置与预检](operations.md#可选决策模型)

兼容 Jev 的 System One 请求携带文本状态和具名问题。choice 返回具名标签，`noul` 返回是／否概率，score 则在有序量表上选择位置。OAM 校验答案 ID、类型、标签、分数边界和完整性。CLI 预检测试已知判断。运行时复用模型截止时间和容量准入控制，并在提供方返回用量时保留这些数据。[请求和响应类型](../../src/oam/models/decision.py) · [运行时客户端](../../src/oam/models/runtime.py)

当前 Insight 整合和个人画像刷新使用各自现有的生成器。当存在符合条件的页面向量、请求选择页面检索且 `resource.page_decision_enabled` 为 true 时，Normal 模式的 Resource 页面排序可使用决策客户端。决策模型绑定仍需显式启用；这一检索使用方不会发布学习得到的记忆。[页面排序配置](../../configs/README_CN.md) · [召回服务](../../src/oam/retrieval/service.py)

内部适配器向调用方返回判断。记忆写入和来源预算准入由 OAM 的工作进程负责。[L2 批处理工作进程](../../src/oam/indexing/batch.py) · [个人画像工作进程](../../src/oam/profiles/worker.py)

## 2. 候选使用方

**L2 Insight 整合。** Insight 综合有来源支撑的事实。如果每条事实都支持现有措辞，且整个分组不需要新的综合，拟议的捷径可将新证据附加到已有 Insight。目标缺失、判断矛盾、新主张或不确定的选择，都会使整个分组转交普通生成器。肯定的决策仍须通过 OAM 的证据、修订和发布检查。

L2 可批量处理多个来源的事实。任何主动生效的捷径都必须像生成一样，将决策用量计入相同来源所有者的预算，并保留足够额度供必要时生成。已保存的输入、已完成的阶段和已发布的修订，仍受当前批次身份和工作进程所有权约束。[来源预算](../../src/oam/indexing/budget.py) · [整合与发布](../../src/oam/indexing/consolidation.py)

**增量个人画像刷新。** 当前工作进程先判断现有个人画像能否进行增量编辑。兼容快照的输入未变化时，已有零调用路径。拟议的决策将检查兼容基线和选定的变化证据，判断是否必须修改措辞。完整生成、不兼容或自定义基线以及精确的 Profile Data，均沿用现有路径。显式刷新和定时刷新可进入同一个增量工作进程。无变化决策必须保留有证据支撑的主张，并且只核算实际检查过的证据。[个人画像刷新行为](profiles.md) · [增量编辑](../../src/oam/profiles/delta.py)

## 3. 评估

考虑的两条路径是普通 DeepSeek Flash 生成，以及先由 Jev 1.13.0 检查、再按需生成。精简的 DeepSeek Flash 提示词作为评估对照，用于测试简短决策提示词能否带来同样收益。只要决策无法安全跳过生成，每条决策路径都会包含普通生成调用。耗时为串行提供方往返时间之和。token 数由提供方报告，分词方式因提供方而异。费用节省尚不明确。

| 配对样本 | 普通生成 | Jev + 按需生成 | 精简 DeepSeek 对照 + 按需生成 |
| --- | ---: | ---: | ---: |
| LongMemEval L2，四个分组 | 25.81 s / 11,438 tokens | 29.67 s / 18,155 tokens | 46.85 s / 20,048 tokens |
| LongMemEval 个人画像，一次增量刷新 | 14.67 s / 18,700 tokens | 15.93 s / 36,945 tokens | 17.37 s / 34,807 tokens |
| 个人画像区块，两个真实输入和两个派生对照 | 6.62 s / 4,538 tokens | 7.56 s / 4,579 tokens | 9.22 s / 4,146 tokens |

**LongMemEval。** 隔离的 OAM 运行从问题 `60472f9c` 的 45 个历史会话中，索引了三个包含答案的原始会话，发布了五条当前有效的 Insight，并生成可读的完整个人画像和增量个人画像。Fast 召回使用 6,146 个上下文 token，经评判的答案与标准数量二一致。比较包含四个已有目标的 L2 分组和一次增量个人画像请求，五者都需要生成。其中一个 L2 分组中，Jev 在分组层面选择仅补充支持证据，但两次种子层面的决策均要求生成。拟议的整组检查会将该分组转交生成。这项按来源选取的测试，只衡量一个问题上的候选路径。[LongMemEval 基准背景](benchmarks.md#1-longmemeval-s-的-8k-与-18k-结果)

**个人画像。** 从两个在线 OAM 账户只读提取了两组真实的事实与个人画像区块配对。其中一组来自较早的个人画像，因为服务对该账户使用完整刷新；另一组来自保留原画像文本的增量刷新。移除匹配区块后，得到两个需要编辑的对照。三个实验分支对全部四个标签的判断一致。仅看两个冗余输入，Jev 耗时 1.27 s、使用 1,077 tokens，普通生成则为 1.91 s、2,039 tokens；精简提示词为 2.69 s、929 tokens。本地测试在独立进程中，以服务派生输入运行适配器。该样本衡量单独区块和刻意构造的对照。实际整份个人画像的跳过频率、主动发布和工作负载层面的节省仍未验证。

**结论。** 保留可选客户端支持。测得的最强用途，是对小型冗余个人画像区块快速判断无需变化。在个人画像试验的整体样本中，仍需生成的案例抵消了 Jev 的延迟节省，而 LongMemEval 样本没有可安全跳过的案例。要达到收支平衡，安全跳过所省下的生成成本必须超过全部决策调用的成本。在接入主动生效的 L2 或个人画像使用方之前，应在代表性输入上衡量这一点，计入决策失败和全部生成调用，并验证最终发布的 Insight 或个人画像保留了每项必要主张。

## 4. 相关系统

2026-11-24 审阅的公开上游代码展示了几种使用模型判断的方式。专用决策端点返回带类型的答案。生成调用也可通过 JSON 提示词产出结构化结果，重排器则可通过自己的接口返回相关性分数。固定版本的源码确定了实现和默认值。部署设置与性能取决于选定的工作负载和提供方。

| 系统 | 已审阅代码使用模型判断的位置 |
| --- | --- |
| OpenViking | 可选的 Jev/System One 重排通过独立的 `noul` 问题或 choice 请求为候选相关性评分。重排器失败时，控制权返回普通排序路径。另一个可选 Jev 匹配器检查 Scenario 的相关性，以及 Rule 的适用性或例外情况。判断不可用时保留候选。查询规划和记忆提取使用生成模型。 [Jev 重排器](https://github.com/volcengine/OpenViking/blob/0c826b74a39f74fe2089bec4bf97172d90e2640f/openviking/models/rerank/jev_rerank.py#L170-L253) · [Rule 和 Scenario 配置](https://github.com/volcengine/OpenViking/blob/0c826b74a39f74fe2089bec4bf97172d90e2640f/openviking_cli/utils/config/rules_config.py#L38-L54) · [查询规划器](https://github.com/volcengine/OpenViking/blob/0c826b74a39f74fe2089bec4bf97172d90e2640f/openviking/retrieve/intent_analyzer.py#L76-L110) |
| Hindsight | 可选的决策提供方处理召回相关性、整合分流，以及受支持的 Reflect 或知识页面判断，例如证据是否充分。分流可附加支持事实，或跳过重复表述和闲聊。新增、变化或含糊的内容转交生成。全局提供方默认为 `none`；选择 Hindsight 自有提供方时，模型默认为 `hs-decide-1-flash`。 [提供方默认值](https://github.com/vectorize-io/hindsight/blob/535eb6d708c95b531162b08a959f162fe891b3bc/hindsight-api-slim/hindsight_api/config.py#L1790-L1834) · [整合分流](https://github.com/vectorize-io/hindsight/blob/535eb6d708c95b531162b08a959f162fe891b3bc/hindsight-api-slim/hindsight_api/engine/consolidation/triage.py#L1-L13) · [Reflect 和页面判断](https://github.com/vectorize-io/hindsight/blob/535eb6d708c95b531162b08a959f162fe891b3bc/hindsight-api-slim/hindsight_api/engine/memory_engine.py#L16249-L16274) |
| Mem0 | 开源实现没有专用的决策模型提供方。添加路径检索已有记忆，并通过一次生成式 LLM 调用，以 JSON 形式选择和提取新事实。Mem0 在写入前去重。搜索支持可选且单独配置的重排器，包括使用提示词的 LLM 评分器。 [模型配置](https://github.com/mem0ai/mem0/blob/8096993d69396bf97311249206915cadb2eb998f/mem0/configs/base.py#L29-L49) · [当前添加路径](https://github.com/mem0ai/mem0/blob/8096993d69396bf97311249206915cadb2eb998f/mem0/memory/main.py#L881-L1040) · [搜索重排](https://github.com/mem0ai/mem0/blob/8096993d69396bf97311249206915cadb2eb998f/mem0/memory/main.py#L1513-L1528) · [LLM 评分器](https://github.com/mem0ai/mem0/blob/8096993d69396bf97311249206915cadb2eb998f/mem0/reranker/llm_reranker.py#L107-L150) |
| TencentDB Agent Memory | 在上游默认服务端分支中，显式启用 Jev 后，可在普通触发器不触发时提前生成 Persona。默认仍使用普通触发器，Persona 写入器仍负责生成内容。代理另有单独配置的 Jev Skill 选择器，默认关闭。 [Persona 门控](https://github.com/TencentCloud/TencentDB-Agent-Memory/blob/083c64b11a6748b49278c15f3f0dc77dfd5a99fa/MemoryCore/src/core/persona/jev-gate.ts#L289-L329) · [触发器使用方](https://github.com/TencentCloud/TencentDB-Agent-Memory/blob/083c64b11a6748b49278c15f3f0dc77dfd5a99fa/MemoryCore/src/utils/pipeline-factory.ts#L1145-L1180) · [Skill 选择器默认值](https://github.com/TencentCloud/TencentDB-Agent-Memory/blob/083c64b11a6748b49278c15f3f0dc77dfd5a99fa/MemoryProxy/src/config.ts#L25-L48) |
| MemOS | Python TreeTextMemory 路径使用可配置的生成式调度器，并在 fine 模式下解析其 JSON。Fast 解析使用本地处理，树重排默认使用本地余弦评分。调度器有一个通过提示词生成 JSON 的可回答性辅助工具。独立的本地 OpenClaw 插件在代码中融合排序列表，并为多样性重排。 [任务解析器](https://github.com/MemTensor/MemOS/blob/3a16e5fe3048a209f722806f4123fa2e533588fd/src/memos/memories/textual/tree_text_memory/retrieve/task_goal_parser.py#L30-L105) · [重排器设置](https://github.com/MemTensor/MemOS/blob/3a16e5fe3048a209f722806f4123fa2e533588fd/src/memos/memories/textual/tree.py#L49-L75) · [调度器辅助工具](https://github.com/MemTensor/MemOS/blob/3a16e5fe3048a209f722806f4123fa2e533588fd/src/memos/mem_scheduler/memory_manage_modules/enhancement_pipeline.py#L35-L55) · [本地插件排序](https://github.com/MemTensor/MemOS/blob/3a16e5fe3048a209f722806f4123fa2e533588fd/apps/memos-local-openclaw/src/recall/engine.ts#L138-L165) |

Hindsight 的整合分流最接近拟议的 OAM L2 捷径。TencentDB 的 Persona 门控展示了范围更窄、触发语义不同的个人画像相关用途。OpenViking 展示了判断不可用时如何保留检索候选和规则候选。Mem0 和 MemOS 则为额外决策调用节省有限时保留生成或排序路径提供参考。
