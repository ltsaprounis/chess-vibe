"""Tests for ``lab init``: lab/main started as a root commit that holds only the engine."""

from __future__ import annotations

import logging
import os
import signal
from collections.abc import Sequence

import pytest
from lab.git import GitError, RefUpdate
from lab.init import run_init
from lab.layout import ENGINE_DIR, LAB_MAIN, RECORDED_REF
from lab.refusal import Refused

from tests.fake_repo import FakeRepo

RECORDED = RECORDED_REF


def _repo() -> tuple[FakeRepo, str, str]:
    """Two commits on main, with the checkout at the second, which changed the engine."""
    git = FakeRepo()
    first = git.add_commit(
        {
            "engines.json": "[]\n",
            f"{ENGINE_DIR}/engine.py": "v1\n",
            f"{ENGINE_DIR}/pyproject.toml": '[project]\nname = "lab-engine"\n',
            "engines/lab-engine-notes/readme.md": "n\n",
            "shared/lib.py": "s\n",
        },
        message="baseline",
    )
    second = git.add_commit(
        {f"{ENGINE_DIR}/engine.py": "v2\n", "frontend/app.tsx": "ui\n"}, [first], "later work"
    )
    git.refs["refs/heads/main"] = second
    git.head_commit = second
    return git, first, second


def _refused(git: FakeRepo, source: str = "HEAD") -> Refused:
    with pytest.raises(Refused) as caught:
        run_init(git, source)
    return caught.value


class TestBuildSettings:
    @pytest.mark.parametrize(
        ("name", "text", "named"),
        [
            pytest.param(
                "uv.toml", 'python-preference = "only-managed"\n', "uv.toml", id="uv.toml"
            ),
            pytest.param(".python-version", "3.12\n", ".python-version", id="pin"),
            pytest.param("Uv.toml", "", "Uv.toml", id="uv.toml-in-another-case"),
            pytest.param(
                "pyproject.toml",
                '[project]\nname = "e"\n\n[tool.uv]\nconstraint-dependencies = []\n',
                "[tool.uv]",
                id="tool-uv",
            ),
        ],
    )
    def test_an_engine_with_uv_settings_of_its_own(self, name: str, text: str, named: str) -> None:
        git, _, head = _repo()
        git.head_commit = git.add_commit({f"{ENGINE_DIR}/{name}": text}, [head])

        refused = _refused(git)

        assert refused.check == "source"
        assert named in refused.message
        assert "uv.toml" in refused.message
        assert LAB_MAIN not in git.refs

    def test_an_engine_with_attributes_that_change_files_as_they_are_checked_out(self) -> None:
        git, _, head = _repo()
        git.head_commit = git.add_commit(
            {f"{ENGINE_DIR}/.gitattributes": "pyproject.toml working-tree-encoding=UTF-16\n"},
            [head],
        )

        refused = _refused(git)

        assert refused.check == "source"
        assert f"{ENGINE_DIR}/.gitattributes" in refused.message
        assert LAB_MAIN not in git.refs

    def test_an_engine_whose_project_file_cannot_be_read(self) -> None:
        git, _, head = _repo()
        git.head_commit = git.add_commit({f"{ENGINE_DIR}/pyproject.toml": "[project\n"}, [head])

        refused = _refused(git)

        assert refused.check == "source"
        assert "isn't valid TOML" in refused.message
        assert LAB_MAIN not in git.refs


class TestStart:
    def test_lab_main_holds_only_the_checkouts_engine(self) -> None:
        git, _, head = _repo()

        outcome = run_init(git, "HEAD")

        assert (outcome.kind, outcome.exit_code, outcome.check, outcome.entry) == (
            "created",
            0,
            None,
            None,
        )
        root = git.refs[LAB_MAIN]
        assert git.refs["refs/lab/recorded"] == root
        assert git.parents(root) == []
        assert git.files(root) == [f"{ENGINE_DIR}/engine.py", f"{ENGINE_DIR}/pyproject.toml"]
        assert git.tree(root, ENGINE_DIR) == git.tree(head, ENGINE_DIR)
        assert git.read_file(root, f"{ENGINE_DIR}/engine.py") == "v2\n"

    def test_from_another_commit(self) -> None:
        git, first, _ = _repo()

        run_init(git, first)

        root = git.refs[LAB_MAIN]
        assert git.tree(root, ENGINE_DIR) == git.tree(first, ENGINE_DIR)
        assert git.read_file(root, f"{ENGINE_DIR}/engine.py") == "v1\n"

    def test_the_commit_and_the_message_name_the_source(self) -> None:
        git, first, _ = _repo()

        outcome = run_init(git, first)

        root = git.refs[LAB_MAIN]
        assert first in git.commits[root].message
        assert root[:12] in outcome.message
        assert first[:12] in outcome.message
        assert git.ref_messages == [f"lab init: start lab/main from {first[:12]}"]

    def test_nothing_else_moves(self) -> None:
        git, _, head = _repo()
        refs = dict(git.refs)

        run_init(git, "HEAD")

        assert {k: v for k, v in git.refs.items() if k not in (LAB_MAIN, RECORDED)} == refs
        assert git.refs[RECORDED] == git.refs[LAB_MAIN]
        assert git.head_commit == head


