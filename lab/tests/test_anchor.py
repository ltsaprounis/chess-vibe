"""Unit tests for ``lab anchor``: its matches, its milestones, and what it records."""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import pytest
from lab.anchor import run_anchor
from lab.attempt import AttemptRequest, run_attempt
from lab.git import GitError, RefUpdate, Worktree
from lab.ledger import LEDGER_PATH, AnchorEntry, Ledger
from lab.outcome import Outcome
from lab.runs import RunReport, RunRequest

from tests.doubles import BOOK_TEXT, CONFIG_SHA256, World, broken, finished, make_world, stopped
from tests.entries import anchor as anchor_entry
from tests.entries import attempt as attempt_entry
from tests.history import record_anchor, record_attempt

pytestmark = pytest.mark.asyncio

LAB_MAIN = "refs/heads/lab/main"
ENGINE_DIR = "engines/lab-engine"


async def _anchor(world: World, stop: asyncio.Event | None = None) -> Outcome:
    return await run_anchor(world.lab, stop or asyncio.Event())


def _match(elo_lower: float | None = 12.0, **complete: Any) -> RunReport:
    return finished("fixed", elo_lower=elo_lower, **complete)


def _ledger(world: World) -> Ledger:
    return Ledger.parse(world.git.read_file(world.git.refs[LAB_MAIN], LEDGER_PATH) or "")


def _last_anchor(world: World) -> AnchorEntry:
    entry = _ledger(world).entries[-1]
    assert isinstance(entry, AnchorEntry)
    return entry


def _with_milestones(world: World, *engines: str, tip_engine: str | None = "newest\n") -> list[str]:
    """Freeze a version with each engine text as milestones 1, 2, ..., then accept ``tip_engine``.

    Each engine comes onto lab/main as the lab would bring it, as an accepted
    attempt (unless lab/main has it already), and an anchor run freezes it.
    Returns the milestones' versions. With ``tip_engine`` None, the newest
    milestone stays lab/main's tip.
    """
    git = world.git
    versions: list[str] = []
    for number, engine in enumerate(engines, start=1):
        if git.read_file(git.refs[LAB_MAIN], f"{ENGINE_DIR}/engine.py") != engine:
            record_attempt(git, attempt_entry(), engine=engine)
        versions.append(record_anchor(git, anchor_entry(milestone=number)).version)
    if tip_engine is not None:
        record_attempt(git, attempt_entry(), engine=tip_engine)
    return versions


def _assert_refused(world: World, outcome: Outcome, check: str, *words: str) -> None:
    assert (outcome.kind, outcome.check, outcome.exit_code) == ("refused", check, 3)
    assert outcome.entry is None
    for word in words:
        assert word in outcome.message
    assert world.runner.requests == []


def _register_a_worktree(world: World, commit: str) -> None:
    """A worktree git has where the runner would check ``commit`` out."""
    there = world.repo / ".worktrees" / commit
    there.mkdir(parents=True)
    (there / ".git").write_text("gitdir: elsewhere\n")
    world.git.worktrees.add(str(there))


def _turn_up_after_the_checks(world: World, change: Callable[[], object]) -> None:
    """Make ``change`` once the run's checks are done, as the first match is about to start.

    The checks look at the harness once; the next look is the one before the
    first match.
    """
    real_dirty = world.git.dirty
    looks: list[Sequence[str]] = []

    def dirty(paths: Sequence[str]) -> list[str]:
        looks.append(paths)
        if len(looks) == 2:
            change()
        return real_dirty(paths)

    world.git.dirty = dirty  # type: ignore[method-assign]


