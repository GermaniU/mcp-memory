"""Arranque real del proceso (`python -m mcp_memory`): fail-closed y auth sobre un puerto efímero.

Los tokens se generan en cada test y se pasan solo por entorno del subproceso.
"""

from __future__ import annotations

import json
import os
import secrets
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

SRC = str(Path(__file__).resolve().parents[2] / "src")
INITIALIZE = json.dumps(
    {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "proc-test", "version": "0"},
        },
    }
).encode()


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _env(tmp_path: Path, **extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("MCP_")}
    env.update(PYTHONPATH=SRC, DB_PATH=str(tmp_path / "memory.db"), **extra)
    return env


def _spawn(tmp_path: Path, **extra: str) -> subprocess.Popen:
    # cwd = tmp_path: ningún .env del repo contamina la configuración.
    return subprocess.Popen(
        [sys.executable, "-m", "mcp_memory"],
        cwd=tmp_path,
        env=_env(tmp_path, **extra),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def _post_initialize(port: int, token: str | None) -> int:
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/mcp", data=INITIALIZE, headers=headers, method="POST"
    )
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status
    except urllib.error.HTTPError as exc:
        return exc.code


def _wait_ready(port: int, proc: subprocess.Popen) -> None:
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise AssertionError(f"el server salió con {proc.returncode}: {proc.stderr.read()}")
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=1):
                return
        except OSError:
            time.sleep(0.2)
    raise AssertionError("el server no quedó listo")


def _stop(proc: subprocess.Popen) -> str:
    proc.terminate()
    try:
        _, err = proc.communicate(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        _, err = proc.communicate()
    return err


@pytest.mark.parametrize("host", ["0.0.0.0", "100.64.0.9"])
def test_non_loopback_without_token_refuses_to_start(tmp_path, host):
    proc = _spawn(tmp_path, MCP_HOST=host, MCP_PORT=str(_free_port()))
    _, err = proc.communicate(timeout=30)
    assert proc.returncode == 1
    assert "MCP_AUTH_TOKEN" in err
    assert not (tmp_path / "memory.db").exists()  # falla antes de abrir la base


def test_short_token_refuses_to_start_without_printing_it(tmp_path):
    short = secrets.token_hex(8)
    proc = _spawn(tmp_path, MCP_AUTH_TOKEN=short, MCP_PORT=str(_free_port()))
    out, err = proc.communicate(timeout=30)
    assert proc.returncode == 1
    assert short not in out + err


def test_no_host_and_no_token_starts_on_loopback_with_warning(tmp_path):
    port = _free_port()
    proc = _spawn(tmp_path, MCP_PORT=str(port))  # sin MCP_HOST ni MCP_AUTH_TOKEN
    try:
        _wait_ready(port, proc)
        assert _post_initialize(port, None) == 200
    finally:
        err = _stop(proc)
    assert "MCP_AUTH_TOKEN" in err
    assert "sin autenticación" in err


def test_real_process_401_without_token_401_wrong_200_correct(tmp_path):
    token = secrets.token_urlsafe(32)
    port = _free_port()
    proc = _spawn(tmp_path, MCP_HOST="127.0.0.1", MCP_PORT=str(port), MCP_AUTH_TOKEN=token)
    try:
        _wait_ready(port, proc)
        assert _post_initialize(port, None) == 401
        assert _post_initialize(port, secrets.token_urlsafe(32)) == 401
        assert _post_initialize(port, token) == 200
    finally:
        err = _stop(proc)
    assert token not in err


def test_token_from_dotenv_in_working_directory_is_enforced(tmp_path):
    """El service de systemd corre con WorkingDirectory=server, que tiene su `.env`."""
    token = secrets.token_urlsafe(32)
    port = _free_port()
    (tmp_path / ".env").write_text(f"MCP_AUTH_TOKEN={token}\n")
    proc = _spawn(tmp_path, MCP_PORT=str(port))
    try:
        _wait_ready(port, proc)
        assert _post_initialize(port, None) == 401
        assert _post_initialize(port, token) == 200
    finally:
        _stop(proc)
