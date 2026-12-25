"""Shell command execution with built-in safety validation.

Provides ``BashTool.execute()`` to run shell commands via ``subprocess``.
Each command runs in its own session so a timeout kills the whole
process tree, not just the shell.
A static deny list blocks known-dangerous patterns (recursive delete,
privilege escalation, fork bombs, etc.) before the subprocess is spawned.

This module has **zero external dependencies** -- it uses only the Python
standard library (``re``, ``subprocess``, ``pathlib``).

Usage::

    from bashtool import BashTool

    result = BashTool.execute("ls -la")
    print(result["stdout"])

When used as a git submodule mounted at ``_vendor/bashtool/``::

    from _vendor.bashtool import BashTool
"""

from __future__ import annotations

import atexit
import contextlib
import math
import os
import posixpath
import re
import secrets
import shlex
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path

_UNSAFE_WARNED = False


def _env_is_unsafe() -> bool:
    """Whether the environment requests unsafe mode (no side effects)."""
    return os.environ.get("BASHTOOL_UNSAFE", "") not in ("", "0", "false")


def _is_unsafe_mode() -> bool:
    """Check whether deny-list validation is disabled via environment.

    Kept for backward compatibility; new code should use
    :meth:`BashTool._is_unsafe_mode` on an instance.
    """
    global _UNSAFE_WARNED
    enabled = _env_is_unsafe()
    if enabled and not _UNSAFE_WARNED:
        print("bashtool: BASHTOOL_UNSAFE is set, deny list disabled", file=sys.stderr)
        _UNSAFE_WARNED = True
    return enabled


class CommandNotAllowedError(PermissionError):
    """Raised when a call is refused by a capability gate or allowlist."""


class JobNotFoundError(KeyError):
    """Raised when a ``job_id`` is unknown, expired, or from another tool."""


# Maximum bytes kept for stdout / stderr to prevent memory exhaustion.
MAX_OUTPUT_BYTES = 65_536  # 64 KB

#: Default allowlist for the structured ``execute_command(argv)`` tier.
#: Pass ``allowed_commands`` explicitly to widen or narrow it.
DEFAULT_ALLOWED_COMMANDS: frozenset[str] = frozenset(
    {
        "basename",
        "cat",
        "cut",
        "date",
        "dirname",
        "echo",
        "env",
        "false",
        "find",
        "git",
        "grep",
        "head",
        "ls",
        "printf",
        "pwd",
        "rg",
        "sort",
        "tail",
        "test",
        "tr",
        "true",
        "uname",
        "uniq",
        "wc",
        "which",
    }
)


def _normalize_executable(value: str) -> str:
    """Normalise an executable name for allowlist comparison."""
    name = os.path.basename(value)
    if os.name == "nt":
        name = name.lower()
        if name.endswith(".exe"):
            name = name[:-4]
    return name


# ---------------------------------------------------------------------------
# Danger-pattern deny list
# ---------------------------------------------------------------------------
# Each entry is (compiled_regex, human-readable reason).
# Patterns are checked against *each segment* of the command after splitting
# on shell operators (&&, ||, ;, |).  Command-position patterns are anchored
# so dangerous-looking text inside an argument (``echo 'reboot'``,
# ``git commit -m 'mkfs /dev/sda1'``) is not mistaken for a command.

#: Prefix shared by command-position patterns: optional wrapper commands,
#: then ``VAR=value`` assignments, then the command word.  Wrappers with
#: options (``env -i``, ``nice -n 5``, …) are handled structurally by
#: :func:`_command_name` instead.
_COMMAND_START = (
    r"^\s*(?:(?:sudo|doas|command|builtin|nohup|time)\s+)*"
    r"(?:[A-Za-z_][A-Za-z0-9_]*=\S*\s+)*"
)

#: Commands that are refused whenever they are the invoked command word,
#: even behind a wrapper chain.
_COMMAND_NAME_REASONS = {
    "halt": "System halt",
    "mkfs": "Filesystem formatting",
    "poweroff": "System shutdown",
    "reboot": "System reboot",
    "shutdown": "System shutdown",
}

DANGER_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    # -- Destructive filesystem operations --
    # ``rm`` is judged structurally by ``_segment_is_dangerous_rm``: a regex
    # could not merge split flags and matched ``rm -rf /`` inside quoted
    # arguments (#6).
    (re.compile(_COMMAND_START + r"mkfs(?:\.[A-Za-z0-9_]+)?(?:\s|$)"), "Filesystem formatting"),
    (re.compile(_COMMAND_START + r"dd\s+.*\bif="), "Raw disk image write"),
    # -- Privilege escalation --
    (re.compile(_COMMAND_START + r"su\s+-"), "User switching via su"),
    (
        re.compile(_COMMAND_START + r"chmod\s+.*-[a-zA-Z]*R.*\b777\b.*\s+/"),
        "Recursive world-writable permission on root",
    ),
    (re.compile(_COMMAND_START + r"chown\s+.*-[a-zA-Z]*R"), "Recursive ownership change"),
    # -- Code injection --
    # Only when eval/exec *is the command*, not a substring of someone
    # else's argument: ``find -exec`` and ``grep eval`` are routine and were
    # refused by the previous unanchored patterns (#191).
    (
        re.compile(_COMMAND_START + r"eval(?:\s|$)"),
        "Arbitrary code evaluation",
    ),
    (
        re.compile(_COMMAND_START + r"exec(?:\s|$)"),
        "Process replacement via exec",
    ),
    # -- Fork bomb --
    (re.compile(r":\(\)\s*\{.*:\|:.*\}"), "Fork bomb"),
    # -- Git destructive operations --
    (re.compile(_COMMAND_START + r"git\s+push\s+.*--force\b"), "Force push"),
    (re.compile(_COMMAND_START + r"git\s+reset\s+--hard\b"), "Hard reset"),
    (re.compile(_COMMAND_START + r"git\s+clean\s+.*-[a-zA-Z]*f"), "Force clean"),
    # -- System control --
    (
        re.compile(_COMMAND_START + r"(?:shutdown|reboot|halt|poweroff)\b"),
        "System shutdown",
    ),
    (re.compile(_COMMAND_START + r"kill\s+.*-9\s+1\b"), "Killing init process"),
]

# The fork bomb contains pipes of its own, so it must see the whole command.
_FORK_BOMB_RE = re.compile(r":\(\)\s*\{.*:\|:.*\}")
_FULL_COMMAND_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (_FORK_BOMB_RE, "Fork bomb"),
]

# Characters that separate one command from the next.  Splitting is done by
# ``_split_segments``, which honours quoting: a separator inside single or
# double quotes is text, not a new command.
_SEGMENT_DELIMITERS = ";&|\n"

#: Characters that group or negate a command: ``( cmd )``, ``{ cmd; }``,
#: ``! cmd``.  They are stripped at the edges of a segment so the command
#: word is still the first word (#6 review).
_GROUP_LEAD_CHARS = "({!"
_GROUP_TRAIL_CHARS = ")}"

#: Shell keywords that can precede a command in a compound statement.  The
#: segment splitter leaves ``then rm -rf /`` and ``do rm -rf /`` as their own
#: segments, so the keyword has to be skipped before the command word.
_COMPOUND_KEYWORDS = frozenset(
    {"then", "do", "else", "elif", "if", "while", "until", "fi", "done", "esac", "!"}
)


_WRAPPERS = frozenset(
    {
        "sudo",
        "doas",
        "command",
        "builtin",
        "env",
        "nohup",
        "time",
        "nice",
        "timeout",
        "xargs",
        "busybox",
        "toybox",
    }
)

# Options that consume the following token as their value, per wrapper.
_WRAPPER_VALUE_OPTIONS: dict[str, frozenset[str]] = {
    "sudo": frozenset(
        {
            "-u",
            "--user",
            "-g",
            "--group",
            "-p",
            "--prompt",
            "-C",
            "--chdir",
            "-h",
            "--host",
            "-r",
            "--role",
            "-t",
            "--type",
            "-U",
            "--other-user",
        }
    ),
    "doas": frozenset({"-u", "-C"}),
    "env": frozenset({"-u", "--unset", "-C", "--chdir", "--split-string"}),
    "nice": frozenset({"-n", "--adjustment"}),
    "timeout": frozenset({"-s", "--signal", "-k", "--kill-after"}),
    "xargs": frozenset(
        {
            "-n",
            "--max-args",
            "-I",
            "--replace",
            "-P",
            "--max-procs",
            "-L",
            "--max-lines",
            "-s",
            "--max-chars",
            "-d",
            "--delimiter",
            "-E",
            "-a",
            "--arg-file",
            "-J",
        }
    ),
}

_ASSIGNMENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=\S*")
_DURATION_RE = re.compile(r"^\d+(?:\.\d+)?[smhd]?$")
_FALSE_VALUES = frozenset({"false", "0", "no", "off"})
_SHELLS = frozenset({"sh", "bash", "zsh", "dash", "ksh", "ash", "fish"})
#: Directories whose recursive deletion is catastrophic.  Deeper paths are
#: judged separately: home trees are protected in full, other system
#: subtrees are not, so routine cleanup such as ``rm -rf /tmp/build`` works.
_SYSTEM_DIRS = frozenset(
    {
        "/",
        "/bin",
        "/boot",
        "/dev",
        "/etc",
        "/home",
        "/lib",
        "/lib64",
        "/opt",
        "/proc",
        "/root",
        "/run",
        "/sbin",
        "/srv",
        "/sys",
        "/usr",
        "/var",
    }
)
#: Trees that are not recoverable by reinstalling a package, plus the
#: credential stores, protected *recursively*.  Other system subtrees stay
#: deletable because that is routine cleanup: ``/etc/nginx/cache``,
#: ``/srv/app/out``, ``/var/log/app``, ``/var/tmp/cache`` and ``/tmp/build``
#: are all allowed (#6 review).
_PROTECTED_TREES = (
    "/bin",
    "/boot",
    "/dev",
    "/etc/ssh",
    "/etc/sudoers",
    "/etc/systemd",
    "/lib",
    "/lib32",
    "/lib64",
    "/libx32",
    "/proc",
    "/sbin",
    "/sys",
    "/usr/bin",
    "/usr/lib",
    "/usr/lib32",
    "/usr/lib64",
    "/usr/libx32",
    "/usr/libexec",
    "/usr/sbin",
    "/var/lib",
)
_HOME_PREFIXES = ("/home/", "/root/")
_HOME_VARS = frozenset({"$HOME", "${HOME}"})
_HOME_VAR_PREFIXES = ("$HOME/", "${HOME}/")
#: Characters the shell expands in a path: glob (``*?[``) and brace
#: expansion (``{a,b}``).  Any of them means the deleted set is chosen by
#: the shell, not by the caller of this module.
_WILDCARD_CHARS = "*?[{"
#: POSIX keeps exactly two leading slashes through ``normpath``, but the
#: kernel treats ``//etc`` as ``/etc``, so runs are collapsed first.
_SLASH_RUN_RE = re.compile(r"/{2,}")
#: ``../..`` and deeper: a target made only of parent segments has no
#: knowable depth, so it is treated like ``..``.
_DOT_DOT_ONLY_RE = re.compile(r"(?:\.\.)(?:/\.\.)*")
_MAX_SHELL_C_DEPTH = 4


def _as_text(value: str | bytes | None) -> str:
    """Decode a captured stream value, tolerating the bytes form."""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value or ""


#: ``name()`` at the start of a segment is a function definition, whose
#: body is a command list of its own.
_FUNCTION_HEADER_RE = re.compile(r"^[A-Za-z_][\w.-]*\s*\(\s*\)\s*")
#: ``case <word> in`` opens a case statement; each arm is ``pattern) cmd``.
_CASE_HEADER_RE = re.compile(r"^case\b[^\n]*?\bin\b\s+")
_CASE_ARM_RE = re.compile(r"^[^()\s]+\)\s*")


def _strip_group_wrappers(segment: str) -> str:
    """Remove the shell's grouping constructs from the edge of a segment.

    ``( rm -rf / )``, ``{ rm -rf /; }``, ``! rm -rf /``, ``f() { rm -rf /; }``
    and ``case x in a) rm -rf /;; esac`` otherwise leave ``(rm``, ``!``,
    ``f()``, ``a)`` or ``case`` as the command word and hide the ``rm``
    (#6 review).  Only edge constructs are removed, so a
    ``find -exec … {} +`` payload keeps its braces.

    Args:
        segment: One segment produced by :func:`_split_segments`.

    Returns:
        The segment with function headers, case headers and arms, and
        leading ``( { !`` / trailing ``) }`` removed.
    """
    text = _FUNCTION_HEADER_RE.sub("", segment)
    text = _CASE_HEADER_RE.sub("", text)
    text = _CASE_ARM_RE.sub("", text)
    return text.lstrip(_GROUP_LEAD_CHARS + " \t").rstrip(_GROUP_TRAIL_CHARS + " \t")


def _join_continuations(segment: str) -> str:
    """Join backslash-newline continuations the way the shell does.

    ``shlex`` keeps the pair inside the token, so a continued
    ``rm -rf \\`` newline ``/`` would yield a target containing a newline and
    slip past the classifier (#6 review).

    Args:
        segment: One raw shell segment.

    Returns:
        The segment with backslash-newline pairs removed.
    """
    return segment.replace("\\\n", "").replace("\\\r\n", "")


def _split_segments(command: str) -> list[str]:
    """Split *command* on shell separators that appear outside quotes.

    The shell ends a command at ``;``, ``&``, ``&&``, ``||``, ``|`` and a
    newline, but only outside quotes: a commit message may legitimately
    contain any of them as text (#6 review).  ``2>&1`` and ``&>file`` split
    too, which is harmless — the fragments are not commands that the deny
    list recognises.

    Args:
        command: The raw command string.

    Returns:
        The command segments, in order; empty segments are included and
        skipped by the caller.
    """
    segments: list[str] = []
    current: list[str] = []
    index = 0
    in_single_quote = False
    in_double_quote = False
    while index < len(command):
        char = command[index]
        if in_single_quote or in_double_quote:
            current.append(char)
            if char == "'" and in_single_quote:
                in_single_quote = False
            elif char == '"' and in_double_quote:
                in_double_quote = False
            index += 1
        elif char == "'":
            in_single_quote = True
            current.append(char)
            index += 1
        elif char == '"':
            in_double_quote = True
            current.append(char)
            index += 1
        elif char == "\\":
            # An escaped separator is literal, e.g. ``find -exec … \\;``.
            current.append(command[index : index + 2])
            index += 2
        elif char in _SEGMENT_DELIMITERS:
            segments.append("".join(current))
            current = []
            index += 1
        else:
            current.append(char)
            index += 1
    segments.append("".join(current))
    return segments


def _has_unquoted_device_redirect(segment: str) -> bool:
    """Whether *segment* redirects output to a raw ``/dev/sd*`` device.

    The redirect operator is only special outside quotes, so ``echo
    '> /dev/sda'`` is text while ``echo x > /dev/sda`` is a device
    overwrite.  Quote state is tracked the same way as
    :func:`_split_segments`.

    Args:
        segment: One shell segment.

    Returns:
        True when an unquoted ``>``/``>>`` targets ``/dev/sd[a-z]``.
    """
    index = 0
    in_single_quote = False
    in_double_quote = False
    while index < len(segment):
        char = segment[index]
        if in_single_quote:
            in_single_quote = char != "'"
        elif in_double_quote:
            in_double_quote = char != '"'
        elif char == "'":
            in_single_quote = True
        elif char == '"':
            in_double_quote = True
        elif char == "\\":
            index += 1
        elif char == ">" and re.match(r">{1,2}\s*/dev/sd[a-z]", segment[index:]):
            return True
        index += 1
    return False


