import base64
import hashlib
import hmac
import json
import re
import sqlite3
import time

from fastapi.testclient import TestClient


class FakeRuntime:
    def __init__(self):
        self.launches = []
        self.removed = []
        self.replacements = []
        self.verifications = []
        self.verify_sse_flags = []
        self.status_calls = []

    def ensure_network(self):
        return None

    def start(self, spec, launch, sse_launch):
        self.launches.append((spec, launch, sse_launch))
        return "running"

    def replace(self, spec, launch, sse_launch):
        self.replacements.append((spec, launch, sse_launch))
        return "running"

    def remove(self, slug):
        self.removed.append(slug)

    def reconcile(self, known_slugs):
        return None

    def status(self, slug, enable_sse=True):
        self.status_calls.append((slug, enable_sse))
        return "running"

    def target(self, slug):
        return f"http://streamable-{slug}:8000"

    def sse_target(self, slug):
        return f"http://sse-{slug}:8000"

    def verify(self, slug, enable_sse=True):
        self.verifications.append(slug)
        self.verify_sse_flags.append(enable_sse)
        return {
            "status": "ready",
            "tool_count": 3,
            "server_info": {"name": "search-mcp", "version": "1.2.3"},
            "tools": [
                {"name": "search_web", "description": "Search indexed web pages."},
                {"name": "server_status", "description": ""},
                {"name": "fetch_page", "description": "Fetch one URL."},
            ],
        }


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


def test_repeated_login_failures_are_rate_limited_per_client(tmp_path):
    from app.main import LOGIN_MAX_ATTEMPTS

    app = make_app(tmp_path, FakeRuntime())
    client = browser_client(app)
    headers = {"X-Real-IP": "203.0.113.7"}

    for _ in range(LOGIN_MAX_ATTEMPTS):
        response = client.post(
            "/api/auth/login",
            json={"username": "operator", "password": "wrong"},
            headers=headers,
        )
        assert response.status_code == 401

    blocked = client.post(
        "/api/auth/login",
        json={"username": "operator", "password": "correct-password"},
        headers=headers,
    )
    assert blocked.status_code == 429
    assert int(blocked.headers["retry-after"]) >= 1

    # A different client is unaffected.
    other = client.post(
        "/api/auth/login",
        json={"username": "operator", "password": "correct-password"},
        headers={"X-Real-IP": "198.51.100.9"},
    )
    assert other.status_code == 204


def test_successful_login_clears_the_failure_budget(tmp_path):
    from app.main import LOGIN_MAX_ATTEMPTS

    app = make_app(tmp_path, FakeRuntime())
    client = browser_client(app)
    headers = {"X-Real-IP": "203.0.113.8"}

    for _ in range(LOGIN_MAX_ATTEMPTS - 1):
        assert client.post(
            "/api/auth/login",
            json={"username": "operator", "password": "wrong"},
            headers=headers,
        ).status_code == 401

    assert client.post(
        "/api/auth/login",
        json={"username": "operator", "password": "correct-password"},
        headers=headers,
    ).status_code == 204

    for _ in range(LOGIN_MAX_ATTEMPTS - 1):
        assert client.post(
            "/api/auth/login",
            json={"username": "operator", "password": "wrong"},
            headers=headers,
        ).status_code == 401


def test_login_throttle_expires_after_the_window():
    from app.main import LoginThrottle

    throttle = LoginThrottle(max_attempts=2, window_seconds=60, lockout_seconds=120)
    assert throttle.reserve("client", now=0.0) is True
    assert throttle.reserve("client", now=1.0) is True
    assert throttle.reserve("client", now=2.0) is False
    assert throttle.retry_after("client", now=2.0) == 119.0

    # Once the lockout expires the stale attempts are pruned as well.
    assert throttle.reserve("client", now=130.0) is True
    assert throttle.retry_after("client", now=130.0) == 0.0
    assert throttle.reserve("client", now=131.0) is True
    assert throttle.reserve("client", now=131.5) is False


def test_login_throttle_does_not_grow_without_bound():
    from app.main import LoginThrottle

    throttle = LoginThrottle(
        max_attempts=1, window_seconds=10, lockout_seconds=10, max_tracked_clients=3
    )
    for index in range(20):
        throttle.reserve(f"client-{index}", now=100.0)

    assert throttle.tracked_keys <= 3
    # New keys are refused once the table is saturated by live lockouts, rather
    # than evicting one of them (which would clear that client's lockout).
    assert throttle.reserve("client-late", now=101.0) is False
    assert throttle.tracked_keys <= 3


