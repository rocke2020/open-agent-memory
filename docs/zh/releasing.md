# 准备并发布新版本

[English](../releasing.md) · 简体中文

## 概述

产品发布对 Python 发行包、CLI、服务端镜像和 GitHub 源码标签使用同一版本。`pyproject.toml` 定义产品版本，`uv.lock` 记录解析后的发行包。下文以 0.3.0 为例。该版本的发布说明概述变更和升级步骤，并链接到发布产物与验证记录。发布维护者授权的版本前，先准备并验证当前源码及其构建产物。[v0.3.0 发布说明（英文）](../releases/0.3.0.md)

接入包使用独立版本号。客户端变更时构建有版本号的新归档，未变更时复用既有归档。GitHub Release 归档可以直接安装，npm 发布是独立渠道。保留既往的产品标签、镜像和发布记录。

## 1. 审阅发布说明和文档

为 `pyproject.toml` 中的每个新产品版本编写一份发布记录 `docs/releases/<version>.md`。在 `## Changes` 中说明用户可见的变化和已知限制。如果用户需要执行迁移、配置或兼容性操作，加入 `## Upgrade`。将 **Changes** 和已有的 **Upgrade** 用作 GitHub Release 说明。[首次发布说明（英文）](../releases/0.0.1.md)

对照上一个产品标签，更新受影响的文档和翻译。在构建或发布前，以上一产品版本为基线检查发布说明。例如，可用以下命令对照 v0.2.1 检查 0.3.0 的发布说明。

```bash
python tools/check_release_docs.py --base v0.2.1 --require-version-change
```

产品版本变更时，检查器要求填写 `## Changes`。拉取请求使用其基线提交。`main` 和候选版本构建使用当前提交可追溯的最新产品标签。产品标签必须与 `pyproject.toml` 中的版本一致，且版本应区别于上一版。维护者负责审阅发布说明及受影响的文档。插件发布使用各自的版本和发布说明。

## 2. 验证当前源码与升级

运行仓库检查并测试每个集成包。

```bash
uv sync --locked
uv run pytest -q
uv run ruff check .
uv run ruff format --check .
uv run mypy src tests
npm --prefix integrations/openclaw ci
npm --prefix integrations/openclaw test
npm --prefix integrations/mcp ci
npm --prefix integrations/mcp test
npm --prefix integrations/dsh test
```

