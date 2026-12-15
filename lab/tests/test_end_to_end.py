"""End-to-end tests: the real ``lab`` command, real git, and the real SPRT runner.

Each test builds a throwaway repository under ``tmp_path`` holding a scripted
UCI engine (``uci_engine.py``), registered as both ``lab-engine`` and
``random-engine``, and a one-position book. Its
``sprt-runner/.venv/bin/python`` is a shim that runs this checkout's own
runner, so the lab drives the real runner CLI and reads its real JSON lines.
``lab init`` starts lab/main from it, holding only the engine, so the runner
builds every lab/main version with the repository's own ``engines.json``.

A commit makes the engine stronger or weaker by changing its ``mode`` file:
``slow`` loses on time at its first move, ``fast`` never does. So SPRTs end
in a few seconds with a known result. Candidates are built with plumbing, so
the checkout never leaves ``main``.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import re
import select
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from importlib.machinery import EXTENSION_SUFFIXES
from pathlib import Path
from typing import Any

import chess
import pytest
from lab.cli import app
from lab.ledger import Ledger
from typer.testing import CliRunner

from tests.entries import attempt as attempt_entry
from tests.helpers import toml_dumps
from tests.repos import commit_files, commit_on, git, init_repo

pytestmark = pytest.mark.integration

CHECKOUT = Path(__file__).resolve().parents[2]
RUNNER_PYTHON = CHECKOUT / "sprt-runner" / ".venv" / "bin" / "python"
ENGINE_SOURCE = Path(__file__).with_name("uci_engine.py")
ENGINES = ("engines/lab-engine", "engines/random-engine")
SHORT_CLOCK = "wtime=300,btime=300,winc=0,binc=0"

CONFIG: dict[str, Any] = {
    "concurrency": 2,
    "book": "books/test.epd",
    "correctness": {"commands": [[sys.executable, "-c", "pass"]], "timeout_minutes": 2},
    "fast": {
        "tc": SHORT_CLOCK,
        "elo0": 0.0,
        "elo1": 400.0,
        "alpha": 0.05,
        "beta": 0.05,
        "max_games": 60,
        "max_time_losses": 1000,
        "timeout_minutes": 4,
    },
    "confirm": {
        "tc": SHORT_CLOCK,
        "elo0": 0.0,
        "elo1": 400.0,
        "alpha": 0.05,
        "beta": 0.05,
        "max_games": 60,
        "max_time_losses": 1000,
        "timeout_minutes": 4,
    },
    "anchor": {"tc": SHORT_CLOCK, "games": 6, "max_time_losses": 1000, "timeout_minutes": 4},
}


@dataclass
class LabRepo:
    """A throwaway repository the lab can run in.

    Attributes:
        root: Its top-level directory, checked out on ``main``.
        main: main's commit, which is the harness.
        base: lab/main's first commit, as ``lab init`` made it from ``main``.
        config: The lab's config.
    """

    root: Path
    main: str
    base: str
    config: Path

    def lab_main(self) -> str:
        return git(self.root, "rev-parse", "refs/heads/lab/main").strip()

    def commit_mode(self, mode: str, parent: str, engine: str = "engines/lab-engine") -> str:
        """Make a commit on ``parent`` that sets an engine's mode, without moving any branch."""
        return commit_on(self.root, parent, {f"{engine}/mode": f"{mode}\n"}, f"{engine} {mode}")

    def move_lab_main(self, commit: str) -> None:
        git(self.root, "update-ref", "refs/heads/lab/main", commit)

    def accept(self, mode: str) -> str:
        """Bring an engine mode onto lab/main as an accepted attempt, recorded as the lab would.

        The lab builds only on its own commits, so a test that needs lab/main
        at another engine records it the way ``lab attempt`` does, without
        playing the SPRTs: the candidate, then a commit adding its ledger
        line. Returns lab/main's new tip.
        """
        tip = self.lab_main()
        candidate = self.commit_mode(mode, tip)
        has_ledger = git(self.root, "ls-tree", tip, "--", "lab/ledger.jsonl").strip()
        ledger = Ledger.parse(
            git(self.root, "show", f"{tip}:lab/ledger.jsonl") if has_ledger else ""
        )
        entry = attempt_entry(
            base=tip,
            candidate=candidate,
            engine_tree=git(self.root, "rev-parse", f"{candidate}:engines/lab-engine").strip(),
            harness=self.main,
            book_sha256=hashlib.sha256((self.root / "books" / "test.epd").read_bytes()).hexdigest(),
            config_sha256=hashlib.sha256(self.config.read_bytes()).hexdigest(),
        ).model_copy(update={"id": ledger.next_id()})
        recorded = commit_on(
            self.root, candidate, {"lab/ledger.jsonl": ledger.append(entry)}, "record it"
        )
        self.move_lab_main(recorded)
        git(self.root, "update-ref", "refs/lab/recorded", recorded)
        return recorded

    def ledger(self) -> list[dict[str, Any]]:
        text = git(self.root, "show", "refs/heads/lab/main:lab/ledger.jsonl")
        return [json.loads(line) for line in text.splitlines()]


