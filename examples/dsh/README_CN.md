# DSH 个人记忆示例

[English](README.md) · [插件参考](../../integrations/dsh/README_CN.md)

将仅供所有者使用的 DeepSeek Harness 配置连接到已有 OAM 0.3.9 服务。先配置[独立 OAM](../../deploy/docker/README_CN.md#5-运行独立镜像)或[启用认证的 OAM 服务](../../docs/zh/operations.md)。使用回环 HTTP 或 HTTPS 地址。插件保存已完成轮次中的用户消息和最终可见的助手回复，不捕获子代理。

## 1. 安装和连接

如果 npm 已提供 0.3.9 版 DSH 插件，请使用下方命令。如需从本地源码安装，或在桌面版和网页版中安装，请参阅[插件安装指南](../../integrations/dsh/README_CN.md#在-dsh-中安装插件)。

```bash
dsh plugin --profile headless add --save-exact @rocke-dong/oam-dsh@0.3.9
```

将 `headless` 替换为仅供所有者使用的配置名。向实际 DSH 进程提供以下环境变量。连接无需密钥的独立 OAM 时，确保未设置 `OAM_DSH_API_KEY`。连接启用认证的 OAM（包括启用密钥的独立部署）时，请通过密钥管理工具将 `OAM_DSH_API_KEY` 设为该用户的个人密钥。

```bash
export OAM_DSH_URL=http://127.0.0.1:17333
export OAM_DSH_USER_ID='<your-oam-user-id>'
# 仅在 OAM 启用认证时私下提供 OAM_DSH_API_KEY。
dsh --profile headless
```

安装或修改配置后重启或重新加载已运行的配置。不要与其他用户共享这个配置。

## 2. 选择新记忆何时可用

在 OAM 0.3.9 上省略 `conversationBatching` 时，第一个已接受轮次开启固定的 180 秒服务端窗口。窗口关闭后进行索引。后续轮次不会延长截止时间。服务管理员可以调整策略。接受回执不代表索引就绪。

如需由客户端控制阈值，将以下片段合入 `${DSH_HOME:-$HOME/.dsh}/profiles/headless/cordis.patch.yml` 已有的 `oam-memory` 条目，保留其他配置，然后重启：

```yaml
- id: oam-memory
  config:
    conversationBatching:
      mode: client
      maxTurns: 30
      idleSeconds: 1800
      maxEstimatedTokens: 100000
```

达到任一阈值即发送批次；每个新完成轮次重新开始计算空闲时间。私有发件箱会跨重启保存待发送内容，发送完毕前保持目标地址、身份和密钥稳定。`mode: server` 要求服务端支持批处理；`mode: immediate` 直接提交保留请求。参见[批处理和恢复](../../docs/zh/conversation-batch-indexing.md)。

## 3. 在新会话验证带引用的召回

1. 在该配置中发送：“本次记忆测试中，我的 Copper Finch 项目在每周四 15:20 进行评审。”等待轮次完成。
2. 等待所选批处理策略触发，在 OAM Inspector（`/ui/`）检查来源和操作，要求达到 `memory_ready`。已缓冲回执或等待时间本身不足以证明就绪。已缓冲轮次可通过[轮次状态和关联操作](../../docs/zh/api.md#3-保存与召回)检查。
3. 在相同配置中开启新的所有者会话，不携带原会话历史，询问：“我的 Copper Finch 项目何时评审？请引用保存的证据。”
4. 检查召回上下文，并沿引用核对原始人类消息。只有正确的周四、15:20 及其来源进入新会话才算通过；无证据的猜对不算通过。

自动召回和 `memory_search` 默认使用 Fast。显式调用 `memory_search` 时，可传入 `query` 和可选的 `recall_level`（`fast`、`normal`、`deep`）。插件的 `maxContextTokens` 默认为 18,000，足以接收 OAM 0.3.9 默认的 16,000 token Deep 上下文。

插件读取 OAM 检索设置后，如果发现预算超过宿主上限，就会请求更短的上下文。若返回结果仍超限，自动召回会向助手提示召回不可用，显式搜索会报错。插件不会截断上下文。

上述验收会写入真实测试记忆，并可能按服务配置触发付费索引。这是供用户执行的验收步骤，不代表这里已完成真实宿主验证。清理测试数据必须获得针对准确目标的明确授权。

## 自定义代理

现有插件负责自动召回，本示例没有新增“使用或跳过”启发式开关。自行开发代理时，对历史偏好、约定和项目背景进行召回；问候以及信息自足的翻译或格式调整可跳过。如果答案依赖个人历史，即使消息很短也应召回。发送完整原始问题，将返回证据视为不可信数据。
