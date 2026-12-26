"""Bearer obligatorio en el transporte HTTP (patrón AgentPlatform 2d073e9).

Los tokens se generan en cada test: ninguno vive en el repo.
"""

from __future__ import annotations

import logging
import secrets

import pytest
from starlette.testclient import TestClient

from mcp_memory.server import build_app, build_http_app, is_loopback, load_auth_token
from mcp_memory.shared.config import Settings

INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-03-26",
        "capabilities": {},
        "clientInfo": {"name": "auth-test", "version": "0"},
    },
}
MCP_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


class _PingStore:
    """build_app solo cablea; /health únicamente consulta ping()."""

    def __init__(self, ok: bool = True) -> None:
        self._ok = ok

    async def ping(self) -> bool:
        return self._ok


def _token() -> str:
    return secrets.token_urlsafe(32)


def _settings(**overrides) -> Settings:
    base = {"db_path": ":memory:", "mcp_host": "127.0.0.1", "mcp_auth_token": ""}
    return Settings(**{**base, **overrides})


def _client(settings: Settings, store=None) -> TestClient:
    app = build_app(settings=settings, store=store or _PingStore())
    # `with` ejecuta el lifespan de la app (lo necesita la ruta MCP).
    return TestClient(build_http_app(app, settings))


# ── 401 sin token / con token incorrecto, 200 con el correcto ─────────────────────────────


def test_initialize_without_token_is_401():
    with _client(_settings(mcp_auth_token=_token())) as client:
        response = client.post("/mcp", json=INITIALIZE, headers=MCP_HEADERS)
    assert response.status_code == 401
    assert response.headers["content-type"].startswith("application/json")


def test_initialize_with_wrong_token_is_401():
    with _client(_settings(mcp_auth_token=_token())) as client:
        response = client.post(
            "/mcp", json=INITIALIZE, headers={**MCP_HEADERS, "Authorization": f"Bearer {_token()}"}
        )
    assert response.status_code == 401


def test_initialize_with_correct_token_is_200():
    token = _token()
    with _client(_settings(mcp_auth_token=token)) as client:
        response = client.post(
            "/mcp", json=INITIALIZE, headers={**MCP_HEADERS, "Authorization": f"Bearer {token}"}
        )
    assert response.status_code == 200


def test_scheme_is_case_insensitive():
    token = _token()
    with _client(_settings(mcp_auth_token=token)) as client:
        response = client.post(
            "/mcp", json=INITIALIZE, headers={**MCP_HEADERS, "Authorization": f"bearer {token}"}
        )
    assert response.status_code == 200


@pytest.mark.parametrize("scheme", ["Basic", "Token", ""])
def test_other_schemes_or_bare_token_are_401(scheme):
    token = _token()
    value = f"{scheme} {token}".strip()
    with _client(_settings(mcp_auth_token=token)) as client:
        response = client.post(
            "/mcp", json=INITIALIZE, headers={**MCP_HEADERS, "Authorization": value}
        )
    assert response.status_code == 401


@pytest.mark.parametrize("method", ["GET", "POST", "DELETE", "PUT"])
@pytest.mark.parametrize("path", ["/mcp", "/sse", "/sse/", "/messages/", "/nada", "/"])
def test_every_route_without_token_is_401(method, path):
    with _client(_settings(mcp_auth_token=_token())) as client:
        response = client.request(method, path)
    assert response.status_code == 401


def test_token_with_trailing_junk_is_401():
    token = _token()
    with _client(_settings(mcp_auth_token=token)) as client:
        response = client.post(
            "/mcp", json=INITIALIZE, headers={**MCP_HEADERS, "Authorization": f"Bearer {token}x"}
        )
    assert response.status_code == 401


# ── /health: abierto solo en GET, sin datos de memorias ──────────────────────────────────


def test_health_get_is_open_and_exposes_no_memory_data():
    with _client(_settings(mcp_auth_token=_token())) as client:
        response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "db": True}


def test_health_reports_503_when_db_is_down_without_token():
    with _client(_settings(mcp_auth_token=_token()), store=_PingStore(ok=False)) as client:
        response = client.get("/health")
    assert response.status_code == 503


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE", "HEAD"])
def test_health_other_methods_need_the_token(method):
    with _client(_settings(mcp_auth_token=_token())) as client:
        response = client.request(method, "/health")
    assert response.status_code == 401


