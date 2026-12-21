"""Re-run task checkers against saved cell workspaces and final answers.

Used when a checker is corrected after a run; does not re-invoke models.
Updates cell JSON files in place (passed, diff_correct, check_details,
workspace_diff) and reports changed cells.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from tasks import TASK_BY_ID, evaluate  # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dirs", nargs="+", required=True)
    args = ap.parse_args()
    changed = 0
    total = 0
    for d in map(Path, args.dirs):
        for p in sorted((d / "cells").glob("*.json")):
            cell = json.loads(p.read_text())
            total += 1
            task = TASK_BY_ID[cell["task_id"]]
            ws = Path(cell["workspace"])
            if not ws.exists():
                print(f"skip (workspace missing): {p}")
                continue
            old = (cell["passed"], cell["diff_correct"])
            res = evaluate(task, ws, cell.get("final_answer", ""))
            cell["passed"] = bool(res["passed"])
            cell["diff_correct"] = bool(res["diff_correct"])
            cell["check_details"] = res["details"]
            cell["workspace_diff"] = res["workspace_diff"]
            if (cell["passed"], cell["diff_correct"]) != old:
                changed += 1
                print(
                    f"re-scored {cell['model']} / {cell['task_id']}: "
                    f"{old} -> {(cell['passed'], cell['diff_correct'])}"
                )
            p.write_text(json.dumps(cell, indent=2, ensure_ascii=False) + "\n")
    print(f"re-evaluated {total} cells, {changed} changed")


if __name__ == "__main__":
    main()
