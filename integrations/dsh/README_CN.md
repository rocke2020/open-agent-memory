# 在 DeepSeek Harness 中使用 OAM

[中文文档](../../docs/zh/README.md) · [English](README.md)

## 概述

这个个人记忆插件使用 OAM HTTP API 为用户轮次召回带引用的上下文，并在轮次完成后将用户原文与最终可见助手回复一起保存，保留各自角色和时间戳。普通消息默认可用于学习。只在所配置 OAM 用户的所有者可访问的 DSH 配置档（profile）中使用。插件会排除子 Agent。可按下文设置个人记忆，也可连接现有 OAM 服务。

对于已完成且最终回复可用于学习的用户轮次，OAM 保存一条工具角色消息，按顺序记录前 20 次调用，包括重复调用。工具名由 DSH 提供，最多包含 128 个 ASCII 字母、数字、下划线或连字符。每行记录一次调用尝试，可带简短参数，例如 `Tool called: shipment_lookup {"tracking_id":"ZX-001"}`。OAM 按字段名省略 `api_key`、`password` 和 `authorization` 等已识别的凭据字段。参数值最多保留 120 个字符，每行最多保留 8 个字段和 2 KiB。写在 `query` 等普通字段中的秘密仍可能被采集。工具结果和执行状态留在 DSH。该消息使用首个纳入记录的调用时间，放在最终回复之前。如果轮次结束前用户又发了一条消息，只记录最后一条用户输入之后的调用。调度轮次与最终回复不可用于学习的轮次省略工具消息。

定时任务成功完成后，插件将助手的最终回复原文及输出时间保存为证据资源。任务应在最终回复中返回成品正文。使用 OAM 用户级密钥时，需要 `resource:write` 权限。采集失败会写入日志。

### 定时任务出错时恢复成品文件

在 0.3.4 版中，单个定时任务无需逐项配置即可恢复本机文本成品。如果任务本来就需要保存文件，插件会提示智能体在定稿后使用 DSH 的 `present` 工具。智能体可以在同一批工具调用中先执行 `write`，再执行 `present`。成功完成的任务仍保存助手的最终回复。

如果智能体在给出最终回复前出错，插件会逐一检查已展示的文件。只有文件当前的字节与本轮本机 `write` 成功写入的内容一致，才会保存为资源，并使用这次写入的时间。重新写入后需要再次展示。未展示的草稿、本轮未写入的已有文件、仅由 shell 命令创建的文件，都无法通过展示触发恢复。已取消的轮次、混有人类输入的轮次及同时投递多个任务的轮次会跳过文件恢复。

对于写入成品但不调用 `present` 的任务，可以在配置档中指定一个输出路径。在配置档的 `cordis.patch.yml` 中，将任务的调度 ID 和文件的规范绝对路径添加到 `scheduledOutputFiles`。应用下例时，请保留 `oam-memory` 条目中已有的其他设置。文件名中的 `{date}` 会替换为预定执行时刻在 `timeZone` 时区对应的日期。

```yaml
- id: oam-memory
  config:
    scheduledOutputFiles:
      schedule-example:
        path: "/srv/briefings/daily-{date}.md"
        timeZone: "Asia/Shanghai"
```

指定的路径同样需要通过本轮写入和字节核对。如果同一文件已配置且已展示，只保存一份资源。任务提示词和工具日志保留在 DSH。

## 连接现有 OAM 服务

按下文安装插件，在私有配置档中启用插件，并启动 OAM 服务。连接无需 Bearer 密钥的独立 OAM 时，将以下地址和用户 ID 写入 DSH 宿主的环境文件，并确保未设置 `OAM_DSH_API_KEY`。在 macOS 上，环境文件默认为 `~/.dsh/.env`。使用 DSH 网页版时，在运行 Web 服务的机器上配置。修改配置后重启对应配置档。

```dotenv
OAM_DSH_URL=http://127.0.0.1:17333
OAM_DSH_USER_ID=dsh-personal
```

连接以 `auth.mode: dev` 运行且无需密钥的 OAM 时，使用环回地址，将 `OAM_DSH_TENANT_ID` 设为已有租户的 ID（例如已存在的 `default`）。插件会通过身份请求头发送该租户 ID 和 `OAM_DSH_USER_ID`。用户 ID 须适用于单个 URL 路径段。请省略 `OAM_DSH_API_KEY`。连接需要认证的服务时，无需设置租户 ID，将 `OAM_DSH_API_KEY` 设为共享密钥或用户级密钥。服务地址支持 HTTPS 或环回 HTTP。用户明确要求移除记忆时，模型可以调用 `memory_remove`。

## 在 DSH 网页中设置个人记忆

此流程适用于源码构建版本。请在本人管理的电脑上运行 Docker 和 Compose，并使用仅限本人访问的 DSH 配置。在 DSH 插件管理器中选择从本地目录安装，然后选择此插件文件夹。此 DSH 源码安装流程使用本地构建的运行环境，请先在 OAM 仓库根目录运行一次 `docker build --target personal -t ghcr.io/rocke2020/open-agent-memory:0.3.2-personal .`。

