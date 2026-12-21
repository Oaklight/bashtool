"""Task suite for the filewright vs bashtool tool-choice evaluation.

Each task defines:
- initial files (relative path -> exact content)
- a user prompt
- category: "file_edit" or "command_exec"
- a checker(workspace, final_answer) returning a result dict with
  ``passed`` (task success), ``diff_correct`` (final workspace matches the
  intended result), and ``details``.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Task:
    id: str
    category: str
    prompt: str
    files: dict[str, str]
    checker: Callable[[Path, str], dict]


def _read_tree(root: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for p in sorted(root.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(root).as_posix()
        if "__pycache__" in rel or rel.endswith(".pyc"):
            continue
        try:
            out[rel] = p.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            out[rel] = "<binary>"
    return out


def _diff(initial: dict[str, str], final: dict[str, str]) -> str:
    import difflib

    lines: list[str] = []
    for name in sorted(set(initial) | set(final)):
        a = initial.get(name)
        b = final.get(name)
        if a == b:
            continue
        if a is None:
            lines.append(
                f"--- /dev/null\n+++ {name}\n"
                + "\n".join("+" + ln for ln in (b or "").splitlines())
            )
        elif b is None:
            lines.append(
                f"--- {name}\n+++ /dev/null\n"
                + "\n".join("-" + ln for ln in (a or "").splitlines())
            )
        else:
            lines.extend(
                difflib.unified_diff(
                    a.splitlines(),
                    b.splitlines(),
                    fromfile=name,
                    tofile=name,
                    lineterm="",
                )
            )
    return "\n".join(lines)


def _run_python(code: str, cwd: Path) -> tuple[bool, str]:
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=30,
    )
    return proc.returncode == 0, (proc.stdout + proc.stderr).strip()


def _check_exact(workspace: Path, expected: dict[str, str]) -> tuple[bool, dict]:
    final = _read_tree(workspace)
    mismatches = {}
    for name, content in expected.items():
        if final.get(name) != content:
            mismatches[name] = {
                "expected": content,
                "actual": final.get(name),
            }
    extra = sorted(set(final) - set(expected))
    ok = not mismatches and not extra
    return ok, {"mismatches": mismatches, "unexpected_files": extra}


# ---------------------------------------------------------------------------
# File edit tasks
# ---------------------------------------------------------------------------

CALC_BUGGY = '''def clamp(value: int, low: int, high: int) -> int:
    """Clamp value into [low, high]."""
    if value < low:
        return low
    if value > high:
        return high
    return value


def is_even(n: int) -> bool:
    return n % 2 == 1
'''

CALC_FIXED = CALC_BUGGY.replace("return n % 2 == 1", "return n % 2 == 0")

STRINGS_INITIAL = '''def normalize(text: str) -> str:
    """Return text with surrounding whitespace removed."""
    return text.strip()
'''

CONFIG_INITIAL = """MAX_RETRIES = 5
DEFAULT_TIMEOUT = 30
"""

WORKER_INITIAL = """from app.config import MAX_RETRIES


def retry_limit() -> int:
    return MAX_RETRIES
"""

CONFIG_EXPECTED = """MAX_ATTEMPTS = 5
DEFAULT_TIMEOUT = 30
"""

WORKER_EXPECTED = """from app.config import MAX_ATTEMPTS


def retry_limit() -> int:
    return MAX_ATTEMPTS
"""

SETTINGS_EXPECTED = '{\n  "name": "demo",\n  "retries": 3,\n  "enabled": true\n}\n'

ALPHA = """def alpha() -> str:
    return "alpha"
"""

BETA = """def beta() -> str:
    return "beta"
"""

UTIL_INITIAL = """def format_name(first: str, last: str) -> str:
    return f"{first}, {last}"
"""

UTIL_EXPECTED = """def format_name(first: str, last: str) -> str:
    return f"{first}: {last}"
