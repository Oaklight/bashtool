# bashtool server

[![Docker Image Version](https://img.shields.io/docker/v/oaklight/bashtool?label=Docker&logo=docker)](https://hub.docker.com/r/oaklight/bashtool)
[![GitHub](https://img.shields.io/badge/GitHub-Oaklight/bashtool-blue?logo=github)](https://github.com/Oaklight/bashtool)

Standalone Docker deployment for `bashtool-server`, exposing the tool over
OpenAPI, MCP streamable HTTP, and MCP SSE behind one Caddy gateway.

## Quick start

```sh
cp .env.sample .env             # set API_BEARER_TOKEN
# replace the bcrypt hash in Caddyfile for the admin routes
docker compose up -d
```

Gateway endpoints:

| Path | Backend |
|------|---------|
| `/` (OpenAPI docs at `/docs`) | `openapi:8000` |
| `/mcp` | `mcp-streamable-http:8000` |
| `/sse` | `mcp-sse:8000` |
| `/admin/openapi/`, `/admin/mcp-http/`, `/admin/mcp-sse/` | admin panels on `:8001`, gated by Caddy basic auth |

Generate an admin password hash:

```sh
docker run --rm caddy:2-alpine caddy hash-password --plaintext YOUR_PASSWORD
```

Copy the result into `Caddyfile` in place of `REPLACE_WITH_BCRYPT_HASH`.

Set `GATEWAY_PORT` to change the published port (default `8080`).

## Direct container run

```sh
docker run --rm -p 8000:8000 --env-file .env oaklight/bashtool:latest
docker run --rm -p 8000:8000 --env-file .env oaklight/bashtool:latest \
  bashtool-server --host=0.0.0.0 --port=8000 --transport=streamable-http
docker run --rm -p 8000:8000 --env-file .env oaklight/bashtool:latest \
  bashtool-server --host=0.0.0.0 --port=8000 --transport=sse
```

## Build from source

```sh
cd docker
docker build -f Dockerfile -t oaklight/bashtool:latest ..
```

## Security notes

- The container runs `bashtool-server` as the unprivileged `appuser`; the
  container boundary is the sandbox.
- The deny-list remains enabled by default. Do not set `BASHTOOL_UNSAFE=1` in
  shared deployments.
- Use `--no-shell`, `--no-unsafe-shell`, or `--allowed-command` on the service
  command to tighten call-time capability gates.