1. 打开 **设置 → 个人记忆**，填写 DeepSeek API 密钥，然后选择 **连接**。插件检查密钥并启动 OAM，将数据保存在此配置专用的 Docker 卷中。
2. 在对话中说“我的自行车叫杜松”。此轮完成后，再次打开 **个人记忆**，OAM 默认先收集三分钟的对话轮次，再建立索引。等待页面显示 **记忆已就绪**。
3. 新建对话并问“我的自行车叫什么？”，检查回答能否说出“杜松”并引用之前的对话。

DeepSeek 地址默认为 `https://api.deepseek.com`，可在 **高级设置** 中填写其他地址。生成模型默认为 `deepseek-flash`。镜像内置 multilingual E5-small，默认使用 CPU 在本地生成向量。首次设置时，可在 **高级设置** 中填写其他生成模型 ID 或外部嵌入服务地址。如果嵌入服务需要模型 ID 或密钥，也可单独填写。DeepSeek 密钥仅用于生成请求。DSH 自身的对话模型由 DSH 配置。

## 在 DSH 中安装插件

在运行 DSH 的机器上进入仓库根目录，运行 `realpath integrations/dsh`。首次安装 0.3.4 时，在桌面版或网页版打开 **插件 → 添加插件**，填入输出的目录，安装插件并在所用配置档中启用。

要将已有的网页版插件升级到 0.3.4，请先停止 Web 配置档，再在该机器的仓库根目录运行 `dsh plugin --profile web add --save-exact "file:$(realpath integrations/dsh)"`，然后重启该配置档。桌面版请先在应用菜单的 **管理 dsh 命令…** 中安装或修复应用自带的 CLI。退出桌面版后，用这个 CLI 执行同一条命令，将配置档指定为 `--profile desktop`，然后重新打开应用。此命令升级插件包并保留配置档中的 OAM 设置。

要从 npm 安装 0.3.3，请按以下步骤操作。

1. 在桌面版或网页版的主侧栏，打开 **插件** → **添加插件**。
2. 输入 `@rocke-dong/oam-dsh@0.3.3`，在 **安装源** 中选择 **npm 官方源** 或 **中国大陆镜像源**（`registry.npmmirror.com`）。
3. 点击 **安装**，然后点击 **立即启用**。

要检查召回，请新建对话，让 DSH 使用 `memory_search` 查询之前保存的一条事实，并在工具结果中核对该事实及其来源引用。

## 会话批处理

客户端与服务端的完整配置见[会话批量索引指南](../../docs/zh/conversation-batch-indexing.md)。

DSH 插件自 0.3.2 起默认向兼容的 OAM 服务端提交已完成轮次。OAM 从首个轮次接收时起按 180 秒固定窗口聚合，管理员也可以选择阈值策略。连接 OAM 0.2.1 时，插件默认即时提交。如需在客户端聚合，请更新 `$DSH_HOME/profiles/<profile>/cordis.patch.yml` 中的 `oam-memory` 条目，并保留其他设置。下面是客户端模式的默认值。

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

用户明确要求移除时，调用 `memory_remove` 并仅指定 `memory_id` 或 `insight_id` 之一，例如 `{"memory_id":"mem_42"}` 或 `{"insight_id":"ins_7"}`。从对话或 `memory_search` 中确认确切 ID。搜索会把可移除条目的确切 ID 附在其上下文引用编号旁。请求移除时必须使用条目 ID，引用编号只能用来定位条目。目标不明确时先与用户核对。工具使用配置中的 OAM 用户，且不向子 Agent 开放。使用用户级密钥时，需要 OAM 的 `source:delete` 权限。工具发送 `DELETE /v1/users/{user_id}/memories/{memory_id}` 或 `DELETE /v1/users/{user_id}/insights/{insight_id}`。通过校验的 `202` 回执确认该条目已从服务结果中排除。回执中的清理状态与操作 ID 用于追踪独立的存储清理操作。无效请求、请求失败及无效回执都会以工具错误返回。

在已完成的轮次中，如果存在宿主原生的 `memory_remove` 工具调用，或调用了本插件的移除工具，即使移除失败，插件也会保存原始用户文本和时间戳，并标记 `learning_eligible: false`。原始用户文本和最终可见助手回复会一起保存，保留各自角色和时间戳，两者都标记为不可学习；后续普通轮次默认可用于学习。工具输出、推理内容、中断前缀以及失败轮次不采集；没有最终可见助手文本时，仅保存用户消息。宿主明确标记 `command: true` 的轮次也不可学习，用户的 `learning_eligible: false` 标记使整个轮次不可学习；仅助手带此标记时，只排除该助手回复。对于没有调用移除工具的候选项讨论和确认轮次，插件不做分类，也不会根据任意自然语言文本推断移除意图。

当自动召回或 `memory_search` 提供非空上下文且返回项带有结构化的 `origin: evidence` 时，保存的助手回复标记为 `learning_eligible: false`，普通用户消息仍可学习。插件不对任意对话文本做文档分类；通过其他工具获取的文档需要宿主提供不可学习标记。

## 通过 npm 安装

通过命令行从 npm 安装 0.3.3 时，请选择仅所有者可访问的 DSH 配置档。下面的示例使用 `headless`。

```bash
dsh plugin --profile headless add --save-exact @rocke-dong/oam-dsh@0.3.3
```

安装公开包无需登录 npm。设置上述 OAM 环境变量，然后重启或重新加载该配置档。如果已经安装过本地的旧版 `@rocke2020/oam-dsh`，请先通过同一配置档的插件管理器将其移除，再安装更名后的包。
