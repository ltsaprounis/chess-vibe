"""``lab attempt``: test one candidate through the SPRT runner, and keep or reject it.

The researcher agent proposes a change as one commit on lab/main's tip
that touches only ``engines/lab-engine/``. This module decides its fate, so
the agent never judges its own results. Each step stops the attempt if it
fails:

1. **Scope:** the candidate changes only ``engines/lab-engine/``, and keeps
   the uv settings it's built with: none of its own, and its base's
   ``requires-python``.
2. **No retries:** its engine tree isn't in the ledger already.
3. **Harness:** ``sprt-runner/``, ``shared/``, ``lab/``, ``engines.json`` and
   ``uv.toml`` are clean; their commit and the book's hash are recorded.
4. **Correctness:** the candidate's own checks pass, at the candidate.
5. **Fast SPRT** at the fast time control.
6. **Confirmation SPRT** at the longer one, only after a pass at step 5.

Before step 1 come the preconditions every command shares (lab/main exists,
isn't checked out, holds only the engine and its ledger, and its tip is a
commit the lab made; the base is its tip; the candidate is one commit on the
base; and the runner has no worktree of its own to reuse for either). A
failure up to step 4 refuses the attempt: nothing about the candidate's
strength was measured, so nothing is recorded.

Once the candidate reaches the SPRT, the attempt is recorded whatever happens
next, so the same engine code can't be tested again in the hope of a pass.
Accepted, it advances lab/main with the ledger line on top. Rejected, or
failed when the harness fails or a signal stops it, the ledger line goes on
top of the base, and the candidate is kept under ``refs/lab/rejected/<id>``.
Right before the fast SPRT, the attempt writes that ref and
``refs/lab/pending``, its record as failed in case the lab dies before it
records anything (see :mod:`lab.pending`); the record moves lab/main and
clears them in one transaction.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Literal

from lab.config import StageSettings
from lab.git import GitError, RefUpdate, Repo
from lab.layout import (
    ENGINE_DIR,
    ENGINE_ID,
    LAB_MAIN,
    LAB_MAIN_BRANCH,
    PENDING_REF,
    RECORDED_REF,
    REJECTED_PREFIX,
)
from lab.ledger import LEDGER_PATH, AttemptEntry, Ledger, LedgerError, StageRecord
from lab.outcome import Outcome
from lab.pending import recorded_first, recover_pending, write_pending
from lab.preflight import (
    ENGINE_PYPROJECT,
    Harness,
    ProjectFileError,
    engine_uv_settings,
    harness_change,
    harness_state,
    list_paths,
    read_ledger,
    require_creatable,
    require_lab_tip,
    require_lockable,
    require_no_rejected_ahead,
    require_no_runner_worktrees,
    require_runner,
    requires_python,
    resolve_commit,
    runner_worktree_problem,
)
from lab.refusal import Check, Refused
from lab.runs import RunReport, RunRequest
from lab.services import Lab, stop_requested
from lab.verdict import (
    HARNESS_CHANGED,
    INTERRUPTED,
    UNRECORDED,
    WORKTREE,
    Judgement,
    judge_sprt,
)

Verdict = Literal["accepted", "rejected", "failed"]


@dataclass(frozen=True)
class AttemptRequest:
    """What ``lab attempt`` was asked to test.

    Attributes:
        hypothesis: What the change is meant to do.
        base: The commit it builds on, which must be lab/main's tip.
        candidate: The change, one commit on top of ``base``.
    """

    hypothesis: str
    base: str
    candidate: str


@dataclass(frozen=True)
class _Prepared:
    """An attempt that has passed steps 1 to 3."""

    id: int
    hypothesis: str
    tip: str
    base: str
    candidate: str
    engine_tree: str
    ledger: Ledger
    harness: Harness

    @property
    def rejected_ref(self) -> str:
        return f"{REJECTED_PREFIX}{self.id}"


def _require_built_as_its_base(git: Repo, base: str, candidate: str) -> None:
    """Refuse a candidate that uv would build differently from its base.

    Raises:
        Refused: If the candidate carries uv settings, or changes requires-python.
        ProjectFileError: If the lab can't read the engine's pyproject.toml.
    """
    settings = engine_uv_settings(git, candidate)
    if settings:
        raise Refused(
            "scope",
            f"the candidate gives {ENGINE_DIR}/ uv settings of its own, which would replace "
            f"the checkout's uv.toml when the runner builds it, and could build it on another "
            f"Python than its base: {list_paths(settings)}. The harness's uv.toml decides how "
            "every version is built",
        )
    before, after = requires_python(git, base), requires_python(git, candidate)
    if before != after:
        raise Refused(
            "scope",
            f"the candidate changes requires-python in {ENGINE_PYPROJECT} from "
            f"{before or 'nothing'} to {after or 'nothing'}, which uv picks the Python the "
            "engine is built on by, so its base would run on another: the harness's uv.toml "
            "decides that",
        )


def _prepare(lab: Lab, request: AttemptRequest, tip: str) -> _Prepared:
    """The rest of the preconditions, and steps 1 to 3, which raise Refused."""
    git = lab.git
    ledger = read_ledger(git, tip)
    require_lab_tip(git, tip, ledger)
    base = resolve_commit(git, request.base, "--base")
    candidate = resolve_commit(git, request.candidate, "--candidate")
    if base != tip:
        raise Refused(
            "base",
            f"--base must be {LAB_MAIN_BRANCH}'s tip, {tip[:12]}, but {request.base!r} is "
            f"{base[:12]}: build the candidate on the tip",
        )
    if git.parents(candidate) != [base]:
        raise Refused(
            "one-commit",
            "the candidate must be one commit whose only parent is --base: squash the change "
            "into one commit on the tip",
        )
    require_no_rejected_ahead(git, ledger)
    attempt_id = ledger.next_id()
    rejected_ref = f"{REJECTED_PREFIX}{attempt_id}"
    require_creatable(
        git,
        candidate,
        [(PENDING_REF, "pending"), (rejected_ref, "rejected-ref")],
        "before the first SPRT",
    )
    require_lockable(git)
    require_runner(lab.repo)
    require_no_runner_worktrees(git, lab.repo, [base, candidate])

    # Step 1: scope.
    changed = git.changed_paths(base, candidate)
    outside = [path for path in changed if not path.startswith(f"{ENGINE_DIR}/")]
    if outside:
        raise Refused(
            "scope",
            f"the candidate changes files outside {ENGINE_DIR}/, which only the maintainer "
            f"changes: {list_paths(outside)}",
        )
    if not changed:
        raise Refused("scope", "the candidate changes nothing")
    tree = git.tree(candidate, ENGINE_DIR)
    if tree is None:
        raise Refused("scope", f"the candidate has no {ENGINE_DIR}/")
    try:
        _require_built_as_its_base(git, base, candidate)
    except ProjectFileError as e:
        raise Refused(
            "scope", f"{e}, so the lab can't tell how uv would build the candidate"
        ) from e

    # Step 2: no retries.
    earlier = ledger.attempt_for_tree(tree)
    if earlier is not None:
        raise Refused(
            "retry",
            f"attempt {earlier.id} already tested this engine code (tree {tree[:12]}) and "
            f"was {earlier.verdict}: each engine tree gets one attempt",
        )

    # Step 3: the harness, and the book.
    harness = harness_state(git, lab.repo, lab.config.book)
    return _Prepared(
        id=attempt_id,
        hypothesis=request.hypothesis,
        tip=tip,
        base=base,
        candidate=candidate,
        engine_tree=tree,
        ledger=ledger,
        harness=harness,
    )


def _stage_record(
    name: Literal["fast", "confirm"],
    settings: StageSettings,
    report: RunReport,
    judgement: Judgement,
) -> StageRecord:
    """Record a stage: its settings, its tally, and its judgement."""
    complete, progress = report.complete, report.progress
    if complete is not None:
        games, wins, losses, draws = (
            complete.total_games,
            complete.wins,
            complete.losses,
            complete.draws,
        )
        errors, llr = complete.errors, complete.llr
    elif progress is not None:
        games, wins, losses, draws = (
            progress.games_total,
            progress.wins,
            progress.losses,
            progress.draws,
        )
        errors, llr = progress.errors, progress.llr
    else:
        games = wins = losses = draws = errors = 0
        llr = None
    return StageRecord(
        name=name,
        tc=settings.tc,
        elo0=settings.elo0,
        elo1=settings.elo1,
        alpha=settings.alpha,
        beta=settings.beta,
        max_games=settings.max_games,
        max_time_losses=settings.max_time_losses,
        seed=report.seed,
        result=None if complete is None else complete.result,
        games=games,
        wins=wins,
        losses=losses,
        draws=draws,
        errors=errors,
        llr=llr,
        terminations=None if complete is None else dict(complete.terminations),
        elo=None if complete is None else complete.elo,
        elo_lower=None if complete is None else complete.elo_lower,
        elo_upper=None if complete is None else complete.elo_upper,
        duration_s=report.duration_s,
        outcome=judgement.outcome,
        reasons=list(judgement.reasons),
        message=judgement.message,
    )


@dataclass(frozen=True)
class _Played:
    """The SPRTs an attempt ran, and its verdict, explained in ``message``."""

    stages: list[StageRecord]
    verdict: Verdict
    reasons: list[str]
    message: str


@dataclass(frozen=True)
class _Unplayed:
    """Why an attempt stopped before its first SPRT, so isn't recorded."""

    kind: Literal["failed", "refused"]
    message: str
    check: Check | None = None


