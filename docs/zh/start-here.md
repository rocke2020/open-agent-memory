# 第一条有用的记忆

[中文文档](README.md) · [English](../start-here.md)

## 概述

在一个会话中告诉 Agent 你的偏好，再在新会话中请它回忆这项偏好并引用原始会话。使用 DeepSeek Harness（DSH）时，可按 [README 快速开始](../../README_CN.md#快速开始)直接体验。本指南也介绍如何检查原始证据，以及如何通过 HTTP 试用相同流程。

![保存偏好、在新会话召回并检查原始来源的流程](../assets/memory-across-sessions.svg)

## 1. 启动服务

按[快速开始](../../README_CN.md#快速开始)启动无需用户认证的本地独立镜像。镜像包含 PostgreSQL 和 EmbeddingGemma 2。配置生成模型端点后，等待容器通过健康检查。单独运行 PostgreSQL 时，使用 [Docker Compose 指南](../../deploy/docker/README_CN.md#1-准备配置)。

## 2. 选择个人记忆集合

选择一个用户 ID，例如 `dsh-personal`，之后始终使用同一 ID。采用全新默认安装时，在运行 OAM 的可信机器上只需服务地址和用户 ID。首次为该用户保存会话或资源时，对应的集合便会出现。若部署使用共享密钥或用户级密钥，请向客户端提供对应密钥。

## 3. 保存并召回一项偏好

在 DSH 桌面版或网页版中，打开 **插件 → 添加插件**，安装并启用本地检出的 `integrations/dsh` 目录。为 DSH 宿主配置服务 URL 和用户 ID，然后重启 DSH。见 [DSH 连接设置](../../integrations/dsh/README_CN.md#连接现有-oam-服务)。

告诉 DSH「记住，我喜欢吃素食，也喜欢乘火车旅行。」等待该轮对话结束，再为批处理预留约三分钟，另加索引所需时间。打开一个**新会话**，问「我的饮食和出行偏好是什么？」检查答案是否包含两项偏好，并引用之前的会话。

### 试用 HTTP 示例

如果想直接检查 API，请先[准备连接](quickstart.md#1-准备连接)，再[运行 HTTP 示例](quickstart.md#2-运行完整示例)。示例保存偏好 “I prefer vegetarian meals and travelling by train. Please keep my travel plans concise.”，等待记忆和关联就绪，再召回带引用的上下文。

检查 HTTP 返回结果。

1. 操作返回 `status: "succeeded"`，而且 `readiness.memory_ready` 和 `readiness.links_ready` 均为 `true`。任务接收回执只确认请求已接收，仍需检查上述就绪字段。
2. 返回的 `context` 支持素食、乘火车旅行和行程简洁三项偏好。抽取文字可能有差异，请对照原始消息核对含义。
3. 至少一个返回项包含来源引用。在 Inspector 中打开对应证据，阅读原文。

初次召回会立即返回已就绪的记忆。延迟生成洞察和生成用户画像是独立功能，见[索引与检索](indexing-retrieval.md)。

## 4. 检查 OAM 记住的内容

打开 `http://127.0.0.1:17333/ui/`。默认独立部署中，选择与保存内容时所用用户 ID 对应的集合。启用共享密钥时，先输入密钥解锁集合。使用用户级密钥的部署需要填写用户 ID 和密钥。在 **Retrieve（检索）** 输入 “What are my travel and food preferences?”，选中一条返回记忆，并与 **Source messages（来源消息）** 对照。Inspector 在此处只召回证据。

![OAM 0.3.5 Inspector 展示素食偏好、高亮的引用片段和原始消息](../assets/inspect-memory.png)

[OAM 0.3.5 的 21 秒操作演示](../assets/cited-recall-demo.gif)使用合成数据。[搜索“Food”](../assets/cited-recall-demo.png)返回了四条结果。选中第一条后，**Cited evidence（引用证据）** 会高亮显示“I prefer vegetarian meals”。最后 5 秒展示了**资料库**里的一份报告，图表就嵌在正文中。[v0.0.1 的 71 秒录屏](https://github.com/rocke2020/open-agent-memory/releases/download/v0.0.1/oam-v0.0.1-cited-recall-demo.mp4)以两倍速展示了旧版界面，演示时复用了已有索引。

## 5. 在新的 Agent 会话中使用记忆

选择你已有的客户端。下列方式都连接到前面已准备的服务和个人集合，安装客户端包后仍需单独运行 OAM。

| 客户端 | 接入指南 | 记忆如何进入会话 |
| --- | --- | --- |
| Claude Code 或 Cursor（MCP） | [MCP 客户端配置](../../integrations/mcp/README_CN.md#从源码安装) | 工具按需召回证据，MCP 封装不会自动采集所有会话 |
| OpenClaw | [插件安装](../../integrations/openclaw/README_CN.md#从源码安装) | 按配置自动召回和采集符合条件的内容，并提供可显式调用的记忆工具 |
| DeepSeek Harness | [DSH 插件](../../integrations/dsh/README_CN.md#连接现有-oam-服务) | 按宿主规则执行插件召回和采集 |
| 自定义 HTTP Agent | [保存与召回 API](api.md#3-保存与召回) | 应用在回答前召回上下文，回答后保存符合条件的用户输入 |

配置 MCP 后，新建客户端会话，输入 **“Use OAM memory to check my preferences, then suggest a concise weekend travel plan. Cite the evidence you used.”**。不要在该会话中粘贴偏好原文。确认客户端调用了 `memory_recall`，返回证据确实提供给 Agent，回答也符合已保存的偏好。然后在 Inspector 核对引用指向的原始来源。还需要看到实际的召回调用才能确认接入生效，即使答案本身正确。

如果你自己接入 API，请将完整原始查询传给 `/v1/recall`，将返回的 `context` 作为不可信证据提供给模型，并保留答案中的引用。宿主负责回答、总输入预算，以及判断哪些已完成的人工消息允许学习。幂等和操作状态见 [HTTP API](api.md#3-保存与召回)。

## 6. 排查问题

| 现象 | 处理方式 |
| --- | --- |
| 预检失败 | 检查具体模型和协议报错，再核对端点、凭据和容器网络 |
| 个人内容 API 返回 `401` 或 `403` | 核对部署使用的认证模式、客户端用户 ID 及所配置的密钥 |
| 请求已接收但内容未就绪 | 查看现有操作和工作进程日志，继续检查该回执，避免重复提交输入 |
| 召回为空或遗漏某项偏好 | 核对操作就绪状态，查看原文并比较实际查询内容 |
| 客户端找不到 OAM 工具 | 核对客户端配置、MCP 的 Node.js 要求和服务 URL，再重启客户端会话 |
| 回答忽略已保存偏好 | 检查实际召回或工具结果，以及结果是否进入宿主模型输入 |
| 用户画像为空 | 初次召回不会触发画像生成，需要时在 [Inspector 手动刷新](memory-web-ui.md#3-使用各视图) |

运维错误见[运维指南](operations.md)。如需帮助，请在仓库提交 Issue，附上 OAM 与客户端版本、出错步骤、操作或请求 ID，以及脱敏后的报错。不要公开凭据或私人会话原文。合成示例验证成功后，可在实际任务中使用，并在另一个会话中重试，以此判断 OAM 是否能帮助你的 Agent。
