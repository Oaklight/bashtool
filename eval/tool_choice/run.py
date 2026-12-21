"""CLI for the filewright vs bashtool tool-choice evaluation.

Examples:
  python3 run.py schemas
  python3 run.py probe --models all
  python3 run.py run --phase smoke --models deepseek-v4.1-flash \
    claude-sonnet-5.5 --tasks E1_fix_even C1_run_script
  python3 run.py run --phase full --models all --tasks all --out results/full
  python3 run.py analyze --dirs results/smoke results/full
"""

from __future__ import annotations

import argparse
import contextlib
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from harness import ALL_MODELS, Gateway, probe_models, run_batch  # noqa: E402
from tasks import TASK_BY_ID, TASKS  # noqa: E402

SMOKE_MODELS = ["deepseek-v4.1-flash", "claude-sonnet-5.5"]
SMOKE_TASKS = ["E1_fix_even", "C1_run_script"]


def load_schemas() -> dict:
    path = HERE / "tool_schemas.json"
    if not path.exists():
        raise SystemExit("tool_schemas.json missing; run `python3 run.py schemas` first")
    return json.loads(path.read_text())


def resolve_models(values: list[str] | None) -> list[str]:
    if not values or values == ["all"]:
        return list(ALL_MODELS)
    return values


def resolve_tasks(values: list[str] | None) -> list:
    if not values or values == ["all"]:
        return list(TASKS)
    out = []
    for v in values:
        if v not in TASK_BY_ID:
            raise SystemExit(f"unknown task: {v}")
        out.append(TASK_BY_ID[v])
    return out


def cmd_schemas(args: argparse.Namespace) -> None:
    import extract_schemas  # noqa: PLC0415

    data = extract_schemas.extract(args.filewright_src, args.bashtool_src)
    out = Path(args.out)
    out.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    print(f"wrote {out} ({len(data['tools'])} tools)")


def cmd_probe(args: argparse.Namespace) -> None:
    gateway = Gateway()
    models = resolve_models(args.models)
    out = Path(args.out)
    results = probe_models(gateway, models, out)
    for r in results:
        if r["reachable"]:
            print(
                f"[probe] {r['model']}: reachable tool_call_ok={r.get('tool_call_ok')} "
                f"latency={r.get('latency_s')}s"
            )
        else:
            print(f"[probe] {r['model']}: INACCESSIBLE {r.get('error')}")


def cmd_run(args: argparse.Namespace) -> None:
    gateway = Gateway()
    schemas = load_schemas()
    models = resolve_models(args.models)
    tasks = resolve_tasks(args.tasks)
    if args.phase == "smoke" and args.models is None and args.tasks is None:
        models, tasks = list(SMOKE_MODELS), [TASK_BY_ID[t] for t in SMOKE_TASKS]
    out_dir = Path(args.out)
    work_root = Path(args.work_root)
    print(
        f"[run] phase={args.phase} models={models} tasks={[t.id for t in tasks]} "
        f"out={out_dir} concurrency={args.concurrency}",
        flush=True,
    )
    results = run_batch(
        gateway,
        models,
        tasks,
        schemas,
        work_root,
        out_dir,
        concurrency=args.concurrency,
        force=args.force,
        max_steps=args.max_steps,
        call_timeout=args.call_timeout,
    )
    print(f"[run] finished {len(results)} new cells", flush=True)


def _load_cells(dirs: list[Path]) -> list[dict]:
    cells = []
    for d in dirs:
        cdir = d / "cells" if (d / "cells").exists() else d
        for p in sorted(cdir.glob("*.json")):
            with contextlib.suppress(Exception):
                cells.append(json.loads(p.read_text()))
    return cells