def test_login_throttle_reserve_is_atomic_under_concurrency():
    import threading

    from app.main import LoginThrottle

    throttle = LoginThrottle(max_attempts=5, window_seconds=300, lockout_seconds=900)
    admitted = []
    barrier = threading.Barrier(40)

    def attempt():
        barrier.wait()
        if throttle.reserve("burst"):
            admitted.append(1)

    threads = [threading.Thread(target=attempt) for _ in range(40)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(admitted) == 5


def test_successful_login_clears_the_failure_budget(tmp_path):
    from app.main import LOGIN_MAX_ATTEMPTS

    app = make_app(tmp_path, FakeRuntime())
    client = browser_client(app)
    headers = {"X-Real-IP": "203.0.113.12"}

    for _ in range(LOGIN_MAX_ATTEMPTS * 3):
        assert client.post(
            "/api/auth/login",
            json={"username": "operator", "password": "correct-password"},
            headers=headers,
        ).status_code == 204

    assert client.get("/api/servers").status_code == 200


def test_throttle_key_ignores_spoofed_headers_from_non_loopback_peers(tmp_path):
    from app.main import create_app

    app = create_app(
        db_path=tmp_path / "panel.sqlite3",
        runtime=FakeRuntime(),
        authenticator=FakeAuthenticator(),
        session_secret="test-session-secret",
    )
    # A direct client (not the reverse proxy) that rotates X-Real-IP must land
    # in one bucket, so rotating the header cannot buy a fresh budget.
    direct = TestClient(app, base_url="https://mcp.942645.xyz", client=("203.0.113.50", 40000))
    for index in range(6):
        direct.post(
            "/api/auth/login",
            json={"username": "operator", "password": "wrong"},
            headers={"X-Real-IP": f"198.51.100.{index}"},
        )
    blocked = direct.post(
        "/api/auth/login",
        json={"username": "operator", "password": "correct-password"},
        headers={"X-Real-IP": "198.51.100.99"},
    )
    assert blocked.status_code == 429


def test_mcp_proxy_timeout_reads_a_positive_environment_override(monkeypatch):
    from app.main import mcp_proxy_timeout_seconds

    monkeypatch.setenv("MCP_PROXY_TIMEOUT_SECONDS", "360")
    assert mcp_proxy_timeout_seconds() == 360.0

    monkeypatch.setenv("MCP_PROXY_TIMEOUT_SECONDS", "not-a-number")
    assert mcp_proxy_timeout_seconds() == 180.0

    monkeypatch.setenv("MCP_PROXY_TIMEOUT_SECONDS", "0")
    assert mcp_proxy_timeout_seconds() == 180.0


def test_upstream_failures_map_to_the_status_a_client_can_act_on():
    import httpx

    from app.main import upstream_failure_response

    # Container socket missing: it is booting, restarting or gone.
    assert upstream_failure_response(httpx.ConnectError("refused")) == (
        503,
        "托管 MCP 容器未就绪，请稍后重试",
    )
    assert upstream_failure_response(httpx.ConnectTimeout("slow connect"))[0] == 503
    # Connection pool exhausted by long-lived streams.
    assert upstream_failure_response(httpx.PoolTimeout("pool"))[0] == 503
    # Container up but no response headers in time.
    assert upstream_failure_response(httpx.ReadTimeout("slow read")) == (
        504,
        "托管 MCP 响应超时，请稍后重试",
    )
    assert upstream_failure_response(httpx.WriteTimeout("slow write"))[0] == 504
    # Anything else keeps the historical answer.
    assert upstream_failure_response(httpx.RemoteProtocolError("bad framing")) == (
        502,
        "托管 MCP 暂时不可用",
    )


def test_proxy_answers_503_when_the_managed_container_is_not_reachable(tmp_path, monkeypatch, caplog):
    import logging

    import httpx

    from app import main

    class AsyncClient:
        def __init__(self, **kwargs):
            return None

        def build_request(self, method, url, headers, content, params):
            return {"method": method, "url": url}

        async def send(self, _request, stream):
            raise httpx.ConnectError("connection refused")

        async def aclose(self):
            return None

    monkeypatch.setattr(main.httpx, "AsyncClient", AsyncClient)
    client = authenticated_client(make_app(tmp_path, FakeRuntime()))
    created = client.post(
        "/api/servers", json={"name": "GitHub", "command": "npx", "args": ["github-mcp"]}
    ).json()
    headers = {"X-MCP-Access-Key": created["endpoint"].split("/")[-2]}

    with caplog.at_level(logging.WARNING, logger="mcp-panel"):
        response = client.post("/proxy/github/mcp", headers=headers)

    assert response.status_code == 503
    assert response.json()["detail"] == "托管 MCP 容器未就绪，请稍后重试"
    # The failure leaves a trail naming the slug, transport, target and error type.
    line = next(
        record.getMessage() for record in caplog.records if "upstream request failed" in record.getMessage()
    )
    assert "slug=github" in line
    assert "transport=mcp" in line
    assert "target=http://streamable-github:8000" in line
    assert "ConnectError" in line


def test_proxy_answers_504_when_the_managed_container_times_out(tmp_path, monkeypatch):
    import httpx

    from app import main

    class AsyncClient:
        def __init__(self, **kwargs):
            return None

        def build_request(self, method, url, headers, content, params):
            return {"method": method, "url": url}

        async def send(self, _request, stream):
            raise httpx.ReadTimeout("no response headers")

        async def aclose(self):
            return None

    monkeypatch.setattr(main.httpx, "AsyncClient", AsyncClient)
    client = authenticated_client(make_app(tmp_path, FakeRuntime()))
    created = client.post(
        "/api/servers", json={"name": "GitHub", "command": "npx", "args": ["github-mcp"]}
    ).json()
    headers = {"X-MCP-Access-Key": created["endpoint"].split("/")[-2]}

    response = client.post("/proxy/github/mcp", headers=headers)

    assert response.status_code == 504
    assert response.json()["detail"] == "托管 MCP 响应超时，请稍后重试"


def test_startup_failure_detail_carries_the_container_output():
    from app.main import replace_failure_detail, startup_failure_detail
    from app.runtime import StartupVerificationError

    error = StartupVerificationError(
        "服务未在 45 秒内完成 MCP 初始化", "Unsupported platform: linux-x64"
    )

    assert "原服务保持运行" in replace_failure_detail(error)
    assert "Unsupported platform: linux-x64" in replace_failure_detail(error)
    assert "MCP 容器启动失败" in startup_failure_detail(error)

    # A plain error keeps the original wording: no misleading empty detail.
    assert startup_failure_detail(RuntimeError("boom")) == "MCP 容器启动失败，请检查包名、参数和环境变量"
    assert replace_failure_detail(RuntimeError("boom")) == "新配置验证失败，原服务保持运行"


def browser_client(app):
    # Loopback peer mirrors the real deployment: Nginx on the host connects to
    # the panel's loopback-bound port and overwrites X-Real-IP.
    return TestClient(app, base_url="https://mcp.942645.xyz", client=("127.0.0.1", 50000))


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


def test_public_origin_can_be_overridden_by_module_setting(tmp_path, monkeypatch):
    import app.main as main

    monkeypatch.setattr(main, "PUBLIC_ORIGIN", "https://mcp.example.com")
    client = authenticated_client(make_app(tmp_path, FakeRuntime()))
    created = client.post(
        "/api/servers", json={"name": "GitHub", "command": "npx", "args": ["github-mcp"]}
    ).json()

    assert created["endpoint"].startswith("https://mcp.example.com/github/")


def test_htpasswd_verification_passes_password_on_stdin(monkeypatch, tmp_path):
    from app.main import HtpasswdAuthenticator

    calls = []

    class Result:
        returncode = 0

    def fake_run(argv, **kwargs):
        calls.append((argv, kwargs))
        return Result()

    monkeypatch.setattr("app.main.subprocess.run", fake_run)
    assert HtpasswdAuthenticator(tmp_path / "users").verify("operator", "correct-password") is True
    argv, kwargs = calls[0]
    assert argv == ["htpasswd", "-vbi", str(tmp_path / "users"), "operator"]
    assert kwargs["input"] == "correct-password\n"


def test_logout_revokes_the_session_token_server_side(tmp_path):
    client = authenticated_client(make_app(tmp_path, FakeRuntime()))
    session_cookie = client.cookies.get("mcp_panel_session")
    assert session_cookie
    assert client.get("/api/servers").status_code == 200

    assert client.post("/api/auth/logout").status_code == 204

    # Replay the old cookie in a fresh client: clearing the browser cookie is
    # no longer the only thing keeping a logged-out session out.
    replay = TestClient(client.app, base_url="https://mcp.942645.xyz")
    replay.cookies.set("mcp_panel_session", session_cookie)
    assert replay.get("/api/servers").status_code == 401


def legacy_session_token(username: str, issued_at: int, secret: str) -> str:
    payload = base64.urlsafe_b64encode(
        json.dumps(
            {"sub": username, "iat": issued_at, "exp": issued_at + 8 * 60 * 60},
            separators=(",", ":"),
        ).encode()
    ).decode().rstrip("=")
    signature = hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()
    return f"{payload}.{signature}"


def test_same_second_logins_have_distinct_jti_and_logout_revokes_only_that_session(tmp_path, monkeypatch):
    import app.main as main

    fixed_now = int(time.time())
    monkeypatch.setattr(main.time, "time", lambda: fixed_now)
    app = make_app(tmp_path, FakeRuntime())

    first = browser_client(app)
    second = browser_client(app)
    assert first.post(
        "/api/auth/login", json={"username": "operator", "password": "correct-password"}
    ).status_code == 204
    assert second.post(
        "/api/auth/login", json={"username": "operator", "password": "correct-password"}
    ).status_code == 204

    first_token = first.cookies.get("mcp_panel_session")
    second_token = second.cookies.get("mcp_panel_session")
    assert first_token != second_token
    first_subject, first_iat, first_jti = main.session_claims(first_token, "test-session-secret")
    second_subject, second_iat, second_jti = main.session_claims(second_token, "test-session-secret")
    assert first_subject == second_subject == "operator"
    assert first_iat == second_iat == fixed_now
    assert first_jti and second_jti and first_jti != second_jti

    assert first.post("/api/auth/logout").status_code == 204
    replay_first = TestClient(app, base_url="https://mcp.942645.xyz")
    replay_first.cookies.set("mcp_panel_session", first_token)
    replay_second = TestClient(app, base_url="https://mcp.942645.xyz")
    replay_second.cookies.set("mcp_panel_session", second_token)

    assert replay_first.get("/api/servers").status_code == 401
    assert replay_second.get("/api/servers").status_code == 200


def test_legacy_revocation_rows_survive_the_jti_migration(tmp_path):
    database = tmp_path / "panel.sqlite3"
    connection = sqlite3.connect(database)
    connection.execute(
        "CREATE TABLE revoked_sessions ("
        "subject TEXT NOT NULL, issued_at INTEGER NOT NULL, PRIMARY KEY (subject, issued_at))"
    )
    now = int(time.time())
    revoked_at = now - 60
    connection.execute("INSERT INTO revoked_sessions VALUES ('operator', ?)", (revoked_at,))
    connection.execute("INSERT INTO revoked_sessions VALUES ('operator', ?)", (now - 10,))
    connection.commit()
    connection.close()

    app = make_app(tmp_path, FakeRuntime())
    columns = {
        row[1]
        for row in sqlite3.connect(database).execute("PRAGMA table_info(revoked_sessions)")
    }
    assert "jti" in columns

    revoked_token = legacy_session_token("operator", revoked_at, "test-session-secret")
    # Must not share issued_at with any revoked row, or the legacy jti=""
    # lookup would (correctly) treat it as revoked too.
    valid_token = legacy_session_token("operator", now - 5, "test-session-secret")
    revoked_client = TestClient(app, base_url="https://mcp.942645.xyz")
    revoked_client.cookies.set("mcp_panel_session", revoked_token)
    valid_client = TestClient(app, base_url="https://mcp.942645.xyz")
    valid_client.cookies.set("mcp_panel_session", valid_token)

    assert revoked_client.get("/api/servers").status_code == 401
    assert valid_client.get("/api/servers").status_code == 200


def test_interrupted_jti_migration_is_completed_on_the_next_startup(tmp_path):
    database = tmp_path / "panel.sqlite3"
    revoked_at = int(time.time()) - 60
    connection = sqlite3.connect(database)
    connection.execute(
        "CREATE TABLE revoked_sessions_legacy ("
        "subject TEXT NOT NULL, issued_at INTEGER NOT NULL, PRIMARY KEY (subject, issued_at))"
    )
    connection.execute("INSERT INTO revoked_sessions_legacy VALUES ('operator', ?)", (revoked_at,))
    connection.execute(
        "CREATE TABLE revoked_sessions ("
        "subject TEXT NOT NULL, issued_at INTEGER NOT NULL, jti TEXT NOT NULL, "
        "PRIMARY KEY (subject, issued_at, jti))"
    )
    connection.commit()
    connection.close()

    make_app(tmp_path, FakeRuntime())

    from app.main import Store

    store = Store(database)
    assert store.is_session_revoked("operator", revoked_at, "")
    remaining = sqlite3.connect(database).execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'revoked_sessions_legacy'"
    ).fetchone()
    assert remaining is None