def _has_pipe_to_shell(command: str) -> bool:
    """Whether *command* pipes ``curl``/``wget`` output into a shell.

    The check is quote-aware: ``echo 'curl x | bash'`` is text, while
    ``curl x | sudo bash`` is a pipe into a shell.  ``||`` is a command
    separator, not a pipe.

    Args:
        command: The raw command string.

    Returns:
        True when a pipe's left command is ``curl``/``wget`` and its right
        command is a shell.
    """
    index = 0
    segment_start = 0
    pipeline_has_fetch = False
    in_single_quote = False
    in_double_quote = False
    while index < len(command):
        char = command[index]
        if in_single_quote:
            in_single_quote = char != "'"
        elif in_double_quote:
            in_double_quote = char != '"'
        elif char == "'":
            in_single_quote = True
        elif char == '"':
            in_double_quote = True
        elif char == "\\":
            index += 1
        elif command.startswith("||", index):
            index += 1
            segment_start = index + 1
            pipeline_has_fetch = False
        elif char == "|":
            left = command[segment_start:index]
            right = command[index + 1 :].lstrip("& \t")
            left_name = _command_name(_strip_group_wrappers(_join_continuations(left)))
            right_name = _command_name(_strip_group_wrappers(_join_continuations(right)))
            pipeline_has_fetch = pipeline_has_fetch or left_name in {"curl", "wget"}
            if pipeline_has_fetch and right_name in _SHELLS:
                return True
            segment_start = index + 1
        elif char in ";&\n":
            segment_start = index + 1
            pipeline_has_fetch = False
        index += 1
    return False


def _tokenize(segment: str) -> list[str]:
    """Split a shell segment into words, tolerating unbalanced quotes."""
    try:
        return shlex.split(segment, posix=True)
    except ValueError:
        return segment.split()


def _skip_command_prefix(words: list[str]) -> int:
    """Return the index of the command that actually runs.

    Skips wrapper programs (``sudo``, ``env``, ``nice``, ``timeout``,
    ``xargs``, …), their options and values, and leading ``VAR=value``
    assignments, so ``sudo -u root rm`` and ``timeout 5 rm`` are seen as
    an ``rm`` invocation (#191 review).

    Args:
        words: Tokenised command segment.

    Returns:
        Index of the first token that is not a wrapper, option, or
        assignment.
    """
    index = 0
    while index < len(words):
        word = words[index]
        if _ASSIGNMENT_RE.fullmatch(word):
            index += 1
            continue
        if word in _COMPOUND_KEYWORDS:
            index += 1
            continue
        wrapper = os.path.basename(word)
        if wrapper not in _WRAPPERS:
            break
        index += 1
        value_options = _WRAPPER_VALUE_OPTIONS.get(wrapper, frozenset())
        if wrapper == "timeout" and index < len(words) and _DURATION_RE.match(words[index]):
            index += 1
        while index < len(words):
            token = words[index]
            if token == "--":
                index += 1
                break
            if token.startswith("-") and token != "-":
                index += 1
                if token in value_options and index < len(words):
                    index += 1
                continue
            break
        # ``timeout`` accepts its duration after options; ``env`` accepts
        # assignments after its options.
        if wrapper == "timeout" and index < len(words) and _DURATION_RE.match(words[index]):
            index += 1
        while index < len(words) and _ASSIGNMENT_RE.fullmatch(words[index]):
            index += 1
    return index


def _command_tail(segment: str) -> str:
    """Return *segment* from its resolved command word onward.

    Wrapper options (``env -i``, ``nice -n 5``, ``timeout 5``, …) are
    removed so command-position patterns also see the real command.  The
    original word boundaries are preserved with shell quoting.

    Args:
        segment: One shell segment.

    Returns:
        The command and its arguments, or an empty string when the segment
        has no command word.
    """
    words = _tokenize(segment)
    start = _skip_command_prefix(words)
    if start >= len(words):
        return ""
    return " ".join(shlex.quote(word) for word in words[start:])


def _rm_is_dangerous(
    words: list[str],
    *,
    brace_target: bool = False,
    appended_targets: bool = False,
) -> bool:
    """Whether tokens starting at an ``rm`` invocation force-delete protected paths.

    Args:
        words: Tokens beginning with the ``rm`` command word.
        brace_target: Count a ``{}`` target as protected.  True for a
            ``find -exec``/``-execdir`` payload, where ``{}`` expands to the
            matched paths — the tree-deleting idiom (#191 review).
        appended_targets: The operands are supplied by a wrapper rather than
            written here (``xargs``).  ``find / | xargs rm -rf`` then has no
            safe reading, since the caller cannot see what is deleted
            (#6 review).

    Returns:
        True when recursive and force flags are combined with a target under
        root, home, a wildcard, or (when enabled) ``{}``.
    """
    recursive = force = False
    targets: list[str] = []
    end_of_options = False
    for token in words[1:]:
        if end_of_options:
            targets.append(token)
        elif token == "--":
            end_of_options = True
        elif token.startswith("--"):
            name, _, value = token[2:].partition("=")
            enabled = value.lower() not in _FALSE_VALUES
            # GNU accepts any unambiguous prefix, so ``--rec`` and ``--f``
            # select the same flags as ``--recursive`` and ``--force``.
            if "recursive".startswith(name) and name:
                recursive = recursive or enabled
            elif "force".startswith(name) and name:
                force = force or enabled
        elif token.startswith("-") and token != "-":
            recursive = recursive or "r" in token or "R" in token
            force = force or "f" in token
        else:
            targets.append(token)

    if not (recursive and force):
        return False
    if appended_targets:
        return True
    return any(_target_is_protected(target, brace_target=brace_target) for target in targets)


def _is_under(path: str, tree: str) -> bool:
    """Whether *path* is *tree* itself or inside it, on a path boundary."""
    return path == tree or path.startswith(tree + "/")


def _wildcard_index(target: str) -> int:
    """Index of the first shell-expanded character in *target*, or ``-1``."""
    positions = [target.find(char) for char in _WILDCARD_CHARS if char in target]
    return min(positions, default=-1)


def _target_is_protected(target: str, *, brace_target: bool = False) -> bool:
    """Whether deleting *target* recursively and forcibly is catastrophic.

    Only the paths whose loss takes a machine or a home directory with it
    are protected — root, the system directory names themselves, the trees
    that cannot be reinstalled (``/usr/bin``, ``/lib*``, ``/boot``, …),
    anything under a home directory, and the shell spellings that expand to
    those (``//etc``, ``./``, ``../..``, ``/et?``, ``/{etc,usr}``).  A
    concrete path elsewhere (``/tmp/build``, ``/srv/app/out``,
    ``/etc/nginx/cache``) is ordinary cleanup and stays allowed (#6).

    Args:
        target: One ``rm`` operand, after shell dequoting.
        brace_target: Treat ``{}`` as protected (a ``find -exec`` payload,
            where it expands to the matched paths).

    Returns:
        True when the target is protected.
    """
    if brace_target and target == "{}":
        return True

    # ``//etc`` is ``/etc`` to the kernel, but POSIX keeps exactly two
    # leading slashes through ``normpath``; collapse runs before comparing.
    target = _SLASH_RUN_RE.sub("/", target)
    if target.startswith("~"):
        return True
    if target in _HOME_VARS or target.startswith(_HOME_VAR_PREFIXES):
        return True

    wildcard_at = _wildcard_index(target)
    if wildcard_at >= 0:
        if target.startswith("/") and any(
            char in target.lstrip("/").split("/", 1)[0] for char in _WILDCARD_CHARS
        ):
            # ``/et?``, ``/tm*`` and ``/{etc,usr}`` glob the root level: the
            # shell chooses the deleted set, so the pattern is refused.
            return True
        raw_prefix = target[:wildcard_at].rstrip("/")
        # Normalise so ``/tmp/../*`` is judged as ``/*``.
        prefix = posixpath.normpath(raw_prefix) if raw_prefix else ""
        if (
            prefix in ("", ".", "..", "/")
            or prefix.startswith("~")
            or prefix in _HOME_VARS
            or prefix in _SYSTEM_DIRS
            or prefix.startswith(_HOME_PREFIXES)
            or any(_is_under(prefix, tree) for tree in _PROTECTED_TREES)
        ):
            return True
        # Judge the literal prefix: ``/var/log/app/*`` deletes a subtree of
        # an application directory, which is cleanup, not catastrophe.
        target = prefix

    normalized = posixpath.normpath(target)
    if normalized in (".", "..") or _DOT_DOT_ONLY_RE.fullmatch(normalized):
        return True
    return (
        normalized in _SYSTEM_DIRS
        or normalized.startswith(_HOME_PREFIXES)
        or any(_is_under(normalized, tree) for tree in _PROTECTED_TREES)
    )


