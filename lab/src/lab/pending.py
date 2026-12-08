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
transaction that moves lab/main and ``refs/lab/recorded``, the lab's last
record. A signal that arrives as the ref is written takes it back, since
nothing has played.

A ref still there means the command never got that far, or is still
running. The next ``lab attempt`` or ``lab anchor`` records it before
anything else, by moving lab/main to that commit, or finishes recording it
if lab/main was moved onto it by hand, and ``lab report`` warns while it's
there.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass

from lab.git import GitError, NotAFileError, RefUpdate, Repo
from lab.layout import LAB_MAIN, LAB_MAIN_BRANCH, PENDING_REF, RECORDED_REF
from lab.ledger import LEDGER_PATH, AttemptEntry, Entry, Ledger, LedgerError
from lab.preflight import (
    LOCK_ADVICE,
    REFLOG_COMMAND,
    lab_tip_problem,
    moved_problem,
    records_since,
    require_engine_only,
    require_identity,
    require_lab_main,
    require_not_checked_out,
    require_plain_lab_refs,
    require_recorded,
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
    # lab/main can't have moved since the command read it, or the record
    # would fail after the games.
    unmoved = [RefUpdate(LAB_MAIN, tip, tip), RefUpdate(RECORDED_REF, tip, tip)]
    git.update_refs(
        [*unmoved, RefUpdate(PENDING_REF, commit, None), *also], f"lab: {named(entry)} starts"
    )
    return commit


@dataclass(frozen=True)
class Pending:
    """What refs/lab/pending holds, judged against the lab's last record.

    Attributes:
        commit: The commit it points at.
        entry: That commit's last ledger entry, if its ledger can be read.
        done: Whether the commit is the lab's last record already, as when a
            record moved lab/main and refs/lab/recorded and was stopped before
            it cleared refs/lab/pending, so only the ref is left to clear.
        problem: Why it can't be recorded, or None if it can.
        symbolic: Whether it's a symbolic ref, which the lab never writes.
    """

    commit: str
    entry: Entry | None
    done: bool
    problem: str | None
    symbolic: bool = False


def look_at_pending(git: Repo, recorded: str) -> Pending | None:
    """What refs/lab/pending holds, or None if there's nothing.

    The lab writes it on its last record, refs/lab/recorded, and nothing moves
    that ref while it's there, so a record that doesn't build on it isn't the
    lab's current one. A symbolic ref, which the lab never writes, counts
    even if it points at nothing, which git otherwise ignores.

    Raises:
        GitError: If git fails while it reads the record.
    """
    if git.is_symbolic(PENDING_REF):
        problem = (
            "it's a symbolic ref, which the lab never writes: delete it with "
            f"`git symbolic-ref --delete {PENDING_REF}`"
        )
        return Pending(git.ref(PENDING_REF) or "", None, False, problem, symbolic=True)
    commit = git.ref(PENDING_REF)
    if commit is None:
        return None
    if commit == recorded:
        return Pending(commit, None, True, None)
    if git.commit(commit) is None:
        return Pending(commit, None, False, "it names no commit in this repository")
    # A git command that fails isn't a record that's wrong: that's left to raise,
    # so a record that counts is never advised aside.
    try:
        ledger = Ledger.parse(git.read_file(commit, LEDGER_PATH) or "")
        parents = git.parents(commit)
        shape = lab_tip_problem(git, commit, ledger)
    except (NotAFileError, LedgerError) as e:
        return Pending(commit, None, False, f"it can't be read: {e}")
    entry = ledger.entries[-1] if ledger.entries else None
    if parents != [recorded]:
        problem = f"it doesn't build on the lab's last record, {recorded[:12]}"
    elif shape is not None:
        problem = f"it isn't a commit the lab makes: {shape}"
    elif entry is None or entry.reasons != [UNRECORDED]:
        problem = "its last entry isn't the record of a command that stopped short"
    else:
        problem = None
    return Pending(commit, entry, False, problem)


def _what(pending: Pending) -> str:
    return "a record" if pending.entry is None else f"the record of {named(pending.entry)}"


def _not_the_labs(pending: Pending) -> Refused:
    """A refusal for a refs/lab/pending the lab didn't write, or that no longer fits."""
    assert pending.problem is not None
    if pending.symbolic:
        return Refused("pending", f"{PENDING_REF} can't be recorded: {pending.problem}")
    return Refused(
        "pending",
        f"{PENDING_REF} ({pending.commit[:12]}) holds {_what(pending)}, but {pending.problem}: "
        "something other than the lab wrote it, or it's left from an earlier lab/main. Look at "
        "it, then move it aside, with any refs/lab/rejected/<id> written with it",
    )


def _update(git: Repo, pending: Pending, updates: list[RefUpdate], message: str) -> None:
    """Write the refs that record it, or refuse with advice that keeps the record."""
    try:
        git.update_refs(updates, message)
    except GitError as e:
        raise Refused(
            "pending",
            f"{PENDING_REF} ({pending.commit[:12]}) holds {_what(pending)}, but it couldn't be "
            f"recorded: {e}; the record itself is fine: {LOCK_ADVICE}, and run the command again",
        ) from e


def _moved(git: Repo, tip: str, recorded: str, pending: Pending | None) -> Refused:
    """The refusal for a lab/main that isn't at the lab's last record, refs/lab/recorded."""
    try:
        problem, ahead = moved_problem(git, tip, recorded)
    except GitError as e:
        # Without an answer, either command could drop records: give neither.
        return Refused(
            "tip",
            f"{LAB_MAIN_BRANCH} is at {tip[:12]}, but {RECORDED_REF}, the lab's last record, is at "
            f"{recorded[:12]}, and git failed as the lab looked at how they differ: {e}. "
            "Nothing was changed: run the command again",
        )
    if ahead:
        # Moving lab/main back would drop those records, played runs included.
        waiting = look_at_pending(git, tip)
        then = (
            f" Then the next command records what {PENDING_REF} holds."
            if waiting is not None and waiting.problem is None and not waiting.done
            else ""
        )
        return Refused(
            "tip",
            f"{problem}. Once `{REFLOG_COMMAND}` shows the lab moved {LAB_MAIN_BRANCH} to them, "
            f"move the ref forward (`git update-ref {RECORDED_REF} {tip} {recorded}`). If it shows "
            f"they weren't the lab's, move {LAB_MAIN_BRANCH} back to the ref instead, keeping "
            f"them on a branch of their own first if you want them.{then}",
        )
    if pending is None or pending.problem is not None:
        then = ""
    elif pending.done:
        then = f" Then the next command clears {PENDING_REF}, which points at that record already."
    else:
        then = f" Then the next command records what {PENDING_REF} holds."
    return Refused(
        "tip",
        f"{problem}. Keep what's there on a branch of its own first if you want it "
        f"(`git branch <name> {tip}`), then move it back (`git update-ref "
        f"refs/heads/{LAB_MAIN_BRANCH} {recorded} {tip}`): a commit made on it since isn't the "
        f"lab's, and an engine change in one can come in as a candidate for `lab attempt`.{then}",
    )


def recover_pending(git: Repo) -> tuple[str, Entry | None]:
    """The checks every command makes first, then the record an earlier one left pending.

    lab/main must be at the lab's last record, refs/lab/recorded, unless it
    was moved by hand onto the pending record itself, which this finishes.
    That comes before what lab/main holds: moving it back undoes a move by
    hand and keeps the ledger.

    Returns:
        lab/main's tip, and the entry recorded from refs/lab/pending, or None.

    Raises:
        Refused: If git has no identity, lab/main is missing, symbolic or
            checked out, isn't at the lab's last record or holds more than
            the engine and its ledger, refs/lab/recorded is missing or
            symbolic, or refs/lab/pending can't be recorded.
    """
    require_identity(git)
    tip = require_lab_main(git)
    require_plain_lab_refs(git)
    require_not_checked_out(git)
    recorded = require_recorded(git)
    pending = look_at_pending(git, recorded)
    onto = (
        pending is not None
        and pending.problem is None
        and not pending.done
        and tip == pending.commit
    )
    if tip != recorded and not onto:
        raise _moved(git, tip, recorded, pending)
    require_engine_only(git, tip)
    if pending is None:
        return tip, None
    if pending.problem is not None:
        raise _not_the_labs(pending)
    if pending.done:
        _update(git, pending, [RefUpdate(PENDING_REF, None, pending.commit)], "lab: clear it")
        return tip, None
    assert pending.entry is not None
    if onto:
        # lab/main was moved onto the record by hand: finish recording it.
        _update(
            git,
            pending,
            [
                RefUpdate(RECORDED_REF, pending.commit, recorded),
                RefUpdate(PENDING_REF, None, pending.commit),
            ],
            "lab: finish recording it",
        )
        return tip, pending.entry
    _update(
        git,
        pending,
        [
            RefUpdate(LAB_MAIN, pending.commit, tip),
            RefUpdate(RECORDED_REF, pending.commit, recorded),
            RefUpdate(PENDING_REF, None, pending.commit),
        ],
        f"lab: record {named(pending.entry)}, which stopped short",
    )
    logger.warning(
        "%s stopped before it recorded how it ended, so it's recorded as failed: %s is now %s",
        named(pending.entry).capitalize(),
        LAB_MAIN_BRANCH,
        pending.commit[:12],
    )
    return pending.commit, pending.entry


def recorded_first(entry: Entry | None) -> str:
    """What a command says first when it recorded an earlier one's pending record."""
    if entry is None:
        return ""
    return (
        f"first, {named(entry)}, which had stopped before it recorded how it ended, is now "
        f"recorded on {LAB_MAIN_BRANCH} as failed; then: "
    )


def last_record(git: Repo, tip: str, recorded: str) -> str:
    """The lab's last record, for judging refs/lab/pending by.

    That's refs/lab/recorded, unless the ref was moved back alone, behind
    records of the lab's own on lab/main: then it's lab/main's tip.
    """
    return tip if tip != recorded and records_since(git, recorded, tip) else recorded


def moved_onto_pending(git: Repo, tip: str) -> bool:
    """Whether lab/main was moved by hand onto a record the next command finishes recording.

    That's refs/lab/pending's record, when it can be recorded and isn't the
    lab's last record already.
    """
    recorded = git.ref(RECORDED_REF)
    if recorded is None:
        return False
    pending = look_at_pending(git, recorded)
    return (
        pending is not None
        and pending.problem is None
        and not pending.done
        and tip == pending.commit
    )


def pending_warning(git: Repo, tip: str) -> str | None:
    """A sentence for ``lab report`` while refs/lab/pending holds something, or None."""
    recorded = git.ref(RECORDED_REF)
    if recorded is None:
        if git.ref(PENDING_REF) is None and not git.is_symbolic(PENDING_REF):
            return None
        return (
            f"{PENDING_REF} holds the record of a lab command as failed, which lab attempt and "
            f"lab anchor can record only once {RECORDED_REF} is back."
        )
    # lab/main moved onto the pending record is ahead of the ref too, but by
    # the one record the next command finishes.
    last = recorded if moved_onto_pending(git, tip) else last_record(git, tip, recorded)
    pending = look_at_pending(git, last)
    if pending is None:
        return None
    if pending.symbolic:
        return (
            f"{PENDING_REF} is a symbolic ref, which the lab never writes: lab attempt and lab "
            f"anchor refuse it until it's deleted (`git symbolic-ref --delete {PENDING_REF}`)."
        )
    if pending.done and tip == pending.commit:
        return (
            f"{PENDING_REF} points at {LAB_MAIN_BRANCH}'s tip, which already records it: the "
            "next lab attempt or lab anchor clears it."
        )
    if pending.done:
        return (
            f"{PENDING_REF} points at the lab's last record, {pending.commit[:12]}, which "
            f"already records it: once {LAB_MAIN_BRANCH} is back there, the next lab attempt "
            "or lab anchor clears it."
        )
    what = "a lab command" if pending.entry is None else named(pending.entry)
    if pending.problem is not None:
        return (
            f"{PENDING_REF} holds the record of {what} as failed, but {pending.problem}: lab "
            "attempt and lab anchor refuse until it's sorted out."
        )
    if tip == pending.commit:
        return (
            f"{LAB_MAIN_BRANCH} was moved onto {PENDING_REF}'s record of {what} by hand: the "
            "next lab attempt or lab anchor finishes recording it."
        )
    # A move by hand is refused first, and has to be undone.
    if tip == recorded:
        when = ""
    elif last == tip:
        when = f"once {RECORDED_REF} is moved forward, "
    else:
        when = f"once {LAB_MAIN_BRANCH} is back at the lab's last record, "
    return (
        f"{PENDING_REF} holds the record of {what} as failed: either it's still running, or "
        f"it stopped before it recorded how it ended, and {when}the next lab attempt or lab "
        f"anchor puts it on {LAB_MAIN_BRANCH}."
    )