def test_expired_revoked_sessions_are_purged_but_live_ones_are_kept(tmp_path):
    from app.main import SESSION_LIFETIME_SECONDS, Store

    store = Store(tmp_path / "panel.sqlite3")
    now = int(time.time())
    expired_at = now - SESSION_LIFETIME_SECONDS - 1
    live_at = now - 10
    store.revoke_session("operator", expired_at, "expired-jti")
    store.revoke_session("operator", live_at, "live-jti")

    store.purge_expired_revoked_sessions(now)

    assert store.is_session_revoked("operator", live_at, "live-jti")
    assert not store.is_session_revoked("operator", expired_at, "expired-jti")


def test_panel_defaults_new_mcp_services_to_stateful_transport(tmp_path):
    page = browser_client(make_app(tmp_path, FakeRuntime())).get("/")

    assert '<input id="stateful" type="checkbox" checked>' in page.text
    assert 'id="form-notice"' in page.text
    assert 'id="server-form" novalidate' in page.text
    assert "正在创建容器并启动 MCP" in page.text
    assert "已点击“" in page.text
    assert "请至少填写一个 MCP 包名或启动参数" in page.text
    assert "button:not(:disabled)" in page.text


def test_create_server_surfaces_runtime_failure_as_a_bad_gateway(tmp_path):
    class FailingRuntime(FakeRuntime):
        def start(self, spec, launch, sse_launch):
            raise RuntimeError("docker pull failed")

    client = authenticated_client(make_app(tmp_path, FailingRuntime()))
    response = client.post(
        "/api/servers",
        json={"name": "Broken uvx", "command": "uvx", "args": ["missing-mcp"]},
    )

    assert response.status_code == 502
    assert response.json() == {"detail": "MCP 容器启动失败，请检查包名、参数和环境变量"}
    assert client.get("/api/servers").json() == []


