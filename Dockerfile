# syntax=docker/dockerfile:1
FROM python:3.11-slim

WORKDIR /app

COPY pyproject.toml README.md ./
COPY src/ src/

RUN pip install --no-cache-dir ".[server]"

EXPOSE 8000

CMD ["bashtool-server", "--host", "0.0.0.0", "--port", "8000", "--transport", "openapi"]
