# syntax=docker/dockerfile:1
FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

WORKDIR /app

# Run the tool as an unprivileged user; the container boundary is the sandbox.
ARG UID=10001
RUN adduser \
    --disabled-password \
    --gecos "" \
    --uid "${UID}" \
    appuser

COPY pyproject.toml README.md ./
COPY src/ src/

# server_all installs the OpenAPI, gateway and MCP transports.
RUN pip install --no-cache-dir ".[server_all]" && \
    chown -R appuser:appuser /app

USER appuser

EXPOSE 8000
EXPOSE 8001

CMD ["bashtool-server", "--host", "0.0.0.0", "--port", "8000", "--transport", "openapi"]
