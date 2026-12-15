"""Unit tests for ``lab attempt``: its refusals, its verdicts, and what it records."""

from __future__ import annotations

import asyncio
import hashlib
import importlib.machinery
import importlib.util
import json
import os
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

import pytest
from lab.attempt import AttemptRequest, run_attempt
from lab.correctness import CorrectnessResult
from lab.git import GitError, RefUpdate
from lab.ledger import LEDGER_PATH, AttemptEntry, Ledger
from lab.outcome import Outcome
from lab.runs import RunReport, RunRequest

from tests.doubles import (
    BOOK_TEXT,
    CONFIG_SHA256,
    World,
    broken,
    finished,
    make_world,
    make_world_with_engine_files,
    stopped,
)
from tests.entries import attempt as attempt_entry
from tests.fake_repo import FakeRepo
from tests.helpers import LONG_S, ZWNJ
from tests.history import record_attempt

pytestmark = pytest.mark.asyncio

LAB_MAIN = "refs/heads/lab/main"
RECORDED = "refs/lab/recorded"
HYPOTHESIS = "Search captures first"
PYPROJECT = """[project]
name = "lab-engine"
requires-python = ">=3.13"
dependencies = ["numpy==2.5.4"]
"""


async def _attempt(
    world: World, *, base: str | None = None, candidate: str | None = None
) -> Outcome:
    request = AttemptRequest(
        hypothesis=HYPOTHESIS,
        base=world.base if base is None else base,
        candidate=world.candidate if candidate is None else candidate,
    )
    return await run_attempt(world.lab, request, asyncio.Event())


def _lab_refs(git: FakeRepo) -> dict[str, str]:
    return {name: commit for name, commit in git.refs.items() if name.startswith("refs/lab/")}


def _ledger(git: FakeRepo) -> Ledger:
    return Ledger.parse(git.read_file(git.refs[LAB_MAIN], LEDGER_PATH) or "")


def _only_entry(git: FakeRepo) -> AttemptEntry:
    (entry,) = _ledger(git).entries
    assert isinstance(entry, AttemptEntry)
    return entry


def _assert_refused(world: World, outcome: Outcome, check: str, *words: str) -> None:
    assert outcome.kind == "refused"
    assert outcome.check == check
    assert outcome.exit_code == 3
    assert outcome.entry is None
    for word in words:
        assert word in outcome.message
    assert world.git.refs[LAB_MAIN] == world.base
    assert _lab_refs(world.git) == {RECORDED: world.base}
    assert world.runner.requests == []


