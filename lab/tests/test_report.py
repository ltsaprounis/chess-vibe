"""Tests for ``lab report``: the ledger summed up, in plain text."""

from __future__ import annotations

from collections.abc import Sequence

import pytest
from lab.git import GitError
from lab.layout import ENGINE_DIR, LAB_MAIN
from lab.ledger import LEDGER_PATH, AnchorEntry, AttemptEntry, Ledger
from lab.refusal import Refused
from lab.report import render_report, report_text

from tests.entries import anchor, attempt, match, stage
from tests.fake_repo import FakeRepo
from tests.history import record_anchor, record_attempt

TIP = "a" * 40


def _ledger(*entries: object) -> Ledger:
    text = ""
    for entry in entries:
        text = Ledger.parse(text).append(entry)  # type: ignore[arg-type]
    return Ledger.parse(text)


FULL_REPORT = """\
lab/main at aaaaaaaaaaaa: 5 ledger entries

Attempts: 3
  accepted  1
  rejected  1  (h0 1)
  failed    1  (interrupted 1)
Acceptance rate: 33% (1 of 3)

Attempt 1, accepted: Order captures by MVV-LVA
  fast     H1 after 100 games, W 50 L 30 D 20, Elo +70.4 [+20.1, +122.7]
  confirm  H1 after 100 games, W 50 L 30 D 20, Elo +70.4 [+20.1, +122.7]
Attempt 3, rejected (h0): Prune bad captures
  fast     H0 after 100 games, W 20 L 50 D 30, Elo -107.5 [-160.0, -56.2]
Attempt 4, failed (interrupted): Extend checks
  fast     no result after 5 games, W 3 L 1 D 1

Milestones:
  1  ffffffffffff  frozen by anchor run 2, against random-engine: +636.0 [+390.0, +inf]

Latest anchor run, 5: lab/main at ffffffffffff, flagged (not_clearly_stronger)
  random-engine  W 19 L 0 D 1, Elo +636.0 [+390.0, +inf]
  milestone 1    W 10 L 8 D 2, Elo +34.9 [-20.0, +90.0]

Machine hours: 7.5 (attempts 4.5, anchor runs 3.0)

Warnings: none
"""


def test_a_full_report() -> None:
    ledger = _ledger(
        attempt(1),
        anchor(2, milestone=1),
        attempt(
            3,
            engine_tree="1" * 40,
            hypothesis="Prune bad captures",
            verdict="rejected",
            reasons=["h0"],
            stages=[
                stage(
                    "fast",
                    result="H0",
                    wins=20,
                    losses=50,
                    draws=30,
                    elo=-107.5,
                    elo_lower=-160.0,
                    elo_upper=-56.2,
                    outcome="reject",
                    reasons=["h0"],
                )
            ],
        ),
        attempt(
            4,
            engine_tree="2" * 40,
            hypothesis="Extend checks",
            verdict="failed",
            reasons=["interrupted"],
            stages=[
                stage(
                    "fast",
                    result=None,
                    games=5,
                    wins=3,
                    losses=1,
                    draws=1,
                    llr=None,
                    terminations=None,
                    elo=None,
                    elo_lower=None,
                    elo_upper=None,
                    outcome="fail",
                    reasons=["interrupted"],
                )
            ],
        ),
        anchor(
            5,
            milestone=None,
            matches=[
                match(),
                match(
                    "milestone 1",
                    engine=f"lab-engine:{'f' * 40}",
                    wins=10,
                    losses=8,
                    draws=2,
                    elo=34.9,
                    elo_lower=-20.0,
                    elo_upper=90.0,
                ),
            ],
            previous="milestone 1",
        ),
    )

    assert render_report(ledger, TIP, []) == FULL_REPORT


EMPTY_REPORT = """\
lab/main at aaaaaaaaaaaa: no ledger entries yet

Attempts: 0
  accepted  0
  rejected  0
  failed    0
Acceptance rate: n/a

Milestones: none yet

Latest anchor run: none yet

Machine hours: 0.0 (attempts 0.0, anchor runs 0.0)

Warnings: none
"""


def test_an_empty_ledger() -> None:
    assert render_report(Ledger.parse(""), TIP, []) == EMPTY_REPORT


def test_a_milestone_run_is_named_as_such() -> None:
    text = render_report(_ledger(anchor(1, milestone=1)), TIP, [])

    assert "Latest anchor run, 1: lab/main at ffffffffffff, milestone 1\n" in text


