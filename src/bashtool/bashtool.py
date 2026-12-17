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

import contextlib
import os
import posixpath
import re
import shlex
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Iterable, Mapping, Sequence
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
# on shell operators (&&, ||, ;, |).

DANGER_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    # -- Destructive filesystem operations --
    # ``rm`` is judged structurally by ``_segment_is_dangerous_rm``: a regex
    # could not merge split flags and matched ``rm -rf /`` inside quoted
    # arguments (#6).
    (re.compile(r"\bmkfs\b"), "Filesystem formatting"),
    (re.compile(r"\bdd\s+.*\bif="), "Raw disk image write"),
    (re.compile(r">\s*/dev/sd[a-z]"), "Device overwrite"),
    # -- Privilege escalation --
    (re.compile(r"\bsu\s+-"), "User switching via su"),
    (
        re.compile(r"\bchmod\s+.*-[a-zA-Z]*R.*\b777\b.*\s+/"),
        "Recursive world-writable permission on root",
    ),
    (re.compile(r"\bchown\s+.*-[a-zA-Z]*R"), "Recursive ownership change"),
    # -- Code injection --
    # Only when eval/exec *is the command*, not a substring of someone
    # else's argument: ``find -exec`` and ``grep eval`` are routine and were
    # refused by the previous unanchored patterns (#191).
    (
        re.compile(
            r"^\s*(?:(?:sudo|command|builtin)\s+)*"
            r"(?:[A-Za-z_][A-Za-z0-9_]*=\S*\s+)*"
            r"eval(?:\s|$)"
        ),
        "Arbitrary code evaluation",
    ),
    (
        re.compile(
            r"^\s*(?:(?:sudo|command|builtin)\s+)*"
            r"(?:[A-Za-z_][A-Za-z0-9_]*=\S*\s+)*"
            r"exec(?:\s|$)"
        ),
        "Process replacement via exec",
    ),
    # -- Fork bomb --
    (re.compile(r":\(\)\s*\{.*:\|:.*\}"), "Fork bomb"),
    # -- Git destructive operations --
    (re.compile(r"\bgit\s+push\s+.*--force\b"), "Force push"),
    (re.compile(r"\bgit\s+reset\s+--hard\b"), "Hard reset"),
    (re.compile(r"\bgit\s+clean\s+.*-[a-zA-Z]*f"), "Force clean"),
    # -- System control --
    (re.compile(r"\bshutdown\b"), "System shutdown"),
    (re.compile(r"\breboot\b"), "System reboot"),
    (re.compile(r"\bhalt\b"), "System halt"),
    (re.compile(r"\bkill\s+.*-9\s+1\b"), "Killing init process"),
]

# Patterns that must see the *whole* command: splitting on ``|`` would tear
# them apart.  The fork bomb contains pipes of its own, and pipe-to-shell
# needs both sides of the pipe.
_PIPE_EXEC_RE = re.compile(r"\b(?:curl|wget)\b.*\|\s*(?:bash|sh|zsh|dash)\b")
_FORK_BOMB_RE = re.compile(r":\(\)\s*\{.*:\|:.*\}")
_FULL_COMMAND_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (_PIPE_EXEC_RE, "pipe-to-shell execution detected"),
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

    # 2. Segment by shell operators and check each part
    segments = _split_segments(command)
    for segment in segments:
        stripped = _strip_group_wrappers(_join_continuations(segment))
        if not stripped:
            continue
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
        payload = _shell_c_payload(_tokenize(stripped))
        if payload is not None and depth < _MAX_SHELL_C_DEPTH:
            _validate(payload, depth + 1)
        for pattern, reason in DANGER_PATTERNS:
            if pattern.search(stripped):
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


def _stream_reader(stream, limit: int, sink: dict[str, bytearray], key: str) -> None:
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
                buf.extend(chunk[:remaining])
    except (OSError, ValueError):
        pass
    finally:
        with contextlib.suppress(Exception):
            stream.close()


def _communicate_bounded(
    proc: subprocess.Popen,
    timeout: int,
    max_bytes: int,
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
            args=(stream, limit, sink, key),
            daemon=True,
        )
        thread.start()
        threads.append(thread)

    timed_out = False
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_process_tree(proc)
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=1.0)

    deadline = time.monotonic() + 1.0
    for thread in threads:
        thread.join(timeout=max(0.0, deadline - time.monotonic()))

    return bytes(sink["stdout"]), bytes(sink["stderr"]), timed_out


