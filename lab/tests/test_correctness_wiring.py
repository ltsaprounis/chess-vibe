"""Unit tests for how step 4 hands each command the lab's lock and tells its watchdog.

Nothing here starts a process or sends a signal: the command, the watchdog,
git's worktree and ``os.killpg`` are all stood in for.
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import signal
import sys
import time
from collections.abc import Callable
from pathlib import Path

import lab.correctness as correctness
import pytest
from lab.config import CorrectnessSettings
from lab.correctness import CorrectnessResult, check_correctness
from lab.git import Git
from lab.layout import ENGINE_DIR

from tests.fakes import FAKE_FD, FAKE_PID, FakeWatchdog

pytestmark = pytest.mark.asyncio


class StepLock:
    """Stands in for the lab's lock, recording into the step's events."""

    def __init__(self, events: list[str]) -> None:
        self.fd = FAKE_FD
        self._events = events

    def check_started(self, pid: int) -> None:
        self._events.append(f"named {pid}")

    def check_stopped(self) -> None:
        self._events.append("unnamed")


class Command:
    """A command that exits with ``code`` once the lab waits for it.

    One that's ``stuck`` doesn't exit, until ``killed()`` is called, as for a
    command that ignores SIGTERM, if ``dies_by_sigkill``.
    """

    def __init__(
        self,
        events: list[str],
        code: int = 0,
        *,
        stuck: bool = False,
        dies_by_sigkill: bool = False,
        on_wait: Callable[[], None] | None = None,
    ) -> None:
        self.pid = FAKE_PID
        self.returncode: int | None = None
        self.dies_by_sigkill = dies_by_sigkill
        self._events = events
        self._code = code
        self._stuck = stuck
        self._on_wait = on_wait
        self._killed = asyncio.Event()

    def killed(self) -> None:
        self._code = -signal.SIGKILL
        self._killed.set()

    async def wait(self) -> int:
        if self.returncode is not None:
            return self.returncode
        self._events.append("running")
        if self._on_wait is not None:
            self._on_wait()
        if self._stuck:
            await self._killed.wait()
        self.returncode = self._code
        return self._code


class Step:
    """Step 4 with everything stood in for, and what it started, told and named, in order."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.events: list[str] = []
        self.lock = StepLock(self.events)
        self.started: list[tuple[tuple[str, ...], dict[str, object]]] = []
        self.watchdog = FakeWatchdog(self.events)
        self.watchdog_error: OSError | None = None
        self.commands = [Command(self.events)]
        self.repo = tmp_path / "repo"
        self.repo.mkdir()
        self.scratch = tmp_path / "scratch"
        self.scratch.mkdir()

        async def create(*argv: str, **kwargs: object) -> object:
            self.started.append((argv, kwargs))
            if "lab.watchdog" in argv:
                if self.watchdog_error is not None:
                    raise self.watchdog_error
                return self.watchdog
            return self.commands.pop(0)

        def add_worktree(git: Git, path: Path, commit: str) -> None:
            (path / ENGINE_DIR).mkdir(parents=True)

        def remove_worktree(git: Git, path: Path) -> None:
            assert path.is_relative_to(self.scratch)
            shutil.rmtree(path)

        monkeypatch.setattr(asyncio, "create_subprocess_exec", create)
        monkeypatch.setattr(Git, "add_worktree", add_worktree)
        monkeypatch.setattr(Git, "remove_worktree", remove_worktree)

    async def run(self, *, minutes: float = 1.0, grace_s: float = 1.0) -> CorrectnessResult:
        commands = [[f"check-{n}"] for n in range(len(self.commands))]
        settings = CorrectnessSettings(commands=commands, timeout_minutes=minutes)
        return await check_correctness(
            Git(self.repo),
            "candidate",
            settings,
            asyncio.Event(),
            lock=self.lock,
            scratch=self.scratch,
            grace_s=grace_s,
        )


