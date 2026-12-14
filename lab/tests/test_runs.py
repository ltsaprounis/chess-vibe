"""Tests for driving the SPRT runner: its command, its JSON lines and its process."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import IO, cast

import pytest
from lab.runs import (
    CompleteMessage,
    ErrorMessage,
    InterruptedMessage,
    ProgressMessage,
    RunnerDriver,
    RunReport,
    RunRequest,
    StartMessage,
    parse_line,
    runner_command,
    spawn_process,
)

from tests import fakes
from tests.fakes import FAKE_FD, FAKE_PID, FakeLock, FakeProcess, FakeSpawn


def _request(**changes: object) -> RunRequest:
    values: dict[str, object] = {
        "label": "attempt 3 fast SPRT",
        "base": "lab-engine:aaaa",
        "test": "lab-engine:bbbb",
        "tc": "wtime=1000,btime=1000,winc=10,binc=10",
        "concurrency": 3,
        "book": "books/test.epd",
        "max_games": 50,
        "timeout_s": 30.0,
        "elo0": 0.0,
        "elo1": 10.0,
        "alpha": 0.05,
        "beta": 0.1,
        "early_stop": True,
    }
    values.update(changes)
    return RunRequest(**values)  # type: ignore[arg-type]


def _after_run(argv: list[str]) -> list[str]:
    """The arguments after the runner's ``run`` command."""
    return argv[argv.index("run") + 1 :]


def _flags(argv: list[str]) -> dict[str, str]:
    """The ``--flag=value`` arguments after ``run``."""
    flags: dict[str, str] = {}
    for argument in _after_run(argv):
        flag, equals, value = argument.partition("=")
        assert equals, f"{argument} isn't --flag=value"
        flags[flag] = value
    return flags


class TestRunnerCommand:
    @pytest.mark.parametrize(
        "early_stop", [pytest.param(True, id="sprt"), pytest.param(False, id="fixed-match")]
    )
    def test_runs_the_runner_with_its_own_interpreter(
        self, tmp_path: Path, early_stop: bool
    ) -> None:
        argv = runner_command(tmp_path, _request(early_stop=early_stop))

        # -I: -m would put the repository root, where the runner starts, first
        # on its import path, and a PYTHONPATH such as "." could put it back,
        # so a module there named like one the runner imports, such as a
        # sprt_runner.py or an ignored shared/__init__.py, could be imported in
        # its place. -I is -E -P -s: no -m prepend, and no PYTHON* variables.
        assert argv[:5] == [
            str(tmp_path / "sprt-runner" / ".venv" / "bin" / "python"),
            "-I",
            "-m",
            "sprt_runner",
            "run",
        ]

    def test_passes_every_setting_of_an_sprt(self, tmp_path: Path) -> None:
        argv = runner_command(tmp_path, _request())

        assert _flags(argv) == {
            "--base": "lab-engine:aaaa",
            "--test": "lab-engine:bbbb",
            "--tc": "wtime=1000,btime=1000,winc=10,binc=10",
            "--elo0": "0.0",
            "--elo1": "10.0",
            "--alpha": "0.05",
            "--beta": "0.1",
            "--concurrency": "3",
            "--book": "books/test.epd",
            "--max-games": "50",
        }

    def test_a_fixed_match_plays_every_game(self, tmp_path: Path) -> None:
        argv = runner_command(tmp_path, _request(early_stop=False))

        assert argv[-1] == "--no-early-stop"
        assert _flags(argv[:-1])["--max-games"] == "50"

    @pytest.mark.parametrize(
        ("elo0", "elo1"),
        [pytest.param(-5e-05, 5.0, id="elo0"), pytest.param(-0.5, -5e-05, id="elo1")],
    )
    def test_a_bound_that_looks_like_a_flag_reaches_the_runner_as_a_value(
        self, tmp_path: Path, elo0: float, elo1: float
    ) -> None:
        # str() writes -0.00005 as -5e-05, which argparse takes for a flag
        # rather than for the value before it.
        argv = runner_command(tmp_path, _request(elo0=elo0, elo1=elo1))

        parsed = _parse_like_the_runner(argv)

        assert (parsed.elo0, parsed.elo1) == (elo0, elo1)

    def test_a_book_whose_name_starts_with_a_dash_reaches_the_runner_as_a_value(
        self, tmp_path: Path
    ) -> None:
        argv = runner_command(tmp_path, _request(book="-books/test.epd"))

        assert _parse_like_the_runner(argv).book == "-books/test.epd"


