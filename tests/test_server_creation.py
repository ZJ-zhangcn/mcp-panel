from fastapi.testclient import TestClient


class FakeRuntime:
    def __init__(self):
        self.launches = []
        self.removed = []
        self.verifications = []
        self.verification_headers = []

    def ensure_network(self):
        return None

    def start(self, spec, launch):
        self.launches.append((spec, launch))
        return "running"

    def remove(self, slug):
        self.removed.append(slug)

    def status(self, slug):
        return "running"

    def verify(self, slug, headers=None):
        self.verifications.append(slug)
        self.verification_headers.append(headers or {})
        return {"status": "ready", "tool_count": 3}


class FakeAuthenticator:
    def verify(self, username, password):
        return username == "operator" and password == "correct-password"


def make_app(tmp_path, runtime):
    from app.main import create_app

    return create_app(
        db_path=tmp_path / "panel.sqlite3",
        runtime=runtime,
        authenticator=FakeAuthenticator(),
        session_secret="test-session-secret",
    )


def browser_client(app):
    return TestClient(app, base_url="https://mcp.942645.xyz")


def authenticated_client(app):
    client = browser_client(app)
    response = client.post(
        "/api/auth/login",
        json={"username": "operator", "password": "correct-password"},
    )
    assert response.status_code == 204
    return client


def test_embedded_login_protects_the_panel_api_and_uses_a_session_cookie(tmp_path):
    app = make_app(tmp_path, FakeRuntime())
    client = browser_client(app)

    page = client.get("/")
    assert page.status_code == 200
    assert 'id="login-form"' in page.text
    assert "登录服务台" in page.text
    assert client.get("/api/servers").status_code == 401

    rejected = client.post("/api/auth/login", json={"username": "operator", "password": "wrong"})
    assert rejected.status_code == 401

    accepted = client.post("/api/auth/login", json={"username": "operator", "password": "correct-password"})
    assert accepted.status_code == 204
    assert "mcp_panel_session=" in accepted.headers["set-cookie"]
    assert "HttpOnly" in accepted.headers["set-cookie"]
    assert client.get("/api/servers").status_code == 200

    logged_out = client.post("/api/auth/logout")
    assert logged_out.status_code == 204
    assert client.get("/api/servers").status_code == 401


def test_imported_npx_config_becomes_an_isolated_streamable_http_service(tmp_path):
    runtime = FakeRuntime()
    client = authenticated_client(make_app(tmp_path, runtime))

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


def test_key_value_environment_lines_are_parsed_for_service_creation(tmp_path):
    runtime = FakeRuntime()
    client = authenticated_client(make_app(tmp_path, runtime))

    response = client.post(
        "/api/servers",
        json={
            "name": "Line env",
            "command": "npx",
            "args": ["line-env-mcp"],
            "env": "API_TOKEN=opaque=value\nEMPTY=\nLOG_LEVEL=debug",
        },
    )

    assert response.status_code == 201
    assert runtime.launches[0][1].environment == {
        "API_TOKEN": "opaque=value",
        "EMPTY": "",
        "LOG_LEVEL": "debug",
    }


def test_uvx_config_uses_the_uvx_runtime_image(tmp_path):
    runtime = FakeRuntime()
    client = authenticated_client(make_app(tmp_path, runtime))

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
    runtime = FakeRuntime()
    client = authenticated_client(make_app(tmp_path, runtime))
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
    runtime = FakeRuntime()
    client = authenticated_client(make_app(tmp_path, runtime))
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
    servers_by_slug = {server["slug"]: server for server in listed.json()}
    assert servers_by_slug["private-notes"]["env_keys"] == ["NOTES_TOKEN"]
    assert "never-return-this" not in listed.text

    deleted = client.delete("/api/servers/private-notes")
    assert deleted.status_code == 204
    assert runtime.removed == ["private-notes"]
    assert [server["slug"] for server in client.get("/api/servers").json()] == ["grok-search"]