def _find_exec_payloads(words: list[str]) -> list[list[str]]:
    """Return the command payloads of ``find -exec``/``-execdir`` clauses."""
    payloads: list[list[str]] = []
    index = 0
    while index < len(words):
        if words[index] in ("-exec", "-execdir"):
            payload: list[str] = []
            index += 1
            while index < len(words) and words[index] not in (";", "+"):
                payload.append(words[index])
                index += 1
            if payload:
                payloads.append(payload)
        index += 1
    return payloads


def _command_name(segment: str) -> str | None:
    """Return the basename of the command that actually runs, if any."""
    words = _tokenize(segment)
    command = _skip_command_prefix(words)
    if command >= len(words):
        return None
    return os.path.basename(words[command])


def _segment_is_dangerous_rm(segment: str, depth: int = 0) -> bool:
    """Whether *segment* contains a dangerous ``rm`` at any command position.

    Covers a plain invocation, one behind a wrapper, and the payload of
    ``find -exec``/``-execdir`` — including a wrapper around the payload
    command (``find / -exec sudo rm -rf {} +``) and a shell payload
    (``find . -exec sh -c 'rm -rf /' +``).

    Args:
        segment: One shell segment (already split on operators).
        depth: Current ``sh -c`` nesting depth, so a shell payload found
            inside ``-exec`` cannot restart the recursion budget.

    Returns:
        True when a dangerous ``rm`` is found.
    """
    words = _tokenize(segment)
    command = _skip_command_prefix(words)
    if command >= len(words):
        return False

    name = os.path.basename(words[command])
    if name == "rm":
        # ``xargs rm -rf`` has no operands of its own; the wrapper supplies
        # whatever the pipeline produced, so the call cannot be judged safe.
        return _rm_is_dangerous(
            words[command:],
            appended_targets=any(os.path.basename(word) == "xargs" for word in words[:command]),
        )
    if name == "find":
        for payload in _find_exec_payloads(words):
            start = _skip_command_prefix(payload)
            if start >= len(payload):
                continue
            if os.path.basename(payload[start]) == "rm" and _rm_is_dangerous(
                payload[start:], brace_target=True
            ):
                return True
            shell_payload = _shell_c_payload(payload)
            if shell_payload is not None and depth < _MAX_SHELL_C_DEPTH:
                _validate(shell_payload, depth + 1)
    return False


def _read_balanced(command: str, start: int) -> tuple[str, int]:
    """Return the body of a ``$( … )`` starting at *start* and the next index."""
    depth = 1
    index = start
    while index < len(command):
        char = command[index]
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                return command[start:index], index + 1
        index += 1
    return command[start:], len(command)


def _command_substitutions(command: str) -> list[str]:
    """Return the bodies of ``$( … )`` and backtick substitutions.

    A substitution body is a command in its own right, so it is validated
    like one; a ``shlex`` tokenizer cannot see it (#6 review).  Quoting is
    tracked the way the shell does it: single quotes disable substitution,
    double quotes allow it, and a quote character inside the other kind of
    quote is literal (so ``echo "it's $(date)"`` still expands).

    Args:
        command: One shell segment.

    Returns:
        The raw command strings of every substitution, in source order.
    """
    bodies: list[str] = []
    index = 0
    in_single_quote = False
    in_double_quote = False
    while index < len(command):
        char = command[index]
        if in_single_quote:
            in_single_quote = char != "'"
            index += 1
            continue
        if char == "'" and not in_double_quote:
            in_single_quote = True
            index += 1
            continue
        if char == '"':
            in_double_quote = not in_double_quote
            index += 1
            continue
        if char == "\\":
            index += 2
            continue
        if char == "$" and command.startswith("$(", index):
            body, index = _read_balanced(command, index + 2)
            bodies.append(body)
            continue
        if char == "`":
            end = command.find("`", index + 1)
            if end == -1:
                break
            bodies.append(command[index + 1 : end])
            index = end + 1
            continue
        index += 1
    return bodies


def _shell_c_payload(words: list[str]) -> str | None:
    """Return the command string of ``sh -c …``, if this is that shape."""
    command = _skip_command_prefix(words)
    if command >= len(words):
        return None
    if os.path.basename(words[command]) not in _SHELLS:
        return None
    rest = words[command + 1 :]
    for index, token in enumerate(rest):
        # ``-c`` may be clustered with other short flags (``-lc``, ``-ec``),
        # and a shell only accepts ``-c`` as a short flag (#6 review).
        if (
            token.startswith("-")
            and not token.startswith("--")
            and "c" in token[1:]
            and index + 1 < len(rest)
        ):
            return rest[index + 1]
    return None


def validate_command(command: str) -> None:
    """Raise ``ValueError`` if *command* matches a known-dangerous pattern.

    Skipped entirely when ``BASHTOOL_UNSAFE`` is set in the environment.

    Args:
        command: Raw shell command string.

    Raises:
        ValueError: With a human-readable reason describing why the command
            was rejected.
    """
    if _is_unsafe_mode():
        return

    _validate(command, 0)


def _validate(command: str, depth: int) -> None:
    """Run the deny-list checks at recursion *depth* (``sh -c`` payloads).

    Args:
        command: The command string to check.
        depth: Current ``sh -c`` nesting depth.
    """
    # 1. Checks that need the unsplit command
    for pattern, reason in _FULL_COMMAND_PATTERNS:
        if pattern.search(command):
            raise ValueError(f"Dangerous command blocked: {reason}")
    if _has_pipe_to_shell(command):
        raise ValueError("Dangerous command blocked: pipe-to-shell execution detected")

    # 2. Segment by shell operators and check each part
    segments = _split_segments(command)
    for segment in segments:
        stripped = _strip_group_wrappers(_join_continuations(segment))
        if not stripped:
            continue
        if _has_unquoted_device_redirect(stripped):
            raise ValueError("Dangerous command blocked: Device overwrite")
        if _segment_is_dangerous_rm(stripped, depth):
            raise ValueError(
                "Dangerous command blocked: Recursive forced deletion of "
                "root, home, or wildcard paths"
            )
        if depth < _MAX_SHELL_C_DEPTH:
            # ``$(rm -rf /)`` and ``` `rm -rf /` ``` run just as surely as
            # ``sh -c ...``; validate each body as its own command.
            for body in _command_substitutions(stripped):
                _validate(body, depth + 1)
        command_name = _command_name(stripped)
        if command_name == "eval":
            raise ValueError("Dangerous command blocked: Arbitrary code evaluation")
        if command_name == "exec":
            raise ValueError("Dangerous command blocked: Process replacement via exec")
        if command_name is not None:
            reason = _COMMAND_NAME_REASONS.get(command_name)
            if reason is None and command_name.startswith("mkfs."):
                reason = "Filesystem formatting"
            if reason is not None:
                raise ValueError(f"Dangerous command blocked: {reason}")
        payload = _shell_c_payload(_tokenize(stripped))
        if payload is not None and depth < _MAX_SHELL_C_DEPTH:
            _validate(payload, depth + 1)
        command_tail = _command_tail(stripped)
        for pattern, reason in DANGER_PATTERNS:
            if pattern.search(stripped) or (command_tail and pattern.search(command_tail)):
                raise ValueError(f"Dangerous command blocked: {reason}")


# Backward-compatible alias
_validate_command = validate_command


def truncate(text: str, max_bytes: int = MAX_OUTPUT_BYTES) -> str:
    """Truncate *text* to at most *max_bytes* UTF-8 bytes.

    If truncation occurs, a marker is appended so the caller knows the
    output was clipped.

    Args:
        text: The string to truncate.
        max_bytes: Maximum number of UTF-8 bytes allowed.

    Returns:
        The (possibly truncated) string.
    """
    encoded = text.encode("utf-8", errors="replace")
    if len(encoded) <= max_bytes:
        return text
    truncated = encoded[:max_bytes].decode("utf-8", errors="ignore")
    return truncated + "\n... [output truncated]"


# Backward-compatible alias
_truncate = truncate


