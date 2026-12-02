# MCP 服务台

把本地 `npx` / `uvx` stdio MCP 托管为可从公网接入的远程 MCP 服务。通过一个受保护的管理页创建、编辑、验证和删除服务；每个服务同时提供 **Streamable HTTP** 与 **SSE** 两种 transport，客户端复制对应地址即可连接。

## 能做什么

- 从标准 MCP JSON 或表单导入 `npx`、`uvx` 服务配置
- 为每个服务独立启动、隔离运行，并限制为 1 CPU / 512 MiB 内存；容器根目录只读、丢弃全部 capabilities、禁止提权并限制进程数
- 一次创建，同时提供优先使用的 Streamable HTTP 与旧客户端需要的 SSE（SSE 可在创建或编辑时关闭，只保留一个容器）
- 在切换编辑后的容器前，先完成 MCP `initialize → tools/list` 校验
- 管理页可查看状态、重新验证工具、编辑和删除服务
- 支持专属 URL 密钥；没有密钥的兼容地址使用 HTTP Basic Auth

> 适用对象是 **stdio 型 MCP**。面板只接受 `npx` 或 `uvx` 作为运行时，不代理任意外部 HTTP MCP 服务。

## 工作方式

每一个逻辑服务都有两份隔离的运行容器：一份运行 Streamable HTTP，另一份运行 SSE。它们使用相同的 MCP 包、参数和环境变量，但各自维护 transport 所需的生命周期。

只有仍在用 SSE 的旧客户端才需要第二份容器。创建或编辑服务时关闭「同时提供 SSE 兼容地址」，该服务就只启动 Streamable HTTP 容器，容器数减半，管理页也不再显示 SSE 地址。关闭后访问该服务的 `/sse` 与 `/message` 会返回 404。已存在的服务默认保持开启，不会因为升级而中断正在使用 SSE 的客户端。

```mermaid
flowchart LR
    Admin["管理员"] -->|"HTTPS /admin/"| Panel["MCP 服务台"]
    Client["MCP 客户端"] -->|"/mcp 或 /sse"| Nginx["Nginx"]
    Nginx --> Panel
    Panel -->|"Docker Socket"| Docker["Docker"]
    Docker --> Http["服务容器\nStreamable HTTP"]
    Docker --> Sse["服务容器\nSSE"]
    Panel --> Store[("SQLite /data")]
```

- 面板容器只监听本机 `127.0.0.1:18181`；公网访问由 Nginx 和 TLS 终止。
- 托管容器都加入私有 `mcp-managed` 网络，不暴露宿主机端口。
- 运行配置与环境变量保存在 `/data/mcp-panel.sqlite3`；管理会话密钥保存在 `/data/session-secret`。

## 接入地址

假设服务标识为 `<slug>`、页面显示的专属密钥为 `<key>`：

| 用途 | 地址 | 认证 |
| --- | --- | --- |
| 推荐：Streamable HTTP | `https://<YOUR_MCP_DOMAIN>/<slug>/<key>/mcp` | URL 中的专属密钥 |
| SSE 兼容（关闭 SSE 时不可用） | `https://<YOUR_MCP_DOMAIN>/<slug>/<key>/sse` | URL 中的专属密钥 |
| 旧客户端兼容 | `https://<YOUR_MCP_DOMAIN>/<slug>/mcp` 或 `/sse` | HTTP Basic Auth |

SSE 客户端只需要配置 `/sse` 地址。服务建立订阅后会在 SSE endpoint 事件中提供对应的 `/message` 地址；客户端按协议使用它，无需手工拼接。

专属密钥是访问凭证的一部分：请像 API Key 一样保存，避免粘贴到公开 issue、日志或截图中。编辑服务会保持原地址不变。

## 快速开始

### 1. 前置条件

- Docker Engine 与 Docker Compose
- 一个可写 Docker Socket 的部署账号
- 已配置 HTTPS 的 Nginx 与域名 `<YOUR_MCP_DOMAIN>`
- 管理员 Basic Auth 密码文件

### 2. 准备部署配置

开始前按自己的环境调整 [`compose.yaml`](compose.yaml) 中的持久化数据目录、`htpasswd` 文件路径和 Docker Socket 挂载。随后创建管理员账号：

```bash
mkdir -p data /path/to/auth

# 交互式创建管理员账号；文件已存在时去掉 -c 以新增用户。
docker run --rm -it \
  -v /path/to/auth:/auth \
  --entrypoint htpasswd httpd:2.4 \
  -cB /auth/mcp.htpasswd admin
```

在 [`compose.yaml`](compose.yaml) 的 `environment` 中将 `MCP_PANEL_PUBLIC_ORIGIN` 设为 `https://<YOUR_MCP_DOMAIN>`，并确保它与反代域名完全一致。该变量决定管理页生成的对外 MCP 地址；使用预构建镜像时不需要修改源码。

