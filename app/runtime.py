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

    @classmethod
    def sse_container_name(cls, slug: str) -> str:
        return f"{cls.container_name(slug)}-sse"

    def ensure_network(self) -> None:
        try:
            self._docker().networks.get(NETWORK)
        except docker.errors.NotFound:
            self._docker().networks.create(NETWORK, driver="bridge")

    def _run(self, spec: ServerSpec, launch: Launch, name: str, transport: str):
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
            labels={"mcp-panel.managed": "true", "mcp-panel.slug": spec.slug, "mcp-panel.transport": transport},
        )

    def start(self, spec: ServerSpec, launch: Launch, sse_launch: Launch) -> str:
        created = []
        try:
            created.append(self._run(spec, launch, self.container_name(spec.slug), "streamable-http"))
            created.append(self._run(spec, sse_launch, self.sse_container_name(spec.slug), "sse"))
        except Exception:
            # Only remove containers created by this attempt.  A name conflict
            # must never delete an already-running service with the same slug.
            for container in created:
                self._remove_container(container)
            raise
        return "starting"

    def _existing_container(self, name: str):
        try:
            return self._docker().containers.get(name)
        except docker.errors.NotFound:
            return None

    @staticmethod
    def _remove_container(container) -> None:
        if container is not None:
            try:
                container.remove(force=True)
            except docker.errors.NotFound:
                pass

    def replace(self, spec: ServerSpec, launch: Launch, sse_launch: Launch) -> str:
        final_name = self.container_name(spec.slug)
        sse_final_name = self.sse_container_name(spec.slug)
        suffix = token_hex(4)
        candidate_name = f"{final_name}-candidate-{suffix}"
        sse_candidate_name = f"{sse_final_name}-candidate-{suffix}"
        candidate = self._run(spec, launch, candidate_name, "streamable-http")
        try:
            self._verify_target(self.target_for_name(candidate_name))
            sse_candidate = self._run(spec, sse_launch, sse_candidate_name, "sse")
            self._verify_health(self.target_for_name(sse_candidate_name))
        except Exception:
            self._remove_container(candidate)
            self._remove_container(self._existing_container(sse_candidate_name))
            raise

        old = self._existing_container(final_name)
        old_sse = self._existing_container(sse_final_name)
        old_name = f"{final_name}-previous-{suffix}"
        old_sse_name = f"{sse_final_name}-previous-{suffix}"
        try:
            if old is not None:
                old.rename(old_name)
            if old_sse is not None:
                old_sse.rename(old_sse_name)
            candidate.rename(final_name)
            sse_candidate.rename(sse_final_name)
        except Exception:
            self._remove_container(candidate)
            self._remove_container(sse_candidate)
            if old is not None:
                old.rename(final_name)
            if old_sse is not None:
                old_sse.rename(sse_final_name)
            raise
        self._remove_container(old)
        self._remove_container(old_sse)
        return self.status(spec.slug)

    def remove(self, slug: str) -> None:
        for name in (self.container_name(slug), self.sse_container_name(slug)):
            self._remove_container(self._existing_container(name))

    def status(self, slug: str) -> str:
        names = (self.container_name(slug), self.sse_container_name(slug))
        found = {
            container.name: container.status
            for container in self._docker().containers.list(
                all=True, filters={"name": f"^({'|'.join(names)})$"}
            )
        }
        states = [found.get(name, "missing") for name in names]
        if states[0] == states[1]:
            return states[0]
        if "running" in states:
            return "starting"
        return "missing"

    @staticmethod
    def target_for_name(name: str) -> str:
        return f"http://{name}:8000"

    def target(self, slug: str) -> str:
        return self.target_for_name(self.container_name(slug))

    def sse_target(self, slug: str) -> str:
        return self.target_for_name(self.sse_container_name(slug))

    def ensure_sse(self, spec: ServerSpec, sse_launch: Launch) -> str:
        existing = self._existing_container(self.sse_container_name(spec.slug))
        if existing is not None:
            existing.reload()
            if existing.status == "running":
                return "running"
            self._remove_container(existing)
        self._run(spec, sse_launch, self.sse_container_name(spec.slug), "sse")
        return "starting"

    def reconcile(self, known_slugs: set[str]) -> None:
        """Remove managed containers whose service no longer exists in the database.

        Called once at panel startup so a crash between container creation and
        database insertion cannot leave an orphan behind. Containers belonging
        to known slugs are left untouched, even if their state looks stale.
        """
        containers = self._docker().containers.list(
            all=True, filters={"label": ["mcp-panel.managed=true"]}
        )
        for container in containers:
            slug = container.labels.get("mcp-panel.slug", "")
            if slug and slug not in known_slugs:
                self._remove_container(container)

    def _verify_health(self, base_url: str) -> None:
        """Poll /healthz until the container reports ready or the deadline passes."""
        deadline = time.monotonic() + 45
        last_error: Exception | None = None
        with httpx.Client(timeout=5) as client:
            while time.monotonic() < deadline:
                try:
                    response = client.get(f"{base_url}/healthz")
                    response.raise_for_status()
                    return
                except (httpx.HTTPError, ValueError) as error:
                    last_error = error
                    time.sleep(2)
        raise RuntimeError("SSE 服务未在 45 秒内就绪") from last_error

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
        result = self._verify_target(self.target(slug))
        self._verify_health(self.sse_target(slug))
        result["sse_status"] = "ready"
        return result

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
        with httpx.Client(timeout=15) as client:
            while time.monotonic() < deadline:
                try:
                    return self._handshake(base_url, client)
                except (httpx.HTTPError, ValueError, RuntimeError) as error:
                    last_error = error
                    time.sleep(2)
        raise RuntimeError("服务未在 45 秒内完成 MCP 初始化") from last_error

    def _handshake(self, base_url: str, client: httpx.Client | None = None) -> dict[str, Any]:
        if client is None:
            with httpx.Client(timeout=15) as owned_client:
                return self._handshake(base_url, owned_client)
        return self._handshake_with_client(base_url, client)

    def _handshake_with_client(self, base_url: str, client: httpx.Client) -> dict[str, Any]:
        request_headers = {"Accept": "application/json, text/event-stream"}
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
        server_info = payload.get("result", {}).get("serverInfo")
        return {
            "status": "ready",
            "tool_count": len(summaries),
            "server_info": server_info if isinstance(server_info, dict) else None,
            "tools": summaries,
        }
