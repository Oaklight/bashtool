<p align="center">
  <h1 align="center">bashtool</h1>
</p>

<p align="center">
  <a href="https://pypi.org/project/bashtool/"><img src="https://img.shields.io/pypi/v/bashtool?color=green" alt="PyPI"></a>
  <a href="https://test.pypi.org/project/bashtool/"><img src="https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Ftest.pypi.org%2Fpypi%2Fbashtool%2Fjson&query=%24.info.version&label=TestPyPI&color=blue" alt="TestPyPI"></a>
  <a href="https://github.com/Oaklight/bashtool/releases/latest"><img src="https://img.shields.io/github/v/release/Oaklight/bashtool?color=green" alt="Release"></a>
  <a href="https://github.com/Oaklight/bashtool/actions/workflows/ci.yml"><img src="https://github.com/Oaklight/bashtool/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="https://hub.docker.com/r/oaklight/bashtool"><img src="https://img.shields.io/docker/v/oaklight/bashtool?label=docker&color=green" alt="Docker"></a>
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

`BashTool.execute()` runs shell commands via `subprocess.Popen` with:

- **Safety deny-list** -- 20+ patterns block dangerous commands before execution (destructive `rm`, `eval`/`exec` as the command, fork bombs, `git push --force`, etc.). `rm` flags are normalised, so `rm -rf /x`, `rm -r -f /x`, `rm --recursive --force /x` are treated identically; wrapper chains (`sudo -u …`, `env -i`, `nice -n`, `timeout 5`, `xargs`, `busybox`), `find -exec` payloads, `sh -c` / `bash -lc` payloads, `$(…)`/backtick substitutions and the segments between `;`, `&`, `|` and newlines are all inspected as commands (separators inside quotes are text); grouping (`( … )`, `{ …; }`, `!`) and the compound keywords around a command are stripped first, and GNU long options are matched by unique prefix (`rm --rec -f`). `rm` targets are judged structurally, not by absolute-path shape: the root, the system directory names, unrecoverable trees (`/usr/bin`, `/lib*`, `/boot`, `/dev`, `/var/lib`, …), `$HOME`, `~`, `.`, `..`, and shell-expanded or slash-run spellings of those (`//etc`, `./`, `/et?`, `/{etc,usr}`) are blocked, while application subtrees (`rm -rf /tmp/build`, `/srv/app/cache`, `/etc/nginx/cache`) and dangerous-looking text inside single quotes (`echo 'rm -rf /'`) are allowed. Relative spellings of a protected tree (`rm -rf usr/lib`) are not resolved, since the deny list does not know the working directory.
- **Output truncation** -- stdout/stderr capped at 64 KB to prevent memory exhaustion
- **Background jobs** -- `execute(..., background=True)` and
  `execute_command(..., background=True)` return a job handle immediately.
  Poll incremental stdout/stderr with `job(job_id, cursor=..., wait=...)` or
  cancel the whole process group with `job(job_id, action="cancel")`.  Output
  is retained up to 1 MiB per stream per job (`lost_bytes` reports dropped
  output); each poll returns at most 64 KiB per stream.
- **Non-interactive stdin** -- the child gets `/dev/null`, so it cannot consume
  the caller's stdin (important when the server uses MCP stdio transport)
- **Timeout** -- configurable positive wall-clock timeout that kills the whole process tree
  (the shell *and* whatever it started, with a SIGTERM grace period) and raises
  `CommandTimeoutError`. A descendant that leaves the session (`setsid`) is outside the process
  group and is not killed; its partial output is still returned on the error
- **Working directory** -- optional `cwd` parameter with existence validation
- **Command-position anchoring** -- patterns for `mkfs`, `dd`, `su`, `chmod`,
  `chown`, `shutdown`/`reboot`/`halt`/`poweroff`, `kill`, `git push --force`,
  etc. only match the invoked command, so `echo 'reboot'` or
  `git commit -m 'mkfs /dev/sda1'` is allowed. Device redirects and
  pipe-to-shell are checked outside quotes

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