### 配置项

| 变量 | 默认值 | 说明 |
|---|---|---|
| `MCP_PANEL_PUBLIC_ORIGIN` | `https://mcp.942645.xyz` | 对外 MCP 地址前缀，必须与 Nginx `server_name` 一致；部署到自己的域名时**必须修改** |
| `MCP_PROXY_TIMEOUT_SECONDS` | `180` | 代理请求超时（秒），SSE 订阅固定 3600 秒 |
| `MCP_SESSION_TIMEOUT_MS` | `7200000` | 托管服务的 MCP 会话超时（毫秒，默认 2 小时） |
| `MCP_PANEL_DB` | `/data/mcp-panel.sqlite3` | SQLite 数据库路径 |
| `MCP_PANEL_SESSION_SECRET_FILE` | `/data/session-secret` | 会话签名密钥文件，首次启动自动生成 |

### 3. 启动面板

```bash
docker compose pull panel
docker compose up -d --remove-orphans panel
```

面板地址：`https://<YOUR_MCP_DOMAIN>/admin/`。

### 4. 配置 Nginx

以 [`deploy/`](deploy) 内的站点配置为模板，替换域名、证书路径和本机面板上游地址。配置需要：

- 将 `/admin/` 反代到本机面板；
- 将带专属密钥的 `/mcp`、`/sse`、`/message` 请求转给对应托管服务，Nginx 会把 URL 中的密钥转成 `X-MCP-Access-Key` 请求头；
- 为无密钥的兼容路径启用 HTTP Basic Auth，**并且必须在通过认证后注入 `X-MCP-Admin-Proxy: true`**（面板仅信任来自本机的这一显式标记；缺失时请求会被拒绝）；
- 禁用 SSE 缓冲，并把长连接读取超时设为一小时。
- 带密钥的 URL 会命中日志脱敏规则：access log 只记录 slug 与协议路径，不记录密钥。

加载配置前验证并重载 Nginx：

```bash
nginx -t
nginx -s reload
```

若使用容器化 Nginx，请在对应容器内执行同样的命令。迁移到其他域名时，需同步调整 `MCP_PANEL_PUBLIC_ORIGIN`、Nginx `server_name` 与证书路径。

### 升级与回滚

发布流水线为每个构建自动创建并推送语义化版本 tag（`v0.0.1`、`v0.0.2` …），镜像同时带有 `latest`、`sha-<commit>` 和版本号标签。升级前先备份持久化数据：

```bash
# 停止面板后备份 data/（含 SQLite 与会话密钥）
docker compose stop panel
tar czf mcp-panel-backup-$(date +%F).tar.gz data/

# 用固定版本升级，避免 latest 漂移
# 将 compose.yaml 中的 image 改为 ghcr.io/zj-zhangcn/mcp-panel:v0.0.N 后：
docker compose up -d --remove-orphans panel
```

回滚时改回上一个版本 tag 并恢复备份的 `data/`，再启动即可。直接使用 `latest` 时无法精确回滚到某一版本，建议生产环境固定版本号。

## 创建第一个服务

进入管理页后，点击“新建服务”，填写显示名称、运行时、参数和环境变量；也可以直接导入标准 MCP JSON：

```json
{
  "mcpServers": {
    "github": {
      "command": "npx",
      "args": ["-y", "@modelcontextprotocol/server-github"],
      "env": {
        "GITHUB_PERSONAL_ACCESS_TOKEN": "<YOUR_TOKEN>"
      }
    }
  }
}
```

创建时会发生以下事情：

1. 面板生成服务标识与 32 字符专属访问密钥。
2. Docker 启动 `mcp-managed-<slug>`（Streamable HTTP）和 `mcp-managed-<slug>-sse`（SSE；关闭 SSE 时只启动前者）。
3. 管理页展示可复制的公网地址（关闭 SSE 时只有 Streamable HTTP 一条）。
4. 点击“验证”时，面板会对 Streamable HTTP 服务执行 `initialize → notifications/initialized → tools/list`，并展示发现的工具数。

编辑服务会先启动候选容器并验证 Streamable HTTP MCP 握手；成功后才替换旧容器（编辑时关闭 SSE 会一并移除旧 SSE 容器）。删除服务会同时移除两种 transport 容器及其保存的服务配置。

## 日常运维

### 发布面板更新

推送到 `main` 后，GitHub Actions 构建并发布：

- `ghcr.io/zj-zhangcn/mcp-panel:latest`
- `ghcr.io/zj-zhangcn/mcp-panel:sha-<commit>`

生产更新：

```bash
docker compose pull panel
docker compose up -d --no-deps panel
nginx -t
```

### 查看状态

```bash
docker ps --filter 'name=mcp-panel' --filter 'name=mcp-managed-'
docker logs --tail 100 mcp-panel
```

每个服务的容器名如下：

