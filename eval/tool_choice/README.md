# Filewright vs Bashtool tool-choice evaluation

Reproducible harness, task suite, evidence, and report comparing the filewright
file tools with the bashtool command tools across seven models served by the
local Rosetta gateway.

## Layout

- `extract_schemas.py` — builds `tool_schemas.json` from the actual filewright
  (`/home/pding/projects/filecraft/src`) and bashtool (`src/`) repositories.
- `tool_schemas.json` — generated tool names, descriptions, and JSON schemas.
- `tasks.py` — 5 file-edit and 3 command-execution tasks with deterministic
  workspace fixtures and checkers.
- `harness.py` — gateway client (reads credentials at runtime from
  `~/.claude/settings.rosetta.json`), real tool execution, per-cell metrics.
- `run.py` — CLI: `schemas`, `probe`, `run`, `analyze`.
- `reeval.py` — re-runs checkers on saved cell workspaces without re-calling models.
- `make_report.py` — renders `REPORT.md` from probe + cell evidence.
- `results/probe.json` — model accessibility probe.
- `results/smoke/` — 2 tasks x 2 models smoke run.
- `results/full/` — 7 models x 8 tasks feasible-subset run (56 cells).
- `results/summary.json` — aggregated metrics.
- `REPORT.md` — results and limitations.

## Reproduce

```sh
cd eval/tool_choice
python3 run.py schemas
python3 run.py probe --models all --out results/probe.json
python3 run.py run --phase smoke --out results/smoke \
  --work-root /tmp/toolchoice-eval-workspaces/smoke --concurrency 4
python3 run.py run --phase full --models all --tasks all --out results/full \
  --work-root /tmp/toolchoice-eval-workspaces/full --concurrency 10
python3 reeval.py --dirs results/smoke results/full
python3 run.py analyze --dirs results/full --out results/summary.json
python3 make_report.py --dirs results/full --smoke results/smoke --out REPORT.md
```

The harness reads the gateway URL and API key from the user's existing Claude
settings at runtime; no credential is written to disk or printed.

## Notes

- Filewright is imported read-only from `/home/pding/projects/filecraft/src`
  (override with `FILEWRIGHT_SRC`). Bashtool is imported from this worktree's
  `src/` (override with `BASHTOOL_SRC`).
- `temperature` is not sent: the gateway hangs Claude models on `temperature=0.0`.
- Tool schemas for filewright come from ToolRegistry using the repo's
  `FileOps`/`FileReader`/`FileSearch`/`PathInfo` registrations. Bashtool uses
  `BashToolServer` (`bash-execute`, `bash-execute_command`); descriptions come
  from the repo README because the registered methods have no docstrings. The
  accidental `bash-wrapper` registration and registry meta-tools are excluded.
