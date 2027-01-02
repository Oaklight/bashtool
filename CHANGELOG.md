# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/),
and this project adheres to [Semantic Versioning](https://semver.org/).

## [Unreleased]

### Fixed

- **`bash-job` metadata**: the background job tool now declares
  `ToolTag.DESTRUCTIVE` and `ToolTag.PRIVILEGED` tags and
  `open_world_hint=False`, so the `remote` deployment profile disables it
  together with `bash-execute` and `bash-execute_command`.

### Changed

- **Server layer on toolregistry-server 0.13**: `bashtool-server` now uses
  `toolregistry_server.cli.CLI` with `openapi` / `mcp` / `gateway` / `keys`
  subcommands, so gateway authentication and the server admin panel
  (`gateway --admin --admin-token-file`) are available. The bashtool capability
  flags (`--unsafe`, `--no-shell`, `--no-unsafe-shell`, `--allowed-command`)
  are accepted by the serving subcommands. The old flat invocation
  (`bashtool-server --port 8000 --transport openapi`) is replaced by
  `bashtool-server openapi --port 8000` / `bashtool-server gateway`.
- **Dependencies**: `bashtool[server]` now requires
  `toolregistry>=0.24.0,<1.0.0` and `toolregistry-server>=0.13.0`.
- **Docker**: the image is built on `oaklight/toolregistry-server:0.13.0`
  and installs only `bashtool`; the default command is
  `bashtool-server gateway --host=0.0.0.0 --port=8000`. Compose runs one
  service on port 8000 instead of the three-service Caddy stack.

### Added

- Background execution: `execute(..., background=True)` and
  `execute_command(..., background=True)` return `{"job_id", "running"}`. The
  single `job(job_id, action="poll"|"cancel", cursor=None, wait=0)` method reads
  new stdout/stderr via an opaque cursor (at most 64 KiB per stream per poll;
  each job retains up to 1 MiB per stream and reports dropped bytes as
  `lost_bytes`) and cancels the whole process group. Jobs are per instance;
  class-level `BashTool.execute(..., background=True)` jobs are controlled with
  `BashTool.job(...)`. Each tool instance allows 16 running jobs and retains 32
  finished jobs. The deny-list and capability gates apply as for synchronous
  calls; unknown/expired job ids raise `JobNotFoundError`.
- Bounded output capture: stdout/stderr are drained by daemon reader threads and
  capped at `MAX_OUTPUT_BYTES + 1` bytes per stream while reading, so large
  output no longer buffers fully in memory before truncation.
- Structured argv tier `BashTool.execute_command(argv, timeout=120, cwd=None)`:
  runs with `shell=False` behind an executable allowlist
  (`DEFAULT_ALLOWED_COMMANDS`, override with `allowed_commands=...`). The
  deny-list still applies unless unsafe mode is enabled.
- Call-time capability gates on `BashTool`: `allow_shell=False` refuses raw
  shell calls while keeping `execute_command`; `allow_unsafe_shell=False`
  refuses calls that would run in unsafe mode. Refusals raise
  `CommandNotAllowedError` (`PermissionError`) while the tool stays registered.
- Server layer exposes `bash-execute_command` and passes `allow_shell`,
  `allow_unsafe_shell`, and `allowed_commands` from `create_registry` /
  `BashToolApp`; CLI adds `--no-shell`, `--no-unsafe-shell`, and repeatable
  `--allowed-command`.
- `docker/` deployment directory with `Dockerfile`, `compose.yaml` (OpenAPI,
  MCP streamable HTTP, and MCP SSE behind a Caddy gateway with basic-auth
  admin routes), `.env.sample`, `Makefile`, and bilingual READMEs. Docker
  images publish to Docker Hub (`oaklight/bashtool`) instead of GHCR.
- Optional `--admin-port` / `admin_port` on `bashtool-server` / `BashToolApp`
  to enable the core admin panel.

### Fixed

- Child processes now get `stdin=/dev/null`.  Previously they inherited the
  server's stdin, so a command such as `cat` or `read` could consume MCP stdio
  protocol messages and corrupt the transport.
- Command-position deny-list patterns are anchored to the invoked command.
  `echo 'reboot'`, `git commit -m 'mkfs /dev/sda1'`, `echo '> /dev/sda'` and
  similar argument text are no longer refused, while `env -i reboot`,
  `mkfs.ext4 /dev/sda1`, `echo x > /dev/sda`, and pipeline forms such as
  `curl … | tee … | bash` remain blocked.  Device-redirect and
  pipe-to-shell checks are quote-aware.
- `execute()` / `execute_command()` reject a non-positive, non-numeric, or
  non-finite `timeout` with `ValueError` before spawning (foreground or
  background), instead of killing a healthy command immediately or reporting
  `timed out after -1s`. `job(wait=...)` similarly rejects negative or
  non-finite waits, and non-string cursors raise `ValueError`.
- Background job lifecycle hardening: a watcher exception always marks the job
  finished instead of leaving it stuck `running`; a timeout/cancel race reports
  whichever event happened first (including cancel racing a normal exit, which
  keeps the real exit code); the running-job limit is enforced before spawning;
  a cursor beyond current output is rejected before waiting; and job-limit
  rejection no longer holds the job-table lock while cleaning up.
- An empty `cwd` now raises a descriptive `FileNotFoundError` instead of the
  raw `Popen` `[Errno 2]`.
- The standalone server no longer advertises the inherited
  `validate_command` helper as a tool (`bash-wrapper`).  Only
  `bash-execute`, `bash-execute_command`, and `bash-job` are registered, with
  agent-facing descriptions, `search_hint`, `locality="local"`, and
  `defer=True` discovery metadata (including background/job parameter docs).
  Direct registration of a `BashTool` instance also uses stable method names
  (`bash-execute`, `bash-execute_command`, `bash-validate_command`,
  `bash-job`) instead of colliding wrapper names.
- Release and test-release workflows now verify the trigger version against
  `__version__` and cancel the run on mismatch.
- Malformed `execute_command` input is rejected up front: string-like argv,
  mappings/sets, `None`, empty executable names, and embedded NUL bytes raise
  `TypeError`/`ValueError` before spawning a process.
- `BashTool(allowed_commands=...)` rejects a bare string or non-string entries
  instead of silently iterating characters.
- `bashtool.server.create_app()` is now defined in the server-enabled branch,
  matching the declared `__all__` export.

## [0.4.0] - 2026-12-17

### Added

- Thin optional server layer (`bashtool[server]`): `src/bashtool/server.py`
  exposes `BashTool` over OpenAPI/MCP via `toolregistry-server`, with
  `BashToolServer`, `create_registry`, `BashToolApp`, and the `bashtool-server`
  CLI. Core keeps `dependencies = []`; server deps remain opt-in.
- Docker image build/publish workflow (GHCR `oaklight/bashtool`) and
  `Dockerfile` running the standalone server with `[server]` installed.
- Instance-level `BashTool(unsafe=True|False|None)` control and per-instance
  warn-once for the deny-list override.

### Changed

- `__version__` moved to `src/bashtool/__init__.py`.

## [0.3.3] - 2026-10-22

### Fixed

- `rm` targets are judged structurally instead of by absolute-path shape, so routine cleanup
  such as `rm -rf /tmp/build` or `rm -rf /srv/app/cache` is allowed again (#6). Protected
  targets are the root; the system directory names themselves (`/etc`, `/var`, `/home`, …);
  the trees that cannot be reinstalled (`/bin`, `/sbin`, `/lib*`, `/usr/bin`, `/usr/lib*`,
  `/boot`, `/dev`, `/proc`, `/sys`, `/var/lib`, `/etc/ssh`, `/etc/sudoers`, `/etc/systemd`);
  `$HOME`/`~`/`${HOME}` and anything under `/home/` or `/root/`; `.`, `..` and any target made
  only of parent segments (`../..`); and wildcard sweeps over any of those. Application
  subtrees stay deletable (`/etc/nginx/cache`, `/opt/app/out`, `/var/log/app/*`,
  `/var/tmp/cache`, `/tmp/*`). Only recursive-and-force deletion is refused, as before.
- Spellings the kernel and the shell treat as those paths are normalised before judging:
  `//etc` and `//` (a run of slashes is collapsed), trailing slashes (`./`, `../`, `.//`),
  and glob/brace forms whose first component is expanded by the shell (`/et?`, `/et[c]`,
  `/tm?`, `/{etc,usr}`). All of these were allowed by the first version of this rewrite,
  and `//etc` was additionally blocked by 0.3.2.
- A command substitution body is now validated as a command of its own
  (`$(rm -rf /)`, `` `rm -rf /` ``, `X=$(rm -rf /)`), which the structural `rm` check could
  not see because `shlex` does not tokenise it. Text inside single quotes is still ignored.
- Command separators are recognised only outside quotes: `;`, `&`, `&&`, `||`, `|` and a
  newline now end a command, so `echo hi & rm -rf /` and `echo hi` followed by a newline and
  `rm -rf /` are both caught, while a quoted multi-line commit message containing the same
  text stays allowed. Command-like text after a single `&` and after a newline was previously
  inspected as one segment and missed.
- Clustered shell short flags are unwrapped: `bash -lc 'rm -rf /'` and `sh -ec 'rm -rf /'`
  are now blocked like `bash -c '…'`. Only a token starting with a single `-` that contains
  `c` is treated as the shell's `-c`.
- Compound statements no longer hide the command word: leading group characters (`(`, `{`,
  `!`) are stripped from a segment and the shell keywords that can precede a command
  (`then`, `do`, `else`, `elif`, `if`, `while`, `until`, `fi`, `done`, `esac`, `!`) are
  skipped, so `( rm -rf / )`, `{ rm -rf /; }`, `if …; then rm -rf /; fi`,
  `while …; do rm -rf /; done`, `! rm -rf /`, `echo hi && (rm -rf /)` and
  `sh -c '{ rm -rf /; }'` are blocked. `{}` inside a `find -exec` payload is untouched
  because only edge characters are stripped.
- Case statements and function definitions no longer hide their bodies: a leading
  `name()` header is removed, and a `case <word> in` header plus each arm's `pattern)`
  prefix, so `case x in a) rm -rf /;; esac` and `f() { rm -rf /; }` are blocked.
- Backslash-newline continuations are joined before the command is tokenised, so
  `rm -rf` followed by a continuation and `/` is judged as `rm -rf /`.
- GNU long options are matched by unique prefix, so `rm --rec -f`, `rm --recur -f` and
  `rm --f -r` are treated like `rm --recursive --force`, including with
  `--no-preserve-root`.
- `find -exec` payloads are unwrapped before the `rm` check, so
  `find / -exec sudo -u root rm -rf {} +` and `find / -exec env -i rm -rf {} +` are blocked,
  and a shell payload inside `-exec` (`find . -exec sh -c 'rm -rf /' +`) is validated
  recursively.
- `xargs rm -rf` without operands is blocked: the wrapper supplies whatever the pipeline
  produced (`find / | xargs rm -rf`), so the call has no safe reading.
- Dangerous-looking text inside a quoted argument no longer trips the deny list, because `rm`
  is only inspected in command position. `echo 'rm -rf /'` and commit messages mentioning
  `exec` run normally.

### Changed

- `busybox` and `toybox` joined the wrapper set, so `busybox rm -rf /` is unwrapped and judged
  like `rm -rf /`.

### Known limits

- Relative spellings of a protected tree (`rm -rf usr/lib`, `rm -rf home/user`) are not
  blocked, because the deny list has no working directory to resolve them against. Pass an
  absolute path to have it judged.
- A target whose protected-ness depends on runtime values (`rm -rf "$VAR"`) cannot be
  resolved statically and is allowed; so is `{}` outside a `find -exec` payload.

## [0.3.2] - 2026-10-22

### Fixed

- The SIGTERM grace period now watches the whole process group instead of the shell. With
  `shell=True` the shell exits on SIGTERM immediately, so the old loop ended after ~20 ms and
  SIGKILLed children that were still cleaning up in their TERM handler (#10).
- When a descendant leaves the session (`setsid`, a daemonising server) it keeps the stdout pipe
  open. The recovery wait is now 1 second instead of 5, and output captured before the deadline is
  kept rather than replaced with `""`. In text mode the timeout path hands that output back as
  bytes; it is decoded now. Such a descendant cannot be killed with the process-group signal —
  documented rather than silently waited on.

## [0.3.1] - 2026-10-22

### Fixed

- `eval` and `exec` are only blocked when they are the invoked command. The previous unanchored
  patterns refused routine work such as `find . -exec wc -l {} +`, `grep -rn eval src/` and
  `echo done > eval.txt`.
- `rm` flags are normalised before the dangerous-delete check, so separated and long-form
  spellings are treated like the clustered one: `rm -r -f /x`, `rm -f -r /x`,
  `rm --recursive --force /x` and `rm -Rf /x` are now blocked alongside `rm -rf /x`.
  Recursive deletes of local paths (`rm -rf ./build`) remain allowed.
- Command segments are now split on a single `|` as the comment always claimed, so per-segment
  checks also see the right-hand side of a pipe (for example `echo ok | rm -rf /x`).
- The fork bomb check moved to a whole-command pass, so splitting on `|` cannot tear it apart.
- `find -exec` / `-execdir` payloads are validated as commands of their own, and a `{}` target
  counts as protected when recursive and force are combined. This restores blocking of
  `find / -exec rm -rf {} +`, which the anchored `exec` pattern would otherwise have missed.
- Wrapper chains are parsed before the command word is judged: `sudo -u root rm -r -f /x`,
  `env -i rm …`, `nice -n 5 rm …`, `timeout 5 rm …` and `xargs rm …` are blocked, as are
  `env exec …`, `nohup exec …` and `time exec …`.
- Shell `-c` payloads are validated recursively (bounded to four levels), so
  `sh -c 'rm -r -f /x'` and `bash -c 'exec …'` are blocked; previously only the clustered
  spelling was caught, by the old `rm` regex.
- `--recursive=false` (and other false spellings) no longer counts as recursive.

Known limit, unchanged: an interpreter's `-c` payload (`python -c …`) is not parsed, and
`sh -c` recursion stops at four levels. The deny list is a speed bump, not a sandbox.

## [0.3.0] - 2026-10-22

### Changed

- **Breaking:** `BashTool.execute()` now raises `CommandTimeoutError` on timeout instead of
  returning `{"timed_out": True, "exit_code": -1}` alongside successful results. A killed
  command is a failure, and returning it as data let MCP hosts report `isError: false` so a
  model reasoned from empty output. The exception subclasses `TimeoutError` and carries
  `command`, `timeout`, `stdout`, `stderr`, `exit_code` (`-1`), `timed_out` (`True`) and
  `to_dict()` for callers that want the previous shape.
- Commands now run in their own session (`start_new_session=True`) and a timeout kills the
  whole process group (SIGTERM, then SIGKILL after a grace period). Previously only the
  `shell=True` child was killed, leaving background children such as `sleep 300 &` running.
- Partial output written before the kill is preserved on the exception instead of being
  discarded.

## [0.2.0] - 2026-08-04

### Added

- `BASHTOOL_UNSAFE` environment variable to disable deny-list validation for trusted deployment environments
- `sudo` commands (e.g., `sudo apt update`) now pass validation — `sudo` is a permission mechanism, not a destructive operation. Dangerous commands like `sudo rm -rf /` are still caught by their own patterns

### Changed

- `UNSAFE_MODE` module-level constant replaced with dynamic `_is_unsafe_mode()` check — reads the environment variable on each `validate_command()` call instead of once at import time
- Warn-once semantics preserved: stderr warning printed only on first unsafe-mode invocation

### Removed

- **Breaking:** `UNSAFE_MODE` removed from public API (`__init__.py` re-exports). Use the `BASHTOOL_UNSAFE` environment variable directly

## [0.1.0] - 2026-06-25

### Added

- Initial release: `BashTool.execute()` for shell command execution via `subprocess.run`
- Static deny-list validation with 17 regex patterns covering destructive filesystem ops, privilege escalation, code injection, fork bombs, git destructive operations, and system control commands
- Pipe-to-shell detection (`curl ... | bash`)
- Shell operator splitting (`&&`, `||`, `;`) for per-segment validation
- Output truncation at 64 KB to prevent memory exhaustion
- Zero external dependencies — Python standard library only
- `__init__.py` re-export facade for git submodule usage

[0.2.0]: https://github.com/Oaklight/bashtool/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/Oaklight/bashtool/releases/tag/v0.1.0
