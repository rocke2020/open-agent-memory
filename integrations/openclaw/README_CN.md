# 在 OpenClaw 中使用 Open Agent Memory

[中文文档](../../docs/zh/README.md) · [English](README.md)

## 概述

此插件将一个 OAM 用户接入所选 OpenClaw Agent 的本地 WebChat 会话和私聊。本地 WebChat 需要所有者授权，私聊需要逐一明确批准。`targetAgentId` 默认是 `main`，独立于 OAM 的 `userId`。请先在 `api_key` 模式下运行 OAM，并准备用户级密钥。插件提供 Fast 自动召回、采集带标识的已完成用户轮次，以及 `memory_search` 和 `memory_remove` 工具。

## 通过发布归档安装

从 [OAM 插件 0.3.2 发布页](https://github.com/rocke2020/open-agent-memory/releases/tag/plugins-v0.3.2)下载 OpenClaw 插件 0.3.2 的归档 `rocke-dong-oam-openclaw-0.3.2.tgz` 和 `SHA256SUMS`。先在下载目录校验归档，再执行安装。

```bash
grep '  rocke-dong-oam-openclaw-0\.3\.2\.tgz$' SHA256SUMS | shasum -a 256 -c &&
openclaw plugins install ./rocke-dong-oam-openclaw-0.3.2.tgz --force --accept-capabilities
```

安装命令会显示插件目录。用该路径配置已有的 OAM 用户。

```bash
node '<installed-plugin-directory>/setup.mjs' --user-id '<oam-user-id>'
```

启动 Gateway 前，请阅读下文的配置和会话准入规则。卸载时运行 `openclaw plugins uninstall oam-openclaw`，然后恢复原先的记忆插件槽位配置。

## 通过 npm 安装

当 npm 提供 0.3.2 时，使用以下版本固定的安装命令。配置时使用 OpenClaw 显示的安装目录。

```bash
openclaw plugins install npm:@rocke-dong/oam-openclaw@0.3.2 --force --accept-capabilities
node '<installed-plugin-directory>/setup.mjs' --user-id '<oam-user-id>'
```

## 通过 ClawHub 安装

OpenClaw 社区注册表上的包名是 `@rocke2020/oam-openclaw`，宿主插件 ID 是 `oam-openclaw`，npm 包名是 `@rocke-dong/oam-openclaw`。安装前请在社区包页面查看版本和安全扫描状态。本文所述的 0.3.2 包请通过发布归档安装。

```bash
openclaw plugins install clawhub:@rocke2020/oam-openclaw --force --accept-capabilities
node '<installed-plugin-directory>/setup.mjs' --user-id '<oam-user-id>'
```

## 从源码安装

先启动 OAM 并创建用户级密钥，参见[运维指南](../../docs/zh/operations.md)。在当前目录安装插件，然后通过同一配置命令接入既有的 OAM API。

```bash
npm ci
npm run build
openclaw plugins install . --force --accept-capabilities
npm run setup -- --user-id '<oam-user-id>'
```

配置脚本会在终端提示输入缺少的值。默认服务地址是 `http://127.0.0.1:17333`，密钥环境变量是 `OAM_USER_API_KEY`。可以用 `--url` 和 `--key-env` 覆盖这两项，或提供以上三个参数以非交互方式配置。使用 `--agent-id <id>` 可选择 `main` 以外的 Agent。省略时保留已有选择，无已有选择时使用插件默认值 `main`。脚本将经校验的配置一次性写入 OpenClaw，选择 OAM 作为记忆插件，禁用内置的 `memory-core` 条目以避免两个 `memory_search` 工具冲突，并为所选 Agent 启用经所有者授权的本地 WebChat 会话。脚本只保存密钥引用（SecretRef），不会保存凭据值。将密钥环境变量提供给 Gateway，例如放入它的私有环境文件，然后运行 `openclaw gateway restart --safe`。配置脚本不会启动 OAM 或 Gateway，也不会发送模型请求。

如果已有非空的私聊允许列表，脚本会拒绝配置，以免将已有会话悄悄绑定到其他用户。要使用已批准的私聊，请核对用户范围，再手动设置 `plugins.entries.oam-openclaw.config.allowedDirectConversations`，明确指定渠道、聊天 ID 和发送者 ID。脚本也不会覆盖显式禁用的会话钩子。请保存原有记忆插件槽位配置和 `memory-core` 的启用状态，以便回滚。Gateway 启动后，检查插件在运行中的实际状态。离线检查可以在不解析 SecretRef 的情况下注册模式定义，运行中的 Gateway 才使用解析出的密钥。

本地接入支持所选 Agent 的默认 WebChat 会话、Dashboard 和 Responses 会话，以及所有者的其他 WebChat 会话键。OpenClaw 必须识别出调用者是所有者，才会向该本地会话开放两个记忆工具。自动召回需要绑定到当前轮次的工具授权，采集时会再次核对所有者身份和已完成轮次的完整纯文本用户提示。隐私会话、定时、内部、子 Agent、渠道来源、其他 Agent 和非所有者轮次均不走此本地路径。其他渠道必须明确批准一组私聊标识。个人部署时，让 Gateway 绑定到环回地址并启用 token 身份验证。若要新建单独的会话，请在每次 Responses 请求中提供 `user` 值。

## 会话批处理

客户端与服务端的完整配置见[会话批量索引指南](../../docs/zh/conversation-batch-indexing.md)。

OpenClaw 插件 0.3.2 默认向兼容的 OAM 服务端提交已完成轮次。OAM 从首个轮次接收时起按 180 秒固定窗口聚合，管理员也可以选择阈值策略。连接 OAM 0.2.1 时，插件默认即时提交。如需在客户端聚合，可设置 `plugins.entries.oam-openclaw.config.conversationBatching`。客户端模式默认在累计 30 个已完成轮次、空闲 30 分钟或累计 100,000 个估算 token 时提交，可通过 `maxTurns`、`idleSeconds` 和 `maxEstimatedTokens` 调整。

```bash
openclaw config set plugins.entries.oam-openclaw.config.conversationBatching '{"mode":"client"}' --strict-json
openclaw gateway restart --safe
```

使用 `"mode":"server"` 可强制使用服务端会话接口，`"mode":"immediate"` 则直接发送到 `/v1/retain`。Gateway 离线期间，OAM 仍可处理服务端已接收的轮次。Gateway 将待发送数据保存在私有状态目录，在目标服务、OAM 用户、密钥和 Agent 均相同的情况下，重启后会继续发送。会话批处理沿用现有授权和学习准入规则。

两种批处理模式下，请求失败后最多重试三次，等待时间依次为 5、10、20 秒。中断的发送也计入次数上限。达到上限且仍未被 OAM 接收时，该会话暂停发送，待发送数据在重启后仍会保留。修复发送故障后，在 Gateway 状态目录的 `oam-openclaw/conversation-batching` 路径下找到对应的 SQLite 队列文件，停止使用该文件的所有 Gateway 实例，执行 `UPDATE windows SET retry_count=0, retry_at=0 WHERE retry_count=4;`，然后重启 Gateway。

## 定时输出 Evidence Resources

将 `plugins.entries.oam-openclaw.config.captureCronJobs` 设为 `true`，可将所选 agent 完成的周期任务故事、新闻及其他最终正文保存为 Evidence Resources。默认关闭，与聊天准入独立；OAM 用户密钥需要 `resource:write` 权限。

```bash
openclaw config set plugins.entries.oam-openclaw.config.captureCronJobs true
openclaw gateway restart
```

插件使用隔离运行的精确 session 身份，将 `agent_end` 的完整最终助手正文与 `cron_changed` 的成功完成事件关联。文档仅包含完整生成内容和输出时间，不发送提示词、任务定义、运行日志、调度器截断摘要、错误、空回复或静默标记。失败、跳过、抑制或未完整生成的结果不会发送。Evidence Resources 不进入 Learned Memory 或 Profile。

需要宿主同时提供上述钩子与匹配的隔离 cron 运行身份；OpenClaw 2026.12.1 提供该路径。共享或无法确认身份的 session 会跳过，启动协调不会恢复错过的正文。待配对事件最多保留 128 个 session，十分钟过期，插件停止时清理；无持久队列或自动重试。请求使用稳定幂等键并验证接收结果，接收成功不代表已可检索。此选项不授予定时任务个人召回或删除权限，也不删除既有数据。

## 召回与上下文上限

自动召回和省略 `recall_level` 的 `memory_search` 都使用 `fast`。插件接受 `fast`、`normal` 和 `deep`。Deep 需要 OAM 0.2.1 或其他支持 Deep 的服务版本。OAM 0.3.0 的 Fast、Normal 和 Deep 默认上下文上限分别为 8,000、16,000 和 24,000 token。

若 Agent 可以容纳默认 Deep 上限下的完整结果，将 `maxContextTokens` 设为至少 24,000。此宿主上限默认为 1,024，最大值为 32,768。插件用该值检查返回的完整 `context_tokens`，其中包括引用、元数据和原文。超过上限时，自动召回会省略结果，显式搜索则返回错误。宿主在检索结束后验证响应是否满足此上限。

## 响应与证据边界

插件读取响应流时，将解码后的 JSON 响应限制为 1,048,576 个 JavaScript 字符，字节数另设上限，为该值的四倍。响应过大、被拒绝或取消时，会关闭相应的读取器。自动召回和显式搜索共用不可信记忆包裹标记，召回证据中的 `&`、`<` 和 `>` 会先进行转义。这样可防止召回文本闭合该标记。语言模型仍可能受到证据中指令的影响。

## 移除记忆

用户明确要求移除时，调用 `memory_remove`，仅指定一个非空白的 `memory_id` 或 `insight_id`。通过对话或普通搜索确认确切 ID，目标不明确时先与用户核对。用户身份始终由插件配置决定。移除操作使用用户级密钥调用 `DELETE /v1/users/{user_id}/memories/{memory_id}` 或 `DELETE /v1/users/{user_id}/insights/{insight_id}`，需要 OAM 的 `source:delete` 权限。召回和采集继续使用 POST。通过校验的 `202` 回执确认该条目已从服务结果中排除。回执中的清理状态与操作 ID 用于追踪独立的存储清理操作。

当最终回复可用于学习时，插件按调用 ID 和工具名称匹配调用与宿主结果，在回复前插入一条工具角色消息，按顺序记录前 20 次匹配的尝试，包括重复调用。例如，`Tool called: shipment_lookup {"tracking_id":"P42"}` 说明查询了哪个包裹。通过分派器调用工具时，从宿主结果中确认目标，从嵌套的调用参数中读取输入。每行最多保留 8 个普通字段，每个值最多 120 个字符，每行最多 2 KiB。插件按字段名省略已识别的凭据字段，包括嵌套的 `api_key` 和 `password`。写在自由文本或 URL 中的秘密仍可能被保存。工具输出和执行状态保留在 OpenClaw 中。如果增加工具记录会超出接入限制，优先保留原始对话消息。

如果最近一个已完成的纯文本用户轮次带有 `command: true` 或 `learning_eligible: false` 标记，是 `memory_remove(memory_id=mem_42)` 或 `memory_remove(insight_id="ins_7")` 之类的明确格式请求，或包含移除工具调用或结果（包括失败的移除尝试），采集时将标记为 `learning_eligible: false`。完整用户文本和时间戳会用同一个根据轮次生成的幂等键保存。最终可见助手回复与用户消息一起保存，保留各自真实角色和时间戳，两条消息均继承该轮次的学习资格。若助手消息自身标记为不可学习，或当前轮次引用了 OAM 文档证据，则仅保留助手原文并关闭其学习资格。缺少最终可见回复或其时间戳时仅保存用户消息；工具输出不采集。后续普通消息仍可用于学习。Agent 运行失败或中止时不会触发采集。

当已知当前请求是控制操作或符合明确格式的移除请求时，插件会跳过自动召回。仍可用显式 `memory_search` 查找未知目标。只有当前消息文本与历史中最新的用户消息一致时，才会用那条消息的控制元数据决定是否召回。这能避免旧的控制轮次影响新的普通请求。即使省略了本地自动召回，仍需通过所有者准入检查和纯文本提示精确匹配检查。

未调用移除工具的候选项讨论和确认轮次需要宿主提供控制及学习资格元数据。插件不会根据任意自然语言推断移除意图。对于在 Agent 循环之外处理的命令，OpenClaw 的提示钩子契约并不保证提供这些元数据或轮次完成回调，请在已安装的宿主上验证相应路径。真实宿主上的意图分类、命令投递和 OAM 持久化需要单独验证，本地钩子和 HTTP 测试只覆盖本地路径。

## 验证

在本目录运行 `npm test` 和 `npm pack --dry-run`。仅验证包不能证明接入路径受支持；要验证实际接入路径，请向所选 Agent 发送一条实际的已批准私聊消息，或经所有者授权的本地 WebChat 请求。检查 OAM 的保存回执和来源就绪状态，再启动新会话，确认带引用的上下文确实传给了模型。在即时采集模式下，如果 Gateway 在 OAM 接收保存请求前崩溃，该次采集可能丢失。
