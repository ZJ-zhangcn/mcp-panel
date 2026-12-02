from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import re
import secrets
import shlex
import sqlite3
import subprocess
import threading
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Protocol

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask
import httpx

PUBLIC_ORIGIN = os.environ.get("MCP_PANEL_PUBLIC_ORIGIN", "https://mcp.942645.xyz").rstrip("/")
NPX_IMAGE = "supercorp/supergateway:3.4.3"
UVX_IMAGE = "supercorp/supergateway:3.4.3-uvx"
SLUG_RE = re.compile(r"^[a-z][a-z0-9-]{0,47}$")
ENVIRONMENT_KEY_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
MCP_ACCESS_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{32}$")
MCP_PROXY_HEADERS = {"accept", "content-type", "mcp-session-id", "last-event-id"}
MCP_PROXY_TIMEOUT_SECONDS = 180.0
MCP_SESSION_TIMEOUT_MS = 7_200_000  # 2 hours
SSE_SUBSCRIPTION_TIMEOUT_SECONDS = 3600.0
SESSION_LIFETIME_SECONDS = 8 * 60 * 60
REVOKED_SESSIONS_SCHEMA = (
    "subject TEXT NOT NULL, issued_at INTEGER NOT NULL, jti TEXT NOT NULL, "
    "PRIMARY KEY (subject, issued_at, jti)"
)
# Login throttling protects the htpasswd check from online guessing.  Only
# failed attempts are counted: counting successes would lock the owner out
# after a few normal logins.  Nginx overwrites X-Real-IP with the real socket
# address (and the panel port is loopback-bound), so the client key cannot be
# forged by the browser.  A global lockout is deliberately avoided: an
# unauthenticated attacker could otherwise keep the owner locked out.
LOGIN_MAX_ATTEMPTS = 5
LOGIN_WINDOW_SECONDS = 300
LOGIN_LOCKOUT_SECONDS = 900
# Bound the per-client table so a distributed source cannot grow it without
# limit; Nginx overwrites X-Real-IP, so keys cannot be forged cheaply.
LOGIN_MAX_TRACKED_CLIENTS = 4096

logger = logging.getLogger("mcp-panel")


def mcp_proxy_timeout_seconds() -> float:
    raw_value = os.environ.get("MCP_PROXY_TIMEOUT_SECONDS")
    if raw_value is None:
        return MCP_PROXY_TIMEOUT_SECONDS
    try:
        value = float(raw_value)
    except (TypeError, ValueError):
        return MCP_PROXY_TIMEOUT_SECONDS
    return value if value > 0 else MCP_PROXY_TIMEOUT_SECONDS


def mcp_session_timeout_ms() -> int:
    raw_value = os.environ.get("MCP_SESSION_TIMEOUT_MS")
    if raw_value is None:
        return MCP_SESSION_TIMEOUT_MS
    try:
        value = int(raw_value)
    except (TypeError, ValueError):
        return MCP_SESSION_TIMEOUT_MS
    return value if value > 0 else MCP_SESSION_TIMEOUT_MS


def startup_failure_detail(error: BaseException) -> str:
    """Explain a failed create with the container's own output when we have it."""
    return describe_verification_failure(error, "MCP 容器启动失败，请检查包名、参数和环境变量")


def replace_failure_detail(error: BaseException) -> str:
    """Explain a failed edit; the previous container keeps serving traffic."""
    return describe_verification_failure(error, "新配置验证失败，原服务保持运行")


def describe_verification_failure(error: BaseException, fallback: str) -> str:
    # Imported lazily so app.main stays importable without the docker SDK
    # (tests substitute a fake runtime everywhere except the runtime tests).
    from app.runtime import StartupVerificationError

    if isinstance(error, StartupVerificationError) and error.logs:
        return f"{fallback}。容器输出：{error.logs[-600:]}"
    return fallback


def upstream_failure_response(error: httpx.HTTPError) -> tuple[int, str]:
    """Map a failed proxy request to the status a client can act on.

    ``ConnectError`` means the container socket is not there (still booting,
    restarting after an OOM kill, or removed), so the service is unavailable
    rather than broken.  Timeouts mean the container is up but did not answer
    in time.  Anything else keeps the historical 502.
    """
    if isinstance(error, (httpx.ConnectError, httpx.ConnectTimeout)):
        return 503, "托管 MCP 容器未就绪，请稍后重试"
    if isinstance(error, httpx.PoolTimeout):
        return 503, "托管 MCP 连接已满，请稍后重试"
    if isinstance(error, httpx.TimeoutException):
        return 504, "托管 MCP 响应超时，请稍后重试"
    return 502, "托管 MCP 暂时不可用"


