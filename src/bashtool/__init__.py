"""BashTool -- shell command execution with built-in safety validation.

Re-export facade.  When this repo is mounted as a git submodule (e.g. at
``_vendor/bashtool/``), the directory is importable as a Python package::

    from _vendor.bashtool import BashTool
"""

__version__ = "0.4.0"

from .bashtool import (
    DANGER_PATTERNS,
    DEFAULT_ALLOWED_COMMANDS,
    MAX_OUTPUT_BYTES,
    BashTool,
    CommandNotAllowedError,
    CommandTimeoutError,
    truncate,
    validate_command,
)

__all__ = [
    "DANGER_PATTERNS",
    "DEFAULT_ALLOWED_COMMANDS",
    "MAX_OUTPUT_BYTES",
    "BashTool",
    "CommandNotAllowedError",
    "CommandTimeoutError",
    "__version__",
    "truncate",
    "validate_command",
]