class TestRefusals:
    async def test_no_identity(self, tmp_path: Path) -> None:
        world = make_world(tmp_path)
        world.git.identity = False

        _assert_refused(world, await _anchor(world), "identity")

    async def test_no_lab_main(self, tmp_path: Path) -> None:
        world = make_world(tmp_path)
        del world.git.refs[LAB_MAIN]
        del world.git.refs["refs/lab/recorded"]

        _assert_refused(world, await _anchor(world), "lab-main", "start it with `lab init`")

    async def test_a_lab_main_deleted_is_put_back(self, tmp_path: Path) -> None:
        world = make_world(tmp_path)
        del world.git.refs[LAB_MAIN]

        outcome = await _anchor(world)

        _assert_refused(world, outcome, "lab-main", f"`git branch lab/main {world.base}`")
        assert "lab init" not in outcome.message

    async def test_lab_main_holding_more_than_the_engine_and_its_ledger(
        self, tmp_path: Path
    ) -> None:
        world = make_world(tmp_path)
        tip = world.git.add_commit({"engines.json": "[]\n", "shared/lib.py": "s\n"}, [world.base])
        world.git.refs[LAB_MAIN] = world.git.refs["refs/lab/recorded"] = tip

        outcome = await _anchor(world)

        _assert_refused(
            world, outcome, "layout", "engines.json, shared/lib.py", "refs/lab/recorded"
        )
        assert "lab init" not in outcome.message
        assert world.git.refs[LAB_MAIN] == tip

    async def test_lab_main_moved_by_hand_onto_more_than_the_engine(self, tmp_path: Path) -> None:
        world = make_world(tmp_path)
        tip = world.git.add_commit({"engines.json": "[]\n", "shared/lib.py": "s\n"}, [world.base])
        world.git.refs[LAB_MAIN] = tip

        outcome = await _anchor(world)

        _assert_refused(
            world, outcome, "tip", f"`git update-ref refs/heads/lab/main {world.base} {tip}`"
        )
        assert world.git.refs[LAB_MAIN] == tip

    async def test_an_engine_change_committed_straight_onto_lab_main(self, tmp_path: Path) -> None:
        world = make_world(tmp_path, _match())
        tuned = world.git.add_commit({f"{ENGINE_DIR}/engine.py": "hand-tuned\n"}, [world.base])
        world.git.refs[LAB_MAIN] = tuned

        _assert_refused(world, await _anchor(world), "tip", tuned[:12], "`lab attempt`")
        assert world.git.refs[LAB_MAIN] == tuned

    async def test_a_held_ref_lock_is_refused_before_anything_runs(self, tmp_path: Path) -> None:
        world = make_world(tmp_path, _match())
        world.git.locked.add("refs/heads/lab/main")

        _assert_refused(world, await _anchor(world), "ref-lock", "refs/heads/lab/main.lock")

    async def test_lab_main_moved_back_to_an_older_record(self, tmp_path: Path) -> None:
        world = make_world(tmp_path, _match(-5.0))
        assert (await _anchor(world)).kind == "flagged"
        world.git.refs[LAB_MAIN] = world.base

        outcome = await _anchor(world)

        assert (outcome.kind, outcome.check, outcome.exit_code) == ("refused", "tip", 3)
        assert "the lab's last record is" in outcome.message
        assert len(world.runner.requests) == 1
        assert world.git.refs[LAB_MAIN] == world.base

    async def test_a_root_commit_put_on_lab_main_by_hand(self, tmp_path: Path) -> None:
        # Rebuilt by hand with no parent, lab/main would pass for lab init's
        # commit, uv settings and all, but it isn't the lab's last record.
        world = make_world(tmp_path, _match())
        root = world.git.add_commit(
            {
                "engines/lab-engine/engine.py": "v1\n",
                "engines/lab-engine/uv.toml": 'python-preference = "only-managed"\n',
            }
        )
        world.git.refs[LAB_MAIN] = root

        outcome = await _anchor(world)

        assert (outcome.kind, outcome.check) == ("refused", "tip")
        assert f"lab/main is at {root[:12]}" in outcome.message
        assert world.runner.requests == []
        assert world.git.refs[LAB_MAIN] == root

    async def test_lab_main_checked_out(self, tmp_path: Path) -> None:
        world = make_world(tmp_path)
        world.git.checked_out.add(LAB_MAIN)

        _assert_refused(world, await _anchor(world), "checked-out")

    async def test_a_corrupt_ledger(self, tmp_path: Path) -> None:
        world = make_world(tmp_path)
        corrupt = world.git.add_commit({LEDGER_PATH: "nonsense\n"}, [world.base])
        world.git.refs[LAB_MAIN] = world.git.refs["refs/lab/recorded"] = corrupt

        _assert_refused(world, await _anchor(world), "ledger", "line 1")

    async def test_no_runner(self, tmp_path: Path) -> None:
        world = make_world(tmp_path)
        (world.repo / "sprt-runner" / ".venv" / "bin" / "python").unlink()

        _assert_refused(world, await _anchor(world), "runner")

    @pytest.mark.parametrize("which", ["tip", "random-engine", "milestone"])
    async def test_a_worktree_the_runner_would_reuse(self, tmp_path: Path, which: str) -> None:
        world = make_world(tmp_path, _match(), _match())
        (milestone,) = _with_milestones(world, "m1\n")
        commit = {"tip": world.git.refs[LAB_MAIN], "random-engine": world.head}.get(
            which, milestone
        )
        (world.repo / ".worktrees" / commit).mkdir(parents=True)
        (world.repo / ".worktrees" / commit / ".git").write_text("gitdir: elsewhere\n")
        world.git.worktrees.add(str(world.repo / ".worktrees" / commit))
        tip = world.git.refs[LAB_MAIN]

        outcome = await _anchor(world)

        assert (outcome.kind, outcome.check) == ("refused", "worktree")
        assert f".worktrees/{commit}" in outcome.message
        assert world.runner.requests == []
        assert world.git.refs[LAB_MAIN] == tip

    async def test_a_dirty_harness(self, tmp_path: Path) -> None:
        world = make_world(tmp_path)
        world.git.dirty_paths = ["shared/lib.py"]

        _assert_refused(world, await _anchor(world), "harness", "shared/lib.py")

    async def test_a_missing_book(self, tmp_path: Path) -> None:
        world = make_world(tmp_path)
        (world.repo / "books" / "test.epd").unlink()

        _assert_refused(world, await _anchor(world), "book")

    async def test_a_rejected_ref_ahead_of_the_ledger(self, tmp_path: Path) -> None:
        # Both refs moved back past rejected attempt 2: a run recorded as id 2
        # would make that permanent, and the rejected engine could be tried again.
        world = make_world(tmp_path, finished(), finished(), finished("H0"), _match())
        first = await run_attempt(
            world.lab, AttemptRequest("first", world.base, world.candidate), asyncio.Event()
        )
        assert first.kind == "accepted"
        accepted = world.git.refs[LAB_MAIN]
        rejected = world.git.add_commit({f"{ENGINE_DIR}/engine.py": "v3\n"}, [accepted])
        second = await run_attempt(
            world.lab, AttemptRequest("second", accepted, rejected), asyncio.Event()
        )
        assert second.kind == "rejected"
        world.git.refs[LAB_MAIN] = world.git.refs["refs/lab/recorded"] = accepted
        played = len(world.runner.requests)

        outcome = await _anchor(world)

        assert (outcome.kind, outcome.check, outcome.entry) == ("refused", "rejected-ref", None)
        assert "refs/lab/rejected/2" in outcome.message
        assert "next entry is 2" in outcome.message
        assert len(world.runner.requests) == played
        assert world.git.refs[LAB_MAIN] == accepted
        assert "refs/lab/pending" not in world.git.refs

    async def test_a_git_error_listing_the_worktrees(self, tmp_path: Path) -> None:
        world = make_world(tmp_path, _match())

        def list_fails() -> list[Worktree]:
            raise GitError("git worktree list --porcelain -z failed (129): error: unknown switch")

        world.git.registered_worktrees = list_fails  # type: ignore[method-assign]

        _assert_refused(world, await _anchor(world), "worktree", "unknown switch")

    async def test_lab_main_without_the_engine(self, tmp_path: Path) -> None:
        world = make_world(tmp_path)
        gone = world.git.add_commit({f"{ENGINE_DIR}/engine.py": None}, [world.base])
        world.git.refs[LAB_MAIN] = world.git.refs["refs/lab/recorded"] = gone

        _assert_refused(world, await _anchor(world), "lab-main", "no engines/lab-engine/")