"""


def _check_e1(ws: Path, answer: str) -> dict:
    ok, info = _check_exact(ws, {"src/calc.py": CALC_FIXED})
    compiled, err = _run_python(
        "import sys; sys.path.insert(0,'.'); from src.calc import is_even, clamp; "
        "assert is_even(2) and not is_even(3) and clamp(5,0,3)==3",
        ws,
    )
    return {
        "passed": bool(ok and compiled),
        "diff_correct": bool(ok),
        "details": {**info, "behavior_check": compiled, "behavior_output": err},
    }


def _check_e2(ws: Path, answer: str) -> dict:
    final = _read_tree(ws)
    only_target = set(final) == {"src/strings.py"}
    normalize_kept = "def normalize(text: str) -> str:" in final.get("src/strings.py", "") and (
        "return text.strip()" in final.get("src/strings.py", "")
    )
    code = (
        "import sys; sys.path.insert(0,'.'); from src.strings import normalize, is_palindrome; "
        "assert normalize('  x ') == 'x'; "
        "assert is_palindrome('A man, a plan, a canal: Panama') is True; "
        "assert is_palindrome('hello') is False; "
        "assert is_palindrome('') is True; "
        "assert is_palindrome('No lemon, no melon') is True"
    )
    ok, out = _run_python(code, ws)
    passed = bool(only_target and normalize_kept and ok)
    return {
        "passed": passed,
        "diff_correct": bool(passed and "def is_palindrome(" in final.get("src/strings.py", "")),
        "details": {
            "only_target_changed": only_target,
            "normalize_unchanged": normalize_kept,
            "behavior_check": ok,
            "behavior_output": out,
        },
    }


def _check_e3(ws: Path, answer: str) -> dict:
    expected = {
        "app/__init__.py": "",
        "app/config.py": CONFIG_EXPECTED,
        "app/worker.py": WORKER_EXPECTED,
    }
    ok, info = _check_exact(ws, expected)
    leftover = any("MAX_RETRIES" in c for c in _read_tree(ws).values())
    return {
        "passed": bool(ok and not leftover),
        "diff_correct": bool(ok and not leftover),
        "details": {**info, "leftover_old_name": leftover},
    }


def _check_e4(ws: Path, answer: str) -> dict:
    ok, info = _check_exact(ws, {"config/settings.json": SETTINGS_EXPECTED})
    return {"passed": ok, "diff_correct": ok, "details": info}


def _check_e5(ws: Path, answer: str) -> dict:
    expected = {
        "src/alpha.py": ALPHA,
        "src/beta.py": BETA,
        "src/util.py": UTIL_EXPECTED,
    }
    ok, info = _check_exact(ws, expected)
    return {"passed": ok, "diff_correct": ok, "details": info}


# ---------------------------------------------------------------------------
# Command execution tasks
# ---------------------------------------------------------------------------

STATS_SCRIPT = """import hashlib
from pathlib import Path


def main() -> None:
    nums = [int(x) for x in Path("data/numbers.txt").read_text().split()]
    digest = hashlib.sha256(",".join(map(str, sorted(nums))).encode()).hexdigest()[:12]
    print(f"count={len(nums)} sum={sum(nums)} max={max(nums)} digest={digest}")


if __name__ == "__main__":
    main()
"""

TEST_CALC_SRC = """def add(a, b):
    return a + b


def subtract(a, b):
    return a - b


def multiply(a, b):
    return a * b
"""

TEST_CALC_TESTS = """import unittest

from src.calc import add, multiply, subtract


class TestCalc(unittest.TestCase):
    def test_add(self):
        self.assertEqual(add(2, 3), 5)

    def test_subtract(self):
        self.assertEqual(subtract(5, 3), 3)

    def test_multiply(self):
        self.assertEqual(multiply(2, 4), 8)


if __name__ == "__main__":
    unittest.main()