@dataclass(frozen=True)
class ServerSpec:
    name: str
    slug: str
    runtime: str
    arguments: list[str]
    environment: dict[str, str]
    stateful: bool = True
    access_key: str = ""
    # Each service runs one container per transport.  SSE is only needed for
    # legacy clients that cannot speak Streamable HTTP, so it can be disabled
    # to halve the container count.
    enable_sse: bool = True


@dataclass(frozen=True)
class Launch:
    image: str
    command: list[str]
    environment: dict[str, str]


class Runtime(Protocol):
    def ensure_network(self) -> None: ...

    def start(self, spec: ServerSpec, launch: Launch, sse_launch: Launch | None) -> str: ...

    def replace(self, spec: ServerSpec, launch: Launch, sse_launch: Launch | None) -> str: ...

    def remove(self, slug: str) -> None: ...

    def reconcile(self, known_slugs: set[str]) -> None: ...

    def status(self, slug: str, enable_sse: bool = True) -> str: ...

    def verify(self, slug: str, enable_sse: bool = True) -> dict[str, Any]: ...

    def target(self, slug: str) -> str: ...

    def sse_target(self, slug: str) -> str: ...


class CreateServerRequest(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    command: str
    args: list[str] = Field(min_length=1, max_length=64)
    env: dict[str, str] | str = Field(default_factory=dict)
    stateful: bool = True
    enable_sse: bool = True


class UpdateServerRequest(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    command: str
    args: list[str] = Field(min_length=1, max_length=64)
    env: dict[str, str] | str = Field(default_factory=dict)
    stateful: bool = True
    enable_sse: bool = True


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=160)
    password: str = Field(min_length=1, max_length=512)


class Authenticator(Protocol):
    def verify(self, username: str, password: str) -> bool: ...


class HtpasswdAuthenticator:
    def __init__(self, file_path: Path):
        self.file_path = file_path

    def verify(self, username: str, password: str) -> bool:
        try:
            result = subprocess.run(
                ["htpasswd", "-vbi", str(self.file_path), username],
                input=f"{password}\n",
                text=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=3,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return False
        return result.returncode == 0


def load_session_secret() -> str:
    configured = os.environ.get("MCP_PANEL_SESSION_SECRET")
    if configured:
        return configured
    secret_file = Path(os.environ.get("MCP_PANEL_SESSION_SECRET_FILE", "/data/session-secret"))
    try:
        existing = secret_file.read_text().strip()
    except FileNotFoundError:
        existing = ""
    if existing:
        return existing
    secret_file.parent.mkdir(parents=True, exist_ok=True)
    generated = secrets.token_urlsafe(48)
    try:
        descriptor = os.open(secret_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return secret_file.read_text().strip()
    with os.fdopen(descriptor, "w") as handle:
        handle.write(generated)
    return generated


def create_session(username: str, secret: str) -> tuple[str, int, str]:
    issued_at = int(time.time())
    jti = secrets.token_urlsafe(16)
    payload = base64.urlsafe_b64encode(
        json.dumps(
            {
                "sub": username,
                "iat": issued_at,
                "exp": issued_at + SESSION_LIFETIME_SECONDS,
                "jti": jti,
            },
            separators=(",", ":"),
        ).encode()
    ).decode().rstrip("=")
    signature = hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()
    return f"{payload}.{signature}", issued_at, jti


def session_claims(token: str | None, secret: str) -> tuple[str, int, str] | None:
    if not token or "." not in token:
        return None
    payload, signature = token.rsplit(".", 1)
    expected = hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(signature, expected):
        return None
    try:
        decoded = base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))
        session = json.loads(decoded)
        subject = session.get("sub")
        issued_at = int(session["iat"])
        expires_at = int(session["exp"])
        jti = session.get("jti", "")
        if not isinstance(subject, str) or not isinstance(jti, str) or expires_at < int(time.time()):
            return None
        return subject, issued_at, jti
    except (ValueError, TypeError, KeyError, json.JSONDecodeError):
        return None


def slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    if not slug:
        slug = f"mcp-{hashlib.sha256(name.encode('utf-8')).hexdigest()[:10]}"
    if not SLUG_RE.fullmatch(slug):
        raise ValueError("名称生成的访问标识不符合要求")
    return slug


def new_mcp_access_key() -> str:
    return secrets.token_urlsafe(24)


def accepts_mcp_access_key(spec: ServerSpec, access_key: str | None) -> bool:
    return bool(
        access_key
        and MCP_ACCESS_KEY_RE.fullmatch(access_key)
        and hmac.compare_digest(spec.access_key, access_key)
    )


def parse_environment(value: dict[str, str] | str) -> dict[str, str]:
    if isinstance(value, dict):
        environment = dict(value)
    elif value.lstrip().startswith("{"):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError as error:
            raise ValueError("环境变量 JSON 格式不正确") from error
        if not isinstance(parsed, dict):
            raise ValueError("环境变量 JSON 必须是对象")
        environment = parsed
    else:
        environment = {}
        for line_number, raw_line in enumerate(value.splitlines(), start=1):
            if not raw_line.strip():
                continue
            if "=" not in raw_line:
                raise ValueError(f"环境变量第 {line_number} 行应为 KEY=value")
            key, raw_value = raw_line.split("=", 1)
            key = key.strip()
            if key in environment:
                raise ValueError(f"环境变量 {key} 重复")
            environment[key] = raw_value
    if any(not isinstance(item, str) for item in environment.values()):
        raise ValueError("环境变量值必须是字符串")
    if any(not ENVIRONMENT_KEY_RE.fullmatch(key) for key in environment):
        raise ValueError("环境变量名格式不正确")
    return environment


def build_server_spec(
    *,
    name: str,
    slug: str,
    command: str,
    args: list[str],
    environment: dict[str, str],
    stateful: bool,
    access_key: str | None = None,
    enable_sse: bool = True,
) -> ServerSpec:
    runtime = command.strip()
    if runtime not in {"npx", "uvx"}:
        raise ValueError("仅支持 npx 或 uvx")
    arguments = [arg.strip() for arg in args]
    if not all(arguments):
        raise ValueError("参数不能包含空值")
    if runtime == "npx":
        arguments = [arg for arg in arguments if arg != "-y"]
    if not arguments:
        raise ValueError("请提供 MCP 包名")
    if any("\x00" in arg for arg in arguments):
        raise ValueError("参数包含非法字符")
    return ServerSpec(
        name=name.strip(),
        slug=slug,
        runtime=runtime,
        arguments=arguments,
        environment=environment,
        stateful=stateful,
        access_key=access_key or new_mcp_access_key(),
        enable_sse=enable_sse,
    )


def build_spec(payload: CreateServerRequest) -> ServerSpec:
    return build_server_spec(
        name=payload.name,
        slug=slugify(payload.name),
        command=payload.command,
        args=payload.args,
        environment=parse_environment(payload.env),
        stateful=payload.stateful,
        enable_sse=payload.enable_sse,
    )


def build_updated_spec(payload: UpdateServerRequest, existing: ServerSpec) -> ServerSpec:
    return build_server_spec(
        name=payload.name,
        slug=existing.slug,
        command=payload.command,
        args=payload.args,
        environment=parse_environment(payload.env),
        stateful=payload.stateful,
        access_key=existing.access_key,
        enable_sse=payload.enable_sse,
    )


def build_launch(spec: ServerSpec) -> Launch:
    stdio = f"{spec.runtime} "
    if spec.runtime == "npx":
        stdio += "-y "
    stdio += shlex.join(spec.arguments)
    command = [
        "--stdio",
        stdio,
        "--outputTransport",
        "streamableHttp",
        "--port",
        "8000",
        "--streamableHttpPath",
        "/mcp",
        "--healthEndpoint",
        "/healthz",
    ]
    if spec.stateful:
        command.extend(["--stateful", "--sessionTimeout", str(mcp_session_timeout_ms())])
    return Launch(
        image=UVX_IMAGE if spec.runtime == "uvx" else NPX_IMAGE,
        command=command,
        environment=spec.environment,
    )


def build_sse_launch(spec: ServerSpec) -> Launch:
    stdio = f"{spec.runtime} "
    if spec.runtime == "npx":
        stdio += "-y "
    stdio += shlex.join(spec.arguments)
    return Launch(
        image=UVX_IMAGE if spec.runtime == "uvx" else NPX_IMAGE,
        command=[
            "--stdio",
            stdio,
            "--outputTransport",
            "sse",
            "--port",
            "8000",
            "--ssePath",
            "/sse",
            "--messagePath",
            "/message",
            "--baseUrl",
            f"{PUBLIC_ORIGIN}/{spec.slug}/{spec.access_key}",
            "--logLevel",
            "none",
            "--healthEndpoint",
            "/healthz",
        ],
        environment=spec.environment,
    )


class LoginThrottle:
    """Failure-count limiter for login, keyed by client identifier.

    ``reserve`` spends one attempt and decides admission in the same critical
    section, so a concurrent burst cannot all pass before any failure lands.
    """

    def __init__(
        self,
        max_attempts: int = LOGIN_MAX_ATTEMPTS,
        window_seconds: float = LOGIN_WINDOW_SECONDS,
        lockout_seconds: float = LOGIN_LOCKOUT_SECONDS,
        max_tracked_clients: int = LOGIN_MAX_TRACKED_CLIENTS,
    ):
        self.max_attempts = max_attempts
        self.window_seconds = window_seconds
        self.lockout_seconds = lockout_seconds
        self.max_tracked_clients = max_tracked_clients
        self._lock = threading.Lock()
        self._attempts: dict[str, list[float]] = {}
        self._blocked_until: dict[str, float] = {}

    def retry_after(self, key: str, now: float | None = None) -> float:
        now = time.monotonic() if now is None else now
        with self._lock:
            return max(0.0, self._blocked_until.get(key, 0.0) - now)

    def reserve(self, key: str, now: float | None = None) -> bool:
        """Atomically spend one attempt; False means the caller must refuse.

        Counting before the password check closes the race where a concurrent
        burst all passes a read-only check before any failure is recorded.
        """
        now = time.monotonic() if now is None else now
        with self._lock:
            return self._record_attempt(key, now)

    def record_success(self, key: str) -> None:
        with self._lock:
            self._attempts.pop(key, None)
            # Holding the password clears the lockout too; otherwise a few
            # typos followed by a correct login would still shut the owner out.
            self._blocked_until.pop(key, None)

    @property
    def tracked_keys(self) -> int:
        """Number of keys currently held; used to assert bounded memory."""
        with self._lock:
            return len(self._attempts) + len(self._blocked_until)

    def _record_attempt(self, key: str, now: float) -> bool:
        self._prune(now)
        if self._blocked_until.get(key, 0.0) > now:
            return False
        if not self._make_room(key):
            # Saturated by live lockouts: refuse the new key rather than evict
            # one, since eviction is exactly how an attacker could clear a
            # lockout by flooding the table with fresh keys.
            return False
        attempts = [
            value for value in self._attempts.get(key, []) if now - value < self.window_seconds
        ]
        attempts.append(now)
        self._attempts[key] = attempts
        if len(attempts) >= self.max_attempts:
            # A locked key occupies one entry, not two: keep the attempt list
            # out of the table so the memory bound stays exact.
            self._attempts.pop(key, None)
            self._blocked_until[key] = now + self.lockout_seconds
        return True

    def _make_room(self, key: str) -> bool:
        if key in self._attempts or key in self._blocked_until:
            return True
        return len(self._attempts) + len(self._blocked_until) < self.max_tracked_clients

    def _prune(self, now: float) -> None:
        for key in [key for key, until in self._blocked_until.items() if until <= now]:
            del self._blocked_until[key]
        for key, attempts in list(self._attempts.items()):
            if not attempts or now - attempts[-1] >= self.window_seconds:
                del self._attempts[key]


class Store:
    def __init__(self, database_path: Path):
        database_path.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(database_path, check_same_thread=False)
        self._lock = threading.RLock()
        with self._lock:
            self.connection.execute("PRAGMA journal_mode=WAL")
            self.connection.execute(
                """
                CREATE TABLE IF NOT EXISTS servers (
                    slug TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    runtime TEXT NOT NULL,
                    arguments_json TEXT NOT NULL,
                    environment_json TEXT NOT NULL,
                    stateful INTEGER NOT NULL,
                    access_key TEXT NOT NULL,
                    status TEXT NOT NULL,
                    enable_sse INTEGER NOT NULL DEFAULT 1
                )
                """
            )
            self.connection.execute(
                f"CREATE TABLE IF NOT EXISTS revoked_sessions ({REVOKED_SESSIONS_SCHEMA})"
            )
            revoked_columns = {row[1] for row in self.connection.execute("PRAGMA table_info(revoked_sessions)")}
            if "jti" not in revoked_columns:
                self.connection.execute("DROP TABLE IF EXISTS revoked_sessions_legacy")
                self.connection.execute("ALTER TABLE revoked_sessions RENAME TO revoked_sessions_legacy")
                self.connection.execute(
                    f"CREATE TABLE revoked_sessions ({REVOKED_SESSIONS_SCHEMA})"
                )
            # DDL runs outside sqlite3's implicit transaction, so a crash after
            # the rename can leave the old rows behind.  Merge them (as legacy
            # jti="") on every startup so a logged-out legacy cookie cannot
            # become valid again after an interrupted upgrade.
            legacy_table = self.connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'revoked_sessions_legacy'"
            ).fetchone()
            if legacy_table:
                self.connection.execute(
                    "INSERT OR IGNORE INTO revoked_sessions (subject, issued_at, jti) "
                    "SELECT subject, issued_at, '' FROM revoked_sessions_legacy"
                )
                self.connection.execute("DROP TABLE revoked_sessions_legacy")
            self.purge_expired_revoked_sessions()
            columns = {row[1] for row in self.connection.execute("PRAGMA table_info(servers)")}
            if "access_key" not in columns:
                self.connection.execute("ALTER TABLE servers ADD COLUMN access_key TEXT")
            if "enable_sse" not in columns:
                # Existing services have always run an SSE container; the
                # column value only overrides that default after a real edit.
                self.connection.execute(
                    "ALTER TABLE servers ADD COLUMN enable_sse INTEGER NOT NULL DEFAULT 1"
                )
            missing_access_keys = self.connection.execute(
                "SELECT slug FROM servers WHERE access_key IS NULL OR access_key = ''"
            ).fetchall()
            for (slug,) in missing_access_keys:
                self.connection.execute("UPDATE servers SET access_key = ? WHERE slug = ?", (new_mcp_access_key(), slug))
            self.connection.commit()

    def insert(self, spec: ServerSpec, status: str) -> None:
        with self._lock:
            self.connection.execute(
                "INSERT INTO servers (slug, name, runtime, arguments_json, environment_json, stateful, access_key, status, enable_sse) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    spec.slug,
                    spec.name,
                    spec.runtime,
                    json.dumps(spec.arguments),
                    json.dumps(spec.environment),
                    int(spec.stateful),
                    spec.access_key,
                    status,
                    int(spec.enable_sse),
                ),
            )
            self.connection.commit()

    def list(self) -> list[tuple[ServerSpec, str]]:
        with self._lock:
            rows = self.connection.execute(
                "SELECT slug, name, runtime, arguments_json, environment_json, stateful, access_key, status, enable_sse "
                "FROM servers ORDER BY name COLLATE NOCASE"
            ).fetchall()
        return [
            (
                ServerSpec(
                    slug=row[0],
                    name=row[1],
                    runtime=row[2],
                    arguments=json.loads(row[3]),
                    environment=json.loads(row[4]),
                    stateful=bool(row[5]),
                    access_key=row[6],
                    enable_sse=bool(row[8]),
                ),
                row[7],
            )
            for row in rows
        ]

    def get(self, slug: str) -> ServerSpec | None:
        with self._lock:
            row = self.connection.execute(
                "SELECT slug, name, runtime, arguments_json, environment_json, stateful, access_key, enable_sse "
                "FROM servers WHERE slug = ?",
                (slug,),
            ).fetchone()
        if row is None:
            return None
        return ServerSpec(
            slug=row[0],
            name=row[1],
            runtime=row[2],
            arguments=json.loads(row[3]),
            environment=json.loads(row[4]),
            stateful=bool(row[5]),
            access_key=row[6],
            enable_sse=bool(row[7]),
        )

    def update(self, spec: ServerSpec, status: str) -> bool:
        with self._lock:
            cursor = self.connection.execute(
                "UPDATE servers SET name = ?, runtime = ?, arguments_json = ?, environment_json = ?, stateful = ?, "
                "access_key = ?, status = ?, enable_sse = ? WHERE slug = ?",
                (
                    spec.name,
                    spec.runtime,
                    json.dumps(spec.arguments),
                    json.dumps(spec.environment),
                    int(spec.stateful),
                    spec.access_key,
                    status,
                    int(spec.enable_sse),
                    spec.slug,
                ),
            )
            self.connection.commit()
            return cursor.rowcount == 1

    def exists(self, slug: str) -> bool:
        with self._lock:
            return self.connection.execute("SELECT 1 FROM servers WHERE slug = ?", (slug,)).fetchone() is not None

    def delete(self, slug: str) -> bool:
        with self._lock:
            cursor = self.connection.execute("DELETE FROM servers WHERE slug = ?", (slug,))
            self.connection.commit()
            return cursor.rowcount == 1

    def revoke_session(self, subject: str, issued_at: int, jti: str) -> None:
        with self._lock:
            self.purge_expired_revoked_sessions()
            self.connection.execute(
                "INSERT OR IGNORE INTO revoked_sessions (subject, issued_at, jti) VALUES (?, ?, ?)",
                (subject, issued_at, jti),
            )
            self.connection.commit()

    def is_session_revoked(self, subject: str, issued_at: int, jti: str) -> bool:
        with self._lock:
            return (
                self.connection.execute(
                    "SELECT 1 FROM revoked_sessions WHERE subject = ? AND issued_at = ? AND jti = ?",
                    (subject, issued_at, jti),
                ).fetchone()
                is not None
            )

    def purge_expired_revoked_sessions(self, now: int | None = None) -> None:
        cutoff = (int(time.time()) if now is None else now) - SESSION_LIFETIME_SECONDS
        with self._lock:
            self.connection.execute("DELETE FROM revoked_sessions WHERE issued_at < ?", (cutoff,))
            self.connection.commit()


