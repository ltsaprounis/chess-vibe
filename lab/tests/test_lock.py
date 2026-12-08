"""Tests for running one lab command at a time in a repository, its runner included."""

from __future__ import annotations

import logging
import os
import subprocess
import sys
from pathlib import Path

import lab.lock as lock
import pytest
from lab.lock import LOCK_NAME, exclusive
from lab.refusal import Refused

from tests.fakes import FAKE_PID


def test_a_second_command_is_refused_while_the_first_runs(tmp_path: Path) -> None:
    with exclusive(tmp_path), pytest.raises(Refused) as caught, exclusive(tmp_path):
        pass

    assert caught.value.check == "busy"
    # Something a killed command started may hold it, named nowhere.
    assert caught.value.message == (
        f"another lab command is running in this repository (pid {os.getpid()}): wait for "
        "it to finish. If that command has gone, something it started still holds the "
        f"lock: `lsof {tmp_path / LOCK_NAME}` lists what has its file open"
    )
    assert (tmp_path / LOCK_NAME).exists()


def test_the_lock_is_released_at_the_end(tmp_path: Path) -> None:
    with exclusive(tmp_path):
        pass

    with exclusive(tmp_path):
        pass


def test_the_lock_is_released_by_an_error(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError), exclusive(tmp_path):
        raise RuntimeError("boom")

    with exclusive(tmp_path):
        pass


def test_records_the_holder(tmp_path: Path) -> None:
    with exclusive(tmp_path):
        assert (tmp_path / LOCK_NAME).read_text() == f"lab {os.getpid()}\n"


def test_a_shorter_record_replaces_a_longer_one(tmp_path: Path) -> None:
    (tmp_path / LOCK_NAME).write_text("lab 99999999\nrunner 99999998\nsomething else\n")

    with exclusive(tmp_path):
        assert (tmp_path / LOCK_NAME).read_text() == f"lab {os.getpid()}\n"


def test_names_the_runner_beside_the_lab_while_it_runs(tmp_path: Path) -> None:
    with exclusive(tmp_path) as held:
        held.runner_started(FAKE_PID)
        assert (tmp_path / LOCK_NAME).read_text() == f"lab {os.getpid()}\nrunner {FAKE_PID}\n"

        held.runner_stopped()
        assert (tmp_path / LOCK_NAME).read_text() == f"lab {os.getpid()}\n"


def test_a_second_command_is_told_about_the_runner(tmp_path: Path) -> None:
    with exclusive(tmp_path) as held:
        held.runner_started(FAKE_PID)
        with pytest.raises(Refused) as caught, exclusive(tmp_path):
            pass

    assert caught.value.check == "busy"
    assert caught.value.message == (
        f"another lab command is running in this repository (pid {os.getpid()}), with the "
        f"runner it started (pid {FAKE_PID}): wait for it to finish. If that command was "
        "killed, its runner holds the lock until it stops by itself, at its next line of "
        "output, usually within a game"
    )


def test_names_a_check_beside_the_lab_while_it_runs(tmp_path: Path) -> None:
    with exclusive(tmp_path) as held:
        held.check_started(FAKE_PID)
        assert (tmp_path / LOCK_NAME).read_text() == f"lab {os.getpid()}\ncheck {FAKE_PID}\n"

        held.check_stopped()
        assert (tmp_path / LOCK_NAME).read_text() == f"lab {os.getpid()}\n"


def _still_there(pgid: int) -> bool:
    return True


def _gone(pgid: int) -> bool:
    return False


def test_a_second_command_is_told_how_to_end_a_check_still_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Step 4's command leads a process group of its own, which its pid
    # names, and an attempt killed during step 4 hasn't been recorded.
    monkeypatch.setattr(lock, "_group_left", _still_there)
    with exclusive(tmp_path) as held:
        held.check_started(FAKE_PID)
        with pytest.raises(Refused) as caught, exclusive(tmp_path):
            pass

    message = caught.value.message
    assert caught.value.check == "busy"
    assert f"pid {os.getpid()}" in message
    assert f"step 4's check it started (pid {FAKE_PID})" in message
    assert "If that command was killed, its check holds the lock until it ends by itself" in message
    assert "Once the lab's own pid has gone" in message
    assert f"`pgrep -g {FAKE_PID}`" in message
    assert f"`kill -- -{FAKE_PID}`" in message
    assert "can be made again" in message
    assert "runner it started" not in message


def test_a_check_whose_group_has_gone_is_not_advised_to_be_killed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Its id may belong to another group by now.
    monkeypatch.setattr(lock, "_group_left", _gone)
    with exclusive(tmp_path) as held:
        held.check_started(FAKE_PID)
        with pytest.raises(Refused) as caught, exclusive(tmp_path):
            pass

    message = caught.value.message
    assert caught.value.check == "busy"
    assert f"step 4's check it started (pid {FAKE_PID}) has ended" in message
    assert f"`lsof {tmp_path / LOCK_NAME}`" in message
    assert "kill" not in message