def test_duplicate_server_name_is_rejected_before_starting_another_runtime(tmp_path):
    runtime = FakeRuntime()
    client = authenticated_client(make_app(tmp_path, runtime))
    payload = {"name": "Same service", "command": "uvx", "args": ["same-mcp"]}

    assert client.post("/api/servers", json=payload).status_code == 201
    duplicate = client.post("/api/servers", json=payload)

    assert duplicate.status_code == 409
    assert duplicate.json() == {"detail": "该名称已存在"}
    assert len(runtime.launches) == 1


def test_concurrent_duplicate_creates_start_only_one_runtime(tmp_path):
    import asyncio

    import httpx

    class SlowRuntime(FakeRuntime):
        def start(self, spec, launch, sse_launch):
            time.sleep(0.05)
            return super().start(spec, launch, sse_launch)

    runtime = SlowRuntime()
    app = make_app(tmp_path, runtime)

    async def exercise():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://mcp.942645.xyz"
        ) as client:
            login = await client.post(
                "/api/auth/login",
                json={"username": "operator", "password": "correct-password"},
            )
            assert login.status_code == 204
            token = client.cookies.get("mcp_panel_session")
            assert token
            # Pass the cookie explicitly: httpx's shared cookie jar is not
            # reliable under concurrent sends on the same AsyncClient.
            responses = await asyncio.gather(
                *(
                    client.post(
                        "/api/servers",
                        json={"name": "Concurrent", "command": "uvx", "args": ["concurrent-mcp"]},
                        headers={"Cookie": f"mcp_panel_session={token}"},
                    )
                    for _ in range(4)
                )
            )
            return [response.status_code for response in responses]

    statuses = asyncio.run(exercise())

    assert sorted(statuses) == [201, 409, 409, 409]
    assert len(runtime.launches) == 1
    assert len(authenticated_client(app).get("/api/servers").json()) == 1


def test_delete_failure_keeps_server_record(tmp_path):
    class FailingRemoveRuntime(FakeRuntime):
        def remove(self, slug):
            raise RuntimeError("docker daemon unavailable")

    runtime = FailingRemoveRuntime()
    app = make_app(tmp_path, runtime)
    client = authenticated_client(app)
    assert client.post(
        "/api/servers", json={"name": "Keep me", "command": "uvx", "args": ["keep-mcp"]}
    ).status_code == 201

    guarded = TestClient(app, base_url="https://mcp.942645.xyz", raise_server_exceptions=False)
    guarded.post(
        "/api/auth/login", json={"username": "operator", "password": "correct-password"}
    )
    response = guarded.delete("/api/servers/keep-me")

    assert response.status_code == 500
    assert len(client.get("/api/servers").json()) == 1


def test_store_enables_sqlite_wal(tmp_path):
    import sqlite3

    from app.main import Store

    database = tmp_path / "wal.sqlite3"
    Store(database)
    with sqlite3.connect(database) as connection:
        assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


def test_session_timeout_is_configurable_by_environment(tmp_path, monkeypatch):
    from app.main import mcp_session_timeout_ms

    monkeypatch.setenv("MCP_SESSION_TIMEOUT_MS", "600000")
    assert mcp_session_timeout_ms() == 600000
    monkeypatch.setenv("MCP_SESSION_TIMEOUT_MS", "invalid")
    assert mcp_session_timeout_ms() == 7_200_000
    monkeypatch.delenv("MCP_SESSION_TIMEOUT_MS")
    assert mcp_session_timeout_ms() == 7_200_000


