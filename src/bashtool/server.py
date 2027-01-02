"""Optional server exposure for bashtool — requires ``pip install bashtool[server]``.

This module is never imported by :mod:`bashtool` core or by
``toolregistry-hub``'s submodule shim; it is only loaded when the user
explicitly runs the standalone server entry point or imports
``bashtool.server``.  Core stays ``dependencies=[]``.

As a git submodule of toolregistry-hub, this file has no side effects on
Hub — Hub uses its own ``bash_tool.py`` wrapper for registration.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import TypedDict

try:
    from toolregistry import ToolTag, tool_metadata
    from toolregistry_server import ServerIdentity
    from toolregistry_server.app import App
    from toolregistry_server.cli import CLI

    HAS_SERVER = True
except ImportError:  # pragma: no cover - optional dep
    HAS_SERVER = False
    ToolTag = None  # type: ignore[assignment]
    tool_metadata = None  # type: ignore[assignment]
    ServerIdentity = None  # type: ignore[assignment]
    App = None  # type: ignore[assignment]
    CLI = None  # type: ignore[assignment]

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
        """Result of ``execute`` / ``execute_command``.

        ``timed_out`` is ``False`` on a returned result; a timeout raises
        ``CommandTimeoutError`` instead.  With ``background=True`` the result
        is a job handle with ``job_id`` and ``running``.
        """

        stdout: str
        stderr: str
        exit_code: int
        timed_out: bool
        job_id: str
        running: bool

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
            locality="local",
            search_hint=(
                "shell bash terminal command line pipeline script python heredoc "
                "process execute background job"
            ),
            title="Execute Shell Command",
            extra={
                "output_schema": {
                    "type": "object",
                    "properties": {
                        "stdout": {"type": "string"},
                        "stderr": {"type": "string"},
                        "exit_code": {"type": "integer"},
                        "timed_out": {"type": "boolean"},
                        "job_id": {"type": "string"},
                        "running": {"type": "boolean"},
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
            background: bool = False,
            _ctx=None,
        ) -> BashResult:
            """Run a shell command line and return its captured output.

            Use this for shell syntax: pipes, redirects, environment
            expansion, ``&&`` chains, heredocs, and Python or other
            interpreter scripts.  For a single program with literal
            arguments, prefer ``execute_command``.

            The command runs under ``/bin/sh`` with stdin closed
            (non-interactive).  stdout and stderr are captured separately
            and capped at 64 KiB per stream; a truncation marker is
            appended when clipped.  ``timeout`` is a positive wall-clock
            limit in seconds; on expiry the whole process group is killed
            and ``CommandTimeoutError`` is raised with partial output.
            ``cwd`` must be an existing directory.

            With ``background=True`` the command starts asynchronously and
            the call returns a job handle immediately; poll incremental
            output or cancel it with ``job(job_id, ...)``.  The timeout is
            enforced asynchronously and reported by ``job``.

            A deny-list blocks known-destructive commands before execution.
            It is a safety net, not a sandbox: filesystem, network, and
            process access are otherwise unrestricted.

            Args:
                command: Shell command string.
                timeout: Positive wall-clock limit in seconds.
                cwd: Existing working directory, or ``None``.
                background: Run asynchronously and return a job handle.

            Returns:
                ``{"stdout": str, "stderr": str, "exit_code": int,
                "timed_out": False}``, or ``{"job_id": str, "running": True}``
                when ``background=True``.

            Raises:
                ValueError: Dangerous command or invalid ``timeout``.
                FileNotFoundError: ``cwd`` does not exist or is not a
                    directory.
                CommandTimeoutError: A foreground command exceeded ``timeout``.
                CommandNotAllowedError: Shell or unsafe mode is disabled
                    for this instance.
                RuntimeError: The background job limit was reached.
            """
            return super()._execute_impl(command, timeout, cwd, background, _ctx)

        @tool_metadata(  # type: ignore[misc]
            defer=True,
            tags={ToolTag.DESTRUCTIVE, ToolTag.PRIVILEGED},
            read_only_hint=False,
            destructive_hint=True,
            idempotent_hint=False,
            open_world_hint=True,
            locality="local",
            search_hint=(
                "argv subprocess structured command allowlist no shell "
                "literal arguments executable background job"
            ),
            title="Execute Structured Command",
            extra={
                "output_schema": {
                    "type": "object",
                    "properties": {
                        "stdout": {"type": "string"},
                        "stderr": {"type": "string"},
                        "exit_code": {"type": "integer"},
                        "timed_out": {"type": "boolean"},
                        "job_id": {"type": "string"},
                        "running": {"type": "boolean"},
                    },
                    "additionalProperties": True,
                }
            },
        )
        def execute_command(  # type: ignore[override]
            self,
            argv: list[str],
            timeout: int = 120,
            cwd: str | None = None,
            background: bool = False,
            _ctx=None,
        ) -> BashResult:
            """Run one allowlisted executable with an argv list, no shell.

            Use this when arguments must stay literal: ``;``, ``|``, ``>``,
            ``$(...)``, quotes and globs are passed through unchanged.
            The executable basename must be in the configured allowlist.

            No shell is invoked, but this is not a sandbox: allowlisted
            tools such as ``env``, ``find``, and ``git`` (plus ``xargs`` if
            added to the allowlist) can start other programs.  The deny-list
            still checks the joined command.
            Use ``execute`` for shell syntax or interpreter scripts unless
            the interpreter is explicitly allowlisted.

            stdin is closed (non-interactive).  stdout and stderr are
            capped at 64 KiB per stream.  ``timeout`` is a positive
            wall-clock limit in seconds and kills the whole process group
            on expiry.  ``cwd`` must be an existing directory.

            With ``background=True`` the command starts asynchronously and
            the call returns a job handle immediately; poll incremental
            output or cancel it with ``job(job_id, ...)``.

            Args:
                argv: Non-empty list of string arguments; ``argv[0]`` is
                    the executable.
                timeout: Positive wall-clock limit in seconds.
                cwd: Existing working directory, or ``None``.
                background: Run asynchronously and return a job handle.

            Returns:
                ``{"stdout": str, "stderr": str, "exit_code": int,
                "timed_out": False}``, or ``{"job_id": str, "running": True}``
                when ``background=True``.

            Raises:
                CommandNotAllowedError: The executable is not allowlisted.
                TypeError: ``argv`` is a string/mapping or contains
                    non-string items.
                ValueError: ``argv`` is empty, the command is denied, or
                    ``timeout`` is not positive.
                FileNotFoundError: ``cwd`` does not exist or is not a
                    directory.
                CommandTimeoutError: A foreground command exceeded ``timeout``.
                RuntimeError: The background job limit was reached.
            """
            return super()._execute_command_impl(argv, timeout, cwd, background, _ctx)

        @tool_metadata(  # type: ignore[misc]
            defer=True,
            tags={ToolTag.DESTRUCTIVE, ToolTag.PRIVILEGED},
            read_only_hint=False,
            destructive_hint=True,
            idempotent_hint=False,
            open_world_hint=False,
            locality="local",
            search_hint=(
                "background job poll cancel cursor stdout stderr wait exit code process handle"
            ),
            title="Background Job",
            extra={
                "output_schema": {
                    "type": "object",
                    "properties": {
                        "job_id": {"type": "string"},
                        "stdout": {"type": "string"},
                        "stderr": {"type": "string"},
                        "cursor": {"type": "string"},
                        "running": {"type": "boolean"},
                        "exit_code": {"type": "integer"},
                        "timed_out": {"type": "boolean"},
                        "cancelled": {"type": "boolean"},
                        "lost_bytes": {"type": "integer"},
                    },
                    "additionalProperties": True,
                }
            },
        )
        def job(  # type: ignore[override]
            self,
            job_id: str,
            action: str = "poll",
            cursor: str | None = None,
            wait: float = 0,
        ) -> dict:
            """Poll incremental output or cancel a background job.

            Controls a job started with ``background=True``.  ``action="poll"``
            returns new ``stdout`` and ``stderr`` since ``cursor`` (pass the
            cursor from the previous poll; omit it on the first poll).  Each
            poll returns at most 64 KiB per stream, so after ``running``
            becomes ``False`` keep polling with the last cursor until both
            streams are empty to drain buffered output.  ``lost_bytes``
            reports output dropped from the bounded 1 MiB per-stream buffer.
            ``wait`` blocks up to 30 seconds for new output or completion.

            ``action="cancel"`` kills the whole process group and returns the
            final snapshot.  Finished results include ``exit_code`` (``-1``
            for timeout/cancel) plus ``timed_out`` or ``cancelled``.

            Args:
                job_id: Handle returned by ``background=True``.
                action: ``"poll"`` (default) or ``"cancel"``.
                cursor: Cursor returned by the previous poll; omit on the first.
                wait: Seconds to wait for new output (max 30).

            Returns:
                Dict with ``job_id``, ``stdout``, ``stderr``, ``cursor``,
                ``running`` and status fields once finished.

            Raises:
                JobNotFoundError: Unknown, expired, or foreign ``job_id``.
                ValueError: Invalid ``action``, ``cursor``, or ``wait``.
            """
            return self._jobs.control(job_id, action, cursor, wait)

        # Library helper, not an agent tool: keep it out of server discovery.
        validate_command = None  # type: ignore[assignment]

    def create_registry(
        *,
        unsafe: bool | None = None,
        allow_shell: bool = True,
        allow_unsafe_shell: bool = True,
        allowed_commands: list[str] | None = None,
    ):
        """Create a :class:`ToolRegistry` with the three bashtool tools exposed.

        Only ``execute``, ``execute_command``, and ``job`` are registered.
        Registering the whole instance would also expose the inherited
        ``validate_command`` helper, which is a library helper rather than an
        agent tool.
        """
        from toolregistry import ToolRegistry

        registry = ToolRegistry()
        # Pass settings through to the tool instance; ``unsafe=None`` follows env.
        # Namespace ``bash`` keeps tool name ``bash-execute`` consistent with Hub.
        tool = BashToolServer(
            unsafe=unsafe,
            allow_shell=allow_shell,
            allow_unsafe_shell=allow_unsafe_shell,
            allowed_commands=allowed_commands,
        )
        for method_name in ("execute", "execute_command", "job"):
            registry.register(
                getattr(tool, method_name),
                namespace="bash",
                method_name=method_name,
            )
        return registry

    class BashToolApp(App):
        """Standalone server app for bashtool."""

        def __init__(
            self,
            *,
            unsafe: bool | None = None,
            allow_shell: bool = True,
            allow_unsafe_shell: bool = True,
            allowed_commands: list[str] | None = None,
            admin_port: int | None = None,
            **kwargs,
        ):
            super().__init__(identity=IDENTITY, **kwargs)
            self._unsafe = unsafe
            self._allow_shell = allow_shell
            self._allow_unsafe_shell = allow_unsafe_shell
            self._allowed_commands = allowed_commands
            self.admin_port = admin_port

        def prepare_registry(self, **kwargs):  # type: ignore[override]
            # Settings can come from CLI or from kwargs.
            unsafe = kwargs.pop("unsafe", self._unsafe)
            allow_shell = kwargs.pop("allow_shell", self._allow_shell)
            allow_unsafe_shell = kwargs.pop("allow_unsafe_shell", self._allow_unsafe_shell)
            allowed_commands = kwargs.pop("allowed_commands", self._allowed_commands)
            admin_port = kwargs.get("admin_port", self.admin_port)
            registry = create_registry(
                unsafe=unsafe,
                allow_shell=allow_shell,
                allow_unsafe_shell=allow_unsafe_shell,
                allowed_commands=allowed_commands,
            )
            if admin_port is not None:
                registry.enable_logging()
                registry.enable_admin(
                    host=kwargs.get("host", "127.0.0.1"),
                    port=admin_port,
                )
            return registry

    def create_app(**kwargs) -> BashToolApp:
        """Create a :class:`BashToolApp` ready to serve."""
        return BashToolApp(**kwargs)

    _DEFAULT_CONFIG = Path(__file__).with_name("data") / "default.yaml"

    class BashToolCLI(CLI):
        """``bashtool-server`` command line on the toolregistry-server CLI.

        Every serving command (``openapi``, ``mcp``, ``gateway``) accepts the
        bashtool capability flags.  When ``--config`` is omitted the packaged
        empty config is used; :class:`BashToolApp` builds its registry
        directly, so the file only supplies OAuth and gateway settings.
        """

        def __init__(self, app: BashToolApp | None = None) -> None:
            super().__init__(app=app or BashToolApp())

        def configure_subparsers(self, subparsers) -> None:
            for name in ("openapi", "mcp", "gateway"):
                parser = subparsers.get(name)
                if parser is None:
                    continue
                parser.set_defaults(config=str(_DEFAULT_CONFIG))
                parser.add_argument(
                    "--unsafe",
                    action="store_true",
                    help="Disable deny-list (same as BASHTOOL_UNSAFE=1)",
                )
                parser.add_argument(
                    "--no-shell",
                    dest="allow_shell",
                    action="store_false",
                    default=True,
                    help=(
                        "Refuse raw shell calls (execute); structured "
                        "execute_command stays available"
                    ),
                )
                parser.add_argument(
                    "--no-unsafe-shell",
                    dest="allow_unsafe_shell",
                    action="store_false",
                    default=True,
                    help="Refuse calls that would run with unsafe mode enabled",
                )
                parser.add_argument(
                    "--allowed-command",
                    dest="allowed_commands",
                    action="append",
                    default=None,
                    help=(
                        "Executable name allowed for execute_command "
                        "(repeatable; replaces default list)"
                    ),
                )

        def dispatch(self, parsed) -> None:
            if hasattr(parsed, "allow_shell"):
                app = self.app
                if getattr(parsed, "unsafe", False):
                    app._unsafe = True
                app._allow_shell = parsed.allow_shell
                app._allow_unsafe_shell = parsed.allow_unsafe_shell
                app._allowed_commands = parsed.allowed_commands
            super().dispatch(parsed)

    def main(argv: list[str] | None = None) -> None:
        """CLI entry point for ``bashtool-server``."""
        return BashToolCLI().main(argv)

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
