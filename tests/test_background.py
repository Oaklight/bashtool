"""Background execution and the single ``job`` control method."""

import shutil
import subprocess
import sys
import textwrap
import time

import pytest

import bashtool.bashtool as bt
from bashtool import BashTool, CommandNotAllowedError


def _drain(tool, job_id, **kw):
    out, err, cursor = "", "", None
    for _ in range(200):
        r = tool.job(job_id, cursor=cursor, wait=1, **kw)
        out, err, cursor = out + r["stdout"], err + r["stderr"], r["cursor"]
        if not r["running"]:
            return out, err, r
    raise AssertionError("job did not finish")


def test_sync_unchanged():
    r = BashTool().execute("echo hi")
    assert r == {"stdout": "hi\n", "stderr": "", "exit_code": 0, "timed_out": False}


def test_background_returns_handle_and_finishes():
    tool = BashTool()
    h = tool.execute("echo out; echo err >&2; exit 3", background=True)
    assert set(h) == {"job_id", "running"}
    out, err, last = _drain(tool, h["job_id"])
    assert (out, err, last["exit_code"]) == ("out\n", "err\n", 3)


def test_incremental_reads_no_duplicates():
    tool = BashTool()
    h = tool.execute("echo a; sleep 0.5; echo b >&2; sleep 0.5; echo c", background=True)
    first = tool.job(h["job_id"], wait=5)
    assert first["running"] and "a" in first["stdout"]
    out, err, cursor = first["stdout"], first["stderr"], first["cursor"]
    while True:
        r = tool.job(h["job_id"], cursor=cursor, wait=5)
        out, err, cursor = out + r["stdout"], err + r["stderr"], r["cursor"]
        if not r["running"]:
            break
    assert (out, err) == ("a\nc\n", "b\n")
    again = tool.job(h["job_id"], cursor=cursor)
    assert again["stdout"] == "" and again["stderr"] == ""


def test_cancel_kills_tree():
    tool = BashTool()
    h = tool.execute("sleep 60 & sleep 60", background=True)
    r = tool.job(h["job_id"], action="cancel")
    assert r["cancelled"] and not r["running"] and r["exit_code"] == -1


def test_cancel_after_finish_is_noop():
    tool = BashTool()
    h = tool.execute("echo x", background=True)
    _drain(tool, h["job_id"])
    r = tool.job(h["job_id"], action="cancel")
    assert not r.get("cancelled") and r["exit_code"] == 0


def test_timeout_flag():
    tool = BashTool()
    h = tool.execute("sleep 30", timeout=1, background=True)
    _, _, last = _drain(tool, h["job_id"])
    assert last["timed_out"] and last["exit_code"] == -1


def test_buffer_bounded_and_loss_reported(monkeypatch):
    monkeypatch.setattr(bt, "MAX_JOB_BUFFER_BYTES", 1000)
    tool = BashTool()
    cmd = f"{sys.executable} -c \"print('x'*50000)\""
    h = tool.execute(cmd, background=True)
    deadline = time.time() + 10
    while tool.job(h["job_id"])["running"] and time.time() < deadline:
        time.sleep(0.05)
    job = tool._jobs._jobs[h["job_id"]]
    assert len(job.streams["stdout"].buf) <= 1000
    r = tool.job(h["job_id"])
    assert r["lost_bytes"] > 0 and len(r["stdout"]) <= 1000


def test_utf8_split_not_corrupted():
    tool = BashTool()
    # POSIX printf uses octal escapes; dash does not interpret \xHH.
    h = tool.execute("printf '\\344\\270'; sleep 0.5; printf '\\255'", background=True)
    time.sleep(0.2)
    r1 = tool.job(h["job_id"])
    assert "\ufffd" not in r1["stdout"]
    out, cursor = r1["stdout"], r1["cursor"]
    while True:
        r = tool.job(h["job_id"], cursor=cursor, wait=2)
        out, cursor = out + r["stdout"], r["cursor"]
        if not r["running"]:
            break
    assert out == "中"


def test_execute_command_background():
    tool = BashTool()
    h = tool.execute_command(["echo", "hi"], background=True)
    out, _, last = _drain(tool, h["job_id"])
    assert out == "hi\n" and last["exit_code"] == 0


def test_denylist_and_gates_apply_to_background():
    tool = BashTool()
    with pytest.raises(ValueError, match="Dangerous command"):
        tool.execute("rm -rf /", background=True)
    with pytest.raises(CommandNotAllowedError):
        BashTool(allow_shell=False).execute("echo hi", background=True)
    with pytest.raises(CommandNotAllowedError):
        tool.execute_command(["definitely-not-allowed"], background=True)
    with pytest.raises(FileNotFoundError):
        tool.execute("echo", cwd="/nonexistent-dir", background=True)