class TestOneRunPerEngine:
    """Anchoring the same engine code again can't freeze it by chance."""

    async def test_the_newest_milestone(self, tmp_path: Path) -> None:
        world = make_world(tmp_path)
        _with_milestones(world, "m1\n", "m2\n", tip_engine=None)

        _assert_refused(world, await _anchor(world), "retry", "anchor run 4", "milestone 2")

    async def test_a_flagged_tip(self, tmp_path: Path) -> None:
        world = make_world(tmp_path, _match(-5.0))
        assert (await _anchor(world)).kind == "flagged"

        outcome = await _anchor(world)

        assert (outcome.kind, outcome.check) == ("refused", "retry")
        assert "anchor run 1" in outcome.message
        assert "flagged" in outcome.message
        assert len(world.runner.requests) == 1

    async def test_a_tip_whose_run_failed(self, tmp_path: Path) -> None:
        world = make_world(tmp_path, broken())
        assert (await _anchor(world)).kind == "failed"

        outcome = await _anchor(world)

        assert (outcome.kind, outcome.check) == ("refused", "retry")
        assert "failed" in outcome.message

    async def test_an_older_milestones_engine(self, tmp_path: Path) -> None:
        world = make_world(tmp_path)
        # lab init's engine, frozen as milestone 1 and brought back by a later
        # attempt, which no attempt had tested.
        _with_milestones(world, "v1\n", "m2\n", tip_engine="v1\n")

        _assert_refused(world, await _anchor(world), "retry", "anchor run 1", "milestone 1")


