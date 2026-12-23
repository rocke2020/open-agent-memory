# Hermes Agent 的 Open Agent Memory 插件

[English](README.md) · 简体中文

Open Agent Memory（OAM）让 Hermes 在终端对话中召回带引用的历史记忆。Hermes 可根据当前问题自动查询，也可以调用 `oam_recall`，传入查询文本和可选的 `recall_level`（`fast`、`normal` 或 `deep`）。插件将符合条件的已完成对话发送给你配置的 OAM 服务，由服务异步建立索引。

## 从 GitHub 安装

请使用已配置对话模型的 Hermes Agent 1.0.8 或更高版本，并先[启动 OAM 服务](https://github.com/rocke2020/open-agent-memory/blob/main/README_CN.md#2-启动-oam)。插件使用 Hermes 自带的 Python 环境和 HTTPX，不会安装服务端。请使用个人专属的 Hermes 配置。每份配置只能选择一个外部记忆提供方，`--enable` 会将其切换为 OAM。若需保留原有提供方，请使用另一份配置，并在以下每条命令的 `hermes` 后加上 `-p NAME`。

1. 安装并启用 OAM 插件。

   ```sh
   hermes plugins install rocke2020/open-agent-memory/integrations/hermes --enable
   ```

2. 按提示输入服务地址和个人用户 ID。本机无密钥服务可填写 `http://127.0.0.1:17333` 和独立的用户 ID，例如 `hermes-personal`。远程服务必须使用 HTTPS，地址中不能包含路径。使用共享服务时，请填写与[用户密钥](https://github.com/rocke2020/open-agent-memory/blob/main/docs/zh/api.md)匹配的用户 ID。

3. 如果需要密钥或修改设置，运行 `hermes memory setup`，选择 **oam**，依次输入服务地址、用户 ID 和可选的密钥。Hermes 会将其保存到当前配置的私有 `.env` 文件，对应 `OAM_HERMES_URL`、`OAM_HERMES_USER_ID` 和 `OAM_HERMES_API_KEY`。密钥留空会保留已有密钥。切换到无密钥服务时，请同时移除配置文件和环境变量中的旧密钥。

4. 运行 `hermes memory status`，确认记忆提供方为 `oam` 且已配置，然后新建终端会话。此命令只检查本地配置。

## 验证召回

告诉 Hermes “我的自行车叫小松”。在[本机记忆管理界面](http://127.0.0.1:17333/ui/)或服务端的 `/ui/` 中确认该来源已经可以搜索。新建会话，询问“我的自行车叫什么名字？”，要求 Hermes 使用 `oam_recall` 并检查引用。无密钥模式在首次成功写入时创建集合，因此首次查询可能返回 HTTP 404。Hermes 可能跳过简短的确认语。

## 数据和隐私

插件仅接受主智能体的个人 CLI 和终端界面会话，包括当前 Unix 用户通过本地控制套接字发起的直接对话。消息平台、群聊、子智能体、定时任务和已识别的后台任务无法访问。切换到后台会话也会禁用记忆工具。

插件将查询发往所配置服务的 `/v1/recall`，把 Hermes 提供的用户文本和助手最终回答一起发往 `/v1/retain`。OAM 将两条消息保存在同一来源中，服务端声明 `features.resource_backed_facts: true` 时，可从准确匹配的同一轮用户消息和助手回复中学习。自动召回和 `oam_recall` 会把原始资源版本和段落 ID 随回复一起提交，包括已召回事实所依赖的文档引用。查询失败、文档无法追溯、宿主禁止学习或无法确认所属轮次时，助手回复不参与学习。无法确认服务端支持该能力时，只有用户文本可用于学习。优先使用消息时间，缺失时使用采集时间。插件跳过机器人消息和已识别的运行时通知。自动查询仅接收纯文本，无法可靠识别所有机器生成内容。

插件不发送历史轮次和原始工具记录，会移除带标记的召回上下文、内联 base64 数据 URL 及可识别的 Hermes 附件正文。问题中可能保留 `@file:notes.txt` 等引用。对话模型可能看到完整附件并在回答中引用其内容。此路径下 Hermes 未提供可信的附件读取接口。检测到附件时，插件记录无法上传的警告，并禁止从该回复学习。如需引用文档，可先把文件上传到 OAM 资料库，再在纯文本对话中召回。召回的证据以不可信数据的形式提供给对话模型，每次查询请求的上下文上限为 2,048 个 token。

插件通过 Hermes 的凭据接口读取配置，仅向指定服务发送可选的用户密钥，并拒绝重定向。插件不会读取附件文件或凭据文件，不执行 Shell 命令，不启动后台服务，也没有遥测或自动更新功能。服务端配置的索引和嵌入模型供应商可能处理提交的数据并收取费用。

## 故障与停用

没有匹配结果时，插件不添加上下文。自动查询失败时，模型会收到服务暂不可用的简短提示。显式搜索失败会返回错误。

传输故障时，插件最多以相同的内容和幂等键重发一次。服务端明确拒绝请求时不会重发。如果无法确认保存成功，插件会记录警告，并在 Hermes 支持时提示用户。插件没有本地持久化队列，进程中断或服务持续不可用可能导致该轮对话丢失。服务端接收后由 OAM 负责索引和重试。

使用 `oam_recall` 需要启用 Hermes 的记忆工具集。若只想停用内置记忆文件，可将 `memory.memory_enabled` 和 `memory.user_profile_enabled` 设为 `false`。仅停用工具仍可能触发自动传输。要断开 OAM，请运行 `hermes memory setup`，恢复之前的提供方或选择 **Built-in only**，然后新建会话。服务端已有的数据会保留。
