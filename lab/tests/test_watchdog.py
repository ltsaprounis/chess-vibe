"""Tests for step 4's watchdog, which ends the running check if the lab dies."""

from __future__ import annotations

import contextlib
import io
import os
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import lab.watchdog as watchdog
import pytest

from tests.fakes import FAKE_PID


class TestNamed:
    """Which process group the lab's lines leave named when they end."""

    def test_a_command_still_running_is_named(self) -> None:
        assert watchdog.named(["4200001\n"]) == FAKE_PID

    def test_a_command_done_is_not(self) -> None:
        assert watchdog.named(["4200001\n", "-\n"]) is None

    def test_nothing_is_named_before_a_command_starts(self) -> None:
        assert watchdog.named([]) is None

    def test_the_latest_command_is_named(self) -> None:
        assert watchdog.named(["4200001\n", "-\n", "4200002\n"]) == FAKE_PID + 1

    @pytest.mark.parametrize("line", ["0\n", "1\n", "-4200001\n", "pid\n", "\n"])
    def test_a_line_that_names_no_command_changes_nothing(self, line: str) -> None:
        # 0 would be the watchdog's own group, and 1 is init's.
        assert watchdog.named(["4200001\n", line]) == FAKE_PID
        assert watchdog.named([line]) is None


class TestEndGroup:
    """Unit tests stand in for os.killpg: only the calls are recorded."""

    @staticmethod
    def _record(monkeypatch: pytest.MonkeyPatch, gone_after: int | None) -> list[int]:
        sent: list[int] = []

        def killpg(pgid: int, sig: int) -> None:
            assert pgid == FAKE_PID
            sent.append(sig)
            probes = sent.count(0)
            if sig == 0 and gone_after is not None and probes > gone_after:
                raise ProcessLookupError(3, "No such process")

        monkeypatch.setattr(os, "killpg", killpg)
        return sent

    def test_sigterm_and_no_more_once_the_group_has_gone(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sent = self._record(monkeypatch, gone_after=2)

        watchdog.end_group(FAKE_PID, grace_s=5.0)

        assert sent == [signal.SIGTERM, 0, 0, 0]

    def test_sigkill_once_the_grace_period_is_up(self, monkeypatch: pytest.MonkeyPatch) -> None:
        sent = self._record(monkeypatch, gone_after=None)
        started = time.monotonic()

        watchdog.end_group(FAKE_PID, grace_s=0.3)

        took = time.monotonic() - started
        assert sent[0] == signal.SIGTERM
        assert sent[-1] == signal.SIGKILL
        assert set(sent[1:-1]) == {0}
        assert 0.3 <= took < 2.0

    def test_a_group_of_only_unreaped_processes_counts_as_gone(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # macOS answers EPERM for one.
        sent: list[int] = []

        def killpg(pgid: int, sig: int) -> None:
            sent.append(sig)
            if sig == 0:
                raise PermissionError(1, "Operation not permitted")

        monkeypatch.setattr(os, "killpg", killpg)

        watchdog.end_group(FAKE_PID, grace_s=5.0)

        assert sent == [signal.SIGTERM, 0]


class TestMain:
    def test_says_it_is_ready_before_it_reads(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # The lab starts no command until it has.
        said_by_then: list[str] = []

        def reading() -> Iterator[str]:
            said_by_then.append(capsys.readouterr().out)
            yield from ()

        monkeypatch.setattr(sys, "stdin", reading())

        assert watchdog.main(["2.5"]) == 0
        assert said_by_then == [f"{watchdog.READY}\n"]

    def test_ends_the_group_named_when_its_input_ends(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ended: list[tuple[int, float]] = []

        def end_group(pgid: int, grace_s: float) -> None:
            ended.append((pgid, grace_s))

        monkeypatch.setattr(watchdog, "end_group", end_group)
        monkeypatch.setattr(sys, "stdin", io.StringIO("4200001\n"))

        assert watchdog.main(["2.5"]) == 0
        assert ended == [(FAKE_PID, 2.5)]

    def test_ends_nothing_once_the_last_command_is_done(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ended: list[int] = []

        def end_group(pgid: int, grace_s: float) -> None:
            ended.append(pgid)

        monkeypatch.setattr(watchdog, "end_group", end_group)
        monkeypatch.setattr(sys, "stdin", io.StringIO("4200001\n-\n"))

        assert watchdog.main(["2.5"]) == 0
        assert ended == []


@pytest.mark.integration
class TestTheWatchdogProcess:
    """A real watchdog, ending only process groups these tests started."""

    @staticmethod
    def _group(tmp_path: Path, ignoring_sigterm: bool) -> tuple[subprocess.Popen[bytes], int]:
        """A process group as a check leaves it: a leader, and a member that may ignore SIGTERM."""
        member_pid = tmp_path / "member"
        member = "import os, signal, time\n"
        if ignoring_sigterm:
            member += "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        # The member writes its own pid, so one that ignores SIGTERM already does
        # by the time a test has its pid.
        member += f"open({str(member_pid)!r}, 'w').write(str(os.getpid()))\n"
        member += "time.sleep(60)\n"
        leader = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "import subprocess, sys, time\n"
                f"m = subprocess.Popen([sys.executable, '-c', {member!r}])\n"
                "time.sleep(60)\n",
            ],
            start_new_session=True,
        )
        deadline = time.monotonic() + 30
        while not member_pid.exists() or not member_pid.read_text():
            assert time.monotonic() < deadline, "the group didn't start in time"
            time.sleep(0.05)
        return leader, int(member_pid.read_text())

    @staticmethod
    def _watchdog(grace_s: float) -> subprocess.Popen[bytes]:
        return subprocess.Popen(
            [sys.executable, "-P", "-m", "lab.watchdog", str(grace_s)],
            stdin=subprocess.PIPE,
            start_new_session=True,
        )

    @staticmethod
    def _gone(pid: int) -> bool:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        return False

    def _wait_gone(self, pid: int, seconds: float) -> bool:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if self._gone(pid):
                return True
            time.sleep(0.05)
        return False

    def _clean_up(self, leader: subprocess.Popen[bytes], member: int) -> None:
        # While the leader is unreaped, its group's id can't be anyone else's.
        if leader.returncode is None:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(leader.pid, signal.SIGKILL)
            leader.wait()
        # It may be gone, or be reaped by init at any moment; while it's in
        # the leader's group, its pid can't be anyone else's.
        with contextlib.suppress(ProcessLookupError, PermissionError):
            if os.getpgid(member) == leader.pid:
                os.kill(member, signal.SIGKILL)

    def test_the_group_named_when_the_lab_goes_gets_sigterm(self, tmp_path: Path) -> None:
        leader, member = self._group(tmp_path, ignoring_sigterm=False)
        guard = self._watchdog(grace_s=5.0)
        try:
            assert guard.stdin is not None
            guard.stdin.write(f"{leader.pid}\n".encode())
            guard.stdin.flush()
            started = time.monotonic()

            # The lab's end of its stdin closes, as when the lab is killed.
            guard.stdin.close()

            # Reaped here at once, as init reaps a dead lab's check.
            assert leader.wait(timeout=30) == -signal.SIGTERM
            assert self._wait_gone(member, seconds=5)
            assert guard.wait(timeout=30) == 0
            # Once nothing was left, nothing waited out the grace period.
            assert time.monotonic() - started < 4.0
        finally:
            self._clean_up(leader, member)
            if guard.poll() is None:
                guard.kill()
                guard.wait()

    def test_what_ignores_sigterm_gets_sigkill_once_the_grace_period_is_up(
        self, tmp_path: Path
    ) -> None:
        leader, member = self._group(tmp_path, ignoring_sigterm=True)
        guard = self._watchdog(grace_s=1.0)
        try:
            assert guard.stdin is not None
            guard.stdin.write(f"{leader.pid}\n".encode())
            guard.stdin.flush()
            started = time.monotonic()

            guard.stdin.close()

            assert leader.wait(timeout=30) == -signal.SIGTERM
            assert self._wait_gone(member, seconds=10)
            assert guard.wait(timeout=30) == 0
            assert time.monotonic() - started >= 1.0
        finally:
            self._clean_up(leader, member)
            if guard.poll() is None:
                guard.kill()
                guard.wait()

    def test_a_command_done_is_left_alone(self, tmp_path: Path) -> None:
        leader, member = self._group(tmp_path, ignoring_sigterm=False)
        guard = self._watchdog(grace_s=1.0)
        try:
            assert guard.stdin is not None
            guard.stdin.write(f"{leader.pid}\n-\n".encode())
            guard.stdin.close()

            assert guard.wait(timeout=30) == 0
            assert leader.poll() is None
            assert not self._gone(member)
        finally:
            self._clean_up(leader, member)

    def test_nothing_is_signalled_while_the_lab_lives(self, tmp_path: Path) -> None:
        leader, member = self._group(tmp_path, ignoring_sigterm=False)
        guard = self._watchdog(grace_s=1.0)
        try:
            assert guard.stdin is not None
            guard.stdin.write(f"{leader.pid}\n".encode())
            guard.stdin.flush()
            time.sleep(1.0)

            assert guard.poll() is None
            assert leader.poll() is None
            assert not self._gone(member)

            guard.stdin.write(b"-\n")
            guard.stdin.close()
            assert guard.wait(timeout=30) == 0
        finally:
            self._clean_up(leader, member)
            if guard.poll() is None:
                guard.kill()
                guard.wait()