@pytest.mark.integration
@pytest.mark.parametrize(
    ("group", "left"),
    [
        # pytest's own group, which is only looked at, never signalled.
        pytest.param(os.getpgrp(), True, id="ours"),
        pytest.param(FAKE_PID, False, id="gone"),
        # `kill -- -0` would reach the reader's own group, and 1 is init's.
        pytest.param(0, False, id="zero"),
        pytest.param(1, False, id="init"),
        pytest.param(2**80, False, id="too-large"),
    ],
)
def test_whether_a_check_has_anything_left(group: int, left: bool) -> None:
    assert lock._group_left(group) is left  # pyright: ignore[reportPrivateUsage]


def test_hands_out_the_locked_file(tmp_path: Path) -> None:
    with exclusive(tmp_path) as held:
        assert os.path.samestat(os.fstat(held.fd), (tmp_path / LOCK_NAME).stat())
        assert not os.get_inheritable(held.fd)


@pytest.mark.parametrize(
    "closed",
    [
        pytest.param((0,), id="stdin"),
        pytest.param((1,), id="stdout"),
        pytest.param((2,), id="stderr"),
        pytest.param((0, 1, 2), id="all-three"),
    ],
)
def test_the_lock_is_never_stdin_stdout_or_stderr(tmp_path: Path, closed: tuple[int, ...]) -> None:
    # A lab started with one of them closed would open the lock in its place.
    # The runner's own stdin, stdout or stderr would then replace it, and the
    # runner would hold nothing.
    saved = {fd: os.dup(fd) for fd in closed}
    try:
        for fd in closed:
            os.close(fd)
        with exclusive(tmp_path) as held:
            assert held.fd > 2
            assert not os.get_inheritable(held.fd)
            assert os.path.samestat(os.fstat(held.fd), (tmp_path / LOCK_NAME).stat())
            for fd in closed:
                with pytest.raises(OSError):
                    os.fstat(fd)
            with pytest.raises(Refused), exclusive(tmp_path):
                pass
    finally:
        for fd, copy in saved.items():
            os.dup2(copy, fd)
            os.close(copy)


@pytest.mark.parametrize(
    "data",
    [
        pytest.param(b"", id="empty"),
        pytest.param(b"garbage\n\x00\xff", id="garbage"),
        pytest.param(b"lab twelve\nrunner -4200004\nlab\n", id="not-pids"),
        pytest.param(b"lab 4200012 4200013\nrunner 4200007x\n", id="more-than-a-pid"),
    ],
)
def test_a_record_it_cannot_read_still_refuses(tmp_path: Path, data: bytes) -> None:
    with exclusive(tmp_path):
        (tmp_path / LOCK_NAME).write_bytes(data)
        with pytest.raises(Refused) as caught, exclusive(tmp_path):
            pass

    assert caught.value.check == "busy"
    assert "(pid unknown)" in caught.value.message
    assert "runner it started" not in caught.value.message


def test_a_record_it_cannot_write_is_logged_not_raised(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def full(fd: int, data: bytes, offset: int) -> int:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "pwrite", full)
    with exclusive(tmp_path) as held:
        held.runner_started(FAKE_PID)
        held.runner_stopped()
        with pytest.raises(Refused), exclusive(tmp_path):
            pass

    assert caplog.text.count("No space left on device") == 3
    assert all(record.levelno == logging.WARNING for record in caplog.records)
    assert all(record.name == lock.__name__ for record in caplog.records)


@pytest.mark.integration
class TestHeldByTheRunner:
    """The lock stays held while a process the lab handed it to runs, even after the lab is gone."""

    @staticmethod
    def _start(pass_fds: tuple[int, ...]) -> subprocess.Popen[bytes]:
        # Waits for its stdin to close, then exits.
        return subprocess.Popen(
            [sys.executable, "-c", "import sys; sys.stdin.read()"],
            stdin=subprocess.PIPE,
            pass_fds=pass_fds,
        )

    @staticmethod
    def _end(child: subprocess.Popen[bytes]) -> None:
        assert child.stdin is not None
        child.stdin.close()
        child.wait(timeout=30)

    def test_a_process_handed_the_lock_holds_it_after_the_lab_lets_go(self, tmp_path: Path) -> None:
        with exclusive(tmp_path) as held:
            child = self._start((held.fd,))
            held.runner_started(child.pid)
        try:
            with pytest.raises(Refused) as caught, exclusive(tmp_path):
                pass

            assert caught.value.check == "busy"
            assert f"runner it started (pid {child.pid})" in caught.value.message
        finally:
            self._end(child)

        with exclusive(tmp_path):
            pass

    def test_a_process_not_handed_the_lock_does_not_hold_it(self, tmp_path: Path) -> None:
        with exclusive(tmp_path):
            child = self._start(())
        try:
            with exclusive(tmp_path):
                pass
        finally:
            self._end(child)
