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
anything else, by moving lab/main to that commit, and ``lab report`` warns
while it's there.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass

from lab.git import GitError, RefUpdate, Repo
from lab.layout import LAB_MAIN, LAB_MAIN_BRANCH, PENDING_REF, RECORDED_REF
from lab.ledger import LEDGER_PATH, AttemptEntry, Entry, Ledger, LedgerError
from lab.preflight import (
    lab_tip_problem,
    recorded_problem,
    require_engine_only,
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
    lab's current one.
    """
    commit = git.ref(PENDING_REF)
    if commit is None:
        return None
    if git.is_symbolic(PENDING_REF):
        problem = (
            "it's a symbolic ref, which the lab never writes: delete it with "
            f"`git symbolic-ref --delete {PENDING_REF}`"
        )
        return Pending(commit, None, False, problem, symbolic=True)
    if commit == recorded:
        return Pending(commit, None, True, None)
    try:
        ledger = Ledger.parse(git.read_file(commit, LEDGER_PATH) or "")
        parents = git.parents(commit)
        shape = lab_tip_problem(git, commit, ledger)
    except (GitError, LedgerError) as e:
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
    advice = (
        ""
        if pending.symbolic
        else (
            ": something other than the lab wrote it, or it's left from an earlier "
            "lab/main. Look at it, then move it aside, with any refs/lab/rejected/<id> "
            "written with it"
        )
    )
    return Refused(
        "pending",
        f"{PENDING_REF} ({pending.commit[:12]}) holds {_what(pending)}, but {pending.problem}"
        f"{advice}",
    )


def _update(git: Repo, pending: Pending, updates: list[RefUpdate], message: str) -> None:
    """Write the refs that record it, or refuse with advice that keeps the record."""
    try:
        git.update_refs(updates, message)
    except GitError as e:
        raise Refused(
            "pending",
            f"{PENDING_REF} ({pending.commit[:12]}) holds {_what(pending)}, but it couldn't be "
            f"recorded: {e}; the record itself is fine, so if git names a lock file, remove "
            "it once no git command is running, and run the command again",
        ) from e


def recover_pending(git: Repo) -> tuple[str, Entry | None]:
    """The checks every command makes first, then the record an earlier one left pending.

    lab/main must be at the lab's last record, refs/lab/recorded, unless it
    was moved by hand onto the pending record itself, which this finishes.

    Returns:
        lab/main's tip, and the entry recorded from refs/lab/pending, or None.

    Raises:
        Refused: If git has no identity, lab/main is missing, checked out,
            holds more than the engine and its ledger or isn't at the lab's
            last record, or refs/lab/pending can't be recorded.
    """
    require_identity(git)
    tip = require_lab_main(git)
    require_not_checked_out(git)
    require_engine_only(git, tip)
    recorded = git.ref(RECORDED_REF)
    moved = recorded_problem(git, tip)
    if recorded is None:
        assert moved is not None
        raise Refused(
            "tip",
            f"{moved}. Start lab/main with `lab init`, or put {RECORDED_REF} back at the "
            "lab's last record",
        )
    pending = look_at_pending(git, recorded)
    if pending is not None and pending.problem is not None:
        raise _not_the_labs(pending)
    if pending is not None and pending.done:
        if tip == recorded:
            _update(git, pending, [RefUpdate(PENDING_REF, None, pending.commit)], "lab: clear it")
            return tip, None
    elif pending is not None and tip == pending.commit:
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
        return tip, None
    if moved is not None:
        if pending is None:
            waiting = ""
        elif pending.done:
            waiting = (
                f" Then the next command clears {PENDING_REF}, which points at that record already."
            )
        else:
            waiting = f" Then the next command records what {PENDING_REF} holds."
        raise Refused(
            "tip",
            f"{moved}. Move it back (`git update-ref refs/heads/{LAB_MAIN_BRANCH} {recorded} "
            f"{tip}`): a commit made on it since isn't the lab's, and an engine change in one "
            f"can come in as a candidate for `lab attempt`.{waiting}",
        )
    if pending is None:
        return tip, None
    assert pending.entry is not None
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
        return None
    pending = look_at_pending(git, recorded)
    if pending is None:
        return None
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
    return (
        f"{PENDING_REF} holds the record of {what} as failed: either it's still running, or "
        f"it stopped before it recorded how it ended, and the next lab attempt or lab anchor "
        f"puts it on {LAB_MAIN_BRANCH}."
    )
