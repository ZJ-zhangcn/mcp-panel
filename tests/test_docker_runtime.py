from app.main import Launch, ServerSpec


def test_docker_runtime_reconciles_orphan_containers_on_startup():
    from app.runtime import DockerRuntime

    class Container:
        def __init__(self, slug, name):
            self.labels = {"mcp-panel.managed": "true", "mcp-panel.slug": slug}
            self.name = name
            self.removed = False

        def remove(self, force):
            self.removed = True

    orphan = Container("gone-service", "mcp-managed-gone-service")
    candidate = Container("live-service", "mcp-managed-live-service-candidate-a1b2")
    previous = Container("live-service", "mcp-managed-live-service-previous-c3d4")
    kept = Container("live-service", "mcp-managed-live-service")
    unmanaged = Container("other", "unrelated-container")
    unmanaged.labels = {}

    class Containers:
        def list(self, all, filters):
            assert all is True
            assert filters == {"label": ["mcp-panel.managed=true"]}
            return [orphan, candidate, previous, kept, unmanaged]

    class Volume:
        def __init__(self, slug, name):
            # Mirrors docker-py's Volume model, which exposes labels only through
            # the raw API payload, never as an attribute.
            self.attrs = {"Labels": {"mcp-panel.managed": "true", "mcp-panel.slug": slug}}
            self.name = name
            self.removed = False

        def remove(self, force):
            assert force is True
            self.removed = True

    orphan_volume = Volume("gone-service", "mcp-managed-gone-service-streamable-http-cache")
    kept_volume = Volume("live-service", "mcp-managed-live-service-streamable-http-cache")
    unmanaged_volume = Volume("other", "unrelated-volume")
    unmanaged_volume.attrs = {}

    class Volumes:
        def list(self, filters):
            assert filters == {"label": ["mcp-panel.managed=true"]}
            return [orphan_volume, kept_volume, unmanaged_volume]

    class Client:
        containers = Containers()
        volumes = Volumes()

    DockerRuntime(client=Client()).reconcile({"live-service"})

    assert orphan.removed is True
    assert candidate.removed is True
    assert previous.removed is True
    assert kept.removed is False
    assert unmanaged.removed is False
    # Cache volumes outlive containers, so the orphaned service's volume has to
    # be dropped explicitly; the running service keeps its cache.
    assert orphan_volume.removed is True
    assert kept_volume.removed is False
    assert unmanaged_volume.removed is False


def test_docker_runtime_status_checks_both_transport_containers():
    from app.runtime import DockerRuntime

    class Container:
        def __init__(self, name, status):
            self.name = name
            self.status = status

    class Containers:
        def __init__(self, statuses):
            self.statuses = statuses

        def list(self, all, filters):
            assert all is True
            result = []
            for name, status in zip(
                ("mcp-managed-svc", "mcp-managed-svc-sse"), self.statuses
            ):
                if status != "missing":
                    result.append(Container(name, status))
            return result

    class Client:
        def __init__(self, statuses):
            self.containers = Containers(statuses)

    assert DockerRuntime(client=Client(["running", "running"])).status("svc") == "running"
    assert DockerRuntime(client=Client(["running", "missing"])).status("svc") == "starting"
    assert DockerRuntime(client=Client(["missing", "running"])).status("svc") == "starting"
    assert DockerRuntime(client=Client(["missing", "missing"])).status("svc") == "missing"