def _parse_like_the_runner(argv: list[str]) -> argparse.Namespace:
    """Read the flags after ``run`` with argparse, as the runner reads them."""
    parser = argparse.ArgumentParser(exit_on_error=False)
    for flag in ("--base", "--test", "--tc", "--book"):
        parser.add_argument(flag)
    for flag in ("--elo0", "--elo1", "--alpha", "--beta"):
        parser.add_argument(flag, type=float)
    for flag in ("--concurrency", "--max-games"):
        parser.add_argument(flag, type=int)
    parser.add_argument("--no-early-stop", action="store_true")
    return parser.parse_args(_after_run(argv))


class TestFailure:
    @pytest.mark.parametrize(
        ("exit_code", "expected"),
        [
            pytest.param(-9, "the runner was killed by signal 9", id="killed"),
            pytest.param(None, "the runner closed its output but didn't exit", id="no-exit-code"),
            pytest.param(2, "the runner exited 2", id="bad-flags"),
        ],
    )
    def test_how_the_runner_ended(self, exit_code: int | None, expected: str) -> None:
        report = RunReport(ending="exited", timeout_s=60.0, exit_code=exit_code)

        assert report.failure() == expected

    def test_a_timeout_names_the_limit(self) -> None:
        report = RunReport(ending="timeout", timeout_s=5400.0, exit_code=1)

        assert report.failure() == "the runner was stopped at its time limit of 90 minutes"


class TestParseLine:
    def test_start(self) -> None:
        assert parse_line(json.dumps(fakes.start(42))) == StartMessage(seed=42)

    def test_progress(self) -> None:
        message = parse_line(json.dumps(fakes.progress(3, 2, 1, llr=0.5, errors=1)))

        assert message == ProgressMessage(
            wins=3, losses=2, draws=1, llr=0.5, games_total=6, errors=1
        )

    def test_complete(self) -> None:
        message = parse_line(json.dumps(fakes.complete("H0", wins=1, losses=5, draws=4, timeout=2)))

        assert isinstance(message, CompleteMessage)
        assert message.result == "H0"
        assert (message.wins, message.losses, message.draws) == (1, 5, 4)
        assert message.total_games == 10
        assert message.terminations["timeout"] == 2
        assert message.terminations["checkmate"] == 8
        assert (message.elo, message.elo_lower, message.elo_upper) == (141.0, 70.0, 220.0)

    def test_complete_with_infinite_elo(self) -> None:
        line = fakes.complete(elo=None, elo_lower=None, elo_upper=None)

        message = parse_line(json.dumps(line))

        assert isinstance(message, CompleteMessage)
        assert message.elo is None

    def test_error(self) -> None:
        assert parse_line(json.dumps(fakes.error("boom"))) == ErrorMessage(message="boom")

    def test_interrupted(self) -> None:
        assert parse_line(json.dumps(fakes.interrupted(7))) == InterruptedMessage(games_played=7)

    @pytest.mark.parametrize(
        "line",
        [
            pytest.param("not json", id="not-json"),
            pytest.param("[1, 2]", id="not-an-object"),
            pytest.param('{"type": "game_result", "game_id": "g"}', id="game-result"),
            pytest.param('{"type": "surprise"}', id="unknown-type"),
            pytest.param('{"seed": 1}', id="no-type"),
            pytest.param('{"type": "start", "seed": "1"}', id="wrong-field-type"),
        ],
    )
    def test_lines_the_lab_does_not_use(self, line: str) -> None:
        assert parse_line(line) is None

    @pytest.mark.parametrize("reason", ["engine_crash", "timeout"])
    def test_a_complete_line_must_count_the_terminations_the_verdict_reads(
        self, reason: str
    ) -> None:
        line = fakes.complete()
        del line["terminations"][reason]

        assert parse_line(json.dumps(line)) is None


# The start of a line of the runner's log: "%(asctime)s %(levelname)s %(name)s: %(message)s".
_STAMP = "2026-12-08 16:26:45,913"

# How the lab relays a line of the runner's log, after the run's label.
_RELAYED = "the runner's log: "


