"""Unit tests for ``lab attempt``: its refusals, its verdicts, and what it records."""

from __future__ import annotations

import asyncio
import hashlib
import json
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

        outcome = await _attempt(world)

        assert outcome.kind == "refused"
        assert outcome.check == "lab-main"
        assert "start it with `lab init`" in outcome.message
        assert "git branch" not in outcome.message
        assert LAB_MAIN not in world.git.refs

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
        world = make_world(tmp_path)
        world.base = world.git.add_commit(files, [world.base])
        world.git.refs[LAB_MAIN] = world.git.refs[RECORDED] = world.base
        candidate = world.git.add_commit({"engines/lab-engine/engine.py": "v2\n"}, [world.base])

        outcome = await _attempt(world, candidate=candidate)

        _assert_refused(world, outcome, "layout", listed, "`lab init`")
        assert outcome.message.endswith(
            "rename this one (`git branch -m lab/main <new name>`), move refs/lab/rejected/* "
            "aside, then run `lab init --from <new name>` to keep its engine"
        )
        assert world.check.calls == []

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
        world = make_world(tmp_path)
        del world.git.refs[RECORDED]

        outcome = await _attempt(world)

        assert (outcome.kind, outcome.check) == ("refused", "tip")
        assert "refs/lab/recorded" in outcome.message
        assert "put refs/lab/recorded back at the lab's last record" in outcome.message
        assert "update-ref refs/heads/lab/main" not in outcome.message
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
        assert "The lab writes it only as attempt 1 starts" in outcome.message
        assert "both moved back" in outcome.message
        assert "git reflog refs/heads/lab/main" in outcome.message
        assert world.runner.requests == []

    @pytest.mark.parametrize("which", ["base", "candidate"])
    async def test_a_worktree_the_runner_would_reuse(self, tmp_path: Path, which: str) -> None:
        # The runner checks each ENGINE:COMMIT out at .worktrees/<commit>, but
        # reuses one that's there, whatever it holds, and then removes it.
        world = make_world(tmp_path)
        commit = world.base if which == "base" else world.candidate
        mine = world.repo / ".worktrees" / commit
        mine.mkdir(parents=True)
        (mine / "work.py").write_text("uncommitted\n")
        world.git.worktrees.add(str(mine))

        outcome = await _attempt(world)

        _assert_refused(world, outcome, "worktree", f".worktrees/{commit}", "git worktree remove")
        assert world.check.calls == []
        assert (mine / "work.py").read_text() == "uncommitted\n"

    async def test_a_worktree_deleted_by_hand_that_git_still_has(self, tmp_path: Path) -> None:
        # git won't add a worktree where it still has one registered.
        world = make_world(tmp_path)
        world.git.worktrees.add(str(world.repo / ".worktrees" / world.base))

        outcome = await _attempt(world)

        _assert_refused(
            world, outcome, "worktree", f".worktrees/{world.base}", "git worktree prune"
        )

    @pytest.mark.parametrize("kind", ["directory", "dangling-symlink", "symlink-to-a-worktree"])
    async def test_something_else_where_the_runner_builds(self, tmp_path: Path, kind: str) -> None:
        # Not a worktree git has there, so the runner would play it, delete it, or
        # fail to make its own there.
        world = make_world(tmp_path)
        there = world.repo / ".worktrees" / world.candidate
        there.parent.mkdir(parents=True)
        if kind == "directory":
            there.mkdir()
            (there / "notes.txt").write_text("mine\n")
        elif kind == "dangling-symlink":
            there.symlink_to(tmp_path / "nowhere")
        else:
            # The runner follows it, and `git worktree remove` would remove the
            # worktree it points at.
            elsewhere = tmp_path / "elsewhere"
            elsewhere.mkdir()
            (elsewhere / ".git").write_text("gitdir: somewhere\n")
            world.git.worktrees.add(str(elsewhere))
            there.symlink_to(elsewhere)

        outcome = await _attempt(world)

        _assert_refused(world, outcome, "worktree", f".worktrees/{world.candidate}", "isn't a")
        assert "git worktree remove" not in outcome.message
        assert there.exists(follow_symlinks=False)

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

    @pytest.mark.parametrize(
        "path",
        ["sprt-runner/runner.py", "shared/lib.py", "lab/lab.toml", "engines.json", "uv.toml"],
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

    async def test_a_worktree_that_turns_up_during_the_checks(self, tmp_path: Path) -> None:
        world = make_world(tmp_path, finished("H1"), finished("H1"))

        def make_one(stop: asyncio.Event) -> None:
            there = world.repo / ".worktrees" / world.base
            there.mkdir(parents=True)
            world.git.worktrees.add(str(there))

        world.check.on_check = make_one

        outcome = await _attempt(world)

        assert (outcome.kind, outcome.check, outcome.entry) == ("refused", "worktree", None)
        assert world.runner.requests == []
        assert _lab_refs(world.git) == {RECORDED: world.base}

    async def test_a_worktree_that_turns_up_between_the_sprts(self, tmp_path: Path) -> None:
        world = make_world(tmp_path, finished("H1"), finished("H1"))

        def make_one(request: RunRequest, stop: asyncio.Event) -> None:
            there = world.repo / ".worktrees" / world.candidate
            there.mkdir(parents=True)
            world.git.worktrees.add(str(there))

        world.runner.on_run = make_one

        outcome = await _attempt(world)

        assert outcome.kind == "failed"
        entry = _only_entry(world.git)
        assert entry.reasons == ["worktree"]
        assert [s.name for s in entry.stages] == ["fast"]
        assert len(world.runner.requests) == 1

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

    async def test_a_pending_ref_at_lab_mains_tip_is_cleared(self, tmp_path: Path) -> None:
        # lab/main moved to it by hand already, so only the ref is left.
        world = make_world(tmp_path, finished("H0"))
        world.runner.on_run = _die(_Killed)
        with pytest.raises(_Killed):
            await _attempt(world)
        pending = world.git.refs["refs/lab/pending"]
        world.git.refs[LAB_MAIN] = pending

        outcome = await _attempt(world)

        assert (outcome.kind, outcome.check) == ("refused", "base")
        assert not outcome.message.startswith("first,")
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
        assert "it can't be read" in outcome.message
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
