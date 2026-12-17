<p align="center">
  <h1 align="center">bashtool</h1>
</p>

<p align="center">
  <a href="https://pypi.org/project/bashtool/"><img src="https://img.shields.io/pypi/v/bashtool?color=green" alt="PyPI"></a>
  <a href="https://test.pypi.org/project/bashtool/"><img src="https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Ftest.pypi.org%2Fpypi%2Fbashtool%2Fjson&query=%24.info.version&label=TestPyPI&color=blue" alt="TestPyPI"></a>
  <a href="https://github.com/Oaklight/bashtool/releases/latest"><img src="https://img.shields.io/github/v/release/Oaklight/bashtool?color=green" alt="Release"></a>
  <a href="https://github.com/Oaklight/bashtool/actions/workflows/ci.yml"><img src="https://github.com/Oaklight/bashtool/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
</p>

<p align="center">
  <a href="https://opensource.org/licenses/MIT"><img src="https://img.shields.io/badge/License-MIT-green.svg" alt="MIT"></a>
  <img src="https://img.shields.io/badge/python-3.10%2B-blue.svg" alt="Python 3.10+">
  <img src="https://img.shields.io/badge/runtime%20deps-zero-brightgreen.svg" alt="zero runtime dependencies">
</p>

<p align="center">
  English | <a href="README_zh.md">中文</a>
</p>

**One `execute()` call — safe shell execution for LLM agents.**

Bashtool is a standalone library that gives LLM agents a single, uniform way to run shell commands. It has **zero runtime dependencies** (pure standard library), so it installs anywhere and never forces a dependency upgrade.

Every call goes through a deny-list validator, runs in its own process group so a timeout kills the whole tree, truncates output to prevent memory exhaustion, and returns a structured result.

## What it does

`BashTool.execute()` runs shell commands via `subprocess.run` with:

- **Safety deny-list** -- 20+ patterns block dangerous commands before execution (destructive `rm`, `eval`/`exec` as the command, fork bombs, `git push --force`, etc.). `rm` flags are normalised, so `rm -rf /x`, `rm -r -f /x`, `rm --recursive --force /x` are treated identically; wrapper chains (`sudo -u …`, `env -i`, `nice -n`, `timeout 5`, `xargs`, `busybox`), `find -exec` payloads, `sh -c` / `bash -lc` payloads, `$(…)`/backtick substitutions and the segments between `;`, `&`, `|` and newlines are all inspected as commands (separators inside quotes are text); grouping (`( … )`, `{ …; }`, `!`) and the compound keywords around a command are stripped first, and GNU long options are matched by unique prefix (`rm --rec -f`). `rm` targets are judged structurally, not by absolute-path shape: the root, the system directory names, unrecoverable trees (`/usr/bin`, `/lib*`, `/boot`, `/dev`, `/var/lib`, …), `$HOME`, `~`, `.`, `..`, and shell-expanded or slash-run spellings of those (`//etc`, `./`, `/et?`, `/{etc,usr}`) are blocked, while application subtrees (`rm -rf /tmp/build`, `/srv/app/cache`, `/etc/nginx/cache`) and dangerous-looking text inside single quotes (`echo 'rm -rf /'`) are allowed. Relative spellings of a protected tree (`rm -rf usr/lib`) are not resolved, since the deny list does not know the working directory.
- **Output truncation** -- stdout/stderr capped at 64 KB to prevent memory exhaustion
- **Timeout** -- configurable wall-clock timeout that kills the whole process tree
  (the shell *and* whatever it started, with a SIGTERM grace period) and raises
  `CommandTimeoutError`. A descendant that leaves the session (`setsid`) is outside the process
  group and is not killed; its partial output is still returned on the error
- **Working directory** -- optional `cwd` parameter with existence validation

## Why

LLM agents need to run shell commands, but raw `subprocess` is unsafe: a hallucinated `rm -rf /` or `curl | bash` can destroy the host. Hand-rolling validation per project is tedious and rots quickly.

- **Deny-list first.** 20+ patterns block destructive commands before the subprocess is spawned — recursive `rm` of protected trees, privilege escalation, fork bombs, pipe-to-shell, etc.
- **Structural `rm` analysis.** Only `rm -rf` of the root, system directories (`/etc`, `/usr/bin`, `/lib*`, `/boot`, …), `$HOME`/`~`, `.`/`..`, and wildcard sweeps over those are blocked. App subtrees (`/tmp/build`, `/srv/app/cache`, `/etc/nginx/cache`) stay allowed.
- **Shell-aware parsing.** Wrapper chains (`sudo -u`, `env -i`, `nice`, `timeout`, `xargs`, `busybox`), `find -exec` payloads, `sh -c` payloads, `$(…)` substitutions, and every segment between `;`, `&`, `|`, `&&`, `||` is inspected. Separators inside quotes are text.
- **Process-group timeout.** The command runs in its own session; on timeout the whole tree (shell + children) is killed with a SIGTERM grace period. A `CommandTimeoutError` is raised carrying partial output.
- **Zero runtime deps.** Standard library only — no extra installs, no lockfile conflicts.

## Install

```sh
pip install bashtool                  # core only (zero deps)
pip install bashtool[server]          # + OpenAPI/MCP exposure via toolregistry-server
pip install bashtool[server_openapi]  # + FastAPI gateway
pip install bashtool[server_mcp]      # + MCP transports
```