def _relayed(caplog: pytest.LogCaptureFixture) -> list[tuple[int, str]]:
    """The lines of the runner's log the lab relayed, with their levels."""
    found: list[tuple[int, str]] = []
    for record in caplog.records:
        message = record.getMessage()
        if _RELAYED in message:
            found.append((record.levelno, message.split(_RELAYED, 1)[1]))
    return found


async def _drive(
    tmp_path: Path,
    process: FakeProcess,
    *,
    stop: asyncio.Event | None = None,
    request: RunRequest | None = None,
    grace_s: float = 5.0,
    clock: Callable[[], float] = time.monotonic,
    lock: FakeLock | None = None,
) -> tuple[RunReport, FakeSpawn]:
    spawn = FakeSpawn(process)
    driver = RunnerDriver(tmp_path, spawn=spawn, grace_s=grace_s, clock=clock, lock=lock)
    report = await driver.run(request or _request(), stop or asyncio.Event())
    return report, spawn


async def _cannot_start(
    argv: Sequence[str],
    cwd: Path,
    stderr: IO[bytes],
    env: Mapping[str, str],
    pass_fds: Sequence[int],
) -> FakeProcess:
    raise FileNotFoundError(2, "No such file or directory", argv[0])


@pytest.mark.asyncio
class TestTheLock:
    """Each runner holds the lab's lock too, and is named in it while it runs."""

    async def test_the_runner_is_handed_the_lock(self, tmp_path: Path) -> None:
        lock = FakeLock()

        report, spawn = await _drive(
            tmp_path, FakeProcess([fakes.start(), fakes.complete()]), lock=lock
        )

        assert report.succeeded
        assert spawn.fds == [(lock.fd,)]
        assert lock.record == [f"started {FAKE_PID}", "stopped"]

    async def test_without_a_lock_nothing_is_handed_over(self, tmp_path: Path) -> None:
        _, spawn = await _drive(tmp_path, FakeProcess([fakes.start(), fakes.complete()]))

        assert spawn.fds == [()]

    async def test_the_runner_is_named_from_its_start_until_it_exits(self, tmp_path: Path) -> None:
        lock = FakeLock()
        process = FakeProcess([], hang=True)
        driver = RunnerDriver(tmp_path, spawn=FakeSpawn(process), grace_s=0.05, lock=lock)
        stop = asyncio.Event()

        run = asyncio.create_task(driver.run(_request(), stop))
        for _ in range(100):
            if lock.record:
                break
            await asyncio.sleep(0)

        assert lock.record == [f"started {FAKE_PID}"]
        assert not run.done()
        assert process.returncode is None
        stop.set()
        report = await run
        assert report.ending == "stopped"
        assert lock.record == [f"started {FAKE_PID}", "stopped"]

    async def test_every_run_is_handed_the_lock_and_named(self, tmp_path: Path) -> None:
        # An attempt's confirmation SPRT, and each anchor match after the first,
        # are later runs of the same driver; anchor matches play every game.
        lock = FakeLock()
        first = FakeProcess([fakes.start(), fakes.complete()])
        second = FakeProcess([fakes.start(), fakes.complete("fixed")])
        second.pid = FAKE_PID + 1
        spawn = FakeSpawn(first, second)
        driver = RunnerDriver(tmp_path, spawn=spawn, grace_s=0.05, lock=lock)

        await driver.run(_request(), asyncio.Event())
        await driver.run(_request(early_stop=False), asyncio.Event())

        assert spawn.fds == [(lock.fd,), (lock.fd,)]
        assert lock.record == [
            f"started {FAKE_PID}",
            "stopped",
            f"started {FAKE_PID + 1}",
            "stopped",
        ]

    async def test_a_runner_that_cannot_be_stopped_stays_named(self, tmp_path: Path) -> None:
        lock = FakeLock()
        process = FakeProcess([fakes.start()], hang=True, ignore_terminate=True, ignore_kill=True)

        report, _ = await _drive(
            tmp_path, process, request=_request(timeout_s=0.05), grace_s=0.05, lock=lock
        )

        assert report.exit_code is None
        assert lock.record == [f"started {FAKE_PID}"]

    async def test_a_runner_that_closed_its_output_but_wont_die_stays_named(
        self, tmp_path: Path
    ) -> None:
        lock = FakeLock()
        process = FakeProcess(
            [fakes.start()], hang=True, close_output=True, ignore_terminate=True, ignore_kill=True
        )

        report, _ = await _drive(tmp_path, process, grace_s=0.05, lock=lock)

        assert (report.ending, report.exit_code) == ("exited", None)
        assert lock.record == [f"started {FAKE_PID}"]

    async def test_a_runner_that_cannot_start_is_never_named(self, tmp_path: Path) -> None:
        lock = FakeLock()
        driver = RunnerDriver(tmp_path, spawn=_cannot_start, grace_s=0.05, lock=lock)

        report = await driver.run(_request(), asyncio.Event())

        assert report.start_error is not None
        assert lock.record == []

    async def test_a_runner_stopped_after_an_error_is_taken_out(self, tmp_path: Path) -> None:
        lock = FakeLock()
        process = FakeProcess([fakes.start()], hang=True, fail_read=RuntimeError("a bug"))

        with pytest.raises(RuntimeError, match="a bug"):
            await _drive(tmp_path, process, grace_s=0.05, lock=lock)

        assert process.returncode is not None
        assert lock.record == [f"started {FAKE_PID}", "stopped"]


