"""Extract tool schemas from the actual filewright and bashtool repositories.

Read-only over both source trees. Output: tool_schemas.json next to this file.

Provenance rules:
- filewright: schemas and descriptions come verbatim from
  ``ToolRegistry.get_schemas(include_deferred=True)`` built with
  ``filewright.server.build_registry``'s registrations
  (FileOps / FileReader / FileSearch / PathInfo). Registry meta-tools
  (discover_tools, call_deferred) are excluded.
- bashtool: schemas come from ``bashtool.server.create_registry``
  (BashToolServer). The registered methods have no docstrings, so the
  toolregistry schema description is empty. Descriptions are taken verbatim
  from the repository README API section for ``execute`` and
  ``execute_command``. The accidental ``bash-wrapper`` registration (a
  ToolRegistry descriptor-introspection artifact for ``validate_command``)
  and registry meta-tools are excluded.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent

DEFAULT_FILEWRIGHT_SRC = Path("/home/pding/projects/filecraft/src")
DEFAULT_BASHTOOL_SRC = Path("/home/pding/projects/bashtool/src")

BASHSH_DESCRIPTIONS = {
    "bash-execute": (
        "Execute a shell command and return its output. "
        "Args: command (str) shell command string; timeout (int, default 120) "
        "max seconds before kill; cwd (str | None) working directory. "
        "Returns dict with keys stdout, stderr, exit_code, timed_out. "
        "Raises ValueError if the command matches a dangerous pattern, "
        "FileNotFoundError if cwd does not exist, and CommandTimeoutError on timeout."
    ),
    "bash-execute_command": (
        "Structured argv tier: runs subprocess.Popen(argv, shell=False) after "
        "checking that the executable basename is in the allowlist and that the "
        "joined command passes the deny-list (unless unsafe mode is enabled). "
        "Returns the same result dict as execute. Raises CommandNotAllowedError "
        "when argv[0] is not allowed, TypeError for a string or non-string "
        "arguments, ValueError for an empty sequence or a denied command pattern, "
        "FileNotFoundError for a missing cwd, and CommandTimeoutError on timeout."
    ),
}


def _git_head(repo: Path) -> str:
    try:
        out = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        )
        return out.stdout.strip()
    except Exception:
        return "unknown"


def _add_src(path: Path) -> None:
    s = str(path)
    if s not in sys.path:
        sys.path.insert(0, s)


def extract(filewright_src: Path, bashtool_src: Path) -> dict:
    _add_src(filewright_src)
    _add_src(bashtool_src)

    import filewright  # noqa: PLC0415
    from filewright import FileOps, FileReader, FileSearch, PathInfo  # noqa: PLC0415
    from toolregistry import ToolRegistry  # noqa: PLC0415

    from bashtool.server import create_registry  # noqa: PLC0415

    fw_registry = ToolRegistry(name="filewright")
    fw_registry.register(FileOps, namespace="file_ops")
    fw_registry.register(FileReader, namespace="reader")
    fw_registry.register(FileSearch, namespace="fs")
    fw_registry.register(PathInfo, namespace="fs")

    meta = {"discover_tools", "call_deferred"}
    tools = []
    for schema in fw_registry.get_schemas(include_deferred=True, sort=True):
        fn = schema["function"]
        if fn["name"] in meta:
            continue
        tools.append(
            {
                "name": fn["name"],
                "arm": "filewright",
                "description": fn.get("description", ""),
                "parameters": fn.get("parameters", {}),
                "provenance": "toolregistry get_schemas from filewright.server registrations",
            }
        )

    bash_registry = create_registry()
    for schema in bash_registry.get_schemas(include_deferred=True, sort=True):
        fn = schema["function"]
        name = fn["name"]
        if name not in BASHSH_DESCRIPTIONS:
            continue
        tools.append(
            {
                "name": name,
                "arm": "bashtool",
                "description": BASHSH_DESCRIPTIONS[name],
                "parameters": fn.get("parameters", {}),
                "provenance": (
                    "toolregistry get_schemas from bashtool.server.create_registry; "
                    "description from README API section (methods have no docstring)"
                ),
            }
        )

    return {
        "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "sources": {
            "filewright": {
                "path": str(filewright_src.parent),
                "commit": _git_head(filewright_src.parent),
                "version": getattr(filewright, "__version__", "unknown"),
            },
            "bashtool": {
                "path": str(bashtool_src.parent),
                "commit": _git_head(bashtool_src.parent),
                "version": getattr(__import__("bashtool"), "__version__", "unknown"),
            },
        },
        "excluded": {
            "registry_meta_tools": sorted(meta),
            "bashtool_bash-wrapper": (
                "ToolRegistry descriptor-introspection artifact for "
                "BashTool.validate_command; not an intended exposed tool"
            ),
        },
        "tools": tools,
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--filewright-src", type=Path, default=DEFAULT_FILEWRIGHT_SRC)
    ap.add_argument("--bashtool-src", type=Path, default=DEFAULT_BASHTOOL_SRC)
    ap.add_argument("--out", type=Path, default=HERE / "tool_schemas.json")
    args = ap.parse_args()
    data = extract(args.filewright_src, args.bashtool_src)
    args.out.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    names = [t["name"] for t in data["tools"]]
    print(f"wrote {args.out} ({len(names)} tools)")
    print("filewright:", [n for n in names if not n.startswith("bash-")])
    print("bashtool:", [n for n in names if n.startswith("bash-")])


if __name__ == "__main__":
    main()
