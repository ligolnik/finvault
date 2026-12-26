"""Diagnostics and exit codes shared by every finvault command."""

from __future__ import annotations

import sys

from finvault import render

EXIT_OK = 0
EXIT_FAILURE = 1
EXIT_USAGE = 2
EXIT_BUSY = 3
EXIT_MISMATCH = 4
EXIT_CONCURRENT_CHANGE = 5
EXIT_INTERRUPTED = 130


def warn(message: str) -> None:
    print(f"finvault: warning: {render.clean(message)}", file=sys.stderr)


class FinvaultError(Exception):
    """A failure the user can act on.

    ``message`` says what went wrong; ``hint`` says what to do about it.
    """

    def __init__(
        self,
        message: str,
        hint: str = "",
        exit_code: int = EXIT_FAILURE,
        details: dict[str, object] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.hint = hint
        self.exit_code = exit_code
        self.details: dict[str, object] = details or {}

    def __str__(self) -> str:
        if self.hint:
            return f"{self.message} — {self.hint}"
        return self.message


class ConcurrentChangeError(FinvaultError):
    """A shared file changed while finvault was rewriting it."""

    def __init__(
        self, path: str, *, swept: dict[str, object] | None = None, unchanged: bool = False, command: str = "lock"
    ) -> None:
        self.path = path
        details: dict[str, object] = {"path": path}
        message = f"{path} changed while finvault was rewriting it"
        hint = "another Claude Code session wrote to it; run the command again"
        if swept is not None:
            lines, pastes = swept["history_lines"], swept["paste_files"]
            message = (
                f"partly swept: moved {lines} {'line' if lines == 1 else 'lines'} and "
                f"{pastes} {'paste' if pastes == 1 else 'pastes'} before {path} kept changing"
            )
            hint = f"run finvault {command} again to finish"
            details["sweep"] = swept
        elif unchanged:
            message += "; nothing was changed"
        super().__init__(message, hint, EXIT_CONCURRENT_CHANGE, details)
