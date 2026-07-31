# MCP 服务台

把本地 `npx` / `uvx` stdio MCP 托管为可从公网接入的远程 MCP 服务。通过一个受保护的管理页创建、编辑、验证和删除服务；每个服务同时提供 **Streamable HTTP** 与 **SSE** 两种 transport，客户端复制对应地址即可连接。

当前生产入口：[`https://mcp.942645.xyz/admin/`](https://mcp.942645.xyz/admin/)

## 能做什么

- 从标准 MCP JSON 或表单导入 `npx`、`uvx` 服务配置
- 为每个服务独立启动、隔离运行，并限制为 1 CPU / 512 MiB 内存
- 一次创建，同时提供优先使用的 Streamable HTTP 与旧客户端需要的 SSE
- 在切换编辑后的容器前，先完成 MCP `initialize → tools/list` 校验
- 管理页可查看状态、重新验证工具、编辑和删除服务
- 支持专属 URL 密钥；没有密钥的兼容地址使用 HTTP Basic Auth

> 适用对象是 **stdio 型 MCP**。面板只接受 `npx` 或 `uvx` 作为运行时，不代理任意外部 HTTP MCP 服务。

## 工作方式

每一个逻辑服务都有两份隔离的运行容器：一份运行 Streamable HTTP，另一份运行 SSE。它们使用相同的 MCP 包、参数和环境变量，但各自维护 transport 所需的生命周期。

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
| 推荐：Streamable HTTP | `https://mcp.942645.xyz/<slug>/<key>/mcp` | URL 中的专属密钥 |
| SSE 兼容 | `https://mcp.942645.xyz/<slug>/<key>/sse` | URL 中的专属密钥 |
| 旧客户端兼容 | `https://mcp.942645.xyz/<slug>/mcp` 或 `/sse` | HTTP Basic Auth |

SSE 客户端只需要配置 `/sse` 地址。服务建立订阅后会在 SSE endpoint 事件中提供对应的 `/message` 地址；客户端按协议使用它，无需手工拼接。

专属密钥是访问凭证的一部分：请像 API Key 一样保存，避免粘贴到公开 issue、日志或截图中。编辑服务会保持原地址不变。

## 快速开始

### 1. 前置条件

- Docker Engine 与 Docker Compose
- 一个可写 Docker Socket 的部署账号
- 已配置 HTTPS 的 Nginx 与域名 `mcp.942645.xyz`
- 管理员 Basic Auth 密码文件

本仓库的生产 `compose.yaml` 固定使用以下主机路径：

```text
/root/mcp-panel/compose.yaml
/root/mcp-panel/data/
/root/nginx/conf.d/mcp.htpasswd
/var/run/docker.sock
```

### 2. 初始化管理员认证与数据目录

```bash
cd /root/mcp-panel
mkdir -p data /root/nginx/conf.d

# 交互式创建管理员账号；文件已存在时去掉 -c 以新增用户。
docker run --rm -it \
  -v /root/nginx/conf.d:/auth \
  --entrypoint htpasswd httpd:2.4 \
  -cB /auth/mcp.htpasswd admin
```

### 3. 启动面板

```bash
cd /root/mcp-panel
docker compose pull panel
docker compose up -d --remove-orphans panel
```

面板启动后访问：`https://mcp.942645.xyz/admin/`。

### 4. 配置 Nginx

部署 [`deploy/mcp.942645.xyz.conf`](deploy/mcp.942645.xyz.conf) 到 Nginx 的站点配置目录。该配置负责：

- 将 `/admin/` 反代到本机面板；
- 将带专属密钥的 `/mcp`、`/sse`、`/message` 请求转给对应托管服务；
- 为无密钥的兼容路径启用 HTTP Basic Auth；
- 禁用 SSE 缓冲，并把长连接读取超时设为一小时。

当前生产环境使用容器化 Nginx，更新配置后执行：

```bash
docker exec nginx nginx -t
docker exec nginx nginx -s reload
```

若使用宿主机 Nginx，请按实际服务管理方式加载同一份配置。此仓库的域名、证书路径与 `PUBLIC_ORIGIN` 已针对 `mcp.942645.xyz` 固定；迁移到其他域名时，需同步调整 [`app/main.py`](app/main.py)、Nginx `server_name` 与证书路径。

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
2. Docker 启动 `mcp-managed-<slug>`（Streamable HTTP）和 `mcp-managed-<slug>-sse`（SSE）。
3. 管理页展示两种可复制的公网地址。
4. 点击“验证”时，面板会对 Streamable HTTP 服务执行 `initialize → notifications/initialized → tools/list`，并展示发现的工具数。

编辑服务会先启动候选容器并验证 Streamable HTTP MCP 握手；成功后才替换旧容器。删除服务会同时移除两种 transport 容器及其保存的服务配置。

## 日常运维

### 发布面板更新

推送到 `main` 后，GitHub Actions 构建并发布：

- `ghcr.io/zj-zhangcn/mcp-panel:latest`
- `ghcr.io/zj-zhangcn/mcp-panel:sha-<commit>`

生产更新：

```bash
cd /root/mcp-panel
docker compose pull panel
docker compose up -d --no-deps panel
docker exec nginx nginx -t
```

### 查看状态

```bash
docker ps --filter 'name=mcp-panel' --filter 'name=mcp-managed-'
docker logs --tail 100 mcp-panel
```

每个服务的容器名如下：

```text
mcp-managed-<slug>       # Streamable HTTP
mcp-managed-<slug>-sse   # SSE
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
- SSE 容器以静默日志模式启动，避免包含专属密钥的回调 URL 出现在启动日志中。
- 公开地址中的专属密钥可直接访问对应服务；需要撤销地址时，删除并重新创建服务。

## 项目结构

```text
app/main.py                  FastAPI、认证、服务配置与 MCP 转发
app/runtime.py               Docker 生命周期、握手验证与工具发现
app/static/index.html        管理界面
deploy/mcp.942645.xyz.conf   Nginx 站点配置
compose.yaml                 面板生产部署
```
