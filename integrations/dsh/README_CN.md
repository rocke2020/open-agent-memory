# 在 DeepSeek Harness 中使用 OAM

[中文文档](../../docs/zh/README.md) · [English](README.md)

## 概述

这个个人记忆插件使用 OAM HTTP API 为用户轮次召回带引用的上下文，并在轮次完成后将用户原文与最终可见助手回复一起保存，保留各自角色和时间戳。普通消息默认可用于学习。只在所配置 OAM 用户的所有者可访问的 DSH 配置档（profile）中使用。插件会排除子 Agent。可按下文设置个人记忆，也可连接现有 OAM 服务。

对于已完成且最终回复可用于学习的用户轮次，OAM 保存一条工具角色消息，按顺序记录前 20 次调用，包括重复调用。工具名由 DSH 提供，最多包含 128 个 ASCII 字母、数字、下划线或连字符。每行记录一次调用尝试，可带简短参数，例如 `Tool called: shipment_lookup {"tracking_id":"ZX-001"}`。OAM 按字段名省略 `api_key`、`password` 和 `authorization` 等已识别的凭据字段。参数值最多保留 120 个字符，每行最多保留 8 个字段和 2 KiB。写在 `query` 等普通字段中的秘密仍可能被采集。工具结果和执行状态留在 DSH。该消息使用首个纳入记录的调用时间，放在最终回复之前。如果轮次结束前用户又发了一条消息，只记录最后一条用户输入之后的调用。调度轮次与最终回复不可用于学习的轮次省略工具消息。

插件通过 DSH 消息来源中的调度类型识别定时轮次。成功完成后，只将最终生成的文档及输出时间作为 Evidence Resource 发送到 OAM，不保存任务提示词、定义、投递回执或中间模型及工具步骤，不读取文件或链接产物。插件逐字保留宿主的最终回复，不分类其语义，因此定时任务必须在最终回复中返回实际成品正文。失败、中断、空输出及混有用户输入的调度轮次均跳过。采集失败会写入日志，不加入持久化重试队列。 此路径需要 OAM 用户密钥具有 `resource:write` 权限。

## 在 DSH 网页中设置个人记忆

此流程适用于源码构建版本。请在本人管理的电脑上运行 Docker 和 Compose，并使用仅限本人访问的 DSH 配置。在 DSH 插件管理器中选择从本地目录安装，然后选择此插件文件夹。在个人版镜像发布前，安装者需先在 OAM 仓库根目录运行一次 `docker build --target personal -t ghcr.io/rocke2020/open-agent-memory:0.3.1-personal .`。

1. 打开 **设置 → 个人记忆**，填写 DeepSeek API 密钥，然后选择 **连接**。插件检查密钥并启动 OAM，将数据保存在此配置专用的 Docker 卷中。
2. 在对话中说“我的自行车叫杜松”。此轮完成后，再次打开 **个人记忆**，OAM 默认先收集三分钟的对话轮次，再建立索引。等待页面显示 **记忆已就绪**。
3. 新建对话并问“我的自行车叫什么？”，检查回答能否说出“杜松”并引用之前的对话。

DeepSeek 地址默认为 `https://api.deepseek.com`，可在 **高级设置** 中填写其他地址。生成模型默认为 `deepseek-flash`。镜像内置 multilingual E5-small，默认使用 CPU 在本地生成向量。首次设置时，可在 **高级设置** 中填写其他生成模型 ID 或外部嵌入服务地址。如果嵌入服务需要模型 ID 或密钥，也可单独填写。DeepSeek 密钥仅用于生成请求。DSH 自身的对话模型由 DSH 配置。

## 连接现有 OAM 服务

在 DSH 进程环境中设置 `OAM_DSH_URL`、`OAM_DSH_USER_ID` 和 `OAM_DSH_API_KEY`。请使用 HTTPS 源地址或环回 HTTP 源地址，以及用户级密钥。通过宿主的插件管理器将本包安装到目标 DSH 配置档，然后重启或重新加载该配置档。用户明确要求移除记忆时，模型可以调用 `memory_remove`。

## 会话批处理

客户端与服务端的完整配置见[会话批量索引指南](../../docs/zh/conversation-batch-indexing.md)。

DSH 插件 0.3.2 默认向兼容的 OAM 服务端提交已完成轮次。OAM 从首个轮次接收时起按 180 秒固定窗口聚合，管理员也可以选择阈值策略。连接 OAM 0.2.1 时，插件默认即时提交。如需在客户端聚合，请更新 `$DSH_HOME/profiles/<profile>/cordis.patch.yml` 中的 `oam-memory` 条目，并保留其他设置。下面是客户端模式的默认值。

```yaml
- id: oam-memory
  config:
    conversationBatching:
      mode: client
      maxTurns: 30
      idleSeconds: 1800
      maxEstimatedTokens: 100000
```

客户端模式在任一条件达到阈值时发出当前会话批次。新完成的轮次会重置空闲计时。`DSH_HOME/oam-conversations` 下的私有队列保存待处理消息并重试中断的提交。若到期时 DSH 已停止，会在下次启动时继续提交。待发送的数据处理完毕前，请保持服务器地址和凭证不变。