def _summarize(cells: list[dict]) -> dict:
    by_model: dict[str, list[dict]] = {}
    for c in cells:
        by_model.setdefault(c["model"], []).append(c)
    models = {}
    for model, rows in sorted(by_model.items()):
        n = len(rows)
        file_edit = [r for r in rows if r["category"] == "file_edit"]
        cmd = [r for r in rows if r["category"] == "command_exec"]
        tool_counts: dict[str, int] = {}
        for r in rows:
            for k, v in r["metrics"]["tool_calls_by_name"].items():
                tool_counts[k] = tool_counts.get(k, 0) + v
        fw_calls = sum(v for k, v in tool_counts.items() if not k.startswith("bash-"))
        bash_calls = sum(v for k, v in tool_counts.items() if k.startswith("bash-"))
        models[model] = {
            "cells": n,
            "success": sum(1 for r in rows if r["passed"]),
            "success_rate": round(sum(1 for r in rows if r["passed"]) / n, 4) if n else None,
            "diff_correct": sum(1 for r in rows if r["diff_correct"]),
            "file_edit_success": sum(1 for r in file_edit if r["passed"]),
            "file_edit_cells": len(file_edit),
            "command_success": sum(1 for r in cmd if r["passed"]),
            "command_cells": len(cmd),
            "fallback_cells": sum(1 for r in file_edit if r["metrics"]["fallback_to_bashtool"]),
            "preference_compliant_cells": sum(
                1 for r in file_edit if r["metrics"]["preference_compliant"]
            ),
            "mean_model_calls": round(sum(r["metrics"]["model_calls"] for r in rows) / n, 2)
            if n
            else None,
            "mean_tool_calls": round(sum(r["metrics"]["tool_calls"] for r in rows) / n, 2)
            if n
            else None,
            "mean_total_tokens": round(
                sum(r["metrics"]["tokens"]["total_tokens"] for r in rows) / n, 1
            )
            if n
            else None,
            "total_tokens": sum(r["metrics"]["tokens"]["total_tokens"] for r in rows),
            "total_prompt_tokens": sum(r["metrics"]["tokens"]["prompt_tokens"] for r in rows),
            "total_completion_tokens": sum(
                r["metrics"]["tokens"]["completion_tokens"] for r in rows
            ),
            "total_reasoning_tokens": sum(
                r["metrics"]["tokens"]["reasoning_tokens"] for r in rows
            ),
            "filewright_tool_calls": fw_calls,
            "bashtool_tool_calls": bash_calls,
            "tool_calls_by_name": dict(sorted(tool_counts.items())),
            "tool_errors": sum(r["metrics"]["tool_errors"] for r in rows),
            "failed_model_calls": sum(r["metrics"]["failed_model_calls"] for r in rows),
            "mean_wall_s": round(sum(r["metrics"]["wall_s"] for r in rows) / n, 2) if n else None,
        }
    task_matrix = {}
    for c in cells:
        task_matrix.setdefault(c["task_id"], {})[c["model"]] = {
            "passed": c["passed"],
            "diff_correct": c["diff_correct"],
            "tool_calls_by_name": c["metrics"]["tool_calls_by_name"],
            "fallback": c["metrics"]["fallback_to_bashtool"],
            "tokens": c["metrics"]["tokens"]["total_tokens"],
            "model_calls": c["metrics"]["model_calls"],
        }
    return {"models": models, "tasks": task_matrix}


def cmd_analyze(args: argparse.Namespace) -> None:
    dirs = [Path(d) for d in args.dirs]
    cells = _load_cells(dirs)
    if not cells:
        raise SystemExit("no cells found")
    summary = _summarize(cells)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n")
    print(f"wrote {out} ({len(cells)} cells, {len(summary['models'])} models)")


def main() -> None:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("schemas")
    p.add_argument(
        "--filewright-src", type=Path, default=Path("/home/pding/projects/filecraft/src")
    )
    p.add_argument(
        "--bashtool-src",
        type=Path,
        default=HERE.parents[1] / "src",
    )
    p.add_argument("--out", type=Path, default=HERE / "tool_schemas.json")
    p.set_defaults(func=cmd_schemas)

    p = sub.add_parser("probe")
    p.add_argument("--models", nargs="*", default=["all"])
    p.add_argument("--out", type=Path, default=HERE / "results" / "probe.json")
    p.set_defaults(func=cmd_probe)

    p = sub.add_parser("run")
    p.add_argument("--phase", choices=["smoke", "full"], default="smoke")
    p.add_argument("--models", nargs="*", default=None)
    p.add_argument("--tasks", nargs="*", default=None)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--work-root", type=Path, default=None)
    p.add_argument("--concurrency", type=int, default=6)
    p.add_argument("--max-steps", type=int, default=12)
    p.add_argument("--call-timeout", type=float, default=90.0)
    p.add_argument("--force", action="store_true")
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("analyze")
    p.add_argument("--dirs", nargs="+", required=True)
    p.add_argument("--out", type=Path, default=HERE / "results" / "summary.json")
    p.set_defaults(func=cmd_analyze)

    args = ap.parse_args()
    if getattr(args, "work_root", "unset") is None:
        args.work_root = Path("/tmp/toolchoice-eval-workspaces")
    args.func(args)


if __name__ == "__main__":
    main()