# ---------------------------------------------------------------------------
# Timeout handling
# ---------------------------------------------------------------------------


class CommandTimeoutError(TimeoutError):
    """Raised when a command exceeds its timeout and is killed.

    A timeout is a failure, not a result: callers that key on an exit status
    must not mistake a killed command for one that ran (#188).  The partial
    output is carried on the exception rather than discarded, so a caller
    that wants it can read :attr:`stdout` / :attr:`stderr` or call
    :meth:`to_dict`.

    Attributes:
        command: The command that timed out.
        timeout: The timeout in seconds.
        stdout: Captured standard output (truncated at 64 KB).
        stderr: Captured standard error (truncated at 64 KB).
        exit_code: ``-1``; a killed process has no exit status.
        timed_out: Always ``True``.
    """

    def __init__(
        self,
        command: str,
        timeout: int,
        stdout: str = "",
        stderr: str = "",
        exit_code: int = -1,
    ) -> None:
        self.command = command
        self.timeout = timeout
        self.stdout = truncate(stdout)
        self.stderr = truncate(stderr)
        self.exit_code = exit_code
        self.timed_out = True

        parts = [f"Command timed out after {timeout}s and was killed: {command}"]
        if self.stdout:
            parts.append(f"stdout:\n{self.stdout}")
        if self.stderr:
            parts.append(f"stderr:\n{self.stderr}")
        super().__init__("\n".join(parts))

    def to_dict(self) -> dict:
        """Return the timeout as the dict an ``execute()`` caller would have had."""
        return {
            "stdout": self.stdout,
            "stderr": self.stderr,
            "exit_code": self.exit_code,
            "timed_out": True,
        }


def _kill_process_tree(proc: subprocess.Popen, grace: float = 0.5) -> None:
    """Kill *proc* and everything it started.

    ``shell=True`` makes the immediate child a shell; terminating only that
    PID leaves the command it launched running (#190).  The child is started
    in its own session, so its process group is exactly the command's tree:
    SIGTERM the group, give it a moment, then SIGKILL whatever is left.

    Args:
        proc: The process returned by ``Popen(start_new_session=True)``.
        grace: Seconds between SIGTERM and SIGKILL.
    """
    if os.name != "posix":  # pragma: no cover - Windows has no process groups
        proc.kill()
        return

    try:
        pgid = os.getpgid(proc.pid)
    except ProcessLookupError:
        return

    try:
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        return

    # Wait for the *group*, not the shell: the shell exits on SIGTERM at
    # once, which used to end the grace period after ~20 ms and deny a
    # grandchild the cleanup time the grace exists for (#10).  ``poll()``
    # reaps the shell so its zombie cannot keep the group alive.
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        proc.poll()
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.02)

    # Something may ignore SIGTERM; kill the group unconditionally rather
    # than trusting any member's exit.
    with contextlib.suppress(ProcessLookupError):
        os.killpg(pgid, signal.SIGKILL)


# ---------------------------------------------------------------------------
# Bounded capture and process execution
# ---------------------------------------------------------------------------


def _stream_reader(stream, limit: int, sink: dict[str, bytearray], key: str, ctx=None) -> None:
    """Drain *stream* into ``sink[key]`` keeping at most *limit* bytes."""
    buf = sink[key]
    read = getattr(stream, "read1", stream.read)
    try:
        while True:
            chunk = read(8192)
            if not chunk:
                break
            if isinstance(chunk, str):
                chunk = chunk.encode("utf-8", errors="replace")
            remaining = limit - len(buf)
            if remaining > 0:
                part = chunk[:remaining]
                buf.extend(part)
                if ctx is not None and hasattr(ctx, "report_result"):
                    ctx.report_result({"stream": key, "text": _as_text(part)})
    except (OSError, ValueError):
        pass
    finally:
        with contextlib.suppress(Exception):
            stream.close()


def _communicate_bounded(
    proc: subprocess.Popen,
    timeout: int,
    max_bytes: int,
    ctx=None,
) -> tuple[bytes, bytes, bool]:
    """Wait for *proc* while draining stdout/stderr with a byte cap.

    Returns ``(stdout_bytes, stderr_bytes, timed_out)``.  At most
    ``max_bytes + 1`` bytes are buffered per stream; the extra byte lets
    :func:`truncate` detect that output was clipped.  Reader threads are
    daemon threads so an escaped descendant holding a pipe open cannot
    stall the caller.
    """
    limit = max_bytes + 1
    sink: dict[str, bytearray] = {
        "stdout": bytearray(),
        "stderr": bytearray(),
    }
    threads: list[threading.Thread] = []
    for key, stream in (("stdout", proc.stdout), ("stderr", proc.stderr)):
        if stream is None:
            continue
        thread = threading.Thread(
            target=_stream_reader,
            args=(stream, limit, sink, key, ctx),
            daemon=True,
        )
        thread.start()
        threads.append(thread)

    timed_out = False
    cancelled = False
    end = time.monotonic() + timeout
    while True:
        cancelled = bool(ctx is not None and ctx.cancelled)
        remaining = end - time.monotonic()
        if cancelled or remaining <= 0:
            timed_out = not cancelled
            _kill_process_tree(proc)
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=1.0)
            break
        try:
            proc.wait(timeout=min(remaining, 0.1) if ctx is not None else remaining)
            break
        except subprocess.TimeoutExpired:
            continue

    deadline = time.monotonic() + 1.0
    for thread in threads:
        thread.join(timeout=max(0.0, deadline - time.monotonic()))

    if cancelled:
        ctx.check_cancelled()
    return bytes(sink["stdout"]), bytes(sink["stderr"]), timed_out


def _validate_cwd(cwd: str | None) -> None:
    """Raise ``FileNotFoundError`` unless *cwd* is an existing directory."""
    if cwd is None:
        return
    if not cwd or not Path(cwd).is_dir():
        raise FileNotFoundError(f"Working directory does not exist or is not a directory: {cwd}")


def _validate_timeout(timeout: int | float) -> None:
    """Raise ``ValueError`` unless *timeout* is a positive number of seconds.

    ``subprocess.wait(timeout=0)`` kills an otherwise healthy command
    immediately, and a negative value reports a nonsensical
    ``timed out after -1s``.  Both are caller errors, so reject them before
    the process is spawned.

    Args:
        timeout: Requested wall-clock limit.

    Raises:
        ValueError: If *timeout* is not a positive number.
    """
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        raise ValueError(f"timeout must be a positive number of seconds, got {timeout!r}")
    try:
        valid = math.isfinite(timeout) and timeout > 0
    except OverflowError:
        valid = False
    if not valid:
        raise ValueError(f"timeout must be a positive number of seconds, got {timeout!r}")


def _popen(command: str | Sequence[str], *, shell: bool, cwd: str | None) -> subprocess.Popen:
    """Validate *cwd* and spawn *command* in its own session with piped output."""
    _validate_cwd(cwd)
    return subprocess.Popen(
        command,
        shell=shell,
        # A tool call is non-interactive.  Inheriting the parent's stdin lets
        # a child consume the JSON-RPC stream when the server uses stdio
        # transport, so hand it an immediate EOF instead.
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=cwd,
        # Own session ⇒ own process group ⇒ timeout kills the whole tree.
        start_new_session=os.name == "posix",
    )


# ---------------------------------------------------------------------------
# Asynchronous jobs
# ---------------------------------------------------------------------------

#: Bytes retained per stream for a running or finished job.  Older output is
#: dropped and reported through the ``lost_bytes`` field of :meth:`BashTool.job`.
MAX_JOB_BUFFER_BYTES = 1_048_576  # 1 MiB
#: Jobs that may run at once per :class:`BashTool`.
MAX_RUNNING_JOBS = 16
#: Finished jobs kept for polling; the oldest are forgotten first.
MAX_FINISHED_JOBS = 32
_CANCEL_WAIT_SECONDS = 5.0
_MAX_POLL_WAIT = 30.0
_STREAM_KEYS = ("stdout", "stderr")


