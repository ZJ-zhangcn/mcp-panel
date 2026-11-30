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

    class Client:
        containers = Containers()

    DockerRuntime(client=Client()).reconcile({"live-service"})

    assert orphan.removed is True
    assert candidate.removed is True
    assert previous.removed is True
    assert kept.removed is False
    assert unmanaged.removed is False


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


def test_docker_runtime_creates_an_isolated_restartable_mcp_container():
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

    class Client:
        def __init__(self):
            self.networks = Networks()
            self.containers = Containers()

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
    status = runtime.start(spec, launch, sse_launch)

    assert status == "starting"
    assert client.networks.created == [("mcp-managed", "bridge")]
    image, options = client.containers.runs[0]
    assert image == launch.image
    assert options["name"] == "mcp-managed-github"
    assert options["network"] == "mcp-managed"
    assert options["restart_policy"] == {"Name": "unless-stopped"}
    assert options["labels"]["mcp-panel.slug"] == "github"
    assert options["labels"]["mcp-panel.transport"] == "streamable-http"
    assert options["environment"] == {"GITHUB_TOKEN": "private"}
    sse_image, sse_options = client.containers.runs[1]
    assert sse_image == sse_launch.image
    assert sse_options["name"] == "mcp-managed-github-sse"
    assert sse_options["labels"]["mcp-panel.transport"] == "sse"
    assert sse_options["environment"] == {"GITHUB_TOKEN": "private"}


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

    class Client:
        def __init__(self):
            self.containers = Containers()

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

        def post(self, _url, *, headers, json):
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

    class Client:
        def __init__(self):
            self.containers = Containers()

    client = Client()
    runtime = DockerRuntime(client=client)
    checked = []
    health_checked = []
    monkeypatch.setattr(runtime, "_verify_target", lambda target: checked.append(target) or {"status": "ready"})
    monkeypatch.setattr(runtime, "_verify_health", lambda target: health_checked.append(target))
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
