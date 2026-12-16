"""Refusals: a lab command stopping before it plays or records anything of its own."""

from __future__ import annotations

from typing import Literal

# What refused. Each has its own message; these names are stable, for the
# session that runs the loop to act on.
Check = Literal[
    "repo",
    "config",
    "busy",
    "identity",
    "lab-main",
    "source",
    "layout",
    "tip",
    "checked-out",
    "unknown-commit",
    "base",
    "one-commit",
    "ledger",
    "rejected-ref",
    "pending",
    "ref-lock",
    "runner",
    "worktree",
    "scope",
    "retry",
    "harness",
    "book",
    "correctness",
    "environment",
]


class Refused(Exception):
    """A check failed before the command played or recorded anything of its own.

    Attributes:
        check: Which check refused.
        message: Why, and what would fix it.
    """

    def __init__(self, check: Check, message: str) -> None:
        super().__init__(message)
        self.check: Check = check
        self.message = message
