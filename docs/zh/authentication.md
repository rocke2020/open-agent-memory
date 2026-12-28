# OAM 认证模式

[中文文档](README.md) · [English](../authentication.md)

## 概述

选择认证模式时，先确定谁有权选择记忆集合。一个租户包含一组统一管理的用户。租户中的每位用户都有独立的记忆集合。

| 谁连接 OAM？ | 生效模式 | 谁能打开集合？ |
| --- | --- | --- |
| 只有你在可信的本机上使用 | `none` | 任何能访问 OAM 的人都能列出、读取和修改默认租户中的集合。 |
| 负责用户登录的可信应用 | `shared_key` | 应用持有租户的根密钥，可以选择该租户中的任意用户。个人密钥仍然只能访问对应用户的集合。 |
| 各个用户或其 Agent | `api_key` | 每个客户端都需要匹配的用户 ID 和个人密钥。根密钥用于管理用户和凭据，无法直接读取个人内容。 |

## 1. 查看运行中的服务

`GET /v1/capabilities` 无需密钥。请使用客户端实际连接的地址，通过 `curl` 和 `jq` 读取顶层字段 `auth_mode`。

```bash
OAM_BASE_URL=http://127.0.0.1:17333
curl -fsS "$OAM_BASE_URL/v1/capabilities" | jq -er '.auth_mode'
```

以 `GET /v1/users/lin/resources` 为例。在 `none` 模式下，仅凭路径就能选择 Lin 的集合。在 `shared_key` 模式下，根密钥确定租户，路径指定用户 Lin。在 `api_key` 模式下，请求必须使用 Lin 的个人密钥。即使将路径中的 `lin` 改成 `sam`，Lin 的个人密钥也无法访问 Sam 的数据。

## 2. 配置服务

OAM 启动时根据 YAML 中的 `auth.mode` 和 PostgreSQL 中保存的凭据确定认证模式。YAML 支持 `standalone`、`api_key` 和 `null`。在 YAML 中填写 `none` 或 `shared_key` 会导致配置校验失败。

| `auth.mode` | 未设置根密钥的全新数据库 | 已有活跃根密钥的数据库 |
| --- | --- | --- |
| `standalone`（独立镜像） | `none` | `shared_key` |
| `api_key`（标准镜像和 Compose） | 需要先设置根密钥才能启动 API | `api_key` |
| `null`（从源码运行时的默认值） | `none`，只能绑定环回地址 | `api_key` |

