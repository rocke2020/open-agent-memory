# 在 OpenClaw 中使用 Open Agent Memory

[English](https://github.com/rocke2020/open-agent-memory/blob/main/integrations/openclaw/README.md)（在线手册）· 离线阅读已安装版本的英文手册，请返回插件概述。

## 概述

此插件将一个 OAM 用户接入所选 OpenClaw Agent 的本地 WebChat 会话和私聊。本地 WebChat 需要所有者授权，私聊需要逐一明确批准。`targetAgentId` 默认是 `main`，独立于 OAM 的 `userId`。安装插件前请先启动 OAM 服务。连接无需密钥的独立 OAM 时，提供服务地址和用户 ID。启用认证后（包括启用密钥的独立部署），请提供该 OAM 用户的个人密钥。请勿将根密钥交给 Gateway。插件提供 Fast 自动召回、采集带标识的已完成用户轮次，以及 `memory_search` 和 `memory_remove` 工具。

## 安装或升级 OpenClaw 插件

更换 API 密钥或移除旧版租户设置（`plugins.entries.oam-openclaw.config.tenantId`）前，请暂停新对话。保持插件和服务按原配置运行，直到所有待发送的对话轮次都出现在原集合中。新配置使用不同的队列，切换前请确认目标集合。

首次从安装源安装时，请从以下两条命令中选择一条。接受能力授权前，请先核对插件及其声明的工具，包括 `memory_present_file`。

```bash
openclaw plugins install clawhub:@rocke2020/oam-openclaw@0.3.10 --force --accept-capabilities
```

```bash
openclaw plugins install npm:@rocke-dong/oam-openclaw@0.3.10 --force --accept-capabilities
```

**升级已锁定版本的 ClawHub 插件时**，`openclaw plugins update oam-openclaw` 会保留原有版本。运行以下命令可明确替换为新版本，并保留原有启用设置。

```bash
openclaw plugins install clawhub:@rocke2020/oam-openclaw@0.3.10 --force --no-enable --accept-capabilities
```

已有 npm 安装可在上方 npm 命令末尾添加 `--no-enable`。如果配置未变，可跳过配置脚本。在运行中 Gateway 的**插件 → 已安装**中确认版本为 0.3.10，然后使用 `memory_search` 查询一条已知事实并核对引用。

也可在控制台打开**插件**页（默认地址为 [http://127.0.0.1:18789/plugins](http://127.0.0.1:18789/plugins)），搜索 `open-agent-memory`，安装 **@rocke2020** 发布的 **Open Agent Memory**。卡片上的绿点表示插件已启用。

首次配置时，将占位符替换为 OpenClaw 报告的安装目录和你的 OAM 用户 ID。示例连接本机无需密钥的 OAM 服务（`http://127.0.0.1:17333`）。如果启用了认证，请在配置命令中添加 `--key-env OAM_USER_API_KEY`，并通过该变量向 Gateway 提供密钥。

```bash
node '<installed-plugin-directory>/setup.mjs' --user-id '<oam-user-id>'
openclaw gateway restart --safe
```

其他参数及已有配置切换到独立 OAM 的方法见[配置与会话准入](#从源码安装)。确认**已安装**列表中出现 **Open Agent Memory**。

## 从源码安装

先启动 OAM。在当前目录安装本地 0.3.10 插件，配置 OAM 地址和用户 ID。以下示例连接无需 Bearer 密钥的独立 OAM。

```bash
npm ci
npm run build
openclaw plugins install . --force --accept-capabilities
npm run setup -- --user-id '<oam-user-id>'
```

默认服务地址是 `http://127.0.0.1:17333`。使用其他地址时传入 `--url`。启用认证时，传入 `--key-env OAM_USER_API_KEY`，通过该变量向 Gateway 提供对应用户的个人密钥。重新运行配置时，省略 `--key-env` 会保留已有密钥或 SecretRef。将已有 OpenClaw 配置切换到无密钥部署后，移除 `plugins.entries.oam-openclaw.config.apiKey` 即可停止发送该凭据。使用 `--agent-id <id>` 可选择 `main` 以外的 Agent。省略时保留已有选择，无已有选择时使用插件默认值 `main`。脚本将经校验的配置一次性写入 OpenClaw，选择 OAM 作为记忆插件，禁用内置的 `memory-core` 条目以避免两个 `memory_search` 工具冲突，并为所选 Agent 启用经所有者授权的本地 WebChat 会话。配置密钥时，脚本保存密钥引用（SecretRef）。运行 `openclaw gateway restart --safe` 应用配置。配置脚本不会启动 OAM 或 Gateway，也不会发送模型请求。

如果已有非空的私聊允许列表，脚本会拒绝配置，以免将已有会话悄悄绑定到其他用户。要使用已批准的私聊，请核对用户范围，再手动设置 `plugins.entries.oam-openclaw.config.allowedDirectConversations`，明确指定渠道、聊天 ID 和发送者 ID。脚本也不会覆盖显式禁用的会话钩子。请保存原有记忆插件槽位配置和 `memory-core` 的启用状态，以便回滚。Gateway 启动后，检查插件在运行中的实际状态。离线检查可以在不解析 SecretRef 的情况下注册模式定义，运行中的 Gateway 才使用解析出的密钥。

首次配置无密钥的独立部署时，请省略 `--key-env`。用户 ID 须适用于单个 URL 路径段。

本地接入支持所选 Agent 的默认 WebChat 会话、Dashboard 和 Responses 会话，以及所有者的其他 WebChat 会话键。OpenClaw 必须识别出调用者是所有者，才会向该本地会话开放两个记忆工具。自动召回需要绑定到当前轮次的工具授权，采集时会再次核对所有者身份和已完成轮次的完整纯文本用户提示。隐私会话、定时、内部、子 Agent、渠道来源、其他 Agent 和非所有者轮次均不走此本地路径。其他渠道必须明确批准一组私聊标识。个人部署时，让 Gateway 绑定到环回地址并启用 token 身份验证。若要新建单独的会话，请在每次 Responses 请求中提供 `user` 值。

## 会话批处理

OpenClaw 插件自 0.3.2 起默认向兼容的 OAM 服务端提交已完成轮次。OAM 从首个轮次接收时起按 180 秒固定窗口聚合，管理员也可以选择阈值策略。连接 OAM 0.2.1 时，插件默认即时提交。如需在客户端聚合，可设置 `plugins.entries.oam-openclaw.config.conversationBatching`。客户端模式默认在累计 30 个已完成轮次、空闲 30 分钟或累计 100,000 个估算 token 时提交，可通过 `maxTurns`、`idleSeconds` 和 `maxEstimatedTokens` 调整。

```bash
openclaw config set plugins.entries.oam-openclaw.config.conversationBatching '{"mode":"client"}' --strict-json
openclaw gateway restart --safe
```

使用 `"mode":"server"` 可强制使用服务端会话接口，`"mode":"immediate"` 则直接发送到 `/v1/retain`。Gateway 离线期间，OAM 仍可处理服务端已接收的轮次。Gateway 将待发送数据保存在私有状态目录，在目标服务、OAM 用户、密钥和 Agent 均相同的情况下，重启后会继续发送。会话批处理沿用现有授权和学习准入规则。

两种批处理模式下，请求失败后最多重试三次，等待时间依次为 5、10、20 秒。中断的发送也计入次数上限。达到上限且仍未被 OAM 接收时，该会话暂停发送，待发送数据在重启后仍会保留。插件会记录恢复提示，并在同一会话下一次允许自动召回时，请助手提醒用户检查连接并按本节步骤恢复。每次运行期间，每个暂停的批次只提醒一次。修复发送故障后，在 Gateway 状态目录的 `oam-openclaw/conversation-batching` 路径下找到对应的 SQLite 队列文件，停止使用该文件的所有 Gateway 实例，执行 `UPDATE windows SET retry_count=0, retry_at=0 WHERE retry_count=4;`，然后重启 Gateway。

## 定时输出 Evidence Resources

将 `plugins.entries.oam-openclaw.config.captureCronJobs` 设为 `true`，可将所选 agent 完成的周期任务故事、新闻及其他最终正文保存为 Evidence Resources。默认关闭，与聊天准入独立；OAM 用户密钥需要 `resource:write` 权限。

```bash
openclaw config set plugins.entries.oam-openclaw.config.captureCronJobs true
openclaw gateway restart
```

安装配置命令会为插件开启会话访问权限。插件将同一次隔离周期任务的 `agent_end` 完整最终回复与 `cron_changed` 结束状态配对。即使必需的渠道投递失败，已完成的回复仍可采集。

使用 0.3.10 插件时，即使任务的最终回复只有完成回执，成功运行生成的完整文档也可以自动保存到资料库，无需逐个配置任务或路径。对于未使用沙箱的智能体，插件检查其本次运行中通过 OpenClaw 内置 `write` 写入的本机文件，支持绝对路径和相对于工作区的路径，按以下优先顺序选择文档。

1. 使用 `memory_present_file` 明确标记的文件。
2. 最终回复中通过 Markdown 本地链接指向、且已确认写入的文档。
3. 如果没有本地文档链接，且本次运行只写入了一份文档，则在确认该文档为本次新建时选用它。自动选择支持的扩展名为 `.md`、`.markdown`、`.mdx`、`.txt`、`.rst` 和 `.adoc`。

插件逐一核对所选文件的内容与写入时记录的 SHA-256 指纹，匹配时才保存正文和写入时间。文件丢失或内容改变时会跳过该文件，完成回执留在 OpenClaw 中。如果没有选中文件，插件保存最终回复。插件不会扫描目录，也不会从 Shell 命令中选择文档。如果任务还会写入草稿，可明确标记成品以便区分。

对于定时任务生成的 Markdown 文件（`.md`、`.markdown`、`.mdx`），插件使用代码块外的第一个一级标题作为资料库标题。若该标题为空或不存在，则使用含扩展名的文件名。其他格式的文件直接使用文件名。是否附带图片不影响标题。

对于选中的 `.md` 和 `.markdown` 文档，OAM 自 0.3.5 起可以在资料库中按原文位置显示 `![图表](figures/chart.png)` 这类相对路径图片。插件会随文上传文档所在目录及其子目录中已存在的配图，包括保留旧时间戳的副本。建议将报告放在专用目录中，以免误传私人图片。插件会跳过绝对路径、指向上级目录的路径、远程网址和文件链接。插件将原文与最多 20 张 PNG、JPEG、GIF 或 WebP 图片一起上传，含正文共计最多 100 MiB。服务端的限制同样适用。没有符合条件的图片时，文档仍会以文本形式保存。如果带图上传返回 HTTP 400、413、415 或 422，插件会记录警告，并使用相同的幂等键尝试保存 Markdown 正文。

标记文件时，先调用 `write`，再用同一绝对路径调用 `memory_present_file`。两次调用可以在同一批次内完成，也可以分步完成。重新写入后需要再次标记。如果宿主确认智能体在最终回复前出错，或调度器报告执行超时及超时所处的阶段，插件仅恢复已成功写入并标记的文件。

已跳过或取消的任务、静默回复以及宿主无法明确判定原因的失败均不采集。任务提示词、执行日志、调度摘要和错误信息保留在 OpenClaw。证据资源不参与 Learned Memory 或 Profile 的生成。

宿主必须提供上述两个钩子与匹配的隔离会话身份。自动选择文档还需要写入结果和智能体工作区信息，已在 OpenClaw 2026.12.10 上验证。插件跳过共享或身份不明的会话。未配对的观测在空闲十分钟后过期，已标记的文件可保留至较长任务结束。插件最多跟踪 128 个会话，停止时清空。启动时无法恢复遗漏的正文。定时上传使用稳定的幂等键，没有持久化队列。网络故障后不会自动重试。接收成功不代表已可检索。开启采集不会授予定时任务个人召回或删除权限，也不会改变既有数据。

## 召回与上下文上限

自动召回和省略 `recall_level` 的 `memory_search` 都使用 `fast`。插件接受 `fast`、`normal` 和 `deep`。OAM 0.3.8 中，Fast、Normal 和 Deep 的默认上下文上限分别为 8,000、12,000 和 16,000 token。

宿主的 `maxContextTokens` 默认为 1,024，最大为 32,768。若宿主有足够空间，可运行 `openclaw config set plugins.entries.oam-openclaw.config.maxContextTokens 16000 --strict-json`。自动召回和显式搜索会在原有超时内最多用一秒读取当前用户的检索设置。只有宿主上限较小时，插件才请求 OAM 缩小上下文。读取设置失败时，OAM 使用自身设置。插件始终检查完整的 `context_tokens`，不会截断引用。

没有匹配项时，自动召回不添加内容。服务不可用、上下文超限，或非空上下文缺少有效的来源条目时，插件只向助手提供召回不可用的提示。显式搜索会返回错误。收到召回异常或发送暂停提示的那一轮，助手回复不参与学习。OpenClaw 未提供可追踪的运行 ID 时，插件会省略提示，避免把相关回复学成记忆。

插件会从召回查询、新采集的对话和工具参数摘要中移除内嵌的 Base64 数据网址，保留说明文字和 Markdown 图片的替代文本。仅包含数据网址的输入不会触发查询或采集。宿主原始对话和定时任务文档保持不变。

## 可选的记忆引用上报

如需在支持此功能的服务端试用引用反馈，将 `plugins.entries.oam-openclaw.config.reportMemoryCitations` 设为 `true`，默认值为 `false`。用户密钥需同时具备 `memory:read` 和 `memory:append` 权限。若最终回答使用了自动召回中标为 `[2]` 的事实或洞察，插件会提示助手在回答中写出 `[OAM:2]`。普通编号 `[2]`、来源标签、原文段落和资源均不计入。

仅当已授权的轮次成功完成，且能唯一对应一次自动召回时，插件才向 `POST /v1/users/{user_id}/memory-citations` 发送追踪 ID 和去重后的引用单元 ID。若重复构建提示或额外调用了 `memory_search`，该轮跳过上报。上报独立于正常对话采集，没有重试队列，不会触发画像刷新，也不会把画像加入提示。

## 响应与证据边界

插件读取响应流时，将解码后的 JSON 响应限制为 1,048,576 个 JavaScript 字符，字节数另设上限，为该值的四倍。响应过大、被拒绝或取消时，会关闭相应的读取器。自动召回和显式搜索共用不可信记忆包裹标记，召回证据中的 `&`、`<` 和 `>` 会先进行转义。这样可防止召回文本闭合该标记。语言模型仍可能受到证据中指令的影响。

## 移除记忆

用户明确要求移除时，调用 `memory_remove`，仅指定一个非空白的 `memory_id` 或 `insight_id`。通过对话或普通搜索确认确切 ID，目标不明确时先与用户核对。用户身份始终由插件配置决定。移除操作针对所配置的用户调用 `DELETE /v1/users/{user_id}/memories/{memory_id}` 或 `DELETE /v1/users/{user_id}/insights/{insight_id}`。使用用户级密钥时，需要 OAM 的 `source:delete` 权限。召回和采集继续使用 POST。通过校验的 `202` 回执确认该条目已从服务结果中排除。工具仅确认已移除条目的类型和 ID。存储清理单独执行，工具结果不包含服务端返回的清理状态和操作 ID。

当最终回复可用于学习时，插件按调用 ID 和工具名称匹配调用与宿主结果，在回复前插入一条工具角色消息，按顺序记录前 20 次匹配的尝试，包括重复调用。例如，`Tool called: shipment_lookup {"tracking_id":"P42"}` 说明查询了哪个包裹。通过分派器调用工具时，从宿主结果中确认目标，从嵌套的调用参数中读取输入。每行最多保留 8 个普通字段，每个值最多 120 个字符，每行最多 2 KiB。插件按字段名省略已识别的凭据字段，包括嵌套的 `api_key` 和 `password`。写在自由文本或 URL 中的秘密仍可能被保存。工具输出和执行状态保留在 OpenClaw 中。如果增加工具记录会超出接入限制，优先保留原始对话消息。

如果最近一个已完成的纯文本用户轮次带有 `command: true` 或 `learning_eligible: false` 标记，是 `memory_remove(memory_id=mem_42)` 或 `memory_remove(insight_id="ins_7")` 之类的明确格式请求，或包含移除工具调用或结果（包括失败的移除尝试），采集时将标记为 `learning_eligible: false`。完整用户文本和时间戳会用同一个根据轮次生成的幂等键保存。最终可见助手回复与用户消息一起保存，保留各自真实角色和时间戳，两条消息均继承该轮次的学习资格。若宿主标明助手消息不可学习，插件将保留原文并关闭该消息的学习资格。缺少最终可见回复或其时间戳时仅保存用户消息；工具输出不采集。后续普通消息仍可用于学习。Agent 运行失败或中止时不会触发采集。

当已知当前请求是控制操作或符合明确格式的移除请求时，插件会跳过自动召回。仍可用显式 `memory_search` 查找未知目标。只有当前消息文本与历史中最新的用户消息一致时，才会用那条消息的控制元数据决定是否召回。这能避免旧的控制轮次影响新的普通请求。即使省略了本地自动召回，仍需通过所有者准入检查和纯文本提示精确匹配检查。

未调用移除工具的候选项讨论和确认轮次需要宿主提供控制及学习资格元数据。插件不会根据任意自然语言推断移除意图。对于在 Agent 循环之外处理的命令，OpenClaw 的提示钩子契约并不保证提供这些元数据或轮次完成回调，请在已安装的宿主上验证相应路径。真实宿主上的意图分类、命令投递和 OAM 持久化需要单独验证，本地钩子和 HTTP 测试只覆盖本地路径。

## 对话中的文档证据

服务端声明 `features.resource_backed_facts: true` 时，插件会将自动召回和 `memory_search` 提供的资源版本和段落 ID 随可学习的助手回复一起提交，也包括已召回事实所依赖的文档引用。服务端逐条核验候选事实。服务端能力无法确认、文档无法追溯到当前轮次或查询失败时，相关回复不参与学习。

已授权的私聊还可以把原始文件上传到所配置用户的资料库。请只发送允许该服务存储和处理的文件。用户密钥需要 `resource:write` 权限。入站事件与最终用户消息的账号、渠道、会话、发送者和消息 ID 必须一致。插件仅通过 OpenClaw 的媒体读取接口访问入站媒体目录下的文件。WebChat、引用媒体、远程 URL、聊天中的路径和 MIME 提示均不能单独授权上传。

采集要求有文本提示和已完成的回复。支持 UTF-8 编码的 TXT、Markdown、HTML，以及 PDF、PNG、JPEG、GIF 和 WebP 文件，单个文件不超过 100 MiB，且须符合宿主和服务端限制。插件会等待上传回执。回执丢失时，只用相同的幂等键和原始字节再次提交一次。失败时记录警告，并禁止从该回复学习。服务端接受文件后异步建立索引并核验事实。

## 验证

在本目录运行 `npm test` 和 `npm pack --dry-run`。仅验证包不能证明接入路径受支持；要验证实际接入路径，请向所选 Agent 发送一条实际的已批准私聊消息，或经所有者授权的本地 WebChat 请求。检查 OAM 的保存回执和来源就绪状态，再启动新会话，确认带引用的上下文确实传给了模型。在即时采集模式下，如果 Gateway 在 OAM 接收保存请求前崩溃，该次采集可能丢失。