def test_docker_runtime_creates_an_isolated_restartable_mcp_container(monkeypatch):
    from app.runtime import DockerRuntime

    class Networks:
        def __init__(self):
            self.created = []

        def get(self, name):
            raise __import__("docker").errors.NotFound("missing")

        def create(self, name, driver):
            self.created.append((name, driver))

    class Containers:
        def __init__(self):
            self.runs = []

        def run(self, image, **kwargs):
            self.runs.append((image, kwargs))

    class Volumes:
        def __init__(self):
            self.created = []

        def get(self, name):
            raise __import__("docker").errors.NotFound("missing")

        def create(self, name, labels):
            self.created.append(name)

    class Client:
        def __init__(self):
            self.networks = Networks()
            self.containers = Containers()
            self.volumes = Volumes()

    client = Client()
    runtime = DockerRuntime(client=client)
    spec = ServerSpec(
        name="GitHub",
        slug="github",
        runtime="npx",
        arguments=["@modelcontextprotocol/server-github"],
        environment={"GITHUB_TOKEN": "private"},
    )
    launch = Launch(
        image="supercorp/supergateway:3.4.3",
        command=["--stdio", "npx -y @modelcontextprotocol/server-github"],
        environment={"GITHUB_TOKEN": "private"},
    )
    sse_launch = Launch(
        image="supercorp/supergateway:3.4.3",
        command=["--stdio", "npx -y @modelcontextprotocol/server-github", "--outputTransport", "sse"],
        environment={"GITHUB_TOKEN": "private"},
    )

    runtime.ensure_network()
    checked = []
    monkeypatch.setattr(
        runtime,
        "_verify_target",
        lambda target, **kwargs: checked.append(("http", target, kwargs["deadline"])),
    )
    monkeypatch.setattr(
        runtime,
        "_verify_health",
        lambda target, **kwargs: checked.append(("sse", target, kwargs["deadline"])),
    )
    status = runtime.start(spec, launch, sse_launch)

    assert status == "starting"
    assert [item[:2] for item in checked] == [
        ("http", "http://mcp-managed-github:8000"),
        ("sse", "http://mcp-managed-github-sse:8000"),
    ]
    assert checked[0][2] == checked[1][2]
    assert client.networks.created == [("mcp-managed", "bridge")]
    image, options = client.containers.runs[0]
    assert image == launch.image
    assert options["name"] == "mcp-managed-github"
    assert options["network"] == "mcp-managed"
    assert options["restart_policy"] == {"Name": "unless-stopped"}
    assert options["labels"]["mcp-panel.slug"] == "github"
    assert options["labels"]["mcp-panel.transport"] == "streamable-http"
    assert options["environment"] == {"GITHUB_TOKEN": "private"}
    assert options["cap_drop"] == ["ALL"]
    assert options["security_opt"] == ["no-new-privileges:true"]
    assert options["pids_limit"] == 256
    assert options["read_only"] is True
    assert options["tmpfs"] == {"/tmp": "rw,exec,nosuid,nodev,size=64m"}
    # The package caches live on named volumes so a restart reuses them.
    assert [(mount["Type"], mount["Source"], mount["Target"]) for mount in options["mounts"]] == [
        ("volume", "mcp-managed-github-streamable-http-npm-cache", "/root/.npm"),
        ("volume", "mcp-managed-github-streamable-http-uv-cache", "/root/.cache"),
    ]
    sse_image, sse_options = client.containers.runs[1]
    assert sse_image == sse_launch.image
    assert sse_options["name"] == "mcp-managed-github-sse"
    assert sse_options["labels"]["mcp-panel.transport"] == "sse"
    assert sse_options["environment"] == {"GITHUB_TOKEN": "private"}
    for key in ("cap_drop", "security_opt", "pids_limit", "read_only", "tmpfs"):
        assert sse_options[key] == options[key]
    # The two transports of one service never share a cache directory.
    assert {mount["Source"] for mount in sse_options["mounts"]} == {
        "mcp-managed-github-sse-npm-cache",
        "mcp-managed-github-sse-uv-cache",
    }
    assert sorted(client.volumes.created) == [
        "mcp-managed-github-sse-npm-cache",
        "mcp-managed-github-sse-uv-cache",
        "mcp-managed-github-streamable-http-npm-cache",
        "mcp-managed-github-streamable-http-uv-cache",
    ]


