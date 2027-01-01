# bashtool 服务器

[![Docker Image Version](https://img.shields.io/docker/v/oaklight/bashtool?label=Docker&logo=docker)](https://hub.docker.com/r/oaklight/bashtool)
[![GitHub](https://img.shields.io/badge/GitHub-Oaklight/bashtool-blue?logo=github)](https://github.com/Oaklight/bashtool)

`bashtool-server` 的独立 Docker 部署，建立在 `oaklight/toolregistry-server`
基镜像之上。单个网关进程在端口 8000 上同时提供 OpenAPI、MCP streamable HTTP、
MCP SSE 以及可选的管理面板。

## 快速开始

```sh
cp .env.sample .env             # 设置 API_BEARER_TOKEN
docker compose up -d
```

入口：

| 路径 | 前端 |
|------|------|
| `/openapi/docs` | OpenAPI 文档 |
| `/openapi/openapi.json` | OpenAPI 文档 JSON |
| `/mcp` | MCP streamable HTTP |
| `/sse` | MCP SSE |
| `/admin` | 管理面板（需 `--admin --admin-token-file` 启用） |

可通过 `PORT` 修改发布端口（默认 `8000`），通过 `IMAGE_TAG` 固定镜像版本
（默认 `latest`）。

## 直接运行容器

```sh
docker run --rm -p 8000:8000 --env-file .env oaklight/bashtool:latest
docker run --rm -p 8000:8000 --env-file .env oaklight/bashtool:latest \
  bashtool-server openapi --host=0.0.0.0 --port=8000
docker run --rm -p 8000:8000 --env-file .env oaklight/bashtool:latest \
  bashtool-server gateway --host=0.0.0.0 --port=8000 --admin \
  --admin-token-file=/config/admin-token
```

## 从源码构建

Dockerfile 会从 `dist/` 复制本地 wheel，请先创建该目录：

```sh
mkdir -p dist
docker build -f docker/Dockerfile -t oaklight/bashtool:latest .
```

可用 `--build-arg SERVER_VERSION=0.13.0` 选择基镜像版本，用 `PACKAGE_VERSION`
从 PyPI 安装指定版本，或用 `LOCAL_WHEEL` 安装 `dist/` 中的 wheel。

## 安全说明

- 容器以非特权用户 `appuser` 运行 `bashtool-server`；容器边界就是沙箱。
- denylist 默认启用。不要在共享部署中设置 `BASHTOOL_UNSAFE=1`。
- 可在服务启动命令中加 `--no-shell`、`--no-unsafe-shell` 或
  `--allowed-command`，进一步收紧调用时的能力限制。