@pytest.fixture
def lab_repo(tmp_path: Path) -> LabRepo:
    if not RUNNER_PYTHON.exists():
        pytest.skip("the runner's venv isn't built: run make setup")
    root = init_repo(tmp_path / "repo")
    script = f"#!{sys.executable}\n{ENGINE_SOURCE.read_text()}"
    registry = [
        {"id": "lab-engine", "name": "Lab", "dir": ENGINES[0], "build": None, "run": "engine.py"},
        {"id": "random-engine", "name": "R", "dir": ENGINES[1], "build": None, "run": "engine.py"},
    ]
    files = {
        ".gitignore": ".venv/\n.worktrees/\n",
        "engines.json": json.dumps(registry, indent=2) + "\n",
        "books/test.epd": f"{chess.STARTING_FEN}\n",
        "sprt-runner/README.md": "the runner\n",
        "shared/README.md": "the shared library\n",
    }
    for engine in ENGINES:
        files[f"{engine}/engine.py"] = script
        files[f"{engine}/mode"] = "slow\n"
    executable = frozenset(f"{engine}/engine.py" for engine in ENGINES)
    main = commit_files(root, files, "baseline", executable=executable)
    shim = root / "sprt-runner" / ".venv" / "bin" / "python"
    shim.parent.mkdir(parents=True)
    shim.write_text(f'#!/bin/sh\nexec "{RUNNER_PYTHON}" "$@"\n')
    shim.chmod(0o755)
    code, printed = _cli("init", "--repo", str(root))
    assert (code, printed["outcome"]) == (0, "created"), printed
    base = git(root, "rev-parse", "refs/heads/lab/main").strip()
    config = tmp_path / "lab.toml"
    config.write_text(toml_dumps(CONFIG))
    return LabRepo(root, main, base, config)


def _cli(*argv: str) -> tuple[int, dict[str, Any]]:
    result = CliRunner().invoke(app, list(argv), catch_exceptions=False)
    return result.exit_code, json.loads(result.stdout)


def _attempt(repo: LabRepo, base: str, candidate: str, *config: str) -> tuple[int, dict[str, Any]]:
    return _cli(
        "attempt",
        *("--repo", str(repo.root)),
        *("--config", config[0] if config else str(repo.config)),
        *("--base", base),
        *("--candidate", candidate),
        *("--hypothesis", "Move faster"),
    )


def _assert_clean(repo: LabRepo) -> None:
    """The checkout and its worktrees are as they were: the lab changed only refs."""
    assert git(repo.root, "status", "--porcelain") == ""
    assert git(repo.root, "rev-parse", "--abbrev-ref", "HEAD").strip() == "main"
    assert git(repo.root, "worktree", "list", "--porcelain").count("worktree ") == 1
    assert not any((repo.root / ".worktrees").glob("*"))