class TestPreconditions:
    async def test_no_identity(self, tmp_path: Path) -> None:
        world = make_world(tmp_path)
        world.git.identity = False

        _assert_refused(world, await _attempt(world), "identity", "user.name")

    async def test_no_lab_main(self, tmp_path: Path) -> None:
        world = make_world(tmp_path)
        del world.git.refs[LAB_MAIN]
        del world.git.refs[RECORDED]

        outcome = await _attempt(world)

        assert outcome.kind == "refused"
        assert outcome.check == "lab-main"
        assert "start it with `lab init`" in outcome.message
        assert "git branch" not in outcome.message
        assert LAB_MAIN not in world.git.refs

    async def test_a_lab_main_deleted_is_put_back_not_started_over(self, tmp_path: Path) -> None:
        # As after `git branch -D lab/main`: a new lab/main would start an
        # empty ledger, in which every engine tree could be tried again.
        world = make_world(tmp_path, finished("H0"), finished(), finished())
        await _attempt(world)
        last = world.git.refs[LAB_MAIN]
        del world.git.refs[LAB_MAIN]

        outcome = await _attempt(world, base=last)

        assert (outcome.kind, outcome.check) == ("refused", "lab-main")
        assert f"`git branch lab/main {last}`" in outcome.message
        assert "lab init" not in outcome.message
        world.git.refs[LAB_MAIN] = last
        again = world.git.add_commit({"engines/lab-engine/engine.py": "v2\n"}, [last])
        assert (await _attempt(world, base=last, candidate=again)).check == "retry"

    @pytest.mark.parametrize(
        ("files", "listed"),
        [
            pytest.param({"engines.json": "[]\n"}, "engines.json", id="a-registry"),
            pytest.param(
                {"shared/lib.py": "s\n", "lab/lab.toml": "x\n"},
                "lab/lab.toml, shared/lib.py",
                id="a-copy-of-the-suite",
            ),
            pytest.param(
                {"engines/lab-engine-notes/readme.md": "n\n"},
                "engines/lab-engine-notes/readme.md",
                id="a-sibling-of-the-engine",
            ),
            pytest.param({"lab/notes.txt": "x\n"}, "lab/notes.txt", id="beside-the-ledger"),
        ],
    )
    async def test_lab_main_holding_more_than_the_engine_and_its_ledger(
        self, tmp_path: Path, files: dict[str, str], listed: str
    ) -> None:
        # Both refs moved there by hand: the lab's own commits hold only the engine.
        world = make_world(tmp_path)
        world.base = world.git.add_commit(files, [world.base])
        world.git.refs[LAB_MAIN] = world.git.refs[RECORDED] = world.base
        candidate = world.git.add_commit({"engines/lab-engine/engine.py": "v2\n"}, [world.base])

        outcome = await _attempt(world, candidate=candidate)

        _assert_refused(world, outcome, "layout", listed, "refs/lab/recorded")
        assert "git log -g" in outcome.message
        assert f"`git branch <name> {world.base}`" in outcome.message
        assert "lab init" not in outcome.message
        assert world.check.calls == []

    @pytest.mark.parametrize("how", ["a-commit-on-lab-main", "lab-main-forced-to-main"])
    async def test_lab_main_moved_by_hand_onto_more_than_the_engine(
        self, tmp_path: Path, how: str
    ) -> None:
        # Moving it back keeps the ledger: starting over would drop it.
        world = make_world(tmp_path, finished(), finished(), finished("H0"))
        await _attempt(world)
        first = world.git.refs[LAB_MAIN]
        second = world.git.add_commit({"engines/lab-engine/engine.py": "v3\n"}, [first])
        await _attempt(world, base=first, candidate=second)
        last = world.git.refs[LAB_MAIN]
        if how == "a-commit-on-lab-main":
            moved = world.git.add_commit({"notes.md": "n\n"}, [last])
        else:
            moved = world.head
        world.git.refs[LAB_MAIN] = moved

        outcome = await _attempt(world, base=moved)

        assert (outcome.kind, outcome.check) == ("refused", "tip")
        assert f"`git update-ref refs/heads/lab/main {last} {moved}`" in outcome.message
        assert f"`git branch <name> {moved}`" in outcome.message
        assert "lab init" not in outcome.message
        world.git.refs[LAB_MAIN] = last
        again = world.git.add_commit({"engines/lab-engine/engine.py": "v3\n"}, [last])
        assert (await _attempt(world, base=last, candidate=again)).check == "retry"

    async def test_an_engine_change_committed_straight_onto_lab_main(self, tmp_path: Path) -> None:
        # As from a worktree that checked lab/main out without --detach.
        world = make_world(tmp_path)
        tuned = world.git.add_commit({"engines/lab-engine/engine.py": "hand-tuned\n"}, [world.base])
        world.git.refs[LAB_MAIN] = tuned
        candidate = world.git.add_commit({"engines/lab-engine/engine.py": "v2\n"}, [tuned])

        outcome = await _attempt(world, base=tuned, candidate=candidate)

        assert (outcome.kind, outcome.check) == ("refused", "tip")
        assert tuned[:12] in outcome.message
        assert "`lab attempt`" in outcome.message
        assert world.git.refs[LAB_MAIN] == tuned
        assert world.check.calls == []
        assert world.runner.requests == []

    async def test_lab_main_moved_back_to_an_older_record(self, tmp_path: Path) -> None:
        # The record of attempt 2 would stop counting, and its engine could be tried again.
        world = make_world(tmp_path, finished("H0"), finished("H0"))
        await _attempt(world)
        first = world.git.refs[LAB_MAIN]
        second = world.git.add_commit({"engines/lab-engine/engine.py": "v3\n"}, [first])
        await _attempt(world, base=first, candidate=second)
        last = world.git.refs[LAB_MAIN]
        world.git.refs[LAB_MAIN] = first
        again = world.git.add_commit({"engines/lab-engine/engine.py": "v3\n"}, [first])

        outcome = await _attempt(world, base=first, candidate=again)

        assert (outcome.kind, outcome.check) == ("refused", "tip")
        assert f"the lab's last record is {last[:12]}" in outcome.message
        assert world.git.refs[LAB_MAIN] == first
        assert len(world.runner.requests) == 2

    async def test_without_the_ref_to_the_labs_last_record(self, tmp_path: Path) -> None:
        # `lab init` refuses while lab/main exists, so the advice is to find the record.
        world = make_world(tmp_path)
        del world.git.refs[RECORDED]

        outcome = await _attempt(world)

        assert (outcome.kind, outcome.check) == ("refused", "tip")
        assert "refs/lab/recorded" in outcome.message
        assert "git log -g" in outcome.message
        # lab/main's last lab move isn't the last record if a command then
        # finished one that lab/main had been moved onto by hand.
        assert (
            "it's the newest commit the lab moved it to, whose move's message starts with "
            '"lab", unless a command then finished a record lab/main had been moved onto by '
            "hand, which is then the last"
        ) in outcome.message
        assert "`git update-ref refs/lab/recorded <record>`" in outcome.message
        assert "Start lab/main with `lab init`" not in outcome.message
        assert "update-ref refs/heads/lab/main" not in outcome.message
        assert world.runner.requests == []

    async def test_the_ref_to_the_labs_last_record_moved_back_alone(self, tmp_path: Path) -> None:
        # Moving lab/main back to it would drop accepted attempt 1 from the
        # ledger, and the played attempt 2 with it.
        world = make_world(tmp_path, finished(), finished(), finished("H1"))
        await _attempt(world)
        first = world.git.refs[LAB_MAIN]
        second = world.git.add_commit({"engines/lab-engine/engine.py": "v3\n"}, [first])
        world.runner.on_run = _die(_Killed)
        with pytest.raises(_Killed):
            await _attempt(world, base=first, candidate=second)
        world.runner.on_run = None
        world.git.refs[RECORDED] = world.base

        outcome = await _attempt(world, base=first, candidate=second)

        assert (outcome.kind, outcome.check) == ("refused", "tip")
        assert f"`git update-ref refs/lab/recorded {first} {world.base}`" in outcome.message
        assert "update-ref refs/heads/lab/main" not in outcome.message
        assert "refs/lab/pending" in world.git.refs
        world.git.refs[RECORDED] = first

        outcome = await _attempt(world, base=first, candidate=second)

        assert outcome.message.startswith("first, attempt 2, which had stopped before it")
        assert [e.id for e in _ledger(world.git).entries] == [1, 2]

    @pytest.mark.parametrize("failing", ["diff", "ledger"])
    async def test_a_git_error_while_telling_how_lab_main_moved(
        self, tmp_path: Path, failing: str
    ) -> None:
        # Taken for lab/main moved by hand, the advice to move it back would
        # drop both records: without an answer, the lab gives no command.
        world = make_world(tmp_path, finished(), finished(), finished(), finished())
        await _attempt(world)
        first = world.git.refs[LAB_MAIN]
        second = world.git.add_commit({"engines/lab-engine/engine.py": "v3\n"}, [first])
        await _attempt(world, base=first, candidate=second)
        last = world.git.refs[LAB_MAIN]
        world.git.refs[RECORDED] = world.base
        real_read_file = world.git.read_file

        def diff_fails(old: str, new: str) -> list[str]:
            raise GitError("git diff failed: timed out")

        def ledger_fails(commit: str, path: str) -> str | None:
            # The ledger the last record added its line to, on its candidate.
            if commit == second:
                raise GitError("git ls-tree failed: timed out")
            return real_read_file(commit, path)

        if failing == "diff":
            world.git.changed_paths = diff_fails  # type: ignore[method-assign]
        else:
            world.git.read_file = ledger_fails  # type: ignore[method-assign]

        outcome = await _attempt(world, base=last)

        assert (outcome.kind, outcome.check) == ("refused", "tip")
        assert "timed out" in outcome.message
        assert "run the command again" in outcome.message
        assert "update-ref" not in outcome.message
        assert world.git.refs[LAB_MAIN] == last

    async def test_a_symbolic_lab_main_to_nothing(self, tmp_path: Path) -> None:
        # git reads it as missing, but `git branch lab/main` would make the
        # branch it points at, and leave lab/main symbolic.
        world = make_world(tmp_path)
        del world.git.refs[LAB_MAIN]
        world.git.symbolic.add(LAB_MAIN)

        outcome = await _attempt(world)

        assert (outcome.kind, outcome.check) == ("refused", "lab-main")
        assert "git symbolic-ref --delete refs/heads/lab/main" in outcome.message
        assert "doesn't exist" not in outcome.message

    async def test_both_refs_moved_onto_an_engine_change_made_by_hand(self, tmp_path: Path) -> None:
        # Moving lab/main alone back would only be refused for not being at refs/lab/recorded.
        world = make_world(tmp_path, finished(), finished())
        tuned = world.git.add_commit({"engines/lab-engine/engine.py": "hand-tuned\n"}, [world.base])
        world.git.refs[LAB_MAIN] = world.git.refs[RECORDED] = tuned
        candidate = world.git.add_commit({"engines/lab-engine/engine.py": "v2\n"}, [tuned])

        outcome = await _attempt(world, base=tuned, candidate=candidate)

        assert (outcome.kind, outcome.check) == ("refused", "tip")
        assert "lab/main and refs/lab/recorded" in outcome.message
        assert "git log -g" in outcome.message
        assert f"`git branch <name> {tuned}`" in outcome.message
        world.git.refs[LAB_MAIN] = world.git.refs[RECORDED] = world.base
        assert (await _attempt(world)).kind == "accepted"

    async def test_lab_main_moved_onto_a_record_forged_off_the_labs_last_one(
        self, tmp_path: Path
    ) -> None:
        # Shaped as an accepted attempt on the last record, but its candidate
        # is two commits on it, not one: moving the ref forward would accept
        # the forgery.
        world = make_world(tmp_path)
        by_hand = world.git.add_commit({"engines/lab-engine/engine.py": "by hand\n"}, [world.base])
        elsewhere = world.git.add_commit({"engines/lab-engine/engine.py": "forged\n"}, [by_hand])
        entry = attempt_entry(
            1,
            base=world.base,
            candidate=elsewhere,
            engine_tree=world.git.tree(elsewhere, "engines/lab-engine"),
        )
        forged = world.git.add_commit({LEDGER_PATH: Ledger.parse("").append(entry)}, [elsewhere])
        world.git.refs[LAB_MAIN] = forged

        outcome = await _attempt(world, base=forged)

        assert (outcome.kind, outcome.check) == ("refused", "tip")
        assert f"`git update-ref refs/heads/lab/main {world.base} {forged}`" in outcome.message
        assert "update-ref refs/lab/recorded" not in outcome.message

    async def test_a_symbolic_ref_to_the_labs_last_record(self, tmp_path: Path) -> None:
        # Pointed at lab/main, git reads it through to lab/main's tip, wherever that goes.
        world = make_world(tmp_path)
        world.git.symbolic.add(RECORDED)

        outcome = await _attempt(world)

        assert (outcome.kind, outcome.check) == ("refused", "tip")
        assert "refs/lab/recorded is a symbolic ref" in outcome.message
        assert "git update-ref --no-deref refs/lab/recorded" in outcome.message
        assert world.runner.requests == []

    async def test_a_symbolic_lab_main(self, tmp_path: Path) -> None:
        # git reads it through to the branch it points at, which advice to
        # move lab/main would move instead.
        world = make_world(tmp_path)
        world.git.symbolic.add(LAB_MAIN)

        outcome = await _attempt(world)

        assert (outcome.kind, outcome.check) == ("refused", "lab-main")
        assert "lab/main is a symbolic ref" in outcome.message
        assert "git symbolic-ref --delete refs/heads/lab/main" in outcome.message
        assert world.runner.requests == []

    async def test_a_held_ref_lock_is_refused_before_anything_runs(self, tmp_path: Path) -> None:
        # A delete needs packed-refs.lock, which a git killed while holding it leaves behind.
        world = make_world(tmp_path, finished("H0"))
        world.git.locked.add("packed-refs")

        outcome = await _attempt(world)

        _assert_refused(world, outcome, "ref-lock", "packed-refs.lock")
        assert world.check.calls == []

    async def test_a_ledger_line_dropped_by_a_stale_checkout(self, tmp_path: Path) -> None:
        # A worktree left on lab/main commits the ledger it checked out, from
        # before attempt 1, on top of attempt 1's record, so the next attempt
        # would be numbered 1 again and attempt 1's engine could be retried.
        world = make_world(tmp_path, finished(), finished())
        assert (await _attempt(world)).kind == "accepted"
        stale = world.git.add_commit({LEDGER_PATH: ""}, [world.git.refs[LAB_MAIN]])
        world.git.refs[LAB_MAIN] = stale
        candidate = world.git.add_commit({"engines/lab-engine/engine.py": "v3\n"}, [stale])

        outcome = await _attempt(world, base=stale, candidate=candidate)

        assert (outcome.kind, outcome.check) == ("refused", "tip")
        assert world.git.refs[LAB_MAIN] == stale
        assert len(world.runner.requests) == 2

    async def test_a_ledger_rewritten_below_its_last_line(self, tmp_path: Path) -> None:
        world = make_world(tmp_path)
        record_attempt(world.git, attempt_entry(), engine="v2\n")
        first_record = world.git.refs[LAB_MAIN]
        second = record_attempt(world.git, attempt_entry(verdict="rejected", reasons=["h0"]))
        recorded = world.git.read_file(world.git.refs[LAB_MAIN], LEDGER_PATH)
        assert recorded is not None
        # Beside attempt 2's record, on the same parent: attempt 1's line edited.
        edited = recorded.replace("Order captures by MVV-LVA", "Something else", 1)
        assert edited != recorded
        forged = world.git.add_commit({LEDGER_PATH: edited}, [second.base])
        assert second.base == first_record
        world.git.refs[LAB_MAIN] = world.git.refs[RECORDED] = forged
        candidate = world.git.add_commit({"engines/lab-engine/engine.py": "v4\n"}, [forged])

        outcome = await _attempt(world, base=forged, candidate=candidate)

        assert (outcome.kind, outcome.check) == ("refused", "tip")
        assert "one line added" in outcome.message

    async def test_an_empty_commit_put_on_the_labs_record(self, tmp_path: Path) -> None:
        # Its tree is the record's, but it isn't the commit the lab made.
        world = make_world(tmp_path, finished("H0"))
        record_attempt(world.git, attempt_entry(verdict="rejected", reasons=["h0"]))
        recorded = world.git.refs[LAB_MAIN]
        empty = world.git.add_commit({}, [recorded], "an empty commit on lab/main")
        world.git.refs[LAB_MAIN] = world.git.refs[RECORDED] = empty
        candidate = world.git.add_commit({"engines/lab-engine/engine.py": "v4\n"}, [empty])

        outcome = await _attempt(world, base=empty, candidate=candidate)

        assert (outcome.kind, outcome.check) == ("refused", "tip")
        assert f"its parents are {recorded[:12]}" in outcome.message
        assert world.runner.requests == []

    async def test_an_engine_change_amended_into_the_labs_record(self, tmp_path: Path) -> None:
        # As `git commit --amend` in a worktree left on lab/main would make it.
        world = make_world(tmp_path, finished("H0"))
        record_attempt(world.git, attempt_entry(verdict="rejected", reasons=["h0"]))
        ledger = world.git.read_file(world.git.refs[LAB_MAIN], LEDGER_PATH)
        assert ledger is not None
        amended = world.git.add_commit(
            {LEDGER_PATH: ledger, "engines/lab-engine/engine.py": "amended\n"}, [world.base]
        )
        world.git.refs[LAB_MAIN] = world.git.refs[RECORDED] = amended
        candidate = world.git.add_commit({"engines/lab-engine/engine.py": "v4\n"}, [amended])

        outcome = await _attempt(world, base=amended, candidate=candidate)

        assert (outcome.kind, outcome.check) == ("refused", "tip")
        assert "besides the ledger, it changes engines/lab-engine/engine.py" in outcome.message
        assert world.runner.requests == []

    async def test_a_merge_on_the_commit_the_last_entry_names(self, tmp_path: Path) -> None:
        world = make_world(tmp_path, finished("H0"))
        entry = record_attempt(world.git, attempt_entry(verdict="rejected", reasons=["h0"]))
        ledger = world.git.read_file(world.git.refs[LAB_MAIN], LEDGER_PATH)
        assert ledger is not None
        side = world.git.add_commit({"engines/lab-engine/side.py": "s\n"}, [world.base])
        merge = world.git.add_commit({LEDGER_PATH: ledger}, [entry.base, side])
        world.git.refs[LAB_MAIN] = world.git.refs[RECORDED] = merge
        candidate = world.git.add_commit({"engines/lab-engine/engine.py": "v4\n"}, [merge])

        outcome = await _attempt(world, base=merge, candidate=candidate)

        assert (outcome.kind, outcome.check) == ("refused", "tip")
        assert world.runner.requests == []

    async def test_two_ledger_lines_in_one_commit(self, tmp_path: Path) -> None:
        world = make_world(tmp_path)
        ledger = Ledger.parse("")
        two = ledger.append(attempt_entry(1, verdict="rejected", reasons=["h0"]))
        two = Ledger.parse(two).append(
            attempt_entry(2, base=world.base, verdict="rejected", reasons=["h0"])
        )
        tip = world.git.add_commit({LEDGER_PATH: two}, [world.base])
        world.git.refs[LAB_MAIN] = world.git.refs[RECORDED] = tip
        candidate = world.git.add_commit({"engines/lab-engine/engine.py": "v4\n"}, [tip])

        outcome = await _attempt(world, base=tip, candidate=candidate)

        assert (outcome.kind, outcome.check) == ("refused", "tip")

    async def test_lab_main_checked_out(self, tmp_path: Path) -> None:
        world = make_world(tmp_path)
        world.git.checked_out.add(LAB_MAIN)

        _assert_refused(world, await _attempt(world), "checked-out", "lab/main")

    @pytest.mark.parametrize("which", ["base", "candidate"])
    async def test_an_unknown_commit(self, tmp_path: Path, which: str) -> None:
        world = make_world(tmp_path)

        outcome = await _attempt(world, **{which: "no-such-commit"})

        _assert_refused(world, outcome, "unknown-commit", f"--{which}", "no-such-commit")

    async def test_the_base_must_be_lab_mains_tip(self, tmp_path: Path) -> None:
        world = make_world(tmp_path)
        record_attempt(world.git, attempt_entry(verdict="rejected", reasons=["h0"]))
        newer = world.git.refs[LAB_MAIN]

        outcome = await _attempt(world)

        assert outcome.kind == "refused"
        assert outcome.check == "base"
        assert newer[:12] in outcome.message
        assert world.git.refs[LAB_MAIN] == newer
        assert world.runner.requests == []

    async def test_the_base_may_be_named_by_the_branch(self, tmp_path: Path) -> None:
        world = make_world(tmp_path, finished(), finished())

        assert (await _attempt(world, base="lab/main")).kind == "accepted"

    async def test_the_candidate_must_be_one_commit_on_the_base(self, tmp_path: Path) -> None:
        world = make_world(tmp_path)
        grandchild = world.git.add_commit({"engines/lab-engine/x.py": "x\n"}, [world.candidate])

        _assert_refused(
            world, await _attempt(world, candidate=grandchild), "one-commit", "one commit"
        )

    async def test_the_candidate_must_not_be_a_merge(self, tmp_path: Path) -> None:
        world = make_world(tmp_path)
        other = world.git.add_commit({"engines/lab-engine/y.py": "y\n"}, [world.base])
        merge = world.git.add_commit({}, [world.base, other])

        _assert_refused(world, await _attempt(world, candidate=merge), "one-commit")

    async def test_a_corrupt_ledger(self, tmp_path: Path) -> None:
        world = make_world(tmp_path)
        broken_tip = world.git.add_commit({LEDGER_PATH: "{not json\n"}, [world.base])
        world.git.refs[LAB_MAIN] = world.git.refs[RECORDED] = broken_tip
        candidate = world.git.add_commit({"engines/lab-engine/engine.py": "v2\n"}, [broken_tip])

        outcome = await _attempt(world, base=broken_tip, candidate=candidate)

        assert (outcome.kind, outcome.check) == ("refused", "ledger")
        assert "line 1" in outcome.message
        assert world.runner.requests == []

    async def test_a_leftover_rejected_ref(self, tmp_path: Path) -> None:
        # The lab writes refs/lab/rejected/<id> only as that attempt starts, so
        # one the ledger has no attempt for most likely means lab/main and
        # refs/lab/recorded were both moved back past the attempt's record.
        world = make_world(tmp_path)
        world.git.refs["refs/lab/rejected/1"] = world.base

        outcome = await _attempt(world)

        assert (outcome.kind, outcome.check) == ("refused", "rejected-ref")
        assert "refs/lab/rejected/1" in outcome.message
        writes = "The lab writes refs/lab/rejected/<id> only as attempt <id> starts"
        assert writes in outcome.message
        assert "both moved back" in outcome.message
        assert "forward to the lab's last record, not to that attempt's own" in outcome.message
        assert "git log -g" in outcome.message
        assert world.runner.requests == []

    async def test_a_rejected_ref_left_behind_later_records(self, tmp_path: Path) -> None:
        # Attempt 1 rejected, attempt 2 accepted, then both refs moved back to
        # lab init's commit: moving them forward only to attempt 1's record
        # would drop attempt 2, and let its engine code be accepted again.
        world = make_world(tmp_path, finished("H0"), finished(), finished())
        await _attempt(world)
        first = world.git.refs[LAB_MAIN]
        second = world.git.add_commit({"engines/lab-engine/engine.py": "v3\n"}, [first])
        assert (await _attempt(world, base=first, candidate=second)).kind == "accepted"
        last = world.git.refs[LAB_MAIN]
        world.git.refs[LAB_MAIN] = world.git.refs[RECORDED] = world.base
        again = world.git.add_commit({"engines/lab-engine/engine.py": "v4\n"}, [world.base])

        outcome = await _attempt(world, candidate=again)

        assert (outcome.kind, outcome.check) == ("refused", "rejected-ref")
        assert "the lab's last record, not to that attempt's own" in outcome.message
        world.git.refs[LAB_MAIN] = world.git.refs[RECORDED] = last
        assert [e.id for e in _ledger(world.git).entries] == [1, 2]
        retried = world.git.add_commit({"engines/lab-engine/engine.py": "v2\n"}, [last])
        assert (await _attempt(world, base=last, candidate=retried)).check == "retry"

    async def test_a_rejected_ref_past_the_next_attempt(self, tmp_path: Path) -> None:
        # Moved back past an anchor run and then an attempt, the next id is
        # the anchor run's, but the attempt's ref is still there.
        world = make_world(tmp_path)
        world.git.refs["refs/lab/rejected/3"] = world.candidate

        outcome = await _attempt(world)

        assert (outcome.kind, outcome.check) == ("refused", "rejected-ref")
        assert "refs/lab/rejected/3" in outcome.message
        assert "next entry is 1" in outcome.message
        assert world.runner.requests == []

    @pytest.mark.parametrize("kind", ["checkout", "directory", "dangling-symlink"])
    @pytest.mark.parametrize("which", ["base", "candidate"])
    async def test_plays_past_what_an_older_runner_left_at_a_commits_path(
        self, tmp_path: Path, which: str, kind: str
    ) -> None:
        # Older runners built at .worktrees/<commit>, for each commit the attempt
        # hands the runner. The runner now checks each commit out in a new
        # directory of its own under .worktrees/, and touches nothing else
        # there, so nothing at that path is in its way, or the lab's concern.
        world = make_world(tmp_path, finished("H1"), finished("H1"))
        commit = world.base if which == "base" else world.candidate
        there = world.repo / ".worktrees" / commit
        there.parent.mkdir()
        if kind == "checkout":
            there.mkdir()
            (there / ".git").write_text("gitdir: elsewhere\n")
            (there / "work.py").write_text("uncommitted\n")
        elif kind == "directory":
            there.mkdir()
        else:
            there.symlink_to(tmp_path / "nowhere")

        outcome = await _attempt(world)

        assert outcome.kind == "accepted"
        assert len(world.runner.requests) == 2
        assert there.exists(follow_symlinks=False)

    async def test_a_worktrees_folder_that_is_not_a_directory(self, tmp_path: Path) -> None:
        # The runner can't make its directories in it, and fails the run.
        world = make_world(tmp_path)
        (world.repo / ".worktrees").write_text("x\n")

        outcome = await _attempt(world)

        _assert_refused(world, outcome, "worktree", ".worktrees", "isn't a directory")
        assert world.check.calls == []

    @pytest.mark.parametrize(
        "to", ["a-directory", "a-directory-in-the-repository", "nothing", "a-file"]
    )
    async def test_a_worktrees_folder_that_is_a_symlink(self, tmp_path: Path, to: str) -> None:
        # Any symlink: through one to a directory, the runner's worktrees can be
        # outside the repository, where uv doesn't find the repository's
        # uv.toml, so the versions would be built on another Python. To
        # nothing, as to a disk that isn't mounted, or to a file, the runner
        # fails the run.
        world = make_world(tmp_path, finished(), finished())
        target = world.repo / "wt" if to == "a-directory-in-the-repository" else tmp_path / "x"
        if to.startswith("a-directory"):
            target.mkdir()
        elif to == "a-file":
            target.write_text("x\n")
        (world.repo / ".worktrees").symlink_to(target)

        outcome = await _attempt(world)

        _assert_refused(world, outcome, "worktree", f"a symlink, to {target}", "`uv.toml`")
        assert "can be outside the repository" in outcome.message
        assert world.check.calls == []

    @pytest.mark.parametrize("mode", [0o555, 0o600], ids=["read-only", "unsearchable"])
    async def test_a_worktrees_folder_the_runner_cannot_write_in(
        self, tmp_path: Path, mode: int
    ) -> None:
        # As an empty mount point while its disk isn't mounted: the runner can
        # make no directory in it, and fails the run. Making one takes the
        # right to search the folder, as well as to write in it.
        if os.geteuid() == 0:
            pytest.skip("root can write in any directory")
        world = make_world(tmp_path)
        folder = world.repo / ".worktrees"
        folder.mkdir()
        folder.chmod(mode)
        try:
            outcome = await _attempt(world)
        finally:
            folder.chmod(0o755)

        _assert_refused(world, outcome, "worktree", ".worktrees", "can't write in")
        assert world.check.calls == []

    async def test_no_worktrees_folder_where_the_runner_cannot_make_one(
        self, tmp_path: Path
    ) -> None:
        # The runner makes .worktrees in the repository's root, and fails the
        # run if it can't.
        if os.geteuid() == 0:
            pytest.skip("root can write in any directory")
        world = make_world(tmp_path)
        world.repo.chmod(0o555)
        try:
            outcome = await _attempt(world)
        finally:
            world.repo.chmod(0o755)

        _assert_refused(world, outcome, "worktree", "isn't there", "can't write in")
        assert world.check.calls == []

    @pytest.mark.parametrize("config", ["uv.toml", "pyproject.toml"])
    async def test_uv_settings_in_the_worktrees_folder(self, tmp_path: Path, config: str) -> None:
        # uv takes its settings from the nearest folder up that has any: for
        # the runner's worktrees, .worktrees comes before the repository's
        # uv.toml, so the versions would be built on another Python.
        world = make_world(tmp_path)
        folder = world.repo / ".worktrees"
        folder.mkdir()
        setting = 'python-preference = "managed"\n'
        (folder / config).write_text(setting if config == "uv.toml" else f"[tool.uv]\n{setting}")

        outcome = await _attempt(world)

        _assert_refused(world, outcome, "worktree", f"holds {config}", "`uv.toml`")
        assert world.check.calls == []

    @pytest.mark.parametrize(
        "text",
        ['[project]\nname = "notes"\n', "[tool.ruff]\nline-length = 100\n", "[project\n"],
        ids=["no-tool-table", "another-tools-table", "unparsable"],
    )
    async def test_a_pyproject_uv_passes_over_in_the_worktrees_folder(
        self, tmp_path: Path, text: str
    ) -> None:
        # uv looks further up past one without a [tool.uv] table, or that it can't parse.
        world = make_world(tmp_path, finished(), finished())
        folder = world.repo / ".worktrees"
        folder.mkdir()
        (folder / "pyproject.toml").write_text(text)

        assert (await _attempt(world)).kind == "accepted"

    async def test_a_pyproject_link_to_nothing_in_the_worktrees_folder(
        self, tmp_path: Path
    ) -> None:
        # uv looks past it, as it does a folder with no pyproject.toml.
        world = make_world(tmp_path, finished(), finished())
        folder = world.repo / ".worktrees"
        folder.mkdir()
        (folder / "pyproject.toml").symlink_to(tmp_path / "nowhere.toml")

        assert (await _attempt(world)).kind == "accepted"

    @pytest.mark.parametrize("kind", ["not-utf-8", "a-directory", "unreadable"])
    async def test_a_pyproject_uv_cannot_read_in_the_worktrees_folder(
        self, tmp_path: Path, kind: str
    ) -> None:
        # uv stops on one it can't read, so every build in the runner's
        # worktrees would fail.
        if kind == "unreadable" and os.geteuid() == 0:
            pytest.skip("root can read any file")
        world = make_world(tmp_path)
        folder = world.repo / ".worktrees"
        folder.mkdir()
        pyproject = folder / "pyproject.toml"
        if kind == "a-directory":
            pyproject.mkdir()
        else:
            pyproject.write_bytes(b'[project]\nname = "\xff"\n' if kind == "not-utf-8" else b"")
        if kind == "unreadable":
            pyproject.chmod(0o000)
        try:
            outcome = await _attempt(world)
        finally:
            if kind == "unreadable":
                pyproject.chmod(0o644)

        _assert_refused(world, outcome, "worktree", "holds pyproject.toml, which uv can't read")
        assert world.check.calls == []

    async def test_a_worktrees_folder_the_lab_cannot_look_at(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # As a symlink removed while the lab reads it: the lab can't vouch for it.
        world = make_world(tmp_path)
        (world.repo / ".worktrees").symlink_to(tmp_path / "unmounted" / "worktrees")

        def gone(self: Path) -> Path:
            raise FileNotFoundError(2, "No such file or directory", str(self))

        monkeypatch.setattr(Path, "readlink", gone)

        outcome = await _attempt(world)

        _assert_refused(world, outcome, "worktree", "couldn't check .worktrees", "No such file")

    async def test_a_lock_left_on_the_pending_ref(self, tmp_path: Path) -> None:
        # There's no ref to move aside: git names the lock file a killed git left.
        world = make_world(tmp_path)
        world.git.locked.add("refs/lab/pending")

        outcome = await _attempt(world)

        _assert_refused(world, outcome, "pending", "refs/lab/pending.lock")
        assert "remove the lock file git names" in outcome.message

    async def test_a_dangling_symbolic_pending_ref(self, tmp_path: Path) -> None:
        # git ignores a symbolic ref to nothing when it reads it.
        world = make_world(tmp_path)
        world.git.symbolic.add("refs/lab/pending")

        outcome = await _attempt(world)

        _assert_refused(world, outcome, "pending", "git symbolic-ref --delete refs/lab/pending")

    async def test_no_runner(self, tmp_path: Path) -> None:
        world = make_world(tmp_path)
        (world.repo / "sprt-runner" / ".venv" / "bin" / "python").unlink()

        _assert_refused(world, await _attempt(world), "runner", "make setup")


class TestScope:
    @pytest.mark.parametrize(
        "path",
        [
            "sprt-runner/runner.py",
            "shared/lib.py",
            "engines.json",
            "lab/ledger.jsonl",
            "engines/lab-engine-notes/readme.md",
        ],
    )
    async def test_a_change_outside_the_engine(self, tmp_path: Path, path: str) -> None:
        world = make_world(tmp_path)
        candidate = world.git.add_commit(
            {"engines/lab-engine/engine.py": "v2\n", path: "changed\n"}, [world.base]
        )

        outcome = await _attempt(world, candidate=candidate)

        _assert_refused(world, outcome, "scope", path)
        assert world.check.calls == []

    async def test_no_change_at_all(self, tmp_path: Path) -> None:
        world = make_world(tmp_path)
        empty = world.git.add_commit({}, [world.base])

        _assert_refused(world, await _attempt(world, candidate=empty), "scope", "changes nothing")

    @pytest.mark.parametrize(
        ("files", "named"),
        [
            pytest.param(
                {"uv.toml": 'python-preference = "only-managed"\n'},
                "engines/lab-engine/uv.toml",
                id="uv.toml",
            ),
            pytest.param(
                {".python-version": "3.12\n"}, "engines/lab-engine/.python-version", id="pin"
            ),
            pytest.param(
                {"pyproject.toml": PYPROJECT + '\n[tool.uv.sources]\ntorch = { index = "cpu" }\n'},
                "[tool.uv] in engines/lab-engine/pyproject.toml",
                id="tool-uv",
            ),
            pytest.param(
                # Even an empty table stops uv's search for settings there.
                {"pyproject.toml": PYPROJECT + "\n[tool.uv]\n"},
                "[tool.uv] in engines/lab-engine/pyproject.toml",
                id="empty-tool-uv",
            ),
            pytest.param(
                {".python-versions": "3.12\n"}, "engines/lab-engine/.python-versions", id="pins"
            ),
            pytest.param(
                # On macOS, where letter case doesn't matter, uv opens it as uv.toml.
                {"Uv.toml": ""},
                "engines/lab-engine/Uv.toml",
                id="uv.toml-in-another-case",
            ),
            pytest.param(
                # A long s, which folds to an s, as case-insensitive APFS folds it.
                {".python-ver\u017fion": "3.12\n"},
                "engines/lab-engine/.python-ver\u017fion",
                id="pin-with-a-long-s",
            ),
            pytest.param(
                # HFS+ skips the zero width non-joiner, so it opens this as uv.toml.
                {"uv\u200c.toml": ""},
                # Shown as a shell can give it to git, as printed it would read as uv.toml.
                "\"$(printf 'engines/lab-engine/uv\\342\\200\\214.toml')\"",
                id="uv.toml-with-a-character-hfs-plus-skips",
            ),
            pytest.param(
                {"pyproject.toml": None, "pyproject\u200c.toml": PYPROJECT + "\n[tool.uv]\n"},
                "\"$(printf 'engines/lab-engine/pyproject\\342\\200\\214.toml')\" "
                "(which uv opens as pyproject.toml",
                id="pyproject.toml-with-a-character-hfs-plus-skips",
            ),
            pytest.param(
                {".git\u200cattributes": "*.toml filter=lfs\n"},
                "\"$(printf 'engines/lab-engine/.git\\342\\200\\214attributes')\" "
                "(which sets filter",
                id="gitattributes-with-a-character-hfs-plus-skips",
            ),
            pytest.param(
                {"pyproject.toml": None, "PyProject.toml": PYPROJECT + "\n[tool.uv]\n"},
                "engines/lab-engine/PyProject.toml (which uv opens as pyproject.toml",
                id="pyproject.toml-in-another-case",
            ),
        ],
    )
    async def test_uv_settings_of_the_engines_own(
        self, tmp_path: Path, files: dict[str, str | None], named: str
    ) -> None:
        # uv reads the settings nearest the engine, so these would replace the
        # checkout's uv.toml, and with it the Python the candidate runs on.
        world = make_world_with_engine_files(tmp_path, {"pyproject.toml": PYPROJECT})
        candidate = world.git.add_commit(
            {"engines/lab-engine/engine.py": "v2\n"}
            | {f"engines/lab-engine/{name}": text for name, text in files.items()},
            [world.base],
        )

        outcome = await _attempt(world, candidate=candidate)

        _assert_refused(world, outcome, "scope", named, "uv.toml")
        assert world.check.calls == []

    async def test_a_change_to_the_python_the_engine_requires(self, tmp_path: Path) -> None:
        world = make_world_with_engine_files(tmp_path, {"pyproject.toml": PYPROJECT})
        older = PYPROJECT.replace('">=3.13"', '"==3.12.*"')
        candidate = world.git.add_commit(
            {"engines/lab-engine/engine.py": "v2\n", "engines/lab-engine/pyproject.toml": older},
            [world.base],
        )

        outcome = await _attempt(world, candidate=candidate)

        _assert_refused(world, outcome, "scope", "requires-python", ">=3.13", "==3.12.*")

    async def test_dropping_the_python_the_engine_requires(self, tmp_path: Path) -> None:
        world = make_world_with_engine_files(tmp_path, {"pyproject.toml": PYPROJECT})
        dropped = PYPROJECT.replace('requires-python = ">=3.13"\n', "")
        assert dropped != PYPROJECT
        candidate = world.git.add_commit(
            {"engines/lab-engine/engine.py": "v2\n", "engines/lab-engine/pyproject.toml": dropped},
            [world.base],
        )

        outcome = await _attempt(world, candidate=candidate)

        _assert_refused(world, outcome, "scope", "requires-python", "from >=3.13 to nothing")

    @pytest.mark.parametrize(
        ("files", "says"),
        [
            pytest.param({"pyproject.toml": "[project\n"}, "isn't valid TOML", id="a-typo"),
            pytest.param(
                {"pyproject.toml": None, "pyproject.toml/x": "x\n"}, "isn't a file", id="a-folder"
            ),
        ],
    )
    async def test_a_project_file_that_cannot_be_read(
        self, tmp_path: Path, files: dict[str, str | None], says: str
    ) -> None:
        # Not a false requires-python change: the lab can't tell what it says.
        world = make_world_with_engine_files(tmp_path, {"pyproject.toml": PYPROJECT})
        candidate = world.git.add_commit(
            {"engines/lab-engine/engine.py": "v2\n"}
            | {f"engines/lab-engine/{name}": text for name, text in files.items()},
            [world.base],
        )

        outcome = await _attempt(world, candidate=candidate)

        _assert_refused(world, outcome, "scope", says, "pyproject.toml")
        assert "requires-python" not in outcome.message
        assert world.check.calls == []

    async def test_a_symlinked_project_file(self, tmp_path: Path) -> None:
        # uv reads the file it points at, which the lab doesn't.
        world = make_world_with_engine_files(tmp_path, {"pyproject.toml": PYPROJECT})
        candidate = world.git.add_commit(
            {"engines/lab-engine/engine.py": "v2\n", "engines/lab-engine/pyproject.toml": "../x"},
            [world.base],
        )
        world.git.modes[(candidate, "engines/lab-engine/pyproject.toml")] = "120000"

        outcome = await _attempt(world, candidate=candidate)

        _assert_refused(world, outcome, "scope", "pyproject.toml (a symlink")

    @pytest.mark.parametrize(
        "rule",
        [
            "pyproject.toml working-tree-encoding=UTF-16",
            "*.toml filter=crafted",
            "* ident",
            "[attr]settings filter=crafted",
        ],
    )
    async def test_attributes_that_change_files_as_they_are_checked_out(
        self, tmp_path: Path, rule: str
    ) -> None:
        # The file uv reads could then differ from the one the lab reads.
        world = make_world_with_engine_files(tmp_path, {"pyproject.toml": PYPROJECT})
        candidate = world.git.add_commit(
            {
                "engines/lab-engine/engine.py": "v2\n",
                "engines/lab-engine/.gitattributes": f"*.bin binary\n{rule}\n",
            },
            [world.base],
        )

        outcome = await _attempt(world, candidate=candidate)

        _assert_refused(world, outcome, "scope", "engines/lab-engine/.gitattributes")

    async def test_attributes_that_leave_files_as_they_are(self, tmp_path: Path) -> None:
        world = make_world_with_engine_files(
            tmp_path, {"pyproject.toml": PYPROJECT}, finished(), finished()
        )
        candidate = world.git.add_commit(
            {
                "engines/lab-engine/engine.py": "v2\n",
                "engines/lab-engine/.gitattributes": "# ident, filter\n*.bin binary -diff\n",
            },
            [world.base],
        )

        assert (await _attempt(world, candidate=candidate)).kind == "accepted"

    async def test_the_engines_dependencies_are_its_own(self, tmp_path: Path) -> None:
        world = make_world_with_engine_files(
            tmp_path, {"pyproject.toml": PYPROJECT}, finished(), finished()
        )
        more = PYPROJECT.replace('"numpy==2.5.4"', '"numpy==2.5.4", "torch==2.9.1"')
        candidate = world.git.add_commit(
            {"engines/lab-engine/engine.py": "v2\n", "engines/lab-engine/pyproject.toml": more},
            [world.base],
        )

        assert (await _attempt(world, candidate=candidate)).kind == "accepted"

    async def test_deleting_the_engine(self, tmp_path: Path) -> None:
        world = make_world(tmp_path)
        gone = world.git.add_commit({"engines/lab-engine/engine.py": None}, [world.base])

        _assert_refused(
            world, await _attempt(world, candidate=gone), "scope", "no engines/lab-engine/"
        )


class TestNoRetries:
    def _world_with_earlier_attempt(self, tmp_path: Path, verdict: str) -> World:
        """Attempt 1 tested engine v2, with ``verdict``; the candidate tries v2 again."""
        world = make_world(tmp_path, finished(), finished())
        reasons = [] if verdict == "accepted" else ["h0"]
        record_attempt(world.git, attempt_entry(verdict=verdict, reasons=reasons), engine="v2\n")
        if verdict == "accepted":
            # lab/main moves on, so going back to v2 changes something.
            record_attempt(world.git, attempt_entry(), engine="v3\n")
        tip = world.git.refs[LAB_MAIN]
        retry = world.git.add_commit({"engines/lab-engine/engine.py": "v2\n"}, [tip])
        world.base, world.candidate = tip, retry
        return world

    @pytest.mark.parametrize("verdict", ["accepted", "rejected", "failed"])
    async def test_the_same_engine_code_is_refused(self, tmp_path: Path, verdict: str) -> None:
        world = self._world_with_earlier_attempt(tmp_path, verdict)
        tip = world.base

        outcome = await _attempt(world)

        assert (outcome.kind, outcome.check) == ("refused", "retry")
        assert "attempt 1" in outcome.message
        assert verdict in outcome.message
        assert world.git.refs[LAB_MAIN] == tip
        assert world.runner.requests == []
        assert world.check.calls == []

    async def test_other_engine_code_is_tested(self, tmp_path: Path) -> None:
        world = self._world_with_earlier_attempt(tmp_path, "rejected")
        other = world.git.add_commit({"engines/lab-engine/engine.py": "v4\n"}, [world.base])

        outcome = await _attempt(world, candidate=other)

        assert outcome.kind == "accepted"
        assert outcome.entry is not None
        assert outcome.entry.id == 2


def _leave(world: World, path: str, content: bytes = b"x", *, inside: str = "") -> None:
    """Leave a file git ignores on the disk, for git to list.

    ``inside`` is the file's path below ``path``, for a folder git names
    without looking inside, such as another repository's.
    """
    target = world.repo / path / inside
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(content)
    world.git.ignored_paths.append(path)


def _cache(flags: int, *, magic: bytes = importlib.util.MAGIC_NUMBER) -> bytes:
    """A .pyc's header: its magic number, then its flags, then 8 bytes about its source."""
    return magic + flags.to_bytes(4, "little") + bytes(8)


# How this Python names what it imports, which differs between systems.
EXTENSION = importlib.machinery.EXTENSION_SUFFIXES[0]
TAG = sys.implementation.cache_tag
CACHE = f"shared/src/shared/__pycache__/uci_client.{TAG}.pyc"

# Root can list and search any folder, so these tests would prove nothing.
not_as_root = pytest.mark.skipif(os.geteuid() == 0, reason="root can read any folder")


def _source(world: World) -> None:
    """The committed module CACHE is a cache of, which Python needs to read one at all."""
    module = world.repo / "shared" / "src" / "shared" / "uci_client.py"
    module.parent.mkdir(parents=True, exist_ok=True)
    module.write_text("x = 1\n")


class TestHarness:
    async def test_a_dirty_harness(self, tmp_path: Path) -> None:
        world = make_world(tmp_path)
        world.git.dirty_paths = ["sprt-runner/src/runner.py", "frontend/app.tsx"]

        outcome = await _attempt(world)

        _assert_refused(world, outcome, "harness", "sprt-runner/src/runner.py")
        assert "frontend" not in outcome.message
        assert world.check.calls == []

    async def test_a_harness_file_whose_changes_git_status_hides(self, tmp_path: Path) -> None:
        # Flagged --skip-worktree or --assume-unchanged, as a local tweak to a
        # tracked file often is, a file's edits don't show in git status.
        world = make_world(tmp_path)
        world.git.unwatched_paths = ["engines.json", "frontend/app.tsx"]

        outcome = await _attempt(world)

        _assert_refused(
            world, outcome, "harness", "engines.json", "--skip-worktree", "--no-assume-unchanged"
        )
        assert "frontend" not in outcome.message
        assert world.check.calls == []

    async def test_a_missing_book(self, tmp_path: Path) -> None:
        world = make_world(tmp_path)
        (world.repo / "books" / "test.epd").unlink()

        _assert_refused(world, await _attempt(world), "book", "books/test.epd")

    @pytest.mark.parametrize("path", ["engines.json", "uv.toml"])
    async def test_the_build_settings_are_part_of_the_harness(
        self, tmp_path: Path, path: str
    ) -> None:
        # lab/main holds neither, so every version is built with the checkout's.
        world = make_world(tmp_path)
        world.git.dirty_paths = [path]

        outcome = await _attempt(world)

        _assert_refused(world, outcome, "harness", path, "lab/, engines.json and uv.toml)")

    async def test_the_labs_own_code_is_part_of_the_harness(self, tmp_path: Path) -> None:
        world = make_world(tmp_path)
        world.git.dirty_paths = ["lab/src/lab/verdict.py"]

        _assert_refused(world, await _attempt(world), "harness", "lab/src/lab/verdict.py")

    # Unlike lab report's comparison of two entries, which leaves them out, the
    # harness's docs and tests must be clean too.
    @pytest.mark.parametrize("path", ["lab/README.md", "shared/tests/test_lib.py"])
    async def test_its_docs_and_tests_are_part_of_the_harness(
        self, tmp_path: Path, path: str
    ) -> None:
        world = make_world(tmp_path)
        world.git.dirty_paths = [path]

        _assert_refused(world, await _attempt(world), "harness", path)

    # Committed spelling a harness path another way, a file a Mac's file
    # system checks out into the harness is part of it.
    @pytest.mark.parametrize(
        "path",
        [
            "Shared/__init__.py",
            f"{LONG_S}hared/__init__.py",
            "Engines.json",
        ],
    )
    async def test_a_harness_path_spelt_another_way(self, tmp_path: Path, path: str) -> None:
        world = make_world(tmp_path)
        world.git.dirty_paths = [path, "frontend/app.tsx"]

        outcome = await _attempt(world)

        _assert_refused(world, outcome, "harness", path)
        assert "frontend" not in outcome.message

    async def test_one_spelt_with_an_invisible_character_is_shown(self, tmp_path: Path) -> None:
        # HFS+ checks it out into shared/, and printed as it is, it would read
        # as shared/__init__.py.
        world = make_world(tmp_path)
        world.git.dirty_paths = [f"sha{ZWNJ}red/__init__.py"]

        outcome = await _attempt(world)

        _assert_refused(
            world, outcome, "harness", "\"$(printf 'sha\\342\\200\\214red/__init__.py')\""
        )
        assert ZWNJ not in outcome.message

    @pytest.mark.parametrize(
        "path",
        [
            "lab/README.md",
            "shared/tests/test_lib.py",
            "sprt-runner/src/sprt_runner/sprt.py",
            "Shared/__init__.py",
            f"{LONG_S}hared/__init__.py",
            "Engines.json",
        ],
    )
    async def test_any_harness_file_git_status_hides(self, tmp_path: Path, path: str) -> None:
        world = make_world(tmp_path)
        world.git.unwatched_paths = [path]

        _assert_refused(world, await _attempt(world), "harness", path, "--skip-worktree")

    # Under a harness directory's src/, the runner's and the lab's import
    # roots: git status leaves out what git ignores there, and Python could
    # run each of these in place of the committed code, or ahead of it.
    @pytest.mark.parametrize(
        "path",
        [
            # Tried before the .py beside it, as an in-place build leaves one.
            f"shared/src/shared/uci_client{EXTENSION}",
            "sprt-runner/src/sprt_runner/runner.so",
            # Bytecode with no source beside it.
            "shared/src/shared/__init__.pyc",
            # A package folder, tried before the module of the same name.
            "lab/src/lab/verdict/__init__.py",
            # Imported when Python starts, from any import root, unless it
            # ships its own.
            "sprt-runner/src/sitecustomize.py",
            # In an ignored folder of its own.
            "shared/src/shared/build/lib.so",
            # Under a src/ a Mac opens for src/, spelt another way on its disk.
            "shared/Src/shared/uci_client.so",
            f"shared/{LONG_S}rc/shared/uci_client.so",
        ],
    )
    async def test_an_ignored_file_python_would_import(self, tmp_path: Path, path: str) -> None:
        world = make_world(tmp_path)
        _leave(world, path)
        # Not named: one Python checks against its source, and one elsewhere.
        _leave(world, CACHE, _cache(0b00))
        world.git.ignored_paths.append("frontend/node_modules/fsevents.node")

        outcome = await _attempt(world)

        _assert_refused(world, outcome, "harness", path, "git ignores")
        assert CACHE not in outcome.message
        assert "frontend" not in outcome.message
        assert world.check.calls == []

    # A folder git names without looking inside: another repository's, a
    # worktree's or a link, which git status doesn't show either.
    @pytest.mark.parametrize(
        ("folder", "inside"),
        [
            # Python takes a package ahead of the module of its name beside it.
            ("shared/src/shared/uci_client/", "__init__.py"),
            ("shared/src/shared/uci_client/", f"__init__{EXTENSION}"),
        ],
        ids=["another-repository", "with-an-extension"],
    )
    async def test_a_folder_git_does_not_look_inside(
        self, tmp_path: Path, folder: str, inside: str
    ) -> None:
        world = make_world(tmp_path)
        _leave(world, folder, inside=inside)

        _assert_refused(world, await _attempt(world), "harness", folder, "git ignores")

    async def test_a_link_to_a_package(self, tmp_path: Path) -> None:
        # In an import root, where Python imports a sitecustomize when it
        # starts, unless it ships its own.
        world = make_world(tmp_path)
        package = tmp_path / "elsewhere"
        package.mkdir()
        (package / "__init__.py").write_text("x = 1\n")
        link = world.repo / "sprt-runner" / "src" / "sitecustomize"
        link.parent.mkdir(parents=True)
        link.symlink_to(package)
        world.git.ignored_paths.append("sprt-runner/src/sitecustomize")

        _assert_refused(
            world, await _attempt(world), "harness", "sprt-runner/src/sitecustomize", "git ignores"
        )

    async def test_a_link_to_the_cache_folder(self, tmp_path: Path) -> None:
        # Python reads the caches it leads to, of the modules beside it.
        world = make_world(tmp_path)
        _source(world)
        caches = tmp_path / "caches"
        caches.mkdir()
        (caches / Path(CACHE).name).write_bytes(_cache(0b01))
        link = world.repo / "shared" / "src" / "shared" / "__pycache__"
        link.symlink_to(caches)
        world.git.ignored_paths.append("shared/src/shared/__pycache__")

        _assert_refused(
            world, await _attempt(world), "harness", "shared/src/shared/__pycache__", "git ignores"
        )

    async def test_a_link_to_a_cache_folder_without_the_caches(self, tmp_path: Path) -> None:
        # Python finds none there for the modules beside it, so it compiles them.
        world = make_world(tmp_path, finished("H1"), finished("H1"))
        _source(world)
        (tmp_path / "caches").mkdir()
        link = world.repo / "shared" / "src" / "shared" / "__pycache__"
        link.symlink_to(tmp_path / "caches")
        world.git.ignored_paths.append("shared/src/shared/__pycache__")

        outcome = await _attempt(world)

        assert outcome.kind == "accepted", outcome.message

    async def test_a_cache_named_in_another_letter_case(self, tmp_path: Path) -> None:
        # Python opens a module's cache by its path, so where letter case
        # doesn't matter, as on a Mac, this one is the cache of uci_client.py.
        world = make_world(tmp_path, finished("H1"), finished("H1"))
        _source(world)
        renamed = CACHE.replace("uci_client.", "UCI_CLIENT.")
        _leave(world, renamed, _cache(0b01))

        outcome = await _attempt(world)

        if (world.repo / CACHE).exists():
            assert outcome.check == "harness", outcome.message
            assert renamed in outcome.message
        else:
            assert outcome.kind == "accepted", outcome.message

    @not_as_root
    async def test_a_folder_outside_src_the_lab_cannot_list(self, tmp_path: Path) -> None:
        # Nothing the lab starts imports from there.
        world = make_world(tmp_path, finished("H1"), finished("H1"))
        (world.repo / "lab" / "src").mkdir(parents=True)
        locked = world.repo / "lab" / "tests" / "scratch"
        locked.mkdir(parents=True)
        locked.chmod(0)

        try:
            outcome = await _attempt(world)
        finally:
            locked.chmod(0o700)

        assert outcome.kind == "accepted", outcome.message

    @not_as_root
    @pytest.mark.parametrize("named", [False, True], ids=["git-names-nothing", "git-names-it"])
    async def test_a_folder_the_lab_cannot_list(self, tmp_path: Path, named: bool) -> None:
        # git names nothing inside it, without failing, but Python, which
        # looks for a package's __init__ by name, could still import it.
        world = make_world(tmp_path)
        folder = world.repo / "shared" / "src" / "shared" / "uci_client"
        folder.mkdir(parents=True)
        (folder / "__init__.py").write_text("x = 1\n")
        if named:
            world.git.ignored_paths.append("shared/src/shared/uci_client/")
        folder.chmod(0o311)

        try:
            outcome = await _attempt(world)
        finally:
            folder.chmod(0o700)

        _assert_refused(world, outcome, "harness", "couldn't list shared/src/shared/uci_client")

    async def test_a_cache_python_runs_without_checking_its_source(self, tmp_path: Path) -> None:
        # As compileall --invalidation-mode unchecked-hash writes them: once
        # the source moves on, it would still run the old code.
        world = make_world(tmp_path)
        _source(world)
        _leave(world, CACHE, _cache(0b01))

        outcome = await _attempt(world)

        _assert_refused(world, outcome, "harness", CACHE)

    @pytest.mark.parametrize(
        ("path", "content"),
        [
            # Python checks these caches against their source, and writes them.
            pytest.param(CACHE, _cache(0b00), id="timestamp-cache"),
            pytest.param(CACHE, _cache(0b11), id="checked-hash-cache"),
            # Shorter than its own header, so Python compiles the source.
            pytest.param(CACHE, _cache(0b01)[:-1], id="truncated-cache"),
            # Of a module that's gone, which Python never reads.
            pytest.param(CACHE.replace("uci_client", "gone"), _cache(0b01), id="cache-of-nothing"),
            # For another Python, which this one doesn't read.
            pytest.param(CACHE, _cache(0b01, magic=b"old\n"), id="cache-of-another-magic"),
            pytest.param(
                CACHE.replace(TAG, "cpython-312"), _cache(0b01), id="cache-of-another-tag"
            ),
            pytest.param(
                "shared/src/shared/uci_client.cpython-312-darwin.so", b"x", id="build-312"
            ),
            # Python never imports a module from __pycache__.
            pytest.param("shared/src/shared/__pycache__/uci_client.so", b"x", id="not-a-cache"),
            # Outside every src/: the runner's virtualenv, the tests.
            pytest.param("sprt-runner/.venv/lib/python3.13/site-packages/x.so", b"x", id="venv"),
            pytest.param("shared/tests/helpers.so", b"x", id="tests"),
            # Nothing Python imports: no module has such a name, or no suffix.
            pytest.param("shared/src/shared/notes.txt", b"x", id="data"),
            pytest.param("shared/src/shared/core", b"x", id="core-dump"),
            pytest.param("shared/src/shared/.#uci_client.py", b"x", id="emacs-lock"),
            pytest.param("shared/src/shared/._uci_client.py", b"x", id="apple-double"),
            pytest.param(
                "shared/src/shared/.ipynb_checkpoints/uci_client.py", b"x", id="jupyter-copy"
            ),
        ],
    )
    async def test_an_ignored_file_python_would_not_run(
        self, tmp_path: Path, path: str, content: bytes
    ) -> None:
        world = make_world(tmp_path, finished("H1"), finished("H1"))
        _source(world)
        _leave(world, path, content)

        outcome = await _attempt(world)

        assert outcome.kind == "accepted", outcome.message

    @not_as_root
    @pytest.mark.parametrize("name", ["uci_client", "uci_client.so"], ids=["folder", "file"])
    async def test_a_link_into_a_folder_the_lab_cannot_search(
        self, tmp_path: Path, name: str
    ) -> None:
        # Nor can Python, so it imports nothing there.
        world = make_world(tmp_path, finished("H1"), finished("H1"))
        locked = tmp_path / "locked"
        (locked / "uci_client").mkdir(parents=True)
        (locked / "uci_client.so").write_bytes(b"x")
        link = world.repo / "shared" / "src" / "shared" / name
        link.parent.mkdir(parents=True)
        link.symlink_to(locked / name)
        world.git.ignored_paths.append(f"shared/src/shared/{name}")
        locked.chmod(0)

        try:
            outcome = await _attempt(world)
        finally:
            locked.chmod(0o700)

        assert outcome.kind == "accepted", outcome.message

    @pytest.mark.parametrize(
        "path",
        [f"shared/src/shared/uci_client{EXTENSION}", "shared/src/shared/uci_client/", CACHE],
        ids=["file", "folder", "cache"],
    )
    async def test_what_is_gone_since_git_named_it_is_left_alone(
        self, tmp_path: Path, path: str
    ) -> None:
        world = make_world(tmp_path, finished("H1"), finished("H1"))
        (world.repo / "shared" / "src").mkdir(parents=True)
        world.git.ignored_paths.append(path)

        outcome = await _attempt(world)

        assert outcome.kind == "accepted", outcome.message

    @pytest.mark.parametrize("path", [CACHE, f"shared/src/shared/uci_client{EXTENSION}"])
    async def test_a_link_that_leads_nowhere_is_left_alone(self, tmp_path: Path, path: str) -> None:
        # git names a link it ignores wherever it leads, but Python, which
        # can't read this one, imports the source.
        world = make_world(tmp_path, finished("H1"), finished("H1"))
        _source(world)
        link = world.repo / path
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(tmp_path / "gone")
        world.git.ignored_paths.append(path)

        outcome = await _attempt(world)

        assert outcome.kind == "accepted", outcome.message

    @pytest.mark.parametrize(
        ("folder", "inside"),
        [
            # A module of its name beside it still comes first, as Python
            # takes a folder without an __init__ for a namespace only.
            ("shared/src/shared/uci_client/", "engine.py"),
            # No module has such a name.
            ("shared/src/shared/uci-client/", "__init__.py"),
        ],
        ids=["no-package", "no-module-name"],
    )
    async def test_a_folder_python_could_not_import_is_left_alone(
        self, tmp_path: Path, folder: str, inside: str
    ) -> None:
        world = make_world(tmp_path, finished("H1"), finished("H1"))
        _leave(world, folder, inside=inside)

        outcome = await _attempt(world)

        assert outcome.kind == "accepted", outcome.message

    async def test_no_commit_checked_out(self, tmp_path: Path) -> None:
        world = make_world(tmp_path)
        world.git.head_commit = None

        _assert_refused(world, await _attempt(world), "harness", "no commit checked out")


class TestCorrectness:
    async def test_failed_checks_refuse_the_attempt(self, tmp_path: Path) -> None:
        world = make_world(tmp_path)
        world.check.result = CorrectnessResult(False, False, 4.0, "`pytest` exited 1: 2 failed")

        outcome = await _attempt(world)

        _assert_refused(world, outcome, "correctness", "`pytest` exited 1: 2 failed")
        assert world.check.calls == [world.candidate]

    async def test_checks_that_cannot_run_are_not_blamed_on_the_candidate(
        self, tmp_path: Path
    ) -> None:
        world = make_world(tmp_path)
        reason = "`uv run pytest` couldn't start: [Errno 2] No such file or directory: 'uv'"
        world.check.result = CorrectnessResult(False, False, 0.1, reason, ran=False)

        outcome = await _attempt(world)

        _assert_refused(world, outcome, "environment", reason, "couldn't run")
        assert "the candidate's checks failed" not in outcome.message

    async def test_a_stop_during_the_checks_records_nothing(self, tmp_path: Path) -> None:
        world = make_world(tmp_path)
        world.check.result = CorrectnessResult(False, True, 4.0, "stopped by a signal")

        outcome = await _attempt(world)

        assert outcome.kind == "failed"
        assert outcome.exit_code == 5
        assert outcome.entry is None
        assert world.git.refs[LAB_MAIN] == world.base
        assert world.runner.requests == []

    async def test_a_harness_change_during_the_checks_records_nothing(self, tmp_path: Path) -> None:
        world = make_world(tmp_path, finished())

        def edit_harness(stop: asyncio.Event) -> None:
            world.git.dirty_paths = ["sprt-runner/runner.py"]

        world.check.on_check = edit_harness

        outcome = await _attempt(world)

        assert (outcome.kind, outcome.entry) == ("failed", None)
        assert world.git.refs[LAB_MAIN] == world.base
        assert world.runner.requests == []

    async def test_a_stop_just_after_the_checks_records_nothing(self, tmp_path: Path) -> None:
        world = make_world(tmp_path, finished())
        world.check.on_check = lambda stop: stop.set()

        outcome = await _attempt(world)

        assert outcome.kind == "failed"
        assert outcome.entry is None
        assert world.git.refs[LAB_MAIN] == world.base
        assert world.runner.requests == []


class TestAccepted:
    async def test_both_sprts_pass(self, tmp_path: Path) -> None:
        world = make_world(tmp_path, finished("H1", seed=11), finished("H1", seed=22))

        outcome = await _attempt(world)

        assert outcome.kind == "accepted"
        assert outcome.exit_code == 0
        tip = world.git.refs[LAB_MAIN]
        assert world.git.parents(tip) == [world.candidate]
        assert world.git.changed_paths(world.candidate, tip) == [LEDGER_PATH]
        assert _lab_refs(world.git) == {RECORDED: tip}
        entry = _only_entry(world.git)
        assert outcome.entry == entry
        summary = "H1 after 100 games: W 60 L 20 D 20, LLR 2.95"
        assert entry.message == (f"accepted: fast SPRT {summary}; confirmation SPRT {summary}")
        assert outcome.message == f"attempt 1 accepted: lab/main is now {tip[:12]}; {entry.message}"

    async def test_records_everything_the_issue_lists(self, tmp_path: Path) -> None:
        world = make_world(tmp_path, finished("H1", seed=11), finished("H1", seed=22))

        await _attempt(world)
        entry = _only_entry(world.git)

        assert entry.id == 1
        assert entry.hypothesis == HYPOTHESIS
        assert (entry.base, entry.candidate) == (world.base, world.candidate)
        assert entry.engine_tree == world.git.tree(world.candidate, "engines/lab-engine")
        assert entry.harness == world.head
        assert entry.harness != world.base
        assert entry.book == "books/test.epd"
        assert entry.book_sha256 == hashlib.sha256(BOOK_TEXT.encode()).hexdigest()
        assert entry.concurrency == 2
        assert entry.config_sha256 == CONFIG_SHA256
        assert entry.correctness_commands == [["python3", "-c", "pass"]]
        assert entry.correctness_s == 61.5
        assert entry.verdict == "accepted"
        assert entry.reasons == []
        assert [s.name for s in entry.stages] == ["fast", "confirm"]
        fast, confirm = entry.stages
        assert (fast.tc, confirm.tc) == (
            "wtime=1000,btime=1000,winc=10,binc=10",
            "wtime=4000,btime=4000,winc=40,binc=40",
        )
        assert (fast.elo0, fast.elo1, fast.alpha, fast.beta) == (0.0, 10.0, 0.05, 0.05)
        assert (fast.max_games, fast.max_time_losses) == (100, 1)
        assert (fast.seed, confirm.seed) == (11, 22)
        assert (fast.result, fast.games, fast.wins, fast.losses, fast.draws) == (
            "H1",
            100,
            60,
            20,
            20,
        )
        assert (fast.errors, fast.llr) == (0, 2.95)
        assert fast.terminations is not None
        assert fast.terminations["checkmate"] == 100
        assert (fast.elo, fast.elo_lower, fast.elo_upper) == (141.0, 70.0, 220.0)
        assert fast.duration_s == 300.0
        assert (fast.outcome, fast.reasons) == ("pass", [])
        assert entry.finished_at > entry.started_at

    async def test_runs_each_sprt_as_configured(self, tmp_path: Path) -> None:
        world = make_world(tmp_path, finished(), finished())

        await _attempt(world)

        fast, confirm = world.runner.requests
        assert fast == RunRequest(
            label="attempt 1 fast SPRT",
            base=f"lab-engine:{world.base}",
            test=f"lab-engine:{world.candidate}",
            tc="wtime=1000,btime=1000,winc=10,binc=10",
            concurrency=2,
            book="books/test.epd",
            max_games=100,
            timeout_s=1800.0,
            elo0=0.0,
            elo1=10.0,
            alpha=0.05,
            beta=0.05,
            early_stop=True,
        )
        assert confirm.label == "attempt 1 confirm SPRT"
        assert confirm.tc == "wtime=4000,btime=4000,winc=40,binc=40"
        assert (confirm.max_games, confirm.timeout_s) == (200, 3600.0)

    async def test_each_stage_has_its_own_bounds_and_limits(self, tmp_path: Path) -> None:
        world = make_world(
            tmp_path,
            finished("H1"),
            finished("H1", timeout=3),
            **{
                "fast.max_time_losses": 0,
                "confirm.max_time_losses": 3,
                "confirm.alpha": 0.01,
                "confirm.beta": 0.02,
                "confirm.elo1": 5.0,
            },
        )

        outcome = await _attempt(world)

        assert outcome.kind == "accepted"
        fast, confirm = world.runner.requests
        assert (fast.alpha, fast.beta, fast.elo1) == (0.05, 0.05, 10.0)
        assert (confirm.alpha, confirm.beta, confirm.elo1) == (0.01, 0.02, 5.0)
        recorded = _only_entry(world.git).stages[1]
        assert (recorded.alpha, recorded.beta, recorded.max_time_losses) == (0.01, 0.02, 3)

    async def test_the_ledger_line_is_json_on_lab_main(self, tmp_path: Path) -> None:
        world = make_world(tmp_path, finished(), finished())

        await _attempt(world)

        text = world.git.read_file(world.git.refs[LAB_MAIN], LEDGER_PATH)
        assert text is not None
        assert json.loads(text)["verdict"] == "accepted"


class TestRejected:
    async def test_h0_at_the_fast_sprt(self, tmp_path: Path) -> None:
        world = make_world(tmp_path, finished("H0"))

        outcome = await _attempt(world)

        assert outcome.kind == "rejected"
        assert outcome.exit_code == 4
        assert len(world.runner.requests) == 1
        tip = world.git.refs[LAB_MAIN]
        assert world.git.parents(tip) == [world.base]
        assert world.git.changed_paths(world.base, tip) == [LEDGER_PATH]
        assert world.git.refs["refs/lab/rejected/1"] == world.candidate
        entry = _only_entry(world.git)
        assert (entry.verdict, entry.reasons) == ("rejected", ["h0"])
        assert [s.name for s in entry.stages] == ["fast"]
        assert entry.message == (
            "rejected: at the fast SPRT, H0 after 100 games: W 60 L 20 D 20, LLR 2.95; "
            "SPRT accepted H0"
        )
        assert outcome.message == (
            f"attempt 1 {entry.message}; the candidate is kept as refs/lab/rejected/1"
        )

    async def test_h0_at_the_confirmation(self, tmp_path: Path) -> None:
        world = make_world(tmp_path, finished("H1"), finished("H0"))

        outcome = await _attempt(world)

        assert outcome.kind == "rejected"
        entry = _only_entry(world.git)
        assert [s.outcome for s in entry.stages] == ["pass", "reject"]
        assert entry.reasons == ["h0"]
        assert world.git.refs["refs/lab/rejected/1"] == world.candidate
        assert "confirm" in outcome.message

    async def test_a_crash_rejects_even_after_h1(self, tmp_path: Path) -> None:
        world = make_world(tmp_path, finished("H1", engine_crash=1))

        outcome = await _attempt(world)

        assert outcome.kind == "rejected"
        assert _only_entry(world.git).reasons == ["engine_crash"]
        assert len(world.runner.requests) == 1

    async def test_errors_reject_and_are_recorded(self, tmp_path: Path) -> None:
        world = make_world(tmp_path, finished("H1", errors=2))

        assert (await _attempt(world)).kind == "rejected"
        entry = _only_entry(world.git)
        assert entry.reasons == ["errors"]
        assert entry.stages[0].errors == 2

    async def test_inconclusive(self, tmp_path: Path) -> None:
        world = make_world(tmp_path, finished("inconclusive"))

        assert (await _attempt(world)).kind == "rejected"
        assert _only_entry(world.git).reasons == ["inconclusive"]

    async def test_the_next_attempt_numbers_on(self, tmp_path: Path) -> None:
        world = make_world(tmp_path, finished("H0"), finished("H1"), finished("H1"))
        await _attempt(world)
        tip = world.git.refs[LAB_MAIN]
        second = world.git.add_commit({"engines/lab-engine/engine.py": "v3\n"}, [tip])

        outcome = await _attempt(world, base=tip, candidate=second)

        assert outcome.kind == "accepted"
        entries = _ledger(world.git).entries
        assert [e.id for e in entries] == [1, 2]
        assert world.git.read_file(world.git.refs[LAB_MAIN], LEDGER_PATH) == Ledger.parse(
            world.git.read_file(tip, LEDGER_PATH) or ""
        ).append(entries[1])


class TestFailed:
    async def test_a_broken_runner_is_recorded(self, tmp_path: Path) -> None:
        world = make_world(tmp_path, broken("Failed to resolve engines: build failed"))

        outcome = await _attempt(world)

        assert outcome.kind == "failed"
        assert outcome.exit_code == 5
        entry = _only_entry(world.git)
        assert (entry.verdict, entry.reasons) == ("failed", ["runner"])
        assert world.git.refs["refs/lab/rejected/1"] == world.candidate
        assert world.git.parents(world.git.refs[LAB_MAIN]) == [world.base]
        assert "build failed" in outcome.message

    async def test_a_stop_during_the_sprt_is_recorded(self, tmp_path: Path) -> None:
        world = make_world(tmp_path, stopped(games=5))

        outcome = await _attempt(world)

        assert outcome.kind == "failed"
        entry = _only_entry(world.git)
        assert (entry.verdict, entry.reasons) == ("failed", ["interrupted"])
        (fast,) = entry.stages
        assert (fast.seed, fast.games, fast.wins, fast.losses, fast.draws) == (777, 5, 3, 1, 1)
        assert (fast.errors, fast.llr) == (1, 0.42)
        assert fast.result is None
        assert fast.terminations is None

    async def test_a_stop_between_the_sprts_is_recorded(self, tmp_path: Path) -> None:
        world = make_world(tmp_path, finished("H1"))
        world.runner.on_run = lambda request, stop: stop.set()

        outcome = await _attempt(world)

        assert outcome.kind == "failed"
        entry = _only_entry(world.git)
        assert entry.reasons == ["interrupted"]
        assert entry.message == "failed: stopped by a signal before the confirm SPRT"
        assert [s.name for s in entry.stages] == ["fast"]
        assert len(world.runner.requests) == 1

    async def test_a_harness_change_between_the_sprts(self, tmp_path: Path) -> None:
        world = make_world(tmp_path, finished("H1"), finished("H1"))

        def edit_harness(request: RunRequest, stop: asyncio.Event) -> None:
            world.git.dirty_paths = ["shared/lib.py"]

        world.runner.on_run = edit_harness

        outcome = await _attempt(world)

        assert outcome.kind == "failed"
        assert _only_entry(world.git).reasons == ["harness_changed"]
        assert len(world.runner.requests) == 1

    async def test_a_file_git_ignores_left_in_the_harness_between_the_sprts(
        self, tmp_path: Path
    ) -> None:
        # Built in place while the fast SPRT played, it would run in the next.
        world = make_world(tmp_path, finished("H1"), finished("H1"))

        def build(request: RunRequest, stop: asyncio.Event) -> None:
            _leave(world, "shared/src/shared/uci_client.so")

        world.runner.on_run = build

        outcome = await _attempt(world)

        assert outcome.kind == "failed"
        assert _only_entry(world.git).reasons == ["harness_changed"]
        assert len(world.runner.requests) == 1

    @pytest.mark.parametrize(
        "path",
        [
            "sprt-runner/runner.py",
            "shared/lib.py",
            "lab/lab.toml",
            "engines.json",
            "uv.toml",
            # Unlike lab report's comparison of two entries, a command's own
            # check covers everything in the harness, docs and tests included.
            "lab/README.md",
            "shared/tests/test_lib.py",
            # And what a Mac's file system checks out into it, spelt another way.
            "Shared/__init__.py",
            f"{LONG_S}hared/__init__.py",
            "Engines.json",
        ],
    )
    async def test_a_committed_harness_change_between_the_sprts(
        self, tmp_path: Path, path: str
    ) -> None:
        world = make_world(tmp_path, finished("H1"), finished("H1"))

        def commit_harness(request: RunRequest, stop: asyncio.Event) -> None:
            world.git.head_commit = world.git.add_commit({path: "changed\n"}, [world.head])

        world.runner.on_run = commit_harness

        outcome = await _attempt(world)

        assert outcome.kind == "failed"
        assert _only_entry(world.git).reasons == ["harness_changed"]
        assert len(world.runner.requests) == 1

    async def test_a_git_error_checking_the_harness_between_the_sprts_is_recorded(
        self, tmp_path: Path
    ) -> None:
        world = make_world(tmp_path, finished("H1"), finished("H1"))

        def index_breaks(paths: Sequence[str]) -> list[str]:
            raise GitError("git status failed (128): fatal: index file corrupt")

        def break_git(request: RunRequest, stop: asyncio.Event) -> None:
            world.git.dirty = index_breaks  # type: ignore[method-assign]

        world.runner.on_run = break_git

        outcome = await _attempt(world)

        assert outcome.kind == "failed"
        entry = _only_entry(world.git)
        assert entry.reasons == ["harness_changed"]
        assert "index file corrupt" in entry.message
        assert [s.name for s in entry.stages] == ["fast"]
        assert world.git.refs["refs/lab/rejected/1"] == world.candidate

    async def test_unrelated_commits_on_main_between_the_sprts_are_fine(
        self, tmp_path: Path
    ) -> None:
        world = make_world(tmp_path, finished("H1"), finished("H1"))

        def commit_elsewhere(request: RunRequest, stop: asyncio.Event) -> None:
            world.git.head_commit = world.git.add_commit({"frontend/x.tsx": "x\n"}, [world.head])

        world.runner.on_run = commit_elsewhere

        assert (await _attempt(world)).kind == "accepted"

    async def test_a_worktrees_folder_that_stops_being_one_during_the_checks(
        self, tmp_path: Path
    ) -> None:
        # As its disk is unmounted during step 4: the runner would fail after
        # refs/lab/pending, which uses up the attempt, so it's refused instead.
        world = make_world(tmp_path, finished("H1"), finished("H1"))

        def unmount(stop: asyncio.Event) -> None:
            (world.repo / ".worktrees").symlink_to(tmp_path / "unmounted" / "worktrees")

        world.check.on_check = unmount

        outcome = await _attempt(world)

        assert (outcome.kind, outcome.check, outcome.entry) == ("refused", "worktree", None)
        assert "a symlink, to" in outcome.message
        assert world.runner.requests == []
        assert _lab_refs(world.git) == {RECORDED: world.base}

    async def test_a_worktrees_folder_that_stops_being_one_between_the_sprts(
        self, tmp_path: Path
    ) -> None:
        world = make_world(tmp_path, finished("H1"), finished("H1"))

        def unmount(request: RunRequest, stop: asyncio.Event) -> None:
            (world.repo / ".worktrees").symlink_to(tmp_path / "unmounted" / "worktrees")

        world.runner.on_run = unmount

        outcome = await _attempt(world)

        assert outcome.kind == "failed"
        entry = _only_entry(world.git)
        assert entry.reasons == ["worktree"]
        assert "a symlink, to" in entry.message
        assert [s.name for s in entry.stages] == ["fast"]
        assert len(world.runner.requests) == 1
        assert "refs/lab/pending" not in world.git.refs

    async def test_a_harness_change_is_recorded_whatever_the_worktree_check_would_say(
        self, tmp_path: Path
    ) -> None:
        # The run has stopped already, so nothing else needs checking.
        world = make_world(tmp_path, finished("H1"), finished("H1"))

        def change_harness(request: RunRequest, stop: asyncio.Event) -> None:
            world.git.dirty_paths = ["shared/lib.py"]
            (world.repo / ".worktrees").symlink_to(tmp_path / "unmounted" / "worktrees")

        world.runner.on_run = change_harness

        outcome = await _attempt(world)

        assert outcome.kind == "failed"
        assert _only_entry(world.git).reasons == ["harness_changed"]

    async def test_a_ref_lock_left_during_the_checks_plays_nothing(self, tmp_path: Path) -> None:
        # The record's deletes need packed-refs.lock, which a git killed during
        # step 4's twenty minutes can leave: found after the SPRTs, it would
        # fail the record, and the attempt would count with none of its stages.
        world = make_world(tmp_path, finished("H1"), finished("H1"))
        world.check.on_check = lambda stop: world.git.locked.add("packed-refs")

        outcome = await _attempt(world)

        assert (outcome.kind, outcome.check, outcome.entry) == ("refused", "ref-lock", None)
        assert "packed-refs.lock" in outcome.message
        assert world.runner.requests == []
        assert _lab_refs(world.git) == {RECORDED: world.base}

    async def test_a_book_change_between_the_sprts(self, tmp_path: Path) -> None:
        world = make_world(tmp_path, finished("H1"), finished("H1"))

        def edit_book(request: RunRequest, stop: asyncio.Event) -> None:
            (world.repo / "books" / "test.epd").write_text("8/8/8/8/8/8/8/K6k w - -\n")

        world.runner.on_run = edit_book

        outcome = await _attempt(world)

        assert outcome.kind == "failed"
        assert _only_entry(world.git).reasons == ["harness_changed"]

    async def test_lab_main_moving_during_the_attempt(self, tmp_path: Path) -> None:
        world = make_world(tmp_path, finished("H0"))
        elsewhere = world.git.add_commit({"elsewhere.txt": "x\n"}, [world.base])
        world.runner.on_run = lambda request, stop: world.git.refs.update({LAB_MAIN: elsewhere})

        outcome = await _attempt(world)

        assert outcome.kind == "failed"
        assert outcome.check == "record"
        assert "couldn't record" in outcome.message
        assert isinstance(outcome.entry, AttemptEntry)
        assert outcome.entry.verdict == "rejected"
        assert world.git.refs[LAB_MAIN] == elsewhere
        # What it wrote before its SPRTs stays, for a person to sort out.
        assert world.git.refs["refs/lab/rejected/1"] == world.candidate
        assert "refs/lab/pending" in world.git.refs


class _Killed(BaseException):
    """The lab dying during a run, as from SIGKILL or SIGQUIT: nothing after it runs."""


def _die(death: type[BaseException]) -> Callable[[RunRequest, asyncio.Event], None]:
    def die(request: RunRequest, stop: asyncio.Event) -> None:
        raise death("the lab died during the run")

    return die


class TestStoppedShort:
    """An attempt that reached the SPRT counts even if the lab never got to record it."""

    @pytest.mark.parametrize("death", [_Killed, RuntimeError], ids=["killed", "crashed"])
    async def test_one_stopped_during_the_sprts_is_recorded_by_the_next_command(
        self, tmp_path: Path, death: type[BaseException]
    ) -> None:
        world = make_world(tmp_path, finished("H1"), finished("H1"))
        world.runner.on_run = _die(death)

        with pytest.raises(death):
            await _attempt(world)

        # Before its first SPRT, it wrote its record as failed, set aside.
        assert world.git.refs[LAB_MAIN] == world.base
        assert world.git.refs["refs/lab/rejected/1"] == world.candidate
        pending = world.git.refs["refs/lab/pending"]
        assert world.git.parents(pending) == [world.base]
        world.runner.on_run = None

        outcome = await _attempt(world)

        assert (outcome.kind, outcome.check) == ("refused", "base")
        assert outcome.message.startswith(
            "first, attempt 1, which had stopped before it recorded how it ended, is now "
            "recorded on lab/main as failed; then: --base must be lab/main's tip"
        )
        assert world.git.refs[LAB_MAIN] == pending
        assert "refs/lab/pending" not in world.git.refs
        entry = _only_entry(world.git)
        assert (entry.id, entry.verdict, entry.reasons, entry.stages) == (
            1,
            "failed",
            ["unrecorded"],
            [],
        )
        assert (entry.base, entry.candidate, entry.hypothesis) == (
            world.base,
            world.candidate,
            HYPOTHESIS,
        )
        assert "without recording" in entry.message
        assert len(world.runner.requests) == 1
        again = world.git.add_commit({"engines/lab-engine/engine.py": "v2\n"}, [pending])
        outcome = await _attempt(world, base=pending, candidate=again)
        assert (outcome.kind, outcome.check) == ("refused", "retry")
        assert len(world.runner.requests) == 1

    async def test_a_record_that_fails_is_left_for_the_next_command(self, tmp_path: Path) -> None:
        world = make_world(tmp_path, finished("H0"))
        real_update_refs = world.git.update_refs
        calls: list[int] = []

        def update_refs(updates: Sequence[RefUpdate], message: str) -> None:
            calls.append(1)
            if len(calls) == 2:
                raise GitError("git update-ref failed (-2): killed by a signal")
            real_update_refs(updates, message)

        world.git.update_refs = update_refs  # type: ignore[method-assign]

        outcome = await _attempt(world)

        assert (outcome.kind, outcome.check) == ("failed", "record")
        assert isinstance(outcome.entry, AttemptEntry)
        assert outcome.entry.verdict == "rejected"
        assert "refs/lab/pending" in outcome.message
        assert f"with lab/main where this attempt started, at {world.base[:12]}" in outcome.message
        assert world.git.refs[LAB_MAIN] == world.base
        pending = world.git.refs["refs/lab/pending"]
        world.git.update_refs = real_update_refs  # type: ignore[method-assign]

        assert ((await _attempt(world)).kind, world.git.refs[LAB_MAIN]) == ("refused", pending)
        assert _only_entry(world.git).reasons == ["unrecorded"]
        assert world.git.refs["refs/lab/rejected/1"] == world.candidate

    async def test_a_record_already_on_lab_main_is_cleared(self, tmp_path: Path) -> None:
        # Recovered by hand, with lab/main and refs/lab/recorded both moved onto
        # it, refs/lab/pending is left with nothing to record.
        world = make_world(tmp_path, finished("H0"))
        world.runner.on_run = _die(_Killed)
        with pytest.raises(_Killed):
            await _attempt(world)
        pending = world.git.refs["refs/lab/pending"]
        world.git.refs[LAB_MAIN] = world.git.refs[RECORDED] = pending
        world.runner.on_run = None

        outcome = await _attempt(world)

        assert (outcome.kind, outcome.check) == ("refused", "base")
        assert not outcome.message.startswith("first,")
        assert "refs/lab/pending" not in world.git.refs
        assert world.git.refs[LAB_MAIN] == world.git.refs[RECORDED] == pending

    async def test_lab_main_moved_by_hand_while_a_record_waits(self, tmp_path: Path) -> None:
        world = make_world(tmp_path, finished("H0"))
        world.runner.on_run = _die(_Killed)
        with pytest.raises(_Killed):
            await _attempt(world)
        pending = world.git.refs["refs/lab/pending"]
        moved = world.git.add_commit({"engines/lab-engine/engine.py": "by hand\n"}, [world.base])
        world.git.refs[LAB_MAIN] = moved

        outcome = await _attempt(world, base=moved)

        assert (outcome.kind, outcome.check) == ("refused", "tip")
        assert f"the lab's last record is {world.base[:12]}" in outcome.message
        assert f"git update-ref refs/heads/lab/main {world.base} {moved}" in outcome.message
        assert "refs/lab/pending" in outcome.message
        assert world.git.refs[LAB_MAIN] == moved
        assert world.git.refs["refs/lab/pending"] == pending
        world.git.refs[LAB_MAIN] = world.base

        outcome = await _attempt(world)

        assert (outcome.kind, outcome.check) == ("refused", "base")
        assert world.git.refs[LAB_MAIN] == world.git.refs[RECORDED] == pending
        assert _only_entry(world.git).reasons == ["unrecorded"]

    async def test_a_foreign_pending_ref_gets_no_advice_to_move_lab_main(
        self, tmp_path: Path
    ) -> None:
        # main's own commit, which has no parent: moving lab/main onto it would
        # pass for lab init's commit and drop the ledger.
        world = make_world(tmp_path, finished("H0"))
        world.git.refs["refs/lab/pending"] = world.head

        outcome = await _attempt(world)

        assert (outcome.kind, outcome.check) == ("refused", "pending")
        assert "move it aside" in outcome.message
        assert "update-ref refs/heads/lab/main" not in outcome.message
        assert world.git.refs[LAB_MAIN] == world.base

    @pytest.mark.parametrize("name", ["smuggled.py", "symbolic.py"])
    async def test_a_pending_record_that_changes_the_engine_too(
        self, tmp_path: Path, name: str
    ) -> None:
        # The advice doesn't hang on what the changed file is called.
        world = make_world(tmp_path, finished("H0"))
        entry = attempt_entry(
            1,
            base=world.base,
            candidate=world.candidate,
            verdict="failed",
            reasons=["unrecorded"],
            stages=[],
        )
        world.git.refs["refs/lab/pending"] = world.git.add_commit(
            {LEDGER_PATH: Ledger.parse("").append(entry), f"engines/lab-engine/{name}": "x\n"},
            [world.base],
        )

        outcome = await _attempt(world)

        assert (outcome.kind, outcome.check) == ("refused", "pending")
        assert f"engines/lab-engine/{name}" in outcome.message
        assert "move it aside" in outcome.message

    async def test_lab_main_moved_off_a_record_already_made(self, tmp_path: Path) -> None:
        # refs/lab/pending already points at the lab's last record: once lab/main
        # is back there, it's only cleared, as there's nothing left to record.
        world = make_world(tmp_path, finished("H0"))
        world.git.refs["refs/lab/pending"] = world.base
        moved = world.git.add_commit({"engines/lab-engine/engine.py": "by hand\n"}, [world.base])
        world.git.refs[LAB_MAIN] = moved

        outcome = await _attempt(world, base=moved)

        assert (outcome.kind, outcome.check) == ("refused", "tip")
        assert f"git update-ref refs/heads/lab/main {world.base} {moved}" in outcome.message
        assert "records what refs/lab/pending holds" not in outcome.message
        assert "the next command clears refs/lab/pending" in outcome.message

    async def test_a_symbolic_pending_ref_is_refused(self, tmp_path: Path) -> None:
        world = make_world(tmp_path, finished("H0"))
        world.git.refs["refs/lab/pending"] = world.base
        world.git.symbolic.add("refs/lab/pending")

        outcome = await _attempt(world)

        assert (outcome.kind, outcome.check) == ("refused", "pending")
        assert "symbolic" in outcome.message
        assert "git symbolic-ref --delete refs/lab/pending" in outcome.message
        assert "move it aside" not in outcome.message
        assert world.git.refs[LAB_MAIN] == world.base
        assert "refs/lab/pending" in world.git.refs

    async def test_lab_main_moved_during_the_checks_plays_nothing(self, tmp_path: Path) -> None:
        world = make_world(tmp_path, finished("H0"))
        elsewhere = world.git.add_commit({"engines/lab-engine/other.py": "x\n"}, [world.base])
        world.check.on_check = lambda stop: world.git.refs.update({LAB_MAIN: elsewhere})

        outcome = await _attempt(world)

        assert (outcome.kind, outcome.check, outcome.entry) == ("refused", "pending", None)
        assert world.runner.requests == []
        assert "refs/lab/pending" not in world.git.refs
        assert "refs/lab/rejected/1" not in world.git.refs

    async def test_a_signal_while_the_record_is_written_plays_nothing(self, tmp_path: Path) -> None:
        world = make_world(tmp_path, finished("H0"))
        stop = asyncio.Event()
        real_update_refs = world.git.update_refs

        def update_and_signal(updates: Sequence[RefUpdate], message: str) -> None:
            real_update_refs(updates, message)
            if message.endswith("starts"):
                stop.set()

        world.git.update_refs = update_and_signal  # type: ignore[method-assign]
        request = AttemptRequest(HYPOTHESIS, world.base, world.candidate)

        outcome = await run_attempt(world.lab, request, stop)

        assert (outcome.kind, outcome.entry) == ("failed", None)
        assert "nothing was recorded" in outcome.message
        assert world.runner.requests == []
        assert world.git.refs[LAB_MAIN] == world.base
        assert _lab_refs(world.git) == {RECORDED: world.base}

    async def test_a_signal_while_the_record_is_written_that_git_cannot_take_back(
        self, tmp_path: Path
    ) -> None:
        # The attempt then counts, as refs/lab/pending would have it count anyway.
        world = make_world(tmp_path, finished("H0"))
        stop = asyncio.Event()
        real_update_refs = world.git.update_refs

        def update_and_signal(updates: Sequence[RefUpdate], message: str) -> None:
            if "stopped before" in message:
                raise GitError("Unable to create 'packed-refs.lock': File exists")
            real_update_refs(updates, message)
            if message.endswith("starts"):
                stop.set()

        world.git.update_refs = update_and_signal  # type: ignore[method-assign]

        outcome = await run_attempt(
            world.lab, AttemptRequest(HYPOTHESIS, world.base, world.candidate), stop
        )

        assert outcome.kind == "failed"
        assert isinstance(outcome.entry, AttemptEntry)
        assert outcome.entry.reasons == ["interrupted"]
        assert "refs/lab/pending couldn't be taken back" in outcome.message
        assert "packed-refs.lock" in outcome.entry.message
        assert world.runner.requests == []
        assert world.git.refs[LAB_MAIN] == world.git.refs["refs/lab/recorded"] != world.base
        assert "refs/lab/pending" not in world.git.refs
        assert outcome.entry.stages == []

    async def test_lab_main_moved_by_hand_onto_the_pending_record(self, tmp_path: Path) -> None:
        # Only refs/lab/recorded and the ref are left to move: the record is
        # finished, and the message says so, as for any record it makes.
        world = make_world(tmp_path, finished("H0"))
        world.runner.on_run = _die(_Killed)
        with pytest.raises(_Killed):
            await _attempt(world)
        pending = world.git.refs["refs/lab/pending"]
        world.git.refs[LAB_MAIN] = pending

        outcome = await _attempt(world)

        assert (outcome.kind, outcome.check) == ("refused", "base")
        assert outcome.message.startswith(
            "first, attempt 1, which had stopped before it recorded how it ended, is now "
            "recorded on lab/main as failed; then: "
        )
        assert world.git.refs[LAB_MAIN] == world.git.refs[RECORDED] == pending
        assert "refs/lab/pending" not in world.git.refs

    async def test_lab_main_checked_out_keeps_the_record_waiting(self, tmp_path: Path) -> None:
        world = make_world(tmp_path, finished("H0"))
        world.runner.on_run = _die(_Killed)
        with pytest.raises(_Killed):
            await _attempt(world)
        pending = world.git.refs["refs/lab/pending"]
        world.git.checked_out.add(LAB_MAIN)

        outcome = await _attempt(world)

        assert (outcome.kind, outcome.check) == ("refused", "checked-out")
        assert world.git.refs[LAB_MAIN] == world.base
        assert world.git.refs["refs/lab/pending"] == pending

    async def test_a_recording_that_fails_is_refused(self, tmp_path: Path) -> None:
        world = make_world(tmp_path, finished("H0"))
        world.runner.on_run = _die(_Killed)
        with pytest.raises(_Killed):
            await _attempt(world)

        def refuse(updates: Sequence[RefUpdate], message: str) -> None:
            raise GitError("git update-ref failed (128): fatal: cannot lock ref")

        world.git.update_refs = refuse  # type: ignore[method-assign]

        outcome = await _attempt(world)

        assert (outcome.kind, outcome.check) == ("refused", "pending")
        assert "couldn't be recorded: git update-ref failed" in outcome.message
        assert "the record itself is fine" in outcome.message
        assert "move it aside" not in outcome.message
        assert world.git.refs[LAB_MAIN] == world.base

    async def test_a_pending_ref_at_a_missing_commit(self, tmp_path: Path) -> None:
        world = make_world(tmp_path, finished("H0"))
        world.git.refs["refs/lab/pending"] = "0" * 40

        outcome = await _attempt(world)

        assert (outcome.kind, outcome.check) == ("refused", "pending")
        assert "it names no commit in this repository" in outcome.message
        assert world.git.refs[LAB_MAIN] == world.base

    async def test_a_git_error_reading_the_pending_record_moves_nothing_aside(
        self, tmp_path: Path
    ) -> None:
        # A record that counts mustn't be called foreign for a git read that failed.
        world = make_world(tmp_path, finished("H0"))
        world.runner.on_run = _die(_Killed)
        with pytest.raises(_Killed):
            await _attempt(world)
        world.runner.on_run = None
        pending = world.git.refs["refs/lab/pending"]
        real_read_file = world.git.read_file

        def read_fails(commit: str, path: str) -> str | None:
            if commit == pending:
                raise GitError("git ls-tree failed (-9): killed")
            return real_read_file(commit, path)

        world.git.read_file = read_fails  # type: ignore[method-assign]

        with pytest.raises(GitError, match="killed"):
            await _attempt(world)

        assert world.git.refs["refs/lab/pending"] == pending
        assert world.git.refs[LAB_MAIN] == world.base

    async def test_a_pending_ref_at_a_record_of_another_kind_is_refused(
        self, tmp_path: Path
    ) -> None:
        world = make_world(tmp_path, finished("H0"))
        record_attempt(world.git, attempt_entry(verdict="rejected", reasons=["h0"]))
        rejected_record = world.git.refs[LAB_MAIN]
        world.git.refs[LAB_MAIN] = world.git.refs[RECORDED] = world.base
        world.git.refs["refs/lab/pending"] = rejected_record

        outcome = await _attempt(world)

        assert (outcome.kind, outcome.check) == ("refused", "pending")
        assert world.git.refs[LAB_MAIN] == world.base

    async def test_a_pending_record_that_changes_more_than_the_ledger_is_refused(
        self, tmp_path: Path
    ) -> None:
        world = make_world(tmp_path, finished("H0"))
        unrecorded = attempt_entry(
            1,
            base=world.base,
            candidate=world.candidate,
            verdict="failed",
            reasons=["unrecorded"],
            stages=[],
        )
        smuggled = world.git.add_commit(
            {
                LEDGER_PATH: Ledger.parse("").append(unrecorded),
                "engines/lab-engine/engine.py": "smuggled\n",
            },
            [world.base],
        )
        world.git.refs["refs/lab/pending"] = smuggled

        outcome = await _attempt(world)

        assert (outcome.kind, outcome.check) == ("refused", "pending")
        assert "besides the ledger, it changes engines/lab-engine/engine.py" in outcome.message
        assert world.git.refs[LAB_MAIN] == world.base

    async def test_a_result_that_cannot_be_written_is_left_pending(self, tmp_path: Path) -> None:
        # A runner error the ledger's JSON can't hold: a lone surrogate.
        world = make_world(tmp_path, broken("caf\udce9: build failed"))

        outcome = await _attempt(world)

        assert (outcome.kind, outcome.check) == ("failed", "record")
        assert isinstance(outcome.entry, AttemptEntry)
        assert outcome.entry.reasons == ["runner"]
        assert world.git.refs[LAB_MAIN] == world.base
        assert "refs/lab/pending" in world.git.refs
        assert world.git.refs["refs/lab/rejected/1"] == world.candidate

    async def test_a_ref_in_the_way_of_the_pending_ref(self, tmp_path: Path) -> None:
        world = make_world(tmp_path, finished("H0"))
        world.git.refs["refs/lab/pending/1"] = world.base

        outcome = await _attempt(world)

        assert (outcome.kind, outcome.check) == ("refused", "pending")
        assert "refs/lab/pending/1" in outcome.message
        assert world.check.calls == []
        assert world.runner.requests == []

    async def test_a_ref_in_the_way_of_the_rejected_ref(self, tmp_path: Path) -> None:
        # A ref called refs/lab/rejected leaves no room for refs/lab/rejected/1.
        world = make_world(tmp_path, finished("H0"))
        world.git.refs["refs/lab/rejected"] = world.base

        outcome = await _attempt(world)

        assert (outcome.kind, outcome.check) == ("refused", "rejected-ref")
        assert "refs/lab/rejected" in outcome.message
        assert world.check.calls == []
        assert world.runner.requests == []
        assert world.git.refs[LAB_MAIN] == world.base
        assert sorted(_lab_refs(world.git)) == [RECORDED, "refs/lab/rejected"]

    async def test_a_hypothesis_the_ledger_cannot_hold_stops_before_the_sprts(
        self, tmp_path: Path
    ) -> None:
        # The command line refuses one, but the lab mustn't play first and fail after.
        world = make_world(tmp_path, finished(), finished())
        request = AttemptRequest("caf\udce9", world.base, world.candidate)

        outcome = await run_attempt(world.lab, request, asyncio.Event())

        assert (outcome.kind, outcome.check, outcome.entry) == ("refused", "pending", None)
        assert "played nothing" in outcome.message
        assert world.runner.requests == []
        assert world.git.refs[LAB_MAIN] == world.base
        assert _lab_refs(world.git) == {RECORDED: world.base}


async def test_reports_carry_the_seed_even_when_the_runner_fails_after_starting(
    tmp_path: Path,
) -> None:
    report = RunReport(
        ending="exited", timeout_s=60.0, exit_code=1, seed=99, errors=["2 failed games in a row"]
    )
    world = make_world(tmp_path, report)

    await _attempt(world)

    assert _only_entry(world.git).stages[0].seed == 99