def _validate_cwd(cwd: str | None) -> None:
    """Raise ``FileNotFoundError`` unless *cwd* is an existing directory."""
    if cwd is None:
        return
    if not Path(cwd).is_dir():
        raise FileNotFoundError(f"Working directory does not exist: {cwd}")


def _run_process(
    command: str | Sequence[str],
    *,
    shell: bool,
    timeout: int,
    cwd: str | None,
    max_bytes: int = MAX_OUTPUT_BYTES,
) -> dict:
    """Run *command* and return the standard structured result."""
    _validate_cwd(cwd)
    label = command if isinstance(command, str) else shlex.join(list(command))
    proc = subprocess.Popen(
        command,
        shell=shell,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=cwd,
        # Own session ⇒ own process group ⇒ timeout kills the whole tree.
        start_new_session=os.name == "posix",
    )
    stdout_raw, stderr_raw, timed_out = _communicate_bounded(proc, timeout, max_bytes)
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


class BashTool:
    """Shell command execution with built-in safety validation.

    Two execution tiers are provided:

    * :meth:`execute` in raw shell mode (``shell=True``)
    * :meth:`execute_command` in structured argv mode (``shell=False``)
      gated by an executable allowlist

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
    ) -> dict:
        """Instance implementation of :meth:`execute`."""
        self._instance_validate(command, shell=True)
        return _run_process(command, shell=True, timeout=timeout, cwd=cwd)

    def _execute_command_impl(
        self,
        argv: Sequence[str],
        timeout: int = 120,
        cwd: str | None = None,
    ) -> dict:
        """Instance implementation of :meth:`execute_command`."""
        tokens = _normalize_argv(argv)
        _check_allowlist(tokens, self._allowed_commands)
        self._instance_validate(shlex.join(tokens), shell=False)
        return _run_process(tokens, shell=False, timeout=timeout, cwd=cwd)

    # -- Hybrid descriptors so ``BashTool.execute("ls")`` (class-level,
    # backward compat) and ``BashTool(unsafe=True).execute("ls")``
    # (instance-level) both work.  ToolRegistry instantiates the class
    # and reads the instance attribute, so the instance path is the one
    # used in production.
    class _ExecuteDescriptor:
        def __get__(self, instance, owner):
            if instance is None:
                # Class-level: ``BashTool.execute("ls")``
                def wrapper(command: str, timeout: int = 120, cwd: str | None = None) -> dict:
                    validate_command(command)
                    return _run_process(command, shell=True, timeout=timeout, cwd=cwd)

                return wrapper
            else:
                # Instance-level: ``BashTool(unsafe=True).execute("ls")``
                def wrapper(command: str, timeout: int = 120, cwd: str | None = None) -> dict:
                    return instance._execute_impl(command, timeout, cwd)

                return wrapper

    execute = _ExecuteDescriptor()  # type: ignore[assignment]

    class _ExecuteCommandDescriptor:
        def __get__(self, instance, owner):
            if instance is None:

                def wrapper(
                    argv: Sequence[str], timeout: int = 120, cwd: str | None = None
                ) -> dict:
                    tokens = _normalize_argv(argv)
                    _check_allowlist(tokens, DEFAULT_ALLOWED_COMMANDS)
                    validate_command(shlex.join(tokens))
                    return _run_process(tokens, shell=False, timeout=timeout, cwd=cwd)

                return wrapper
            else:

                def wrapper(
                    argv: Sequence[str], timeout: int = 120, cwd: str | None = None
                ) -> dict:
                    return instance._execute_command_impl(argv, timeout, cwd)

                return wrapper

    execute_command = _ExecuteCommandDescriptor()  # type: ignore[assignment]

    class _ValidateDescriptor:
        def __get__(self, instance, owner):
            if instance is None:

                def wrapper(command: str) -> None:
                    return validate_command(command)

                return wrapper
            else:

                def wrapper(command: str) -> None:
                    return instance._instance_validate(command)

                return wrapper

    validate_command = _ValidateDescriptor()  # type: ignore[assignment]