class TestAttempt:
    def test_a_failed_build_shows_the_runners_log(
        self, lab_repo: LabRepo, caplog: pytest.LogCaptureFixture
    ) -> None:
        # The runner's error line says its log has the build's output, and the
        # lab keeps that log only while the run lasts, so it relays it.
        caplog.set_level(logging.INFO, logger="lab")
        registry = json.loads((lab_repo.root / "engines.json").read_text())
        assert registry[0]["id"] == "lab-engine"
        registry[0]["build"] = "if [ -f broken ]; then echo 'the build broke here'; exit 1; fi"
        commit_files(lab_repo.root, {"engines.json": json.dumps(registry) + "\n"}, "builds")
        broken = {"engines/lab-engine/broken": "x\n"}
        candidate = commit_on(lab_repo.root, lab_repo.base, broken, "broken")

        code, printed = _attempt(lab_repo, lab_repo.base, candidate)

        assert (code, printed["outcome"]) == (5, "failed"), printed
        assert "failed to build (exit 1): the runner's log has its output" in printed["message"]
        assert "stdout: the build broke here" in caplog.text

    def test_accepts_a_stronger_candidate(self, lab_repo: LabRepo) -> None:
        candidate = lab_repo.commit_mode("fast", lab_repo.base)

        code, printed = _attempt(lab_repo, lab_repo.base, candidate)

        assert code == 0, printed
        assert printed["outcome"] == "accepted"
        (entry,) = lab_repo.ledger()
        assert entry == printed["entry"]
        assert entry["config_sha256"] == hashlib.sha256(lab_repo.config.read_bytes()).hexdigest()
        assert (entry["verdict"], entry["base"], entry["candidate"]) == (
            "accepted",
            lab_repo.base,
            candidate,
        )
        assert (
            entry["engine_tree"]
            == git(lab_repo.root, "rev-parse", f"{candidate}:engines/lab-engine").strip()
        )
        assert entry["harness"] == lab_repo.main
        fast, confirm = entry["stages"]
        assert (fast["result"], confirm["result"]) == ("H1", "H1")
        assert fast["losses"] == 0
        assert isinstance(fast["seed"], int)
        assert fast["terminations"]["timeout"] == fast["games"]
        tip = lab_repo.lab_main()
        assert git(lab_repo.root, "rev-parse", f"{tip}^").strip() == candidate
        assert git(lab_repo.root, "diff", "--name-only", candidate, tip).split() == [
            "lab/ledger.jsonl"
        ]
        # lab/main holds no engines.json: the runner built both versions with main's.
        on_lab_main = git(lab_repo.root, "ls-tree", "-r", "--name-only", tip).split()
        assert sorted(on_lab_main) == [
            "engines/lab-engine/engine.py",
            "engines/lab-engine/mode",
            "lab/ledger.jsonl",
        ]
        _assert_clean(lab_repo)

    def test_rejects_a_weaker_candidate_and_refuses_a_retry(self, lab_repo: LabRepo) -> None:
        strong = lab_repo.accept("fast")
        weak = lab_repo.commit_mode("slow", strong)

        code, printed = _attempt(lab_repo, strong, weak)

        assert code == 4, printed
        assert printed["outcome"] == "rejected"
        assert printed["entry"]["reasons"] == ["h0"]
        assert git(lab_repo.root, "rev-parse", "refs/lab/rejected/2").strip() == weak
        tip = lab_repo.lab_main()
        assert git(lab_repo.root, "rev-parse", f"{tip}^").strip() == strong
        _assert_clean(lab_repo)

        again = lab_repo.commit_mode("slow", tip)
        code, printed = _attempt(lab_repo, tip, again)

        assert (code, printed["outcome"], printed["check"]) == (3, "refused", "retry")
        assert lab_repo.lab_main() == tip

    def test_refuses_a_rename_into_the_engine(self, lab_repo: LabRepo) -> None:
        # The only file outside the engine on lab/main is the ledger.
        tip = lab_repo.accept("fast")
        candidate = commit_on(
            lab_repo.root,
            tip,
            {
                "lab/ledger.jsonl": None,
                "engines/lab-engine/ledger.jsonl": git(
                    lab_repo.root, "show", f"{tip}:lab/ledger.jsonl"
                ),
            },
            "move the ledger into the engine",
        )

        code, printed = _attempt(lab_repo, tip, candidate)

        assert (code, printed["check"]) == (3, "scope")
        assert "lab/ledger.jsonl" in printed["message"]
        assert lab_repo.lab_main() == tip

    def test_failing_checks_refuse_the_attempt(self, lab_repo: LabRepo, tmp_path: Path) -> None:
        failing = dict(CONFIG)
        failing["correctness"] = {
            "commands": [
                [sys.executable, "-c", "print(1 + 2, 'tests failed'); raise SystemExit(1)"]
            ],
            "timeout_minutes": 2,
        }
        config = tmp_path / "failing.toml"
        config.write_text(toml_dumps(failing))
        candidate = lab_repo.commit_mode("fast", lab_repo.base)

        code, printed = _attempt(lab_repo, lab_repo.base, candidate, str(config))

        assert (code, printed["check"]) == (3, "correctness")
        assert printed["message"].endswith("` exited 1: 3 tests failed")
        assert lab_repo.lab_main() == lab_repo.base
        _assert_clean(lab_repo)

    @pytest.mark.parametrize(
        ("planted", "ignored", "pythonpath"),
        [
            # Outside the harness paths, which are all the checks look at.
            pytest.param("sprt_runner/__init__.py", False, None, id="root-sprt_runner"),
            # In the harness, but ignored, as the repository's .gitignore
            # ignores an __init__.pyc or a .so there, so git status can't see it.
            pytest.param("shared/__init__.py", True, None, id="ignored-shared-init"),
            # A PYTHONPATH the lab runs with, which puts the root back: "." is
            # the runner's working directory, and so is an empty entry.
            pytest.param("sprt_runner/__init__.py", False, ".", id="pythonpath-dot"),
            pytest.param("sprt_runner/__init__.py", False, os.pathsep, id="pythonpath-empty"),
        ],
    )
    def test_the_runner_imports_nothing_from_the_repository_root(
        self,
        lab_repo: LabRepo,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        planted: str,
        ignored: bool,
        pythonpath: str | None,
    ) -> None:
        # The runner starts from the repository root, which python -m puts
        # first on its import path, ahead of the runner's own packages, and a
        # PYTHONPATH can put it back. The harness checks pass with either
        # file, so only -I keeps it out. PYTHONSAFEPATH does what -P does, and
        # the runner gets the lab's environment, so it would hide a missing
        # flag where no PYTHONPATH puts the root back.
        monkeypatch.delenv("PYTHONSAFEPATH", raising=False)
        if pythonpath is None:
            monkeypatch.delenv("PYTHONPATH", raising=False)
        else:
            monkeypatch.setenv("PYTHONPATH", pythonpath)
        imported = tmp_path / "imported"
        path = lab_repo.root / planted
        path.parent.mkdir(exist_ok=True)
        path.write_text(f"open({str(imported)!r}, 'a').write(__file__ + '\\n')\n")
        if ignored:
            exclude = lab_repo.root / ".git" / "info" / "exclude"
            exclude.parent.mkdir(exist_ok=True)
            exclude.write_text(f"/{planted}\n")
        candidate = lab_repo.commit_mode("fast", lab_repo.base)

        code, printed = _attempt(lab_repo, lab_repo.base, candidate)

        assert not imported.exists(), f"the runner imported {imported.read_text()}"
        assert (code, printed["outcome"]) == (0, "accepted"), printed

    def test_refuses_a_compiled_file_git_ignores_in_the_harness(self, lab_repo: LabRepo) -> None:
        # As a build in place leaves one: Python would import it ahead of the
        # uci_client.py beside it, and git status doesn't show it, as the
        # repository's .gitignore ignores *.so.
        exclude = lab_repo.root / ".git" / "info" / "exclude"
        exclude.parent.mkdir(exist_ok=True)
        exclude.write_text("*.so\n")
        compiled = f"shared/src/shared/uci_client{EXTENSION_SUFFIXES[0]}"
        (lab_repo.root / compiled).parent.mkdir(parents=True)
        (lab_repo.root / compiled).write_bytes(b"compiled")
        candidate = lab_repo.commit_mode("fast", lab_repo.base)

        code, printed = _attempt(lab_repo, lab_repo.base, candidate)

        assert (code, printed.get("check")) == (3, "harness"), printed
        assert compiled in printed["message"]
        assert lab_repo.lab_main() == lab_repo.base