def public_server(spec: ServerSpec, status: str) -> dict[str, Any]:
    return {
        "name": spec.name,
        "slug": spec.slug,
        "runtime": spec.runtime,
        "arguments": spec.arguments,
        "configured_package": configured_package(spec),
        "configured_command": configured_command(spec),
        "environment": spec.environment,
        "stateful": spec.stateful,
        "enable_sse": spec.enable_sse,
        "status": status,
        "endpoint": f"{PUBLIC_ORIGIN}/{spec.slug}/{spec.access_key}/mcp",
        "sse_endpoint": (
            f"{PUBLIC_ORIGIN}/{spec.slug}/{spec.access_key}/sse" if spec.enable_sse else None
        ),
        "managed": True,
    }


def configured_command(spec: ServerSpec) -> str:
    command = [spec.runtime]
    if spec.runtime == "npx":
        command.append("-y")
    command.extend(spec.arguments)
    return shlex.join(command)


def configured_package(spec: ServerSpec) -> str:
    """Return the configured package reference, separate from its launch command."""
    package_flags = {"--package", "-p", "--from", "--with"}
    for index, argument in enumerate(spec.arguments[:-1]):
        if argument in package_flags:
            return spec.arguments[index + 1]
    for argument in spec.arguments:
        if not argument.startswith("-"):
            return argument
    return spec.arguments[0] if spec.arguments else ""


