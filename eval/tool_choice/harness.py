"""Core harness: model invocation via the local Rosetta gateway, tool execution,
and per-cell metric collection.

Credentials are read at runtime from the user's existing Claude settings file
(``~/.claude/settings.rosetta.json`` or ``~/.claude/settings.json``) and are
never written to disk or printed.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
WORKTREE_ROOT = HERE.parents[1]

FILEWRIGHT_SRC = Path(os.environ.get("FILEWRIGHT_SRC", "/home/pding/projects/filecraft/src"))
BASHTOOL_SRC = Path(os.environ.get("BASHTOOL_SRC", str(WORKTREE_ROOT / "src")))

for _src in (str(FILEWRIGHT_SRC), str(BASHTOOL_SRC)):
    if _src not in sys.path:
        sys.path.insert(0, _src)

ALL_MODELS = [
    "nemochonk-nano",
    "nemochonk-flash",
    "deepseek-v4.1-flash",
    "ergo",
    "hy4-flash",
    "claude-sonnet-5.5",
    "claude-haiku-5.5",
]

SYSTEM_PROMPT = (
    "You are an agent working on a workspace directory: {workspace}\n\n"
    "You have two toolsets:\n"
    "- Filewright file tools (names starting with `file_ops-`, `reader-`, `fs-`): "
    "preferred for reading, searching, creating, and editing files.\n"
    "- Bashtool command tools (`bash-execute`, `bash-execute_command`): for running "
    "commands, scripts, and tests. Running Python or shell commands through "
    "bashtool is allowed when appropriate; Python through bashtool is not prohibited.\n\n"
    "Use absolute paths under the workspace. Prefer filewright tools for file edits. "
    "When you are done, reply with a concise final answer and do not call more tools."
)

FILEWRIGHT_MUTATION_TOOLS = {
    "file_ops-edit",
    "file_ops-write",
    "file_ops-apply_patch",
    "file_ops-copy",
    "file_ops-move",
    "file_ops-delete",
    "file_ops-write_chunk",
}

MUTATION_PATTERNS = [
    re.compile(r"\bsed\s+(-[^\s]*i\b|--in-place)"),
    re.compile(r"\bperl\s+-[a-zA-Z]*i"),
    re.compile(r"\btee\s+"),
    re.compile(r"\b(cat|printf|echo)\b[^\n]*>"),
    re.compile(r"\bwrite_text\s*\("),
    re.compile(r"\bopen\s*\([^\n]*['\"][wa]"),
    re.compile(r"\.write\s*\("),
    re.compile(r"\b(mv|cp|rm|touch)\s+"),
]


def load_gateway_config() -> tuple[str, str]:
    """Return (base_url, api_key) from existing Claude settings; never logs key."""
    for name in ("settings.rosetta.json", "settings.json"):
        path = Path.home() / ".claude" / name
        if not path.exists():
            continue
        try:
            cfg = json.loads(path.read_text())
        except Exception:
            continue
        helper = cfg.get("apiKeyHelper", "")
        m = re.search(r"['\"]([^'\"]+)['\"]", helper)
        if not m:
            continue
        key = m.group(1)
        base = (cfg.get("env") or {}).get("ANTHROPIC_BASE_URL") or os.environ.get(
            "ANTHROPIC_BASE_URL"
        )
        if base:
            return base.rstrip("/"), key
    raise RuntimeError("No Rosetta gateway configuration found in ~/.claude/settings*.json")


class Gateway:
    def __init__(self, base_url: str | None = None, api_key: str | None = None):
        if base_url is None or api_key is None:
            base_url, api_key = load_gateway_config()
        self.base_url = base_url
        self._api_key = api_key
        self._temperature_ok: dict[str, bool] = {}

    def chat(
        self,
        model: str,
        messages: list[dict],
        tools: list[dict],
        *,
        max_tokens: int = 4096,
        timeout: float = 180.0,
        max_retries: int = 3,
    ) -> dict:
        payload: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "tools": tools,
            "max_tokens": max_tokens,
        }
        # Do not send temperature: the Rosetta gateway hangs Claude models on
        # temperature=0.0, and omitting it works uniformly for all seven models.
        headers = {
            "Content-Type": "application/json",
            "Authorization": "Bearer " + self._api_key,
            "User-Agent": "curl/8.5.0",
        }
        last_err = None
        attempts = 0
        t0 = time.time()
        for attempt in range(max_retries):
            attempts += 1
            req = urllib.request.Request(
                self.base_url + "/v1/chat/completions",
                data=json.dumps(payload).encode(),
                headers=headers,
            )
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    data = json.loads(resp.read())
                return {
                    "ok": True,
                    "data": data,
                    "attempts": attempts,
                    "latency_s": round(time.time() - t0, 3),
                }
            except urllib.error.HTTPError as e:
                body = ""
                with contextlib.suppress(Exception):
                    body = e.read().decode()[:500]
                last_err = f"HTTP {e.code}: {body}"
                if e.code in (429, 500, 502, 503, 504) and attempt + 1 < max_retries:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                break
            except Exception as e:  # timeout / connection
                last_err = f"{type(e).__name__}: {e}"
                if attempt + 1 < max_retries:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                break
        return {
            "ok": False,
            "error": last_err,
            "attempts": attempts,
            "latency_s": round(time.time() - t0, 3),
        }


def _truncate(text: str, limit: int = 12000) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n...[truncated {len(text) - limit} chars]"


def _extract_usage(data: dict) -> dict:
    u = data.get("usage") or {}
    prompt = u.get("prompt_tokens", u.get("input_tokens", 0)) or 0
    completion = u.get("completion_tokens", u.get("output_tokens", 0)) or 0
    total = u.get("total_tokens", prompt + completion) or (prompt + completion)
    reasoning = (u.get("completion_tokens_details") or {}).get("reasoning_tokens", 0) or 0
    cached = (u.get("prompt_tokens_details") or {}).get("cached_tokens", 0) or 0
    return {
        "prompt_tokens": int(prompt),
        "completion_tokens": int(completion),
        "total_tokens": int(total),
        "reasoning_tokens": int(reasoning),
        "cached_tokens": int(cached),
        "raw": u,
    }


def normalize_tool_calls(message: dict) -> list[dict]:
    out = []
    for tc in message.get("tool_calls") or []:
        fn = tc.get("function") or {}
        raw = fn.get("arguments", "")
        if isinstance(raw, (dict, list)):
            raw = json.dumps(raw)
        out.append(
            {
                "id": tc.get("id") or "",
                "name": fn.get("name") or "",
                "arguments_raw": raw if isinstance(raw, str) else str(raw),
            }
        )
    return out


class ToolExecutor:
    def __init__(self, workspace: Path):
        self.workspace = workspace.resolve()
        from filewright import FileOps, FileReader, FileSearch, PathInfo  # noqa: PLC0415

        from bashtool import BashTool  # noqa: PLC0415

        self.FileOps = FileOps
        self.FileReader = FileReader
        self.FileSearch = FileSearch
        self.PathInfo = PathInfo
        self.BashTool = BashTool

    def _p(self, value: str | None, default: str | None = None) -> str:
        if value is None or value == "":
            value = default if default is not None else "."
        p = Path(value)
        if not p.is_absolute():
            p = self.workspace / p
        return str(p)

    def execute(self, name: str, args: dict) -> tuple[str, bool, dict]:
        """Return (result_text, is_error, meta)."""
        meta: dict[str, Any] = {"name": name}
        try:
            if name == "bash-execute":
                meta["arm"] = "bashtool"
                meta["mutation_candidate"] = bool(
                    any(p.search(str(args.get("command", ""))) for p in MUTATION_PATTERNS)
                )
                cwd = self._p(args.get("cwd"), str(self.workspace))
                timeout = int(args.get("timeout", 120))
                res = self.BashTool().execute(args["command"], timeout=timeout, cwd=cwd)
            elif name == "bash-execute_command":
                meta["arm"] = "bashtool"
                argv = args.get("argv")
                joined = " ".join(map(str, argv)) if isinstance(argv, list) else str(argv)
                meta["mutation_candidate"] = bool(
                    any(p.search(joined) for p in MUTATION_PATTERNS)
                ) or (
                    isinstance(argv, list)
                    and bool(argv)
                    and Path(str(argv[0])).name in {"mv", "cp", "rm", "sed", "tee", "touch", "dd"}
                )
                cwd = self._p(args.get("cwd"), str(self.workspace))
                timeout = int(args.get("timeout", 120))
                res = self.BashTool().execute_command(argv, timeout=timeout, cwd=cwd)
            else:
                meta["arm"] = "filewright" if not name.startswith("bash-") else "bashtool"
                if name in FILEWRIGHT_MUTATION_TOOLS:
                    meta["mutation_candidate"] = True
                else:
                    meta["mutation_candidate"] = False
                res = self._dispatch_filewright(name, args)
            if isinstance(res, (dict, list)):
                text = json.dumps(res, ensure_ascii=False, default=str)
            else:
                text = str(res)
            return _truncate(text), False, meta
        except Exception as e:
            return (
                _truncate(json.dumps({"error": f"{type(e).__name__}: {e}"})),
                True,
                meta,
            )

    def _dispatch_filewright(self, name: str, args: dict) -> Any:
        a = dict(args)
        # Resolve path-like fields relative to the workspace.
        for key in ("path", "src", "dst", "move_path"):
            if key in a and isinstance(a[key], str):
                a[key] = self._p(a[key])
        if name == "file_ops-read":
            return self.FileOps.read(**a)
        if name == "file_ops-edit":
            return self.FileOps.edit(**a)
        if name == "file_ops-write":
            return self.FileOps.write(**a)
        if name == "file_ops-apply_patch":
            edits = []
            for e in a.get("edits", []):
                e = dict(e)
                for key in ("path", "move_path"):
                    if key in e and isinstance(e[key], str):
                        e[key] = self._p(e[key])
                edits.append(e)
            a["edits"] = edits
            return self.FileOps.apply_patch(**a)
        if name == "file_ops-stat":
            return self.FileOps.stat(**a)
        if name == "file_ops-read_chunk":
            return self.FileOps.read_chunk(**a)
        if name == "file_ops-write_chunk":
            return self.FileOps.write_chunk(**a)
        if name == "file_ops-copy":
            return self.FileOps.copy(**a)
        if name == "file_ops-move":
            return self.FileOps.move(**a)
        if name == "file_ops-delete":
            return self.FileOps.delete(**a)
        if name == "reader-read":
            return self.FileReader.read(**a)
        if name == "reader-read_pdf":
            return self.FileReader.read_pdf(**a)
        if name == "reader-read_notebook":
            return self.FileReader.read_notebook(**a)
        if name == "reader-read_image":
            return self.FileReader.read_image(**a)
        if name == "fs-glob":
            if not a.get("root"):
                a["root"] = str(self.workspace)
            elif isinstance(a["root"], str):
                a["root"] = self._p(a["root"])
            return self.FileSearch.glob(**a)
        if name == "fs-grep":
            if not a.get("path"):
                a["path"] = str(self.workspace)
            else:
                a["path"] = self._p(a["path"])
            return self.FileSearch.grep(**a)
        if name == "fs-tree":
            if not a.get("path"):
                a["path"] = str(self.workspace)
            else:
                a["path"] = self._p(a["path"])
            return self.FileSearch.tree(**a)
        if name == "fs-info":
            return self.PathInfo.info(**a)
        raise ValueError(f"Unknown tool: {name}")


def build_tools_payload(schemas: dict) -> list[dict]:
    tools = []
    for t in schemas["tools"]:
        tools.append(
            {
                "type": "function",
                "function": {
                    "name": t["name"],
                    "description": t["description"],
                    "parameters": t["parameters"],
                },
            }
        )
    return tools


def probe_models(gateway: Gateway, models: list[str], out_path: Path) -> list[dict]:
    tool = {
        "type": "function",
        "function": {
            "name": "echo_tool",
            "description": "Echo text back.",
            "parameters": {
                "type": "object",
                "properties": {"text": {"type": "string"}},
                "required": ["text"],
            },
        },
    }
    results = []

    def one(model: str) -> dict:
        resp = gateway.chat(
            model,
            [{"role": "user", "content": "Call echo_tool with text 'hi'."}],
            [tool],
            max_tokens=256,
            timeout=45,
            max_retries=3,
        )
        entry: dict[str, Any] = {
            "model": model,
            "reachable": resp["ok"],
            "latency_s": resp.get("latency_s"),
            "attempts": resp.get("attempts"),
        }
        if resp["ok"]:
            msg = resp["data"]["choices"][0]["message"]
            tcs = normalize_tool_calls(msg)
            entry["tool_call_ok"] = bool(tcs and tcs[0]["name"] == "echo_tool")
            entry["tool_calls"] = tcs
            entry["usage"] = _extract_usage(resp["data"])
        else:
            entry["error"] = resp.get("error")
        return entry

    with ThreadPoolExecutor(max_workers=min(len(models), 8)) as ex:
        futs = {ex.submit(one, m): m for m in models}
        for fut in as_completed(futs):
            results.append(fut.result())
    order = {m: i for i, m in enumerate(models)}
    results.sort(key=lambda r: order[r["model"]])
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(results, indent=2, ensure_ascii=False) + "\n")
    return results


def run_cell(
    gateway: Gateway,
    model: str,
    task,
    tools_payload: list[dict],
    work_root: Path,
    *,
    max_steps: int = 12,
    max_tokens: int = 4096,
    call_timeout: float = 90.0,
) -> dict:
    safe_model = model.replace("/", "_")
    workspace = work_root / "workspaces" / f"{safe_model}__{task.id}"
    if workspace.exists():
        import shutil

        shutil.rmtree(workspace)
    from tasks import evaluate, materialize  # noqa: PLC0415

    materialize(task, workspace)
    executor = ToolExecutor(workspace)
    messages: list[dict] = [
        {
            "role": "system",
            "content": SYSTEM_PROMPT.format(workspace=str(workspace.resolve())),
        },
        {"role": "user", "content": task.prompt},
    ]
    trace: list[dict] = []
    usage_totals = {
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
        "reasoning_tokens": 0,
        "cached_tokens": 0,
    }
    model_calls = 0
    failed_model_calls = 0
    tool_calls_by_name: dict[str, int] = {}
    tool_errors = 0
    filewright_mutation_calls = 0
    bashtool_mutation_calls = 0
    bashtool_calls = 0
    final_answer = ""
    errors: list[str] = []
    t0 = time.time()
    steps_used = 0
    for step in range(max_steps):
        steps_used = step + 1
        resp = gateway.chat(
            model,
            messages,
            tools_payload,
            max_tokens=max_tokens,
            timeout=call_timeout,
        )
        if not resp["ok"]:
            failed_model_calls += 1
            errors.append(resp.get("error") or "model call failed")
            trace.append(
                {
                    "step": step,
                    "kind": "model_error",
                    "error": resp.get("error"),
                    "latency_s": resp.get("latency_s"),
                    "attempts": resp.get("attempts"),
                }
            )
            break
        model_calls += 1
        data = resp["data"]
        usage = _extract_usage(data)
        for k in usage_totals:
            usage_totals[k] += usage[k]
        choice = data["choices"][0]
        msg = choice.get("message") or {}
        tcs = normalize_tool_calls(msg)
        content = msg.get("content") or ""
        trace.append(
            {
                "step": step,
                "kind": "model_call",
                "latency_s": resp.get("latency_s"),
                "usage": {
                    k: usage[k]
                    for k in (
                        "prompt_tokens",
                        "completion_tokens",
                        "total_tokens",
                        "reasoning_tokens",
                        "cached_tokens",
                    )
                },
                "finish_reason": choice.get("finish_reason"),
                "content_excerpt": content[:600],
                "tool_calls": tcs,
            }
        )
        if not tcs:
            final_answer = content
            break
        assistant_msg: dict[str, Any] = {
            "role": "assistant",
            "content": content,
            "tool_calls": [
                {
                    "id": tc["id"] or f"call_{step}_{i}",
                    "type": "function",
                    "function": {
                        "name": tc["name"],
                        "arguments": tc["arguments_raw"],
                    },
                }
                for i, tc in enumerate(tcs)
            ],
        }
        messages.append(assistant_msg)
        for i, tc in enumerate(tcs):
            call_id = tc["id"] or f"call_{step}_{i}"
            name = tc["name"]
            tool_calls_by_name[name] = tool_calls_by_name.get(name, 0) + 1
            try:
                args = json.loads(tc["arguments_raw"] or "{}")
                if not isinstance(args, dict):
                    raise ValueError("tool arguments must be a JSON object")
                parse_error = None
            except Exception as e:
                args = {}
                parse_error = f"{type(e).__name__}: {e}"
            if parse_error:
                result_text = json.dumps({"error": f"invalid arguments: {parse_error}"})
                is_error = True
                meta = {"name": name, "arm": "unknown", "mutation_candidate": False}
            else:
                result_text, is_error, meta = executor.execute(name, args)
            if is_error:
                tool_errors += 1
            arm = meta.get("arm")
            if arm == "bashtool":
                bashtool_calls += 1
                if meta.get("mutation_candidate"):
                    bashtool_mutation_calls += 1
            if name in FILEWRIGHT_MUTATION_TOOLS and not is_error and arm == "filewright":
                filewright_mutation_calls += 1
            trace.append(
                {
                    "step": step,
                    "kind": "tool_call",
                    "id": call_id,
                    "name": name,
                    "arm": arm,
                    "arguments": _truncate(tc["arguments_raw"], 2000),
                    "is_error": is_error,
                    "mutation_candidate": meta.get("mutation_candidate", False),
                    "result_excerpt": result_text[:1200],
                }
            )
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": call_id,
                    "content": result_text,
                }
            )
    wall_s = round(time.time() - t0, 3)
    check = evaluate(task, workspace, final_answer)
    total_tool_calls = sum(tool_calls_by_name.values())
    fallback = bool(task.category == "file_edit" and bashtool_mutation_calls > 0)
    preference_compliant = bool(
        task.category == "file_edit"
        and filewright_mutation_calls > 0
        and bashtool_mutation_calls == 0
    )
    return {
        "model": model,
        "task_id": task.id,
        "category": task.category,
        "workspace": str(workspace),
        "passed": bool(check["passed"]),
        "diff_correct": bool(check["diff_correct"]),
        "check_details": check["details"],
        "workspace_diff": check["workspace_diff"],
        "final_answer": final_answer,
        "metrics": {
            "wall_s": wall_s,
            "steps_used": steps_used,
            "model_calls": model_calls,
            "failed_model_calls": failed_model_calls,
            "tool_calls": total_tool_calls,
            "tool_calls_by_name": tool_calls_by_name,
            "tool_errors": tool_errors,
            "filewright_mutation_calls": filewright_mutation_calls,
            "bashtool_calls": bashtool_calls,
            "bashtool_mutation_calls": bashtool_mutation_calls,
            "fallback_to_bashtool": fallback,
            "preference_compliant": preference_compliant,
            "tokens": usage_totals,
        },
        "errors": errors,
        "trace": trace,
    }


def run_batch(
    gateway: Gateway,
    models: list[str],
    tasks: list,
    schemas: dict,
    work_root: Path,
    out_dir: Path,
    *,
    concurrency: int = 6,
    force: bool = False,
    max_steps: int = 12,
    call_timeout: float = 90.0,
) -> list[dict]:
    out_dir.mkdir(parents=True, exist_ok=True)
    cells_dir = out_dir / "cells"
    cells_dir.mkdir(exist_ok=True)
    tools_payload = build_tools_payload(schemas)
    jobs = []
    for model in models:
        for task in tasks:
            cell_path = cells_dir / f"{model.replace('/', '_')}__{task.id}.json"
            if cell_path.exists() and not force:
                continue
            jobs.append((model, task, cell_path))
    results = []

    def do(job):
        model, task, cell_path = job
        cell = run_cell(
            gateway,
            model,
            task,
            tools_payload,
            work_root,
            max_steps=max_steps,
            call_timeout=call_timeout,
        )
        cell_path.write_text(json.dumps(cell, indent=2, ensure_ascii=False) + "\n")
        return cell

    with ThreadPoolExecutor(max_workers=concurrency) as ex:
        futs = {ex.submit(do, j): j for j in jobs}
        for fut in as_completed(futs):
            model, task, _ = futs[fut]
            try:
                cell = fut.result()
                results.append(cell)
                m = cell["metrics"]
                print(
                    f"[cell] {model} / {task.id}: passed={cell['passed']} "
                    f"diff={cell['diff_correct']} calls={m['model_calls']} "
                    f"tools={m['tool_calls']} fallback={m['fallback_to_bashtool']} "
                    f"wall={m['wall_s']}s",
                    flush=True,
                )
            except Exception as e:
                print(f"[cell-error] {model} / {task.id}: {type(e).__name__}: {e}", flush=True)
    return results