class TestAnchorAndReport:
    def test_freezes_a_milestone_then_reports_it(self, lab_repo: LabRepo) -> None:
        lab_repo.accept("fast")

        code, printed = _cli(
            "anchor", "--repo", str(lab_repo.root), "--config", str(lab_repo.config)
        )

        assert code == 0, printed
        assert printed["outcome"] == "milestone"
        _, entry = lab_repo.ledger()
        assert entry["milestone"] == 1
        (match,) = entry["matches"]
        assert match["opponent"] == "random-engine"
        assert match["engine"] == f"random-engine:{lab_repo.main}"
        assert (match["games"], match["wins"]) == (6, 6)
        _assert_clean(lab_repo)

        result = CliRunner().invoke(app, ["report", "--repo", str(lab_repo.root)])

        assert result.exit_code == 0
        assert "Milestones:\n  1  " in result.stdout
        assert "Latest anchor run, 2: lab/main at " in result.stdout
        assert result.stdout.endswith("\n\nWarnings: none\n")

    def test_logs_an_attempt_and_how_to_see_its_change(self, lab_repo: LabRepo) -> None:
        tip = lab_repo.accept("fast")

        result = CliRunner().invoke(app, ["log", "--repo", str(lab_repo.root)])

        assert result.exit_code == 0
        assert f" from the ledger on lab/main at `{tip[:12]}`" in result.stdout
        assert "\n| 1 | engines/lab-engine fast | accepted | +70.4 " in result.stdout
        assert "\n## 1. engines/lab-engine fast: accepted\n" in result.stdout
        (changed,) = re.findall(r"^- \*\*Changed:\*\* mode \(`git (.*)`\)$", result.stdout, re.M)
        assert "\n-slow\n+fast\n" in git(lab_repo.root, *changed.split())

    def test_plays_past_a_worktree_an_older_runner_left_where_it_built(
        self, lab_repo: LabRepo
    ) -> None:
        # Older runners built at .worktrees/<commit>, and git keeps a worktree
        # deleted by hand until `git worktree prune`. Each run now checks its
        # commits out in new directories of its own, so it's no one's concern.
        lab_repo.accept("fast")
        there = lab_repo.root / ".worktrees" / lab_repo.main
        git(lab_repo.root, "worktree", "add", "-q", "--detach", str(there), lab_repo.main)
        shutil.rmtree(there)

        code, printed = _cli(
            "anchor", "--repo", str(lab_repo.root), "--config", str(lab_repo.config)
        )

        assert (code, printed["outcome"]) == (0, "milestone"), printed
        listed = git(lab_repo.root, "worktree", "list", "--porcelain")
        assert (listed.count("worktree "), listed.count("prunable")) == (2, 1)
        assert not any((lab_repo.root / ".worktrees").glob("*"))


