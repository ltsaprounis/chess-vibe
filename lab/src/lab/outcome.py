"""What a lab command did, its exit code, and the JSON line it prints."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Literal

from lab.ledger import AnchorEntry, AttemptEntry

OutcomeKind = Literal[
    "created", "accepted", "rejected", "milestone", "flagged", "refused", "failed"
]

# Exit codes, the same for every command:
#   0  lab/main created; or accepted, or frozen as a milestone, and recorded
#   1  the lab itself crashed: a traceback, not an outcome. Nothing is
#      recorded then, unless an attempt or anchor run had started its first
#      run: refs/lab/pending then records it as failed (``unrecorded``), and
#      the next command puts that on lab/main
#   2  bad flags (typer's usage error)
#   3  refused: nothing of this command's was played or recorded
#   4  rejected, or flagged; recorded
#   5  failed: the harness failed, or a signal stopped the command. A run
#      that counts is recorded: an attempt that had reached the SPRT, an
#      anchor run that had started a match, or one stopped by a signal as it
#      wrote refs/lab/pending, which git couldn't take back, recorded with no
#      stages or matches. Nothing else of this command's is. With the check
#      ``record``, the lab couldn't write it, and the next command records it
#      as failed. ``lab init`` stopped by a signal before it wrote lab/main
#      wrote nothing
# Once the checks on the repository, its config, the lock and lab/main itself
# pass, attempt or anchor first records what an earlier command left in
# refs/lab/pending, whatever its own outcome after that, and its message then
# says so.
EXIT_CODES: dict[OutcomeKind, int] = {
    "created": 0,
    "accepted": 0,
    "milestone": 0,
    "refused": 3,
    "rejected": 4,
    "flagged": 4,
    "failed": 5,
}


@dataclass(frozen=True)
class Outcome:
    """A lab command's result.

    Attributes:
        kind: What happened.
        message: One line for a person.
        check: The check that refused, or ``record`` if the result couldn't be
            recorded; None otherwise.
        entry: The ledger entry recorded, or the one that couldn't be.
    """

    kind: OutcomeKind
    message: str
    check: str | None = None
    entry: AttemptEntry | AnchorEntry | None = None

    @property
    def exit_code(self) -> int:
        """The command's exit code."""
        return EXIT_CODES[self.kind]

    def to_json(self) -> str:
        """The outcome as the one line of JSON a command prints on stdout."""
        return json.dumps(
            {
                "outcome": self.kind,
                "check": self.check,
                "message": self.message,
                "entry": None if self.entry is None else self.entry.model_dump(mode="json"),
            }
        )
