from __future__ import annotations

import hmac
import ipaddress
import logging
import sys
from typing import Any

import anyio
from fastmcp import FastMCP
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from mcp_memory.shared.config import Settings, get_settings
from mcp_memory.shared.store import SqliteFtsStore
from mcp_memory.shared.types import Memory, MemoryStore
from mcp_memory.tools.delete.handler import DeleteInput, DeleteResult, delete
from mcp_memory.tools.export.handler import ExportInput, ExportResult, export_memories
from mcp_memory.tools.import_.handler import ImportInput, ImportResult, import_memories
from mcp_memory.tools.list_.handler import ListInput, list_memories
from mcp_memory.tools.recent.handler import RecentInput, recent
from mcp_memory.tools.save.handler import SaveInput, save
from mcp_memory.tools.search.handler import SearchInput, search
from mcp_memory.tools.stats.handler import StatsInput, stats
from mcp_memory.tools.update.handler import UpdateInput, update

logger = logging.getLogger("mcp_memory")

MIN_AUTH_TOKEN_LEN = 32
# Única ruta sin bearer: devuelve solo {"status", "db": bool}, nunca datos de memorias.
# La consultan el HEALTHCHECK del Dockerfile y el smoke de CI, que no llevan el token.
_OPEN_HEALTH_PATH = "/health"

# Guía que el cliente MCP le pasa al agente al conectarse: cuándo guardar y cómo
# buscar. Sin esto el agente solo ve descripciones de una línea por tool.
_INSTRUCTIONS = (
    "Persistent local memory for this user, shared across conversations and clients. "
    "Search before answering questions about the user, their projects or past decisions "
    "(memory_search is lexical BM25: use concrete keywords that would appear in the text, "
    "not paraphrases). Save durable facts, preferences and decisions with memory_save; "
    "prefer memory_update over saving a near-duplicate. Use namespaces to separate "
    "projects or contexts."
)

# Hints MCP (spec 2025-03-26+): permiten a los clientes auto-aprobar lecturas y
# pedir confirmación antes de operaciones destructivas. openWorldHint=False porque
# todo ocurre contra el archivo SQLite local.
_READ_ONLY = {"readOnlyHint": True, "openWorldHint": False}
_WRITE = {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False}
_DESTRUCTIVE = {"readOnlyHint": False, "destructiveHint": True, "openWorldHint": False}