class TestInit:
    def test_starts_lab_main_with_only_the_checkouts_engine(self, tmp_path: Path) -> None:
        root = init_repo(tmp_path / "repo")
        main = commit_files(
            root,
            {"engines/lab-engine/engine.py": "v1\n", "engines.json": "[]\n", "shared/x.py": "x\n"},
            "main",
            executable=frozenset({"engines/lab-engine/engine.py"}),
        )

        code, printed = _cli("init", "--repo", str(root))

        assert (code, printed["outcome"], printed["entry"]) == (0, "created", None)
        tip = git(root, "rev-parse", "refs/heads/lab/main").strip()
        assert git(root, "rev-parse", "refs/lab/recorded").strip() == tip
        assert git(root, "rev-list", "--parents", "-n", "1", tip).split() == [tip]
        assert git(root, "ls-tree", "-r", tip).split() == [
            "100755",
            "blob",
            git(root, "rev-parse", f"{main}:engines/lab-engine/engine.py").strip(),
            "engines/lab-engine/engine.py",
        ]
        assert main in git(root, "log", "-1", "--format=%B", tip)
        assert git(root, "status", "--porcelain") == ""
        assert git(root, "rev-parse", "--abbrev-ref", "HEAD").strip() == "main"

        code, printed = _cli("init", "--repo", str(root))

        assert (code, printed["check"]) == (3, "lab-main")
        assert git(root, "rev-parse", "refs/heads/lab/main").strip() == tip

    def test_takes_the_repository_named_in_another_letter_case(self, tmp_path: Path) -> None:
        root = init_repo(tmp_path / "CaseRepo")
        commit_files(root, {"engines/lab-engine/engine.py": "v1\n"}, "main")
        other_case = tmp_path / "caserepo"
        if not other_case.exists():
            pytest.skip("this filesystem tells letter cases apart")

        code, printed = _cli("init", "--repo", str(other_case))

        assert (code, printed["outcome"]) == (0, "created"), printed
        assert git(root, "rev-parse", "--verify", "--quiet", "refs/heads/lab/main").strip()

    def test_takes_a_repository_whose_folder_name_ends_in_a_space(self, tmp_path: Path) -> None:
        root = init_repo(tmp_path / "trail ")
        commit_files(root, {"engines/lab-engine/engine.py": "v1\n"}, "main")

        code, printed = _cli("init", "--repo", str(root))

        assert (code, printed["outcome"]) == (0, "created"), printed
        assert git(root, "rev-parse", "--verify", "--quiet", "refs/heads/lab/main").strip()

    def test_refuses_while_lab_main_is_checked_out_unborn(self, tmp_path: Path) -> None:
        root = init_repo(tmp_path / "repo")
        commit_files(root, {"engines/lab-engine/engine.py": "v1\n"}, "main")
        side = tmp_path / "side"
        git(root, "worktree", "add", "-q", "--detach", str(side))
        git(side, "checkout", "-q", "--orphan", "lab/main")

        code, printed = _cli("init", "--repo", str(root))

        assert (code, printed["check"]) == (3, "checked-out")
        assert git(side, "status", "--porcelain") != ""
        assert "refs/heads/lab/main" not in git(root, "for-each-ref", "--format=%(refname)")

    def test_the_engine_ignores_its_build_files_on_lab_main(self, tmp_path: Path) -> None:
        # lab/main has no root .gitignore, so the engine's own must keep a
        # candidate's build files out of it, and out of main through a PR.
        root = init_repo(tmp_path / "repo")
        ignore = (CHECKOUT / "engines" / "lab-engine" / ".gitignore").read_text()
        commit_files(
            root,
            {"engines/lab-engine/engine.py": "v1\n", "engines/lab-engine/.gitignore": ignore},
            "main",
        )
        assert _cli("init", "--repo", str(root))[0] == 0
        candidate = tmp_path / "candidate"
        git(root, "worktree", "add", "-q", "--detach", str(candidate), "lab/main")
        engine = candidate / "engines" / "lab-engine"
        for name in (
            "uv.lock",
            ".coverage",
            "src/lab_engine/__pycache__/search.cpython-313.pyc",
            "tests/__pycache__/test_search.cpython-313-pytest-9.0.2.pyc",
            ".pytest_cache/v/cache/nodeids",
            ".venv/bin/python",
            ".coverage.host.123.456",
            ".DS_Store",
            "src/lab_engine/.DS_Store",
        ):
            (engine / name).parent.mkdir(parents=True, exist_ok=True)
            (engine / name).write_text("x\n")

        # Without the user's global excludes, so only the engine's own file counts.
        status = ("-c", "core.excludesFile=/dev/null", "status", "--porcelain", "-uall")
        assert git(candidate, *status) == ""


class TestRefusals:
    def test_a_lab_main_moved_onto_main_by_hand(self, lab_repo: LabRepo) -> None:
        # As `git branch -f lab/main main` leaves it: moving it back keeps the ledger.
        started = lab_repo.lab_main()
        lab_repo.move_lab_main(lab_repo.main)
        candidate = lab_repo.commit_mode("fast", lab_repo.main)

        code, printed = _attempt(lab_repo, lab_repo.main, candidate)

        assert (code, printed["check"]) == (3, "tip")
        advice = f"git update-ref refs/heads/lab/main {started} {lab_repo.main}"
        assert f"`{advice}`" in printed["message"]
        assert lab_repo.lab_main() == lab_repo.main
        git(lab_repo.root, *advice.split()[1:])
        assert lab_repo.lab_main() == started

    def test_a_lab_main_moved_onto_main_with_its_ref_to_the_last_record(
        self, lab_repo: LabRepo
    ) -> None:
        # Both refs moved by hand: the lab's own commits hold only the engine.
        lab_repo.move_lab_main(lab_repo.main)
        git(lab_repo.root, "update-ref", "refs/lab/recorded", lab_repo.main)
        candidate = lab_repo.commit_mode("fast", lab_repo.main)

        code, printed = _attempt(lab_repo, lab_repo.main, candidate)

        assert (code, printed["check"]) == (3, "layout")
        assert "engines.json" in printed["message"]
        assert "git log -g" in printed["message"]
        assert lab_repo.lab_main() == lab_repo.main

    def test_a_directory_that_is_not_a_repository(self, tmp_path: Path) -> None:
        plain = tmp_path / "plain"
        plain.mkdir()

        code, printed = _cli("anchor", "--repo", str(plain))

        assert (code, printed["check"]) == (3, "repo")

    def test_a_subdirectory_of_the_repository(self, lab_repo: LabRepo) -> None:
        code, printed = _cli("anchor", "--repo", str(lab_repo.root / "engines"))

        assert (code, printed["check"]) == (3, "repo")
        assert "top-level" in printed["message"]

    def test_a_missing_config(self, lab_repo: LabRepo) -> None:
        code, printed = _cli("anchor", "--repo", str(lab_repo.root))

        assert (code, printed["check"]) == (3, "config")
        assert "lab/lab.toml" in printed["message"]


