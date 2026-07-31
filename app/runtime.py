from __future__ import annotations

import json
import time
from secrets import token_hex
from typing import TYPE_CHECKING, Any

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

    def _run(self, spec: ServerSpec, launch: Launch, name: str):
        return self._docker().containers.run(
            launch.image,
            name=name,
            command=launch.command,
            detach=True,
            environment=launch.environment,
            network=NETWORK,
            restart_policy={"Name": "unless-stopped"},
            mem_limit="512m",
            nano_cpus=1_000_000_000,
            labels={"mcp-panel.managed": "true", "mcp-panel.slug": spec.slug},
        )

    def start(self, spec: ServerSpec, launch: Launch) -> str:
        self._run(spec, launch, self.container_name(spec.slug))
        return "starting"

    def replace(self, spec: ServerSpec, launch: Launch) -> str:
        final_name = self.container_name(spec.slug)
        suffix = token_hex(4)
        candidate_name = f"{final_name}-candidate-{suffix}"
        candidate = self._run(spec, launch, candidate_name)
        try:
            self._verify_target(self.target_for_name(candidate_name))
        except Exception:
            candidate.remove(force=True)
            raise

        old = None
        try:
            old = self._docker().containers.get(final_name)
        except docker.errors.NotFound:
            pass
        old_name = f"{final_name}-previous-{suffix}"
        if old is not None:
            old.rename(old_name)
        try:
            candidate.rename(final_name)
        except Exception:
            if old is not None:
                old.rename(final_name)
            candidate.remove(force=True)
            raise
        if old is not None:
            old.remove(force=True)
        return self.status(spec.slug)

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

    @staticmethod
    def target_for_name(name: str) -> str:
        return f"http://{name}:8000"

    def target(self, slug: str) -> str:
        return self.target_for_name(self.container_name(slug))

    @staticmethod
    def _decode_jsonrpc(response: httpx.Response) -> dict[str, Any]:
        content_type = response.headers.get("content-type", "")
        if "text/event-stream" in content_type:
            chunks = [line.removeprefix("data: ") for line in response.text.splitlines() if line.startswith("data: ")]
            if not chunks:
                raise RuntimeError("MCP 未返回 JSON-RPC 数据")
            return json.loads("\n".join(chunks))
        return response.json()

    def verify(self, slug: str) -> dict[str, Any]:
        return self._verify_target(self.target(slug))

    @staticmethod
    def _tool_summaries(tools: list[Any]) -> list[dict[str, str]]:
        summaries = []
        for tool in tools:
            if not isinstance(tool, dict) or not isinstance(tool.get("name"), str) or not tool["name"].strip():
                raise RuntimeError("MCP 工具列表包含无效工具")
            description = tool.get("description")
            summaries.append(
                {
                    "name": tool["name"].strip(),
                    "description": description.strip() if isinstance(description, str) else "",
                }
            )
        return summaries

    def _verify_target(self, base_url: str) -> dict[str, Any]:
        deadline = time.monotonic() + 45
        last_error: Exception | None = None
        while time.monotonic() < deadline:
            try:
                return self._handshake(base_url)
            except (httpx.HTTPError, ValueError, RuntimeError) as error:
                last_error = error
                time.sleep(2)
        raise RuntimeError("服务未在 45 秒内完成 MCP 初始化") from last_error

    def _handshake(self, base_url: str) -> dict[str, Any]:
        request_headers = {"Accept": "application/json, text/event-stream"}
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
            summaries = self._tool_summaries(tools)
            return {"status": "ready", "tool_count": len(summaries), "tools": summaries}