def _stopped_before(lab: Lab, prepared: _Prepared, name: str) -> tuple[list[str], str] | None:
    """Why the attempt can't play the ``name`` SPRT, as its reasons and message, or None.

    The harness must be as it was, and nothing in the runner's way. Each is
    checked only while nothing has stopped the attempt yet.
    """
    change = harness_change(lab.git, lab.repo, lab.config.book, prepared.harness)
    if change is not None:
        return [HARNESS_CHANGED], f"before the {name} SPRT, {change}"
    in_way = runner_worktree_problem(lab.git, lab.repo, [prepared.base, prepared.candidate])
    if in_way is not None:
        return [WORKTREE], f"before the {name} SPRT, {in_way}"
    return None


async def _play(
    lab: Lab, prepared: _Prepared, stop: asyncio.Event, keep_pending: Callable[[], str]
) -> tuple[_Played, str] | _Unplayed:
    """Steps 5 and 6, and the commit refs/lab/pending holds, written by ``keep_pending``.

    ``keep_pending`` runs right before the first SPRT. Until then, nothing has
    been played, and nothing is recorded if the attempt stops.
    """
    stages: list[StageRecord] = []
    pending: str | None = None
    to_play: list[tuple[Literal["fast", "confirm"], StageSettings]] = [
        ("fast", lab.config.fast),
        ("confirm", lab.config.confirm),
    ]
    for name, settings in to_play:
        stopped = _stopped_before(lab, prepared, name)
        if stopped is not None and stopped[0] == [WORKTREE] and pending is None:
            return _Unplayed("refused", stopped[1], "worktree")
        if stopped is None and await stop_requested(stop):
            stopped = ([INTERRUPTED], f"stopped by a signal before the {name} SPRT")
        if stopped is not None:
            if pending is None:
                return _Unplayed("failed", f"{stopped[1]}; nothing was recorded")
            return _Played(stages, "failed", *stopped), pending
        if pending is None:
            try:
                # The record's deletes need packed-refs.lock, which a git
                # killed during step 4 can have left, to fail the record
                # after the games.
                require_lockable(lab.git)
            except Refused as e:
                return _Unplayed("refused", f"before the {name} SPRT, {e.message}", e.check)
            try:
                pending = keep_pending()
            except (GitError, LedgerError, ValueError) as e:
                return _Unplayed(
                    "refused",
                    f"the lab couldn't write {PENDING_REF}, which records the attempt as failed "
                    f"in case the lab stops before it records it, so it played nothing: {e}",
                    "pending",
                )
            if await stop_requested(stop):
                # A signal while it was written: nothing has played, so take it back.
                taken_back = _take_back(lab, prepared, pending)
                if isinstance(taken_back, _Unplayed):
                    return taken_back
                # It stays, so the attempt counts, as the next command would have it.
                message = (
                    f"stopped by a signal before the {name} SPRT, and {PENDING_REF} couldn't be "
                    f"taken back: {taken_back}"
                )
                return _Played([], "failed", [INTERRUPTED], message), pending
        report = await lab.runner.run(_request(lab, prepared, name, settings), stop)
        judgement = judge_sprt(report, settings.max_time_losses)
        stages.append(_stage_record(name, settings, report, judgement))
        if judgement.outcome != "pass":
            verdict: Verdict = "rejected" if judgement.outcome == "reject" else "failed"
            message = f"at the {name} SPRT, {judgement.message}"
            return _Played(stages, verdict, list(judgement.reasons), message), pending
    fast, confirm = stages
    message = f"fast SPRT {fast.message}; confirmation SPRT {confirm.message}"
    assert pending is not None, "both SPRTs ran, so the first wrote refs/lab/pending"
    return _Played(stages, "accepted", [], message), pending