def _session_members(sid: int) -> list[int]:
    out = subprocess.run(
        ["ps", "-A", "-o", "pid="], capture_output=True, text=True, timeout=10, check=True
    ).stdout
    members: list[int] = []
    for word in out.split():
        with contextlib.suppress(OSError):
            if os.getsid(int(word)) == sid:
                members.append(int(word))
    return members


def _drain(process: subprocess.Popen[str], seconds: float) -> str:
    """Read both pipes to their ends, so a full one can't block the process; return stdout."""
    assert process.stdout is not None and process.stderr is not None
    out: list[str] = []
    open_pipes = [process.stdout, process.stderr]
    deadline = time.monotonic() + seconds
    while open_pipes:
        assert time.monotonic() < deadline, "the lab didn't close its output in time"
        ready, _, _ = select.select(open_pipes, [], [], 1.0)
        for pipe in ready:
            line = pipe.readline()
            if not line:
                open_pipes.remove(pipe)
            elif pipe is process.stdout:
                out.append(line)
    return "".join(out)


def _still_running(pid: int) -> bool:
    """Whether a process the lab left behind is still running: one gone is reaped by init."""
    try:
        os.getsid(pid)
    except ProcessLookupError:
        return False
    return True


def _kill_session(sid: int) -> None:
    for pid in _session_members(sid):
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.kill(pid, signal.SIGKILL)


def _await_stderr(process: subprocess.Popen[str], marker: str, seconds: float) -> str:
    """Read the process's stderr from its descriptor until ``marker`` has come; return it.

    Not through the text wrapper's readline: a line it had already buffered
    wouldn't wake select, and the process may write nothing more.
    """
    assert process.stderr is not None
    fd = process.stderr.fileno()
    seen = b""
    deadline = time.monotonic() + seconds
    while marker.encode() not in seen:
        text = seen.decode(errors="replace")
        assert time.monotonic() < deadline, f"no {marker!r} in time:\n{text}"
        ready, _, _ = select.select([fd], [], [], 1.0)
        if ready:
            chunk = os.read(fd, 65536)
            assert chunk, f"stderr closed before {marker!r}:\n{text}"
            seen += chunk
    return seen.decode(errors="replace")


def _runner_in(sid: int) -> int | None:
    """The pid of the runner in session ``sid``, or None if there's none."""
    # -ww: never cut the command short, whatever the terminal's width.
    out = subprocess.run(
        ["ps", "-A", "-ww", "-o", "pid=,command="],
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    ).stdout
    for line in out.splitlines():
        pid, _, command = line.strip().partition(" ")
        if "-m sprt_runner run" in command:
            with contextlib.suppress(OSError):
                if os.getsid(int(pid)) == sid:
                    return int(pid)
    return None


