from __future__ import annotations

import json
import time
from typing import TYPE_CHECKING, Any, Mapping

import docker
import httpx

if TYPE_CHECKING:
    from app.main import Launch, ServerSpec

NETWORK = "mcp-managed"
CONTAINER_PREFIX = "mcp-managed-"


class DockerRuntime:
    def __init__(self, client: docker.DockerClient | None = None):
        self.client = client

    def _docker(self) -> docker.DockerClient:
        if self.client is None:
            self.client = docker.from_env()
        return self.client

    @staticmethod
    def container_name(slug: str) -> str:
        return f"{CONTAINER_PREFIX}{slug}"

    def ensure_network(self) -> None:
        try:
            self._docker().networks.get(NETWORK)
        except docker.errors.NotFound:
            self._docker().networks.create(NETWORK, driver="bridge")

    def start(self, spec: ServerSpec, launch: Launch) -> str:
        self._docker().containers.run(
            launch.image,
            name=self.container_name(spec.slug),
            command=launch.command,
            detach=True,
            environment=launch.environment,
            network=NETWORK,
            restart_policy={"Name": "unless-stopped"},
            mem_limit="512m",
            nano_cpus=1_000_000_000,
            labels={"mcp-panel.managed": "true", "mcp-panel.slug": spec.slug},
        )
        return "starting"

    def remove(self, slug: str) -> None:
        try:
            self._docker().containers.get(self.container_name(slug)).remove(force=True)
        except docker.errors.NotFound:
            pass

    def status(self, slug: str) -> str:
        try:
            container = self._docker().containers.get(self.container_name(slug))
            container.reload()
            return "running" if container.status == "running" else container.status
        except docker.errors.NotFound:
            return "missing"

    def target(self, slug: str) -> str:
        port = 8080 if slug == "grok-search" else 8000
        return f"http://{self.container_name(slug)}:{port}"

    @staticmethod
    def _decode_jsonrpc(response: httpx.Response) -> dict[str, Any]:
        content_type = response.headers.get("content-type", "")
        if "text/event-stream" in content_type:
            chunks = [line.removeprefix("data: ") for line in response.text.splitlines() if line.startswith("data: ")]
            if not chunks:
                raise RuntimeError("MCP 未返回 JSON-RPC 数据")
            return json.loads("\n".join(chunks))
        return response.json()

    def verify(self, slug: str, headers: Mapping[str, str] | None = None) -> dict[str, Any]:
        deadline = time.monotonic() + 45
        last_error: Exception | None = None
        while time.monotonic() < deadline:
            try:
                return self._handshake(slug, headers)
            except (httpx.HTTPError, ValueError, RuntimeError) as error:
                last_error = error
                time.sleep(2)
        raise RuntimeError("服务未在 45 秒内完成 MCP 初始化") from last_error

    def _handshake(self, slug: str, headers: Mapping[str, str] | None = None) -> dict[str, Any]:
        base_url = self.target(slug)
        request_headers = {"Accept": "application/json, text/event-stream", **(headers or {})}
        with httpx.Client(timeout=15) as client:
            initialized = client.post(
                f"{base_url}/mcp",
                headers=request_headers,
                json={
                    "jsonrpc": "2.0",
                    "id": "panel-initialize",
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {},
                        "clientInfo": {"name": "mcp-panel", "version": "0.1"},
                    },
                },
            )
            initialized.raise_for_status()
            payload = self._decode_jsonrpc(initialized)
            if "error" in payload:
                raise RuntimeError("MCP 初始化返回错误")
            session_id = initialized.headers.get("mcp-session-id")
            session_headers = {**request_headers, **({"Mcp-Session-Id": session_id} if session_id else {})}
            notification = client.post(
                f"{base_url}/mcp",
                headers=session_headers,
                json={"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}},
            )
            notification.raise_for_status()
            tools_response = client.post(
                f"{base_url}/mcp",
                headers=session_headers,
                json={"jsonrpc": "2.0", "id": "panel-tools", "method": "tools/list", "params": {}},
            )
            tools_response.raise_for_status()
            tools_payload = self._decode_jsonrpc(tools_response)
            if "error" in tools_payload:
                raise RuntimeError("MCP 工具发现返回错误")
            tools = tools_payload.get("result", {}).get("tools", [])
            if not isinstance(tools, list):
                raise RuntimeError("MCP 工具列表格式异常")
            return {"status": "ready", "tool_count": len(tools)}
