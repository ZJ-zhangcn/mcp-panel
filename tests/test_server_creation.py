from fastapi.testclient import TestClient


class FakeRuntime:
    def __init__(self):
        self.launches = []
        self.removed = []
        self.verifications = []

    def ensure_network(self):
        return None

    def start(self, spec, launch):
        self.launches.append((spec, launch))
        return "running"

    def remove(self, slug):
        self.removed.append(slug)

    def status(self, slug):
        return "running"

    def verify(self, slug):
        self.verifications.append(slug)
        return {"status": "ready", "tool_count": 3}


def test_imported_npx_config_becomes_an_isolated_streamable_http_service(tmp_path):
    from app.main import create_app

    runtime = FakeRuntime()
    app = create_app(db_path=tmp_path / "panel.sqlite3", runtime=runtime)
    client = TestClient(app)

    response = client.post(
        "/api/servers",
        json={
            "name": "GitHub",
            "command": "npx",
            "args": ["-y", "@modelcontextprotocol/server-github"],
            "env": {"GITHUB_PERSONAL_ACCESS_TOKEN": "secret-value"},
        },
    )

    assert response.status_code == 201
    created = response.json()
    assert created["slug"] == "github"
    assert created["endpoint"] == "https://mcp.942645.xyz/github/mcp"
    assert created["env_keys"] == ["GITHUB_PERSONAL_ACCESS_TOKEN"]
    assert "secret-value" not in response.text

    spec, launch = runtime.launches[0]
    assert spec.runtime == "npx"
    assert launch.image == "supercorp/supergateway:3.4.3"
    assert launch.command == [
        "--stdio",
        "npx -y @modelcontextprotocol/server-github",
        "--outputTransport",
        "streamableHttp",
        "--port",
        "8000",
        "--streamableHttpPath",
        "/mcp",
        "--healthEndpoint",
        "/healthz",
    ]
    assert launch.environment == {"GITHUB_PERSONAL_ACCESS_TOKEN": "secret-value"}


def test_uvx_config_uses_the_uvx_runtime_image(tmp_path):
    from app.main import create_app

    runtime = FakeRuntime()
    app = create_app(db_path=tmp_path / "panel.sqlite3", runtime=runtime)
    client = TestClient(app)

    response = client.post(
        "/api/servers",
        json={
            "name": "Git tools",
            "command": "uvx",
            "args": ["mcp-server-git", "--repository", "/workspace"],
            "env": {},
            "stateful": True,
        },
    )

    assert response.status_code == 201
    _, launch = runtime.launches[0]
    assert launch.image == "supercorp/supergateway:3.4.3-uvx"
    assert launch.command[:2] == ["--stdio", "uvx mcp-server-git --repository /workspace"]
    assert "--stateful" in launch.command
    assert ["--sessionTimeout", "120000"] == launch.command[-2:]


def test_chinese_display_name_gets_a_stable_url_slug(tmp_path):
    from app.main import create_app

    runtime = FakeRuntime()
    client = TestClient(create_app(db_path=tmp_path / "panel.sqlite", runtime=runtime))
    response = client.post(
        "/api/servers",
        json={"name": "时间服务", "command": "uvx", "args": ["mcp-server-time"], "env": {}},
    )

    assert response.status_code == 201
    server = response.json()
    assert server["name"] == "时间服务"
    assert server["slug"].startswith("mcp-")
    assert server["endpoint"].endswith(f"/{server['slug']}/mcp")


def test_panel_lists_and_deletes_a_service_without_returning_its_secret(tmp_path):
    from app.main import create_app

    runtime = FakeRuntime()
    client = TestClient(create_app(db_path=tmp_path / "panel.sqlite3", runtime=runtime))
    created = client.post(
        "/api/servers",
        json={
            "name": "Private notes",
            "command": "npx",
            "args": ["-y", "notes-mcp"],
            "env": {"NOTES_TOKEN": "never-return-this"},
        },
    )
    assert created.status_code == 201

    listed = client.get("/api/servers")
    assert listed.status_code == 200
    assert listed.json()[0]["slug"] == "private-notes"
    assert listed.json()[0]["env_keys"] == ["NOTES_TOKEN"]
    assert "never-return-this" not in listed.text

    deleted = client.delete("/api/servers/private-notes")
    assert deleted.status_code == 204
    assert runtime.removed == ["private-notes"]
    assert client.get("/api/servers").json() == []


def test_panel_page_is_served(tmp_path):
    from app.main import create_app

    response = TestClient(create_app(db_path=tmp_path / "panel.sqlite3", runtime=FakeRuntime())).get("/")

    assert response.status_code == 200
    assert "MCP 服务台" in response.text
    assert "导入配置" in response.text


def test_panel_can_verify_the_actual_mcp_contract_for_a_service(tmp_path):
    from app.main import create_app

    runtime = FakeRuntime()
    client = TestClient(create_app(db_path=tmp_path / "panel.sqlite3", runtime=runtime))
    client.post(
        "/api/servers",
        json={"name": "Search", "command": "npx", "args": ["-y", "search-mcp"]},
    )

    verified = client.post("/api/servers/search/verify")

    assert verified.status_code == 200
    assert verified.json() == {"status": "ready", "tool_count": 3}
    assert runtime.verifications == ["search"]