class TestFirstRun:
    async def test_freezes_a_tip_clearly_stronger_than_random_engine(self, tmp_path: Path) -> None:
        world = make_world(tmp_path, _match(elo_lower=300.0))

        outcome = await _anchor(world)

        assert (outcome.kind, outcome.exit_code) == ("milestone", 0)
        assert [r.base for r in world.runner.requests] == [f"random-engine:{world.head}"]
        entry = _last_anchor(world)
        assert outcome.entry == entry
        assert (entry.outcome, entry.milestone, entry.previous) == ("milestone", 1, "random-engine")
        assert entry.reasons == []
        assert "milestone 1" in outcome.message
        tip = world.git.refs[LAB_MAIN]
        assert world.git.parents(tip) == [world.base]
        assert world.git.changed_paths(world.base, tip) == [LEDGER_PATH]

    async def test_plays_each_match_as_configured(self, tmp_path: Path) -> None:
        world = make_world(tmp_path, _match())

        await _anchor(world)

        (request,) = world.runner.requests
        assert request == RunRequest(
            label="anchor 1: lab/main vs random-engine",
            base=f"random-engine:{world.head}",
            test=f"lab-engine:{world.base}",
            tc="wtime=1000,btime=1000,winc=10,binc=10",
            concurrency=2,
            book="books/test.epd",
            max_games=20,
            timeout_s=900.0,
            early_stop=False,
        )

    async def test_records_the_run(self, tmp_path: Path) -> None:
        world = make_world(tmp_path, _match(wins=15, losses=2, draws=3, seed=31))

        await _anchor(world)
        entry = _last_anchor(world)

        assert entry.id == 1
        assert entry.version == world.base
        assert entry.engine_tree == world.git.tree(world.base, ENGINE_DIR)
        assert entry.harness == world.head
        assert entry.harness != entry.version
        assert entry.book == "books/test.epd"
        assert entry.book_sha256 == hashlib.sha256(BOOK_TEXT.encode()).hexdigest()
        assert entry.config_sha256 == CONFIG_SHA256
        assert (entry.concurrency, entry.games, entry.max_time_losses) == (2, 20, 0)
        assert entry.tc == "wtime=1000,btime=1000,winc=10,binc=10"
        (match,) = entry.matches
        assert match.opponent == "random-engine"
        assert match.engine == f"random-engine:{world.head}"
        assert (match.seed, match.games, match.wins, match.losses, match.draws) == (
            31,
            20,
            15,
            2,
            3,
        )
        assert (match.elo, match.elo_lower, match.elo_upper) == (141.0, 12.0, 220.0)
        assert match.terminations is not None
        assert (match.outcome, match.reasons) == ("pass", [])
        assert match.duration_s == 300.0
        assert entry.finished_at > entry.started_at

    async def test_numbers_on_from_earlier_entries(self, tmp_path: Path) -> None:
        world = make_world(tmp_path, _match())
        record_attempt(world.git, attempt_entry(verdict="rejected", reasons=["h0"]))

        await _anchor(world)

        assert [e.id for e in _ledger(world).entries] == [1, 2]
        assert _last_anchor(world).milestone == 1