def test_panel_lists_grok_search_as_a_read_only_builtin_service(tmp_path):
    runtime = FakeRuntime()
    client = authenticated_client(make_app(tmp_path, runtime))

    listed = client.get("/api/servers")

    assert listed.status_code == 200
    assert listed.json() == [
        {
            "name": "Grok Search",
            "slug": "grok-search",
            "runtime": "内置服务",
            "arguments": [],
            "env_keys": [],
            "stateful": False,
            "status": "running",
            "endpoint": "https://mcp.942645.xyz/grok-search/mcp",
            "managed": False,
        }
    ]

    duplicate = client.post(
        "/api/servers",
        json={"name": "Grok Search", "command": "npx", "args": ["-y", "other-search-mcp"]},
    )
    assert duplicate.status_code == 409
    assert runtime.launches == []

    deleted = client.delete("/api/servers/grok-search")
    assert deleted.status_code == 403
    assert runtime.removed == []


def test_panel_checks_builtin_grok_through_the_managed_runtime(tmp_path):
    runtime = FakeRuntime()
    client = authenticated_client(make_app(tmp_path, runtime))

    listed = client.get("/api/servers")
    grok = next(server for server in listed.json() if server["slug"] == "grok-search")
    verified = client.post("/api/servers/grok-search/verify")

    assert grok["managed"] is False
    assert grok["status"] == "running"
    assert verified.status_code == 200
    assert verified.json() == {"status": "ready", "tool_count": 3}
    assert runtime.verifications == ["grok-search"]


def test_builtin_grok_verify_uses_only_its_read_only_gateway_headers(tmp_path, monkeypatch):
    headers_file = tmp_path / "grok-upstream.conf"
    headers_file.write_text(
        'proxy_set_header Authorization "";\n'
        'proxy_set_header X-Grok-Api-Key "gateway-grok-key";\n'
        'proxy_set_header X-Tavily-Api-Key "gateway-tavily-key";\n'
        'proxy_set_header X-Unrelated "must-not-forward";\n'
    )
    monkeypatch.setenv("MCP_PANEL_GROK_HEADERS_FILE", str(headers_file))
    runtime = FakeRuntime()
    client = authenticated_client(make_app(tmp_path, runtime))

    verified = client.post("/api/servers/grok-search/verify")

    assert verified.status_code == 200
    assert runtime.verification_headers == [
        {"X-Grok-Api-Key": "gateway-grok-key", "X-Tavily-Api-Key": "gateway-tavily-key"}
    ]
    assert "gateway-grok-key" not in verified.text
    assert "gateway-tavily-key" not in verified.text


def test_grok_proxy_forwards_only_its_gateway_injected_upstream_keys():
    from app.main import forwarded_mcp_headers

    request_headers = {
        "Accept": "application/json",
        "X-Grok-Api-Key": "gateway-only-grok-key",
        "X-Tavily-Api-Key": "gateway-only-tavily-key",
        "Authorization": "Basic client-credential",
    }

    assert forwarded_mcp_headers("grok-search", request_headers) == {
        "Accept": "application/json",
        "X-Grok-Api-Key": "gateway-only-grok-key",
        "X-Tavily-Api-Key": "gateway-only-tavily-key",
    }
    assert forwarded_mcp_headers("github", request_headers) == {"Accept": "application/json"}


def test_panel_page_is_served(tmp_path):
    response = browser_client(make_app(tmp_path, FakeRuntime())).get("/")

    assert response.status_code == 200
    assert "MCP 服务台" in response.text
    assert "导入配置" in response.text
    assert 'id="login-form"' in response.text


def test_panel_page_marks_builtin_services_as_read_only(tmp_path):
    page = browser_client(make_app(tmp_path, FakeRuntime())).get("/")

    assert "item.managed === false" in page.text
    assert "面板内置 · 受保护服务" in page.text


def test_panel_page_allows_builtin_verification_without_a_delete_control(tmp_path):
    page = browser_client(make_app(tmp_path, FakeRuntime())).get("/")

    assert "controls.append(verify, readonly)" in page.text


def test_panel_page_accepts_key_value_environment_lines(tmp_path):
    page = browser_client(make_app(tmp_path, FakeRuntime())).get("/")

    assert "KEY=value，每行一个" in page.text
    assert "env:$('env').value" in page.text


def test_panel_can_verify_the_actual_mcp_contract_for_a_service(tmp_path):
    runtime = FakeRuntime()
    client = authenticated_client(make_app(tmp_path, runtime))
    client.post(
        "/api/servers",
        json={"name": "Search", "command": "npx", "args": ["-y", "search-mcp"]},
    )

    verified = client.post("/api/servers/search/verify")

    assert verified.status_code == 200
    assert verified.json() == {"status": "ready", "tool_count": 3}
    assert runtime.verifications == ["search"]