覆盖配置中省略 `auth.mode` 时，会继承镜像或源码中的默认值。全新安装[独立镜像](../../deploy/docker/README_CN.md#5-运行独立镜像)并使用无密钥模式时，请保留默认的 `standalone` 设置，不设置 `OAM_ROOT_API_KEY` 和 `OAM_BOOTSTRAP_OUTPUT`。请用 `-p 127.0.0.1:17333:17333` 将 Docker 端口发布到环回地址。任何能访问该端口的人都能以默认租户中任意用户的身份操作。

若要在独立镜像中要求使用个人密钥，请在部署用的 YAML 文件中加入以下设置。使用内置嵌入模型时，请先复制 [embedding.yaml](../../deploy/standalone/embedding.yaml)，在副本中保留模型配置。将修改后的文件挂载到容器中，并将 `OAM_CONFIG` 设为该文件在容器内的路径。

```yaml
auth:
  mode: api_key
```

启用共享密钥或个人密钥时，请在执行 `oam migrate` 时提供 `OAM_ROOT_API_KEY`，然后重启 API。独立容器启动时会自动执行迁移。要为已有的无密钥集合启用认证，请使用更新后的环境变量和原数据卷重新创建容器。手动执行迁移时，也可以设置 `OAM_BOOTSTRAP_OUTPUT`，指定一个新的私有文件路径来接收自动生成的根密钥。两种方式任选其一，另一个变量保持未设置。

移除环境变量后，已启用密钥的数据库仍要求认证。修改变量值不会轮换已保存的密钥。提供的密钥不匹配、初始化中断，或已启用密钥的数据库缺少活跃根密钥时，服务会拒绝启动。详见[初始化与恢复](operations.md#3-初始化与凭据)。

### 运行期行级安全

三种认证模式下，`database.require_rls` 均默认为 `false`。专用部署可以让迁移、API 和 worker 的队列及内容连接使用同一个 PostgreSQL 管理员登录，此时可以只依赖应用层隔离。PostgreSQL 根据连接的数据库角色执行已安装的行级安全（RLS）策略。无论是否启用启动检查，OAM 都按授权的租户和用户限制请求与任务的数据范围。

设置 `database.require_rls: true` 后，API 和 worker 启动时会核对内容连接是否受强制 RLS 约束。请为迁移使用独立登录，为运行期使用非所有者、`NOSUPERUSER NOBYPASSRLS` 的登录。进程会报告检查结果，并在条件不满足时拒绝启动。

### 单独设置 Inspector 登录密钥

在 `shared_key` 模式下，可信人员可以使用独立的网页访问密钥，通过 Memory Inspector 访问**一个租户中的所有已有集合**。他们可以列出集合、召回记忆，并在各用户获授权的范围内编辑或删除内容。在当前源码构建中，他们还可以通过**新建集合**创建空集合。v0.3.12 发布版不提供此操作。网页会话直接向未知用户 ID 写入内容仍会失败。网页访问密钥不能签发凭据、更改授权或管理部署。如需将 API 访问范围限定为单个用户，请签发个人密钥。

1. 将租户的活跃根密钥 `OAM_ROOT_API_KEY` 保存在服务端。API 用它确定租户并检查管理员是否仍然有效。使用 `openssl rand -hex 24` 单独生成 `OAM_WEB_ACCESS_KEY`，请使用单行随机长密钥，首尾空格也参与匹配。登录请求的 JSON 正文不能超过 100 MiB。复用有效的 API 密钥或运维密钥会导致启动失败。
2. 在独立容器的私有环境变量文件中设置这两个变量，使用原数据卷重新创建容器。手动部署时，请为每个 API 副本提供相同的两个变量。同一主机名下的各端口共享 Cookie。请确保本机上能收到该 Cookie 的服务都可信。在环回地址以外访问时，请使用独立的 HTTPS 域名。网关应使用原始协议覆盖客户端传入的 `X-Forwarded-Proto`。首个值决定是否设置 Secure，缺少该请求头时使用请求本身的协议。
3. 检查 `GET /v1/capabilities` 返回的 `auth_mode` 是否为 `shared_key`，以及 `features.inspector_web_login` 是否为 `true`。若缺少该字段，当前运行的版本未声明支持此功能。打开 `/ui/`，输入**网页访问密钥**，选择**解锁集合**。

Inspector 用网页访问密钥换取有效期为 24 小时的签名 HttpOnly Cookie，属性为 `SameSite=Lax` 和 `Path=/`。集合请求会自动使用该 Cookie，显式提供 Authorization 时则以该请求头为准。会话有效期间，刷新 `/ui/` 会恢复集合选择器。刷新 `/ui/<user_id>` 会重新打开该用户的集合（如果可用）。**退出**会清除浏览器中的 Cookie。轮换网页访问密钥并重启所有 API 副本后，已有会话全部失效。网页访问密钥不能用作 Bearer 凭据。不设置该变量时，页面仍提示输入共享 API 密钥。在 `shared_key` 模式下，Inspector 只显示配置的集合解锁表单。如果 Inspector 无法获取服务器能力信息，请点击**重试**重新加载页面。个人密钥仍可用于访问对应用户的 API。

## 3. 接入 Agent 或应用

按接口要求在请求路径或正文中指定用户 ID。需要密钥时，发送请求头 `Authorization: Bearer <key>`。OAM 会忽略 `X-OAM-Tenant`、`X-OAM-User` 和 `X-OAM-Role`。

- **本地无密钥访问** — 省略认证请求头。OAM 接收首个会话或资源时创建集合。对未知用户发起召回只会返回 `404 UserUnavailable`。
- **可信应用** — 将共享的根密钥保存在服务端。应用先认证调用者，再根据登录会话确定获授权的 `user_id`。例如，Lin 登录后若请求读取 Sam 的集合，应用应在转发给 OAM 之前拒绝该请求。使用共享根密钥时，OAM 也能在接收首个会话或资源时创建集合。
- **个人 Agent** — 两种需要密钥的模式都可以为 Agent 配置用户 ID 和个人密钥。[Memory Inspector](memory-web-ui.md#2-连接到你的记忆) 仅在 `api_key` 模式下提供个人记忆登录入口。

要签发个人密钥，租户管理员需从下表选择一个请求，并携带 `Authorization: Bearer <root-key>` 和 `Content-Type: application/json`。请妥善保存响应中的 `secret`。OAM 只返回一次。

| 用户 | 请求 | JSON 正文 |
| --- | --- | --- |
| 新用户 | `POST /v1/users` | `{"user_id":"lin"}` |
| 已有用户，包括在无密钥模式下写入数据时创建的用户 | `POST /v1/credentials` | `{"user_id":"lin"}` |

在两种需要密钥的模式下，持有根密钥的人都可以通过 `GET /v1/users` 列出用户，也可以创建用户和签发凭据。管理员可以使用自己签发的个人密钥以该用户的身份访问数据。单独配置的 `OAM_OPERATOR_API_KEY` 用于部署级设置和监控，无法打开用户集合。

## 4. 验证集合访问权限

选择一个已有集合，确认里面有一份你知道标题的文档。在任一需要密钥的模式下，在同一 Bash 会话中运行以下命令，将 `lin` 换成要验证的用户 ID，并按提示输入该用户的个人密钥。

```bash
(
  set -eo pipefail
  read -rs -p 'User key: ' user_key
  printf '\n'
  printf 'Authorization: Bearer %s\n' "$user_key" |
    curl -fsS -H @- "$OAM_BASE_URL/v1/users/lin/resources" |
    jq -e '{titles: [.items[].title], next_after}'
)
```

在 `none` 模式下，直接运行 `curl -fsS "$OAM_BASE_URL/v1/users/lin/resources" | jq -e '{titles: [.items[].title], next_after}'`，无需密钥。检查结果中是否包含预期的文档标题。如果 `next_after` 有值，可将它作为查询参数 `after` 的值读取下一页。

| 响应 | 排查方法 |
| --- | --- |
| 需要密钥的请求返回 `401` | 检查 Bearer 请求头和密钥是否有效。 |
| `GET /v1/users` 返回 `403` | 用户密钥无法列出租户的用户目录。请直接访问该用户的集合接口。 |
| 访问集合时返回 `404` | 核对用户 ID、租户和密钥。即使集合存在，OAM 也可能向无权访问的调用者隐藏该集合。 |
| 在 `none` 模式下，`POST /v1/users` 返回 `503 CapabilityUnavailable` | 跳过用户管理步骤，直接发送首个会话或资源。 |

[HTTP 快速入门](quickstart.md)提供完整的保存和召回示例。[API 管理接口](api.md#2-管理)介绍如何签发和撤销凭据。