@pytest.mark.asyncio
@pytest.mark.parametrize("pass_fds", [(FAKE_FD,), ()])
async def test_spawn_process_passes_on_only_the_descriptors_it_is_given(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pass_fds: tuple[int, ...]
) -> None:
    # The same as TestSpawnProcess below, without starting a process, so that
    # the unit tests check it too.
    seen: list[dict[str, object]] = []

    async def create(*argv: str, **kwargs: object) -> FakeProcess:
        seen.append(kwargs)
        return FakeProcess()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", create)
    with tempfile.TemporaryFile() as stderr:
        await spawn_process(["runner"], tmp_path, stderr, {}, list(pass_fds))

    (kwargs,) = seen
    assert tuple(cast("Sequence[int]", kwargs["pass_fds"])) == pass_fds
    # True, as by default, so every other descriptor is closed.
    assert kwargs.get("close_fds", True) is True


@pytest.mark.integration
@pytest.mark.asyncio
class TestSpawnProcess:
    @staticmethod
    async def _received(tmp_path: Path, *, handed_over: bool) -> bytes:
        """What reaches a pipe from a process that writes to its descriptor, handed it or not."""
        read, write = os.pipe()
        # Inheritable, so it would reach the process if spawn_process passed on
        # every descriptor that can be.
        os.set_inheritable(write, True)
        try:
            program = (
                "import contextlib, os\n"
                f"with contextlib.suppress(OSError):\n    os.write({write}, b'held')\n"
            )
            with tempfile.TemporaryFile() as stderr:
                process = await spawn_process(
                    [sys.executable, "-c", program],
                    tmp_path,
                    stderr,
                    dict(os.environ),
                    (write,) if handed_over else (),
                )
                assert await process.wait() == 0
            os.close(write)
            write = -1
            return os.read(read, 16)
        finally:
            os.close(read)
            if write != -1:
                os.close(write)

    async def test_hands_over_the_descriptors_it_is_given(self, tmp_path: Path) -> None:
        assert await self._received(tmp_path, handed_over=True) == b"held"

    async def test_hands_over_no_other_descriptor(self, tmp_path: Path) -> None:
        assert await self._received(tmp_path, handed_over=False) == b""


