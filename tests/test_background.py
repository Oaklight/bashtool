"""Background execution and the single ``job`` control method."""

import sys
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
    h = tool.execute("printf '\\xe4\\xb8'; sleep 0.5; printf '\\xad'", background=True)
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
        {"action": "kill"},
        {"wait": -1},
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


def test_registry_exposes_three_tools():
    pytest.importorskip("toolregistry_server")
    from bashtool.server import create_registry

    registry = create_registry()
    names = sorted(n for n in registry.list_tools() if n.startswith("bash"))
    assert names == ["bash-execute", "bash-execute_command", "bash-job"]
    for schema in registry.get_schemas():
        if schema["function"]["name"].startswith("bash"):
            assert 0 < len(schema["function"]["description"]) < 2500