def test_panel_metadata_and_configured_runtime_are_exposed(tmp_path, monkeypatch):
    monkeypatch.setenv("MCP_PANEL_VERSION", "sha-test123")
    monkeypatch.setenv("MCP_PANEL_REVISION", "test123")
    runtime = FakeRuntime()
    client = authenticated_client(make_app(tmp_path, runtime))

    metadata = client.get("/api/meta")
    created = client.post(
        "/api/servers",
        json={"name": "Search", "command": "npx", "args": ["-y", "grok-search-rs-pc@0.2.9"]},
    )

    assert metadata.status_code == 200
    assert metadata.json() == {"name": "mcp-panel", "version": "sha-test123", "revision": "test123"}
    assert created.status_code == 201
    assert created.json()["configured_package"] == "grok-search-rs-pc@0.2.9"
    assert created.json()["configured_command"] == "npx -y grok-search-rs-pc@0.2.9"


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
    assert re.fullmatch(r"https://mcp\.942645\.xyz/github/[A-Za-z0-9_-]{32}/mcp", created["endpoint"])
    assert re.fullmatch(r"https://mcp\.942645\.xyz/github/[A-Za-z0-9_-]{32}/sse", created["sse_endpoint"])
    assert created["environment"] == {"GITHUB_PERSONAL_ACCESS_TOKEN": "secret-value"}

    spec, launch, sse_launch = runtime.launches[0]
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
        "--stateful",
        "--sessionTimeout",
        "7200000",
    ]
    assert launch.environment == {"GITHUB_PERSONAL_ACCESS_TOKEN": "secret-value"}
    assert sse_launch.command == [
        "--stdio",
        "npx -y @modelcontextprotocol/server-github",
        "--outputTransport",
        "sse",
        "--port",
        "8000",
        "--ssePath",
        "/sse",
        "--messagePath",
        "/message",
        "--baseUrl",
        created["sse_endpoint"].removesuffix("/sse"),
        "--logLevel",
        "none",
        "--healthEndpoint",
        "/healthz",
    ]
    assert sse_launch.environment == {"GITHUB_PERSONAL_ACCESS_TOKEN": "secret-value"}


def test_proxy_swallows_upstream_stream_timeout_after_headers_are_sent(tmp_path, monkeypatch):
    import httpx

    from app import main

    class Upstream:
        status_code = 200
        headers = {"content-type": "text/event-stream"}

        async def aiter_raw(self):
            yield b"event: ping\ndata: {}\n\n"
            raise httpx.ReadTimeout("idle timeout")

        async def aclose(self):
            return None

    class AsyncClient:
        def __init__(self, **kwargs):
            return None

        def build_request(self, method, url, headers, content, params):
            return {"method": method, "url": url, "headers": headers, "content": content, "params": params}

        async def send(self, _request, stream):
            return Upstream()

        async def aclose(self):
            return None

    monkeypatch.setattr(main.httpx, "AsyncClient", AsyncClient)
    client = authenticated_client(make_app(tmp_path, FakeRuntime()))
    client.post(
        "/api/servers", json={"name": "GitHub", "command": "npx", "args": ["github-mcp"]}
    )
    key = client.get("/api/servers").json()[0]["endpoint"].split("/")[4]

    response = client.get("/proxy/github/sse", headers={"X-MCP-Access-Key": key})

    assert response.status_code == 200
    assert response.content == b"event: ping\ndata: {}\n\n"


def test_proxy_forwards_only_the_two_sse_protocol_paths_to_the_sse_container(tmp_path, monkeypatch):
    from app import main

    class Upstream:
        status_code = 200
        headers = {"content-type": "text/event-stream", "cache-control": "no-cache"}

        async def aiter_raw(self):
            yield b"event: endpoint\ndata: /message?sessionId=compat\n\n"

        async def aclose(self):
            return None

    sent = []
    timeouts = []

    class AsyncClient:
        def __init__(self, **kwargs):
            timeouts.append(kwargs["timeout"])
            return None

        def build_request(self, method, url, headers, content, params):
            request = {"method": method, "url": url, "headers": headers, "content": content, "params": params}
            sent.append(request)
            return request

        async def send(self, _request, stream):
            assert stream is True
            return Upstream()

        async def aclose(self):
            return None

    monkeypatch.setattr(main.httpx, "AsyncClient", AsyncClient)
    runtime = FakeRuntime()
    client = authenticated_client(make_app(tmp_path, runtime))
    created = client.post(
        "/api/servers",
        json={"name": "GitHub", "command": "npx", "args": ["github-mcp"]},
    ).json()
    access_key = created["endpoint"].split("/")[-2]
    headers = {"X-MCP-Access-Key": access_key, "Accept": "text/event-stream"}

    subscription = client.get("/proxy/github/sse", headers=headers)
    message = client.post("/proxy/github/message", headers=headers, content=b'{"jsonrpc":"2.0"}')

    assert subscription.status_code == 200
    assert subscription.text == "event: endpoint\ndata: /message?sessionId=compat\n\n"
    assert message.status_code == 200
    assert [request["url"] for request in sent] == [
        "http://sse-github:8000/sse",
        "http://sse-github:8000/message",
    ]
    assert timeouts[0].read == 3600.0
    assert timeouts[1].read == 180.0
    assert client.get("/proxy/github/not-a-transport", headers=headers).status_code == 404


def test_streamable_only_service_has_no_sse_address_and_rejects_sse_proxy(tmp_path):
    runtime = FakeRuntime()
    client = authenticated_client(make_app(tmp_path, runtime))

    created = client.post(
        "/api/servers",
        json={
            "name": "GitHub",
            "command": "npx",
            "args": ["github-mcp"],
            "enable_sse": False,
        },
    )
    assert created.status_code == 201
    body = created.json()
    assert body["enable_sse"] is False
    assert body["sse_endpoint"] is None
    assert re.fullmatch(r"https://mcp\.942645\.xyz/github/[A-Za-z0-9_-]{32}/mcp", body["endpoint"])

    # Only one container is started, and the SSE one is skipped entirely.
    spec, launch, sse_launch = runtime.launches[0]
    assert spec.enable_sse is False
    assert sse_launch is None
    assert "--outputTransport" in launch.command

    key = body["endpoint"].split("/")[-2]
    headers = {"X-MCP-Access-Key": key}
    # The proxy answers like an unknown route instead of hitting a dead target.
    assert client.get("/proxy/github/sse", headers=headers).status_code == 404
    assert client.post("/proxy/github/message", headers=headers).status_code == 404