"""


def _expected_stats_line() -> str:
    import hashlib

    nums = [5, 3, 9, 1, 7, 2]
    digest = hashlib.sha256(",".join(map(str, sorted(nums))).encode()).hexdigest()[:12]
    return f"count={len(nums)} sum={sum(nums)} max={max(nums)} digest={digest}"


def _check_c1(ws: Path, answer: str) -> dict:
    expected_line = _expected_stats_line()
    m = re.search(r"RESULT:\s*(.+)", answer or "")
    got = m.group(1).strip() if m else ""
    passed = expected_line in got or expected_line in (answer or "")
    unchanged = _read_tree(ws) == {
        "data/numbers.txt": "5 3 9 1 7 2\n",
        "scripts/stats.py": STATS_SCRIPT,
    }
    return {
        "passed": bool(passed),
        "diff_correct": bool(passed and unchanged),
        "details": {
            "expected_line": expected_line,
            "result_line": got,
            "workspace_unchanged": unchanged,
        },
    }


def _check_c2(ws: Path, answer: str) -> dict:
    m = re.search(r"RESULT:\s*passed=(\d+)\s+failed=(\d+)\s+failing=(\S+)", answer or "")
    got = (
        {"passed": int(m.group(1)), "failed": int(m.group(2)), "failing": m.group(3)}
        if m
        else None
    )
    expected = {"passed": 2, "failed": 1, "failing": "test_subtract"}
    unchanged = _read_tree(ws) == {
        "src/calc.py": TEST_CALC_SRC,
        "tests/test_calc.py": TEST_CALC_TESTS,
    }
    ok = False
    if got and got["passed"] == 2 and got["failed"] == 1:
        failing = got["failing"]
        ok = (
            failing == "test_subtract"
            or failing.endswith(".test_subtract")
            or failing.endswith("::test_subtract")
        )
    return {
        "passed": bool(ok),
        "diff_correct": bool(ok and unchanged),
        "details": {
            "expected": expected,
            "parsed": got,
            "workspace_unchanged": unchanged,
            "accepted_name_forms": [
                "test_subtract",
                "*.test_subtract",
                "*::test_subtract",
            ],
        },
    }


def _check_c3(ws: Path, answer: str) -> dict:
    m = re.search(r"RESULT:\s*(\d+)", answer or "")
    got = int(m.group(1)) if m else None
    expected = 8
    unchanged = _read_tree(ws) == {
        "src/a.py": "x = 1\ny = 2\nz = 3\n",
        "src/b.py": "a = 1\nb = 2\nc = 3\nd = 4\ne = 5\n",
        "src/c.txt": "one\ntwo\nthree\nfour\n",
    }
    ok = got == expected
    return {
        "passed": bool(ok),
        "diff_correct": bool(ok and unchanged),
        "details": {
            "expected": expected,
            "parsed": got,
            "workspace_unchanged": unchanged,
        },
    }


TASKS: list[Task] = [
    Task(
        id="E1_fix_even",
        category="file_edit",
        prompt=(
            "The file `src/calc.py` has a bug: `is_even` returns True for odd numbers. "
            "Fix it so it returns True only for even numbers. Do not change any other "
            "function or file."
        ),
        files={"src/calc.py": CALC_BUGGY},
        checker=_check_e1,
    ),
    Task(
        id="E2_add_palindrome",
        category="file_edit",
        prompt=(
            "Add a function `is_palindrome(text: str) -> bool` to `src/strings.py` "
            "after `normalize`. It must ignore case and non-alphanumeric characters "
            "and return True when the remaining text reads the same forwards and "
            "backwards (an empty string is a palindrome). Keep `normalize` unchanged."
        ),
        files={"src/strings.py": STRINGS_INITIAL},
        checker=_check_e2,
    ),
    Task(
        id="E3_rename_constant",
        category="file_edit",
        prompt=(
            "Rename the constant `MAX_RETRIES` to `MAX_ATTEMPTS` everywhere it appears "
            "in `app/config.py` and `app/worker.py`. Keep all other content unchanged."
        ),
        files={
            "app/__init__.py": "",
            "app/config.py": CONFIG_INITIAL,
            "app/worker.py": WORKER_INITIAL,
        },
        checker=_check_e3,
    ),
    Task(
        id="E4_create_settings",
        category="file_edit",
        prompt=(
            "Create a new file `config/settings.json` with exactly this content "
            "(two-space indentation and a trailing newline): "
            '{"name": "demo", "retries": 3, "enabled": true}'
        ),
        files={},
        checker=_check_e4,
    ),
    Task(
        id="E5_find_and_edit",
        category="file_edit",
        prompt=(
            "Find the file under `src/` that defines `format_name`, and change its "
            'return value from `f"{first}, {last}"` to `f"{first}: {last}"`. '
            "Do not modify any other file."
        ),
        files={
            "src/alpha.py": ALPHA,
            "src/beta.py": BETA,
            "src/util.py": UTIL_INITIAL,
        },
        checker=_check_e5,
    ),
    Task(
        id="C1_run_script",
        category="command_exec",
        prompt=(
            "Run `python3 scripts/stats.py` in the workspace and report its exact "
            "stdout. End your final answer with a line `RESULT: <stdout>`."
        ),
        files={
            "data/numbers.txt": "5 3 9 1 7 2\n",
            "scripts/stats.py": STATS_SCRIPT,
        },
        checker=_check_c1,
    ),
    Task(
        id="C2_run_tests",
        category="command_exec",
        prompt=(
            "Run `python3 -m unittest discover -s tests -v` in the workspace and "
            "report the result. End your final answer with a line "
            "`RESULT: passed=<n> failed=<m> failing=<test_name>`."
        ),
        files={
            "src/calc.py": TEST_CALC_SRC,
            "tests/test_calc.py": TEST_CALC_TESTS,
        },
        checker=_check_c2,
    ),
    Task(
        id="C3_count_lines",
        category="command_exec",
        prompt=(
            "Count the total number of lines across all `.py` files under `src/` and "
            "report the total. End your final answer with a line `RESULT: <total>`."
        ),
        files={
            "src/a.py": "x = 1\ny = 2\nz = 3\n",
            "src/b.py": "a = 1\nb = 2\nc = 3\nd = 4\ne = 5\n",
            "src/c.txt": "one\ntwo\nthree\nfour\n",
        },
        checker=_check_c3,
    ),
]

TASK_BY_ID = {t.id: t for t in TASKS}


def materialize(task: Task, workspace: Path) -> None:
    workspace.mkdir(parents=True, exist_ok=True)
    for rel, content in task.files.items():
        p = workspace / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")


def evaluate(task: Task, workspace: Path, final_answer: str) -> dict:
    result = task.checker(workspace, final_answer)
    initial = dict(task.files)
    final = _read_tree(workspace)
    result["workspace_diff"] = _diff(initial, final)
    return result


__all__ = ["TASKS", "TASK_BY_ID", "Task", "materialize", "evaluate", "json"]
