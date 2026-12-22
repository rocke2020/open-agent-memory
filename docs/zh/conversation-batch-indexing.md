# 会话批量索引

[简体中文文档](README.md) · [English](../conversation-batch-indexing.md)

## 概述

会话批量索引让 OAM 在抽取时看到更完整的上下文，例如一轮提出的决定和下一轮说明的原因。能放入同一抽取组的合格段落可以共用一次模型调用，从而减少 L1 抽取调用。实际节省取决于轮次内容和索引上限。

当 OAM 和所用的 DeepSeek Harness（DSH）或 OpenClaw 插件均为 0.3.6 版时，可以在服务端或插件中组批。插件采集已完成轮次中的用户消息和最终可见的助手回复，在组批前移除内嵌的 Base64 数据网址，保留说明文字和 Markdown 图片的替代文本。组批时保留采集到的文本、顺序、时间戳和学习资格。批次关闭且工作进程完成索引后，才能召回新生成的记忆。

## 1. 选择在哪一侧组批

| 插件配置 | 组批位置 | 何时进入索引流程 |
| --- | --- | --- |
| 省略 `conversationBatching`（默认） | 插件检查服务端能力。OAM 0.3.6 将支持的轮次写入 PostgreSQL 并组批。连接 OAM 0.2.1 时，插件逐轮发送普通保存请求。 | 在 OAM 0.3.6 上，从首个接收轮次起计时，默认窗口为 180 秒。 |
| `mode: server` | 由 OAM 在 PostgreSQL 中组批。插件要求服务端支持会话轮次接口。 | 固定窗口到期或达到服务端所选阈值时。 |
| `mode: client` | 插件在本地 SQLite 待发送队列中组批。 | 默认累计 30 个已完成轮次、空闲 30 分钟或累计 100,000 个估算 token，满足任一条件即可提交。 |
| `mode: immediate` | 新轮次直接提交到 `POST /v1/retain`。 | 按普通保存流程接收。已排队的轮次沿用原先的发送策略。 |

固定窗口内的新轮次可以加入当前批次，窗口截止时间保持不变。采用阈值策略时，每次收到新轮次都会重新开始空闲计时。阈值使用本地大小估算，索引模型的输入与生成预算另行生效。两种组批模式下，如果批次超出 OAM 保存请求的消息数或字节限制，可以拆为多个来源，消息顺序保持不变。[配置参考](../../configs/README_CN.md)

## 2. 配置 DSH 和 OpenClaw 客户端

如果此前设置过 `tenantId` 或 `OAM_DSH_TENANT_ID`，升级前请先[排空旧队列并核对集合归属](operations.md#3-初始化与凭据)。如需默认由服务端组批，安装 0.3.6 版插件，连接 OAM 0.3.6，并省略 `conversationBatching`。当插件必须使用会话轮次接口时，显式选择服务端模式。当需要由宿主决定批次等待时间时，选择客户端模式。

在 DSH 中，修改 `$DSH_HOME/profiles/<profile>/cordis.patch.yml` 中已有的 `oam-memory` 条目，保留其他配置，然后重启或重新加载该配置档。

```yaml
- id: oam-memory
  config:
    conversationBatching:
      mode: client
      maxTurns: 30
      idleSeconds: 1800
      maxEstimatedTokens: 100000
```

在 OpenClaw 中，设置插件参数并重启 Gateway。

```bash
openclaw config set plugins.entries.oam-openclaw.config.conversationBatching '{"mode":"client","maxTurns":30,"idleSeconds":1800,"maxEstimatedTokens":100000}' --strict-json
openclaw gateway restart --safe
```

客户端重启后仍会保留待处理轮次。DSH 的待发送队列位于 `$DSH_HOME/oam-conversations`，OpenClaw 的队列位于 Gateway 状态目录下的 `oam-openclaw/conversation-batching`。待发送轮次完成前，请保持目标服务、OAM 用户、凭据和宿主配置一致。

提交失败后，插件分别等待 5、10、20 秒再试。中断的尝试也计入次数。第四次尝试仍失败时，该会话暂停发送，重启后仍保持暂停。下次在同一会话中触发符合条件的自动召回时，插件会请助手提醒你。OpenClaw 需要提供运行 ID 才能发出这条提示。解决提交故障后，可按插件指南恢复发送。[DSH 插件](../../integrations/dsh/README_CN.md#会话批处理) · [OpenClaw 插件](../../integrations/openclaw/README_CN.md#会话批处理)

## 3. 配置 OAM 服务端

使用授权的管理员或运维凭据登录 Inspector。打开**配置**，在 **OAM 配置**页面找到**会话批处理**。也可通过 API 和工作进程共用的运维 YAML 设置基准值。以下配置使用固定 180 秒窗口。

```yaml
ingest:
  conversation_batching:
    enabled: false
    window_seconds: 180
    max_turns: 30
    idle_seconds: 1800
    max_estimated_tokens: 100000
```

将 `enabled` 设为 `true`，或在 Inspector 中选择**使用会话批处理阈值**，即可按上方配置的轮次数、空闲时长和估算 token 组批。已保存的部署级覆盖项优先于 YAML。新建批次时应用当时的设置。OAM 接收轮次后，即使 DSH 或 OpenClaw 离线，工作进程也可以完成索引。[运维设置](api.md#部署级记忆设置)

API 客户端可调用 `POST /v1/users/{user_id}/conversation-turns`，提交会话 ID、有序消息和稳定的 `Idempotency-Key`。收到带 `status: "buffered"` 与 `turn_id` 的 `202` 回执，表示该轮次已持久化。窗口到期或满足阈值后，查询轮次状态。状态为 `materialized` 时，可通过返回的来源 ID 和操作 ID 核对索引是否就绪。验证结果时，召回会话中的一个细节，并通过引用回到原始来源。[HTTP API](api.md#3-保存与召回)