class TestProcess:
    def test_python_dash_m_lab(self) -> None:
        result = subprocess.run(
            [sys.executable, "-m", "lab", "--help"], capture_output=True, text=True, timeout=60
        )

        assert result.returncode == 0
        assert "attempt" in result.stdout

    def test_a_crash_is_a_plain_traceback_and_exit_1(self) -> None:
        program = (
            "import sys\n"
            "import lab.cli as cli\n"
            "def broken(repo, config):\n"
            "    raise RuntimeError('the lab broke')\n"
            "cli.open_session = broken\n"
            "sys.argv = ['lab', 'anchor', '--repo', '.']\n"
            "cli.main()\n"
        )

        result = subprocess.run(
            [sys.executable, "-c", program], capture_output=True, text=True, timeout=60
        )

        assert result.returncode == 1
        assert result.stdout == ""
        assert "Traceback (most recent call last):" in result.stderr
        assert "RuntimeError: the lab broke" in result.stderr
        assert not any(c in result.stderr for c in "╭╮╰╯│─")

    def test_bad_flags_exit_2(self) -> None:
        result = subprocess.run(
            [sys.executable, "-m", "lab", "attempt"], capture_output=True, text=True, timeout=60
        )

        assert result.returncode == 2
        assert result.stdout == ""

    def test_sigterm_stops_an_attempt_and_records_it(
        self, lab_repo: LabRepo, tmp_path: Path
    ) -> None:
        slow_games = dict(CONFIG)
        slow_games["fast"] = dict(CONFIG["fast"], tc="wtime=60000,btime=60000,winc=0,binc=0")
        config = tmp_path / "slow-games.toml"
        config.write_text(toml_dumps(slow_games))
        thinking = lab_repo.accept("think:200")
        candidate = lab_repo.commit_mode("think:150", thinking)
        argv = [
            *(sys.executable, "-m", "lab", "attempt", "--repo", str(lab_repo.root)),
            *("--config", str(config), "--base", thinking, "--candidate", candidate),
            *("--hypothesis", "Think less"),
        ]
        process = subprocess.Popen(
            argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        try:
            assert process.stderr is not None
            started = ""
            deadline = time.monotonic() + 60
            while "fast SPRT: started" not in started:
                assert time.monotonic() < deadline, f"the SPRT didn't start:\n{started}"
                ready, _, _ = select.select([process.stderr], [], [], 1.0)
                if ready:
                    started += process.stderr.readline()
            time.sleep(1.0)

            process.send_signal(signal.SIGTERM)
            stdout = _drain(process, 120)
            # Wait for the exit without reaping it, so the lab's pid can't be
            # reused while its session is checked and cleaned up.
            exited = os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOWAIT)
            assert exited is not None

            assert exited.si_status == 5, stdout
            printed = json.loads(stdout)
            assert printed["outcome"] == "failed"
            assert printed["entry"]["reasons"] == ["interrupted"]
            _, entry = lab_repo.ledger()
            assert (entry["verdict"], entry["candidate"]) == ("failed", candidate)
            assert git(lab_repo.root, "rev-parse", "refs/lab/rejected/2").strip() == candidate
            deadline = time.monotonic() + 30
            while [pid for pid in _session_members(process.pid) if pid != process.pid]:
                assert time.monotonic() < deadline, "processes outlived the attempt"
                time.sleep(0.2)
            _assert_clean(lab_repo)
        finally:
            # The lab hasn't been reaped yet, running or not, so its pid can't
            # have been reused: only its own session is killed. Then reap it.
            _kill_session(process.pid)
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.wait(timeout=10)

    def test_a_kill_during_the_sprt_is_recorded_by_the_next_command(
        self, lab_repo: LabRepo, tmp_path: Path
    ) -> None:
        # SIGKILL can't be handled: the lab dies at once, recording nothing and
        # leaving its runner to play on, holding the lab's lock. Here the whole
        # session is killed, the runner with it, so the lock goes with them.
        slow_games = dict(CONFIG)
        slow_games["fast"] = dict(CONFIG["fast"], tc="wtime=60000,btime=60000,winc=0,binc=0")
        config = tmp_path / "slow-games.toml"
        config.write_text(toml_dumps(slow_games))
        thinking = lab_repo.accept("think:200")
        candidate = lab_repo.commit_mode("think:150", thinking)
        argv = [
            *(sys.executable, "-m", "lab", "attempt", "--repo", str(lab_repo.root)),
            *("--config", str(config), "--base", thinking, "--candidate", candidate),
            *("--hypothesis", "Think less"),
        ]
        process = subprocess.Popen(
            argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        try:
            assert process.stderr is not None
            started = ""
            deadline = time.monotonic() + 60
            while "fast SPRT: started" not in started:
                assert time.monotonic() < deadline, f"the SPRT didn't start:\n{started}"
                ready, _, _ = select.select([process.stderr], [], [], 1.0)
                if ready:
                    started += process.stderr.readline()
            pending = git(lab_repo.root, "rev-parse", "refs/lab/pending").strip()

            process.kill()
            # Not reaped, so its pid can't be reused while its session is ended.
            exited = os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOWAIT)
            assert exited is not None
            assert exited.si_code == os.CLD_KILLED
            _kill_session(process.pid)
            deadline = time.monotonic() + 30
            while [pid for pid in _session_members(process.pid) if pid != process.pid]:
                assert time.monotonic() < deadline, "the runner outlived its session's SIGKILL"
                time.sleep(0.2)
            assert lab_repo.lab_main() == thinking

            code, printed = _attempt(lab_repo, thinking, candidate, str(config))

            assert (code, printed["check"]) == (3, "base"), printed
            assert lab_repo.lab_main() == pending
            _, entry = lab_repo.ledger()
            assert (entry["verdict"], entry["reasons"], entry["stages"]) == (
                "failed",
                ["unrecorded"],
                [],
            )
            assert (entry["base"], entry["candidate"]) == (thinking, candidate)
            assert git(lab_repo.root, "rev-parse", "refs/lab/rejected/2").strip() == candidate
            refs = git(lab_repo.root, "for-each-ref", "--format=%(refname)").split()
            assert "refs/lab/pending" not in refs

            again = lab_repo.commit_mode("think:150", pending)
            code, printed = _attempt(lab_repo, pending, again, str(config))

            assert (code, printed["check"]) == (3, "retry"), printed
        finally:
            _kill_session(process.pid)
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.wait(timeout=10)

    def test_a_runner_left_by_a_killed_lab_holds_the_lock_until_it_stops(
        self, lab_repo: LabRepo, tmp_path: Path
    ) -> None:
        # A SIGKILL to the lab alone leaves its runner playing until its next
        # line of output finds no reader, when it cleans up and stops. Until
        # then the next command mustn't start a run beside it. The candidate
        # answers no move until the gate opens, so no game ends, and the
        # runner writes no line, until the test opens it.
        gate = tmp_path / "gate"
        slow_games = dict(CONFIG)
        slow_games["fast"] = dict(CONFIG["fast"], tc="wtime=60000,btime=60000,winc=0,binc=0")
        config = tmp_path / "slow-games.toml"
        config.write_text(toml_dumps(slow_games))
        thinking = lab_repo.accept("think:200")
        candidate = lab_repo.commit_mode(f"wait:{gate}", thinking)
        argv = [
            *(sys.executable, "-m", "lab", "attempt", "--repo", str(lab_repo.root)),
            *("--config", str(config), "--base", thinking, "--candidate", candidate),
            *("--hypothesis", "Think less"),
        ]
        process = subprocess.Popen(
            argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        try:
            _await_stderr(process, "fast SPRT: started", 60)
            runner = _runner_in(process.pid)
            assert runner is not None
            pending = git(lab_repo.root, "rev-parse", "refs/lab/pending").strip()

            process.kill()
            # Not reaped, so its pid can't be reused while its session is checked.
            exited = os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOWAIT)
            assert exited is not None
            assert exited.si_code == os.CLD_KILLED
            assert runner in _session_members(process.pid)

            code, printed = _attempt(lab_repo, thinking, candidate, str(config))

            assert (code, printed["check"]) == (3, "busy"), printed
            assert f"runner it started (pid {runner})" in printed["message"]
            assert lab_repo.lab_main() == thinking

            gate.touch()
            deadline = time.monotonic() + 120
            while [pid for pid in _session_members(process.pid) if pid != process.pid]:
                assert time.monotonic() < deadline, "the runner didn't stop by itself"
                time.sleep(0.5)
            assert not any((lab_repo.root / ".worktrees").glob("*"))

            code, printed = _attempt(lab_repo, thinking, candidate, str(config))

            assert (code, printed["check"]) == (3, "base"), printed
            assert lab_repo.lab_main() == pending
        finally:
            _kill_session(process.pid)
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.wait(timeout=10)

    def test_a_check_left_by_a_killed_lab_is_ended_by_the_watchdog(
        self, lab_repo: LabRepo, tmp_path: Path
    ) -> None:
        # Step 4's commands run in sessions of their own, so a SIGKILL to the
        # lab alone leaves the one running at the time, holding the lab's
        # lock. This one would run until the test opens the gate, so only the
        # watchdog the lab started for step 4 ends it. On SIGTERM it waits for
        # the gate, still holding the lock, so the next command is seen
        # refused meanwhile.
        gate = tmp_path / "gate"
        ready = tmp_path / "ready"
        ended = tmp_path / "sigterm"
        hung = (
            "import pathlib, signal, sys, time\n"
            f"gate = pathlib.Path({str(gate)!r})\n"
            "def stop(*_):\n"
            f"    pathlib.Path({str(ended)!r}).touch()\n"
            "    while not gate.exists():\n"
            "        time.sleep(0.05)\n"
            "    sys.exit(1)\n"
            "signal.signal(signal.SIGTERM, stop)\n"
            f"pathlib.Path({str(ready)!r}).touch()\n"
            "while not gate.exists():\n"
            "    time.sleep(0.1)\n"
        )
        waiting = dict(CONFIG)
        waiting["correctness"] = {
            "commands": [[sys.executable, "-c", hung]],
            "timeout_minutes": 2,
        }
        config = tmp_path / "hung-check.toml"
        config.write_text(toml_dumps(waiting))
        candidate = lab_repo.commit_mode("think:150", lab_repo.base)
        argv = [
            *(sys.executable, "-m", "lab", "attempt", "--repo", str(lab_repo.root)),
            *("--config", str(config), "--base", lab_repo.base, "--candidate", candidate),
            *("--hypothesis", "Think less"),
        ]
        process = subprocess.Popen(
            argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        try:
            _await_stderr(process, "correctness: running", 60)
            record = (lab_repo.root / ".git" / "lab.lock").read_text().splitlines()
            check = next(int(line.split()[1]) for line in record if line.startswith("check "))
            # Its handler in place, or the watchdog's SIGTERM would end it at once.
            deadline = time.monotonic() + 30
            while not ready.exists():
                assert time.monotonic() < deadline, "the check didn't start in time"
                time.sleep(0.05)

            process.kill()
            # Not reaped, so its pid can't be reused while the check is looked at.
            exited = os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOWAIT)
            assert exited is not None
            assert exited.si_code == os.CLD_KILLED
            deadline = time.monotonic() + 30
            while not ended.exists():
                assert time.monotonic() < deadline, "nothing ended the check"
                time.sleep(0.05)
            assert os.getsid(check) == check

            code, printed = _attempt(lab_repo, lab_repo.base, candidate, str(config))

            assert (code, printed["check"]) == (3, "busy"), printed
            assert f"step 4's check it started (pid {check})" in printed["message"]

            gate.touch()
            deadline = time.monotonic() + 60
            while _still_running(check):
                assert time.monotonic() < deadline, "the check didn't end"
                time.sleep(0.2)

            code, printed = _attempt(lab_repo, candidate, candidate, str(config))

            assert (code, printed["check"]) == (3, "base"), printed
            assert lab_repo.lab_main() == lab_repo.base
        finally:
            gate.touch()
            _kill_session(process.pid)
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.wait(timeout=10)