@pytest.mark.asyncio
class TestDriver:
    async def test_a_finished_run(self, tmp_path: Path) -> None:
        process = FakeProcess([fakes.start(7), fakes.progress(1, 0, 0), fakes.complete("H1")])

        report, spawn = await _drive(tmp_path, process)

        assert report.succeeded
        assert report.ending == "exited"
        assert report.exit_code == 0
        assert report.seed == 7
        assert report.complete is not None
        assert report.complete.result == "H1"
        assert report.failure() is None
        assert spawn.calls == [(runner_command(tmp_path, _request()), tmp_path)]

    async def test_times_the_run(self, tmp_path: Path) -> None:
        times = iter([100.0, 112.5])

        report, _ = await _drive(
            tmp_path, FakeProcess([fakes.start(), fakes.complete()]), clock=lambda: next(times)
        )

        assert report.duration_s == 12.5

    async def test_exit_zero_without_a_complete_line_fails(self, tmp_path: Path) -> None:
        report, _ = await _drive(tmp_path, FakeProcess([fakes.start(), fakes.progress(1, 0, 0)]))

        assert not report.succeeded
        failure = report.failure()
        assert failure is not None
        assert "without a complete line" in failure

    async def test_a_fatal_error_line_explains_the_exit(self, tmp_path: Path) -> None:
        process = FakeProcess(
            [fakes.start(), fakes.error("one bad game"), fakes.error("Failed to resolve engines")],
            exit_code=1,
        )

        report, _ = await _drive(tmp_path, process)

        assert not report.succeeded
        assert report.exit_code == 1
        assert report.errors == ["one bad game", "Failed to resolve engines"]
        failure = report.failure()
        assert failure is not None
        assert "exited 1" in failure
        assert "Failed to resolve engines" in failure
        assert "one bad game" not in failure

    async def test_a_traceback_explains_an_exit_with_no_error_line(self, tmp_path: Path) -> None:
        stderr = b"INFO starting\nTraceback (most recent call last):\nValueError: bad engine id\n"

        report, _ = await _drive(tmp_path, FakeProcess([], exit_code=1, stderr=stderr))

        failure = report.failure()
        assert failure is not None
        assert "exited 1" in failure
        assert "ValueError: bad engine id" in failure

    async def test_a_complete_line_does_not_excuse_a_non_zero_exit(self, tmp_path: Path) -> None:
        report, _ = await _drive(tmp_path, FakeProcess([fakes.start(), fakes.complete()], 1))

        assert not report.succeeded
        assert report.failure() is not None

    async def test_the_time_limit_stops_the_run(self, tmp_path: Path) -> None:
        process = FakeProcess(
            [fakes.start(), fakes.progress(2, 1, 0)],
            hang=True,
            on_terminate=[fakes.interrupted(3)],
        )

        report, _ = await _drive(tmp_path, process, request=_request(timeout_s=0.05))

        assert process.terminated == 1
        assert process.killed == 0
        assert report.ending == "timeout"
        assert not report.succeeded
        assert report.interrupted == InterruptedMessage(games_played=3)
        assert report.progress is not None
        assert (report.progress.wins, report.progress.losses) == (2, 1)
        failure = report.failure()
        assert failure is not None
        assert "time limit" in failure

    async def test_a_stop_request_ends_the_run(self, tmp_path: Path) -> None:
        process = FakeProcess([fakes.start()], hang=True, on_terminate=[fakes.interrupted(0)])
        stop = asyncio.Event()
        asyncio.get_running_loop().call_later(0.05, stop.set)

        report, _ = await _drive(tmp_path, process, stop=stop)

        assert process.terminated == 1
        assert report.ending == "stopped"
        assert report.interrupted == InterruptedMessage(games_played=0)
        failure = report.failure()
        assert failure is not None
        assert "stopped" in failure

    async def test_a_stop_requested_before_the_start_still_stops_it(self, tmp_path: Path) -> None:
        process = FakeProcess([fakes.start()], hang=True)
        stop = asyncio.Event()
        stop.set()

        report, _ = await _drive(tmp_path, process, stop=stop)

        assert process.terminated == 1
        assert report.ending == "stopped"

    async def test_a_result_written_while_being_stopped_does_not_count(
        self, tmp_path: Path
    ) -> None:
        process = FakeProcess(
            [fakes.start()], hang=True, on_terminate=[fakes.complete("H1")], terminate_code=0
        )

        report, _ = await _drive(tmp_path, process, request=_request(timeout_s=0.05))

        assert report.complete is not None
        assert report.exit_code == 0
        assert report.ending == "timeout"
        assert not report.succeeded

    async def test_a_runner_that_ignores_sigterm_is_killed(self, tmp_path: Path) -> None:
        process = FakeProcess([fakes.start()], hang=True, ignore_terminate=True)

        report, _ = await _drive(tmp_path, process, request=_request(timeout_s=0.05), grace_s=0.05)

        assert process.terminated == 1
        assert process.killed == 1
        assert report.ending == "timeout"
        assert report.exit_code == -9

    async def test_a_runner_that_cannot_be_stopped_is_given_up_on(self, tmp_path: Path) -> None:
        process = FakeProcess([fakes.start()], hang=True, ignore_terminate=True, ignore_kill=True)

        report, _ = await _drive(tmp_path, process, request=_request(timeout_s=0.05), grace_s=0.05)

        assert process.terminated >= 1
        assert process.killed >= 1
        assert report.ending == "timeout"
        assert report.exit_code is None
        assert not report.succeeded

    async def test_a_runner_without_a_stdout_pipe(self, tmp_path: Path) -> None:
        process = FakeProcess([fakes.start()])
        process.stdout = None  # type: ignore[assignment]

        with pytest.raises(ValueError, match="stdout"):
            await _drive(tmp_path, process)

    async def test_progress_is_logged_at_most_once_a_minute(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.INFO, logger="lab")
        lines = [fakes.start(), fakes.progress(1, 0, 0), fakes.progress(2, 0, 0), fakes.complete()]
        times = iter([0.0, 10.0, 59.0, 70.0])

        await _drive(tmp_path, FakeProcess(lines), clock=lambda: next(times))

        assert "1 games" in caplog.text
        assert "2 games" not in caplog.text

    async def test_the_runner_gets_no_repository_variables(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR"):
            monkeypatch.setenv(name, "/another/repository")
        monkeypatch.setenv("LAB_TEST_KEPT", "yes")

        _, spawn = await _drive(tmp_path, FakeProcess([fakes.start(), fakes.complete()]))

        (env,) = spawn.envs
        assert not {"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR"} & env.keys()
        assert env["LAB_TEST_KEPT"] == "yes"

    async def test_the_runner_still_gets_the_python_variables_its_interpreter_ignores(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # -I keeps PYTHONPATH off the runner's own import path, but the
        # engines and builds it starts inherit its environment, so the lab
        # leaves it there.
        monkeypatch.setenv("PYTHONPATH", "/kept")

        _, spawn = await _drive(tmp_path, FakeProcess([fakes.start(), fakes.complete()]))

        (env,) = spawn.envs
        assert env["PYTHONPATH"] == "/kept"

    async def test_a_line_over_the_limit_is_skipped(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        overlong = ValueError("Separator is not found, and chunk exceed the limit")
        process = FakeProcess([fakes.start(), fakes.complete()], fail_read=overlong)

        report, _ = await _drive(tmp_path, process)

        assert report.succeeded
        assert "longer than" in caplog.text

    async def test_no_temporary_file_for_its_stderr_is_a_start_failure(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def no_space(*args: object, **kwargs: object) -> IO[bytes]:
            raise OSError(28, "No space left on device")

        monkeypatch.setattr(tempfile, "TemporaryFile", no_space)
        spawn = FakeSpawn(FakeProcess([fakes.start(), fakes.complete()]))
        driver = RunnerDriver(tmp_path, spawn=spawn)

        report = await driver.run(_request(), asyncio.Event())

        assert spawn.calls == []
        assert not report.succeeded
        failure = report.failure()
        assert failure is not None
        assert failure.startswith("the runner couldn't start")
        assert "No space left on device" in failure

    async def test_an_unexpected_error_still_stops_the_runner(self, tmp_path: Path) -> None:
        process = FakeProcess([fakes.start()], hang=True, fail_read=RuntimeError("a bug"))

        with pytest.raises(RuntimeError, match="a bug"):
            await _drive(tmp_path, process, grace_s=0.05)

        assert process.terminated == 1
        assert process.returncode is not None

    async def test_after_an_error_a_runner_that_ignores_sigterm_is_killed(
        self, tmp_path: Path
    ) -> None:
        process = FakeProcess(
            [fakes.start()], hang=True, ignore_terminate=True, fail_read=RuntimeError("a bug")
        )

        with pytest.raises(RuntimeError, match="a bug"):
            await _drive(tmp_path, process, grace_s=0.05)

        assert (process.terminated, process.killed) == (1, 1)
        assert process.returncode == -9

    async def test_a_runner_that_closes_its_output_but_lives_on_is_stopped(
        self, tmp_path: Path
    ) -> None:
        process = FakeProcess([fakes.start()], hang=True, close_output=True)

        report, _ = await _drive(tmp_path, process, grace_s=0.05)

        assert process.terminated == 1
        assert report.failure() == "the runner closed its output but didn't exit"

    async def test_a_runner_that_cannot_start(self, tmp_path: Path) -> None:
        driver = RunnerDriver(tmp_path, spawn=_cannot_start, grace_s=0.05)
        report = await driver.run(_request(), asyncio.Event())

        assert not report.succeeded
        failure = report.failure()
        assert failure is not None
        assert failure.startswith("the runner couldn't start: ")
        assert "No such file or directory" in failure

    async def test_a_long_stderr_is_quoted_from_its_end(self, tmp_path: Path) -> None:
        stderr = "".join(f"INFO line {n}\n" for n in range(30)) + "ValueError: the real cause\n"
        process = FakeProcess([], exit_code=1, stderr=stderr.encode())

        report, _ = await _drive(tmp_path, process)

        assert report.failure() == "the runner exited 1: ValueError: the real cause"
        assert report.stderr_tail.splitlines()[-1] == "ValueError: the real cause"
        assert len(report.stderr_tail.splitlines()) == 20

    async def test_a_failed_run_relays_what_the_runner_logged_about_it(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        # The runner's error line says its log has the build's output, and the
        # lab keeps that log only while the run lasts. A build's output follows
        # its ERROR record on lines of their own, longer than any tail.
        caplog.set_level(logging.INFO, logger="lab")
        output = "".join(f"compiling part {n}\n" for n in range(1, 31))
        stderr = (
            f"{_STAMP} INFO sprt_runner.worktree: Building engine in /w: sh b.sh\n"
            f"{_STAMP} ERROR sprt_runner.worktree: Engine build failed in /w (exit 1): sh b.sh\n"
            f"stdout: {output}"
            "stderr: Traceback (most recent call last):\n"
            "ImportError: lab_engine.warm failed\n"
        )
        error = (
            "Failed to resolve engines: Engine 'lab-engine' at commit abc failed to build "
            "(exit 1): the runner's log has its output"
        )
        process = FakeProcess([fakes.error(error)], exit_code=1, stderr=stderr.encode())

        report, _ = await _drive(tmp_path, process)

        assert report.failure() == f"the runner exited 1: {error}"
        relayed = _relayed(caplog)
        assert relayed[0] == (
            logging.ERROR,
            f"{_STAMP} ERROR sprt_runner.worktree: Engine build failed in /w (exit 1): sh b.sh",
        )
        assert (logging.ERROR, "stdout: compiling part 1") in relayed
        assert (logging.ERROR, "compiling part 30") in relayed
        assert relayed[-1] == (logging.ERROR, "ImportError: lab_engine.warm failed")
        assert "Building engine" not in caplog.text

    async def test_a_crash_after_an_info_line_is_relayed_at_warning(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        # Each of the runner's INFO records is one line: what follows one is unexpected.
        caplog.set_level(logging.INFO, logger="lab")
        stderr = (
            f"{_STAMP} INFO sprt_runner.runner: Starting\n"
            "Traceback (most recent call last):\n"
            "ValueError: bad engine id\n"
        )

        await _drive(tmp_path, FakeProcess([], exit_code=1, stderr=stderr.encode()))

        assert _relayed(caplog) == [
            (logging.WARNING, "Traceback (most recent call last):"),
            (logging.WARNING, "ValueError: bad engine id"),
        ]

    async def test_a_run_that_counts_relays_nothing(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        # The runner warns of every game lost on time, which the verdict counts.
        caplog.set_level(logging.INFO, logger="lab")
        stderr = f"{_STAMP} WARNING sprt_runner.game: Engine timed out (limit 300.0 ms)\n"
        process = FakeProcess([fakes.start(), fakes.complete()], stderr=stderr.encode())

        report, _ = await _drive(tmp_path, process)

        assert report.succeeded
        assert _relayed(caplog) == []
        assert "Engine timed out" not in caplog.text

    async def test_unreadable_lines_are_skipped(self, tmp_path: Path) -> None:
        process = FakeProcess(["not json", fakes.start(), "{}", fakes.complete()])

        report, _ = await _drive(tmp_path, process)

        assert report.succeeded

    async def test_logs_the_seed_and_progress(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.INFO, logger="lab")
        process = FakeProcess(
            [fakes.start(99), fakes.progress(4, 3, 2, llr=1.25), fakes.complete()]
        )

        await _drive(tmp_path, process)

        text = caplog.text
        assert "attempt 3 fast SPRT" in text
        assert "seed 99" in text
        assert "9 games" in text
        assert "LLR 1.25" in text