[toolregistry-hub](https://github.com/Oaklight/toolregistry-hub) depends on the released `bashtool` package through its optional extra (the Hub attaches tool metadata itself; the package stays dependency-free). The optional `server.py` is never imported by the Hub — it is only used by the standalone `bashtool-server` entry point.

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

### Background execution

```python
from bashtool import BashTool

tool = BashTool()
handle = tool.execute("make build", background=True)
# handle == {"job_id": "...", "running": True}

out, cursor = "", None
while True:
    result = tool.job(handle["job_id"], cursor=cursor, wait=10)
    out += result["stdout"]
    cursor = result["cursor"]
    if not result["running"] and not result["stdout"] and not result["stderr"]:
        break

# Or stop the whole process group:
# tool.job(handle["job_id"], action="cancel")
```

Jobs started on an instance belong to that instance.  Jobs started via the
class-level call `BashTool.execute(..., background=True)` are controlled with
`BashTool.job(...)`.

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

### `BashTool(unsafe=None, *, allow_shell=True, allow_unsafe_shell=True, allowed_commands=None)`

Create a tool instance.

- `unsafe`: `None` (default) — follow `BASHTOOL_UNSAFE`; `True` — disable the
  deny-list for this instance; `False` — enforce the deny-list even if the env
  is unsafe.
- `allow_shell`: when `False`, raw shell calls (`execute`) raise
  `CommandNotAllowedError`; structured `execute_command` stays available.
- `allow_unsafe_shell`: when `False`, any call that would run with unsafe mode
  enabled raises `CommandNotAllowedError`.
- `allowed_commands`: executable allowlist for `execute_command`; defaults to
  `DEFAULT_ALLOWED_COMMANDS`.

These are call-time capability gates: the tool remains registered and
advertised, but refused calls raise `CommandNotAllowedError` with the reason.

```python
tool = BashTool(unsafe=True)  # use in toolregistry-hub via tools.yaml kwargs: {unsafe: true}
structured = BashTool(allow_shell=False, allowed_commands=["git", "rg"])
```

### `BashTool.execute(command, timeout=120, cwd=None, background=False) -> dict`

Execute a shell command and return its output.

- **command** (`str`): Shell command string.
- **timeout** (`int`): Positive max seconds before kill. Default 120. Zero,
  negative, and non-numeric values raise `ValueError` before the process starts.
- **cwd** (`str | None`): Working directory. Default: current process cwd.
- **background** (`bool`): When `True`, start asynchronously and return
  `{"job_id": "...", "running": True}` immediately; poll or cancel with `job()`.

Returns `dict` with keys: `stdout`, `stderr`, `exit_code`, `timed_out` (`timed_out` is
always `False` on a returned dict -- a timeout raises instead), or the job
handle dict when `background=True`.

Raises `ValueError` if the command matches a dangerous pattern or `timeout` is not
positive, `FileNotFoundError` if `cwd` doesn't exist, `RuntimeError` when the
background job limit is reached, and `CommandTimeoutError` when a foreground
timeout expires (background timeouts are reported by `job()` instead). The
timeout error carries the partial `stdout` / `stderr` written before the kill,
plus `exit_code == -1` and `to_dict()` for callers that want the old result
shape:

```python
try:
    result = BashTool.execute("sleep 10", timeout=1)
except CommandTimeoutError as exc:
    print(exc.stdout, exc.exit_code, exc.to_dict())
```

### `BashTool.execute_command(argv, timeout=120, cwd=None, background=False) -> dict`

Structured argv tier: runs `subprocess.Popen(argv, shell=False)` after checking
that the executable basename is in the allowlist and that the joined command
passes the deny-list (unless unsafe mode is enabled). Returns the same result
dict as `execute`, or the job handle dict when `background=True`.

Raises `CommandNotAllowedError` when `argv[0]` is not allowed, `TypeError` for
a string or non-string arguments, `ValueError` for an empty sequence, a denied
command pattern, or a non-positive `timeout`, `FileNotFoundError` for a missing
`cwd`, `RuntimeError` when the background job limit is reached, and
`CommandTimeoutError` on a foreground timeout.

```python
tool = BashTool(allowed_commands=["echo", "printf"])
tool.execute_command(["echo", "a; echo b"])  # literal; shell is not invoked
```

Both tiers drain stdout/stderr while reading and keep at most
`MAX_OUTPUT_BYTES + 1` bytes per stream, so a command writing megabytes cannot
exhaust memory.

### `BashTool.job(job_id, action="poll", cursor=None, wait=0) -> dict`

Poll or cancel a background job started with `background=True`.

- **job_id** (`str`): Handle returned by `background=True`.
- **action** (`str`): `"poll"` (default) returns new stdout/stderr; `"cancel"`
  terminates the whole process group and returns the final snapshot.
- **cursor** (`str | None`): Cursor returned by the previous poll; omit on the
  first poll. Passing a malformed or future cursor raises `ValueError`.
- **wait** (`float`): Seconds to block for new output or completion (capped at
  30). Negative or non-finite values raise `ValueError`.

Returns `dict` with `job_id`, `stdout`, `stderr`, `cursor`, `running`, and once
finished `exit_code` (`-1` for timeout or cancellation), plus `timed_out` or
`cancelled` when applicable.  A single poll returns at most `MAX_OUTPUT_BYTES`
(64 KiB) per stream, so after `running` becomes `False` keep polling with the
last cursor until both `stdout` and `stderr` are empty to drain any remaining
buffered output.  Each job retains at most 1 MiB per stream; when older output
was dropped, `lost_bytes` reports how many bytes were skipped.  Per `BashTool`
instance at most 16 jobs may run at once and 32 finished jobs are kept (oldest
evicted first).

Raises `JobNotFoundError` for an unknown, expired, or foreign `job_id`, and
`ValueError` for invalid `action`, `cursor`, or `wait`.

### `JobNotFoundError`

Raised by `job()` when a `job_id` is unknown, expired, or belongs to another
tool instance. Subclasses `KeyError`.

### `CommandTimeoutError`

Raised when a command exceeds its timeout. Subclasses `TimeoutError`; fields:
`command`, `timeout`, `stdout`, `stderr`, `exit_code` (`-1`), `timed_out` (`True`),
and `to_dict()`.

### `CommandNotAllowedError`

Raised when a call is refused by `allow_shell=False`,
`allow_unsafe_shell=False`, or the `execute_command` allowlist. Subclasses
`PermissionError`.

### `DEFAULT_ALLOWED_COMMANDS`

Default `frozenset[str]` of executable names accepted by `execute_command`.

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
bashtool-server gateway --host 0.0.0.0 --port 8000       # OpenAPI + MCP + SSE in one process
bashtool-server openapi --host 0.0.0.0 --port 8000       # REST only
bashtool-server mcp --transport sse --unsafe             # MCP via SSE, deny-list disabled
bashtool-server gateway --no-shell --allowed-command echo # structured tier only
bashtool-server gateway --no-unsafe-shell                 # refuse unsafe-mode calls
```

The command line comes from `toolregistry-server`: `openapi`, `mcp`, `gateway`,
`local-hub`, `hub-shim` and `keys` all work, including gateway authentication
(`--tokens`, `--keys-db`) and the admin panel (`gateway --admin
--admin-token-file`). The bashtool capability flags are accepted by `openapi`,
`mcp` and `gateway`.

Or programmatically:

```python
from bashtool.server import create_registry, BashToolApp

registry = create_registry(
    unsafe=True,
    allow_shell=False,
    allow_unsafe_shell=False,
    allowed_commands=["echo", "git"],
)
app = BashToolApp(unsafe=True, allow_shell=False)
app.serve_openapi(host="127.0.0.1", port=8000)
```

The server registers three agent-facing tools in namespace `bash`:
`bash-execute`, `bash-execute_command`, and `bash-job` (poll/cancel).  Each is
deferred with `defer=True`, `locality="local"`, and a `search_hint`, and is
tagged `destructive` and `privileged` so the `remote` profile filters it out.

Core stays `dependencies=[]`; server deps are only under `bashtool[server]`.

### Docker

Docker Hub image: [`oaklight/bashtool`](https://hub.docker.com/r/oaklight/bashtool).

The image is built on `oaklight/toolregistry-server` and installs only
`bashtool`. The `docker/` directory contains the `Dockerfile`, a `compose.yaml`
that runs the single gateway process, and `.env.sample`:

```sh
cd docker
cp .env.sample .env   # set API_BEARER_TOKEN
docker compose up -d
```

See [docker/README_en.md](docker/README_en.md) for endpoints, direct
`docker run` commands, and security notes.

## Development

```sh
pip install -e ".[dev]"
pytest tests/ -q                 # 362 tests; server tests skip without server deps
pip install -e ".[server]"       # enable the server tests
```

Release is by tag (`v*`) through the `release.yml` workflow: verify version, tag, build, publish to PyPI, publish the Docker Hub image, create a GitHub release. The workflow cancels the run when the trigger version does not match `__version__`.

## Changelog

See [CHANGELOG.md](CHANGELOG.md) — history carried over from toolregistry-hub plus this package's own releases.

## License

MIT. Bashtool does not collect telemetry.