class _Stream:
    """Output of one pipe: the retained tail plus its absolute start offset."""

    def __init__(self) -> None:
        self.buf = bytearray()
        self.base = 0  # absolute offset of ``buf[0]``

    @property
    def total(self) -> int:
        return self.base + len(self.buf)

    def append(self, chunk: bytes, cap: int) -> None:
        self.buf.extend(chunk)
        excess = len(self.buf) - cap
        if excess > 0:
            del self.buf[:excess]
            self.base += excess


class _Job:
    """A background process with independently incremental stdout/stderr."""

    def __init__(self, proc: subprocess.Popen, label: str, timeout: float, cap: int) -> None:
        self.id = secrets.token_hex(4)
        self.proc = proc
        self.label = label
        self.timeout = timeout
        self.cap = cap
        self.streams = {"stdout": _Stream(), "stderr": _Stream()}
        self.cond = threading.Condition()
        self.done = False
        self.timed_out = False
        self.cancelled = False
        self.finished_at = 0.0

    def _read(self, key: str, pipe) -> None:
        read = getattr(pipe, "read1", pipe.read)
        try:
            while True:
                chunk = read(8192)
                if not chunk:
                    break
                with self.cond:
                    self.streams[key].append(chunk, self.cap)
                    self.cond.notify_all()
        except (OSError, ValueError):
            pass
        finally:
            with contextlib.suppress(Exception):
                pipe.close()

    def start(self) -> None:
        readers = [
            threading.Thread(target=self._read, args=(key, pipe), daemon=True)
            for key, pipe in (("stdout", self.proc.stdout), ("stderr", self.proc.stderr))
            if pipe is not None
        ]
        for thread in readers:
            thread.start()
        threading.Thread(target=self._watch, args=(readers,), daemon=True).start()

    def _watch(self, readers: list[threading.Thread]) -> None:
        try:
            try:
                self.proc.wait(timeout=self.timeout)
            except subprocess.TimeoutExpired:
                with self.cond:
                    self.timed_out = not self.cancelled
                _kill_process_tree(self.proc)
                with contextlib.suppress(subprocess.TimeoutExpired):
                    self.proc.wait(timeout=1.0)
            # The shell is gone; sweep anything it left in the group so a job
            # never leaks background descendants.
            if os.name == "posix":
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(self.proc.pid, signal.SIGKILL)
            deadline = time.monotonic() + 1.0
            for thread in readers:
                thread.join(timeout=max(0.0, deadline - time.monotonic()))
        except Exception:  # pragma: no cover - defensive cleanup
            with contextlib.suppress(Exception):
                _kill_process_tree(self.proc, grace=0.1)
            with contextlib.suppress(Exception):
                self.proc.wait(timeout=1.0)
            raise
        finally:
            with self.cond:
                self.done = True
                self.finished_at = time.monotonic()
                self.cond.notify_all()
            with _LIVE_JOBS_LOCK:
                _LIVE_JOBS.discard(self)

    def wait(self, timeout: float | None) -> bool:
        with self.cond:
            return self.cond.wait_for(lambda: self.done, timeout=timeout)

    def cancel(self) -> None:
        with self.cond:
            if self.done:
                return
            # If the timeout already fired, keep reporting timed_out; if the
            # process already exited, let the watcher publish its real exit
            # code.  Whichever event won the race is what the caller sees.
            if not self.timed_out and self.proc.poll() is None:
                self.cancelled = True
        _kill_process_tree(self.proc)
        self.wait(_CANCEL_WAIT_SECONDS)

    def snapshot(self, offsets: tuple[int, int], max_bytes: int, wait: float = 0.0) -> dict:
        """Return output past *offsets* (stdout, stderr); optionally wait for news."""
        with self.cond:
            # Reject a cursor beyond currently produced output before waiting,
            # so a future cursor cannot block until output catches up to it
            # and silently skip bytes.
            for key, offset in zip(_STREAM_KEYS, offsets, strict=True):
                if offset > self.streams[key].total:
                    raise ValueError(f"cursor is beyond the output produced for {key}")
            if wait > 0 and not self.done:
                self.cond.wait_for(
                    lambda: (
                        self.done
                        or any(
                            self.streams[k].total > o
                            for k, o in zip(_STREAM_KEYS, offsets, strict=True)
                        )
                    ),
                    timeout=wait,
                )
            result: dict = {"job_id": self.id}
            ends: list[int] = []
            lost_total = 0
            for key, offset in zip(_STREAM_KEYS, offsets, strict=True):
                stream = self.streams[key]
                if offset > stream.total:
                    raise ValueError(f"cursor is beyond the output produced for {key}")
                lost = max(0, stream.base - offset)
                start = offset + lost
                rel = start - stream.base
                chunk = bytes(stream.buf[rel : rel + max_bytes])
                if not (self.done and start + len(chunk) == stream.total):
                    # Hold back a partial multi-byte character for the next poll.
                    chunk = chunk[: _complete_utf8_length(chunk)]
                result[key] = chunk.decode("utf-8", errors="replace")
                ends.append(start + len(chunk))
                lost_total += lost
            result["cursor"] = f"{ends[0]}:{ends[1]}"
            result["running"] = not self.done
            if self.done:
                code = self.proc.returncode
                result["exit_code"] = (
                    -1 if self.timed_out or self.cancelled or code is None else code
                )
            if self.timed_out:
                result["timed_out"] = True
            if self.cancelled:
                result["cancelled"] = True
            if lost_total:
                result["lost_bytes"] = lost_total
        return result


def _complete_utf8_length(data: bytes) -> int:
    """Length of *data* without a trailing incomplete UTF-8 sequence."""
    for back in range(1, min(4, len(data)) + 1):
        byte = data[-back]
        if byte & 0xC0 == 0x80:  # continuation byte, keep looking for the lead
            continue
        need = 4 if byte >= 0xF0 else 3 if byte >= 0xE0 else 2 if byte >= 0xC0 else 1
        return len(data) - back if need > back else len(data)
    return len(data)


_LIVE_JOBS: set[_Job] = set()
_LIVE_JOBS_LOCK = threading.Lock()


@atexit.register
def _kill_live_jobs() -> None:  # pragma: no cover - interpreter shutdown
    with _LIVE_JOBS_LOCK:
        jobs = list(_LIVE_JOBS)
    for job in jobs:
        if job.proc.poll() is None:
            with contextlib.suppress(Exception):
                _kill_process_tree(job.proc, grace=0.1)


