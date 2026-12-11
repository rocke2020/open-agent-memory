# Agent 基本接入

[English](README.md) · [接入示例](../README_CN.md)

## 概述

本示例使用 Python 标准库为当前问题召回带引用的证据，将证据传给 Agent，并提交已完成的轮次以异步索引。OAM 提供证据，Agent 生成回答。

## 1. 运行

1. 使用 Python 3.11 或更新版本，以及在 `api_key` 模式下运行的 OAM v0.3.3 服务。[创建个人集合和用户密钥](../../docs/zh/api.md#2-管理)。使用该用户密钥读写集合。
2. 配置用户连接并在仓库根目录运行。连接远程 OAM 服务时使用 HTTPS。

```bash
export OAM_BASE_URL=http://127.0.0.1:17333
export OAM_USER_ID=lin
export OAM_USER_KEY='<your user-scoped key>'
python3 examples/basic-usage/example.py
```

3. 将 `demo_answer(user_text, context)` 替换为自己的 Agent 回调。示例打印传入的上下文并返回固定回答。连接的 OAM 服务使用已配置的模型完成召回和索引。

## 2. 轮次边界

`run_turn` 在调用回答回调前，使用当前完整且未经修改的问题执行一次 Fast 召回，包括首轮。将召回的 `context` 作为独立的不可信证据传入，保留引用，并要求 Agent 引用支持回答的证据。本轮工具或模型迭代期间复用同一份上下文，轮次结束后丢弃；切勿将上一问题的上下文带入新话题。

使用**固定请求快捷路径**处理简短、可明确识别且无需个人记忆的通用请求。这类请求已有确定的处理方式，例如直接回应“你好”，将“巴黎天气预报”交给天气工具，或用单位换算工具处理“5 公里是多少英里”。这些路径设置 `recall_needed=False`。实质性或含义不明确的请求默认执行 Fast 召回，包括“我的截止日期呢？”之类的简短个人问题。

回答成功且非空后，通过 `POST /v1/users/{user_id}/conversation-turns` 采集两条原始消息，即使本轮跳过了召回。不要采集注入的召回内容、系统提示或工具原始输出。示例允许从原始用户消息学习，并保守地将生成的助手回答标记为不可学习；学习资格由宿主决定。失败的回答不算已完成轮次。召回和采集失败会返回给调用方；这个小型示例没有回退或重试队列。

使用不透明的会话 ID，并将持久化的事件 ID 用作 `Idempotency-Key`。采集前，在应用已有的事件存储中保存完整的已完成载荷、时间戳和键。投递失败后，用相同的键重发完全相同的载荷；不要重新运行 `run_turn`，也不要生成新的时间戳或回答。重启后继续使用同一会话 ID 和已接受的事件 ID。演示每次运行都创建新会话，并且有意不提供持久化。

## 3. 检查索引就绪

含 `status: buffered` 的 `202` 回执确认轮次已持久化采集。批次关闭并完成索引后，记忆才可搜索。OAM 默认固定窗口为 180 秒，因此下一次演示查询可能早于偏好变得可搜索的时刻。

使用**服务端返回的**轮次 ID 查询 `GET /v1/users/{user_id}/conversation-turns/{turn_id}`。当其 `parts` 返回操作 ID 后，查询 `GET /v1/users/{user_id}/operations/{operation_id}`，并检查每个所需分段中具名的 `readiness` 字段，例如 `memory_ready`。`materialized` 表示来源已获接收，不表示索引已完成。断言偏好可用前，检查失败或部分完成状态以及实际召回证据。参见 [API 契约](../../docs/zh/api.md#会话)。

## 4. 可选的客户端组批

批量索引让 OAM 在同一上下文中看到相关轮次，例如一轮提出的决定和下一轮补充的原因。能放入同一抽取组的合格段落可以共用一次 L1 模型调用，因此组批索引有机会比逐轮索引使用更少的抽取调用。实际次数取决于输入与索引上限。

如果应用已有已完成事件存储，可按时间顺序累积同一会话中数量有界的轮次，并通过一次 `/v1/retain` 会话请求提交。每个轮次只走一条采集路径。应用负责提交前的等待，以及待发送事件的持久化存储。在数量或时间边界以及关闭时发送，并遵守部署公布的限制。

```python
# completed_turns 包含轮次成功完成时保存的完整消息。
messages = [message for turn in completed_turns for message in turn["messages"]]
receipt = client.request(
    "POST",
    "/v1/retain",
    {"user_id": client.user_id, "input_type": "interaction", "messages": messages},
    expected_status=202,
    idempotency_key=saved_batch_id,
)
# 持久化回执，然后只在自己的事件存储中确认这些事件已交付。
# 使用完全相同的已保存批次和键重试；检查 receipt["operation_id"] 的就绪状态。
```

保留每条消息的完整内容、角色、带时区的 `event_time` 和显式 `learning_eligible`。发送前固定批次成员和键。示例不会再增加一层服务端组批，也不实现持久化队列。

## 5. 离线验证

```bash
python3 -m unittest discover -s examples/basic-usage -p 'test_*.py'
```

本地模拟 HTTP 服务检查当前问题的 Fast 召回、采集前带引用的上下文到达回调、用户凭据、稳定的逐轮键、原始消息采集、问候跳过召回以及空回答被拒绝。它不调用模型服务或数据库，也不证明实际 OAM 索引已就绪。

钩子边界参考了 [OpenViking 在修订版 7783a7603 的 Pi 设计](https://github.com/volcengine/OpenViking/blob/7783a7603ca4db583f1cbfd516aa847ab6491844/examples/pi-coding-agent-extension/DESIGN.md)中有用的当前问题召回和完整轮次采集思路。OAM 使用自身的 HTTP 契约；会话接管和归档机制不在本示例范围内。