class TestRefusals:
    def test_lab_main_already_exists(self) -> None:
        # A live lab/main has rejected refs of its own: the refusal names lab/main.
        git, first, _ = _repo()
        git.refs[LAB_MAIN] = first
        git.refs["refs/lab/rejected/1"] = first

        refused = _refused(git)

        assert refused.check == "lab-main"
        assert "lab/main already exists" in refused.message
        assert first[:12] in refused.message
        assert git.refs[LAB_MAIN] == first

    def test_lab_main_checked_out_but_unborn(self) -> None:
        # As `git switch --orphan lab/main` leaves it: making the branch would
        # leave that worktree showing the engine as deleted.
        git, _, _ = _repo()
        git.checked_out.add(LAB_MAIN)

        refused = _refused(git)

        assert refused.check == "checked-out"
        assert LAB_MAIN not in git.refs

    def test_rejected_refs_left_from_an_earlier_lab_main(self) -> None:
        # A new ledger counts its ids from 1 again, so its attempts would clash with them.
        git, first, _ = _repo()
        git.refs["refs/lab/rejected/3"] = first
        git.refs["refs/lab/rejected/1"] = first

        refused = _refused(git)

        assert refused.check == "rejected-ref"
        assert "refs/lab/rejected/1, refs/lab/rejected/3" in refused.message
        assert "refs/lab/old/" in refused.message
        assert LAB_MAIN not in git.refs

    def test_the_ref_to_an_earlier_lab_mains_last_record(self) -> None:
        # As after `git branch -D lab/main`: putting it back keeps the ledger,
        # which starting over would empty, so every engine tree could be tried again.
        git, first, _ = _repo()
        git.refs["refs/lab/recorded"] = first
        git.refs["refs/lab/rejected/1"] = first
        commits = len(git.commits)

        refused = _refused(git)

        assert refused.check == "lab-main"
        assert f"`git branch lab/main {first}`" in refused.message
        assert "refs/lab/recorded, refs/lab/pending and refs/lab/rejected/*" in refused.message
        assert LAB_MAIN not in git.refs
        assert len(git.commits) == commits

    def test_a_lock_left_on_a_ref_the_lab_writes(self) -> None:
        # There's no ref to move aside: git names the lock file a killed git left.
        git, _, _ = _repo()
        git.locked.add("refs/lab/pending")

        refused = _refused(git)

        assert refused.check == "pending"
        assert "refs/lab/pending.lock" in refused.message
        assert "remove the lock file git names" in refused.message
        assert LAB_MAIN not in git.refs

    @pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP])
    def test_a_signal_during_the_dry_runs_stops_before_the_write(
        self, monkeypatch: pytest.MonkeyPatch, sig: signal.Signals
    ) -> None:
        # Raised in the lab, a Ctrl-C would make subprocess.run kill git between
        # a dry run's prepare and its abort, leaving a lock file.
        git, _, _ = _repo()
        check_updates = git.check_updates
        handlers: list[object] = []

        def signalled(updates: Sequence[RefUpdate]) -> None:
            handler = signal.getsignal(sig)
            handlers.append(handler)
            # Signal pytest itself only while the lab's own handler holds the signal.
            if getattr(handler, "__module__", None) == "lab.init":
                os.kill(os.getpid(), sig)
            check_updates(updates)

        monkeypatch.setattr(git, "check_updates", signalled)
        before = signal.getsignal(sig)

        outcome = run_init(git, "HEAD")

        assert handlers
        assert {getattr(h, "__module__", None) for h in handlers} == {"lab.init"}
        assert (outcome.kind, outcome.exit_code) == ("failed", 5)
        assert "nothing was written" in outcome.message
        assert LAB_MAIN not in git.refs
        assert RECORDED not in git.refs
        assert signal.getsignal(sig) == before

    def test_a_record_left_from_an_earlier_lab_main(self) -> None:
        git, first, _ = _repo()
        git.refs["refs/lab/pending"] = first

        refused = _refused(git)

        assert refused.check == "pending"
        assert refused.message.startswith(
            "refs/lab/pending holds the record of a command on an earlier lab/main"
        )
        assert LAB_MAIN not in git.refs

    @pytest.mark.parametrize(
        ("ref", "check"),
        [("refs/lab/rejected", "rejected-ref"), ("refs/lab/pending/1", "pending")],
    )
    def test_a_ref_in_the_way_of_the_ones_the_lab_writes(self, ref: str, check: str) -> None:
        git, first, _ = _repo()
        git.refs[ref] = first

        refused = _refused(git)

        assert refused.check == check
        assert ref in refused.message
        assert LAB_MAIN not in git.refs

    def test_refs_moved_aside_dont_block_it(self) -> None:
        git, first, _ = _repo()
        git.refs["refs/lab/old/rejected/1"] = first
        git.refs["refs/lab/rejected-old/2"] = first

        assert run_init(git, "HEAD").kind == "created"

    def test_an_unknown_source(self) -> None:
        git, _, _ = _repo()

        refused = _refused(git, "no-such-branch")

        assert refused.check == "unknown-commit"
        assert "--from 'no-such-branch'" in refused.message
        assert LAB_MAIN not in git.refs

    def test_a_source_without_the_engine(self) -> None:
        git, _, _ = _repo()
        bare = git.add_commit({"shared/lib.py": "s\n"}, message="no engine")

        refused = _refused(git, bare)

        assert refused.check == "source"
        assert f"has no {ENGINE_DIR}/" in refused.message
        assert bare[:12] in refused.message
        assert LAB_MAIN not in git.refs

    def test_no_identity_to_commit_with(self) -> None:
        git, _, _ = _repo()
        git.identity = False
        commits = len(git.commits)

        refused = _refused(git)

        assert refused.check == "identity"
        assert LAB_MAIN not in git.refs
        assert len(git.commits) == commits

    def test_losing_a_race_to_create_it(self, monkeypatch: pytest.MonkeyPatch) -> None:
        git, first, _ = _repo()
        update_refs = git.update_refs

        def racing(updates: Sequence[RefUpdate], message: str) -> None:
            git.refs[LAB_MAIN] = first
            update_refs(updates, message)

        monkeypatch.setattr(git, "update_refs", racing)

        refused = _refused(git)

        assert refused.check == "lab-main"
        assert "couldn't be created" in refused.message
        assert git.refs[LAB_MAIN] == first

    @pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP])
    def test_a_signal_while_it_writes_waits_for_the_write(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, sig: signal.Signals
    ) -> None:
        # Raised in the lab, a Ctrl-C would make subprocess.run kill git half-way
        # through the ref transaction, leaving a lock file that refuses the next init.
        git, _, _ = _repo()
        update_refs = git.update_refs
        handlers: list[object] = []

        def signalled(updates: Sequence[RefUpdate], message: str) -> None:
            handler = signal.getsignal(sig)
            handlers.append(handler)
            # Signal pytest itself only while the lab's own handler holds the signal.
            if getattr(handler, "__module__", None) == "lab.init":
                os.kill(os.getpid(), sig)
            update_refs(updates, message)

        monkeypatch.setattr(git, "update_refs", signalled)
        before = signal.getsignal(sig)

        with caplog.at_level(logging.WARNING, logger="lab.init"):
            outcome = run_init(git, "HEAD")

        assert [getattr(h, "__module__", None) for h in handlers] == ["lab.init"]
        assert outcome.kind == "created"
        assert LAB_MAIN in git.refs
        assert f"Received {sig.name}" in caplog.text
        assert signal.getsignal(sig) == before

    def test_a_signal_ignored_at_the_start_stays_ignored(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # As SIGHUP is under nohup: init doesn't stop for a signal it was told to ignore.
        git, _, _ = _repo()
        check_updates = git.check_updates
        handlers: list[object] = []

        def looked(updates: Sequence[RefUpdate]) -> None:
            handlers.append(signal.getsignal(signal.SIGHUP))
            check_updates(updates)

        monkeypatch.setattr(git, "check_updates", looked)
        before = signal.signal(signal.SIGHUP, signal.SIG_IGN)
        try:
            outcome = run_init(git, "HEAD")
            after = signal.getsignal(signal.SIGHUP)
        finally:
            signal.signal(signal.SIGHUP, before)

        assert handlers
        assert all(handler == signal.SIG_IGN for handler in handlers)
        assert after == signal.SIG_IGN
        assert outcome.kind == "created"

    def test_a_commit_that_cannot_be_written(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # A full disk, or a TMPDIR that's gone, which Git reports as a GitError.
        git, _, _ = _repo()

        def no_space(source: str, path: str, message: str) -> str:
            raise GitError("couldn't make a temporary directory: No space left on device")

        monkeypatch.setattr(git, "commit_subtree", no_space)

        refused = _refused(git)

        assert refused.check == "lab-main"
        assert "No space left on device" in refused.message
        assert LAB_MAIN not in git.refs