class _JobTable:
    """Bounded registry of background jobs for one :class:`BashTool`."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._jobs: dict[str, _Job] = {}
        self._starting = 0

    def start(self, spawn: Callable[[], subprocess.Popen], label: str, timeout: float) -> _Job:
        with self._lock:
            running = sum(not j.done for j in self._jobs.values())
            if running + self._starting >= MAX_RUNNING_JOBS:
                raise RuntimeError(f"too many running jobs (max {MAX_RUNNING_JOBS})")
            self._starting += 1
        proc: subprocess.Popen | None = None
        reserved = True
        try:
            proc = spawn()
            job = _Job(proc, label, timeout, MAX_JOB_BUFFER_BYTES)
            with self._lock:
                finished = sorted(
                    (j for j in self._jobs.values() if j.done), key=lambda j: j.finished_at
                )
                for old in finished[: max(0, len(finished) - MAX_FINISHED_JOBS + 1)]:
                    del self._jobs[old.id]
                while job.id in self._jobs:
                    job.id = secrets.token_hex(4)
                self._jobs[job.id] = job
                self._starting -= 1
                reserved = False
        except BaseException:
            if reserved:
                with self._lock:
                    self._starting -= 1
            if proc is not None:
                with contextlib.suppress(Exception):
                    _kill_process_tree(proc, grace=0.1)
            raise
        with _LIVE_JOBS_LOCK:
            _LIVE_JOBS.add(job)
        try:
            job.start()
        except BaseException:
            with self._lock:
                self._jobs.pop(job.id, None)
            with _LIVE_JOBS_LOCK:
                _LIVE_JOBS.discard(job)
            with contextlib.suppress(Exception):
                _kill_process_tree(proc, grace=0.1)
            raise
        return job

    def control(self, job_id: str, action: str, cursor: str | None, wait: float) -> dict:
        if action not in ("poll", "cancel"):
            raise ValueError("action must be 'poll' or 'cancel'")
        offsets = _parse_cursor(cursor)
        if isinstance(wait, bool) or not isinstance(wait, (int, float)):
            raise ValueError("wait must be a non-negative number")
        try:
            valid_wait = math.isfinite(wait) and wait >= 0
        except OverflowError:
            valid_wait = False
        if not valid_wait:
            raise ValueError("wait must be a non-negative number")
        with self._lock:
            job = self._jobs.get(job_id) if isinstance(job_id, str) else None
        if job is None:
            raise JobNotFoundError(f"unknown or expired job_id: {job_id!r}")
        if action == "cancel":
            job.cancel()
            wait = 0.0
        return job.snapshot(offsets, MAX_OUTPUT_BYTES, float(min(wait, _MAX_POLL_WAIT)))


def _parse_cursor(cursor: str | None) -> tuple[int, int]:
    if cursor is None or cursor == "":
        return (0, 0)
    if not isinstance(cursor, str):
        raise ValueError("cursor must be the value returned by the previous poll")
    try:
        out, err = cursor.split(":")
        offsets = (int(out), int(err))
    except ValueError:
        raise ValueError("cursor must be the value returned by the previous poll") from None
    if min(offsets) < 0:
        raise ValueError("cursor must be the value returned by the previous poll")
    return offsets


_CLASS_JOBS = _JobTable()  # class-level calls such as ``BashTool.execute(...)``


def _run_process(
    command: str | Sequence[str],
    *,
    shell: bool,
    timeout: int,
    cwd: str | None,
    max_bytes: int = MAX_OUTPUT_BYTES,
    ctx=None,
) -> dict:
    """Run *command* and return the standard structured result."""
    _validate_timeout(timeout)
    label = command if isinstance(command, str) else shlex.join(list(command))
    proc = _popen(command, shell=shell, cwd=cwd)
    stdout_raw, stderr_raw, timed_out = _communicate_bounded(proc, timeout, max_bytes, ctx)
    stdout = _as_text(stdout_raw)
    stderr = _as_text(stderr_raw)
    if timed_out:
        raise CommandTimeoutError(label, timeout, stdout, stderr)
    return {
        "stdout": truncate(stdout, max_bytes),
        "stderr": truncate(stderr, max_bytes),
        "exit_code": proc.returncode,
        "timed_out": False,
    }


def _start_job(
    jobs: _JobTable, command: str | Sequence[str], *, shell: bool, timeout: int, cwd: str | None
) -> dict:
    """Spawn *command* as a background job and return its handle."""
    _validate_timeout(timeout)
    label = command if isinstance(command, str) else shlex.join(list(command))
    job = jobs.start(lambda: _popen(command, shell=shell, cwd=cwd), label, timeout)
    return {"job_id": job.id, "running": True}


def _normalize_argv(argv: Sequence[str]) -> list[str]:
    """Validate and coerce an argv sequence to a list of strings."""
    if argv is None:
        raise TypeError("execute_command expects a sequence of arguments, not None")
    if isinstance(argv, (str, bytes, bytearray)):
        raise TypeError("execute_command expects a sequence of arguments, not a string")
    if isinstance(argv, (Mapping, set, frozenset)):
        raise TypeError("execute_command expects an ordered sequence of arguments")
    tokens = list(argv)
    if not tokens:
        raise ValueError("execute_command requires a non-empty argument sequence")
    if not all(isinstance(token, str) for token in tokens):
        raise TypeError("all arguments must be strings")
    if not tokens[0]:
        raise ValueError("execute_command requires a non-empty executable name")
    return tokens


def _check_allowlist(argv: list[str], allowed_commands: Iterable[str]) -> None:
    """Raise when ``argv[0]`` is not in *allowed_commands*."""
    executable = _normalize_executable(argv[0])
    allowed = {_normalize_executable(item) for item in allowed_commands}
    if executable not in allowed:
        raise CommandNotAllowedError(
            f"Executable {executable!r} is not in the allowed commands list"
        )


# ---------------------------------------------------------------------------
# BashTool
# ---------------------------------------------------------------------------


_EXECUTE_DOC = """Run a shell command line and return its captured output.

Uses ``/bin/sh`` (``shell=True``), so pipes, redirects, environment
expansion, ``&&`` chains, heredocs and Python or other interpreter scripts
work as they do in a terminal.  The deny-list is a safety net, not a
sandbox: it blocks known-destructive commands but does not restrict
filesystem, network, or process access.

The call is non-interactive: stdin is ``/dev/null``.  stdout and stderr
are captured concurrently and capped at 64 KiB per stream.  ``timeout``
is a positive wall-clock limit in seconds; on expiry the whole process group
is terminated (SIGTERM, then SIGKILL) and ``CommandTimeoutError`` is raised
with partial output.  ``cwd`` must be an existing directory.

With ``background=True`` the command starts asynchronously and the call
returns ``{"job_id": str, "running": True}`` immediately.  Use
``job(job_id, action="poll", cursor=..., wait=...)`` to read incremental
output and ``action="cancel"`` to kill the process group; the timeout is
still enforced asynchronously and reported by ``job``.

Args:
    command: Shell command string.
    timeout: Positive wall-clock limit in seconds.
    cwd: Existing working directory, or ``None`` for the current one.
    background: Run asynchronously and return a job handle.

Returns:
    Dict with ``stdout``, ``stderr``, ``exit_code`` and ``timed_out``
    (``False`` on return; timeouts raise), or a job handle
    ``{"job_id", "running"}`` when ``background=True``.

Raises:
    ValueError: If the command matches a dangerous pattern or ``timeout``
        is not positive.
    FileNotFoundError: If ``cwd`` does not exist or is not a directory.
    CommandTimeoutError: If a foreground command exceeds ``timeout``.
    RuntimeError: If the background job limit is reached.
"""

_EXECUTE_COMMAND_DOC = """Run one allowlisted executable with an argv list.

No shell is invoked: ``argv[0]`` is resolved by basename and must be in
the configured allowlist.  Arguments are literal, so ``;``, ``|``, ``>``,
``$(...)`` and globs are not interpreted.  The deny-list still inspects
the joined command.

This tier is not a sandbox: allowlisted tools such as ``env``, ``find``,
and ``git`` (plus ``xargs`` if added to the allowlist) can start other
programs.  Add interpreters
(``python3``, ``sh``) to ``allowed_commands`` only for trusted callers;
use :meth:`execute` for shell scripts and pipelines.

stdin is ``/dev/null``; stdout and stderr are capped at 64 KiB per
stream.  ``timeout`` is a positive wall-clock limit in seconds and kills
the whole process group on expiry.  ``cwd`` must be an existing
directory.

With ``background=True`` the command starts asynchronously and the call
returns ``{"job_id": str, "running": True}``; poll or cancel it with
``job(job_id, ...)``.

Args:
    argv: Non-empty sequence of string arguments; ``argv[0]`` is the
        executable.
    timeout: Positive wall-clock limit in seconds.
    cwd: Existing working directory, or ``None`` for the current one.
    background: Run asynchronously and return a job handle.

Returns:
    Dict with ``stdout``, ``stderr``, ``exit_code`` and ``timed_out``
    (``False`` on return; timeouts raise), or a job handle
    ``{"job_id", "running"}`` when ``background=True``.

Raises:
    CommandNotAllowedError: If the executable is not allowlisted.
    TypeError: If ``argv`` is a string/mapping or holds non-string items.
    ValueError: If ``argv`` is empty, the command is denied, or ``timeout``
        is not positive.
    FileNotFoundError: If ``cwd`` does not exist or is not a directory.
    CommandTimeoutError: If a foreground command exceeds ``timeout``.
    RuntimeError: If the background job limit is reached.
"""

_VALIDATE_DOC = """Check a shell command against the deny-list without running it.

Args:
    command: Raw shell command string.

Raises:
    ValueError: If the command matches a dangerous pattern.
"""

_JOB_DOC = """Poll or cancel a background job started with ``background=True``.

``action='poll'`` returns new stdout/stderr since ``cursor``.  Pass the
``cursor`` value from the previous poll (omit it on the first poll).  A
poll returns at most 64 KiB per stream, so after ``running`` becomes
``False`` keep polling with the last cursor until both ``stdout`` and
``stderr`` are empty to drain any remaining buffered output.  When older
output was dropped from the bounded per-stream buffer, ``lost_bytes``
reports how many bytes were skipped.  ``wait`` blocks up to 30 seconds
for new output or completion.