```text
mcp-managed-<slug>       # Streamable HTTP
mcp-managed-<slug>-sse   # SSE（关闭 SSE 的服务不会有这个容器）
```

包缓存卷按服务与 transport 命名，可以单独查看：

```bash
docker volume ls --filter label=mcp-panel.managed=true
```

### 本地开发与测试

要求 Python 3.11+ 与 [`uv`](https://docs.astral.sh/uv/)。

```bash
uv sync --all-groups
uv run pytest -q
```

## 安全边界

- 管理页使用 `htpasswd` 登录；登录 Cookie 为 `Secure`、`HttpOnly`、`SameSite=Lax`，有效期 8 小时。
- 托管服务的环境变量可能含上游 API Key，`data/` 必须作为敏感持久化数据保管，绝不提交到 Git。
- Docker Socket 等同于宿主机的高权限入口；只把它挂载给可信的面板部署。
- 托管容器以加固模式启动：`cap_drop: ALL`、`no-new-privileges:true`、`read_only: true`、`pids_limit: 256`。`/tmp` 由 tmpfs 提供（仅存进程退出即失效的临时文件）；npx / uvx 的包缓存挂在每服务、每 transport、每缓存目录一个的 Docker 命名卷上（`mcp-managed-<slug>-<transport>-npm-cache`、`...-uv-cache`），重启时直接复用已下载的包，不再重新拉取，也不再占用 512 MiB 内存限额。删除服务或关闭 SSE 时会同步删除对应卷，面板启动时的 `reconcile` 也会清理孤儿卷。镜像升级后如 MCP 包需要新的可写路径，需同步调整 `app/runtime.py` 中的 `MANAGED_TMPFS` / `MANAGED_CACHE_MOUNTS`。
- 代理失败按可操作的原因区分：容器不可达（未就绪、重启中、OOM 后重拉）返回 `503`，上游响应超时返回 `504`，其他上游错误返回 `502`，并记录 `slug`、transport、目标地址与异常类型。
- 创建或编辑验证失败时，面板会先读取候选容器的输出（最后 40 行）写入面板日志，并把摘要附在返回给管理页的错误里，再删除候选容器。上游包不支持当前平台、启动即崩溃这类问题因此能直接看到原因，例如 `Unsupported platform: linux-x64`。
- SSE 容器以静默日志模式启动，避免包含专属密钥的回调 URL 出现在启动日志中。
- 公开地址中的专属密钥可直接访问对应服务；密钥泄露时用服务卡片上的「轮换密钥」按钮作废旧地址。
- 管理会话支持服务端吊销：退出登录后旧 Cookie 即使被重放也会失效。
- 登录失败限流：同一客户端 5 分钟内失败 5 次后锁定 15 分钟（返回 `429` 与 `Retry-After`），失败尝试写入面板日志。限流键优先取 Nginx 覆盖写入的 `X-Real-IP`，但只有当连接来自 loopback（即 Nginx 本身）时才采信，直接连接无法通过伪造该头更换限流桶；面板端口只绑定 `127.0.0.1`。若站点部署在 CDN 之后，需在 Nginx 配置 `real_ip`，否则所有访客会共用 Nginx 看到的 CDN 边缘 IP。

## 部署边界

- 单实例设计：服务配置存于本地 SQLite，容器编排依赖本机 Docker Socket，管理 API 仅信任来自本机反向代理的请求。不支持多副本或跨主机高可用。
- 面板通过 `MCP_PANEL_PUBLIC_ORIGIN` 生成对外地址；使用预构建镜像时需在 `compose.yaml` 中覆盖该变量，与 Nginx `server_name` 保持一致。
- 带密钥的 MCP URL 在 Nginx access log 中以脱敏形式记录（仅保留 slug 与协议路径）。
- 容器内置健康检查（每 30 秒访问管理页根路径），`docker compose ps` 可查看状态；进程存活不等于上游 MCP 健康，服务实际可用性请用管理页的「验证」按钮检查。

## 会话与超时

- Streamable HTTP 服务默认开启有状态模式，MCP 会话超时为 2 小时（`MCP_SESSION_TIMEOUT_MS`，单位毫秒）。客户端闲置超时后若复用旧的 `Mcp-Session-Id`，会收到 `No valid session ID provided`；此时让客户端重新初始化会话（重连或重启客户端）即可恢复。
- 代理请求超时由 `MCP_PROXY_TIMEOUT_SECONDS` 控制（默认 180 秒），SSE 订阅固定 3600 秒读超时。
- 如果业务不需要会话语义，可在创建服务时关闭“有状态”，此时每次请求独立、不返回 session id。

## 项目结构

```text
app/main.py                  FastAPI、认证、服务配置与 MCP 转发
app/runtime.py               Docker 生命周期、握手验证与工具发现
app/static/index.html        管理界面
deploy/                     Nginx 站点配置模板
compose.yaml                 面板部署定义
```