def test_docker_runtime_skips_the_sse_container_when_it_is_disabled(monkeypatch):
    from app.runtime import DockerRuntime

    class Networks:
        def get(self, name):
            return object()

    class Containers:
        def __init__(self):
            self.runs = []

        def run(self, image, **kwargs):
            self.runs.append((image, kwargs))

    class Volumes:
        def get(self, name):
            raise __import__("docker").errors.NotFound("missing")

        def create(self, name, labels):
            return name

    class Client:
        def __init__(self):
            self.networks = Networks()
            self.containers = Containers()
            self.volumes = Volumes()

    client = Client()
    runtime = DockerRuntime(client=client)
    spec = ServerSpec(
        "GitHub", "github", "npx", ["github-mcp"], {}, enable_sse=False
    )
    launch = Launch("supercorp/supergateway:3.4.3", ["--stdio", "npx -y github-mcp"], {})
    sse_checked = []
    monkeypatch.setattr(runtime, "_verify_target", lambda target, **kwargs: {"status": "ready"})
    monkeypatch.setattr(
        runtime, "_verify_health", lambda target, **kwargs: sse_checked.append(target)
    )

    status = runtime.start(spec, launch, None)

    assert status == "starting"
    assert [options["name"] for _, options in client.containers.runs] == ["mcp-managed-github"]
    # Nothing is polled over SSE when no SSE container was started.
    assert sse_checked == []


def test_docker_runtime_status_ignores_the_missing_sse_container(monkeypatch):
    from app.runtime import DockerRuntime

    class Container:
        def __init__(self, name, status):
            self.name = name
            self.status = status

    class Containers:
        def list(self, all, filters):
            # Only the Streamable HTTP container exists for this service.
            assert filters == {"name": "^(mcp-managed-svc)$"}
            return [Container("mcp-managed-svc", "running")]

    class Client:
        containers = Containers()

    assert DockerRuntime(client=Client()).status("svc", enable_sse=False) == "running"


def test_docker_runtime_removes_the_old_sse_container_when_sse_is_disabled(monkeypatch):
    from app.runtime import DockerRuntime

    class Container:
        def __init__(self, name, status=None):
            self.name = name
            self.status = status
            self.actions = []

        def rename(self, name):
            self.actions.append(("rename", name))
            self.name = name

        def remove(self, force):
            self.actions.append(("remove", force))

    existing_http = Container("mcp-managed-github")
    existing_sse = Container("mcp-managed-github-sse")

    class Containers:
        def __init__(self):
            self.candidates = []

        def get(self, name):
            if name == "mcp-managed-github":
                return existing_http
            if name == "mcp-managed-github-sse":
                return existing_sse
            raise __import__("docker").errors.NotFound("missing")

        def list(self, all, filters):
            # Only the container currently serving the final name exists; after
            # the swap that is the former candidate.
            return [item for item in self.candidates if item.name == "mcp-managed-github"]

        def run(self, image, **kwargs):
            container = Container(kwargs["name"], "running")
            self.candidates.append(container)
            return container

    class Volumes:
        def __init__(self):
            self.removed = []

        def get(self, name):
            client = self

            class Volume:
                def __init__(self, volume_name):
                    self.name = volume_name

                def remove(self, force):
                    assert force is True
                    client.removed.append(self.name)

            return Volume(name)

        def create(self, name, labels):
            return name

    class Client:
        def __init__(self):
            self.containers = Containers()
            self.volumes = Volumes()

    client = Client()
    runtime = DockerRuntime(client=client)
    spec = ServerSpec("GitHub", "github", "npx", ["github-mcp"], {}, enable_sse=False)
    launch = Launch("supercorp/supergateway:3.4.3", ["--stdio", "npx -y github-mcp"], {})
    monkeypatch.setattr(runtime, "_verify_target", lambda target, **kwargs: {"status": "ready"})

    status = runtime.replace(spec, launch, None)

    assert status == "running"
    # The old SSE container is dropped: no new SSE container replaced it.
    assert existing_sse.name == "mcp-managed-github-sse"
    assert ("remove", True) in existing_sse.actions
    assert ("remove", True) in existing_http.actions
    # The SSE cache volumes would never be mounted again, so they are dropped too.
    assert client.volumes.removed == [
        "mcp-managed-github-sse-npm-cache",
        "mcp-managed-github-sse-uv-cache",
    ]