``action='cancel'`` terminates the whole process group and returns the
final snapshot.

Returns a dict with ``job_id``, ``stdout``, ``stderr``, ``cursor``,
``running`` and, once finished, ``exit_code`` (``-1`` for timeout/cancel)
plus ``timed_out`` or ``cancelled`` when applicable.

Raises:
    JobNotFoundError: Unknown, expired, or foreign ``job_id``.
    ValueError: Invalid ``action``, ``cursor``, or ``wait``.
"""


class BashTool:
    """Shell command execution with built-in safety validation.

    Two execution tiers are provided:

    * :meth:`execute` in raw shell mode (``shell=True``)
    * :meth:`execute_command` in structured argv mode (``shell=False``)
      gated by an executable allowlist

    Both tiers accept ``background=True`` and return a job handle controlled
    by :meth:`job`.

    Args:
        unsafe: When ``True``, disable the deny-list for this instance.
            When ``False``, always enforce it.  When ``None`` (default),
            follow the ``BASHTOOL_UNSAFE`` environment variable.
        allow_shell: Allow raw shell execution via :meth:`execute`.
        allow_unsafe_shell: Allow unsafe mode when it is otherwise enabled
            (constructor ``unsafe=True`` or ``BASHTOOL_UNSAFE``).
        allowed_commands: Executable allowlist for structured
            :meth:`execute_command` calls.  Defaults to
            :data:`DEFAULT_ALLOWED_COMMANDS`.
    """

    def __init__(
        self,
        unsafe: bool | None = None,
        *,
        allow_shell: bool = True,
        allow_unsafe_shell: bool = True,
        allowed_commands: Iterable[str] | None = None,
    ) -> None:
        self._unsafe: bool | None = unsafe
        self._warned: bool = False
        self._jobs = _JobTable()
        self._allow_shell: bool = allow_shell
        self._allow_unsafe_shell: bool = allow_unsafe_shell
        if allowed_commands is None:
            self._allowed_commands: frozenset[str] = DEFAULT_ALLOWED_COMMANDS
        else:
            if isinstance(allowed_commands, (str, bytes, bytearray)):
                raise TypeError(
                    "allowed_commands must be an iterable of executable names, not a string"
                )
            normalized: set[str] = set()
            for item in allowed_commands:
                if not isinstance(item, str):
                    raise TypeError("allowed_commands entries must be strings")
                normalized.add(_normalize_executable(item))
            self._allowed_commands = frozenset(normalized)

    def _is_unsafe_mode(self) -> bool:  # type: ignore[override]
        """Whether deny-list validation is disabled for this instance."""
        enabled = self._unsafe if self._unsafe is not None else _env_is_unsafe()
        if enabled and not self._allow_unsafe_shell:
            raise CommandNotAllowedError(
                "Unsafe shell mode is disabled for this BashTool instance "
                "(allow_unsafe_shell=False)"
            )
        if enabled and not self._warned:
            print("bashtool: BASHTOOL_UNSAFE is set, deny list disabled", file=sys.stderr)
            self._warned = True
        return enabled

    def _instance_validate(self, command: str, *, shell: bool = True) -> None:
        """Instance-aware wrapper for :func:`validate_command`."""
        if shell and not self._allow_shell:
            raise CommandNotAllowedError(
                "Raw shell execution is disabled for this BashTool instance "
                "(allow_shell=False); use execute_command(argv) instead"
            )
        if self._is_unsafe_mode():
            return
        _validate(command, 0)

    def _execute_impl(
        self,
        command: str,
        timeout: int = 120,
        cwd: str | None = None,
        background: bool = False,
        _ctx=None,
    ) -> dict:
        """Instance implementation of :meth:`execute`."""
        self._instance_validate(command, shell=True)
        if background:
            return _start_job(self._jobs, command, shell=True, timeout=timeout, cwd=cwd)
        return _run_process(command, shell=True, timeout=timeout, cwd=cwd, ctx=_ctx)

    def _execute_command_impl(
        self,
        argv: Sequence[str],
        timeout: int = 120,
        cwd: str | None = None,
        background: bool = False,
        _ctx=None,
    ) -> dict:
        """Instance implementation of :meth:`execute_command`."""
        tokens = _normalize_argv(argv)
        _check_allowlist(tokens, self._allowed_commands)
        self._instance_validate(shlex.join(tokens), shell=False)
        if background:
            return _start_job(self._jobs, tokens, shell=False, timeout=timeout, cwd=cwd)
        return _run_process(tokens, shell=False, timeout=timeout, cwd=cwd, ctx=_ctx)

    # -- Hybrid descriptors so ``BashTool.execute("ls")`` (class-level,
    # backward compat) and ``BashTool(unsafe=True).execute("ls")``
    # (instance-level) both work.  ToolRegistry instantiates the class
    # and reads the instance attribute, so the instance path is the one
    # used in production.
    class _ExecuteDescriptor:
        def __get__(self, instance, owner):
            if instance is None:
                # Class-level: ``BashTool.execute("ls")``
                def wrapper(
                    command: str,
                    timeout: int = 120,
                    cwd: str | None = None,
                    background: bool = False,
                ) -> dict:
                    validate_command(command)
                    if background:
                        return _start_job(
                            _CLASS_JOBS, command, shell=True, timeout=timeout, cwd=cwd
                        )
                    return _run_process(command, shell=True, timeout=timeout, cwd=cwd)

            else:
                # Instance-level: ``BashTool(unsafe=True).execute("ls")``
                def wrapper(
                    command: str,
                    timeout: int = 120,
                    cwd: str | None = None,
                    background: bool = False,
                ) -> dict:
                    return instance._execute_impl(command, timeout, cwd, background)

            wrapper.__name__ = "execute"
            wrapper.__doc__ = _EXECUTE_DOC
            return wrapper

    execute = _ExecuteDescriptor()  # type: ignore[assignment]

    class _ExecuteCommandDescriptor:
        def __get__(self, instance, owner):
            if instance is None:

                def wrapper(
                    argv: list[str],
                    timeout: int = 120,
                    cwd: str | None = None,
                    background: bool = False,
                ) -> dict:
                    tokens = _normalize_argv(argv)
                    _check_allowlist(tokens, DEFAULT_ALLOWED_COMMANDS)
                    validate_command(shlex.join(tokens))
                    if background:
                        return _start_job(
                            _CLASS_JOBS, tokens, shell=False, timeout=timeout, cwd=cwd
                        )
                    return _run_process(tokens, shell=False, timeout=timeout, cwd=cwd)

            else:

                def wrapper(
                    argv: list[str],
                    timeout: int = 120,
                    cwd: str | None = None,
                    background: bool = False,
                ) -> dict:
                    return instance._execute_command_impl(argv, timeout, cwd, background)

            wrapper.__name__ = "execute_command"
            wrapper.__doc__ = _EXECUTE_COMMAND_DOC
            return wrapper

    execute_command = _ExecuteCommandDescriptor()  # type: ignore[assignment]

    def __getattr__(self, name: str):
        """Retain legacy instance validation without advertising a fourth tool.

        ToolRegistry discovers class methods via ``dir``.  This compatibility
        lookup deliberately does not add ``validate_command`` to that surface.
        """
        if name == "validate_command":
            return lambda command: self._instance_validate(command)
        raise AttributeError(name)

    class _JobDescriptor:
        def __get__(self, instance, owner):
            if instance is None:

                def wrapper(
                    job_id: str,
                    action: str = "poll",
                    cursor: str | None = None,
                    wait: float = 0,
                ) -> dict:
                    return _CLASS_JOBS.control(job_id, action, cursor, wait)

            else:

                def wrapper(
                    job_id: str,
                    action: str = "poll",
                    cursor: str | None = None,
                    wait: float = 0,
                ) -> dict:
                    return instance._jobs.control(job_id, action, cursor, wait)

            wrapper.__name__ = "job"
            wrapper.__doc__ = _JOB_DOC
            return wrapper

    job = _JobDescriptor()  # type: ignore[assignment]