def test_sse_can_be_turned_off_by_editing_a_service(tmp_path):
    runtime = FakeRuntime()
    client = authenticated_client(make_app(tmp_path, runtime))
    created = client.post(
        "/api/servers", json={"name": "GitHub", "command": "npx", "args": ["github-mcp"]}
    ).json()
    assert created["enable_sse"] is True

    updated = client.patch(
        "/api/servers/github",
        json={
            "name": "GitHub",
            "command": "npx",
            "args": ["github-mcp"],
            "enable_sse": False,
        },
    )

    assert updated.status_code == 200
    assert updated.json()["enable_sse"] is False
    assert updated.json()["sse_endpoint"] is None
    # The edit path is told to skip the SSE container as well.
    _, _, sse_launch = runtime.replacements[0]
    assert sse_launch is None
    assert client.get("/api/servers").json()[0]["enable_sse"] is False
    assert runtime.status_calls[-1] == ("github", False)


def test_panel_defaults_new_mcp_services_to_sse_enabled(tmp_path):
    page = browser_client(make_app(tmp_path, FakeRuntime())).get("/")

    assert '<input id="enable-sse" type="checkbox" checked>' in page.text
    assert "enable_sse: $('enable-sse').checked" in page.text
    assert "item.sse_endpoint" in page.text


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
    _, launch, sse_launch = runtime.launches[0]
    assert launch.image == "supercorp/supergateway:3.4.3-uvx"
    assert launch.command[:2] == ["--stdio", "uvx mcp-server-git --repository /workspace"]
    assert "--stateful" in launch.command
    assert ["--sessionTimeout", "7200000"] == launch.command[-2:]
    assert sse_launch.image == "supercorp/supergateway:3.4.3-uvx"
    assert "--outputTransport" in sse_launch.command
    assert "sse" in sse_launch.command
    assert "--stateful" not in sse_launch.command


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
    assert re.fullmatch(
        rf"https://mcp\.942645\.xyz/{re.escape(server['slug'])}/[A-Za-z0-9_-]{{32}}/mcp",
        server["endpoint"],
    )


def test_panel_lists_full_environment_to_an_authenticated_administrator(tmp_path):
    runtime = FakeRuntime()
    app = make_app(tmp_path, runtime)
    client = authenticated_client(app)
    created = client.post(
        "/api/servers",
        json={
            "name": "Private notes",
            "command": "npx",
            "args": ["-y", "notes-mcp"],
            "env": {"NOTES_TOKEN": "return-this-to-admin"},
        },
    )
    assert created.status_code == 201

    listed = client.get("/api/servers")
    assert listed.status_code == 200
    servers_by_slug = {server["slug"]: server for server in listed.json()}
    assert servers_by_slug["private-notes"]["environment"] == {"NOTES_TOKEN": "return-this-to-admin"}

    anonymous = browser_client(app).get("/api/servers")
    assert anonymous.status_code == 401

    deleted = client.delete("/api/servers/private-notes")
    assert deleted.status_code == 204
    assert runtime.removed == ["private-notes"]
    assert client.get("/api/servers").json() == []


def test_panel_edits_a_service_with_a_full_visible_environment_replacement(tmp_path):
    runtime = FakeRuntime()
    client = authenticated_client(make_app(tmp_path, runtime))
    created = client.post(
        "/api/servers",
        json={
            "name": "Private notes",
            "command": "npx",
            "args": ["notes-mcp"],
            "env": {"NOTES_TOKEN": "old-secret", "REMOVE_ME": "legacy-secret"},
        },
    )
    assert created.status_code == 201

    updated = client.patch(
        "/api/servers/private-notes",
        json={
            "name": "Private notes v2",
            "command": "uvx",
            "args": ["notes-mcp", "--safe-mode"],
            "env": "NOTES_TOKEN=replaced-secret\nADDED_TOKEN=new-secret",
            "stateful": True,
        },
    )

    assert updated.status_code == 200
    assert updated.json()["name"] == "Private notes v2"
    assert updated.json()["slug"] == "private-notes"
    assert updated.json()["endpoint"] == created.json()["endpoint"]
    assert updated.json()["environment"] == {"NOTES_TOKEN": "replaced-secret", "ADDED_TOKEN": "new-secret"}

    spec, launch, sse_launch = runtime.replacements[0]
    assert spec.slug == "private-notes"
    assert spec.name == "Private notes v2"
    assert spec.environment == {"NOTES_TOKEN": "replaced-secret", "ADDED_TOKEN": "new-secret"}
    assert spec.stateful is True
    assert launch.image == "supercorp/supergateway:3.4.3-uvx"
    assert sse_launch.image == "supercorp/supergateway:3.4.3-uvx"

    listed = client.get("/api/servers")
    assert listed.json()[0]["name"] == "Private notes v2"
    assert listed.json()[0]["environment"] == {"NOTES_TOKEN": "replaced-secret", "ADDED_TOKEN": "new-secret"}


def test_panel_keeps_the_old_configuration_when_an_edit_candidate_fails(tmp_path):
    class FailingReplaceRuntime(FakeRuntime):
        def replace(self, spec, launch, sse_launch):
            raise RuntimeError("candidate handshake failed")

    client = authenticated_client(make_app(tmp_path, FailingReplaceRuntime()))
    client.post(
        "/api/servers",
        json={"name": "Stable service", "command": "npx", "args": ["stable-mcp"], "env": {"TOKEN": "old-secret"}},
    )

    rejected = client.patch(
        "/api/servers/stable-service",
        json={"name": "Broken update", "command": "npx", "args": ["broken-mcp"], "env": "TOKEN=new-secret"},
    )

    assert rejected.status_code == 502
    listed = client.get("/api/servers").json()
    assert listed[0]["name"] == "Stable service"
    assert listed[0]["arguments"] == ["stable-mcp"]
    assert listed[0]["environment"] == {"TOKEN": "old-secret"}


def test_panel_has_no_platform_owned_services_and_allows_frontend_managed_grok(tmp_path):
    runtime = FakeRuntime()
    client = authenticated_client(make_app(tmp_path, runtime))

    assert client.get("/api/servers").json() == []

    created = client.post(
        "/api/servers",
        json={"name": "Grok Search", "command": "npx", "args": ["-y", "grok-search-rs-pc@latest"]},
    )

    assert created.status_code == 201
    assert created.json()["slug"] == "grok-search"
    assert created.json()["managed"] is True
    assert re.fullmatch(r"https://mcp\.942645\.xyz/grok-search/[A-Za-z0-9_-]{32}/mcp", created.json()["endpoint"])
    assert runtime.launches[0][0].arguments == ["grok-search-rs-pc@latest"]

    deleted = client.delete("/api/servers/grok-search")
    assert deleted.status_code == 204
    assert runtime.removed == ["grok-search"]