def test_docker_runtime_removes_cache_volumes_with_the_service():
    from app.runtime import DockerRuntime

    removed = []

    class Volume:
        def __init__(self, name):
            self.name = name

        def remove(self, force):
            assert force is True
            removed.append(self.name)

    class Volumes:
        def get(self, name):
            return Volume(name)

    class Containers:
        def get(self, name):
            raise __import__("docker").errors.NotFound("missing")

    class Client:
        containers = Containers()
        volumes = Volumes()

    DockerRuntime(client=Client()).remove("github")

    assert removed == [
        "mcp-managed-github-streamable-http-npm-cache",
        "mcp-managed-github-streamable-http-uv-cache",
        "mcp-managed-github-sse-npm-cache",
        "mcp-managed-github-sse-uv-cache",
    ]


def test_docker_runtime_reuses_an_existing_cache_volume_instead_of_recreating_it():
    from app.runtime import DockerRuntime

    created = []

    class Volume:
        def __init__(self, name):
            self.name = name

    class Volumes:
        def get(self, name):
            return Volume(name)

        def create(self, name, labels):
            created.append((name, labels))
            return Volume(name)

    class Client:
        volumes = Volumes()

    runtime = DockerRuntime(client=Client())

    runtime.ensure_volumes("github", "streamable-http")
    # The volume already exists, so no create call reaches Docker.
    assert created == []

    assert runtime.cache_volume_names("github") == [
        "mcp-managed-github-streamable-http-npm-cache",
        "mcp-managed-github-streamable-http-uv-cache",
        "mcp-managed-github-sse-npm-cache",
        "mcp-managed-github-sse-uv-cache",
    ]
    assert runtime.cache_volume_names("github", "sse") == [
        "mcp-managed-github-sse-npm-cache",
        "mcp-managed-github-sse-uv-cache",
    ]


def test_managed_container_tmpfs_only_holds_scratch_files():
    from app.runtime import MANAGED_CACHE_MOUNTS, MANAGED_TMPFS

    assert set(MANAGED_TMPFS) == {"/tmp"}
    assert all("size=" in options for options in MANAGED_TMPFS.values())
    # Package caches are persistent volumes, never tmpfs.
    assert sorted(MANAGED_CACHE_MOUNTS.values()) == ["/root/.cache", "/root/.npm"]
    assert not set(MANAGED_CACHE_MOUNTS.values()) & set(MANAGED_TMPFS)


def _size_mb(value: str) -> int:
    assert value.endswith("m")
    return int(value.removesuffix("m"))


def test_managed_tmpfs_total_stays_below_the_memory_limit():
    from app.runtime import MANAGED_TMPFS

    total = sum(_size_mb(options.split("size=")[1].split(",")[0]) for options in MANAGED_TMPFS.values())
    assert total <= 512


def test_docker_runtime_start_does_not_remove_existing_container_on_name_conflict():
    from app.runtime import DockerRuntime

    class Container:
        def __init__(self, name):
            self.name = name
            self.removed = False

        def remove(self, force):
            assert force is True
            self.removed = True

    class Containers:
        def __init__(self):
            self.existing = Container("mcp-managed-existing")

        def run(self, _image, **kwargs):
            assert kwargs["name"] == "mcp-managed-existing"
            raise RuntimeError("name conflict")

        def get(self, name):
            if name == "mcp-managed-existing":
                return self.existing
            raise __import__("docker").errors.NotFound("missing")

    class Volumes:
        def get(self, name):
            return object()

    class Client:
        def __init__(self):
            self.containers = Containers()
            self.volumes = Volumes()

    client = Client()
    runtime = DockerRuntime(client=client)
    spec = ServerSpec("Existing", "existing", "uvx", ["existing-mcp"], {})
    launch = Launch("uvx-image", ["--stdio", "uvx existing-mcp"], {})

    try:
        runtime.start(spec, launch, launch)
    except RuntimeError:
        pass
    else:
        raise AssertionError("expected the container name conflict")

    assert client.containers.existing.removed is False