@pytest.fixture
def step(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Step:
    return Step(tmp_path, monkeypatch)


def _nothing_left(pid: int) -> bool:
    return False


def _record_signals(monkeypatch: pytest.MonkeyPatch, step: Step) -> list[int]:
    """Stand in for os.killpg: every group is there, and each signal is recorded.

    A SIGKILL ends a command that dies by one.
    """
    sent: list[int] = []
    commands = list(step.commands)

    def killpg(pgid: int, sig: int) -> None:
        assert pgid == FAKE_PID
        sent.append(sig)
        if sig != 0:
            step.events.append(f"signal {int(sig)}")
        if sig == signal.SIGKILL:
            for command in commands:
                if command.dies_by_sigkill:
                    command.killed()

    monkeypatch.setattr(os, "killpg", killpg)
    return sent


async def test_a_command_is_handed_the_lock_and_named_while_it_runs(
    step: Step, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(correctness, "_anything_left", _nothing_left)

    result = await step.run()

    assert result.passed, result.message
    (watchdog, _), (command, kwargs) = step.started
    assert "lab.watchdog" in watchdog
    assert command == ("check-0",)
    assert kwargs["pass_fds"] == (FAKE_FD,)
    assert kwargs["start_new_session"] is True
    # The watchdog hears of it first: the lab could die at any moment.
    assert step.events == [
        f"watchdog {FAKE_PID}",
        f"named {FAKE_PID}",
        "running",
        "watchdog -",
        "unnamed",
        "watchdog closed",
    ]
    # Line by line, as the watchdog reads them.
    assert step.watchdog.stdin.written == f"{FAKE_PID}\n-\n".encode()


async def test_the_watchdog_starts_first_in_a_session_of_its_own_without_the_lock(
    step: Step, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(correctness, "_anything_left", _nothing_left)

    await step.run(grace_s=2.5)

    argv, kwargs = step.started[0]
    # -I: -m would put the lab's working directory first on the watchdog's
    # import path, and a PYTHONPATH such as "." could put it back, so a lab/
    # there with an __init__ could be imported in place of the lab.
    assert argv == (sys.executable, "-I", "-m", "lab.watchdog", "2.5")
    assert kwargs["start_new_session"] is True
    assert not kwargs.get("pass_fds")
    # Pipes of the lab's own: none of the lab's stdin, stdout or stderr,
    # which it would hold open after the lab had gone.
    for stream in ("stdin", "stdout", "stderr"):
        assert kwargs[stream] == asyncio.subprocess.PIPE


async def test_a_command_that_would_not_die_stays_named(
    step: Step, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # It still holds the lock, as one stuck in the kernel would after
    # SIGKILL. The watchdog is let go, since nothing more can end it: a
    # SIGKILL is all it could send.
    step.commands = [Command(step.events, stuck=True)]
    sent = _record_signals(monkeypatch, step)
    started = time.monotonic()

    with caplog.at_level(logging.WARNING, logger="lab.correctness"):
        result = await step.run(minutes=0.01, grace_s=0.3)

    took = time.monotonic() - started
    assert not result.passed
    assert "unnamed" not in step.events
    assert step.watchdog.stdin.written == f"{FAKE_PID}\n-\n".encode()
    # SIGTERM, then SIGKILL, each followed by a grace period, and no more.
    assert sent == [signal.SIGTERM, signal.SIGKILL]
    assert took < 0.6 + 2 * 0.3 + 0.5
    assert "didn't exit after SIGKILL" in caplog.text
    assert "left in its process group" not in caplog.text


async def test_a_cancel_while_what_is_left_is_ended_still_unnames_the_command(
    step: Step, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The command has exited, leaving something in its group that ignores
    # SIGTERM; the step is cancelled while that gets its grace period.
    sent = _record_signals(monkeypatch, step)
    task = asyncio.ensure_future(step.run(grace_s=30.0))
    deadline = time.monotonic() + 10
    while signal.SIGTERM not in sent:
        assert time.monotonic() < deadline, "the sweep didn't start"
        await asyncio.sleep(0.01)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # The watchdog is let go only once what was left has been sent SIGKILL.
    assert step.events[-4:] == [
        f"signal {int(signal.SIGKILL)}",
        "watchdog -",
        "unnamed",
        "watchdog closed",
    ]


async def test_a_cancel_while_the_command_gets_its_grace_period_still_ends_it(
    step: Step, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # Ended at its time limit, it ignores SIGTERM, and dies by SIGKILL; the
    # step is cancelled while it has its grace period.
    step.commands = [Command(step.events, stuck=True, dies_by_sigkill=True)]
    sent = _record_signals(monkeypatch, step)
    task = asyncio.ensure_future(step.run(minutes=0.001, grace_s=30.0))
    deadline = time.monotonic() + 10
    while signal.SIGTERM not in sent:
        assert time.monotonic() < deadline, "the time limit didn't end it"
        await asyncio.sleep(0.01)

    with caplog.at_level(logging.WARNING, logger="lab.correctness"):
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    # Once, with no second round, and it's reaped, so it's no longer named.
    assert sent == [signal.SIGTERM, signal.SIGKILL]
    assert step.events[-3:] == ["watchdog -", "unnamed", "watchdog closed"]
    assert "didn't exit after SIGKILL" not in caplog.text


async def test_a_watchdog_that_cannot_start_stops_the_step_before_its_commands(
    step: Step,
) -> None:
    err = b"Traceback (most recent call last):\nModuleNotFoundError: No module named 'lab'\n"
    step.watchdog = FakeWatchdog(step.events, out=b"", err=err, exit_code=1)

    result = await step.run()

    assert not result.passed
    assert not result.ran
    assert result.message == (
        "the checks' watchdog couldn't start: ModuleNotFoundError: No module named 'lab'"
    )
    assert len(step.started) == 1
    assert step.watchdog.killed == 1


async def test_a_watchdog_the_system_cannot_start_stops_the_step(step: Step) -> None:
    # As when the Python the lab runs on has been removed.
    step.watchdog_error = FileNotFoundError(2, "No such file or directory", "python")

    result = await step.run()

    assert not result.passed
    assert not result.ran
    assert result.message == (
        "the checks' watchdog couldn't start: [Errno 2] No such file or directory: 'python'"
    )
    assert len(step.started) == 1


async def test_a_watchdog_that_says_anything_else_stops_the_step(step: Step) -> None:
    step.watchdog = FakeWatchdog(step.events, out=b"hello\n")

    result = await step.run()

    assert not result.passed
    assert not result.ran
    assert result.message == "the checks' watchdog couldn't start: it said 'hello', not 'ready'"
    assert len(step.started) == 1
    assert step.watchdog.killed == 1


@pytest.mark.parametrize("stderr_open", [True, False], ids=["stuck-in-the-kernel", "stderr-closed"])
async def test_a_watchdog_that_says_nothing_stops_the_step_in_time(
    step: Step, monkeypatch: pytest.MonkeyPatch, stderr_open: bool
) -> None:
    # It's ended, and not waited for without end: one stuck in the kernel
    # wouldn't exit even then, and would keep its stderr open.
    monkeypatch.setattr(correctness, "_WATCHDOG_START_S", 0.2)
    monkeypatch.setattr(correctness, "_WATCHDOG_EXIT_S", 0.2)
    step.watchdog = FakeWatchdog(step.events, silent=True, hang=True, stderr_open=stderr_open)
    started = time.monotonic()

    result = await step.run()

    assert not result.ran
    assert result.message == (
        "the checks' watchdog couldn't start: it didn't say it was ready within 0.2 s"
    )
    assert step.watchdog.killed == 1
    assert len(step.started) == 1
    assert time.monotonic() - started < 2.0


async def test_a_watchdog_gone_before_a_command_stops_the_step(
    step: Step, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Killed during the first command, by a pkill, say: the second mustn't
    # run without it.
    monkeypatch.setattr(correctness, "_anything_left", _nothing_left)

    def watchdog_killed() -> None:
        step.watchdog.returncode = -signal.SIGKILL

    step.commands = [Command(step.events, on_wait=watchdog_killed), Command(step.events)]

    result = await step.run()

    assert not result.passed
    assert not result.ran
    assert result.message == (
        "the checks' watchdog exited -9 before `check-1`: without it, a lab killed during a "
        "check would leave the check running"
    )
    assert len(step.started) == 2


@pytest.mark.parametrize(
    ("exit_code", "hang", "warned"),
    [
        pytest.param(1, False, "correctness: the checks' watchdog exited 1", id="exited-badly"),
        pytest.param(0, True, "correctness: the checks' watchdog hasn't exited", id="never-exits"),
    ],
)
async def test_a_watchdog_that_does_not_let_go_cleanly_is_warned_about(
    step: Step,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    exit_code: int,
    hang: bool,
    warned: str,
) -> None:
    monkeypatch.setattr(correctness, "_anything_left", _nothing_left)
    monkeypatch.setattr(correctness, "_WATCHDOG_EXIT_S", 0.1)
    step.watchdog = FakeWatchdog(step.events, exit_code=exit_code, hang=hang)

    with caplog.at_level(logging.WARNING, logger="lab.correctness"):
        result = await step.run(grace_s=0.1)

    assert result.passed, result.message
    assert [record.getMessage() for record in caplog.records] == [warned]


class TestTheOutputsEnd:
    """What's read of a failed command's output for its tail."""

    async def test_only_the_end_of_a_long_output_is_read(self, tmp_path: Path) -> None:
        # Over 2 GiB, which one read can't take on macOS. Sparse, so it
        # takes no room on disk.
        with (tmp_path / "output").open("w+b") as output:
            output.truncate(2**31 + 10)
            output.seek(0, os.SEEK_END)
            output.write(b"\nits last line\n")
            output.flush()

            data = correctness._last_written(output)  # pyright: ignore[reportPrivateUsage]

        assert len(data) <= 64 * 1024
        assert correctness._tail(data) == ["its last line"]  # pyright: ignore[reportPrivateUsage]

    @staticmethod
    def _tail_of(tmp_path: Path, written: bytes) -> list[str]:
        with (tmp_path / "output").open("w+b") as output:
            output.write(written)
            output.flush()

            data = correctness._last_written(output)  # pyright: ignore[reportPrivateUsage]

        return correctness._tail(data)  # pyright: ignore[reportPrivateUsage]

    async def test_a_line_cut_short_by_what_is_read_is_left_out(self, tmp_path: Path) -> None:
        assert self._tail_of(tmp_path, b"x" * (70 * 1024) + b"\nits last line\n") == [
            "its last line"
        ]

    async def test_a_line_that_starts_just_where_the_read_does_is_kept(
        self, tmp_path: Path
    ) -> None:
        first = b"its first whole line\n"
        window = first + b"w" * (64 * 1024 - len(first) - 1) + b"\n"

        assert self._tail_of(tmp_path, b"z" * 100 + b"\n" + window)[0] == "its first whole line"

    async def test_a_last_line_longer_than_what_is_read_is_quoted_by_its_end(
        self, tmp_path: Path
    ) -> None:
        (line,) = self._tail_of(tmp_path, b"a" * (70 * 1024) + b" the end\n")

        assert line.endswith("a the end")

    async def test_progress_written_over_itself_is_quoted_by_its_last_state(
        self, tmp_path: Path
    ) -> None:
        # A progress bar that rewrites its line with a carriage return.
        progress = b"".join(f"tests: {n % 50}%\r".encode() for n in range(12_000))

        assert self._tail_of(tmp_path, progress + b"tests: 50%")[-1] == "tests: 50%"
