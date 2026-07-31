# MCP 服务台

自助托管 stdio MCP，并提供 Streamable HTTP 地址的管理面板。

## 发布方式

推送到 `main` 后，GitHub Actions 自动构建并发布：

- `ghcr.io/zj-zhangcn/mcp-panel:latest`
- `ghcr.io/zj-zhangcn/mcp-panel:sha-<commit>`

生产服务器只保留 `compose.yaml`、持久化 `data/` 与运行所需挂载；更新时执行：

```bash
docker compose pull panel
docker compose up -d --remove-orphans panel
```

`data/`、认证文件和 Docker Socket 都不会进入镜像或 Git 仓库。
