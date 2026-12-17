"""Corner-case and malformed/malicious-input tests for bashtool.

These complement ``test_bashtool.py`` by probing boundaries (output limits,
UTF-8 splits, timeouts) and adversarial inputs (malformed argv, allowlist
bypass attempts, capability-gate bypass attempts, server-layer propagation).
"""

import os
import subprocess
import sys
import time

import pytest

from bashtool import (
    MAX_OUTPUT_BYTES,
    BashTool,
    CommandNotAllowedError,
    CommandTimeoutError,
    truncate,
    validate_command,
)

posix_only = pytest.mark.skipif(os.name != "posix", reason="POSIX-only behaviour")


class TestBoundedCaptureCornerCases:
    """Boundary behaviour of output capture and truncation."""

    @pytest.mark.parametrize(
        "text,max_bytes,expected",
        [
            ("", 0, ""),
            ("", 10, ""),
            ("abc", 3, "abc"),
            ("abc", 2, "ab\n... [output truncated]"),
            ("abc", 0, "\n... [output truncated]"),
        ],
    )
    def test_truncate_boundaries(self, text, max_bytes, expected):
        assert truncate(text, max_bytes) == expected

    def test_truncate_does_not_split_utf8_character(self):
        text = "é" * 10  # each char is 2 bytes
        result = truncate(text, max_bytes=3)
        # Only one full 'é' fits in 3 bytes; the partial byte is dropped.
        assert result == "é\n... [output truncated]"
        result.encode("utf-8")  # must remain valid UTF-8

    def test_truncate_exact_max_bytes_has_no_marker(self):
        text = "x" * 100
        assert truncate(text, 100) == text

    def test_communicate_bounded_exact_limit_keeps_extra_probe_byte(self):
        from bashtool.bashtool import _communicate_bounded

        proc = subprocess.Popen(
            [sys.executable, "-c", "import sys; sys.stdout.write('x' * 100)"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        stdout, stderr, timed_out = _communicate_bounded(proc, timeout=30, max_bytes=100)
        assert timed_out is False
        assert len(stdout) == 100
        assert stderr == b""

    def test_communicate_bounded_over_limit_keeps_probe_byte(self):
        from bashtool.bashtool import _communicate_bounded

        proc = subprocess.Popen(
            [sys.executable, "-c", "import sys; sys.stdout.write('x' * 150)"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        stdout, stderr, timed_out = _communicate_bounded(proc, timeout=30, max_bytes=100)
        assert timed_out is False
        assert len(stdout) == 101
        assert stderr == b""

    def test_output_at_exact_limit_is_not_marked_truncated(self):
        code = f"import sys; sys.stdout.write('x' * {MAX_OUTPUT_BYTES})"
        result = BashTool.execute(f'{sys.executable} -c "{code}"', timeout=30)
        assert result["exit_code"] == 0
        assert "[output truncated]" not in result["stdout"]
        assert len(result["stdout"]) == MAX_OUTPUT_BYTES

    def test_output_one_byte_over_limit_is_truncated(self):
        code = f"import sys; sys.stdout.write('x' * {MAX_OUTPUT_BYTES + 1})"
        result = BashTool.execute(f'{sys.executable} -c "{code}"', timeout=30)
        assert result["exit_code"] == 0
        assert "[output truncated]" in result["stdout"]

    def test_multibyte_output_truncation_stays_valid_text(self):
        # 40_000 'é' chars = 80_000 bytes, over the 64 KB cap.
        code = "import sys; sys.stdout.write('é' * 40000)"
        result = BashTool.execute(f'{sys.executable} -c "{code}"', timeout=30)
        assert result["exit_code"] == 0
        assert "[output truncated]" in result["stdout"]
        assert "é" in result["stdout"]
        assert "�" not in result["stdout"]

    def test_timeout_partial_output_is_bounded(self):
        command = (
            f"{sys.executable} -c \"import sys; sys.stdout.write('x' * 200000); "
            'sys.stdout.flush(); import time; time.sleep(10)"'
        )
        started = time.monotonic()
        with pytest.raises(CommandTimeoutError) as excinfo:
            BashTool.execute(command, timeout=1)
        elapsed = time.monotonic() - started
        assert elapsed < 10
        assert len(excinfo.value.stdout.encode("utf-8")) < MAX_OUTPUT_BYTES + 1024
        assert "[output truncated]" in excinfo.value.stdout

    @posix_only
    def test_bounded_capture_under_small_limit(self):
        from bashtool.bashtool import _communicate_bounded

        proc = subprocess.Popen(
            [sys.executable, "-c", "import sys; sys.stderr.write('e' * 50)"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        stdout, stderr, timed_out = _communicate_bounded(proc, timeout=30, max_bytes=10)
        assert timed_out is False
        assert stdout == b""
        assert len(stderr) == 11


@posix_only
class TestMalformedExecuteCommandInput:
    """Malformed argv containers and executables are rejected cleanly."""

    @pytest.mark.parametrize("argv", [None, "echo hi", b"echo hi", bytearray(b"echo")])
    def test_string_like_or_none_rejected(self, argv):
        with pytest.raises(TypeError):
            BashTool().execute_command(argv)

    @pytest.mark.parametrize("argv", [{"echo": "hi"}, {"echo"}, frozenset({"echo"})])
    def test_mapping_or_unordered_container_rejected(self, argv):
        with pytest.raises(TypeError):
            BashTool().execute_command(argv)

    def test_empty_argv_rejected(self):
        with pytest.raises(ValueError):
            BashTool().execute_command([])
        with pytest.raises(ValueError):
            BashTool().execute_command(())

    def test_empty_executable_rejected(self):
        tool = BashTool(allowed_commands=[""])
        with pytest.raises(ValueError):
            tool.execute_command([""])

    def test_empty_executable_with_args_rejected(self):
        with pytest.raises(ValueError):
            BashTool().execute_command(["", "arg"])

    @pytest.mark.parametrize("token", [1, None, b"echo", ["echo"]])
    def test_non_string_token_rejected(self, token):
        with pytest.raises(TypeError):
            BashTool().execute_command(["echo", token])

    def test_non_iterable_argv_rejected(self):
        with pytest.raises(TypeError):
            BashTool().execute_command(42)

    def test_embedded_nul_rejected(self):
        with pytest.raises(ValueError):
            BashTool().execute_command(["echo", "a\x00b"])

    def test_tuple_argv_accepted(self):
        result = BashTool().execute_command(("echo", "tuple-ok"))
        assert result["stdout"].strip() == "tuple-ok"

    def test_generator_argv_accepted(self):
        result = BashTool().execute_command(arg for arg in ("echo", "gen-ok"))
        assert result["stdout"].strip() == "gen-ok"

    def test_nonexistent_allowed_executable_reports_oserror(self):
        tool = BashTool(allowed_commands=["definitely-not-a-real-binary-xyz"])
        with pytest.raises(FileNotFoundError):
            tool.execute_command(["definitely-not-a-real-binary-xyz"])


@posix_only
class TestAllowlistCornerCases:
    """Malformed allowlist configuration and bypass attempts."""

    @pytest.mark.parametrize("allowed", ["echo", b"echo", bytearray(b"echo")])
    def test_string_allowlist_rejected(self, allowed):
        with pytest.raises(TypeError):
            BashTool(allowed_commands=allowed)

    @pytest.mark.parametrize("allowed", [["echo", 1], [None], [b"echo"]])
    def test_non_string_allowlist_entry_rejected(self, allowed):
        with pytest.raises(TypeError):
            BashTool(allowed_commands=allowed)

    def test_empty_allowlist_refuses_everything(self):
        tool = BashTool(allowed_commands=[])
        with pytest.raises(CommandNotAllowedError):
            tool.execute_command(["echo", "hi"])

    def test_allowlist_path_normalisation(self):
        tool = BashTool(allowed_commands=["/bin/echo"])
        result = tool.execute_command(["/bin/echo", "ok"])
        assert result["stdout"].strip() == "ok"

    @pytest.mark.parametrize(
        "argv",
        [
            ["sh", "-c", "echo hi"],
            ["/bin/sh", "-c", "echo hi"],
            ["/usr/bin/sh", "-c", "echo hi"],
            ["sh", "-c", "rm -rf /"],
            ["python3", "-c", "print(1)"],
            ["bash", "-c", "echo hi"],
            ["rm", "-rf", "/"],
            ["/bin/rm", "-rf", "/"],
        ],
    )
    def test_shells_and_rm_not_in_default_allowlist(self, argv):
        with pytest.raises(CommandNotAllowedError):
            BashTool().execute_command(argv)

    def test_path_traversal_uses_basename(self):
        tool = BashTool(allowed_commands=["echo"])
        with pytest.raises(CommandNotAllowedError):
            tool.execute_command(["/bin/../bin/sh", "-c", "echo hi"])

    def test_executable_with_trailing_space_not_aliased_to_allowed(self):
        tool = BashTool(allowed_commands=["echo"])
        with pytest.raises(CommandNotAllowedError):
            tool.execute_command(["echo ", "hi"])

    def test_deny_list_still_applies_to_allowed_wrapper_argv(self, tmp_path):
        marker = tmp_path / "should-not-exist"
        with pytest.raises(ValueError):
            BashTool().execute_command(["env", "rm", "-rf", "/", str(marker)])
        assert not marker.exists()

    def test_deny_list_still_applies_to_custom_allowlist(self):
        tool = BashTool(allowed_commands=["sh", "rm"])
        with pytest.raises(ValueError):
            tool.execute_command(["rm", "-rf", "/"])
        with pytest.raises(ValueError):
            tool.execute_command(["sh", "-c", "rm -rf /"])

    def test_shell_metacharacters_are_not_interpreted(self, tmp_path):
        marker = tmp_path / "should-not-exist"
        payloads = [
            ["echo", f"; touch {marker}"],
            ["echo", f"$(touch {marker})"],
            ["echo", f"`touch {marker}`"],
            ["echo", "|", "touch", str(marker)],
            ["echo", "&&", "touch", str(marker)],
            ["echo", ">", str(marker)],
        ]
        for argv in payloads:
            result = BashTool().execute_command(argv)
            assert result["exit_code"] == 0
        assert not marker.exists()

    def test_newline_in_argument_stays_literal(self):
        result = BashTool().execute_command(["echo", "line1\nrm -rf /"])
        assert "line1\nrm -rf /" in result["stdout"]

    def test_unsafe_mode_bypasses_deny_list_but_not_allowlist(self, monkeypatch):
        monkeypatch.setenv("BASHTOOL_UNSAFE", "1")
        tool = BashTool()
        with pytest.raises(CommandNotAllowedError):
            tool.execute_command(["sh", "-c", "echo hi"])


class TestCallTimeGatingCornerCases:
    """Capability gates cannot be bypassed through alternate entry points."""

    @pytest.fixture(autouse=True)
    def _reset_env(self, monkeypatch):
        monkeypatch.delenv("BASHTOOL_UNSAFE", raising=False)

    def test_class_level_execute_ignores_instance_state(self):
        tool = BashTool(allow_shell=False)
        assert callable(tool.execute)
        # Class-level access still performs deny-list validation.
        with pytest.raises(ValueError):
            BashTool.execute("rm -rf /")

    def test_class_level_execute_command_uses_default_allowlist(self):
        tool = BashTool(allowed_commands=["sh"])
        assert callable(tool.execute_command)
        with pytest.raises(CommandNotAllowedError):
            BashTool.execute_command(["sh", "-c", "echo hi"])

    def test_allow_shell_false_checked_before_unsafe(self):
        tool = BashTool(unsafe=True, allow_shell=False, allow_unsafe_shell=True)
        with pytest.raises(CommandNotAllowedError, match="allow_shell=False"):
            tool.execute("rm -rf /")

    def test_unsafe_false_overrides_environment(self, monkeypatch):
        monkeypatch.setenv("BASHTOOL_UNSAFE", "1")
        tool = BashTool(unsafe=False)
        with pytest.raises(ValueError):
            tool.execute("rm -rf /")

    def test_unsafe_false_ignores_allow_unsafe_shell_false(self, monkeypatch):
        monkeypatch.setenv("BASHTOOL_UNSAFE", "1")
        tool = BashTool(unsafe=False, allow_unsafe_shell=False)
        result = tool.execute("echo safe")
        assert result["stdout"].strip() == "safe"

    def test_env_unsafe_blocked_by_allow_unsafe_shell_false(self, monkeypatch):
        monkeypatch.setenv("BASHTOOL_UNSAFE", "1")
        tool = BashTool(allow_unsafe_shell=False)
        with pytest.raises(CommandNotAllowedError):
            tool.execute_command(["echo", "hi"])
        with pytest.raises(CommandNotAllowedError):
            tool.validate_command("echo hi")

    def test_allow_shell_false_does_not_block_instance_validate_command(self):
        tool = BashTool(allow_shell=False)
        with pytest.raises(CommandNotAllowedError):
            tool.validate_command("echo hi")

    def test_instance_validate_command_still_checks_deny_list(self):
        tool = BashTool()
        with pytest.raises(ValueError):
            tool.validate_command("rm -rf /")

    def test_unsafe_instance_bypasses_deny_list(self):
        blocked = "eval 'echo ok'"
        with pytest.raises(ValueError):
            BashTool().execute(blocked)
        tool = BashTool(unsafe=True)
        result = tool.execute(blocked)
        assert result["stdout"].strip() == "ok"

    def test_unsafe_instance_bypasses_structured_deny_list(self):
        tool = BashTool(unsafe=True, allowed_commands=["sh"])
        result = tool.execute_command(["sh", "-c", "eval 'echo ok'"])
        assert result["stdout"].strip() == "ok"

    def test_class_validate_command_ignores_unsafe_env(self, monkeypatch):
        monkeypatch.setenv("BASHTOOL_UNSAFE", "1")
        validate_command("rm -rf /")


class TestServerLayerCornerCases:
    """Server wrapper propagates gating and declares its own identity."""

    @pytest.fixture(autouse=True)
    def _server(self):
        pytest.importorskip("toolregistry")
        pytest.importorskip("toolregistry_server")
        from bashtool import server

        if not server.HAS_SERVER:
            pytest.skip("bashtool server extras not available")
        return server

    def test_server_identity(self, _server):
        assert _server.SERVER_NAME == "bashtool"
        assert _server.IDENTITY.name == "bashtool"

    def test_create_app_returns_bash_tool_app(self, _server):
        app = _server.create_app()
        assert isinstance(app, _server.BashToolApp)
        assert app.identity.name == "bashtool"

    def test_registry_exposes_bash_namespace_tools(self, _server):
        registry = _server.create_registry()
        names = set(registry.list_tools())
        assert {"bash-execute", "bash-execute_command"} <= names

    def test_server_propagates_allow_shell_false(self, _server):
        registry = _server.create_registry(allow_shell=False)
        tool = registry.get_tool("bash-execute")
        with pytest.raises(CommandNotAllowedError):
            tool.run({"command": "echo hi"})

    @posix_only
    def test_server_propagates_allowed_commands(self, _server):
        registry = _server.create_registry(allowed_commands=["printf"])
        tool = registry.get_tool("bash-execute_command")
        with pytest.raises(CommandNotAllowedError):
            tool.run({"argv": ["echo", "hi"]})
        assert tool.run({"argv": ["printf", "%s", "ok"]})["stdout"] == "ok"

    def test_server_propagates_unsafe_gate(self, _server, monkeypatch):
        monkeypatch.delenv("BASHTOOL_UNSAFE", raising=False)
        registry = _server.create_registry(unsafe=True, allow_unsafe_shell=False)
        tool = registry.get_tool("bash-execute")
        with pytest.raises(CommandNotAllowedError):
            tool.run({"command": "echo hi"})

    def test_app_exposes_same_tools_as_registry(self, _server):
        app = _server.create_app(allow_shell=False)
        registry = app.prepare_registry()
        assert "bash-execute" in set(registry.list_tools())

    def test_admin_port_enables_admin_panel(self, _server, monkeypatch):
        calls = []

        class FakeRegistry:
            def enable_logging(self):
                calls.append(("logging",))

            def enable_admin(self, **kwargs):
                calls.append(("admin", kwargs))

        monkeypatch.setattr(_server, "create_registry", lambda **kw: FakeRegistry())
        app = _server.BashToolApp(admin_port=8123)
        app.prepare_registry(host="0.0.0.0")
        assert ("logging",) in calls
        assert ("admin", {"host": "0.0.0.0", "port": 8123}) in calls
