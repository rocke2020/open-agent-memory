# OpenClaw 个人记忆示例

[English](README.md) · [插件参考](../../integrations/openclaw/README_CN.md)

将一个指定 OpenClaw 代理的所有者授权本地 WebChat 连接到已有 OAM 0.3.9 服务。先配置[独立 OAM](../../deploy/docker/README_CN.md#5-运行独立镜像)或[启用认证的 OAM 服务](../../docs/zh/operations.md)。

## 1. 安装并选择所有者通道

首次安装时，请核对插件请求的能力。如果 ClawHub 已提供 0.3.9 版插件，请使用下方命令。否则，请[从源码安装](../../integrations/openclaw/README_CN.md#从源码安装)。如需通过 npm 安装或升级已有插件，请参阅[安装或升级指南](../../integrations/openclaw/README_CN.md#安装或升级-openclaw-插件)。

```bash
openclaw plugins install clawhub:@rocke2020/oam-openclaw@0.3.9 --force --accept-capabilities
```

将下列安装目录占位符替换为安装命令报告的路径，并填写已有 OAM 用户 ID。`main` 是 OpenClaw 代理 ID，与 OAM 用户 ID 不同。

```bash
node '<installed-plugin-directory>/setup.mjs' \
  --url http://127.0.0.1:17333 \
  --user-id '<your-oam-user-id>' \
  --agent-id main
openclaw config set plugins.entries.oam-openclaw.config.maxContextTokens 16000 --strict-json
```

配置脚本选择 OAM 记忆槽、禁用 `memory-core`，并为所选代理启用所有者授权本地 WebChat。保留之前的记忆槽和 `memory-core` 状态以便回退。首次配置时，上述命令连接无需密钥的独立 OAM。连接启用认证的 OAM 时，在配置命令中添加 `--key-env OAM_USER_API_KEY`，并通过该变量向 Gateway 进程提供该用户的个人密钥，启用密钥的独立部署也一样。脚本保存 SecretRef 密钥引用。应用配置并检查记忆槽。

```bash
openclaw gateway restart --safe
openclaw config get plugins.slots.memory
```

记忆槽应为 `oam-openclaw`；还需检查运行中 Gateway 的插件状态和日志。读取配置不证明认证或捕获成功。个人 Gateway 应绑定回环地址并启用 token 认证。非所有者、其他代理、隐身、计划任务、内部、子代理和渠道来源轮次均不属于此本地通道；其他渠道需要明确批准的直接会话元组，参见[准入规则](../../integrations/openclaw/README_CN.md#从源码安装)。

## 2. 选择批处理和召回

省略 `conversationBatching` 时，OAM 0.3.9 在第一个已接受轮次开启固定的 180 秒服务端窗口，随后由 worker 索引。后续轮次不会延长截止时间。服务管理员可以调整策略。插件捕获带稳定标识且已完成的用户轮次，并保存可用的最终可见助手回复。

如需改为客户端阈值，执行：

```bash
openclaw config set plugins.entries.oam-openclaw.config.conversationBatching '{"mode":"client","maxTurns":30,"idleSeconds":1800,"maxEstimatedTokens":100000}' --strict-json
openclaw gateway restart --safe
```

达到任一阈值即发送；每个新完成轮次重置空闲计时。私有发件箱跨重启保存待发送内容，发送完毕前保持目标地址、用户、密钥和代理不变。`mode: server` 要求服务端批处理接口，`mode: immediate` 直接提交保留请求。参见[批处理和恢复](../../docs/zh/conversation-batch-indexing.md)。

自动召回以及未指定 `recall_level` 的显式 `memory_search` 均使用 Fast。工具接受 `query` 和可选的 `recall_level`（`fast`、`normal`、`deep`）。上述配置允许接收 OAM 0.3.9 默认的完整 Deep 上下文，上限为 16,000 token。请确保宿主容量足够。插件未配置时的默认上限为 1,024 token。

插件读取 OAM 检索设置后，如果发现预算超过宿主上限，就会请求更短的上下文。若返回结果仍超限，显式搜索会报错，自动召回会在 OpenClaw 提供运行 ID 时向助手提示召回不可用。插件不会截断上下文。

## 3. 验证真实所有者路径

1. 在 `main` 的所有者授权本地 WebChat 中发送：“本次记忆测试中，我的 Copper Finch 项目在每周四 15:20 进行评审。”等待运行成功完成。
2. 等待配置的批处理触发，在 OAM Inspector（`/ui/`）检查来源和操作，要求达到 `memory_ready`。已缓冲回执不代表就绪；可通过[轮次状态和关联操作](../../docs/zh/api.md#3-保存与召回)继续检查。
3. 为相同代理打开新的所有者 WebChat 会话，不携带原聊天历史，询问：“我的 Copper Finch 项目何时评审？请引用保存的证据。”
4. 检查召回上下文，并沿引用核对原始消息。只有正确的周四、15:20 及其来源进入新会话才算通过。安装成功、Gateway 健康或无依据地猜对均不足以通过。

本验收会写入真实测试记忆，并可能按服务配置触发付费索引。真实所有者准入、捕获、索引和带引用召回，仍须执行这些步骤后才能验证。清理测试数据必须获得针对准确目标的明确授权。

## 自定义代理

现有插件负责自动召回，本示例没有新增“使用或跳过”开关。自行开发代理时，对历史偏好、约定和项目背景进行召回；问候以及信息自足的翻译或格式调整可跳过。短消息也可能依赖个人历史。发送完整原始问题，并将记忆证据视为不可信数据。