def test_docker_runtime_defers_docker_connection_until_an_action(monkeypatch):
    from app.runtime import DockerRuntime

    connected = False

    def from_env():
        nonlocal connected
        connected = True
        raise AssertionError("Docker should not be contacted during panel startup")

    monkeypatch.setattr("app.runtime.docker.from_env", from_env)

    DockerRuntime()

    assert connected is False


def test_docker_runtime_uses_the_standard_http_port_for_every_panel_managed_service():
    from app.runtime import DockerRuntime

    runtime = DockerRuntime()

    assert runtime.target("grok-search") == "http://mcp-managed-grok-search:8000"
    assert runtime.target("github") == "http://mcp-managed-github:8000"
    assert runtime.sse_target("github") == "http://mcp-managed-github-sse:8000"


def test_docker_runtime_exposes_safe_tool_summaries_for_the_panel():
    from app.runtime import DockerRuntime

    tools = DockerRuntime._tool_summaries(
        [
            {
                "name": "search_web",
                "description": "Search indexed web pages.",
                "inputSchema": {"type": "object", "properties": {"query": {"type": "string"}}},
            },
            {"name": "server_status"},
        ]
    )

    assert tools == [
        {"name": "search_web", "description": "Search indexed web pages."},
        {"name": "server_status", "description": ""},
    ]


def test_docker_runtime_returns_mcp_server_info_from_handshake(monkeypatch):
    from app.runtime import DockerRuntime

    class Response:
        def __init__(self, payload, headers=None):
            self.payload = payload
            self.headers = headers or {"content-type": "application/json"}

        def raise_for_status(self):
            return None

        def json(self):
            return self.payload

    class Client:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def post(self, _url, *, headers, json, timeout=None):
            if json.get("method") == "initialize":
                return Response(
                    {"result": {"serverInfo": {"name": "grok-search", "version": "0.2.9"}}},
                    {"content-type": "application/json", "mcp-session-id": "test-session"},
                )
            if json.get("method") == "tools/list":
                return Response({"result": {"tools": []}})
            return Response({})

    monkeypatch.setattr("app.runtime.httpx.Client", lambda timeout: Client())

    result = DockerRuntime()._handshake("http://mcp:8000")

    assert result["server_info"] == {"name": "grok-search", "version": "0.2.9"}


def test_docker_runtime_verifies_a_candidate_before_replacing_a_running_service(monkeypatch):
    from app.runtime import DockerRuntime

    class Container:
        def __init__(self, containers, name):
            self.containers = containers
            self.name = name
            self.status = "running"
            self.renamed = []
            self.removed = False

        def reload(self):
            return None

        def rename(self, name):
            self.renamed.append(name)
            self.containers.by_name.pop(self.name, None)
            self.name = name
            self.containers.by_name[name] = self

        def remove(self, force):
            assert force is True
            self.removed = True
            self.containers.by_name.pop(self.name, None)

    class Containers:
        def __init__(self):
            self.by_name = {}
            self.old = Container(self, "mcp-managed-github")
            self.old_sse = Container(self, "mcp-managed-github-sse")
            self.by_name = {self.old.name: self.old, self.old_sse.name: self.old_sse}
            self.runs = []

        def run(self, image, **kwargs):
            self.runs.append((image, kwargs))
            candidate = Container(self, kwargs["name"])
            self.by_name[candidate.name] = candidate
            return candidate

        def get(self, name):
            if name in self.by_name:
                return self.by_name[name]
            raise __import__("docker").errors.NotFound("missing")

        def list(self, all, filters):
            return list(self.by_name.values())

    class Volumes:
        def get(self, name):
            return object()

        def create(self, name, labels):
            return name

    class Client:
        def __init__(self):
            self.containers = Containers()
            self.volumes = Volumes()

    client = Client()
    runtime = DockerRuntime(client=client)
    checked = []
    health_checked = []
    monkeypatch.setattr(runtime, "_verify_target", lambda target, **kwargs: checked.append(target))
    monkeypatch.setattr(runtime, "_verify_health", lambda target, **kwargs: health_checked.append(target))
    spec = ServerSpec("GitHub", "github", "npx", ["github-mcp"], {"TOKEN": "new"})
    launch = Launch("supercorp/supergateway:3.4.3", ["--stdio", "npx -y github-mcp"], {"TOKEN": "new"})
    sse_launch = Launch("supercorp/supergateway:3.4.3", ["--stdio", "npx -y github-mcp", "--outputTransport", "sse"], {"TOKEN": "new"})

    status = runtime.replace(spec, launch, sse_launch)

    assert status == "running"
    assert client.containers.runs[0][1]["name"].startswith("mcp-managed-github-candidate-")
    assert client.containers.runs[1][1]["name"].startswith("mcp-managed-github-sse-candidate-")
    assert checked == [f"http://{client.containers.runs[0][1]['name']}:8000"]
    assert health_checked == [f"http://{client.containers.runs[1][1]['name']}:8000"]
    assert client.containers.old.renamed[0].startswith("mcp-managed-github-previous-")
    assert client.containers.old.removed is True
    assert client.containers.old_sse.renamed[0].startswith("mcp-managed-github-sse-previous-")
    assert client.containers.old_sse.removed is True
    assert client.containers.by_name["mcp-managed-github"].name == "mcp-managed-github"
    assert client.containers.by_name["mcp-managed-github-sse"].name == "mcp-managed-github-sse"