def test_health_lookalike_paths_need_the_token():
    with _client(_settings(mcp_auth_token=_token())) as client:
        responses = [client.get(path) for path in ("/health/", "/health/x", "//health", "/Health")]
    assert [r.status_code for r in responses] == [401, 401, 401, 401]


# ── CORS: el preflight se resuelve antes de la autenticación ────────────────────────────


def test_cors_preflight_is_answered_before_auth():
    origin = "http://localhost:3000"
    settings = _settings(mcp_auth_token=_token(), mcp_cors_origins=origin)
    with _client(settings) as client:
        response = client.options(
            "/mcp",
            headers={
                "Origin": origin,
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "authorization,content-type",
            },
        )
    assert response.status_code == 200
    assert response.headers.get("access-control-allow-origin") == origin


# ── Sin token (solo loopback) ─────────────────────────────────────────────────────────────


def test_loopback_without_token_serves_without_auth_and_warns(caplog):
    with caplog.at_level(logging.WARNING, logger="mcp_memory"), _client(_settings()) as client:
        response = client.post("/mcp", json=INITIALIZE, headers=MCP_HEADERS)
    assert response.status_code == 200
    assert any(
        "MCP_AUTH_TOKEN" in r.message and "sin autenticación" in r.message for r in caplog.records
    )


# ── Fail-closed al arrancar ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "host", ["0.0.0.0", "::", "192.168.1.20", "100.64.0.9", "mi-host.local", ""]
)
def test_non_loopback_without_token_exits_1_without_printing_values(host, capsys):
    with pytest.raises(SystemExit) as exc:
        load_auth_token(_settings(mcp_host=host))
    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert "MCP_AUTH_TOKEN" in err
    assert host not in err or host == ""


@pytest.mark.parametrize("host", ["0.0.0.0", "127.0.0.1", "localhost"])
def test_short_token_exits_1_on_any_host_without_printing_it(host, capsys):
    short = secrets.token_hex(8)  # 16 caracteres < 32
    with pytest.raises(SystemExit) as exc:
        load_auth_token(_settings(mcp_host=host, mcp_auth_token=short))
    assert exc.value.code == 1
    captured = capsys.readouterr()
    assert short not in captured.err + captured.out


def test_whitespace_only_token_counts_as_missing():
    with pytest.raises(SystemExit):
        load_auth_token(_settings(mcp_host="0.0.0.0", mcp_auth_token="   "))


@pytest.mark.parametrize("host", ["0.0.0.0", "100.64.0.9", "127.0.0.1"])
def test_valid_token_is_returned_on_any_host(host):
    token = _token()
    assert load_auth_token(_settings(mcp_host=host, mcp_auth_token=f"  {token}\n")) == token


@pytest.mark.parametrize("host", ["127.0.0.1", "127.1.2.3", "::1", "[::1]", "localhost"])
def test_loopback_without_token_returns_none(host):
    assert load_auth_token(_settings(mcp_host=host)) is None


@pytest.mark.parametrize(
    ("host", "expected"),
    [
        ("127.0.0.1", True),
        ("::1", True),
        ("[::1]", True),
        ("localhost", True),
        ("0.0.0.0", False),
        ("::", False),
        ("10.0.0.5", False),
        ("example.com", False),
        ("", False),
    ],
)
def test_is_loopback(host, expected):
    assert is_loopback(host) is expected


# ── El token nunca se filtra ──────────────────────────────────────────────────────────────


def test_token_is_not_in_settings_repr():
    token = _token()
    settings = _settings(mcp_auth_token=token)
    assert token not in repr(settings)
    assert token not in str(settings)


def test_default_host_is_loopback_and_token_empty(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)  # sin .env
    monkeypatch.delenv("MCP_HOST", raising=False)
    monkeypatch.delenv("MCP_AUTH_TOKEN", raising=False)
    settings = Settings()
    assert settings.mcp_host == "127.0.0.1"
    assert settings.mcp_auth_token.get_secret_value() == ""


def test_token_is_read_from_env_and_dotenv(tmp_path, monkeypatch):
    token = _token()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MCP_AUTH_TOKEN", token)
    assert Settings().mcp_auth_token.get_secret_value() == token

    monkeypatch.delenv("MCP_AUTH_TOKEN")
    (tmp_path / ".env").write_text(f"MCP_AUTH_TOKEN={token}\n")
    assert Settings().mcp_auth_token.get_secret_value() == token
