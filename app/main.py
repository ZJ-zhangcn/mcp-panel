from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import sqlite3
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Protocol

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask
import httpx

PUBLIC_ORIGIN = "https://mcp.942645.xyz"
NPX_IMAGE = "supercorp/supergateway:3.4.3"
UVX_IMAGE = "supercorp/supergateway:3.4.3-uvx"
SLUG_RE = re.compile(r"^[a-z][a-z0-9-]{0,47}$")


@dataclass(frozen=True)
class ServerSpec:
    name: str
    slug: str
    runtime: str
    arguments: list[str]
    environment: dict[str, str]
    stateful: bool = False


@dataclass(frozen=True)
class Launch:
    image: str
    command: list[str]
    environment: dict[str, str]


class Runtime(Protocol):
    def ensure_network(self) -> None: ...

    def start(self, spec: ServerSpec, launch: Launch) -> str: ...

    def remove(self, slug: str) -> None: ...

    def status(self, slug: str) -> str: ...

    def verify(self, slug: str) -> dict[str, Any]: ...

    def target(self, slug: str) -> str: ...


class CreateServerRequest(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    command: str
    args: list[str] = Field(min_length=1, max_length=64)
    env: dict[str, str] = Field(default_factory=dict)
    stateful: bool = False


def slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    if not slug:
        slug = f"mcp-{hashlib.sha256(name.encode('utf-8')).hexdigest()[:10]}"
    if not SLUG_RE.fullmatch(slug):
        raise ValueError("名称生成的访问标识不符合要求")
    return slug


def build_spec(payload: CreateServerRequest) -> ServerSpec:
    runtime = payload.command.strip()
    if runtime not in {"npx", "uvx"}:
        raise ValueError("仅支持 npx 或 uvx")
    arguments = [arg.strip() for arg in payload.args]
    if not all(arguments):
        raise ValueError("参数不能包含空值")
    if runtime == "npx":
        arguments = [arg for arg in arguments if arg != "-y"]
    if not arguments:
        raise ValueError("请提供 MCP 包名")
    if any("\x00" in arg for arg in arguments):
        raise ValueError("参数包含非法字符")
    if any(not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key) for key in payload.env):
        raise ValueError("环境变量名格式不正确")
    return ServerSpec(
        name=payload.name.strip(),
        slug=slugify(payload.name),
        runtime=runtime,
        arguments=arguments,
        environment=dict(payload.env),
        stateful=payload.stateful,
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
        command.extend(["--stateful", "--sessionTimeout", "120000"])
    return Launch(
        image=UVX_IMAGE if spec.runtime == "uvx" else NPX_IMAGE,
        command=command,
        environment=spec.environment,
    )


class Store:
    def __init__(self, database_path: Path):
        database_path.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(database_path, check_same_thread=False)
        self.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS servers (
                slug TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                runtime TEXT NOT NULL,
                arguments_json TEXT NOT NULL,
                environment_json TEXT NOT NULL,
                stateful INTEGER NOT NULL,
                status TEXT NOT NULL
            )
            """
        )
        self.connection.commit()

    def insert(self, spec: ServerSpec, status: str) -> None:
        self.connection.execute(
            "INSERT INTO servers VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                spec.slug,
                spec.name,
                spec.runtime,
                json.dumps(spec.arguments),
                json.dumps(spec.environment),
                int(spec.stateful),
                status,
            ),
        )
        self.connection.commit()

    def list(self) -> list[tuple[ServerSpec, str]]:
        rows = self.connection.execute(
            "SELECT slug, name, runtime, arguments_json, environment_json, stateful, status "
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
                ),
                row[6],
            )
            for row in rows
        ]

    def exists(self, slug: str) -> bool:
        return self.connection.execute("SELECT 1 FROM servers WHERE slug = ?", (slug,)).fetchone() is not None

    def delete(self, slug: str) -> bool:
        cursor = self.connection.execute("DELETE FROM servers WHERE slug = ?", (slug,))
        self.connection.commit()
        return cursor.rowcount == 1


def public_server(spec: ServerSpec, status: str) -> dict[str, Any]:
    return {
        "name": spec.name,
        "slug": spec.slug,
        "runtime": spec.runtime,
        "arguments": spec.arguments,
        "env_keys": sorted(spec.environment),
        "stateful": spec.stateful,
        "status": status,
        "endpoint": f"{PUBLIC_ORIGIN}/{spec.slug}/mcp",
    }


def create_app(*, db_path: Path, runtime: Runtime) -> FastAPI:
    store = Store(db_path)
    app = FastAPI(title="MCP Panel", docs_url=None, redoc_url=None)

    @app.post("/api/servers", status_code=201)
    def create_server(request: CreateServerRequest) -> dict[str, Any]:
        try:
            spec = build_spec(request)
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error
        try:
            runtime.ensure_network()
            status = runtime.start(spec, build_launch(spec))
            store.insert(spec, status)
        except sqlite3.IntegrityError as error:
            raise HTTPException(status_code=409, detail="该名称已存在") from error
        return public_server(spec, status)

    @app.get("/api/servers")
    def list_servers() -> list[dict[str, Any]]:
        return [public_server(spec, runtime.status(spec.slug)) for spec, _ in store.list()]

    @app.post("/api/servers/{slug}/verify")
    def verify_server(slug: str) -> dict[str, Any]:
        if not SLUG_RE.fullmatch(slug) or not store.exists(slug):
            raise HTTPException(status_code=404, detail="服务不存在")
        try:
            return runtime.verify(slug)
        except Exception as error:
            raise HTTPException(status_code=502, detail="MCP 握手失败，请检查包名、参数和环境变量") from error

    @app.delete("/api/servers/{slug}", status_code=204)
    def delete_server(slug: str) -> None:
        if not SLUG_RE.fullmatch(slug) or not store.delete(slug):
            raise HTTPException(status_code=404, detail="服务不存在")
        runtime.remove(slug)

    @app.api_route("/proxy/{slug}/mcp", methods=["GET", "POST", "DELETE"])
    async def proxy_mcp(slug: str, request: Request) -> StreamingResponse:
        if not SLUG_RE.fullmatch(slug) or not store.exists(slug):
            raise HTTPException(status_code=404, detail="服务不存在")
        forwarded_headers = {
            name: value
            for name, value in request.headers.items()
            if name.lower() in {"accept", "content-type", "mcp-session-id", "last-event-id"}
        }
        client = httpx.AsyncClient(timeout=httpx.Timeout(180.0, connect=10.0))
        try:
            upstream = await client.send(
                client.build_request(
                    request.method,
                    f"{runtime.target(slug)}/mcp",
                    headers=forwarded_headers,
                    content=await request.body(),
                    params=request.query_params,
                ),
                stream=True,
            )
        except httpx.HTTPError as error:
            await client.aclose()
            raise HTTPException(status_code=502, detail="托管 MCP 暂时不可用") from error

        response_headers = {
            name: value
            for name, value in upstream.headers.items()
            if name.lower() in {"content-type", "mcp-session-id", "cache-control"}
        }

        async def close_upstream() -> None:
            await upstream.aclose()
            await client.aclose()

        return StreamingResponse(
            upstream.aiter_raw(),
            status_code=upstream.status_code,
            headers=response_headers,
            background=BackgroundTask(close_upstream),
        )

    @app.get("/")
    def panel() -> FileResponse:
        return FileResponse(Path(__file__).parent / "static" / "index.html")

    return app


def create_production_app() -> FastAPI:
    from app.runtime import DockerRuntime

    database_path = Path(os.environ.get("MCP_PANEL_DB", "/data/mcp-panel.sqlite3"))
    return create_app(db_path=database_path, runtime=DockerRuntime())