两种批处理模式下，请求失败后最多重试三次，等待时间依次为 5、10、20 秒。中断的发送也计入次数上限。达到上限且仍未被 OAM 接收时，该会话暂停发送，待发送数据在重启后仍会保留。修复发送故障后，停止使用该队列文件的所有 DSH 实例，在对应的 SQLite 文件中执行 `UPDATE windows SET retry_count=0, retry_at=0 WHERE retry_count=4;`，然后重启 DSH。

将 `mode` 设为 `server` 可强制使用服务端会话接口，设为 `immediate` 则直接发送到 `/v1/retain`。DSH 停止后，OAM 仍可处理服务端已接收的轮次。定时任务观测继续使用独立的采集流程。

## 召回与上下文上限

自动召回和省略 `recall_level` 的 `memory_search` 都使用 `fast`。插件接受 `fast`、`normal` 和 `deep`。Deep 需要 OAM 0.2.1 或其他支持 Deep 的服务版本。OAM 0.3.0 的 Fast、Normal 和 Deep 默认上下文上限分别为 8,000、16,000 和 24,000 token。

若宿主可以容纳默认 Deep 上限下的完整响应，将 `maxContextTokens` 设为至少 24,000。服务端返回的完整上下文必须在插件的 `maxContextTokens`（默认 18,000）范围内。超限时，自动召回会记录警告并省略结果，显式搜索会返回错误。插件不会截断上下文。

## 验证

运行 `npm test` 验证本地 HTTP 交互。实际集成还需完成一次独立的用户轮次，核实 OAM 操作已就绪，并在新的 DSH 会话中验证带引用的召回结果；安装成功或本地测试通过不能证明这条路径已打通。

## 移除记忆

用户明确要求移除时，调用 `memory_remove` 并仅指定 `memory_id` 或 `insight_id` 之一，例如 `{"memory_id":"mem_42"}` 或 `{"insight_id":"ins_7"}`。从对话或 `memory_search` 中确认确切 ID。搜索会把可移除条目的确切 ID 附在其上下文引用编号旁。请求移除时必须使用条目 ID，引用编号只能用来定位条目。目标不明确时先与用户核对。工具始终使用配置中的用户和用户级密钥，需要 OAM 的 `source:delete` 权限，且不向子 Agent 开放。工具发送 `DELETE /v1/users/{user_id}/memories/{memory_id}` 或 `DELETE /v1/users/{user_id}/insights/{insight_id}`。通过校验的 `202` 回执确认该条目已从服务结果中排除。回执中的清理状态与操作 ID 用于追踪独立的存储清理操作。无效请求、请求失败及无效回执都会以工具错误返回。

在已完成的轮次中，如果存在宿主原生的 `memory_remove` 工具调用，或调用了本插件的移除工具，即使移除失败，插件也会保存原始用户文本和时间戳，并标记 `learning_eligible: false`。原始用户文本和最终可见助手回复会一起保存，保留各自角色和时间戳，两者都标记为不可学习；后续普通轮次默认可用于学习。工具输出、推理内容、中断前缀以及失败轮次不采集；没有最终可见助手文本时，仅保存用户消息。宿主明确标记 `command: true` 的轮次也不可学习，用户的 `learning_eligible: false` 标记使整个轮次不可学习；仅助手带此标记时，只排除该助手回复。对于没有调用移除工具的候选项讨论和确认轮次，插件不做分类，也不会根据任意自然语言文本推断移除意图。

当自动召回或 `memory_search` 提供非空上下文且返回项带有结构化的 `origin: evidence` 时，保存的助手回复标记为 `learning_eligible: false`，普通用户消息仍可学习。插件不对任意对话文本做文档分类；通过其他工具获取的文档需要宿主提供不可学习标记。

## 通过发布归档安装

从 [OAM 插件 0.3.2 发布页](https://github.com/rocke2020/open-agent-memory/releases/tag/plugins-v0.3.2)下载 DSH 插件 0.3.2 的归档 `rocke-dong-oam-dsh-0.3.2.tgz` 和 `SHA256SUMS`。先在下载目录校验归档，再执行安装。DSH 可能仍需联网获取配置档的依赖。

```bash
grep '  rocke-dong-oam-dsh-0\.3\.2\.tgz$' SHA256SUMS | shasum -a 256 -c &&
dsh plugin --profile headless add /absolute/path/rocke-dong-oam-dsh-0.3.2.tgz
```

选择你要使用的仅所有者可访问的配置档，将上述三个环境变量提供给该 DSH 进程，并重启此配置档。请保留归档文件，因为配置档的包管理器可能会引用其本地路径。使用 `dsh plugin --profile headless remove @rocke-dong/oam-dsh` 可移除该包。包内含插件入口和配置档补丁，OAM 需另行安装和启动。

## 通过 npm 安装

当 npm 提供 0.3.2 时，使用以下版本固定的安装命令。请选择仅所有者可访问的 DSH 配置档。

```bash
dsh plugin --profile headless add @rocke-dong/oam-dsh@0.3.2
```

安装公开包无需登录 npm。设置上述 OAM 环境变量，然后重启或重新加载该配置档。如果已经安装过本地的旧版 `@rocke2020/oam-dsh`，请先通过同一配置档的插件管理器将其移除，再安装更名后的包。