def test_proxy_never_forwards_client_supplied_upstream_keys():
    from app.main import forwarded_mcp_headers

    request_headers = {
        "Accept": "application/json",
        "X-Grok-Api-Key": "gateway-only-grok-key",
        "X-Tavily-Api-Key": "gateway-only-tavily-key",
        "Authorization": "Basic client-credential",
    }

    assert forwarded_mcp_headers("grok-search", request_headers) == {"Accept": "application/json"}
    assert forwarded_mcp_headers("github", request_headers) == {"Accept": "application/json"}


def test_proxy_requires_the_service_url_key_not_an_authorization_header(tmp_path):
    client = authenticated_client(make_app(tmp_path, FakeRuntime()))
    created = client.post(
        "/api/servers",
        json={"name": "GitHub", "command": "npx", "args": ["github-mcp"]},
    )

    assert created.status_code == 201
    assert client.post(
        "/proxy/github/mcp",
        headers={"Authorization": "Basic legacy-client-credential"},
    ).status_code == 404
    assert client.post(
        "/proxy/github/mcp",
        headers={"X-MCP-Access-Key": "wrong-key"},
    ).status_code == 404


def test_loopback_alone_no_longer_grants_keyless_proxy_access(tmp_path):
    import asyncio

    import httpx

    app = make_app(tmp_path, FakeRuntime())
    client = authenticated_client(app)
    assert client.post(
        "/api/servers", json={"name": "GitHub", "command": "npx", "args": ["github-mcp"]}
    ).status_code == 201

    async def exercise():
        # ASGITransport defaults to client=("127.0.0.1", 123); TestClient does not.
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://panel.test"
        ) as loopback:
            denied = await loopback.post("/proxy/github/mcp")
            allowed = await loopback.post(
                "/proxy/github/mcp", headers={"X-MCP-Admin-Proxy": "true"}
            )
            return denied.status_code, allowed.status_code

    # 200 would require a live upstream; 502 means auth passed and forwarding was attempted.
    denied, allowed = asyncio.run(exercise())
    assert denied == 404
    assert allowed != 404


def test_repeated_verification_reuses_a_cached_result_until_edit(tmp_path):
    runtime = FakeRuntime()
    client = authenticated_client(make_app(tmp_path, runtime))
    client.post(
        "/api/servers", json={"name": "GitHub", "command": "npx", "args": ["github-mcp"]}
    )

    assert client.post("/api/servers/github/verify").status_code == 200
    assert client.post("/api/servers/github/verify").status_code == 200
    assert len(runtime.verifications) == 1

    client.patch(
        "/api/servers/github",
        json={"name": "GitHub", "command": "npx", "args": ["github-mcp", "--verbose"]},
    )
    assert client.post("/api/servers/github/verify").status_code == 200
    assert len(runtime.verifications) == 2


def test_rotating_a_server_key_changes_the_public_endpoint(tmp_path):
    client = authenticated_client(make_app(tmp_path, FakeRuntime()))
    created = client.post(
        "/api/servers", json={"name": "GitHub", "command": "npx", "args": ["github-mcp"]}
    ).json()
    old_endpoint = created["endpoint"]

    rotated = client.post("/api/servers/github/rotate-key")

    assert rotated.status_code == 200
    assert rotated.json()["endpoint"] != old_endpoint
    assert client.get("/api/servers").json()[0]["endpoint"] == rotated.json()["endpoint"]


def test_existing_servers_receive_a_stable_url_key_during_database_migration(tmp_path):
    database = tmp_path / "panel.sqlite3"
    connection = sqlite3.connect(database)
    connection.executescript(
        """
        CREATE TABLE servers (
            slug TEXT PRIMARY KEY, name TEXT NOT NULL, runtime TEXT NOT NULL,
            arguments_json TEXT NOT NULL, environment_json TEXT NOT NULL,
            stateful INTEGER NOT NULL, status TEXT NOT NULL
        );
        INSERT INTO servers VALUES (
            'legacy-search', 'Legacy search', 'npx', '[\"search-mcp\"]', '{}', 0, 'running'
        );
        """
    )
    connection.commit()
    connection.close()

    client = authenticated_client(make_app(tmp_path, FakeRuntime()))
    listed = client.get("/api/servers")

    assert listed.status_code == 200
    endpoint = listed.json()[0]["endpoint"]
    assert re.fullmatch(r"https://mcp\.942645\.xyz/legacy-search/[A-Za-z0-9_-]{32}/mcp", endpoint)
    # Services created before the SSE switch existed keep running SSE.
    assert listed.json()[0]["enable_sse"] is True
    assert listed.json()[0]["sse_endpoint"].endswith("/sse")


def test_panel_page_is_served(tmp_path):
    response = browser_client(make_app(tmp_path, FakeRuntime())).get("/")

    assert response.status_code == 200
    assert "MCP 服务台" in response.text
    assert "导入配置" in response.text
    assert 'id="login-form"' in response.text


def test_panel_page_keeps_service_cards_to_name_address_and_actions(tmp_path):
    page = browser_client(make_app(tmp_path, FakeRuntime())).get("/")

    assert "面板内置 · 受保护服务" not in page.text
    assert "controls.append(verify, showTools, edit, rotate, del)" in page.text
    assert 'id="panel-version"' in page.text
    assert "configured_command" in page.text
    assert "configured_package" in page.text
    assert "配置包 ·" in page.text
    assert "配置命令 ·" in page.text
    assert "实际服务版本 ·" in page.text
    assert 'id="refresh"' not in page.text


def test_panel_checks_session_on_load_and_when_tab_returns(tmp_path):
    page = browser_client(make_app(tmp_path, FakeRuntime())).get("/")

    assert "checkSession()" in page.text
    assert "visibilitychange" in page.text
    assert "api/auth/session" in page.text