def test_docker_runtime_start_verifies_both_transports_and_removes_only_created_containers(monkeypatch):
    from app.runtime import DockerRuntime

    class Container:
        def __init__(self, name):
            self.name = name
            self.removed = False

        def remove(self, force):
            assert force is True
            self.removed = True

    existing = Container("mcp-managed-github-sse")
    created = []

    class Containers:
        def run(self, _image, **kwargs):
            if kwargs["name"] == "mcp-managed-github-sse":
                raise RuntimeError("name conflict")
            container = Container(kwargs["name"])
            created.append(container)
            return container

    class Volumes:
        def get(self, name):
            raise __import__("docker").errors.NotFound("missing")

        def create(self, name, labels):
            return name

    class Client:
        containers = Containers()
        volumes = Volumes()

    runtime = DockerRuntime(client=Client())
    checked = []
    monkeypatch.setattr(runtime, "_verify_startup", lambda http, sse: checked.extend((http, sse)))
    spec = ServerSpec("GitHub", "github", "npx", ["github-mcp"], {})
    launch = Launch("image", ["--stdio", "npx github-mcp"], {})

    try:
        runtime.start(spec, launch, launch)
    except RuntimeError as error:
        assert str(error) == "name conflict"
    else:
        raise AssertionError("expected the second container name conflict")

    assert checked == []
    assert existing.removed is False
    assert [container.removed for container in created] == [True]


def test_docker_runtime_start_removes_both_new_containers_when_verification_fails(monkeypatch):
    from app.runtime import DockerRuntime

    class Container:
        def __init__(self, name):
            self.name = name
            self.removed = False

        def remove(self, force):
            assert force is True
            self.removed = True

    containers = []

    class Containers:
        def run(self, _image, **kwargs):
            container = Container(kwargs["name"])
            containers.append(container)
            return container

    class Volumes:
        def get(self, name):
            raise __import__("docker").errors.NotFound("missing")

        def create(self, name, labels):
            return name

    class Client:
        containers = Containers()
        volumes = Volumes()

    runtime = DockerRuntime(client=Client())
    checked = []

    def verify_target(target, **kwargs):
        checked.append(("streamable", target))
        raise RuntimeError("MCP handshake failed")

    def verify_health(target, **kwargs):
        checked.append(("sse", target))

    monkeypatch.setattr(runtime, "_verify_target", verify_target)
    monkeypatch.setattr(runtime, "_verify_health", verify_health)
    spec = ServerSpec("GitHub", "github", "npx", ["github-mcp"], {})
    launch = Launch("image", ["--stdio", "npx github-mcp"], {})

    try:
        runtime.start(spec, launch, launch)
    except RuntimeError as error:
        assert str(error) == "MCP handshake failed"
    else:
        raise AssertionError("expected candidate verification failure")

    assert checked == [("streamable", "http://mcp-managed-github:8000")]
    assert [container.removed for container in containers] == [True, True]