def test_a_failed_run_is_named_as_such() -> None:
    failed = match(
        "milestone 1",
        games=3,
        wins=2,
        losses=0,
        draws=1,
        terminations=None,
        elo=None,
        elo_lower=None,
        elo_upper=None,
        outcome="fail",
        reasons=["runner"],
    )
    ledger = _ledger(
        anchor(1, milestone=None, outcome="failed", reasons=["runner"], matches=[match(), failed])
    )

    text = render_report(ledger, TIP, [])

    assert "Latest anchor run, 1: lab/main at ffffffffffff, failed (runner)\n" in text
    assert "  milestone 1    no result after 3 games, W 2 L 0 D 1  (runner)\n" in text
    assert "Milestones: none yet\n" in text


def test_a_run_recorded_without_its_matches() -> None:
    unrecorded = anchor(1, milestone=None, outcome="failed", reasons=["unrecorded"], matches=[])

    text = render_report(_ledger(unrecorded), TIP, [])

    assert "Latest anchor run, 1: lab/main at ffffffffffff, failed (unrecorded)\n\n" in text


def test_breakdowns_list_reasons_by_name() -> None:
    ledger = _ledger(
        attempt(1, engine_tree="1" * 40, verdict="rejected", reasons=["time_losses", "h0"]),
        attempt(2, engine_tree="2" * 40, verdict="rejected", reasons=["engine_crash"]),
        attempt(3, engine_tree="3" * 40, verdict="rejected", reasons=["h0"]),
    )

    text = render_report(ledger, TIP, [])

    assert "  rejected  3  (engine_crash 1, h0 2, time_losses 1)\n" in text
    assert "Acceptance rate: 0% (0 of 3)\n" in text


def test_warnings_are_listed_last() -> None:
    text = render_report(Ledger.parse(""), TIP, ["The first.", "The second."])

    assert text.endswith(
        "Machine hours: 0.0 (attempts 0.0, anchor runs 0.0)\n\n"
        "Warnings:\n  - The first.\n  - The second.\n"
    )


# The harness as the repository lays it out. Each component is a package
# built from its src/, with the dependencies its pyproject.toml pins.
CODE_AND_BUILD_SETTINGS = (
    "sprt-runner/src/sprt_runner/sprt.py",
    "sprt-runner/pyproject.toml",
    "shared/src/shared/lib.py",
    "shared/pyproject.toml",
    "lab/src/lab/verdict.py",
    "lab/pyproject.toml",
    "engines.json",
    "uv.toml",
)
DOCS_AND_TESTS = (
    "sprt-runner/README.md",
    "sprt-runner/tests/test_sprt.py",
    "shared/README.md",
    "shared/tests/test_lib.py",
    "lab/README.md",
    "lab/tests/test_verdict.py",
)


def _lab_repo() -> tuple[FakeRepo, str, str]:
    """main with the engine and the harness, and lab/main as ``lab init`` starts it from main.

    Returns the repository, the checkout's commit, and lab/main's first commit.
    """
    git = FakeRepo()
    head = git.add_commit(
        {
            f"{ENGINE_DIR}/engine.py": "v1\n",
            **{path: f"{path}\n" for path in (*CODE_AND_BUILD_SETTINGS, *DOCS_AND_TESTS)},
            "lab/lab.toml": "[fast]\n",
            "frontend/app.tsx": "ui\n",
        }
    )
    git.head_commit = head
    root = git.commit_subtree(head, ENGINE_DIR, "start")
    git.refs[LAB_MAIN] = git.refs["refs/lab/recorded"] = root
    return git, head, root


def _record(git: FakeRepo, *entries: AttemptEntry | AnchorEntry) -> None:
    """Record ``entries`` on lab/main in turn, as the lab would."""
    for entry in entries:
        if isinstance(entry, AttemptEntry):
            record_attempt(git, entry)
        else:
            record_anchor(git, entry)


def _warnings(git: FakeRepo) -> list[str]:
    section = report_text(git).split("\n\n")[-1]
    if section == "Warnings: none\n":
        return []
    assert section.startswith("Warnings:\n")
    return [line.removeprefix("  - ") for line in section.splitlines()[1:]]


JUDGED = ", so results on either side weren't judged the same way."