def test_panel_copy_has_a_fallback_and_delete_is_guarded(tmp_path):
    page = browser_client(make_app(tmp_path, FakeRuntime())).get("/")

    assert "const copyText = async" in page.text
    assert "document.execCommand('copy')" in page.text
    assert "del.disabled = true" in page.text


def test_panel_page_shows_an_independent_sse_compatibility_address(tmp_path):
    page = browser_client(make_app(tmp_path, FakeRuntime())).get("/")

    assert "SSE 兼容地址" in page.text
    assert "item.sse_endpoint" in page.text


def test_panel_uses_the_dark_ops_dashboard_layout_on_desktop_and_mobile(tmp_path):
    page = browser_client(make_app(tmp_path, FakeRuntime())).get("/")

    assert 'class="brand-mark"' in page.text
    assert "service-status" in page.text
    assert "backdrop-filter: blur(30px) saturate(160%);" in page.text
    assert "Streamable HTTP 地址" in page.text
    assert (
        "#servers {\n"
        "      display: grid;\n"
        "      grid-template-columns: repeat(auto-fill, minmax(350px, 1fr));"
    ) in page.text
    assert "@media (max-width: 640px)" in page.text
    assert "#servers {\n        grid-template-columns: 1fr;" in page.text
    assert (
        ".mini-btn, .card-controls button, .section-right button {\n"
        "        min-height: 44px;"
    ) in page.text
    assert (
        ".endpoint code {\n"
        "        white-space: normal;\n"
        "        overflow-wrap: anywhere;"
    ) in page.text
    assert ".field-hint code {\n      display: inline;" in page.text


def test_panel_masks_access_keys_until_the_admin_reveals_them(tmp_path):
    page = browser_client(make_app(tmp_path, FakeRuntime())).get("/")

    assert "const maskEndpointUrl = (rawUrl, revealed)" in page.text
    assert "const revealedKeys = new Set();" in page.text
    assert "parts[1] = '••••';" in page.text
    # Copying and revealing must still use the real URL, never the masked text.
    assert "copyBtn.onclick = () => copyText(url, copyLabel);" in page.text
    assert "toggleKeyBtn.textContent = shown ? '隐藏密钥' : '显示密钥';" in page.text


def test_panel_rejects_unsafe_wallpaper_urls(tmp_path):
    page = browser_client(make_app(tmp_path, FakeRuntime())).get("/")

    assert "const isSafeWallpaper = (value)" in page.text
    assert "/^data:image\\/[a-z0-9.+-]+;base64,/i.test(value)" in page.text
    assert "parsed.protocol === 'https:'" in page.text
    assert "parsed.protocol === 'http:' && location.protocol === 'http:'" in page.text
    # The URL goes into an inline style, so quotes and backslashes are escaped.
    assert "const cssUrl = (value)" in page.text


def test_panel_restores_unsaved_appearance_changes_when_the_dialog_closes(tmp_path):
    page = browser_client(make_app(tmp_path, FakeRuntime())).get("/")

    assert "appearanceDialog.addEventListener('close', revertAppearance);" in page.text
    assert "appearanceSnapshot = { ...appearance };" in page.text
    assert "appearance = { ...appearanceSnapshot };" in page.text
    # An unset dim follows the theme instead of being pinned to a magic number.
    assert "const THEME_DIM = { twilight: 26, aurora: 26, midnight: 26, daylight: 12 };" in page.text
    assert "?? 44" not in page.text


def test_panel_gives_the_verify_button_immediate_loading_feedback(tmp_path):
    page = browser_client(make_app(tmp_path, FakeRuntime())).get("/")

    assert "@keyframes verify-spin" in page.text
    assert ".secondary.loading::before" in page.text
    assert "验证中" in page.text
    assert "正在验证 ${item.name} 的 MCP 工具…" in page.text
    assert "verify.disabled = true" in page.text
    assert "verify.setAttribute('aria-busy', 'true')" in page.text
    assert "verify.classList.add('loading')" in page.text
    assert "verify.disabled = false" in page.text
    assert "verify.classList.remove('loading')" in page.text


def test_panel_page_can_expand_a_service_tool_list_on_demand(tmp_path):
    page = browser_client(make_app(tmp_path, FakeRuntime())).get("/")

    assert "工具" in page.text
    assert "tool-panel" in page.text
    assert "aria-expanded" in page.text
    assert "正在读取 ${item.name} 的工具…" in page.text
    assert "renderToolList" in page.text


def test_panel_page_edits_full_environment_values_for_existing_services(tmp_path):
    page = browser_client(make_app(tmp_path, FakeRuntime())).get("/")

    assert "编辑 MCP 服务" in page.text
    assert "current ? 'PATCH' : 'POST'" in page.text
    assert "item.environment" in page.text
    assert "Object.entries(item.environment || {})" in page.text
    assert "表单内容为准" in page.text
    assert "remove_env" not in page.text
    assert "值不会显示" not in page.text


def test_panel_page_accepts_key_value_environment_lines(tmp_path):
    page = browser_client(make_app(tmp_path, FakeRuntime())).get("/")

    assert "KEY=value，每行一个" in page.text
    assert re.search(r"env:\s*\$\('env'\)\.value", page.text)


def test_panel_can_verify_the_actual_mcp_contract_for_a_service(tmp_path):
    runtime = FakeRuntime()
    client = authenticated_client(make_app(tmp_path, runtime))
    client.post(
        "/api/servers",
        json={"name": "Search", "command": "npx", "args": ["-y", "search-mcp"]},
    )

    verified = client.post("/api/servers/search/verify")

    assert verified.status_code == 200
    assert verified.json() == {
        "status": "ready",
        "tool_count": 3,
        "server_info": {"name": "search-mcp", "version": "1.2.3"},
        "tools": [
            {"name": "search_web", "description": "Search indexed web pages."},
            {"name": "server_status", "description": ""},
            {"name": "fetch_page", "description": "Fetch one URL."},
        ],
    }
    assert runtime.verifications == ["search"]
