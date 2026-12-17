# bashtool 服务器

[![Docker Image Version](https://img.shields.io/docker/v/oaklight/bashtool?label=Docker&logo=docker)](https://hub.docker.com/r/oaklight/bashtool)
[![GitHub](https://img.shields.io/badge/GitHub-Oaklight/bashtool-blue?logo=github)](https://github.com/Oaklight/bashtool)

`bashtool-server` 的独立 Docker 部署，通过一个 Caddy 网关同时暴露 OpenAPI、
MCP streamable HTTP 和 MCP SSE。

## 快速开始

```sh
cp .env.sample .env             # 设置 API_BEARER_TOKEN
# 替换 Caddyfile 中的 bcrypt 哈希以保护管理路由
docker compose up -d
```

网关入口：

| 路径 | 后端 |
|------|------|
| `/`（OpenAPI 文档位于 `/docs`） | `openapi:8000` |
| `/mcp` | `mcp-streamable-http:8000` |
| `/sse` | `mcp-sse:8000` |
| `/admin/openapi/`、`/admin/mcp-http/`、`/admin/mcp-sse/` | `:8001` 管理面板，由 Caddy basic auth 保护 |

生成管理密码哈希：

```sh
docker run --rm caddy:2-alpine caddy hash-password --plaintext YOUR_PASSWORD
```

将结果填入 `Caddyfile` 中 `REPLACE_WITH_BCRYPT_HASH` 的位置。

可通过 `GATEWAY_PORT` 修改发布端口（默认 `8080`）。

## 直接运行容器

```sh
docker run --rm -p 8000:8000 --env-file .env oaklight/bashtool:latest
docker run --rm -p 8000:8000 --env-file .env oaklight/bashtool:latest \
  bashtool-server --host=0.0.0.0 --port=8000 --transport=streamable-http
docker run --rm -p 8000:8000 --env-file .env oaklight/bashtool:latest \
  bashtool-server --host=0.0.0.0 --port=8000 --transport=sse
```

## 从源码构建

```sh
cd docker
docker build -f Dockerfile -t oaklight/bashtool:latest ..
```

## 安全说明

- 容器以非特权用户 `appuser` 运行 `bashtool-server`；容器边界就是沙箱。
- denylist 默认启用。不要在共享部署中设置 `BASHTOOL_UNSAFE=1`。
- 可在服务启动命令中加 `--no-shell`、`--no-unsafe-shell` 或
  `--allowed-command`，进一步收紧调用时的能力限制。