def _request(lab: Lab, prepared: _Prepared, name: str, settings: StageSettings) -> RunRequest:
    return RunRequest(
        label=f"attempt {prepared.id} {name} SPRT",
        base=f"{ENGINE_ID}:{prepared.base}",
        test=f"{ENGINE_ID}:{prepared.candidate}",
        tc=settings.tc,
        concurrency=lab.config.concurrency,
        book=lab.config.book,
        max_games=settings.max_games,
        timeout_s=settings.timeout_minutes * 60.0,
        elo0=settings.elo0,
        elo1=settings.elo1,
        alpha=settings.alpha,
        beta=settings.beta,
        early_stop=True,
    )


def _entry(
    lab: Lab, prepared: _Prepared, played: _Played, started_at: datetime, correctness_s: float
) -> AttemptEntry:
    return AttemptEntry(
        kind="attempt",
        id=prepared.id,
        started_at=started_at,
        finished_at=lab.now(),
        hypothesis=prepared.hypothesis,
        base=prepared.base,
        candidate=prepared.candidate,
        engine_tree=prepared.engine_tree,
        harness=prepared.harness.commit,
        book=lab.config.book,
        book_sha256=prepared.harness.book_sha256,
        concurrency=lab.config.concurrency,
        config_sha256=lab.config_sha256,
        correctness_commands=[list(command) for command in lab.config.correctness.commands],
        correctness_s=correctness_s,
        stages=played.stages,
        verdict=played.verdict,
        reasons=played.reasons,
        message=f"{played.verdict}: {played.message}",
    )


