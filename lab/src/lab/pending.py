"""``refs/lab/pending``: a command's record as failed, kept from its first run until it records.

Once an attempt reaches its first SPRT, or an anchor run its first match, it
counts, however it ends, so the same engine code can't be tried again in the
hope of a better result. A signal the lab handles stops it cleanly, and it's
recorded as failed. But the lab can also die without recording anything:
SIGKILL, SIGQUIT (Ctrl-\\), the system running out of memory, or a crash.

So right before its first run, a command writes the commit that records it
as failed, for the reason ``unrecorded``, on lab/main's tip, and points
``refs/lab/pending`` at it. An attempt creates its ``refs/lab/rejected/<id>``
in the same transaction. The command's own record deletes the ref, in the
transaction that moves lab/main.

A ref still there means the command never got that far, or is still
running. The next ``lab attempt`` or ``lab anchor`` records it before
anything else, by moving lab/main to that commit, and ``lab report`` warns
while it's there.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass

from lab.git import GitError, RefUpdate, Repo
from lab.layout import LAB_MAIN, LAB_MAIN_BRANCH, PENDING_REF
from lab.ledger import LEDGER_PATH, AttemptEntry, Entry, Ledger, LedgerError
from lab.preflight import (
    lab_tip_problem,
    require_identity,
    require_lab_main,
    require_not_checked_out,
)
from lab.refusal import Refused
from lab.verdict import UNRECORDED

logger = logging.getLogger(__name__)


def named(entry: Entry) -> str:
    """``attempt 3`` or ``anchor run 4``."""
    return f"attempt {entry.id}" if isinstance(entry, AttemptEntry) else f"anchor run {entry.id}"


def write_pending(
    git: Repo, tip: str, ledger: Ledger, entry: Entry, also: Sequence[RefUpdate] = ()
) -> str:
    """Keep a command's record as failed under refs/lab/pending, before its first run.

    Args:
        git: The repository.
        tip: lab/main's tip, which the record goes on.
        ledger: The ledger at ``tip``.
        entry: The record: failed, for the reason ``unrecorded``.
        also: More refs to write in the same transaction.

    Returns:
        The commit refs/lab/pending now points at.

    Raises:
        GitError: If the commit or the refs can't be written.
        LedgerError: If the entry isn't the ledger's next.
        ValueError: If the entry can't be written as JSON, as text that isn't
            valid UTF-8 can't.
    """
    text = ledger.append(entry)
    message = (
        f"lab: record {named(entry)}, failed\n\n"
        "The lab stopped before it recorded how its runs ended.\n"
    )
    commit = git.commit_file(tip, LEDGER_PATH, text, message)
    git.update_refs([RefUpdate(PENDING_REF, commit, None), *also], f"lab: {named(entry)} starts")
    return commit


@dataclass(frozen=True)
class Pending:
    """What refs/lab/pending holds, and whether it can go on lab/main's tip.

    Attributes:
        commit: The commit it points at.
        entry: That commit's last ledger entry, if its ledger can be read.
        on_tip: Whether the commit is lab/main's tip already, as when lab/main
            was moved to it by hand, so only the ref is left to clear.
        moved: Whether lab/main has moved away from the commit it's built on.
        problem: Why it can't be recorded, or None if it can.
    """

    commit: str
    entry: Entry | None
    on_tip: bool
    moved: bool
    problem: str | None


def look_at_pending(git: Repo, tip: str) -> Pending | None:
    """What refs/lab/pending holds, judged against lab/main's tip, or None if there's nothing."""
    commit = git.ref(PENDING_REF)
    if commit is None:
        return None
    if commit == tip:
        return Pending(commit, None, on_tip=True, moved=False, problem=None)
    try:
        ledger = Ledger.parse(git.read_file(commit, LEDGER_PATH) or "")
        parents = git.parents(commit)
        shape = lab_tip_problem(git, commit, ledger)
    except (GitError, LedgerError) as e:
        return Pending(commit, None, False, False, f"it can't be read: {e}")
    entry = ledger.entries[-1] if ledger.entries else None
    if parents != [tip]:
        problem = f"it doesn't build on {LAB_MAIN_BRANCH}'s tip, {tip[:12]}, which has moved"
        return Pending(commit, entry, False, True, problem)
    if shape is not None:
        return Pending(commit, entry, False, False, f"it isn't a commit the lab makes: {shape}")
    if entry is None or entry.reasons != [UNRECORDED]:
        problem = "its last entry isn't the record of a command that stopped short"
        return Pending(commit, entry, False, False, problem)
    return Pending(commit, entry, False, False, None)


def _refusal(git: Repo, pending: Pending, problem: str) -> Refused:
    what = "a record" if pending.entry is None else f"the record of {named(pending.entry)}"
    head = f"{PENDING_REF} ({pending.commit[:12]}) holds {what}, but {problem}"
    if pending.moved:
        parents = git.parents(pending.commit)
        back = parents[0] if parents else pending.commit
        advice = (
            f"move {LAB_MAIN_BRANCH} back to the commit it's built on, {back[:12]} "
            f"(`git update-ref refs/heads/{LAB_MAIN_BRANCH} {back}`), and the next lab attempt "
            "or lab anchor records it. Deleting it instead would lose the record of a run "
            "that played"
        )
    else:
        advice = (
            "something other than the lab wrote it: look at it, then move it aside, with any "
            "refs/lab/rejected/<id> written with it"
        )
    return Refused("pending", f"{head}: {advice}")


def record_pending(git: Repo, tip: str) -> tuple[str, Entry | None]:
    """Record the commit refs/lab/pending holds, if there's one.

    Args:
        git: The repository.
        tip: lab/main's tip.

    Returns:
        lab/main's tip, now that commit if there was one, and the entry it
        recorded, or None.

    Raises:
        Refused: If it isn't a record the lab would have written on the tip,
            or can't be recorded.
    """
    pending = look_at_pending(git, tip)
    if pending is None:
        return tip, None
    if pending.on_tip:
        try:
            git.update_refs([RefUpdate(PENDING_REF, None, pending.commit)], "lab: clear it")
        except GitError as e:
            raise _refusal(git, pending, f"it couldn't be cleared: {e}") from e
        return tip, None
    if pending.problem is not None:
        raise _refusal(git, pending, pending.problem)
    assert pending.entry is not None
    try:
        git.update_refs(
            [
                RefUpdate(LAB_MAIN, pending.commit, tip),
                RefUpdate(PENDING_REF, None, pending.commit),
            ],
            f"lab: record {named(pending.entry)}, which stopped short",
        )
    except GitError as e:
        raise _refusal(git, pending, f"it couldn't be recorded: {e}") from e
    logger.warning(
        "%s stopped before it recorded how it ended, so it's recorded as failed: %s is now %s",
        named(pending.entry).capitalize(),
        LAB_MAIN_BRANCH,
        pending.commit[:12],
    )
    return pending.commit, pending.entry


def recover_pending(git: Repo) -> tuple[str, Entry | None]:
    """The checks every command makes first, then the record an earlier one left pending.

    Returns:
        lab/main's tip, and the entry recorded from refs/lab/pending, or None.

    Raises:
        Refused: If git has no identity, lab/main is missing or checked out,
            or refs/lab/pending can't be recorded.
    """
    require_identity(git)
    tip = require_lab_main(git)
    require_not_checked_out(git)
    return record_pending(git, tip)


def recorded_first(entry: Entry | None) -> str:
    """What a command says first when it recorded an earlier one's pending record."""
    if entry is None:
        return ""
    return (
        f"first, {named(entry)}, which had stopped before it recorded how it ended, is now "
        f"recorded on {LAB_MAIN_BRANCH} as failed; then: "
    )


def pending_warning(git: Repo, tip: str) -> str | None:
    """A sentence for ``lab report`` while refs/lab/pending holds something, or None."""
    pending = look_at_pending(git, tip)
    if pending is None:
        return None
    if pending.on_tip:
        return (
            f"{PENDING_REF} points at {LAB_MAIN_BRANCH}'s tip, which already records it: the "
            "next lab attempt or lab anchor clears it."
        )
    what = "a lab command" if pending.entry is None else named(pending.entry)
    if pending.problem is not None:
        return (
            f"{PENDING_REF} holds the record of {what} as failed, but {pending.problem}: lab "
            "attempt and lab anchor refuse until it's sorted out."
        )
    return (
        f"{PENDING_REF} holds the record of {what} as failed: either it's still running, or "
        f"it stopped before it recorded how it ended, and the next lab attempt or lab anchor "
        f"puts it on {LAB_MAIN_BRANCH}."
    )