缺少显式隔离的基础设施时，默认 pytest 运行可能跳过数据库或浏览器用例。分别记录实际执行和跳过的检查。0.2.0 的升级验证应将迁移 0038 和 0039 应用到隔离的 v0.1.0 数据库，并确认可继续使用现有索引。按[变更验收标准](acceptance.md#11-v020-变更验收)验证画像策略和自定义生成、共享洞察窗口及召回覆盖参数。

针对 v0.3.0，先在含有现存数据的隔离 v0.2.1 数据库上应用迁移 0041–0051，再启动升级后的 API 与工作进程副本。按 [v0.3.0 变更验收](acceptance.md#13-v030-变更验收)验证两种会话窗口策略、命名画像、反思、资源/PDF 召回、恢复和管理功能。确认旧证据、索引及默认画像无需重建即可读取。将迁移和实际用户路径结果与默认测试结果分别记录。

针对 v0.3.1，在含有现存数据的隔离 v0.3.0 数据库上应用迁移 0052–0057，并按 [v0.3.1 变更验收](acceptance.md#14-v031-变更验收)验证。分别记录客户端归档和实际接入结果。

针对 v0.3.2，在含有现存数据的隔离 v0.3.1 数据库上应用迁移 0058–0060，并运行[变更验收](acceptance.md#15-v032-变更验收)。验证标准镜像的用户密钥访问和独立镜像的两种启动模式。

针对 v0.3.3，沿用已有数据的 v0.3.2 数据库及 0060 模式，并运行[变更验收](acceptance.md#16-v033-变更验收)。

针对 v0.3.5，先检查认证配置并让旧插件发送完队列中的对话。停止旧版写入进程，在含有现存数据的隔离 v0.3.4 数据库上执行迁移 0063–0066。按照[变更验收](acceptance.md#18-v035-变更验收)核对已有引用、集合检索设置和定时报告。

针对 v0.3.9，在已有数据的 v0.3.8 数据库上保留 0070 版结构，执行[变更验收](acceptance.md#22-v039-变更验收)。先发布服务端，再单独发布 DSH 和 OpenClaw 插件。

针对 v0.3.8，保留 v0.3.7 数据卷和 0070 版数据库结构，执行[变更验收](acceptance.md#21-v038-变更验收)。先发布服务端，再发布 DSH 和 OpenClaw。

针对 v0.3.7，在已有数据的隔离 v0.3.6 数据库上执行迁移 0068–0070。按照[变更验收](acceptance.md#20-v037-变更验收)检查文档引用、资料库默认值、画像输出和查看器。先发布服务端，再发布配套插件。

针对 v0.3.6，保持嵌入维度不变，在含有现存数据的隔离 v0.3.5 数据库上执行迁移 0067。按照[变更验收](acceptance.md#19-v036-变更验收)检查引用、轻量索引、向量检索、Inspector 登录和插件投递。

针对 v0.3.4，停止旧版写入进程，在含有现存数据的隔离 v0.3.3 数据库上运行候选版的 `oam migrate`。按照[变更验收](acceptance.md#17-v034-变更验收)检查迁移 0061 和 0062、多语言召回及 Inspector。

针对 v0.2.1，执行[变更验收](acceptance.md#12-v021-变更验收)，并在已有索引的数据上验证[迁移 0040 升级](operations.md#3-初始化与凭据)。历史版本 v0.1.0 使用[对应标签的验收标准（英文）](https://github.com/rocke2020/open-agent-memory/blob/v0.1.0/docs/acceptance.md#10-v010-changed-surface-checks)和[升级说明（英文）](../releases/0.1.0.md#upgrade)。

发布检查只使用本次任务专用的 PostgreSQL/pgvector 实例和合成用户，避开持久保存的个人和评测数据库。保留历史基准证据，发布冒烟测试与重新执行 LME-500 或 BEAM-10M 是各自独立的工作。[验收标准](acceptance.md)和该版本的发布记录说明实际测量的范围与尚存限制。

## 3. 准备发布产物

从通过验证的源码构建 Python 发行包及两种支持架构的容器镜像。构建新版本时，使用拟发布版本替换示例中的 `0.3.0` 镜像标签。

```bash
uv build
mkdir -p dist/plugins
docker buildx build --platform linux/arm64 --load -t oam:0.3.0-arm64 .
docker buildx build --platform linux/amd64 --load -t oam:0.3.0-amd64 .
```

安装接入包的构建依赖后，从已验证源码打包有变更的客户端。v0.3.0 将有变更的 OpenClaw 和 DSH 客户端打包为 0.3.0；未变更的 MCP 归档按其独立的已发布版本复用并验证。

```bash
npm pack ./integrations/openclaw --pack-destination dist/plugins
npm pack ./integrations/dsh --pack-destination dist/plugins
```

记录源码提交、归档校验和、原生与模拟环境分别执行的检查，以及不可变镜像标识。发布后的注册表摘要须独立于本地镜像 ID 验证。检查已安装的 Python 和 CLI 元数据，以及打包后的配置、迁移和 Inspector 静态资源。通过隔离的候选镜像验证经过授权的 API 输入、就绪状态、带引用的召回、画像和洞察及召回的变更，以及相关集成在原生环境中的运行路径。约束提供商调用规模，将实际用量和失败记录与确定性测试结果分别保存。

显式运行的 `tests/release/verify_candidate.py` 命令使用[部署指南](../../deploy/docker/README_CN.md#发布验证配置)中有界的合成覆盖配置。明确配置隔离的端点、根密钥及私有输出目录。公开产物中不得包含凭据、模型原始响应或私有用户内容。

## 4. 发布已验证的产品

提交已验证的源码后，在该确切提交上创建带注释的新产品标签，并以上一产品发布为基线检查发布说明。保留现有标签。根据新标签制作源码归档，并为已审阅的发行包、源码归档和插件归档计算校验和。将产物及脱敏的验证证据附加至 GitHub Release，并使用步骤 1 准备的发布说明。

从同一份源码发布多架构镜像。以下是 0.3.0 的标签示例。发布新版本时，使用目标版本对应的确切版本标签和滚动别名。

```bash
docker buildx build --platform linux/amd64,linux/arm64 \
  -t ghcr.io/rocke2020/open-agent-memory:0.3.0 \
  -t ghcr.io/rocke2020/open-agent-memory:v0.3.0 \
  -t ghcr.io/rocke2020/open-agent-memory:0.3 \
  -t ghcr.io/rocke2020/open-agent-memory:0 \
  -t ghcr.io/rocke2020/open-agent-memory:latest --push .
```

确认确切版本标签和滚动别名均解析到已发布、已审阅的镜像清单。未变更的客户端继续下载并验证既有归档。已发布的 npm 版本保持不变。分别报告 GitHub 源码与镜像发布结果，以及任何单独的集成包发布结果。

以已验证的 `open-agent-memory` 多架构镜像摘要为基础构建 `open-agent-memory-standalone`。构建 `deploy/standalone/Dockerfile` 时，通过 `--build-arg OAM_IMAGE=...` 传入该镜像引用。对每个架构的候选镜像测试两种模式。运行 `uv run python tests/release/verify_standalone.py IMAGE --no-auth` 验证新独立部署的默认行为，再运行 `uv run python tests/release/verify_standalone.py IMAGE` 验证密钥模式。将已验证的独立镜像发布到 `ghcr.io/rocke2020/oam-standalone`，使用相同的版本标签，并单独验证其公开摘要。

## 5. 检查公开下载

在两个支持的架构上按摘要匿名拉取发布镜像，再通过隔离部署验证启动、迁移、授权读写、带引用的召回和 Inspector 静态资源。匿名下载 GitHub 上的源码、发行包、插件归档及校验和，并与已审阅的字节内容比较。根据已打标签的代码树验证源码归档，根据集成包各自的已发布版本验证插件归档。明确记录仍未执行的原生环境或恢复检查。公开下载验收需要实际下载，上传成功和本地构建结果分别只覆盖各自的环节。