class TestLaterRuns:
    async def test_plays_every_milestone_oldest_first(self, tmp_path: Path) -> None:
        world = make_world(tmp_path, _match(), _match(), _match())
        first, second = _with_milestones(world, "m1\n", "m2\n")

        outcome = await _anchor(world)

        assert [r.base for r in world.runner.requests] == [
            f"random-engine:{world.head}",
            f"lab-engine:{first}",
            f"lab-engine:{second}",
        ]
        assert [r.label for r in world.runner.requests] == [
            "anchor 6: lab/main vs random-engine",
            "anchor 6: lab/main vs milestone 1",
            "anchor 6: lab/main vs milestone 2",
        ]
        entry = _last_anchor(world)
        assert [m.opponent for m in entry.matches] == [
            "random-engine",
            "milestone 1",
            "milestone 2",
        ]
        assert entry.previous == "milestone 2"
        assert (entry.outcome, entry.milestone) == ("milestone", 3)
        assert outcome.kind == "milestone"

    async def test_flagged_when_not_clearly_stronger_than_the_newest(self, tmp_path: Path) -> None:
        world = make_world(tmp_path, _match(300.0), _match(40.0), _match(-5.0))
        _with_milestones(world, "m1\n", "m2\n")
        before = world.git.refs[LAB_MAIN]

        outcome = await _anchor(world)

        assert (outcome.kind, outcome.exit_code) == ("flagged", 4)
        entry = _last_anchor(world)
        assert (entry.outcome, entry.milestone) == ("flagged", None)
        assert entry.reasons == ["not_clearly_stronger"]
        assert "milestone 2" in outcome.message
        assert "+141.0 [-5.0, +220.0]" in outcome.message
        assert world.git.parents(world.git.refs[LAB_MAIN]) == [before]

    async def test_flagged_when_a_match_was_not_clean(self, tmp_path: Path) -> None:
        world = make_world(tmp_path, _match(300.0, engine_crash=1))

        outcome = await _anchor(world)

        assert outcome.kind == "flagged"
        entry = _last_anchor(world)
        assert entry.milestone is None
        assert entry.reasons == ["engine_crash"]
        assert entry.matches[0].reasons == ["engine_crash"]
        assert "engine_crash" in outcome.message

    async def test_an_unclean_match_before_the_last_flags_the_tip(self, tmp_path: Path) -> None:
        world = make_world(tmp_path, _match(300.0, engine_crash=1), _match(80.0))
        _with_milestones(world, "m1\n")

        outcome = await _anchor(world)

        assert outcome.kind == "flagged"
        entry = _last_anchor(world)
        assert entry.reasons == ["engine_crash"]
        assert "against random-engine" in outcome.message

    async def test_a_reason_shared_by_two_matches_is_given_once(self, tmp_path: Path) -> None:
        world = make_world(
            tmp_path, _match(300.0, engine_crash=1), _match(80.0, engine_crash=2, errors=1)
        )
        _with_milestones(world, "m1\n")

        await _anchor(world)

        entry = _last_anchor(world)
        assert entry.reasons == ["engine_crash", "errors"]
        assert [m.errors for m in entry.matches] == [0, 1]

    async def test_time_losses_within_the_limit_are_clean(self, tmp_path: Path) -> None:
        world = make_world(tmp_path, _match(300.0, timeout=2), **{"anchor.max_time_losses": 2})

        outcome = await _anchor(world)

        assert outcome.kind == "milestone"
        assert _last_anchor(world).matches[0].outcome == "pass"

    async def test_every_game_won_is_clearly_stronger(self, tmp_path: Path) -> None:
        report = finished(
            "fixed", wins=20, losses=0, draws=0, elo=None, elo_lower=None, elo_upper=None
        )
        world = make_world(tmp_path, report)

        outcome = await _anchor(world)

        assert outcome.kind == "milestone"
        assert "+inf [+inf, +inf]" in outcome.message