def _take_back(lab: Lab, prepared: _Prepared, pending: str) -> _Unplayed | str:
    """Delete refs/lab/pending and the rejected ref before anything has played.

    Returns:
        The attempt's outcome, which records nothing, or git's error if it
        couldn't delete them.
    """
    try:
        lab.git.update_refs(
            [
                RefUpdate(PENDING_REF, None, pending),
                RefUpdate(prepared.rejected_ref, None, prepared.candidate),
            ],
            f"lab: attempt {prepared.id} stopped before its first SPRT",
        )
    except GitError as e:
        return str(e)
    return _Unplayed("failed", "stopped by a signal before the fast SPRT; nothing was recorded")


def _record(lab: Lab, prepared: _Prepared, entry: AttemptEntry, pending: str) -> Outcome:
    """Commit the ledger line, and move lab/main and clear refs/lab/pending in one go.

    The candidate's ``refs/lab/rejected/<id>``, written with refs/lab/pending,
    goes if it was accepted.
    """
    accepted = entry.verdict == "accepted"
    parent = prepared.candidate if accepted else prepared.base
    summary = f"lab: record attempt {entry.id}, {entry.verdict}"
    try:
        text = prepared.ledger.append(entry)
        commit = lab.git.commit_file(
            parent, LEDGER_PATH, text, f"{summary}\n\nHypothesis: {entry.hypothesis}\n"
        )
        updates = [
            RefUpdate(LAB_MAIN, commit, prepared.tip),
            RefUpdate(RECORDED_REF, commit, prepared.tip),
            RefUpdate(PENDING_REF, None, pending),
        ]
        if accepted:
            updates.append(RefUpdate(prepared.rejected_ref, None, prepared.candidate))
        lab.git.update_refs(updates, summary)
    except (GitError, LedgerError, ValueError) as e:
        return Outcome(
            "failed",
            f"attempt {entry.id} was {entry.verdict}, but the lab couldn't record it: {e}. "
            f"{PENDING_REF} still records it as failed: the next lab attempt or lab anchor "
            f"puts that on {LAB_MAIN_BRANCH}, with {LAB_MAIN_BRANCH} where this attempt "
            f"started, at {prepared.tip[:12]}",
            "record",
            entry,
        )
    if accepted:
        message = (
            f"attempt {entry.id} accepted: {LAB_MAIN_BRANCH} is now {commit[:12]}; {entry.message}"
        )
    else:
        message = (
            f"attempt {entry.id} {entry.message}; the candidate is kept as {prepared.rejected_ref}"
        )
    return Outcome(entry.verdict, message, None, entry)