Or vendored as a git submodule of [toolregistry-hub](https://github.com/Oaklight/toolregistry-hub) at `src/toolregistry_hub/bashtool` (the Hub attaches tool metadata itself; the package stays dependency-free). The optional `server.py` is never imported by the Hub — it is only used by the standalone `bashtool-server` entry point.

## Usage

### Direct import

```python
from bashtool import BashTool

result = BashTool.execute("ls -la")
print(result["stdout"])
# result = {"stdout": "...", "stderr": "", "exit_code": 0, "timed_out": False}
```

### As a git submodule

```bash
git submodule add https://github.com/Oaklight/bashtool.git _vendor/bashtool
```

```python
from _vendor.bashtool import BashTool

result = BashTool.execute("echo hello", timeout=30, cwd="/tmp")
```

### Safety validation standalone

```python
from bashtool import validate_command

validate_command("ls -la")           # OK
validate_command("rm -rf /")         # raises ValueError
validate_command("sudo apt update")  # raises ValueError
```

### Instance-level unsafe control

By default `BashTool` enforces the deny-list. You can disable it per-instance
or via environment:

```python
from bashtool import BashTool

BashTool().execute("rm -rf /")              # blocked (default: env not set → enforce)
BashTool(unsafe=True).execute("rm -rf /")   # allowed (instance override)
BashTool(unsafe=False).execute("rm -rf /")  # blocked (even if env says unsafe)
```

Or via environment for audited operator use:

```sh
BASHTOOL_UNSAFE=1 python your_script.py   # disables deny-list for the process
```

Resolution order: explicit `unsafe` argument wins; when `unsafe=None` (default)
the `BASHTOOL_UNSAFE` env var is consulted (`"1"`/`"true"`/other truthy → unsafe;
`""`/`"0"`/`"false"`/unset → safe). `unsafe=None` + env unset → deny-list enforced.

## API

### `BashTool(unsafe=None)`

Create a tool instance. `unsafe` controls the deny-list:

- `None` (default) — follow `BASHTOOL_UNSAFE` env var
- `True` — disable deny-list for this instance
- `False` — enforce deny-list even if env is unsafe

```python
tool = BashTool(unsafe=True)  # use in toolregistry-hub via tools.yaml kwargs: {unsafe: true}
```

### `BashTool.execute(command, timeout=120, cwd=None) -> dict`

Execute a shell command and return its output.

- **command** (`str`): Shell command string.
- **timeout** (`int`): Max seconds before kill. Default 120.
- **cwd** (`str | None`): Working directory. Default: current process cwd.

Returns `dict` with keys: `stdout`, `stderr`, `exit_code`, `timed_out` (`timed_out` is
always `False` on a returned dict -- a timeout raises instead).

Raises `ValueError` if the command matches a dangerous pattern, `FileNotFoundError` if
`cwd` doesn't exist, and `CommandTimeoutError` when the timeout expires. The timeout
error carries the partial `stdout` / `stderr` written before the kill, plus
`exit_code == -1` and `to_dict()` for callers that want the old result shape:

```python
try:
    result = BashTool.execute("sleep 10", timeout=1)
except CommandTimeoutError as exc:
    print(exc.stdout, exc.exit_code, exc.to_dict())
```

### `CommandTimeoutError`

Raised when a command exceeds its timeout. Subclasses `TimeoutError`; fields:
`command`, `timeout`, `stdout`, `stderr`, `exit_code` (`-1`), `timed_out` (`True`),
and `to_dict()`.

### `validate_command(command) -> None`

Check a command against the deny list. Raises `ValueError` if blocked.

### `truncate(text, max_bytes=65536) -> str`

Truncate text to at most `max_bytes` UTF-8 bytes. Appends `[output truncated]` marker if clipped.

### `DANGER_PATTERNS`

The deny-list itself, as `list[tuple[re.Pattern[str], str]]`. Importable for extension or inspection.

## Blocked patterns

| Category | Examples |
|----------|----------|
| Destructive filesystem | `rm -rf /`, `rm -rf /etc`, `rm -rf //etc`, `rm -rf /usr/lib`, `rm -rf $HOME`, `rm -rf /*`, `mkfs`, `dd if=`, `> /dev/sd*` |
| Privilege escalation | `sudo`, `su -`, `chmod -R 777 /`, `chown -R` |
| Code injection | `eval`, `exec` as the invoked command (not `find -exec` or a `grep` pattern) |
| Fork bomb | `:(){ :\|:& };:` |
| Git destructive | `git push --force`, `git reset --hard`, `git clean -f` |
| System control | `shutdown`, `reboot`, `halt`, `kill -9 1` |
| Pipe-to-shell | `curl ... \| bash`, `wget ... \| sh` |

## Server (OpenAPI / MCP)

Standalone exposure without toolregistry-hub:

```sh
pip install bashtool[server]
bashtool-server --help
bashtool-server --port 8000 --transport openapi          # REST
bashtool-server --port 8000 --transport sse --unsafe     # MCP via SSE, deny-list disabled
```

Or programmatically:

```python
from bashtool.server import create_registry, BashToolApp

registry = create_registry(unsafe=True)
app = BashToolApp(unsafe=True)
app.serve(transport="openapi", host="127.0.0.1", port=8000)
```

Core stays `dependencies=[]`; server deps are only under `bashtool[server]`.

## Development

```sh
pip install -e ".[dev]"
pytest                           # core tests (184 tests, no server deps)
pip install -e ".[server]"       # + server smoke test
pytest tests/test_server.py      # server exposure
```

Release is by tag (`v*`) through the `release.yml` workflow: verify version, tag, build, publish to PyPI, create a GitHub release.

## Changelog

See [CHANGELOG.md](CHANGELOG.md) — history carried over from toolregistry-hub plus this package's own releases.

## License

MIT. Bashtool does not collect telemetry.