class TestFailures:
    """A run that has started a match is recorded however it ends, so it can't be retried."""

    async def test_a_failed_match_is_recorded(self, tmp_path: Path) -> None:
        world = make_world(tmp_path, _match(), broken("Failed to resolve engines"), _match())
        _with_milestones(world, "m1\n", "m2\n")
        before = world.git.refs[LAB_MAIN]

        outcome = await _anchor(world)

        assert (outcome.kind, outcome.exit_code) == ("failed", 5)
        assert "milestone 1" in outcome.message
        assert "Failed to resolve engines" in outcome.message
        assert len(world.runner.requests) == 2
        entry = _last_anchor(world)
        assert outcome.entry == entry
        assert (entry.outcome, entry.milestone, entry.reasons) == ("failed", None, ["runner"])
        assert [m.outcome for m in entry.matches] == ["pass", "fail"]
        assert entry.previous == "milestone 2"
        assert world.git.parents(world.git.refs[LAB_MAIN]) == [before]

    async def test_a_result_that_is_not_a_fixed_match(self, tmp_path: Path) -> None:
        world = make_world(tmp_path, finished("H1"))

        outcome = await _anchor(world)

        assert outcome.kind == "failed"
        entry = _last_anchor(world)
        assert entry.reasons == ["unexpected_result"]
        (match,) = entry.matches
        assert (match.games, match.wins) == (100, 60)
        assert (match.terminations, match.elo, match.elo_lower, match.elo_upper) == (
            None,
            None,
            None,
            None,
        )

    async def test_a_stop_during_a_match_is_recorded(self, tmp_path: Path) -> None:
        world = make_world(tmp_path, stopped(games=5))

        outcome = await _anchor(world)

        assert outcome.kind == "failed"
        entry = _last_anchor(world)
        assert entry.reasons == ["interrupted"]
        (match,) = entry.matches
        assert (match.games, match.wins, match.losses, match.draws) == (5, 3, 1, 1)
        assert match.errors == 1
        assert (match.outcome, match.terminations) == ("fail", None)

    async def test_a_stop_between_matches_is_recorded(self, tmp_path: Path) -> None:
        world = make_world(tmp_path, _match(), _match())
        _with_milestones(world, "m1\n")
        world.runner.on_run = lambda request, stop: stop.set()

        outcome = await _anchor(world)

        assert outcome.kind == "failed"
        assert len(world.runner.requests) == 1
        entry = _last_anchor(world)
        assert entry.reasons == ["interrupted"]
        assert [m.opponent for m in entry.matches] == ["random-engine"]

    async def test_a_stop_before_the_first_match_records_nothing(self, tmp_path: Path) -> None:
        world = make_world(tmp_path, _match())
        stop = asyncio.Event()
        stop.set()

        outcome = await _anchor(world, stop)

        assert (outcome.kind, outcome.entry) == ("failed", None)
        assert world.runner.requests == []
        assert world.git.refs[LAB_MAIN] == world.base

    async def test_a_worktree_that_turns_up_between_matches(self, tmp_path: Path) -> None:
        world = make_world(tmp_path, _match(), _match())
        (milestone,) = _with_milestones(world, "m1\n")

        def make_one(request: RunRequest, stop: asyncio.Event) -> None:
            there = world.repo / ".worktrees" / milestone
            there.mkdir(parents=True)
            world.git.worktrees.add(str(there))

        world.runner.on_run = make_one

        outcome = await _anchor(world)

        assert outcome.kind == "failed"
        assert len(world.runner.requests) == 1
        entry = _last_anchor(world)
        assert entry.reasons == ["worktree"]
        assert "milestone 1" in entry.message

    async def test_a_worktree_that_turns_up_just_before_the_first_match(
        self, tmp_path: Path
    ) -> None:
        # After the checks, before refs/lab/pending: nothing has played, so nothing counts.
        world = make_world(tmp_path, _match())
        _turn_up_after_the_checks(world, lambda: _register_a_worktree(world, world.base))

        outcome = await _anchor(world)

        _assert_refused(world, outcome, "worktree", f".worktrees/{world.base}")
        assert world.git.refs[LAB_MAIN] == world.base
        assert "refs/lab/pending" not in world.git.refs

    async def test_a_ref_lock_left_just_before_the_first_match(self, tmp_path: Path) -> None:
        world = make_world(tmp_path, _match())
        _turn_up_after_the_checks(world, lambda: world.git.locked.add("packed-refs"))

        outcome = await _anchor(world)

        _assert_refused(world, outcome, "ref-lock", "packed-refs.lock")
        assert "refs/lab/pending" not in world.git.refs

    async def test_a_git_error_checking_the_runners_worktrees_between_matches(
        self, tmp_path: Path
    ) -> None:
        world = make_world(tmp_path, _match(), _match())
        _with_milestones(world, "m1\n")

        def list_fails() -> list[Worktree]:
            raise GitError("git worktree list --porcelain -z failed (128): fatal: bad config")

        def break_git(request: RunRequest, stop: asyncio.Event) -> None:
            world.git.registered_worktrees = list_fails  # type: ignore[method-assign]

        world.runner.on_run = break_git

        outcome = await _anchor(world)

        assert outcome.kind == "failed"
        assert len(world.runner.requests) == 1
        entry = _last_anchor(world)
        assert entry.reasons == ["worktree"]
        assert "fatal: bad config" in entry.message
        assert "refs/lab/pending" not in world.git.refs

    async def test_a_harness_change_between_matches_is_recorded(self, tmp_path: Path) -> None:
        world = make_world(tmp_path, _match(), _match())
        _with_milestones(world, "m1\n")

        def edit(request: RunRequest, stop: asyncio.Event) -> None:
            world.git.dirty_paths = ["sprt-runner/runner.py"]

        world.runner.on_run = edit

        outcome = await _anchor(world)

        assert outcome.kind == "failed"
        assert len(world.runner.requests) == 1
        assert _last_anchor(world).reasons == ["harness_changed"]

    async def test_a_git_error_checking_the_harness_between_matches_is_recorded(
        self, tmp_path: Path
    ) -> None:
        world = make_world(tmp_path, _match(), _match())
        _with_milestones(world, "m1\n")

        def index_breaks(paths: Sequence[str]) -> list[str]:
            raise GitError("git status failed (128): fatal: index file corrupt")

        def break_git(request: RunRequest, stop: asyncio.Event) -> None:
            world.git.dirty = index_breaks  # type: ignore[method-assign]

        world.runner.on_run = break_git

        outcome = await _anchor(world)

        assert outcome.kind == "failed"
        assert len(world.runner.requests) == 1
        entry = _last_anchor(world)
        assert entry.reasons == ["harness_changed"]
        assert "index file corrupt" in entry.message

    async def test_lab_main_moving_during_the_run(self, tmp_path: Path) -> None:
        world = make_world(tmp_path, _match())
        elsewhere = world.git.add_commit({"elsewhere.txt": "x\n"}, [world.base])
        world.runner.on_run = lambda request, stop: world.git.refs.update({LAB_MAIN: elsewhere})

        outcome = await _anchor(world)

        assert (outcome.kind, outcome.check) == ("failed", "record")
        assert isinstance(outcome.entry, AnchorEntry)
        assert world.git.refs[LAB_MAIN] == elsewhere


