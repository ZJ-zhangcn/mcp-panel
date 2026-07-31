from app.main import Launch, ServerSpec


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

    runtime.ensure_network()
    status = runtime.start(spec, launch)

    assert status == "starting"
    assert client.networks.created == [("mcp-managed", "bridge")]
    image, options = client.containers.runs[0]
    assert image == launch.image
    assert options["name"] == "mcp-managed-github"
    assert options["network"] == "mcp-managed"
    assert options["restart_policy"] == {"Name": "unless-stopped"}
    assert options["labels"]["mcp-panel.slug"] == "github"
    assert options["environment"] == {"GITHUB_TOKEN": "private"}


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


def test_docker_runtime_uses_grok_native_http_port_for_its_managed_target():
    from app.runtime import DockerRuntime

    runtime = DockerRuntime()

    assert runtime.target("grok-search") == "http://mcp-managed-grok-search:8080"


def test_docker_runtime_passes_builtin_verification_headers_to_every_mcp_request(monkeypatch):
    from app.runtime import DockerRuntime

    calls = []

    class Response:
        headers = {"content-type": "application/json"}

        def __init__(self, payload):
            self.payload = payload

        def raise_for_status(self):
            return None

        def json(self):
            return self.payload

    class Client:
        def __init__(self, timeout):
            self.timeout = timeout

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def post(self, url, *, headers, json):
            calls.append((url, headers, json["method"]))
            if json["method"] == "tools/list":
                return Response({"result": {"tools": [{"name": "web_search"}]}})
            return Response({"result": {}})

    monkeypatch.setattr("app.runtime.httpx.Client", Client)
    headers = {"X-Grok-Api-Key": "gateway-grok-key", "X-Tavily-Api-Key": "gateway-tavily-key"}

    verified = DockerRuntime().verify("grok-search", headers)

    assert verified == {"status": "ready", "tool_count": 1}
    assert [method for _, _, method in calls] == ["initialize", "notifications/initialized", "tools/list"]
    assert all(request_headers.items() >= headers.items() for _, request_headers, _ in calls)
