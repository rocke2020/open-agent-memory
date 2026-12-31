# 个人画像与自定义画像

[中文文档](README.md) · [English](../profiles.md)

## 概述

OAM 支持为每个用户保存多份画像。内置的默认画像概述用户的长期信息，供 Agent 个性化使用。额外的具名画像可以各自回答一个需要持续更新的问题。每份已保存的画像都有独立版本，可按需刷新，也可使用继承的自动刷新设置。Reflect API 返回一次性回答，普通召回直接返回证据。

## 1. 已保存的画像

`GET /v1/users/{user_id}/profile` 读取已保存并有来源支撑的画像。`POST /v1/users/{user_id}/profile/refresh` 接受可选指令和 `mode`，模式为 `incremental`（默认）或 `full`。输入未变化且未启动洞察重试时，增量请求返回 `200`，生成调用为零。已接收的处理返回 `202` 及操作 ID，包括输入未变化但启动了洞察重试的情况。跟踪操作，成功发布后再读取画像。

增量刷新和全量刷新默认都使用**紧凑**模式。要保存偏好，请打开**画像 → 默认画像 → 自动刷新设置**。在**所选画像**下，将**刷新模式**旁的**证据打包方式**设为**标准**或**紧凑**，然后点击**应用设置**。点击**重置**后再点击**应用设置**即可恢复继承。

**配置 → 画像默认设置**显示部署级默认值。具有相应权限的运维人员可在管理界面修改**证据打包方式**。**用户全部画像**的设置覆盖部署级默认值，**所选画像**的设置优先级更高。此偏好仅适用于使用默认指令的内置画像。

如需单次指定，请在**默认画像**标题旁选择**增量刷新**或**全量刷新**。将**证据打包方式**保留为**继承**即可沿用已保存的偏好，或为本次刷新选择**标准**或**紧凑**。只有当同一请求中入选的洞察包含某条事实的全部来源片段时，紧凑模式才会将该事实归入洞察，并保留事实的原文和引用 ID。缺少符合条件的重叠证据或完整请求无法节省 token 时，工作进程使用标准模式。打开**生成详情**可查看实际使用的方式。

向 `/profile/refresh` 或 `/profiles/user/refresh` 发送 `{"mode":"incremental","evidence_packing":"standard"}` 即可单次使用标准模式。两种刷新模式均支持 `standard` 和 `compact`。省略该字段时继承已保存的偏好。增量输入未变化时，仅切换打包方式不会触发生成。要比较相同输入的结果，可分别用两种打包方式各全量刷新一次。具名画像或使用自定义指令时指定打包方式会返回 `422`。

对于使用默认指令调用模型生成的内置画像，读取当前版本或历史版本时，`packing` 包含请求方式 `requested`、实际方式 `applied`、合并的事实数 `grouped_facts`、本地计算的证据 token 数 `memory_tokens`、服务商报告的输入 token 数 `input_tokens`（可能为空）及回退原因 `fallback_reason`。其他版本或正文不可见时，该字段可能为空。

如果有刷新记录，读取画像时会返回 `refresh_operation`，包括操作 ID、任务状态和可用的错误及校验详情。Inspector 会在画像页面打开时跟踪待完成的刷新并显示结果。

