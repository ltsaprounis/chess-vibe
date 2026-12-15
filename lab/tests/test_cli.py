"""Unit tests for the ``lab`` command line, run in-process with typer's test runner."""

from __future__ import annotations

import asyncio
import json
import os
import signal
from collections.abc import Sequence
from pathlib import Path

import lab.cli as cli
import pytest
from lab.anchor import run_anchor
from lab.attempt import AttemptRequest, run_attempt
from lab.cli import Session, app, open_repo, with_signals
from lab.config import CorrectnessSettings
from lab.correctness import CheckLock, CorrectnessResult
from lab.git import Git
from lab.lock import LOCK_NAME, HeldLock, exclusive
from lab.outcome import Outcome
from lab.refusal import Refused
from lab.runs import RunRequest
from lab.services import Lab
from typer.testing import CliRunner

from tests import fakes
from tests.doubles import World, broken, finished, make_world
from tests.fake_repo import FakeRepo
from tests.fakes import FakeProcess
from tests.helpers import config_data, is_the_held_lock, toml_dumps

RUNNER = CliRunner()

REQUEST = RunRequest(
    label="attempt 1 fast SPRT",
    base="lab-engine:aaaa",
    test="lab-engine:bbbb",
    tc="wtime=1000,btime=1000,winc=10,binc=10",
    concurrency=2,
    book="books/test.epd",
    max_games=100,
    timeout_s=30.0,
)


def _plain(text: str) -> bool:
    """No colour codes and no box drawing: output an agent can read as it is."""
    return "\x1b[" not in text and not any(c in text for c in "╭╮╰╯│─")


@pytest.fixture
def lock_dir(tmp_path: Path) -> Path:
    path = tmp_path / "git"
    path.mkdir()
    return path


def _use(monkeypatch: pytest.MonkeyPatch, world: World, lock_dir: Path) -> None:
    def open_session(repo: Path, config: Path | None) -> Session:
        assert repo == Path("repo-path")
        return Session(lambda held: world.lab, lock_dir)

    monkeypatch.setattr(cli, "open_session", open_session)


def _attempt_args(world: World) -> list[str]:
    return [
        "attempt",
        *("--repo", "repo-path"),
        *("--base", world.base),
        *("--candidate", world.candidate),
        *("--hypothesis", "Search captures first"),
    ]