def panel_metadata() -> dict[str, str]:
    revision = os.environ.get("MCP_PANEL_REVISION", "dev")
    version = os.environ.get("MCP_PANEL_VERSION") or revision
    return {"name": "mcp-panel", "version": version, "revision": revision}


def is_trusted_proxy_address(host: str) -> bool:
    """True when the TCP peer can only be the local reverse proxy.

    The published port is bound to 127.0.0.1, so only the host's Nginx can
    reach it.  Use the peer address, never a forwarded header, to decide.
    """
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return address.is_loopback


def forwarded_mcp_headers(_slug: str, request_headers: Mapping[str, str]) -> dict[str, str]:
    return {name: value for name, value in request_headers.items() if name.lower() in MCP_PROXY_HEADERS}


def create_app(
    *,
    db_path: Path,
    runtime: Runtime,
    authenticator: Authenticator | None = None,
    session_secret: str | None = None,
    reconcile: bool = False,
) -> FastAPI:
    store = Store(db_path)
    active_authenticator = authenticator or HtpasswdAuthenticator(
        Path(os.environ.get("MCP_PANEL_HTPASSWD_FILE", "/etc/mcp-panel/mcp.htpasswd"))
    )
    active_session_secret = session_secret or load_session_secret()

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        try:
            yield
        finally:
            for client in app.state.mcp_clients.values():
                await client.aclose()

    app = FastAPI(title="MCP Panel", docs_url=None, redoc_url=None, lifespan=lifespan)
    app.state.mcp_clients = {
        "sse": httpx.AsyncClient(timeout=httpx.Timeout(SSE_SUBSCRIPTION_TIMEOUT_SECONDS, connect=10.0)),
        "rpc": httpx.AsyncClient(timeout=httpx.Timeout(mcp_proxy_timeout_seconds(), connect=10.0)),
    }
    verify_cache: dict[str, tuple[float, dict[str, Any]]] = {}
    VERIFY_CACHE_TTL = 60.0
    write_lock = threading.Lock()
    login_throttle = LoginThrottle()
    if reconcile:
        runtime.reconcile({spec.slug for spec, _ in store.list()})

    def login_throttle_key(request: Request) -> str:
        # Only a private/loopback peer can be the reverse proxy: the published
        # port is bound to 127.0.0.1.  Trusting X-Real-IP from anyone else
        # would let a direct client pick its own throttle bucket.
        peer = request.client.host if request.client else "unknown"
        if is_trusted_proxy_address(peer):
            real_ip = request.headers.get("x-real-ip", "").strip()
            if real_ip:
                return real_ip
        return peer

    def check_login_throttle(request: Request) -> str:
        key = login_throttle_key(request)
        if not login_throttle.reserve(key):
            remaining = login_throttle.retry_after(key)
            raise HTTPException(
                status_code=429,
                detail="登录尝试过多，请稍后再试",
                headers={"Retry-After": str(max(1, int(remaining) + 1))},
            )
        return key

    def register_login_failure(username: str, key: str) -> None:
        # The attempt was already reserved when the request was admitted, so
        # only the audit line remains here.
        logger.warning("login failed: username=%r client=%s", username, key)

    def require_admin(request: Request) -> tuple[str, int, str]:
        claims = session_claims(request.cookies.get("mcp_panel_session"), active_session_secret)
        if claims is None or store.is_session_revoked(*claims):
            raise HTTPException(status_code=401, detail="请先登录")
        return claims

    @app.post("/api/auth/login", status_code=204)
    def login(payload: LoginRequest, request: Request, response: Response) -> None:
        throttle_key = check_login_throttle(request)
        if not active_authenticator.verify(payload.username.strip(), payload.password):
            register_login_failure(payload.username.strip(), throttle_key)
            raise HTTPException(status_code=401, detail="用户名或密码错误")
        # Failures alone consume the budget.  reserve() counted this attempt,
        # so undo it on success; otherwise a few normal logins would trip the
        # lockout.  record_success also lifts any prior failures and lockout.
        login_throttle.record_success(throttle_key)
        session_token, _, _ = create_session(payload.username.strip(), active_session_secret)
        response.set_cookie(
            "mcp_panel_session",
            session_token,
            max_age=SESSION_LIFETIME_SECONDS,
            httponly=True,
            secure=True,
            samesite="lax",
            path="/",
        )

    @app.post("/api/auth/logout", status_code=204)
    def logout(request: Request, response: Response) -> None:
        claims = require_admin(request)
        store.revoke_session(*claims)
        response.delete_cookie("mcp_panel_session", path="/", secure=True, samesite="lax")

    @app.get("/api/auth/session", status_code=204)
    def session(request: Request) -> None:
        require_admin(request)

    @app.get("/api/meta")
    def meta(request: Request) -> dict[str, str]:
        require_admin(request)
        return panel_metadata()

    @app.post("/api/servers", status_code=201)
    def create_server(payload: CreateServerRequest, request: Request) -> dict[str, Any]:
        require_admin(request)
        try:
            spec = build_spec(payload)
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error
        with write_lock:
            if store.exists(spec.slug):
                raise HTTPException(status_code=409, detail="该名称已存在")
            try:
                runtime.ensure_network()
                status = runtime.start(
                    spec,
                    build_launch(spec),
                    build_sse_launch(spec) if spec.enable_sse else None,
                )
                store.insert(spec, status)
            except sqlite3.IntegrityError as error:
                raise HTTPException(status_code=409, detail="该名称已存在") from error
            except Exception as error:
                logger.exception("failed to create MCP service slug=%s", spec.slug)
                raise HTTPException(status_code=502, detail=startup_failure_detail(error)) from error
            return public_server(spec, status)

    @app.patch("/api/servers/{slug}")
    def update_server(slug: str, payload: UpdateServerRequest, request: Request) -> dict[str, Any]:
        require_admin(request)
        if not SLUG_RE.fullmatch(slug):
            raise HTTPException(status_code=404, detail="服务不存在")
        existing = store.get(slug)
        if existing is None:
            raise HTTPException(status_code=404, detail="服务不存在")
        try:
            spec = build_updated_spec(payload, existing)
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error
        with write_lock:
            try:
                runtime.ensure_network()
                status = runtime.replace(
                    spec,
                    build_launch(spec),
                    build_sse_launch(spec) if spec.enable_sse else None,
                )
            except Exception as error:
                logger.exception("failed to replace MCP service slug=%s", slug)
                raise HTTPException(status_code=502, detail=replace_failure_detail(error)) from error
            if not store.update(spec, status):
                raise HTTPException(status_code=404, detail="服务不存在")
            verify_cache.pop(slug, None)
            return public_server(spec, status)

    @app.post("/api/servers/{slug}/rotate-key")
    def rotate_server_key(slug: str, request: Request) -> dict[str, Any]:
        require_admin(request)
        with write_lock:
            if not SLUG_RE.fullmatch(slug):
                raise HTTPException(status_code=404, detail="服务不存在")
            existing = store.get(slug)
            if existing is None:
                raise HTTPException(status_code=404, detail="服务不存在")
            rotated = ServerSpec(
                name=existing.name,
                slug=existing.slug,
                runtime=existing.runtime,
                arguments=existing.arguments,
                environment=existing.environment,
                stateful=existing.stateful,
                access_key=new_mcp_access_key(),
                enable_sse=existing.enable_sse,
            )
            status = runtime.status(slug, existing.enable_sse)
            store.update(rotated, status)
            verify_cache.pop(slug, None)
            return public_server(rotated, status)

    @app.get("/api/servers")
    def list_servers(request: Request) -> list[dict[str, Any]]:
        require_admin(request)
        return [public_server(spec, runtime.status(spec.slug, spec.enable_sse)) for spec, _ in store.list()]

    @app.post("/api/servers/{slug}/verify")
    def verify_server(slug: str, request: Request) -> dict[str, Any]:
        require_admin(request)
        if not SLUG_RE.fullmatch(slug) or not store.exists(slug):
            raise HTTPException(status_code=404, detail="服务不存在")
        spec = store.get(slug)
        if spec is None:
            raise HTTPException(status_code=404, detail="服务不存在")
        cached = verify_cache.get(slug)
        if cached and time.monotonic() - cached[0] < VERIFY_CACHE_TTL:
            return cached[1]
        try:
            result = runtime.verify(slug, spec.enable_sse)
            verify_cache[slug] = (time.monotonic(), result)
            return result
        except Exception as error:
            logger.exception("failed to verify MCP service slug=%s", slug)
            raise HTTPException(status_code=502, detail="MCP 握手失败，请检查包名、参数和环境变量") from error

    @app.delete("/api/servers/{slug}", status_code=204)
    def delete_server(slug: str, request: Request) -> None:
        require_admin(request)
        with write_lock:
            if not SLUG_RE.fullmatch(slug) or not store.get(slug):
                raise HTTPException(status_code=404, detail="服务不存在")
            runtime.remove(slug)
            store.delete(slug)
            verify_cache.pop(slug, None)

    async def forward_mcp(slug: str, transport: str, request: Request) -> StreamingResponse:
        forwarded_headers = forwarded_mcp_headers(slug, request.headers)
        client = app.state.mcp_clients["sse" if transport == "sse" else "rpc"]
        target = runtime.target(slug) if transport == "mcp" else runtime.sse_target(slug)
        try:
            upstream = await client.send(
                client.build_request(
                    request.method,
                    f"{target}/{transport}",
                    headers=forwarded_headers,
                    content=await request.body(),
                    params=request.query_params,
                ),
                stream=True,
            )
        except httpx.HTTPError as error:
            # Distinguish "the container is not there yet" from "it is there but
            # slow": both used to collapse into one opaque 502, which made the
            # most common failure (a container still booting, or restarting after
            # an OOM kill) impossible to tell apart from a slow tool call.
            logger.warning(
                "upstream request failed slug=%s transport=%s target=%s error=%s: %s",
                slug,
                transport,
                target,
                type(error).__name__,
                error,
            )
            status_code, detail = upstream_failure_response(error)
            raise HTTPException(status_code=status_code, detail=detail) from error

        response_headers = {
            name: value
            for name, value in upstream.headers.items()
            if name.lower() in {"content-type", "mcp-session-id", "cache-control"}
        }

        async def stream_upstream():
            try:
                async for chunk in upstream.aiter_raw():
                    yield chunk
            except httpx.HTTPError:
                # Response headers are already sent; a dropped SSE/stream body
                # is a normal end-of-stream condition, not an ASGI error.
                logger.warning("upstream stream ended early slug=%s transport=%s", slug, transport, exc_info=True)

        async def close_upstream() -> None:
            await upstream.aclose()

        return StreamingResponse(
            stream_upstream(),
            status_code=upstream.status_code,
            headers=response_headers,
            background=BackgroundTask(close_upstream),
        )

    async def proxy_transport(slug: str, transport: str, request: Request) -> StreamingResponse:
        spec = store.get(slug) if SLUG_RE.fullmatch(slug) else None
        # The administrative Basic-Auth path is the only keyless access route.
        # It must be explicitly marked by the trusted loopback reverse proxy;
        # being on loopback alone is not sufficient.
        admin_proxy = (
            request.client
            and request.client.host in {"127.0.0.1", "::1"}
            and request.headers.get("x-mcp-admin-proxy") == "true"
        )
        if spec is None or not (
            accepts_mcp_access_key(spec, request.headers.get("x-mcp-access-key")) or admin_proxy
        ):
            raise HTTPException(status_code=404, detail="服务不存在")
        # A service created without SSE has no SSE container to talk to; answer
        # like any other unknown route instead of proxying to a dead target.
        if transport in {"sse", "message"} and not spec.enable_sse:
            raise HTTPException(status_code=404, detail="服务不存在")
        return await forward_mcp(slug, transport, request)

    @app.api_route("/proxy/{slug}/mcp", methods=["GET", "POST", "DELETE"])
    async def proxy_mcp(slug: str, request: Request) -> StreamingResponse:
        return await proxy_transport(slug, "mcp", request)

    @app.get("/proxy/{slug}/sse")
    async def proxy_sse(slug: str, request: Request) -> StreamingResponse:
        return await proxy_transport(slug, "sse", request)

    @app.post("/proxy/{slug}/message")
    async def proxy_sse_message(slug: str, request: Request) -> StreamingResponse:
        return await proxy_transport(slug, "message", request)

    @app.get("/")
    def panel() -> FileResponse:
        return FileResponse(Path(__file__).parent / "static" / "index.html")

    return app


def create_production_app() -> FastAPI:
    from app.runtime import DockerRuntime

    database_path = Path(os.environ.get("MCP_PANEL_DB", "/data/mcp-panel.sqlite3"))
    return create_app(db_path=database_path, runtime=DockerRuntime(), reconcile=True)
