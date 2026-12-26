# MCP HTTP: bearer obligatorio fuera de loopback (mcp-memory)

## Objetivo
El servidor HTTP de mcp-memory responde 401 a toda request sin bearer válido (salvo GET en la ruta de salud) y no arranca fuera de loopback sin MCP_AUTH_TOKEN.
Replica el patrón de AgentPlatform PR 98 (commit 2d073e9) y mineru-mcp PR 30; stdio y la lógica de las tools no cambian.

## Criterios de Aceptación
- [x] Con token configurado, el endpoint mcp, una ruta de tipo sse y una ruta inexistente responden 401 sin cabecera Authorization y con token incorrecto; con el correcto, initialize responde 200.
- [x] La ruta de salud (GET) queda abierta porque solo devuelve estado y un booleano de la base, sin datos de memorias; la usan el HEALTHCHECK del Dockerfile y el smoke de CI. Cualquier otro método sobre esa ruta exige bearer.
- [x] La comparación del token es de tiempo constante (hmac.compare_digest) y el esquema Bearer se acepta sin distinguir mayúsculas.
- [x] MCP_HOST no loopback (0.0.0.0, IP de LAN o tailnet, nombre no IP, vacío) sin token: el proceso termina con exit 1 y un mensaje que no imprime valores; tampoco se abre la base.
- [x] Token presente pero de menos de 32 caracteres: exit 1 en cualquier host.
- [x] Sin MCP_HOST y sin token: arranca en 127.0.0.1 con una advertencia en el log.
- [x] Loopback sin token: arranca con advertencia; el valor del token nunca aparece en logs, en el diagnóstico ni en el repr de la configuración.
- [x] El preflight CORS se resuelve antes de la autenticación y stdio no exige token.
- [x] README (es y en), SECURITY, INSTALL, CLIENTS, ARCHITECTURE, .env.example, Dockerfile y el smoke de CI documentan la variable, cómo generar el token y el header de cliente con la variable. Ninguna referencia vieja a sin auth o a 0.0.0.0 por defecto. Ningún token real en git.
- [x] Sin regresiones: suite existente en verde; pip-audit sin vulnerabilidades antes y después.

## Plan de Slices
1. Red: tests de auth (401 sin y con token malo, 200 con token bueno, ruta inexistente, salud abierta solo en GET), de arranque (fail-closed, token corto, sin MCP_HOST ni token, loopback sin token) y de no filtración del token. Green: campo mcp_auth_token en config, middleware ASGI con compare_digest, load_auth_token y validación temprana en main de server.py.
2. Documentación y empaquetado: README.md, README.en.md, SECURITY.md, docs/INSTALL.md, docs/CLIENTS.md, docs/ARCHITECTURE.md, .env.example, Dockerfile, ci.yml, CHANGELOG.md.
3. Prueba real con el proceso en puerto efímero: sin token 401, token malo 401, token bueno 200.

## Alcance de Archivos
- server/src/mcp_memory/server.py
- server/src/mcp_memory/shared/config.py
- server/src/mcp_memory/cli.py
- server/tests/unit/test_http_auth.py
- server/tests/unit/test_http_security.py
- server/tests/integration/test_http_auth_process.py
- server/tests/unit/test_cli.py
- server/scripts/smoke_e2e.py
- server/Dockerfile
- .github/workflows/ci.yml
- README.md
- README.en.md
- SECURITY.md
- docs/INSTALL.md
- docs/CLIENTS.md
- docs/ARCHITECTURE.md
- .env.example
- CHANGELOG.md
- odd/tasks/mcp-bearer-obligatorio.md

## Evidencia de Pruebas
```bash
cd server && uv run pytest -q
cd server && uv run ruff check src tests scripts
python3 ~/.hermes/skills/software-development/odd-protocol/scripts/odd_check.py gate --repo . --mode branch --base origin/main --kind fix --task odd/tasks/mcp-bearer-obligatorio.md
```