创建和刷新画像会准备未完成的来源索引并推进已排队的洞察。每个符合条件的失败洞察操作可由请求刷新的主体发起一次关联重试。同一批次的失败输入一起重试。如果队列无法同时容纳重试和画像任务，刷新会跳过这次重试。符合条件的来源索引失败也可重试一次。仍有洞察输入不可用时，画像可基于就绪事实、符合条件的洞察及画像资料发布。API 报告部分覆盖，Inspector 在生成详情中列出失败输入数。画像失败后，洞察仍可继续处理。由移除操作产生的关联修复使用原移除操作的恢复路由。[移除恢复](api.md#4-来源控制调试和导出)

具名画像与 Hindsight Pages 用途相同。为画像指定名称和一个需要持续更新答案的问题。例如，创建名为**产品优先事项**的画像，提问“我们当前的产品优先事项是什么？为什么？” OAM 根据符合条件的记忆生成并保存带来源引用的回答。按打包默认设置，输入变化后，系统在必要索引及已配置的洞察任务结束后可触发自动刷新，两次自动刷新之间至少间隔 24 小时。[Hindsight Pages](https://docs.hindsight.ai/enterprise/pages/)

每个用户拥有 ID 为 `user` 的内置画像，也可注册具有不同 ID 和独立指令的其他持久化画像。每份画像只使用所属用户的合格证据。单数 `/profile` 和 `/profile/refresh` 路由指向内置画像。

未设置自定义指令时，持久化画像概述用户的长期信息。设置指令后，工作进程以完整指令为检索查询，并用[按主题生成提示词](../../src/oam/profiles/reflect-prompt.txt)生成符合指定主题和格式的内容。引用列出生成内容所用的支持证据。

在配置的输入和记忆 token 预算允许时，持久化画像刷新和一次性生成都会使用完整的洞察正文。OAM 可以省略来源摘录并保留引用信息。如果完整洞察仍超出剩余预算，OAM 会将其计入因预算省略的生成输入。全量刷新可以重新评估持久化画像已检查过的洞察。

| `/v1/users/{user_id}` 下的 HTTP 路由 | 用途 |
| --- | --- |
| `POST /profiles` | 使用 `name` 和可选 `instruction` 注册持久化画像，也可直接指定 `profile_id` |
| `GET /profiles` | 列出该用户的持久化画像及其 ID 和显式设置的名称 |
| `GET /profiles/{profile_id}` | 读取指定画像，不生成 |
| `GET /profile/history` 或 `GET /profiles/{profile_id}/history` | 读取默认画像或指定画像的历史版本 |
| `DELETE /profiles/{profile_id}` | 移除具名画像及其已保存版本 |
| `POST /profiles/{profile_id}/refresh` | 按既有显式刷新行为刷新指定画像 |
| `GET /profile/policy` | 读取用户级策略和生效设置 |
| `PATCH /profile/policy` | 部分更新用户级覆盖项 |
| `GET /profiles/{profile_id}/policy` | 读取生效设置、显式覆盖项及该画像状态 |
| `PATCH /profiles/{profile_id}/policy` | 保存单份画像的生成设置和调度覆盖项 |

名称可包含 1–128 个 Unicode 字符。OAM 清除首尾空白，并为按名称注册的画像分配稳定的 `profile_id`。名称区分大小写，在同一用户下唯一。Unicode 等价写法和作为已有画像标签的 ID 也参与重复判断。重复时返回 `409 ProfileAlreadyExists`。之后读取、刷新或修改策略时使用注册返回的 ID。

在 Inspector 的**画像**中选择具名画像，点击**移除画像**并确认。移除会取消进行中的刷新、清除该画像的计划和已保存版本，并使可能包含该画像的留存导出失效。源数据和内置默认画像仍可使用。API 要求 `source:delete` 和 `memory:append` 权限，移除或重复请求均返回 `204`。如需重试具名画像刷新，请调用该画像的 `/refresh` 路由。

自动设置依次从全局 `profile` 配置继承到用户级覆盖，再到画像级覆盖。全局普通刷新模式为 `profile.refresh_mode`，默认 `incremental`；策略 API 使用 `mode`。打包默认配置启用索引稳定后刷新：`refresh_after_consolidation: true`、`refresh_mode: incremental`、`min_refresh_interval_seconds: 86400`（24 小时）。用户级和画像级策略在没有显式覆盖时继承这些设置。两个 cron 计划默认均为 `null`。策略响应包含生效的 `policy`、显式 `overrides` 及适用的刷新状态。读取需要 `memory:read`；更新需要读取和追加权限。

要单独配置内置画像，可向 `PATCH /profiles/user/policy` 提交 `{"instruction":"列出事件","response_schema":{"type":"object","required":["events"]},"min_refresh_interval_seconds":43200}`。该示例将自动刷新最短间隔设为 12 小时。下一次符合条件的自动刷新或手动刷新会使用已保存的设置。保存时不会提交生成任务，也不改变上次成功发布时间。没有合格证据时，自动生成会等待。

单份画像的策略读取和更新响应在顶层返回 `instruction` 和 `response_schema`。省略字段时保留已保存的值。结构定义要求指令非空。提交 `"response_schema":null` 仅移除结构定义，提交 `"instruction":null` 同时重置指令和结构定义。若刷新正在排队或执行，修改指令或结构定义会返回 `409 ProfileRefreshInProgress`，请等刷新结束后再修改。

向 `PATCH /profile/policy` 提交 `{"evidence_packing":"compact"}` 可保存用户偏好，向 `PATCH /profiles/user/policy` 提交相同内容可为使用默认指令的默认画像保存偏好。提交 `null` 可恢复继承。[部署级记忆设置](api.md#部署级记忆设置)中的对应字段为 `profile_evidence_packing`。已受理的任务在重试时仍沿用受理时的选择。单独保存偏好不会提交刷新任务。

PATCH 未指定的调度字段保留显式值；`null` 清除覆盖并恢复继承。`false` 和 `0` 是显式值。空 cron 字符串关闭继承的计划。普通 `refresh_cron` 和 `refresh_after_consolidation` 互斥：较窄层级启用其中一项时，优先于继承的另一项。独立的 `full_refresh_cron` 可与任一普通触发共存。

打包配置对变化且已就绪的输入请求增量刷新，继承该配置的画像自动刷新最短间隔为 24 小时。带自定义指令的画像使用当前证据重新生成。

```yaml
profile:
  refresh_mode: incremental
  refresh_after_consolidation: true
  refresh_cron: null
  full_refresh_cron: null
  min_refresh_interval_seconds: 86400
```

若要为用户或单个画像关闭默认的整合后刷新，向对应策略 PATCH `{"refresh_after_consolidation":false}`。`min_refresh_interval_seconds: 0` 仅移除自动刷新最短间隔，不会关闭已启用的触发。显式刷新跳过自动刷新最短间隔。

通过 `POST /profiles` 提交 `{"name":"科技新闻小结","instruction":"Summarize recent technology news from memory."}` 注册科技新闻画像。要启用每日 UTC 计划，可使用返回的 ID，向 `/profiles/{profile_id}/policy` PATCH `{"refresh_cron":"0 3 * * *"}`。将该字段 PATCH 为 `null` 即可恢复继承。

完整计划以最近一次成功完整发布为准。如果最近一次完整重建后没有发生刷新，则跳过。两个计划同时到期时，一次完整重建同时满足二者。对于既有画像，若没有以往完整重建的时间记录，首个完整计划可以重建。

工作进程按 `profile.schedule_poll_seconds` 轮询，默认 30 秒；每批最多发现 `profile.schedule_batch_size` 份画像，默认 100。发现范围包括此前没有策略或画像状态的用户，并按有界批次公平推进，跳过已暂停的画像和非活跃用户。首次自动创建画像需要合格的记忆或画像数据。计划时间表示有资格开始，并非完成期限。计时器不取消运行中的显式任务。`pending_mode` 仅供展示：接收任务时会根据当前生效策略和输入重新计算应执行的工作，旧待处理状态不能覆盖已修改或关闭的策略。

自动刷新间隔以最近一次接收或成功发布为基准，显式刷新可跳过该间隔。画像终止失败会暂停自动刷新，成功显式刷新后恢复。配置修改不会清除暂停状态或未解决的服务商结果。自动生成等待未完成的前置输入。洞察终止失败仍计入覆盖状态，画像可使用合格证据继续刷新。刷新失败时，只要旧画像的支持仍然合格，即可继续读取旧内容。关闭画像功能会停止自动扫描并拒绝画像 API 操作。

### 引用反馈

宿主可以[上报最终回答中的记忆引用](api.md#上报记忆引用)。使用默认指令的内置 `user` 画像刷新时，最后一条入选的事实或洞察可由语义排序中的下一条替换。候选项必须符合相同的预算，余弦距离差不超过 0.01，且至少有两条不同的有效召回记录上报引用。双方计数各自最多按三次计算，只有候选项计数更高才替换。生成模型仍需根据证据判断哪些内容应写入画像。

增量刷新只在新增、变化或待处理的证据中应用此规则。引用本身不会触发刷新，也不改变命名画像、自定义指令、精确画像资料或临时生成。普通召回和读取画像均不计引用。

OAM 刷新默认用户画像时会自动使用符合条件的引用报告。三个插件均默认开启引用上报。要关闭上报，请在 [OpenClaw](../../integrations/openclaw/README_CN.md) 中设置 `reportMemoryCitations: false`，在 [DeepSeek Harness](../../integrations/dsh/README_CN.md) 中设置 `OAM_DSH_REPORT_MEMORY_CITATIONS=false`，或在 [Hermes](../../integrations/hermes/README_CN.md) 中设置 `OAM_HERMES_REPORT_MEMORY_CITATIONS=false`。开启上报后，插件会要求助手在最终回答中标记引用的记忆，例如用 `[OAM:2]` 表示第 2 项。引用报告只发送召回追踪 ID 和被引用的记忆单元 ID。对话采集单独处理。

### 结构化输出

需要由程序读取结果时，可在自定义指令中配合使用 `response_schema`。对已有画像调用 `POST /v1/users/lin/profiles/events/refresh`，或对一次性请求调用 `POST /v1/users/lin/profile/generate`，均可使用以下请求体。

```json
{
  "instruction": "List upcoming events supported by the evidence.",
  "response_schema": {
    "type": "object",
    "required": ["events"],
    "properties": {
      "events": {
        "type": "array",
        "items": {
          "type": "object",
          "required": ["topic"],
          "properties": {"topic": {"type": "string", "minLength": 1}}
        }
      }
    }
  }
}
```

OAM 用原始指令检索证据，在生成请求中附带结构定义，并在返回或发布前逐项校验。结构定义占用总输入预算，无需第二次模型抽取。成功结果包含对象 `structured_output` 和同一份 JSON 序列化得到的 `content` 字符串，证据引用单独返回。

1. 使用 `POST /profiles` 注册时可同时提供名称或 ID、指令和结构定义。具名画像和默认画像的刷新接口都能设置或替换结构定义。省略该字段会沿用已保存的定义，适用于手动刷新、自动刷新和更换指令。发送 `"response_schema": null` 只清除结构定义。重置指令会同时清除两者。一次性生成不会保存这两项。
2. 刷新被接收后，先核对操作结果，再读取画像。结构定义变更会触发重新生成。输入未变时，响应直接包含已有结构化结果。刷新失败会保留仍符合证据要求的上一版，使用前应核对操作状态和业务批次 ID。结构定义变更后，旧正文不会以新定义的 `structured_output` 返回。正文不可见或超出读取预算时也会省略该字段。
3. 缺少 `events[0].topic` 会导致生成文档校验失败。带结构定义的刷新会在 `retry.max_attempts` 范围内自动重试格式错误或不符合结构定义的生成文档（默认总共四次尝试：首次及最多三次重试）。每次重试都是同一操作下的独立持久化尝试，并会重新核对当前输入、租约和策略；每次尝试都使用既有的 `profile.attempt_timeout_seconds` 调用超时。重试期间操作保持处理中，并在 `stage_state.retry_count` 和 `stage_state.last_retry_error` 中记录重试次数与最近失败；符合证据要求的上一版及其结构化结果继续可读。尝试次数用尽后刷新失败，读取画像时 `refresh_operation.error_detail` 给出最后一次失败的缺失字段路径。生成的 JSON 包含重复键时同样会校验失败，并提示键重复。重试请重新提交刷新请求。没有合格证据、取消或租约过期等确定性失败不会重试。一次性生成只调用一次模型，结果校验失败时返回 `502 ProfileGenerationUnavailable`。示例允许空事件数组。必填字符串仍可为空，除非设置了 `minLength`。业务规则仍由调用方校验。

支持 JSON Schema 2020-12 的子集，根节点必须声明 `"type": "object"`，最多嵌套 32 层。支持 `type`、`properties`、`required`、布尔型 `additionalProperties`、`items`、`minItems`、`maxItems`、`minLength`、`maxLength`、`minimum`、`maximum`、`enum`、`const`、`title` 和 `description`。非法结构定义及 `$ref`、`pattern` 等不支持的关键字在生成前返回 `422`。

### 画像历史

具备 `memory:read` 权限时，可通过 `GET /v1/users/lin/profile/history` 读取默认画像历史，或通过 `GET /v1/users/lin/profiles/work/history` 读取具名画像历史。读取不调用模型。版本 3 替代版本 2 后，历史列表从版本 2 开始，版本 3 仍通过普通画像接口读取。无变化的刷新、失败的刷新和临时生成均不增加版本。

每条记录包含 `profile_revision`、`previous_content`、当时的 `instruction` 和 `references`。`updated_at` 表示该版本的发布时间，`changed_at` 表示它被下一版替代的时间。早期记录的时间可能为空。正文超出 `profile.max_response_tokens` 时，记录中的正文为 null，引用列表为空，`omitted` 标明预算原因。

响应包含 `items`、`policy_epoch` 和 `next_after`。每页最多检查 `limit` 个历史版本，默认 20，范围 1–50。即使某页没有记录，也要将 `next_after` 作为下一页的 `after`，直到它为 null。OAM 会跳过已清除或依据已失效的画像。移除记忆或洞察会使该用户此前的全部画像版本失效。删除具名画像会清除其历史。

要在源码目录下载历史画像，请按[快速入门](quickstart.md)设置 `OAM_BASE_URL`，需要认证时再设置 `OAM_USER_API_KEY`。运行 `uv run python tools/get_user_profile_history.py lin` 下载默认画像，追加 `--profile-id work` 可下载具名画像。[导出工具](../../tools/get_user_profile_history.py)每次在 `./tmp/` 下新建目录，用替代时间和版本号命名文件。如果正文是一个 JSON 对象，工具会去掉可选的 Markdown 标题和代码围栏，将对象原样保存为 `.json`，保留格式错误。其他正文保存为 `.md`。请妥善保管下载文件，服务端后续删除操作无法清除本地副本。

## 2. 临时生成自定义画像

`POST /v1/users/{user_id}/profile/generate` 需要 `memory:read`，请求体须包含非空的 `instruction`。同步成功响应为 `200` 并带有 `Cache-Control: no-store`。

```json
{"instruction":"Summarize the user's professional background, work preferences, and current projects."}
```

响应包含 `content`、`references`、`selection_coverage`（`selected`、`unexamined`、`budget_omitted`）、`usage`、`embedding_usage` 和 `generation_calls`。生成用量将服务商报告的推理 tokens 计入输出，向量用量单独报告。服务商未报告则为未知。模型适配器会校验生成的结束状态，响应不暴露 finish reason 字段。

完整指令直接用于选择合格的 L1 事实、L2 洞察和适用的精确画像资料。回复聚焦于指定主题，引用相关证据，并在证据只能回答部分问题时说明局限。文档证据资源不参与生成。引用指向支持回复的事实、洞察及精确画像资料。正文使用数字引用标记时须与返回的引用对应。自定义 JSON 可以只使用单独的引用列表。覆盖字段统计符合条件的 L1/L2 证据：`selected` 是已装入生成输入的条目数，`unexamined` 是有界排序选择之外的条目数，`budget_omitted` 是因输入预算省略的已排序条目数。这些计数不含精确画像资料，也不证明回答完整或来源索引已就绪。

OAM 不持久化自定义画像、指令、生成正文、操作结果或内容缓存。已保存的个人画像保持原样。请求及模型记账可记录标识、状态、数量、耗时和用量，但不保留自定义内容。服务商侧保留由所用服务和运维策略决定。是否保存返回文本由调用方决定。

证据选择、生成和校验共用 `profile.attempt_timeout_seconds`，并使用既有画像输入与输出限制。远程调用前结束事务。即使部分输入仍在处理或处理失败，生成仍可使用当前符合条件的证据。没有符合条件的证据时，若存在未完成的输入，则返回 `409 ProfileInputsNotReady`，否则返回 `422 InvalidRequest`。索引和重试由独立流程处理。返回前再次核对当前证据、索引代次、策略与凭据授权。服务商或输出失败返回 `502 ProfileGenerationUnavailable`，证据变化返回 `409 ProfileGenerationChanged`，超过模型或请求期限返回 `504 ProfileGenerationDeadlineExceeded`。异常不保存部分正文。调用方断开连接后，已发出的同步模型请求可能运行到限定超时。

## 3. 部署

启用结构化输出前，先等待已接收的任务完成，并停止所有旧版 API 和工作进程（包括内嵌工作进程）。应用迁移 0070 后，统一启动新版实例。旧版工作进程无法按指定的结构定义校验刷新结果。

启动升级后的 API 和工作进程前，先应用全部待处理迁移。迁移 0045 为每份持久化画像分别记录调度状态与发布时间。直接从 v0.2.1 升级时，迁移 0046 将用户已配置的策略转为用户级覆盖，包括关闭自动刷新与 cron 计划。没有保存策略的用户继承服务器默认值。已应用迁移 0044 或更高版本的实例保留现有设置。多个工作进程共用数据库接收流程和用户锁。

[API 参考](api.md) · [索引与检索](indexing-retrieval.md) · [策略接收](../../src/oam/profiles/scheduling.py) · [自定义生成](../../src/oam/profiles/generation.py) · [画像发布](../../src/oam/profiles/worker.py)