def test_bad_arguments():
    tool = BashTool()
    h = tool.execute("sleep 0.1", background=True)
    for kw in (
        {"cursor": "abc"},
        {"cursor": "-1:0"},
        {"cursor": "999:0"},
        {"cursor": 0},
        {"cursor": True},
        {"cursor": ["0", "0"]},
        {"action": "kill"},
        {"wait": -1},
        {"wait": float("nan")},
        {"wait": float("inf")},
        {"wait": "1"},
        {"wait": True},
    ):
        with pytest.raises(ValueError):
            tool.job(h["job_id"], **kw)
    with pytest.raises(KeyError):
        tool.job("nope")


def test_jobs_are_per_instance():
    a, b = BashTool(), BashTool()
    h = a.execute("echo x", background=True)
    with pytest.raises(KeyError):
        b.job(h["job_id"])


def test_running_limit_and_finished_eviction(monkeypatch):
    monkeypatch.setattr(bt, "MAX_RUNNING_JOBS", 2)
    tool = BashTool()
    ids = [tool.execute("sleep 30", background=True)["job_id"] for _ in range(2)]
    with pytest.raises(RuntimeError):
        tool.execute("sleep 30", background=True)
    for i in ids:
        tool.job(i, action="cancel")
    monkeypatch.setattr(bt, "MAX_FINISHED_JOBS", 2)
    for _ in range(4):
        _drain(tool, tool.execute("true", background=True)["job_id"])
    assert len(tool._jobs._jobs) <= 4


def test_concurrent_polls_and_cancel_race():
    import threading

    tool = BashTool()
    h = tool.execute("while true; do echo x; done", background=True)
    errors = []

    def poll():
        try:
            for _ in range(20):
                tool.job(h["job_id"])
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=poll) for _ in range(4)]
    for t in threads:
        t.start()
    tool.job(h["job_id"], action="cancel")
    tool.job(h["job_id"], action="cancel")
    for t in threads:
        t.join()
    assert not errors
    assert not tool.job(h["job_id"])["running"]


def test_public_surface_is_minimal():
    public = {n for n in dir(BashTool) if not n.startswith("_")}
    assert public == {"execute", "execute_command", "job", "validate_command"}


@pytest.mark.parametrize("timeout", [0, -1, True, "5", float("nan"), float("inf")])
def test_invalid_timeout_rejected_foreground_and_background(timeout):
    with pytest.raises(ValueError, match="positive number"):
        BashTool().execute("echo hi", timeout=timeout)
    with pytest.raises(ValueError, match="positive number"):
        BashTool().execute_command(["echo", "hi"], timeout=timeout)
    tool = BashTool()
    with pytest.raises(ValueError, match="positive number"):
        tool.execute("echo hi", timeout=timeout, background=True)
    with pytest.raises(ValueError, match="positive number"):
        tool.execute_command(["echo", "hi"], timeout=timeout, background=True)
    assert tool._jobs._jobs == {}


def test_empty_cwd_rejected_for_background():
    tool = BashTool()
    with pytest.raises(FileNotFoundError, match="does not exist"):
        tool.execute("pwd", cwd="", background=True)
    with pytest.raises(FileNotFoundError, match="does not exist"):
        tool.execute_command(["pwd"], cwd="", background=True)
    assert tool._jobs._jobs == {}