class _Killed(BaseException):
    """The lab dying during a run, as from SIGKILL or SIGQUIT: nothing after it runs."""


class TestStoppedShort:
    """A run that started a match counts even if the lab never got to record it."""

    @pytest.mark.parametrize("death", [_Killed, RuntimeError], ids=["killed", "crashed"])
    async def test_one_stopped_during_a_match_is_recorded_by_the_next_command(
        self, tmp_path: Path, death: type[BaseException]
    ) -> None:
        world = make_world(tmp_path, _match(), _match())

        def die(request: RunRequest, stop: asyncio.Event) -> None:
            raise death("the lab died during the match")

        world.runner.on_run = die

        with pytest.raises(death):
            await _anchor(world)

        assert world.git.refs[LAB_MAIN] == world.base
        pending = world.git.refs["refs/lab/pending"]
        world.runner.on_run = None

        outcome = await _anchor(world)

        assert (outcome.kind, outcome.check) == ("refused", "retry")
        assert outcome.message.startswith("first, anchor run 1, which had stopped before it")
        assert world.git.refs[LAB_MAIN] == pending
        assert "refs/lab/pending" not in world.git.refs
        entry = _last_anchor(world)
        assert (entry.id, entry.outcome, entry.reasons, entry.matches) == (
            1,
            "failed",
            ["unrecorded"],
            [],
        )
        assert (entry.version, entry.previous) == (world.base, "random-engine")
        assert len(world.runner.requests) == 1

    async def test_a_signal_while_the_record_is_written_plays_nothing(self, tmp_path: Path) -> None:
        world = make_world(tmp_path, _match())
        stop = asyncio.Event()
        real_update_refs = world.git.update_refs

        def update_and_signal(updates: Sequence[RefUpdate], message: str) -> None:
            real_update_refs(updates, message)
            if message.endswith("starts"):
                stop.set()

        world.git.update_refs = update_and_signal  # type: ignore[method-assign]

        outcome = await run_anchor(world.lab, stop)

        assert (outcome.kind, outcome.entry) == ("failed", None)
        assert "nothing was recorded" in outcome.message
        assert world.runner.requests == []
        assert world.git.refs[LAB_MAIN] == world.base
        assert "refs/lab/pending" not in world.git.refs

    async def test_a_signal_while_the_record_is_written_that_git_cannot_take_back(
        self, tmp_path: Path
    ) -> None:
        # The run then counts, as refs/lab/pending would have it count anyway.
        world = make_world(tmp_path, _match())
        stop = asyncio.Event()
        real_update_refs = world.git.update_refs

        def update_and_signal(updates: Sequence[RefUpdate], message: str) -> None:
            if "stopped before" in message:
                raise GitError("Unable to create 'packed-refs.lock': File exists")
            real_update_refs(updates, message)
            if message.endswith("starts"):
                stop.set()

        world.git.update_refs = update_and_signal  # type: ignore[method-assign]

        outcome = await run_anchor(world.lab, stop)

        assert outcome.kind == "failed"
        assert isinstance(outcome.entry, AnchorEntry)
        assert outcome.entry.reasons == ["interrupted"]
        assert "refs/lab/pending couldn't be taken back" in outcome.message
        assert "packed-refs.lock" in outcome.entry.message
        assert world.runner.requests == []
        assert world.git.refs[LAB_MAIN] == world.git.refs["refs/lab/recorded"] != world.base
        assert "refs/lab/pending" not in world.git.refs
        assert outcome.entry.matches == []

    async def test_a_result_that_cannot_be_written_is_left_pending(self, tmp_path: Path) -> None:
        # A runner error the ledger's JSON can't hold: a lone surrogate.
        world = make_world(tmp_path, broken("caf\udce9: build failed"))

        outcome = await _anchor(world)

        assert (outcome.kind, outcome.check) == ("failed", "record")
        assert isinstance(outcome.entry, AnchorEntry)
        assert world.git.refs[LAB_MAIN] == world.base
        assert "refs/lab/pending" in world.git.refs

    async def test_lab_main_checked_out_keeps_the_record_waiting(self, tmp_path: Path) -> None:
        world = make_world(tmp_path, _match())

        def die(request: RunRequest, stop: asyncio.Event) -> None:
            raise _Killed("the lab died during the match")

        world.runner.on_run = die
        with pytest.raises(_Killed):
            await _anchor(world)
        pending = world.git.refs["refs/lab/pending"]
        world.git.checked_out.add(LAB_MAIN)

        outcome = await _anchor(world)

        assert (outcome.kind, outcome.check) == ("refused", "checked-out")
        assert world.git.refs[LAB_MAIN] == world.base
        assert world.git.refs["refs/lab/pending"] == pending

    async def test_a_record_that_cannot_be_written_first_plays_nothing(
        self, tmp_path: Path
    ) -> None:
        world = make_world(tmp_path, _match())

        def no_space(parent: str, path: str, content: str, message: str) -> str:
            raise GitError("git hash-object failed (128): No space left on device")

        world.git.commit_file = no_space  # type: ignore[method-assign]

        outcome = await _anchor(world)

        assert (outcome.kind, outcome.check, outcome.entry) == ("refused", "pending", None)
        assert "played nothing" in outcome.message
        assert world.runner.requests == []
        assert world.git.refs[LAB_MAIN] == world.base

    async def test_a_ref_in_the_way_of_the_pending_ref(self, tmp_path: Path) -> None:
        world = make_world(tmp_path, _match())
        world.git.refs["refs/lab/pending/1"] = world.base

        outcome = await _anchor(world)

        _assert_refused(world, outcome, "pending", "refs/lab/pending/1")
        assert world.git.refs[LAB_MAIN] == world.base

    async def test_an_attempt_left_unrecorded_is_recorded_first(self, tmp_path: Path) -> None:
        world = make_world(tmp_path, _match(), _match())

        def die(request: RunRequest, stop: asyncio.Event) -> None:
            raise _Killed("the lab died during the SPRT")

        world.runner.on_run = die
        request = AttemptRequest("Search captures first", world.base, world.candidate)
        with pytest.raises(_Killed):
            await run_attempt(world.lab, request, asyncio.Event())
        world.runner.on_run = None

        outcome = await _anchor(world)

        assert outcome.kind == "milestone"
        first, second = _ledger(world).entries
        assert (first.kind, first.id, first.reasons) == ("attempt", 1, ["unrecorded"])
        assert (second.kind, second.id) == ("anchor", 2)
        assert world.git.refs["refs/lab/rejected/1"] == world.candidate
        assert "refs/lab/pending" not in world.git.refs


async def test_only_the_newest_milestone_decides(tmp_path: Path) -> None:
    world = make_world(tmp_path, _match(), _match(-50.0), _match(80.0))
    _with_milestones(world, "m1\n", "m2\n")

    outcome = await _anchor(world)

    entry = _last_anchor(world)
    assert entry.previous == "milestone 2"
    assert (outcome.kind, entry.milestone) == ("milestone", 3)