def test_docker_runtime_start_cleans_up_after_sse_verification_failure(monkeypatch):
    from app.runtime import DockerRuntime

    class Container:
        def __init__(self, name, fail_remove=False):
            self.name = name
            self.removed = False
            self.fail_remove = fail_remove

        def remove(self, force):
            assert force is True
            self.removed = True
            if self.fail_remove:
                raise RuntimeError("cleanup failed")

    containers = []

    class DockerContainers:
        def run(self, _image, **kwargs):
            container = Container(kwargs["name"], fail_remove=kwargs["name"] == "mcp-managed-github")
            containers.append(container)
            return container

    class Volumes:
        def get(self, name):
            raise __import__("docker").errors.NotFound("missing")

        def create(self, name, labels):
            return name

    class Client:
        containers = DockerContainers()
        volumes = Volumes()

    runtime = DockerRuntime(client=Client())
    checks = []

    def verify_http(target, **kwargs):
        checks.append(("http", target))

    def verify_sse(target, **kwargs):
        checks.append(("sse", target))
        raise RuntimeError("SSE health check failed")

    monkeypatch.setattr(runtime, "_verify_target", verify_http)
    monkeypatch.setattr(runtime, "_verify_health", verify_sse)
    spec = ServerSpec("GitHub", "github", "npx", ["github-mcp"], {})
    launch = Launch("image", ["--stdio", "npx github-mcp"], {})

    try:
        runtime.start(spec, launch, launch)
    except RuntimeError as error:
        assert str(error) == "SSE health check failed"
    else:
        raise AssertionError("expected SSE verification failure")

    assert checks == [
        ("http", "http://mcp-managed-github:8000"),
        ("sse", "http://mcp-managed-github-sse:8000"),
    ]
    assert [container.removed for container in containers] == [True, True]


def test_startup_failure_reports_the_container_output_before_removing_it(monkeypatch):
    from app.runtime import DockerRuntime, StartupVerificationError

    class Container:
        def __init__(self, name):
            self.name = name
            self.removed = False

        def logs(self, tail):
            assert tail == 40
            return (
                b"stdout | Unsupported platform: linux-x64\n"
                b"stdout | Supported: darwin-x64, darwin-arm64, win32-x64\n"
            )

        def remove(self, force):
            assert force is True
            self.removed = True

    containers = []

    class Containers:
        def run(self, _image, **kwargs):
            container = Container(kwargs["name"])
            containers.append(container)
            return container

    class Volumes:
        def get(self, name):
            return object()

    class Client:
        containers = Containers()
        volumes = Volumes()

    runtime = DockerRuntime(client=Client())

    def verify_target(target, **kwargs):
        raise RuntimeError("服务未在 45 秒内完成 MCP 初始化")

    monkeypatch.setattr(runtime, "_verify_target", verify_target)
    spec = ServerSpec("GitHub", "github", "npx", ["github-mcp"], {})
    launch = Launch("image", ["--stdio", "npx github-mcp"], {})

    try:
        runtime.start(spec, launch, None)
    except StartupVerificationError as error:
        assert "服务未在 45 秒内完成 MCP 初始化" in str(error)
        # The package's own complaint is what makes the failure diagnosable.
        assert "Unsupported platform: linux-x64" in str(error)
        assert "Unsupported platform: linux-x64" in error.logs
    else:
        raise AssertionError("expected a StartupVerificationError")

    # The container was still removed even though the error carries its logs.
    assert [container.removed for container in containers] == [True]


