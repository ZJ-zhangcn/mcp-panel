from __future__ import annotations

import json
import logging
import time
from secrets import token_hex
from typing import TYPE_CHECKING, Any

import docker
import httpx
from docker.types import Mount

if TYPE_CHECKING:
    from app.main import Launch, ServerSpec

NETWORK = "mcp-managed"
CONTAINER_PREFIX = "mcp-managed-"

logger = logging.getLogger("mcp-panel")


class StartupVerificationError(RuntimeError):
    """A managed container started but never completed the MCP handshake.

    Carries the container's own output so the panel can report the real cause
    (a package that does not support this platform, a crash on boot) instead of
    only "the handshake timed out".
    """

    def __init__(self, message: str, logs: str = ""):
        super().__init__(message)
        self.logs = logs


# supergateway images run as root with HOME=/root; package/stdio servers need a
# writable scratch directory.  Only /tmp stays on tmpfs: it holds files that are
# meaningless once the process exits.
MANAGED_TMPFS = {
    "/tmp": "rw,exec,nosuid,nodev,size=64m",
}
# npx caches under ~/.npm and uvx under ~/.cache/uv.  Those caches go on named
# volumes instead of tmpfs so a restarted container reuses the packages it
# already downloaded: as tmpfs they were wiped on every restart, which forced a
# full re-download (slow first request, connection errors while the port was
# still closed) and their pages counted against mem_limit.  Each path gets its
# own volume: caching tools own the whole directory, so sharing one volume
# between npm and uv would let the two write over each other's layout.
# Volumes are per transport, not per container, so a replacement candidate and
# the container it replaces share a cache; npm's cacache and uv's cache are both
# written atomically, so concurrent reads from the two are safe.
MANAGED_CACHE_MOUNTS = {
    "npm": "/root/.npm",
    "uv": "/root/.cache",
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

    @classmethod
    def cache_volume_name(cls, slug: str, transport: str, kind: str) -> str:
        return f"{cls.container_name(slug)}-{transport}-{kind}-cache"

    def ensure_volumes(self, slug: str, transport: str) -> None:
        """Create the npx/uvx cache volumes a container binds to.

        Volumes are addressed by name, so Docker only has to be told to create
        them once; every later ``run`` reuses the populated cache.
        """
        for kind in MANAGED_CACHE_MOUNTS:
            name = self.cache_volume_name(slug, transport, kind)
            try:
                self._docker().volumes.get(name)
            except docker.errors.NotFound:
                self._docker().volumes.create(name=name, labels={"mcp-panel.managed": "true", "mcp-panel.slug": slug})

    def cache_volume_names(self, slug: str, transport: str | None = None) -> list[str]:
        """Return the names of the cache volumes belonging to one service."""
        transports = ("streamable-http", "sse") if transport is None else (transport,)
        return [self.cache_volume_name(slug, item, kind) for item in transports for kind in MANAGED_CACHE_MOUNTS]

    def remove_volumes(self, slug: str) -> None:
        """Drop this service's cache volumes; called when the service is deleted."""
        for name in self.cache_volume_names(slug):
            self._remove_volume(name)

    @staticmethod
    def volume_labels(volume) -> dict[str, str]:
        """Read a volume's labels.

        docker-py's ``Volume`` model exposes only ``name``, so the labels have
        to come from the raw API payload.
        """
        return volume.attrs.get("Labels") or {}

    def _remove_volume(self, name: str) -> None:
        try:
            self._docker().volumes.get(name).remove(force=True)
        except docker.errors.NotFound:
            pass
        except Exception:  # pragma: no cover - a stuck volume must not block deletion
            logger.warning("failed to remove cache volume name=%s", name, exc_info=True)

    def ensure_network(self) -> None:
        try:
            self._docker().networks.get(NETWORK)
        except docker.errors.NotFound:
            self._docker().networks.create(NETWORK, driver="bridge")

    def _run(self, spec: ServerSpec, launch: Launch, name: str, transport: str):
        self.ensure_volumes(spec.slug, transport)
        mounts = [
            Mount(target=path, source=self.cache_volume_name(spec.slug, transport, kind), type="volume")
            for kind, path in MANAGED_CACHE_MOUNTS.items()
        ]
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
            mounts=mounts,
            labels={"mcp-panel.managed": "true", "mcp-panel.slug": spec.slug, "mcp-panel.transport": transport},
        )

    def start(self, spec: ServerSpec, launch: Launch, sse_launch: Launch | None) -> str:
        created = []
        try:
            created.append(self._run(spec, launch, self.container_name(spec.slug), "streamable-http"))
            if sse_launch is not None:
                created.append(self._run(spec, sse_launch, self.sse_container_name(spec.slug), "sse"))
            self._verify_startup(self.target(spec.slug), self.sse_target(spec.slug) if sse_launch else None)
        except Exception as error:
            # Only remove containers created by this attempt.  A name conflict
            # must never delete an already-running service with the same slug.
            # Cleanup failures must not hide the startup failure or stop cleanup.
            logs = self._report_startup_failure(spec.slug, created, error)
            for container in created:
                try:
                    self._remove_container(container)
                except Exception:
                    pass
            raise self._startup_error(error, logs) from error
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

    @staticmethod
    def _container_logs(container, tail: int = 40) -> str:
        """Return the container's last log lines, or an empty string.

        Called right before a failed candidate is deleted: once the container
        is gone its output is unrecoverable, and for a stdio MCP that output is
        the only place the real cause appears (a missing platform binary, a bad
        package name, a crash on startup) as opposed to the generic "the MCP
        handshake never completed" the verifier raises.
        """
        if container is None:
            return ""
        try:
            output = container.logs(tail=tail)
        except Exception:  # pragma: no cover - logging must never mask the failure
            return ""
        if isinstance(output, bytes):
            return output.decode("utf-8", "replace").strip()
        return str(output).strip()

    def _report_startup_failure(self, slug: str, containers, error: BaseException) -> str:
        """Log why a candidate container never became ready.

        Returns the combined container output (possibly empty).  This must not
        raise: the caller still has to delete the failed containers, so it wraps
        the original error after cleanup.
        """
        chunks = [
            f"[{getattr(container, 'name', '?')}]\n{logs}"
            for container in containers
            if (logs := self._container_logs(container))
        ]
        combined = "\n".join(chunks)
        if combined:
            logger.warning(
                "candidate container failed slug=%s error=%s\n--- container output ---\n%s",
                slug,
                error,
                combined,
            )
        return combined

    @staticmethod
    def _startup_error(error: BaseException, logs: str) -> BaseException:
        """Attach the container output to the failure the panel will report."""
        if not logs:
            return error
        summary = " ".join(logs.split())[:400]
        return StartupVerificationError(f"{error}；容器输出：{summary}", logs)

    def replace(self, spec: ServerSpec, launch: Launch, sse_launch: Launch | None) -> str:
        final_name = self.container_name(spec.slug)
        sse_final_name = self.sse_container_name(spec.slug)
        suffix = token_hex(4)
        candidate_name = f"{final_name}-candidate-{suffix}"
        sse_candidate_name = f"{sse_final_name}-candidate-{suffix}"
        candidate = self._run(spec, launch, candidate_name, "streamable-http")
        sse_candidate = None
        try:
            self._verify_target(self.target_for_name(candidate_name))
            if sse_launch is not None:
                sse_candidate = self._run(spec, sse_launch, sse_candidate_name, "sse")
                self._verify_health(self.target_for_name(sse_candidate_name))
        except Exception as error:
            # Hold the objects this attempt created instead of looking them up
            # again: a container that existed before this call is not ours to
            # delete, and a lookup can miss a container that is already gone.
            logs = self._report_startup_failure(spec.slug, [candidate, sse_candidate], error)
            self._remove_container(candidate)
            self._remove_container(sse_candidate)
            raise self._startup_error(error, logs) from error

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
        if sse_launch is None:
            # The service no longer runs an SSE container, so its cache volumes
            # would never be mounted again.  Drop them instead of leaving them on disk.
            for name in self.cache_volume_names(spec.slug, "sse"):
                self._remove_volume(name)
        return self.status(spec.slug, spec.enable_sse)

    def remove(self, slug: str) -> None:
        for name in (self.container_name(slug), self.sse_container_name(slug)):
            self._remove_container(self._existing_container(name))
        self.remove_volumes(slug)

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
        # Cache volumes outlive containers by design, so an orphaned service's
        # volumes would otherwise linger forever.  Service deletion removes them
        # eagerly; this catches a crash between the two steps.
        try:
            volumes = self._docker().volumes.list(filters={"label": ["mcp-panel.managed=true"]})
        except Exception:  # pragma: no cover - a volume listing failure must not block startup
            logger.warning("failed to list managed volumes during reconcile", exc_info=True)
            return
        for volume in volumes:
            slug = self.volume_labels(volume).get("mcp-panel.slug", "")
            if slug and slug not in known_slugs:
                try:
                    volume.remove(force=True)
                except Exception:  # pragma: no cover
                    logger.warning("failed to remove orphaned volume name=%s", volume.name, exc_info=True)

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