def build_app(
    *,
    settings: Settings,
    store: MemoryStore,
) -> FastMCP:
    """Compose the FastMCP app. Pure wiring — no business logic here.

    Tool inputs are flat (one parameter per field) so the MCP schema clients see
    is not nested under an ``inp`` object. The handler-level Input models are
    rebuilt internally and remain the unit-tested contract.
    """
    mcp = FastMCP("mcp-memory", instructions=_INSTRUCTIONS)

    @mcp.tool(
        name="memory_save",
        description="Persist a new memory. Returns the saved entry.",
        annotations=_WRITE,
    )
    async def _save(
        content: str,
        namespace: str | None = None,
        tags: list[str] | None = None,
        metadata: dict | None = None,
    ) -> Memory:
        inp = SaveInput(
            content=content, namespace=namespace, tags=tags or [], metadata=metadata or {}
        )
        return await save(inp, store=store, default_namespace=settings.default_namespace)

    @mcp.tool(
        name="memory_search",
        description="Lexical (BM25/FTS5) search across stored memories.",
        annotations=_READ_ONLY,
    )
    async def _search(
        query: str,
        namespace: str | None = None,
        limit: int = 20,
    ) -> list[Memory]:
        inp = SearchInput(query=query, namespace=namespace, limit=limit)
        return await search(inp, store=store)

    @mcp.tool(
        name="memory_delete",
        description="Delete a memory by id.",
        annotations={**_DESTRUCTIVE, "idempotentHint": True},
    )
    async def _delete(id: str) -> DeleteResult:
        return await delete(DeleteInput(id=id), store=store)

    @mcp.tool(
        name="memory_list",
        description="List memories with pagination.",
        annotations=_READ_ONLY,
    )
    async def _list(
        namespace: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[Memory]:
        inp = ListInput(namespace=namespace, limit=limit, offset=offset)
        return await list_memories(inp, store=store)

    @mcp.tool(
        name="memory_update",
        description="Update content/tags/metadata of an existing memory.",
        annotations=_DESTRUCTIVE,
    )
    async def _update(
        id: str,
        content: str | None = None,
        tags: list[str] | None = None,
        metadata: dict | None = None,
    ) -> Memory | None:
        inp = UpdateInput(id=id, content=content, tags=tags, metadata=metadata)
        return await update(inp, store=store)

    @mcp.tool(
        name="memory_recent",
        description="Most recently updated memories.",
        annotations=_READ_ONLY,
    )
    async def _recent(namespace: str | None = None, limit: int = 10) -> list[Memory]:
        inp = RecentInput(namespace=namespace, limit=limit)
        return await recent(inp, store=store)

    @mcp.tool(
        name="memory_stats",
        description="Counts and namespace summary.",
        annotations=_READ_ONLY,
    )
    async def _stats(namespace: str | None = None) -> dict[str, Any]:
        return await stats(StatsInput(namespace=namespace), store=store)

    @mcp.tool(
        name="memory_export",
        description="Export memories (all, or one namespace) as a JSONL string.",
        annotations=_READ_ONLY,
    )
    async def _export(namespace: str | None = None) -> ExportResult:
        inp = ExportInput(namespace=namespace)
        return await export_memories(inp, store=store)

    @mcp.tool(
        name="memory_import",
        description="Import memories from JSONL (skips ids that already exist).",
        annotations={**_WRITE, "idempotentHint": True},
    )
    async def _import(jsonl: str, namespace_override: str | None = None) -> ImportResult:
        inp = ImportInput(jsonl=jsonl, namespace_override=namespace_override)
        return await import_memories(inp, store=store)

    @mcp.custom_route("/health", methods=["GET"])
    async def _health(request: Request) -> JSONResponse:
        db_ok = await store.ping()
        return JSONResponse(
            {"status": "ok", "db": db_ok},
            status_code=200 if db_ok else 503,
        )

    return mcp


def is_loopback(host: str) -> bool:
    """True solo para localhost o una IP de loopback; un nombre desconocido no lo es."""
    host = host.strip().strip("[]")
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _abort(message: str) -> None:
    print(message, file=sys.stderr)
    raise SystemExit(1)


def load_auth_token(settings: Settings) -> str | None:
    """Devuelve el bearer configurado o None (solo loopback). Nunca imprime su valor.

    Fail-closed: fuera de loopback sin token, o con un token corto, el proceso sale con 1.
    """
    token = settings.mcp_auth_token.get_secret_value().strip()
    if not token:
        if not is_loopback(settings.mcp_host):
            _abort(
                "MCP_AUTH_TOKEN no está definido y MCP_HOST no es loopback: el server HTTP "
                "no arranca sin autenticación. Define MCP_AUTH_TOKEN o usa MCP_HOST=127.0.0.1."
            )
        return None
    if len(token) < MIN_AUTH_TOKEN_LEN:
        _abort(f"MCP_AUTH_TOKEN debe tener al menos {MIN_AUTH_TOKEN_LEN} caracteres.")
    return token


class BearerAuthMiddleware:
    """ASGI puro: exige `Authorization: Bearer <token>` en toda ruta HTTP.

    No usa BaseHTTPMiddleware para no interferir con las respuestas SSE de MCP. Solo
    `GET /health` queda abierto (ver `_OPEN_HEALTH_PATH`); `/mcp`, rutas inexistentes y
    cualquier otro método reciben 401.
    """

    def __init__(self, app: ASGIApp, token: str) -> None:
        self.app = app
        self._token = token.encode("utf-8")

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan" or (
            scope["type"] == "http" and (self._is_open_health(scope) or self._authorized(scope))
        ):
            await self.app(scope, receive, send)
            return
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        response = JSONResponse(
            {"error": "unauthorized"}, status_code=401, headers={"WWW-Authenticate": "Bearer"}
        )
        await response(scope, receive, send)

    @staticmethod
    def _is_open_health(scope: Scope) -> bool:
        return scope["method"] == "GET" and scope["path"] == _OPEN_HEALTH_PATH

    def _authorized(self, scope: Scope) -> bool:
        raw = dict(scope["headers"]).get(b"authorization", b"")
        scheme, _, value = raw.decode("latin-1").partition(" ")
        return scheme.lower() == "bearer" and hmac.compare_digest(
            value.encode("utf-8"), self._token
        )


def build_http_app(app: FastMCP, settings: Settings) -> Any:
    """Starlette app del transporte HTTP: bearer obligatorio y CORS solo si se configuró.

    Sin `MCP_CORS_ORIGINS` no se añade CORS: el navegador bloquea que una página
    web lea las respuestas del servidor local (protección contra que un sitio
    cualquiera exporte o borre memorias vía `fetch` a localhost).
    El bearer se añade antes que CORS: CORS queda por fuera y resuelve el preflight
    (que no lleva Authorization) antes de que la auth lo rechace.
    """
    token = load_auth_token(settings)
    http_app = app.http_app()
    if token:
        http_app.add_middleware(BearerAuthMiddleware, token=token)
    else:
        logger.warning(
            "MCP_AUTH_TOKEN no está definido: el server HTTP corre sin autenticación "
            "(solo se permite en loopback)."
        )
    origins = settings.cors_origin_list()
    if origins:
        from starlette.middleware.cors import CORSMiddleware

        http_app.add_middleware(
            CORSMiddleware,
            allow_origins=origins,
            allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
            allow_headers=["*"],
            expose_headers=["mcp-session-id"],
        )
    return http_app


async def _serve(settings: Settings) -> None:
    store = SqliteFtsStore(db_path=settings.db_path)
    await store.ensure_schema()
    try:
        app = build_app(settings=settings, store=store)
        if settings.mcp_transport == "stdio":
            # stdout es el canal JSON-RPC: cualquier print lo corrompe. Los logs
            # van a stderr (default de logging) y el banner se desactiva.
            await app.run_async(transport="stdio", show_banner=False)
            return
        http_app = build_http_app(app, settings)
        app.http_app = lambda *args, **kwargs: http_app
        await app.run_async(transport="http", host=settings.mcp_host, port=settings.mcp_port)
    finally:
        await store.aclose()


def main(transport: str | None = None) -> None:
    """Arranca el server. ``transport`` (CLI) tiene prioridad sobre MCP_TRANSPORT."""
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    settings = get_settings()
    if transport is not None:
        settings.mcp_transport = transport
    if settings.mcp_transport == "http":
        load_auth_token(settings)  # fail-closed antes de abrir la base o el puerto
    anyio.run(_serve, settings)


if __name__ == "__main__":
    main()