class TestUsage:
    def test_help_lists_the_commands_plainly(self) -> None:
        result = RUNNER.invoke(app, ["--help"])

        assert result.exit_code == 0
        for command in ("init", "attempt", "anchor", "report", "log"):
            assert command in result.stdout
        assert "--install-completion" not in result.stdout
        assert _plain(result.output)

    def test_no_command_shows_the_help(self) -> None:
        result = RUNNER.invoke(app, [])

        assert result.exit_code == 2
        assert "attempt" in result.output
        assert _plain(result.output)

    @pytest.mark.parametrize(
        "argv",
        [
            pytest.param(["attempt"], id="attempt-without-options"),
            pytest.param(
                ["attempt", "--repo", "r", "--base", "b", "--candidate", "c"], id="no-hypothesis"
            ),
            pytest.param(
                ["attempt", "--repo", "r", "--base", "b", "--candidate", "c", "--hypothesis", " "],
                id="blank-hypothesis",
            ),
            pytest.param(
                # Python decodes bytes in argv that aren't UTF-8, such as a
                # Latin-1 é or a character cut in half, as lone surrogates.
                [
                    *("attempt", "--repo", "r", "--base", "b", "--candidate", "c"),
                    *("--hypothesis", "caf\udce9 first"),
                ],
                id="hypothesis-not-utf-8",
            ),
            pytest.param(
                ["attempt", "--base", "b", "--candidate", "c", "--hypothesis", "h"], id="r"
            ),
            pytest.param(["init"], id="init-without-repo"),
            pytest.param(["init", "--repo", "r", "--surprise"], id="init-unknown-option"),
            pytest.param(["anchor"], id="anchor-without-repo"),
            pytest.param(["report"], id="report-without-repo"),
            pytest.param(["log"], id="log-without-repo"),
            pytest.param(["report", "--repo", "r", "--surprise"], id="unknown-option"),
            pytest.param(["nonsense"], id="unknown-command"),
        ],
    )
    def test_bad_flags_exit_2_plainly(
        self, argv: list[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def no_session(repo: Path, config: Path | None) -> Session:
            raise AssertionError("a usage error mustn't open the repository")

        monkeypatch.setattr(cli, "open_session", no_session)

        result = RUNNER.invoke(app, argv)

        assert result.exit_code == 2
        assert result.stdout == ""
        assert "Usage:" in result.stderr
        assert _plain(result.stderr)


class TestAttempt:
    @pytest.mark.parametrize(
        ("reports", "outcome", "code"),
        [
            pytest.param([finished("H1"), finished("H1")], "accepted", 0, id="accepted"),
            pytest.param([finished("H0")], "rejected", 4, id="rejected"),
            pytest.param([broken()], "failed", 5, id="failed"),
        ],
    )
    def test_prints_one_json_line_and_exits_with_the_outcome(
        self,
        tmp_path: Path,
        lock_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
        reports: list[object],
        outcome: str,
        code: int,
    ) -> None:
        world = make_world(tmp_path, *reports)  # type: ignore[arg-type]
        _use(monkeypatch, world, lock_dir)

        result = RUNNER.invoke(app, _attempt_args(world))

        assert result.exit_code == code
        assert result.stdout.count("\n") == 1
        printed = json.loads(result.stdout)
        assert printed["outcome"] == outcome
        assert printed["check"] is None
        assert printed["entry"]["kind"] == "attempt"
        assert printed["entry"]["hypothesis"] == "Search captures first"
        assert printed["entry"]["verdict"] == outcome
        assert printed["message"]

    def test_a_refusal_exits_3(
        self, tmp_path: Path, lock_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        world = make_world(tmp_path)
        world.git.dirty_paths = ["shared/lib.py"]
        _use(monkeypatch, world, lock_dir)

        result = RUNNER.invoke(app, _attempt_args(world))

        assert result.exit_code == 3
        printed = json.loads(result.stdout)
        assert (printed["outcome"], printed["check"], printed["entry"]) == (
            "refused",
            "harness",
            None,
        )

    def test_a_running_lab_command_is_refused(
        self, tmp_path: Path, lock_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        world = make_world(tmp_path, finished(), finished())
        _use(monkeypatch, world, lock_dir)

        with exclusive(lock_dir):
            result = RUNNER.invoke(app, _attempt_args(world))

        assert result.exit_code == 3
        assert json.loads(result.stdout)["check"] == "busy"
        assert world.runner.requests == []

    def test_a_refused_session_exits_3(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def refuse(repo: Path, config: Path | None) -> Session:
            raise cli.Refused("config", "lab.toml: fast.tc: missing")

        monkeypatch.setattr(cli, "open_session", refuse)

        result = RUNNER.invoke(
            app,
            ["attempt", "--repo", "r", "--base", "b", "--candidate", "c", "--hypothesis", "h"],
        )

        assert result.exit_code == 3
        assert json.loads(result.stdout)["message"] == "lab.toml: fast.tc: missing"

    def test_passes_the_config_path(
        self, tmp_path: Path, lock_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        world = make_world(tmp_path, finished(), finished())
        seen: list[Path | None] = []

        def open_session(repo: Path, config: Path | None) -> Session:
            seen.append(config)
            return Session(lambda held: world.lab, lock_dir)

        monkeypatch.setattr(cli, "open_session", open_session)

        RUNNER.invoke(app, [*_attempt_args(world), "--config", "other.toml"])

        assert seen == [Path("other.toml")]

    def test_the_lab_is_set_up_with_the_lock_held(
        self, tmp_path: Path, lock_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        world = make_world(tmp_path, finished(), finished())
        handed: list[HeldLock] = []

        def lab_for(held: HeldLock) -> Lab:
            assert is_the_held_lock(held.fd, lock_dir / LOCK_NAME)
            with pytest.raises(Refused) as caught, exclusive(lock_dir):
                pass
            assert caught.value.check == "busy"
            handed.append(held)
            return world.lab

        def open_session(repo: Path, config: Path | None) -> Session:
            return Session(lab_for, lock_dir)

        monkeypatch.setattr(cli, "open_session", open_session)

        result = RUNNER.invoke(app, _attempt_args(world))

        assert result.exit_code == 0, result.output
        assert len(handed) == 1
        assert len(world.runner.requests) == 2

    def test_the_lock_is_held_while_the_command_runs(
        self, tmp_path: Path, lock_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        world = make_world(tmp_path, finished(), finished())
        seen: list[str] = []

        def try_the_lock(request: RunRequest, stop: asyncio.Event) -> None:
            try:
                with exclusive(lock_dir):
                    seen.append("taken")
            except Refused as e:
                seen.append(e.check)

        world.runner.on_run = try_the_lock
        _use(monkeypatch, world, lock_dir)

        result = RUNNER.invoke(app, _attempt_args(world))

        assert result.exit_code == 0, result.output
        assert seen == ["busy", "busy"]

    def test_a_crash_is_a_plain_traceback_and_exit_1(
        self, tmp_path: Path, lock_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        world = make_world(tmp_path)
        _use(monkeypatch, world, lock_dir)

        async def crash(*args: object) -> Outcome:
            raise RuntimeError("the lab broke")

        monkeypatch.setattr(cli, "run_attempt", crash)

        result = RUNNER.invoke(app, _attempt_args(world))

        assert result.exit_code == 1
        assert isinstance(result.exception, RuntimeError)
        assert result.stdout == ""


class TestAnchor:
    @pytest.mark.parametrize(
        ("lower", "outcome", "code"),
        [
            pytest.param(50.0, "milestone", 0, id="milestone"),
            pytest.param(-1.0, "flagged", 4, id="f"),
        ],
    )
    def test_exits_with_the_outcome(
        self,
        tmp_path: Path,
        lock_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
        lower: float,
        outcome: str,
        code: int,
    ) -> None:
        world = make_world(tmp_path, finished("fixed", elo_lower=lower))
        _use(monkeypatch, world, lock_dir)

        result = RUNNER.invoke(app, ["anchor", "--repo", "repo-path"])

        assert result.exit_code == code
        printed = json.loads(result.stdout)
        assert printed["outcome"] == outcome
        assert printed["entry"]["kind"] == "anchor"


def _open_fake(monkeypatch: pytest.MonkeyPatch, git: FakeRepo) -> None:
    def open_repo(repo: Path) -> FakeRepo:
        assert repo == Path("repo-path")
        return git

    monkeypatch.setattr(cli, "open_repo", open_repo)


class TestInit:
    @staticmethod
    def _repo() -> tuple[FakeRepo, str, str]:
        git = FakeRepo()
        first = git.add_commit({"engines/lab-engine/engine.py": "v1\n", "shared/lib.py": "s\n"})
        second = git.add_commit({"engines/lab-engine/engine.py": "v2\n"}, [first])
        git.head_commit = second
        return git, first, second

    def test_prints_one_json_line_and_exits_0(self, monkeypatch: pytest.MonkeyPatch) -> None:
        git, _, head = self._repo()
        _open_fake(monkeypatch, git)

        result = RUNNER.invoke(app, ["init", "--repo", "repo-path"])

        assert result.exit_code == 0, result.output
        assert len(result.stdout.splitlines()) == 1
        printed = json.loads(result.stdout)
        assert (printed["outcome"], printed["check"], printed["entry"]) == ("created", None, None)
        root = git.refs["refs/heads/lab/main"]
        assert git.tree(root, "engines/lab-engine") == git.tree(head, "engines/lab-engine")

    def test_from_picks_the_source(self, monkeypatch: pytest.MonkeyPatch) -> None:
        git, first, _ = self._repo()
        _open_fake(monkeypatch, git)

        result = RUNNER.invoke(app, ["init", "--repo", "repo-path", "--from", first])

        assert result.exit_code == 0, result.output
        root = git.refs["refs/heads/lab/main"]
        assert git.read_file(root, "engines/lab-engine/engine.py") == "v1\n"

    def test_a_refusal_prints_its_json_and_exits_3(self, monkeypatch: pytest.MonkeyPatch) -> None:
        git, first, _ = self._repo()
        git.refs["refs/heads/lab/main"] = first
        _open_fake(monkeypatch, git)

        result = RUNNER.invoke(app, ["init", "--repo", "repo-path"])

        assert result.exit_code == 3
        printed = json.loads(result.stdout)
        assert (printed["outcome"], printed["check"]) == ("refused", "lab-main")
        assert git.refs["refs/heads/lab/main"] == first

    def test_a_repo_that_isnt_one_is_refused(self, tmp_path: Path) -> None:
        result = RUNNER.invoke(app, ["init", "--repo", str(tmp_path / "missing")])

        assert result.exit_code == 3
        assert json.loads(result.stdout)["check"] == "repo"


class TestOpenRepo:
    def test_the_top_level_spelt_another_way_is_the_repository(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # On a case-insensitive filesystem, as macOS's is by default, git spells
        # the top-level directory in its case on disk, whatever case --repo used.
        repo = tmp_path / "repo"
        (repo / "sub").mkdir(parents=True)
        as_git_spells_it = repo / "sub" / ".."

        def toplevel(self: Git) -> Path:
            return as_git_spells_it

        monkeypatch.setattr(Git, "toplevel", toplevel)

        opened = open_repo(repo)

        assert isinstance(opened, Git)
        assert opened.repo == as_git_spells_it

    def test_a_subdirectory_is_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo = tmp_path / "repo"
        (repo / "sub").mkdir(parents=True)

        def toplevel(self: Git) -> Path:
            return repo

        monkeypatch.setattr(Git, "toplevel", toplevel)

        with pytest.raises(Refused) as refused:
            open_repo(repo / "sub")

        assert refused.value.check == "repo"
        assert "top-level" in refused.value.message

    def test_a_top_level_the_lab_cannot_look_at_is_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo = tmp_path / "repo"
        repo.mkdir()

        def toplevel(self: Git) -> Path:
            return tmp_path / "gone"

        monkeypatch.setattr(Git, "toplevel", toplevel)

        with pytest.raises(Refused) as refused:
            open_repo(repo)

        assert refused.value.check == "repo"
        assert "gone" in refused.value.message


class TestOpenSession:
    @pytest.mark.asyncio
    async def test_its_runner_is_started_holding_the_lock(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The commands run with the lab open_session sets up. Its runner not
        # handed the lock would let a lab killed alone free the lock while
        # that runner played on. Nothing here runs git or starts a process.
        repo = tmp_path / "repo"
        repo.mkdir()
        git_dir = tmp_path / "git"
        git_dir.mkdir()
        config = tmp_path / "lab.toml"
        config.write_text(toml_dumps(config_data()))
        started: list[dict[str, object]] = []

        def toplevel(self: Git) -> Path:
            return repo

        def common_dir(self: Git) -> Path:
            return git_dir

        async def create(*argv: str, **kwargs: object) -> FakeProcess:
            started.append(kwargs)
            return FakeProcess([fakes.start(), fakes.complete()])

        monkeypatch.setattr(Git, "toplevel", toplevel)
        monkeypatch.setattr(Git, "common_dir", common_dir)
        monkeypatch.setattr(asyncio, "create_subprocess_exec", create)

        session = cli.open_session(repo, config)
        with exclusive(session.lock_dir) as held:
            report = await session.lab(held).runner.run(REQUEST, asyncio.Event())

        assert session.lock_dir == git_dir
        assert report.succeeded
        assert [kwargs["pass_fds"] for kwargs in started] == [(held.fd,)]

    @pytest.mark.asyncio
    async def test_its_checks_are_handed_the_lock(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Step 4's commands not handed the lock would let a lab killed during
        # step 4 free the lock while its check ran on. Nothing here runs git or
        # starts a process.
        repo = tmp_path / "repo"
        repo.mkdir()
        git_dir = tmp_path / "git"
        git_dir.mkdir()
        config = tmp_path / "lab.toml"
        config.write_text(toml_dumps(config_data()))
        handed: list[CheckLock] = []

        def toplevel(self: Git) -> Path:
            return repo

        def common_dir(self: Git) -> Path:
            return git_dir

        async def check_correctness(
            git: Git,
            candidate: str,
            settings: CorrectnessSettings,
            stop: asyncio.Event,
            *,
            lock: CheckLock,
        ) -> CorrectnessResult:
            handed.append(lock)
            return CorrectnessResult(True, False, 0.0, "stood in")

        monkeypatch.setattr(Git, "toplevel", toplevel)
        monkeypatch.setattr(Git, "common_dir", common_dir)
        monkeypatch.setattr(cli, "check_correctness", check_correctness)
        settings = CorrectnessSettings(commands=[["check"]], timeout_minutes=1.0)

        session = cli.open_session(repo, config)
        with exclusive(session.lock_dir) as held:
            result = await session.lab(held).check("candidate", settings, asyncio.Event())

        assert result.message == "stood in"
        assert handed == [held]


class TestReportAndLog:
    def test_prints_the_report(self, monkeypatch: pytest.MonkeyPatch) -> None:
        git = FakeRepo()
        git.refs["refs/heads/lab/main"] = git.add_commit({"x": "x"})

        def open_repo(repo: Path) -> FakeRepo:
            return git

        monkeypatch.setattr(cli, "open_repo", open_repo)

        result = RUNNER.invoke(app, ["report", "--repo", "repo-path"])

        assert result.exit_code == 0
        assert result.stdout.startswith("lab/main at ")
        assert "Machine hours: 0.0" in result.stdout

    def test_prints_the_log(self, monkeypatch: pytest.MonkeyPatch) -> None:
        git = FakeRepo()
        git.refs["refs/heads/lab/main"] = git.add_commit({"x": "x"})

        def open_repo(repo: Path) -> FakeRepo:
            assert repo == Path("repo-path")
            return git

        monkeypatch.setattr(cli, "open_repo", open_repo)

        result = RUNNER.invoke(app, ["log", "--repo", "repo-path"])

        assert result.exit_code == 0
        assert result.stdout.startswith("# Lab experiments\n\n")
        assert result.stdout.endswith("\n\nNothing is recorded yet.\n")

    @pytest.mark.parametrize("command", ["report", "log"])
    def test_a_refusal_exits_3(self, monkeypatch: pytest.MonkeyPatch, command: str) -> None:
        def open_repo(repo: Path) -> FakeRepo:
            return FakeRepo()

        monkeypatch.setattr(cli, "open_repo", open_repo)

        result = RUNNER.invoke(app, [command, "--repo", "repo-path"])

        assert result.exit_code == 3
        assert json.loads(result.stdout)["check"] == "lab-main"


@pytest.mark.asyncio
class TestSignals:
    """Each test signals pytest itself, and only after checking a handler is in place."""

    @staticmethod
    def _handled(sig: signal.Signals) -> bool:
        return signal.getsignal(sig) not in (signal.SIG_DFL, signal.SIG_IGN, None)

    @pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT, signal.SIGHUP])
    async def test_a_signal_sets_the_stop_request(self, sig: signal.Signals) -> None:
        if signal.getsignal(sig) == signal.SIG_IGN:
            pytest.skip(f"pytest itself runs ignoring {sig.name}, as under nohup")

        async def work(stop: asyncio.Event) -> Outcome:
            # asyncio.run handles SIGINT itself, so being handled isn't enough:
            # the handler must be the loop's, the one SIGTERM has. Otherwise a
            # real SIGINT would end the whole test session.
            assert self._handled(signal.SIGTERM), "SIGTERM isn't handled"
            assert signal.getsignal(sig) is signal.getsignal(signal.SIGTERM), (
                f"{sig.name} doesn't have the lab's handler"
            )
            os.kill(os.getpid(), sig)
            await asyncio.wait_for(stop.wait(), 5)
            return Outcome("failed", "stopped")

        outcome = await with_signals(work)

        assert outcome.kind == "failed"

    @pytest.mark.parametrize("command", ["attempt", "anchor"])
    async def test_a_signal_during_the_checks_starts_nothing(
        self, tmp_path: Path, command: str
    ) -> None:
        """A signal sent while the lab runs its git checks, before anything awaits, still counts.

        asyncio sets the stop request only when its loop next runs, so the lab
        must let it run before starting a process.
        """
        world = make_world(tmp_path, finished("H1"), finished("H1"), finished("fixed"))
        real_dirty = world.git.dirty
        sent: list[bool] = []

        def dirty_and_signal(paths: Sequence[str]) -> list[str]:
            if not sent:
                assert self._handled(signal.SIGTERM), "SIGTERM isn't handled"
                os.kill(os.getpid(), signal.SIGTERM)
                sent.append(True)
            return real_dirty(paths)

        world.git.dirty = dirty_and_signal  # type: ignore[method-assign]

        async def work(stop: asyncio.Event) -> Outcome:
            if command == "attempt":
                request = AttemptRequest("h", world.base, world.candidate)
                return await run_attempt(world.lab, request, stop)
            return await run_anchor(world.lab, stop)

        outcome = await with_signals(work)

        assert sent == [True]
        assert (outcome.kind, outcome.entry) == ("failed", None)
        assert world.check.calls == []
        assert world.runner.requests == []
        assert world.git.refs["refs/heads/lab/main"] == world.base

    async def test_a_signal_at_the_end_of_the_checks_starts_no_sprt(self, tmp_path: Path) -> None:
        """A signal sent as step 4 ends, with nothing awaited since, stops the attempt.

        The checks pass, and the fake doesn't await, so only the lab's own
        yield before the fast SPRT lets the stop request through.
        """
        world = make_world(tmp_path, finished("H1"), finished("H1"))

        def signal_on_the_way_out(stop: asyncio.Event) -> None:
            assert self._handled(signal.SIGTERM), "SIGTERM isn't handled"
            os.kill(os.getpid(), signal.SIGTERM)

        world.check.on_check = signal_on_the_way_out

        async def work(stop: asyncio.Event) -> Outcome:
            return await run_attempt(
                world.lab, AttemptRequest("h", world.base, world.candidate), stop
            )

        outcome = await with_signals(work)

        assert (outcome.kind, outcome.entry) == ("failed", None)
        assert world.check.calls == [world.candidate]
        assert world.runner.requests == []
        assert world.git.refs["refs/heads/lab/main"] == world.base

    async def test_handlers_are_removed_afterwards(self) -> None:
        async def work(stop: asyncio.Event) -> Outcome:
            return Outcome("accepted", "done")

        before = signal.getsignal(signal.SIGTERM)
        await with_signals(work)

        assert signal.getsignal(signal.SIGTERM) == before

    async def test_handlers_go_when_the_work_ends_not_when_the_loop_closes(self) -> None:
        async def work(stop: asyncio.Event) -> Outcome:
            return Outcome("accepted", "done")

        async def outer() -> object:
            await with_signals(work)
            return signal.getsignal(signal.SIGTERM)

        assert await outer() == signal.SIG_DFL

    @pytest.mark.parametrize(
        "sig",
        [
            pytest.param(signal.SIGHUP, id="hangup-as-under-nohup"),
            pytest.param(signal.SIGINT, id="interrupt-as-a-scripts-background-job"),
            pytest.param(signal.SIGTERM, id="terminate"),
        ],
    )
    async def test_a_signal_ignored_at_the_start_stays_ignored(self, sig: signal.Signals) -> None:
        previous = signal.signal(sig, signal.SIG_IGN)
        try:

            async def work(stop: asyncio.Event) -> Outcome:
                assert signal.getsignal(sig) == signal.SIG_IGN, f"{sig.name} is handled"
                os.kill(os.getpid(), sig)
                await asyncio.sleep(0.05)
                assert not stop.is_set()
                return Outcome("accepted", "done")

            await with_signals(work)

            assert signal.getsignal(sig) == signal.SIG_IGN
        finally:
            signal.signal(sig, previous)