class TestWarnings:
    def test_none_for_lab_main_as_lab_init_starts_it(self) -> None:
        git, head, _ = _lab_repo()
        _record(git, attempt(1, harness=head), anchor(2, harness=head))

        assert _warnings(git) == []

    def test_lab_main_holding_more_than_the_engine_and_its_ledger(self) -> None:
        git, _, root = _lab_repo()
        tip = git.add_commit({"engines.json": "[]\n", "notes.md": "n\n"}, [root])
        git.refs[LAB_MAIN] = tip

        assert _warnings(git) == [
            "lab/main holds files besides engines/lab-engine/ and lab/ledger.jsonl: "
            "engines.json, notes.md. lab attempt and lab anchor refuse it.",
            f"lab/main is at {tip[:12]}, but the lab's last record is {root[:12]}: it was "
            "moved by hand. lab attempt and lab anchor refuse it.",
        ]

    def test_a_tip_the_lab_did_not_make(self) -> None:
        git, _, root = _lab_repo()
        tuned = git.add_commit({f"{ENGINE_DIR}/engine.py": "hand-tuned\n"}, [root])
        git.refs[LAB_MAIN] = tuned

        assert _warnings(git) == [
            f"lab/main is at {tuned[:12]}, but the lab's last record is {root[:12]}: it was "
            "moved by hand. lab attempt and lab anchor refuse it."
        ]

    def test_a_record_and_lab_main_both_moved_by_hand(self) -> None:
        git, _, root = _lab_repo()
        tuned = git.add_commit({f"{ENGINE_DIR}/engine.py": "hand-tuned\n"}, [root])
        git.refs[LAB_MAIN] = git.refs["refs/lab/recorded"] = tuned

        (warning,) = _warnings(git)

        assert warning.startswith(f"lab/main's tip, {tuned[:12]}, isn't a commit the lab made")
        assert warning.endswith("lab attempt and lab anchor refuse it.")

    def test_without_the_ref_to_the_labs_last_record(self) -> None:
        git, _, _ = _lab_repo()
        del git.refs["refs/lab/recorded"]

        (warning,) = _warnings(git)

        assert "refs/lab/recorded" in warning
        assert warning.endswith("lab attempt and lab anchor refuse it.")

    def test_a_record_left_for_the_next_command(self) -> None:
        git, _, root = _lab_repo()
        record_attempt(git, attempt(1, verdict="failed", reasons=["unrecorded"], stages=[]))
        git.refs["refs/lab/pending"] = git.refs[LAB_MAIN]
        git.refs[LAB_MAIN] = git.refs["refs/lab/recorded"] = root

        assert _warnings(git) == [
            "refs/lab/pending holds the record of attempt 1 as failed: either it's still "
            "running, or it stopped before it recorded how it ended, and the next lab attempt "
            "or lab anchor puts it on lab/main."
        ]

    def test_a_record_left_that_no_longer_fits(self) -> None:
        git, _, root = _lab_repo()
        record_attempt(git, attempt(1, verdict="failed", reasons=["unrecorded"], stages=[]))
        git.refs["refs/lab/pending"] = git.refs[LAB_MAIN]
        git.refs[LAB_MAIN] = root
        record_attempt(git, attempt(1, verdict="rejected", reasons=["h0"]))

        (warning,) = _warnings(git)

        assert warning.startswith("refs/lab/pending holds the record of attempt 1 as failed, but")
        assert "it doesn't build on the lab's last record" in warning
        assert warning.endswith("lab attempt and lab anchor refuse until it's sorted out.")

    def test_a_pending_ref_at_a_missing_commit(self) -> None:
        git, _, _ = _lab_repo()
        git.refs["refs/lab/pending"] = "0" * 40

        (warning,) = _warnings(git)

        assert warning.startswith("refs/lab/pending holds the record of a lab command as failed")
        assert "it names no commit in this repository" in warning

    def test_a_record_waiting_behind_the_ref_moved_back_alone(self) -> None:
        # Judged against the ref, the record and its rejected ref would look
        # foreign, as if the ledger had been moved back past an attempt.
        git, _, root = _lab_repo()
        record_attempt(git, attempt(1), engine="v2\n")
        tip = git.refs[LAB_MAIN]
        record_attempt(git, attempt(2, verdict="failed", reasons=["unrecorded"], stages=[]))
        git.refs["refs/lab/pending"] = git.refs[LAB_MAIN]
        git.refs["refs/lab/rejected/2"] = root
        git.refs[LAB_MAIN] = tip
        git.refs["refs/lab/recorded"] = root

        moved, pending = _warnings(git)

        assert moved.startswith(f"lab/main is at {tip[:12]}, 1 of the lab's records ahead")
        assert pending == (
            "refs/lab/pending holds the record of attempt 2 as failed: either it's still "
            "running, or it stopped before it recorded how it ended, and once "
            "refs/lab/recorded is moved forward, the next lab attempt or lab anchor puts it on "
            "lab/main."
        )

    def test_lab_main_moved_onto_a_record_left_for_the_next_command(self) -> None:
        git, _, root = _lab_repo()
        record_attempt(git, attempt(1, verdict="failed", reasons=["unrecorded"], stages=[]))
        git.refs["refs/lab/pending"] = git.refs[LAB_MAIN]
        git.refs["refs/lab/recorded"] = root

        assert _warnings(git) == [
            "lab/main was moved onto refs/lab/pending's record of attempt 1 by hand: the next "
            "lab attempt or lab anchor finishes recording it."
        ]

    def test_lab_main_on_a_record_left_pending_without_the_ref_to_the_last_record(self) -> None:
        git, _, _ = _lab_repo()
        record_attempt(git, attempt(1, verdict="failed", reasons=["unrecorded"], stages=[]))
        git.refs["refs/lab/pending"] = git.refs[LAB_MAIN]
        del git.refs["refs/lab/recorded"]

        missing, pending = _warnings(git)

        assert "refs/lab/recorded" in missing
        assert "is missing" in missing
        assert missing.endswith("lab attempt and lab anchor refuse it.")
        assert pending.startswith("refs/lab/pending holds the record of a lab command as failed")
        assert "once refs/lab/recorded is back" in pending

    def test_a_record_waiting_while_lab_main_is_moved(self) -> None:
        # The next command refuses first, so it puts the record on lab/main only once it's back.
        git, _, root = _lab_repo()
        record_attempt(git, attempt(1, verdict="failed", reasons=["unrecorded"], stages=[]))
        git.refs["refs/lab/pending"] = git.refs[LAB_MAIN]
        git.refs["refs/lab/recorded"] = root
        tuned = git.add_commit({f"{ENGINE_DIR}/engine.py": "hand-tuned\n"}, [root])
        git.refs[LAB_MAIN] = tuned

        moved, pending = _warnings(git)

        assert moved.startswith(f"lab/main is at {tuned[:12]}")
        assert pending == (
            "refs/lab/pending holds the record of attempt 1 as failed: either it's still "
            "running, or it stopped before it recorded how it ended, and once lab/main is back "
            "at the lab's last record, the next lab attempt or lab anchor puts it on lab/main."
        )

    def test_the_ref_to_the_last_record_moved_back_alone(self) -> None:
        git, _, root = _lab_repo()
        record_attempt(git, attempt(1), engine="v2\n")
        record_anchor(git, anchor(2))
        record_attempt(git, attempt(3, verdict="rejected", reasons=["h0"]))
        tip = git.refs[LAB_MAIN]
        git.refs["refs/lab/recorded"] = root

        (warning,) = _warnings(git)

        assert warning == (
            f"lab/main is at {tip[:12]}, 3 of the lab's records ahead of refs/lab/recorded, at "
            f"{root[:12]}, which the lab moves with it: the ref was moved back by hand, or those "
            "records were made by hand. lab attempt and lab anchor refuse it."
        )

    def test_a_running_attempts_own_rejected_ref(self) -> None:
        # Written with refs/lab/pending, it's ahead of the ledger until the attempt records.
        git, _, root = _lab_repo()
        record_attempt(git, attempt(1, verdict="failed", reasons=["unrecorded"], stages=[]))
        git.refs["refs/lab/pending"] = git.refs[LAB_MAIN]
        git.refs[LAB_MAIN] = git.refs["refs/lab/recorded"] = root
        git.refs["refs/lab/rejected/1"] = root

        (pending,) = _warnings(git)

        assert pending.startswith("refs/lab/pending holds the record of attempt 1 as failed")

    def test_a_rejected_ref_ahead_of_the_ledger(self) -> None:
        # The lab writes refs/lab/rejected/<id> only as attempt <id> starts.
        git, _, root = _lab_repo()
        record_attempt(git, attempt(1, verdict="rejected", reasons=["h0"]))
        git.refs["refs/lab/rejected/1"] = git.refs["refs/lab/rejected/2"] = root

        assert _warnings(git) == [
            "refs/lab/rejected/2 already exists, though the ledger's next entry is 2: most "
            "likely lab/main and refs/lab/recorded were both moved back past that attempt's "
            "record. lab attempt and lab anchor refuse it."
        ]

    def test_a_dangling_symbolic_pending_ref(self) -> None:
        # git ignores a symbolic ref to nothing when it reads it.
        git, _, _ = _lab_repo()
        git.symbolic.add("refs/lab/pending")

        assert _warnings(git) == [
            "refs/lab/pending is a symbolic ref, which the lab never writes: lab attempt and lab "
            "anchor refuse it until it's deleted (`git symbolic-ref --delete refs/lab/pending`)."
        ]

    @pytest.mark.parametrize("ref", ["refs/heads/lab/main", "refs/lab/recorded"])
    def test_a_symbolic_lab_ref(self, ref: str) -> None:
        git, _, _ = _lab_repo()
        git.symbolic.add(ref)

        (warning,) = _warnings(git)

        assert "is a symbolic ref, which the lab never writes" in warning
        assert warning.endswith("lab attempt and lab anchor refuse it.")

    def test_a_pending_ref_at_the_last_record_with_lab_main_moved_off_it(self) -> None:
        git, _, root = _lab_repo()
        git.refs["refs/lab/pending"] = root
        tuned = git.add_commit({f"{ENGINE_DIR}/engine.py": "hand-tuned\n"}, [root])
        git.refs[LAB_MAIN] = tuned

        assert _warnings(git) == [
            f"lab/main is at {tuned[:12]}, but the lab's last record is {root[:12]}: it was "
            "moved by hand. lab attempt and lab anchor refuse it.",
            f"refs/lab/pending points at the lab's last record, {root[:12]}, which already "
            "records it: once lab/main is back there, the next lab attempt or lab anchor "
            "clears it.",
        ]

    def test_lab_main_moved_with_a_symbolic_pending_ref_to_it(self) -> None:
        # git reads the ref through to lab/main's tip, but there's no record to finish.
        git, _, root = _lab_repo()
        tuned = git.add_commit({f"{ENGINE_DIR}/engine.py": "hand-tuned\n"}, [root])
        git.refs[LAB_MAIN] = git.refs["refs/lab/pending"] = tuned
        git.symbolic.add("refs/lab/pending")

        moved, pending = _warnings(git)

        assert moved == (
            f"lab/main is at {tuned[:12]}, but the lab's last record is {root[:12]}: it was "
            "moved by hand. lab attempt and lab anchor refuse it."
        )
        assert pending.startswith("refs/lab/pending is a symbolic ref")

    def test_a_pending_ref_at_lab_mains_tip(self) -> None:
        git, _, root = _lab_repo()
        git.refs["refs/lab/pending"] = root

        assert _warnings(git) == [
            "refs/lab/pending points at lab/main's tip, which already records it: the next lab "
            "attempt or lab anchor clears it."
        ]

    def test_an_engine_in_the_checkout_the_lab_never_saw(self) -> None:
        git, head, _ = _lab_repo()
        git.head_commit = git.add_commit({f"{ENGINE_DIR}/engine.py": "fixed on main\n"}, [head])
        tree = git.tree(git.head_commit, ENGINE_DIR)
        assert tree is not None

        assert _warnings(git) == [
            f"The checkout's {ENGINE_DIR}/ (tree {tree[:12]}) has never been on lab/main, so "
            "the lab hasn't accepted it. To bring a change made there into the lab, make it a "
            "candidate for `lab attempt`."
        ]

    def test_an_older_lab_main_version_in_the_checkout_is_known(self) -> None:
        git, _, _ = _lab_repo()
        record_attempt(git, attempt(1), engine="v2\n")

        assert _warnings(git) == []

    def test_an_engine_the_lab_rejected_is_still_flagged(self) -> None:
        git, head, _ = _lab_repo()
        git.head_commit = git.add_commit({f"{ENGINE_DIR}/engine.py": "tried\n"}, [head])
        tree = git.tree(git.head_commit, ENGINE_DIR)
        record_attempt(git, attempt(1, verdict="rejected", reasons=["h0"]), engine="tried\n")

        assert tree is not None
        assert _warnings(git) == [
            f"The checkout's {ENGINE_DIR}/ (tree {tree[:12]}) has never been on lab/main: "
            "attempt 1 tested the same code, with the verdict rejected, so it can't be "
            "attempted again as it is."
        ]

    def test_an_engine_whose_attempt_failed_is_flagged_too(self) -> None:
        git, head, _ = _lab_repo()
        git.head_commit = git.add_commit({f"{ENGINE_DIR}/engine.py": "cut short\n"}, [head])
        failed = attempt(1, verdict="failed", reasons=["interrupted"])
        record_attempt(git, failed, engine="cut short\n")

        (warning,) = _warnings(git)

        assert "attempt 1 tested the same code, with the verdict failed" in warning

    def test_a_checkout_without_the_engine_has_nothing_to_compare(self) -> None:
        git, head, _ = _lab_repo()
        git.head_commit = git.add_commit({f"{ENGINE_DIR}/engine.py": None}, [head])

        assert _warnings(git) == []

    @pytest.mark.parametrize(
        "path",
        [
            *CODE_AND_BUILD_SETTINGS,
            "lab/src/lab/new.py",
            "lab/src/lab/notes.md",
            "lab/src/lab/tests/test_rules.py",
            # Anything else counts too, as a list of what a command reads
            # could miss something: the runner, run from the repository
            # root, would import a shared/__init__.py instead of shared/src/.
            "shared/__init__.py",
            "sprt-runner/.python-version",
            "lab/scripts/calibrate.py",
            "lab/tests.py",
            "sprt-runner/lab.toml",
            # A name that isn't UTF-8, as git gives it.
            "lab/src/lab/caf�.py",
        ],
    )
    def test_a_harness_change_between_entries(self, path: str) -> None:
        git, head, _ = _lab_repo()
        later = git.add_commit({path: "changed\n"}, [head])
        _record(git, anchor(1, harness=head), attempt(2, harness=later))

        assert _warnings(git) == [f"The harness changed between entry 1 and entry 2{JUDGED}"]

    @pytest.mark.parametrize(
        "path", [*DOCS_AND_TESTS, "lab/CALIBRATION.md", "lab/docs/notes.md", "lab/caf�.md"]
    )
    def test_a_change_to_docs_or_tests_alone_is_not_a_harness_change(self, path: str) -> None:
        # No command runs or reads them, so results on either side were judged the same way.
        git, head, _ = _lab_repo()
        later = git.add_commit({path: "changed\n"}, [head])
        _record(git, anchor(1, harness=head), attempt(2, harness=later))

        assert _warnings(git) == []

    def test_a_harness_directory_git_lists_as_one_path(self) -> None:
        # A submodule or a symlink where the directory was: a new commit of it,
        # or a new target, changes only its own path.
        git, head, _ = _lab_repo()
        inside = [path for path in git.files(head) if path.startswith("shared/")]
        first = git.add_commit({**dict.fromkeys(inside), "shared": "a commit\n"}, [head])
        later = git.add_commit({"shared": "another commit\n"}, [first])
        _record(git, attempt(1, harness=first), attempt(2, harness=later))

        assert _warnings(git) == [f"The harness changed between entry 1 and entry 2{JUDGED}"]

    def test_a_git_failure_comparing_harnesses_isnt_taken_for_a_change(self) -> None:
        # The warning would be false if nothing that counts had changed.
        git, head, _ = _lab_repo()
        later = git.add_commit({"lab/README.md": "changed\n"}, [head])
        _record(git, attempt(1, harness=head), attempt(2, harness=later))
        real = git.changed_paths

        def diff_fails(old: str, new: str, paths: Sequence[str] = ()) -> list[str]:
            if (old, new) == (head, later):
                raise GitError("git diff failed (128): fatal: unable to read tree")
            return real(old, new, paths)

        git.changed_paths = diff_fails  # type: ignore[method-assign]

        with pytest.raises(GitError):
            report_text(git)

    def test_docs_changed_with_anything_else_is_a_harness_change(self) -> None:
        git, head, _ = _lab_repo()
        later = git.add_commit(
            {"lab/README.md": "changed\n", "lab/src/lab/verdict.py": "changed\n"}, [head]
        )
        _record(git, attempt(1, harness=head), attempt(2, harness=later))

        assert _warnings(git) == [f"The harness changed between entry 1 and entry 2{JUDGED}"]

    def test_lab_toml_counts_as_the_config_alone(self) -> None:
        # Each entry records the SHA-256 of the config it ran with, which
        # --config can take from elsewhere.
        git, head, _ = _lab_repo()
        later = git.add_commit({"lab/lab.toml": "[confirm]\n"}, [head])
        _record(git, attempt(1, harness=head), attempt(2, harness=later, config_sha256="c1" * 32))

        assert _warnings(git) == [f"The config changed between entry 1 and entry 2{JUDGED}"]

    # The book is compared by the SHA-256 each entry records instead.
    @pytest.mark.parametrize(
        "path", ["frontend/app.tsx", "books/test.epd", "README.md", "Makefile"]
    )
    def test_new_commits_that_leave_the_harness_alone(self, path: str) -> None:
        git, head, _ = _lab_repo()
        later = git.add_commit({path: "changed\n"}, [head])
        _record(git, attempt(1, harness=head), attempt(2, harness=later), anchor(3, harness=later))

        assert _warnings(git) == []

    def test_book_and_config_changes(self) -> None:
        git, head, _ = _lab_repo()
        _record(
            git,
            attempt(1, harness=head),
            attempt(2, harness=head, book_sha256="f" * 64),
            attempt(3, harness=head, book_sha256="f" * 64, config_sha256="c1" * 32),
        )

        assert _warnings(git) == [
            f"The book changed between entry 1 and entry 2{JUDGED}",
            f"The config changed between entry 2 and entry 3{JUDGED}",
        ]

    def test_everything_changing_at_once(self) -> None:
        git, head, _ = _lab_repo()
        later = git.add_commit({"shared/src/shared/lib.py": "changed\n"}, [head])
        _record(
            git,
            attempt(1, harness=head),
            attempt(2, harness=later, book_sha256="f" * 64, config_sha256="c1" * 32),
        )

        assert _warnings(git) == [
            f"The harness, the book and the config changed between entry 1 and entry 2{JUDGED}"
        ]

    def test_two_different_missing_harness_commits_count_as_a_change(self) -> None:
        # Neither can be compared, so the warning errs on the side of saying so.
        git, _, _ = _lab_repo()
        _record(git, attempt(1, harness="0" * 40), attempt(2, harness="1" * 40))

        assert _warnings(git) == [f"The harness changed between entry 1 and entry 2{JUDGED}"]

    @pytest.mark.parametrize("missing", ["before", "after"])
    def test_a_harness_commit_missing_from_the_repository_counts_as_a_change(
        self, missing: str
    ) -> None:
        git, head, _ = _lab_repo()
        harnesses = ("0" * 40, head) if missing == "before" else (head, "0" * 40)
        _record(git, attempt(1, harness=harnesses[0]), attempt(2, harness=harnesses[1]))

        assert _warnings(git) == [f"The harness changed between entry 1 and entry 2{JUDGED}"]


class TestReportText:
    def test_reads_lab_main(self) -> None:
        git, _, _ = _lab_repo()
        record_attempt(git, attempt(1), engine="v1\n")
        tip = git.refs[LAB_MAIN]
        ledger = Ledger.parse(git.read_file(tip, LEDGER_PATH) or "")

        assert report_text(git) == render_report(ledger, tip, [])

    def test_refuses_without_lab_main(self) -> None:
        with pytest.raises(Refused) as caught:
            report_text(FakeRepo())

        assert caught.value.check == "lab-main"

    def test_refuses_a_symbolic_lab_main_to_nothing(self) -> None:
        git, _, _ = _lab_repo()
        del git.refs[LAB_MAIN]
        git.symbolic.add(LAB_MAIN)

        with pytest.raises(Refused) as caught:
            report_text(git)

        assert caught.value.check == "lab-main"
        assert "symbolic" in caught.value.message

    def test_refuses_a_corrupt_ledger(self) -> None:
        git = FakeRepo()
        git.refs["refs/heads/lab/main"] = git.add_commit({"lab/ledger.jsonl": "{\n"})

        with pytest.raises(Refused) as caught:
            report_text(git)

        assert caught.value.check == "ledger"
