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

# supergateway images run as root with HOME=/root; npx writes its cache under
# ~/.npm and uvx writes under ~/.cache/uv.  A read-only root filesystem needs
# those paths (plus /tmp for package/stdio servers' scratch files) writable.
# tmpfs pages count against mem_limit, so the sizes stay below it.
MANAGED_TMPFS = {
    "/tmp": "rw,exec,nosuid,nodev,size=64m",
    "/root/.npm": "rw,exec,nosuid,nodev,size=192m",
    "/root/.cache": "rw,exec,nosuid,nodev,size=192m",
}
MANAGED_PIDS_LIMIT = 256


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
            cap_drop=["ALL"],
            security_opt=["no-new-privileges:true"],
            pids_limit=MANAGED_PIDS_LIMIT,
            read_only=True,
            tmpfs=MANAGED_TMPFS,
            labels={"mcp-panel.managed": "true", "mcp-panel.slug": spec.slug, "mcp-panel.transport": transport},
        )

    def start(self, spec: ServerSpec, launch: Launch, sse_launch: Launch | None) -> str:
        created = []
        try:
            created.append(self._run(spec, launch, self.container_name(spec.slug), "streamable-http"))
            if sse_launch is not None:
                created.append(self._run(spec, sse_launch, self.sse_container_name(spec.slug), "sse"))
            self._verify_startup(self.target(spec.slug), self.sse_target(spec.slug) if sse_launch else None)
        except Exception:
            # Only remove containers created by this attempt.  A name conflict
            # must never delete an already-running service with the same slug.
            # Cleanup failures must not hide the startup failure or stop cleanup.
            for container in created:
                try:
                    self._remove_container(container)
                except Exception:
                    pass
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

    def replace(self, spec: ServerSpec, launch: Launch, sse_launch: Launch | None) -> str:
        final_name = self.container_name(spec.slug)
        sse_final_name = self.sse_container_name(spec.slug)
        suffix = token_hex(4)
        candidate_name = f"{final_name}-candidate-{suffix}"
        sse_candidate_name = f"{sse_final_name}-candidate-{suffix}"
        candidate = self._run(spec, launch, candidate_name, "streamable-http")
        try:
            self._verify_target(self.target_for_name(candidate_name))
            sse_candidate = (
                self._run(spec, sse_launch, sse_candidate_name, "sse") if sse_launch is not None else None
            )
            if sse_candidate is not None:
                self._verify_health(self.target_for_name(sse_candidate_name))
        except Exception:
            self._remove_container(candidate)
            self._remove_container(self._existing_container(sse_candidate_name))
            raise

        old = self._existing_container(final_name)
        old_sse = self._existing_container(sse_final_name)
        old_name = f"{final_name}-previous-{suffix}"
        old_sse_name = f"{sse_final_name}-previous-{suffix}"
        # When SSE is turned off, the old SSE container is not renamed away; it
        # is removed together with the other old container after the swap.
        try:
            if old is not None:
                old.rename(old_name)
            if old_sse is not None and sse_launch is not None:
                old_sse.rename(old_sse_name)
            candidate.rename(final_name)
            if sse_candidate is not None:
                sse_candidate.rename(sse_final_name)
        except Exception:
            self._remove_container(candidate)
            self._remove_container(sse_candidate)
            if old is not None:
                old.rename(final_name)
            if old_sse is not None and sse_launch is not None:
                old_sse.rename(sse_final_name)
            raise
        self._remove_container(old)
        self._remove_container(old_sse)
        return self.status(spec.slug, spec.enable_sse)

    def remove(self, slug: str) -> None:
        for name in (self.container_name(slug), self.sse_container_name(slug)):
            self._remove_container(self._existing_container(name))

    def status(self, slug: str, enable_sse: bool = True) -> str:
        names = (self.container_name(slug),)
        if enable_sse:
            names = (*names, self.sse_container_name(slug))
        found = {
            container.name: container.status
            for container in self._docker().containers.list(
                all=True, filters={"name": f"^({'|'.join(names)})$"}
            )
        }
        states = [found.get(name, "missing") for name in names]
        if len(states) == 1:
            return states[0]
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
            # candidate/previous containers are transient artifacts of an
            # interrupted edit; a restart is a safe point to drop them.
            transient = "-candidate-" in container.name or "-previous-" in container.name
            if transient or (slug and slug not in known_slugs):
                self._remove_container(container)

    def _verify_startup(self, http_target: str, sse_target: str | None) -> None:
        """Verify the started transports against one hard 45-second deadline."""
        deadline = time.monotonic() + 45
        self._verify_target(http_target, deadline=deadline)
        if sse_target is not None:
            self._verify_health(sse_target, deadline=deadline)

    @staticmethod
    def _remaining_timeout(deadline: float) -> float:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RuntimeError("服务验证超过 45 秒时限")
        return remaining

    def _verify_health(self, base_url: str, *, deadline: float | None = None) -> None:
        """Poll /healthz until ready, bounded by the shared verification deadline."""
        deadline = deadline if deadline is not None else time.monotonic() + 45
        last_error: Exception | None = None
        with httpx.Client(timeout=5) as client:
            while time.monotonic() < deadline:
                try:
                    response = client.get(
                        f"{base_url}/healthz",
                        timeout=min(5, self._remaining_timeout(deadline)),
                    )
                    response.raise_for_status()
                    return
                except (httpx.HTTPError, ValueError) as error:
                    last_error = error
                    remaining = deadline - time.monotonic()
                    if remaining > 0:
                        time.sleep(min(2, remaining))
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

    def verify(self, slug: str, enable_sse: bool = True) -> dict[str, Any]:
        result = self._verify_target(self.target(slug))
        if enable_sse:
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

    def _verify_target(self, base_url: str, *, deadline: float | None = None) -> dict[str, Any]:
        deadline = deadline if deadline is not None else time.monotonic() + 45
        last_error: Exception | None = None
        while time.monotonic() < deadline:
            try:
                with httpx.Client(timeout=self._remaining_timeout(deadline)) as client:
                    return self._handshake(base_url, client, deadline=deadline)
            except (httpx.HTTPError, ValueError, RuntimeError) as error:
                last_error = error
                remaining = deadline - time.monotonic()
                if remaining > 0:
                    time.sleep(min(2, remaining))
        raise RuntimeError("服务未在 45 秒内完成 MCP 初始化") from last_error

    def _handshake(
        self,
        base_url: str,
        client: httpx.Client | None = None,
        *,
        deadline: float | None = None,
    ) -> dict[str, Any]:
        if client is None:
            deadline = deadline if deadline is not None else time.monotonic() + 45
            with httpx.Client(timeout=self._remaining_timeout(deadline)) as owned_client:
                return self._handshake_with_client(base_url, owned_client, deadline=deadline)
        deadline = deadline if deadline is not None else time.monotonic() + 45
        return self._handshake_with_client(base_url, client, deadline=deadline)

    def _handshake_with_client(
        self,
        base_url: str,
        client: httpx.Client,
        *,
        deadline: float | None = None,
    ) -> dict[str, Any]:
        deadline = deadline if deadline is not None else time.monotonic() + 45
        def post(url: str, *, headers: dict[str, str], json: dict[str, Any]) -> httpx.Response:
            return client.post(
                url,
                headers=headers,
                json=json,
                timeout=self._remaining_timeout(deadline),
            )

        request_headers = {"Accept": "application/json, text/event-stream"}
        initialized = post(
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
        notification = post(
            f"{base_url}/mcp",
            headers=session_headers,
            json={"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}},
        )
        notification.raise_for_status()
        tools_response = post(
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