def test_replace_failure_keeps_the_running_service_and_reports_candidate_output(monkeypatch):
    from app.runtime import DockerRuntime, StartupVerificationError

    class Container:
        def __init__(self, name):
            self.name = name
            self.removed = False

        def logs(self, tail):
            return b"stdout | Unsupported platform: linux-x64\n"

        def remove(self, force):
            self.removed = True

        def rename(self, name):
            raise AssertionError("a failed candidate must never be swapped in")

    running = Container("mcp-managed-github")

    class Containers:
        def __init__(self):
            self.candidates = []

        def run(self, _image, **kwargs):
            container = Container(kwargs["name"])
            self.candidates.append(container)
            return container

        def get(self, name):
            if name == "mcp-managed-github":
                return running
            raise __import__("docker").errors.NotFound("missing")

        def list(self, all, filters):
            return [running]

    class Volumes:
        def get(self, name):
            return object()

    class Client:
        def __init__(self):
            self.containers = Containers()
            self.volumes = Volumes()

    client = Client()
    runtime = DockerRuntime(client=client)

    def verify_sse(target, **kwargs):
        raise RuntimeError("SSE 服务未在 45 秒内就绪")

    monkeypatch.setattr(runtime, "_verify_target", lambda target, **kwargs: {"status": "ready"})
    monkeypatch.setattr(runtime, "_verify_health", verify_sse)
    spec = ServerSpec("GitHub", "github", "npx", ["github-mcp"], {}, enable_sse=True)
    launch = Launch("image", ["--stdio", "npx github-mcp"], {})

    try:
        runtime.replace(spec, launch, launch)
    except StartupVerificationError as error:
        assert "Unsupported platform: linux-x64" in str(error)
    else:
        raise AssertionError("expected the SSE verification failure")

    # Both candidates are cleaned up; the live container is untouched.
    assert [container.removed for container in client.containers.candidates] == [True, True]
    assert running.removed is False


def test_startup_verification_shares_one_45_second_deadline(monkeypatch):
    from app.runtime import DockerRuntime

    now = 100.0
    deadlines = []

    monkeypatch.setattr("app.runtime.time.monotonic", lambda: now)

    class Runtime(DockerRuntime):
        def _verify_target(self, target, *, deadline=None):
            deadlines.append(("http", target, deadline))

        def _verify_health(self, target, *, deadline=None):
            deadlines.append(("sse", target, deadline))

    Runtime()._verify_startup("http://mcp:8000", "http://mcp-sse:8000")

    assert deadlines == [
        ("http", "http://mcp:8000", 145.0),
        ("sse", "http://mcp-sse:8000", 145.0),
    ]


def test_handshake_bounds_each_http_request_by_remaining_deadline(monkeypatch):
    from app.runtime import DockerRuntime

    now = 10.0
    monkeypatch.setattr("app.runtime.time.monotonic", lambda: now)

    class Response:
        headers = {"content-type": "application/json"}

        def raise_for_status(self):
            return None

        def json(self):
            return {"result": {"tools": []}}

    class Client:
        def __init__(self):
            self.timeouts = []
            self.methods = []

        def post(self, _url, *, headers, json, timeout):
            self.timeouts.append(timeout)
            self.methods.append(json.get("method"))
            nonlocal now
            if len(self.timeouts) == 1:
                now = 25.0
            return Response()

    client = Client()
    DockerRuntime()._handshake("http://mcp:8000", client, deadline=40.0)

    assert client.methods == ["initialize", "notifications/initialized", "tools/list"]
    assert client.timeouts == [30.0, 15.0, 15.0]


def test_handshake_does_not_issue_request_after_deadline(monkeypatch):
    import pytest

    from app.runtime import DockerRuntime

    class Client:
        def post(self, *_args, **_kwargs):
            raise AssertionError("request should not begin after the deadline")

    monkeypatch.setattr("app.runtime.time.monotonic", lambda: 50.0)

    with pytest.raises(RuntimeError, match="验证超过 45 秒时限"):
        DockerRuntime()._handshake("http://mcp:8000", Client(), deadline=49.0)