async def run_attempt(lab: Lab, request: AttemptRequest, stop: asyncio.Event) -> Outcome:
    """Test a candidate, and keep or reject it.

    Args:
        lab: What the command works with.
        request: The candidate.
        stop: Set to stop the attempt early, as a signal handler does.

    Returns:
        ``accepted``, ``rejected`` or ``failed`` with the entry recorded, a
        failure's with no stages if a signal came as refs/lab/pending was
        written and git couldn't take it back; ``refused`` with nothing of
        this attempt's recorded; or ``failed`` with nothing recorded, when a
        signal stopped the attempt before any game, or the harness changed
        before the first SPRT. Any of them may first record what an earlier
        command left in refs/lab/pending, and its message then starts by
        saying so. If the lab crashes or is killed once it has written
        refs/lab/pending, the next command records the attempt as failed.
    """
    started_at = lab.now()
    first = ""
    try:
        tip, recovered = recover_pending(lab.git)
        first = recorded_first(recovered)
        prepared = _prepare(lab, request, tip)
    except Refused as e:
        return Outcome("refused", first + e.message, e.check)
    outcome = await _check_and_play(lab, prepared, stop, started_at)
    return replace(outcome, message=first + outcome.message) if first else outcome


async def _check_and_play(
    lab: Lab, prepared: _Prepared, stop: asyncio.Event, started_at: datetime
) -> Outcome:
    """Steps 4 to 6, and the record."""
    # Step 4: the candidate's own checks.
    if await stop_requested(stop):
        return Outcome("failed", "stopped by a signal before the checks; nothing was recorded")
    correctness = await lab.check(prepared.candidate, lab.config.correctness, stop)
    if correctness.stopped:
        return Outcome(
            "failed", "stopped by a signal during the correctness checks; nothing was recorded"
        )
    if not correctness.ran:
        return Outcome(
            "refused",
            f"the lab couldn't run the candidate's checks, for a reason outside the candidate: "
            f"{correctness.message}",
            "environment",
        )
    if not correctness.passed:
        return Outcome(
            "refused", f"the candidate's checks failed: {correctness.message}", "correctness"
        )

    def keep_pending() -> str:
        unrecorded = _Played(
            [], "failed", [UNRECORDED], "the lab stopped during the SPRTs without recording them"
        )
        entry = _entry(lab, prepared, unrecorded, started_at, correctness.duration_s)
        rejected = RefUpdate(prepared.rejected_ref, prepared.candidate, None)
        return write_pending(lab.git, prepared.tip, prepared.ledger, entry, [rejected])

    played = await _play(lab, prepared, stop, keep_pending)
    if isinstance(played, _Unplayed):
        return Outcome(played.kind, played.message, played.check)
    result, pending = played
    entry = _entry(lab, prepared, result, started_at, correctness.duration_s)
    return _record(lab, prepared, entry, pending)
