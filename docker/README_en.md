# bashtool server

[![Docker Image Version](https://img.shields.io/docker/v/oaklight/bashtool?label=Docker&logo=docker)](https://hub.docker.com/r/oaklight/bashtool)
[![GitHub](https://img.shields.io/badge/GitHub-Oaklight/bashtool-blue?logo=github)](https://github.com/Oaklight/bashtool)

Standalone Docker deployment for `bashtool-server`, built on the
`oaklight/toolregistry-server` base image. One gateway process exposes
OpenAPI, MCP streamable HTTP, MCP SSE and the opt-in admin panel on port 8000.

## Quick start

```sh
cp .env.sample .env             # set API_BEARER_TOKEN
docker compose up -d
```

Endpoints:

| Path | Frontend |
|------|----------|
| `/openapi/docs` | OpenAPI documentation |
| `/openapi/openapi.json` | OpenAPI document |
| `/mcp` | MCP streamable HTTP |
| `/sse` | MCP SSE |
| `/admin` | Admin panel (opt-in, `--admin --admin-token-file`) |

Set `PORT` to change the published port (default `8000`) and `IMAGE_TAG` to
pin the image version (default `latest`).

## Direct container run

```sh
docker run --rm -p 8000:8000 --env-file .env oaklight/bashtool:latest
docker run --rm -p 8000:8000 --env-file .env oaklight/bashtool:latest \
  bashtool-server openapi --host=0.0.0.0 --port=8000
docker run --rm -p 8000:8000 --env-file .env oaklight/bashtool:latest \
  bashtool-server gateway --host=0.0.0.0 --port=8000 --admin \
  --admin-token-file=/config/admin-token
```

## Build from source

The Dockerfile copies `dist/` for local wheels, so create it first:

```sh
mkdir -p dist
docker build -f docker/Dockerfile -t oaklight/bashtool:latest .
```

Use `--build-arg SERVER_VERSION=0.13.0` to choose the base server image,
`PACKAGE_VERSION` to install a release from PyPI, or `LOCAL_WHEEL` to install
a wheel from `dist/`.

## Security notes

- The container runs `bashtool-server` as the unprivileged `appuser`; the
  container boundary is the sandbox.
- The deny-list remains enabled by default. Do not set `BASHTOOL_UNSAFE=1` in
  shared deployments.
- Use `--no-shell`, `--no-unsafe-shell`, or `--allowed-command` on the service
  command to tighten call-time capability gates.