def test_stdin_not_inherited_sync_and_background():
    harness = textwrap.dedent(
        """
        from bashtool import BashTool

        result = BashTool.execute("cat", timeout=5)
        print("SYNC", repr(result["stdout"]), result["exit_code"])
        tool = BashTool()
        handle = tool.execute("cat", timeout=5, background=True)
        result = tool.job(handle["job_id"], wait=5)
        print("BG", repr(result["stdout"]), result["running"], result.get("exit_code"))
        """
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", harness],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    stdout, stderr = proc.communicate("protocol-message\n", timeout=30)
    assert proc.returncode == 0, stderr
    assert "SYNC '' 0" in stdout
    assert "BG '' False 0" in stdout


def test_poll_pages_bounded_chunks(monkeypatch):
    monkeypatch.setattr(bt, "MAX_OUTPUT_BYTES", 10)
    tool = BashTool()
    h = tool.execute("printf 'abcdefghijklmnopqrstuvwxy'", background=True)
    out = ""
    cursor = None
    chunks = []
    for _ in range(20):
        r = tool.job(h["job_id"], cursor=cursor, wait=1)
        assert len(r["stdout"]) <= 10
        if r["stdout"]:
            chunks.append(r["stdout"])
        out += r["stdout"]
        cursor = r["cursor"]
        if not r["running"] and not r["stdout"] and not r["stderr"]:
            break
    else:
        pytest.fail("job output was not drained")
    assert out == "abcdefghijklmnopqrstuvwxy"
    assert len(chunks) >= 3


def test_cancel_after_timeout_keeps_timed_out():
    tool = BashTool()
    h = tool.execute("sleep 30", timeout=0.05, background=True)
    deadline = time.time() + 5
    while tool.job(h["job_id"])["running"] and time.time() < deadline:
        time.sleep(0.02)
    r = tool.job(h["job_id"], action="cancel")
    assert r["timed_out"] and not r.get("cancelled") and r["exit_code"] == -1


def test_class_level_background_jobs_are_controllable():
    h = BashTool.execute("echo class-out; echo class-err >&2", background=True)
    assert set(h) == {"job_id", "running"}
    out, err, last = _drain(BashTool, h["job_id"])
    assert (out, err, last["exit_code"]) == ("class-out\n", "class-err\n", 0)

    h2 = BashTool.execute_command(["echo", "class-argv"], background=True)
    out, _, last = _drain(BashTool, h2["job_id"])
    assert out == "class-argv\n" and last["exit_code"] == 0

    h3 = BashTool.execute("sleep 30", background=True)
    r = BashTool.job(h3["job_id"], action="cancel")
    assert r["cancelled"] and not r["running"]


def test_registry_exposes_three_tools():
    pytest.importorskip("toolregistry_server")
    from bashtool.server import create_registry

    registry = create_registry()
    names = sorted(n for n in registry.list_tools() if n.startswith("bash"))
    assert names == ["bash-execute", "bash-execute_command", "bash-job"]
    schemas = {
        schema["function"]["name"]: schema["function"]
        for schema in registry.get_schemas()
        if schema["function"]["name"].startswith("bash")
    }
    assert set(schemas) == set(names)
    for name, function in schemas.items():
        assert 100 < len(function["description"]) < 2500, name
        assert function["parameters"]["properties"], name
        metadata = registry.get_tool(name).metadata
        assert metadata.defer is True
        assert metadata.locality == "local"
        assert metadata.search_hint
    assert schemas["bash-execute"]["parameters"]["properties"]["background"]["default"] is False
    assert (
        schemas["bash-execute_command"]["parameters"]["properties"]["background"]["default"]
        is False
    )
    assert set(schemas["bash-job"]["parameters"]["properties"]) == {
        "job_id",
        "action",
        "cursor",
        "wait",
    }
    execute_tool = registry.get_tool("bash-execute")
    job_tool = registry.get_tool("bash-job")
    handle = execute_tool.run({"command": "printf 'one\\ntwo\\n'", "background": True})
    assert set(handle) == {"job_id", "running"}
    out = ""
    cursor = None
    for _ in range(20):
        result = job_tool.run({"job_id": handle["job_id"], "cursor": cursor, "wait": 1})
        out += result["stdout"]
        cursor = result["cursor"]
        if not result["running"] and not result["stdout"] and not result["stderr"]:
            break
    else:
        pytest.fail("registry job output was not drained")
    assert out == "one\ntwo\n"

    handle2 = execute_tool.run({"command": "sleep 30", "background": True})
    cancelled = job_tool.run({"job_id": handle2["job_id"], "action": "cancel"})
    assert cancelled["cancelled"] and not cancelled["running"]


def test_direct_registration_uses_stable_names():
    pytest.importorskip("toolregistry")
    from toolregistry import ToolRegistry

    registry = ToolRegistry()
    registry.register(BashTool(), namespace="bash")
    names = {n for n in registry.list_tools() if n.startswith("bash")}
    assert names == {
        "bash-execute",
        "bash-execute_command",
        "bash-validate_command",
        "bash-job",
    }
    for schema in registry.get_schemas():
        if schema["function"]["name"] in names:
            assert schema["function"]["description"]


def test_job_limit_rejects_before_spawn(monkeypatch):
    monkeypatch.setattr(bt, "MAX_RUNNING_JOBS", 1)
    tool = BashTool()
    handle = tool.execute("sleep 30", background=True)
    calls = []
    original = bt._popen

    def spy(*args, **kwargs):
        calls.append(args)
        return original(*args, **kwargs)

    monkeypatch.setattr(bt, "_popen", spy)
    with pytest.raises(RuntimeError, match="too many running jobs"):
        tool.execute("echo should-not-run", background=True)
    assert calls == []
    tool.job(handle["job_id"], action="cancel")


def test_future_cursor_rejected_before_wait():
    tool = BashTool()
    h = tool.execute("sleep 3; printf 'abcdefghij'", background=True)
    started = time.monotonic()
    with pytest.raises(ValueError, match="beyond"):
        tool.job(h["job_id"], cursor="1:0", wait=5)
    assert time.monotonic() - started < 1.5
    tool.job(h["job_id"], action="cancel")


def test_cancel_after_process_exit_reports_real_exit_code():
    if shutil.which("setsid") is None:
        pytest.skip("setsid not available")
    tool = BashTool()
    h = tool.execute("setsid sleep 0.3 &", background=True)
    job = tool._jobs._jobs[h["job_id"]]
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        if job.proc.poll() is not None and not job.done:
            break
        time.sleep(0.005)
    else:
        pytest.skip("could not reach post-exit pre-done window")
    r = tool.job(h["job_id"], action="cancel")
    assert not r.get("cancelled") and r["exit_code"] == 0
