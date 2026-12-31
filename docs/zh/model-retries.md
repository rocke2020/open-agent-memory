# 索引期间的模型失败与重试

## 概述

默认情况下，每个持久化索引工作项**总共最多尝试四次**（`retry.max_attempts: 4`），包括首次尝试和最多三次自动重试。工作进程会复用已保存且仍然适用的结果。一次尝试可能包含多次模型调用。

这套规则适用于[索引工作进程](../../src/oam/indexing/store.py)处理的生成、向量化和音频转写等模型调用失败。带结构定义的画像刷新也会在同样的 `retry.max_attempts` 预算（默认总共四次尝试）内自动重试未通过结构化输出校验的生成文档，不增加第二次抽取调用。画像刷新可为符合条件的失败洞察操作发起一次关联重试。每个新工作项都有独立的 `retry.max_attempts` 预算（默认四次尝试）。后续刷新不会继续延长重试链。[画像工作进程](../../src/oam/profiles/worker.py)遇到其他模型失败时仍终止本次刷新；确定性的文档失败、取消、陈旧工作和一次性 `/profile/generate` 不会重试。单独的 [PDF 转换任务](../../src/oam/workers/pdf_conversion.py)失败即停止。搜索、重排和预检不使用索引的尝试次数。

## 1. 工作进程会自动重试吗？

“会”表示只要还有剩余尝试次数，工作进程就会将工作项重新放入队列。OAM 先检查服务商返回的响应，再按任务要求校验可见答案。

| 发生的情况 | 是否自动重试 |
| --- | --- |
| HTTP 429 或任意 HTTP 500–599 | **会** |
| 其他 HTTP 状态错误，包括 400、401、403、404、**408**、409 和 422 | **不会** |
| 任意 `httpx.TransportError`，包括连接错误、等待连接池超时、连接超时、读写超时和 `ModelDispatchUnavailable` | **会**。读取超时时，服务商可能已经处理了请求。 |
| 正常结束，但内容为 null、空字符串或纯空白，包括只有推理过程而没有可见答案的情况（`ModelEmptyContentError`） | **会**。如果归一化后的消息缺少 `content` 字段，必须有非空白的 `reasoning_content`。 |
| 模型接口的 HTTP 状态为成功，但响应体不是合法的 JSON 对象，例如网关返回了 HTML 页面 | **会**。OAM 记录 `ModelEnvelopeError`，未报告的用量保持未知。 |
| 生成响应的外层结构损坏，例如 Chat 的 `choices` 缺失或为空、缺少 `message` 或结束原因、正文字段类型错误，或缺少 `content` 且没有推理文本 | **会**。OAM 记录 `ModelEnvelopeError` 并保留已报告的有效用量。 |
| 服务商明确返回错误、拒答、内容过滤、工具调用、不支持的结束原因或无效的用量数据 | **不会**。这些情况有单独的处理规则。 |
| 服务商返回的外层响应有效，但模型生成的事实、洞察或资源摘要正文无法解析为 JSON 对象 | **会** |
| 缺少事实提取结果标记，`facts` 缺失或不是列表，标记与列表不一致，或记录超出数量限制 | **会**。例如 `{"outcome":"facts","facts":[]}`。 |
| 有效的 `{"outcome":"no_facts","facts":[]}` 或有效的无洞察决策 | **不会**。这是成功结果。 |
| 单条事实或元数据有问题，结果记为 `partial` | **不会**。OAM 保留通过校验的事实及诊断信息。 |
| 洞察结构、操作、目标或支撑证据 ID 无效 | **会** |
| 摘要缺失、类型不是字符串、内容为空白或检测到语言不匹配 | **会**。如果只有标题无效，系统会生成备用标题。 |
| 向量无效、转写结果格式错误、生成预算检查未通过或向量化输入超限 | **不会** |
| 事实提取输入过长或生成以 `length` 结束 | **能拆分时拆分**。OAM 在同一次尝试中处理更小的分组或文本块。无法继续拆分时或其他模型角色遇到长度问题时，不会仅因此重新入队。 |

并发调用中，所有尚未结算的失败都必须已知且符合重试条件。只要有一项不可重试、其他调用结果未确定或有结果未保存，就不会自动重试。尝试次数用尽后也会停止。

相关实现见[响应归一化](../../src/oam/models/protocols.py)、[模型校验](../../src/oam/models/runtime.py)、[事实与洞察校验](../../src/oam/indexing/extraction.py)、[分组拆分](../../src/oam/indexing/grouping.py)和[资源摘要](../../src/oam/workers/index_source.py)。

## 2. 哪一层 JSON 出错了？

对于 Chat Completions 请求，**服务商的外层响应**是整个 HTTP 响应体，**模型的答案**是 `choices[0].message.content` 中的文本。先检查 HTTP 状态码。以下示例均为单次事实提取，HTTP 状态码均为 200，且还有剩余尝试次数。

| 响应体 | OAM 如何判断 | 是否自动重试 |
| --- | --- | --- |
| `<html>Gateway failure</html>` | OAM 无法将外层响应解析为 JSON，抛出 `ModelEnvelopeError`。 | **会** |
| `{"choices":[]}` | JSON 语法正确，但外层响应中没有可读取的候选项。OAM 抛出 `ModelEnvelopeError`。 | **会** |
| `{"choices":[{"finish_reason":"content_filter"}]}` | 服务商明确表示内容被过滤。即使缺少 `message`，也以过滤结果为准。 | **不会** |
| `{"choices":[{"finish_reason":"stop","message":{"content":"No facts found"}}]}` | 外层响应有效，但答案是普通文本。提取器抛出 `ExtractionError`，并标记 `retryable=True`。 | **会** |
| `{"choices":[{"finish_reason":"stop","message":{"content":null,"reasoning_content":"Thinking"}}]}` | 模型正常结束，但只有推理内容，没有可见答案。OAM 抛出 `ModelEmptyContentError`。 | **会** |
| `{"choices":[{"finish_reason":"stop","message":{"content":"{\"outcome\":\"no_facts\",\"facts\":[]}"}}]}` | 模型按规定格式明确表示没有可提取的事实，提取成功。 | **不会** |

## 3. 如何查看操作状态

来源索引工作项重新入队时，操作接口显示 `processing`，并记录 `stage_state.last_retry_error`。最终失败时显示 `partial`。对应的内部操作状态为 `running` 和 `partial_failed`。

带结构定义的画像刷新重新入队无效结构化文档时也显示 `processing`。其 `stage_state` 记录 `retry_count` 和 `last_retry_error`，其中包含失败尝试报告的用量。尝试次数用尽后，操作显示 `partial`，并在 `error_detail` 中给出最后一次失败。每次失败尝试的用量都保留在对应的尝试记录中，操作的 `usage` 报告成功或最后一次尝试，上一版合格画像继续可读。操作的 `stage_state.usage` 仅描述一次尝试；可用 `retry_count` 确定额外生成次数，内部尝试记录保留每次尝试的用量。

诊断字段 `model_failure.retryable` 表示是否符合重放条件。工作进程单独判断是否自动重试。读取超时时，该字段可能为 `false`，工作进程仍会自动重试。普通 `ModelOutputError` 有用量记录时，该字段可能为 `true`，工作进程也不会因此自动重试。

对符合条件的失败或已取消操作[手动重试](api.md)时，系统会创建关联的新操作。如果 API 返回 `409 RetryRequiresReconciliation`，请先核实并登记待确认的尝试结果。
