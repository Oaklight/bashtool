"""Optional server exposure for bashtool — requires ``pip install bashtool[server]``.

This module is never imported by :mod:`bashtool` core or by
``toolregistry-hub``'s submodule shim; it is only loaded when the user
explicitly runs the standalone server entry point or imports
``bashtool.server``.  Core stays ``dependencies=[]``.

As a git submodule of toolregistry-hub, this file has no side effects on
Hub — Hub uses its own ``bash_tool.py`` wrapper for registration.
"""

from __future__ import annotations

import argparse
import sys
from typing import TypedDict

try:
    from toolregistry import ToolTag, tool_metadata
    from toolregistry_server import ServerIdentity
    from toolregistry_server.app import App

    HAS_SERVER = True
except ImportError:  # pragma: no cover - optional dep
    HAS_SERVER = False
    ToolTag = None  # type: ignore[assignment]
    tool_metadata = None  # type: ignore[assignment]
    ServerIdentity = None  # type: ignore[assignment]
    App = None  # type: ignore[assignment]

from bashtool import BashTool as _CoreBashTool

# Server's own declared identity — distinct from ``ToolRegistry Hub``.
# Used for OpenAPI title, MCP server name, and ``--help`` banner.
SERVER_NAME = "bashtool"
SERVER_DESCRIPTION = "Safe shell execution for LLM agents (standalone)"

# Re-export core for convenience
__all__ = ["BashToolServer", "create_registry", "create_app", "main", "IDENTITY", "SERVER_NAME"]


if HAS_SERVER:
    from bashtool import __version__

    IDENTITY = ServerIdentity(
        name=SERVER_NAME,
        version=__version__,
        description=SERVER_DESCRIPTION,
    )

    class BashResult(TypedDict, total=False):
        """Result of ``BashTool.execute``."""

        stdout: str
        stderr: str
        exit_code: int
        timed_out: bool

    class BashToolServer(_CoreBashTool):
        """Subclass with server-side tool metadata.

        Using a subclass avoids mutating :class:`bashtool.BashTool` globally,
        so ``toolregistry-hub``'s own ``bash_tool.py`` wrapper (which decorates
        the shared function object) remains valid when bashtool is vendored.
        """

        @tool_metadata(  # type: ignore[misc]
            defer=True,
            tags={ToolTag.DESTRUCTIVE, ToolTag.PRIVILEGED},
            read_only_hint=False,
            destructive_hint=True,
            idempotent_hint=False,
            open_world_hint=True,
            title="Execute Shell Command",
            extra={
                "output_schema": {
                    "type": "object",
                    "properties": {
                        "stdout": {"type": "string"},
                        "stderr": {"type": "string"},
                        "exit_code": {"type": "integer"},
                        "timed_out": {"type": "boolean"},
                    },
                    "additionalProperties": True,
                }
            },
        )
        def execute(  # type: ignore[override]
            self,
            command: str,
            timeout: int = 120,
            cwd: str | None = None,
        ) -> BashResult:
            return super()._execute_impl(command, timeout, cwd)

    def create_registry(*, unsafe: bool | None = None):
        """Create a :class:`ToolRegistry` with the bashtool exposed."""
        from toolregistry import ToolRegistry

        registry = ToolRegistry()
        # Pass ``unsafe`` through to the tool instance; ``None`` follows env.
        # Namespace ``bash`` keeps tool name ``bash-execute`` consistent with Hub.
        registry.register(BashToolServer(unsafe=unsafe), namespace="bash")
        return registry

    class BashToolApp(App):
        """Standalone server app for bashtool."""

        def __init__(self, *, unsafe: bool | None = None, **kwargs):
            super().__init__(identity=IDENTITY, **kwargs)
            self._unsafe = unsafe

        def prepare_registry(self, **kwargs):  # type: ignore[override]
            # ``unsafe`` can come from CLI or from kwargs
            unsafe = kwargs.pop("unsafe", self._unsafe)
            return create_registry(unsafe=unsafe)

    def main(argv: list[str] | None = None) -> None:
        """CLI entry point for ``bashtool-server``."""
        parser = argparse.ArgumentParser(prog="bashtool-server", description=IDENTITY.description)
        parser.add_argument(
            "--host", default="127.0.0.1", help="Host to bind (default: 127.0.0.1)"
        )
        parser.add_argument("--port", type=int, default=8000, help="Port to bind (default: 8000)")
        parser.add_argument(
            "--unsafe", action="store_true", help="Disable deny-list (same as BASHTOOL_UNSAFE=1)"
        )
        parser.add_argument(
            "--transport",
            choices=["openapi", "mcp", "sse", "streamable-http"],
            default="openapi",
            help="Transport to serve (default: openapi)",
        )
        args = parser.parse_args(argv)

        # ``unsafe`` CLI flag takes precedence
        unsafe: bool | None = True if args.unsafe else None

        app = BashToolApp(unsafe=unsafe)
        # Map transport to adapter — thin wrapper over App.serve
        # toolregistry-server's App.serve handles openapi/mcp via adapter_cls
        if args.transport == "openapi":
            from toolregistry_server.adapters import OpenAPIAdapter

            app.serve(OpenAPIAdapter, host=args.host, port=args.port)
        elif args.transport in ("mcp", "sse"):
            try:
                from toolregistry_server.adapters import MCPAdapter
            except ImportError:
                print("MCP transport requires 'pip install bashtool[server_mcp]'", file=sys.stderr)
                sys.exit(1)
            app.serve(MCPAdapter, host=args.host, port=args.port, transport="sse")
        elif args.transport == "streamable-http":
            try:
                from toolregistry_server.adapters import MCPAdapter
            except ImportError:
                print("MCP transport requires 'pip install bashtool[server_mcp]'", file=sys.stderr)
                sys.exit(1)
            app.serve(MCPAdapter, host=args.host, port=args.port, transport="streamable-http")
        else:
            parser.error(f"unknown transport: {args.transport}")

else:  # pragma: no cover - no server deps

    def create_registry(*args, **kwargs):  # type: ignore[no-redef]
        raise ImportError(
            "Server layer requires 'pip install bashtool[server]' (needs toolregistry-server)"
        )

    def create_app(*args, **kwargs):  # type: ignore[no-redef]
        raise ImportError("Server layer requires 'pip install bashtool[server]'")

    def main(*args, **kwargs):  # type: ignore[no-redef]
        print("Server layer requires 'pip install bashtool[server]'", file=sys.stderr)
        sys.exit(1)

    IDENTITY = None  # type: ignore[assignment]

    class BashToolServer(_CoreBashTool):  # type: ignore[no-redef]
        pass
