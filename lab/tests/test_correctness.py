"""Integration tests for step 4: the candidate's own checks, in a worktree at the candidate."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import lab.correctness as correctness
import pytest
from lab.config import CorrectnessSettings
from lab.correctness import CheckLock, CorrectnessResult, check_correctness
from lab.git import Git
from lab.lock import LOCK_NAME, exclusive

from tests.fakes import FAKE_PID, FakeWatchdog
from tests.repos import commit_files, git, init_repo

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

PYTHON = sys.executable


@pytest.fixture
def repo(tmp_path: Path) -> tuple[Path, str]:
    root = init_repo(tmp_path / "repo")
    commit_files(root, {"engines/lab-engine/engine.py": "v1\n", "shared/lib.py": "x\n"}, "base")
    candidate = commit_files(root, {"engines/lab-engine/engine.py": "v2\n"}, "candidate")
    # The base is checked out, so a check that read the working tree, not
    # the candidate, would see v1.
    git(root, "checkout", "-q", "HEAD~1")
    return root, candidate


@pytest.fixture
def scratch(tmp_path: Path) -> Path:
    """Where the checks make their worktree, beside a file that must survive them."""
    (tmp_path / "keep.txt").write_text("keep\n")
    path = tmp_path / "scratch"
    path.mkdir()
    return path


async def _check(
    repo: tuple[Path, str],
    scratch: Path,
    commands: list[list[str]],
    *,
    minutes: float = 1.0,
    stop: asyncio.Event | None = None,
    stop_after_s: float | None = None,
    candidate: str | None = None,
    lock: CheckLock | None = None,
    grace_s: float = 2.0,
) -> CorrectnessResult:
    root, default_candidate = repo
    settings = CorrectnessSettings(commands=commands, timeout_minutes=minutes)

    event = stop or asyncio.Event()
    if stop_after_s is not None:
        asyncio.get_running_loop().call_later(stop_after_s, event.set)
    with contextlib.ExitStack() as held:
        if lock is None:
            # The lab's lock in a git directory of the test's own.
            lock_dir = scratch.parent / "lock-dir"
            lock_dir.mkdir(exist_ok=True)
            lock = held.enter_context(exclusive(lock_dir))
        return await check_correctness(
            Git(root),
            candidate or default_candidate,
            settings,
            event,
            lock=lock,
            scratch=scratch,
            grace_s=grace_s,
        )


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _wait_until_gone(pid: int, seconds: float = 5.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if not _alive(pid):
            return True
        time.sleep(0.05)
    return False


async def test_runs_in_the_engine_directory_at_the_candidate(
    repo: tuple[Path, str], scratch: Path
) -> None:
    probe = "import pathlib, sys; sys.exit(pathlib.Path('engine.py').read_text() != 'v2\\n')"

    result = await _check(repo, scratch, [[PYTHON, "-c", probe], [PYTHON, "-c", "pass"]])

    assert result.passed
    assert not result.stopped
    assert result.message.startswith("2 commands passed in ")
    assert result.duration_s > 0


async def test_a_failing_command_fails_the_check(repo: tuple[Path, str], scratch: Path) -> None:
    # The output is computed, so the command's own text, which the message
    # quotes, can't contain it.
    command = [
        PYTHON,
        "-c",
        "print('first line'); print('boom:', 1 + 2, 'tests failed'); raise SystemExit(3)",
    ]

    result = await _check(repo, scratch, [command])

    assert not result.passed
    assert not result.stopped
    assert result.ran
    assert result.message.endswith("` exited 3: boom: 3 tests failed")


async def test_a_failure_is_quoted_by_its_own_last_line_not_by_what_it_left(
    repo: tuple[Path, str], scratch: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # What the command left writes to the same output as it's ended, after
    # the command's own last line. That line is computed, so the command's
    # text, which the log quotes too, can't contain it.
    chatty = (
        "import signal, sys, time\n"
        "def stop(*_):\n"
        "    for _ in range(25):\n"
        "        print('INFO: Shutting down server', flush=True)\n"
        "    sys.exit(0)\n"
        "signal.signal(signal.SIGTERM, stop)\n"
        "time.sleep(60)\n"
    )
    failing = (
        "import subprocess, sys, time\n"
        f"subprocess.Popen([{PYTHON!r}, '-c', {chatty!r}])\n"
        "time.sleep(0.5)\n"
        "print('1 failed,', 40 + 1, 'passed', flush=True)\n"
        "sys.exit(1)\n"
    )

    with caplog.at_level(logging.ERROR, logger="lab.correctness"):
        result = await _check(repo, scratch, [[PYTHON, "-c", failing]])

    assert result.message.endswith("` exited 1: 1 failed, 41 passed")
    quoted = [record.getMessage() for record in caplog.records]
    assert quoted[-1] == "  1 failed, 41 passed"


async def test_a_failure_with_a_long_output_is_quoted_by_its_end(
    repo: tuple[Path, str], scratch: Path
) -> None:
    # Over 2 GiB of output, which one read can't take on macOS. Sparse, so it
    # takes no room on disk: the command moves the offset it shares with
    # the lab's file, and writes its last line there.
    command = [
        PYTHON,
        "-c",
        "import os, sys; os.lseek(1, 2**31 + 10, os.SEEK_SET); "
        "print(); print('boom:', 1 + 2); sys.exit(1)",
    ]

    result = await _check(repo, scratch, [command])

    assert not result.passed
    assert result.message.endswith("` exited 1: boom: 3")


async def test_stops_at_the_first_failure(
    repo: tuple[Path, str], scratch: Path, tmp_path: Path
) -> None:
    marker = tmp_path / "second-ran"

    result = await _check(
        repo,
        scratch,
        [[PYTHON, "-c", "raise SystemExit(1)"], [PYTHON, "-c", f"open({str(marker)!r}, 'w')"]],
    )

    assert not result.passed
    assert not marker.exists()


async def test_a_command_that_cannot_start(repo: tuple[Path, str], scratch: Path) -> None:
    result = await _check(repo, scratch, [["no-such-command-for-the-lab"]])

    assert not result.passed
    assert not result.ran
    assert "couldn't start" in result.message


async def test_the_time_limit_ends_the_command_and_its_children(
    repo: tuple[Path, str], scratch: Path, tmp_path: Path
) -> None:
    pids = tmp_path / "pids"
    script = (
        "import os, subprocess, sys, time\n"
        f"child = subprocess.Popen([{PYTHON!r}, '-c', 'import time; time.sleep(60)'])\n"
        f"open({str(pids)!r}, 'w').write(f'{{os.getpid()}} {{child.pid}}')\n"
        "time.sleep(60)\n"
    )

    started = time.monotonic()

    result = await _check(repo, scratch, [[PYTHON, "-c", script]], minutes=0.03)

    assert time.monotonic() - started < 10
    assert not result.passed
    assert not result.stopped
    assert "1.8-second limit" in result.message
    command_pid, child_pid = (int(pid) for pid in pids.read_text().split())
    assert _wait_until_gone(command_pid)
    assert _wait_until_gone(child_pid)


async def test_the_time_limit_sends_sigterm_first(
    repo: tuple[Path, str], scratch: Path, tmp_path: Path
) -> None:
    marker = tmp_path / "terminated"
    script = (
        "import signal, sys, time\n"
        "def stop(signum, frame):\n"
        f"    open({str(marker)!r}, 'w').write('SIGTERM')\n"
        "    sys.exit(0)\n"
        "signal.signal(signal.SIGTERM, stop)\n"
        "time.sleep(60)\n"
    )

    result = await _check(repo, scratch, [[PYTHON, "-c", script]], minutes=0.02)

    assert not result.passed
    assert marker.read_text() == "SIGTERM"


@pytest.mark.parametrize("name", ["VIRTUAL_ENV", "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"])
async def test_the_checks_do_not_inherit_the_labs_environment(
    repo: tuple[Path, str], scratch: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    monkeypatch.setenv(name, "/somewhere/else")
    probe = f"import os, sys; sys.exit({name!r} in os.environ)"

    result = await _check(repo, scratch, [[PYTHON, "-c", probe]])

    assert result.passed


async def test_the_checks_find_the_repositorys_uv_config(
    repo: tuple[Path, str], scratch: Path
) -> None:
    # The worktree sits outside the repository, where uv wouldn't find its
    # uv.toml: a copy at the worktree's root is found instead.
    root, _ = repo
    config = 'python-preference = "system"\n'
    (root / "uv.toml").write_text(config)
    copy = "pathlib.Path('../../uv.toml')"
    probe = f"import pathlib, sys; sys.exit({copy}.read_text() != {config!r})"

    assert (await _check(repo, scratch, [[PYTHON, "-c", probe]])).passed


async def test_without_a_uv_config_the_worktree_gets_none(
    repo: tuple[Path, str], scratch: Path
) -> None:
    probe = "import pathlib, sys; sys.exit(pathlib.Path('../../uv.toml').exists())"

    assert (await _check(repo, scratch, [[PYTHON, "-c", probe]])).passed


async def test_the_checks_dont_name_a_uv_config(
    repo: tuple[Path, str], scratch: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Naming it in UV_CONFIG_FILE would make uv ignore the user's own config,
    # such as the package index it installs from.
    root, _ = repo
    (root / "uv.toml").write_text('python-preference = "system"\n')
    monkeypatch.delenv("UV_CONFIG_FILE", raising=False)
    probe = "import os, sys; sys.exit('UV_CONFIG_FILE' in os.environ)"

    assert (await _check(repo, scratch, [[PYTHON, "-c", probe]])).passed


async def test_a_uv_config_the_environment_names_is_kept(
    repo: tuple[Path, str], scratch: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    root, _ = repo
    (root / "uv.toml").write_text('python-preference = "system"\n')
    mine = str(tmp_path / "mine.toml")
    monkeypatch.setenv("UV_CONFIG_FILE", mine)
    probe = f"import os, sys; sys.exit(os.environ.get('UV_CONFIG_FILE') != {mine!r})"

    assert (await _check(repo, scratch, [[PYTHON, "-c", probe]])).passed


async def test_a_stop_before_the_checks_runs_nothing(
    repo: tuple[Path, str], scratch: Path, tmp_path: Path
) -> None:
    stop = asyncio.Event()
    stop.set()
    marker = tmp_path / "ran"

    result = await _check(repo, scratch, [[PYTHON, "-c", f"open({str(marker)!r}, 'w')"]], stop=stop)

    assert (result.passed, result.stopped) == (False, True)
    assert result.message == "stopped by a signal"
    assert not marker.exists()


async def test_a_command_that_ignores_sigterm_is_killed(
    repo: tuple[Path, str], scratch: Path, tmp_path: Path
) -> None:
    pid_file = tmp_path / "pid"
    script = (
        "import os, signal, time\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        f"open({str(pid_file)!r}, 'w').write(str(os.getpid()))\n"
        "time.sleep(60)\n"
    )

    result = await _check(repo, scratch, [[PYTHON, "-c", script]], minutes=0.02)

    assert not result.passed
    assert _wait_until_gone(int(pid_file.read_text()))


async def test_a_stop_request_ends_the_check(repo: tuple[Path, str], scratch: Path) -> None:
    started = time.monotonic()

    result = await _check(
        repo, scratch, [[PYTHON, "-c", "import time; time.sleep(60)"]], stop_after_s=0.5
    )

    assert not result.passed
    assert result.stopped
    assert "stopped" in result.message
    assert time.monotonic() - started < 20


async def test_leaves_nothing_behind(repo: tuple[Path, str], scratch: Path, tmp_path: Path) -> None:
    root, _ = repo

    await _check(repo, scratch, [[PYTHON, "-c", "raise SystemExit(1)"]])

    assert list(scratch.iterdir()) == []
    assert (tmp_path / "keep.txt").read_text() == "keep\n"
    assert git(root, "worktree", "list", "--porcelain").count("worktree ") == 1


async def test_files_the_checks_leave_are_removed_with_the_worktree(
    repo: tuple[Path, str], scratch: Path
) -> None:
    root, _ = repo
    leave = "import pathlib; pathlib.Path('.venv').mkdir(); pathlib.Path('.venv/x').write_text('x')"

    result = await _check(repo, scratch, [[PYTHON, "-c", leave]])

    assert result.passed
    assert list(scratch.iterdir()) == []
    assert git(root, "worktree", "list", "--porcelain").count("worktree ") == 1


async def test_a_candidate_that_cannot_be_checked_out(
    repo: tuple[Path, str], scratch: Path
) -> None:
    result = await _check(repo, scratch, [[PYTHON, "-c", "pass"]], candidate="0" * 40)

    assert not result.passed
    assert not result.ran
    assert "couldn't check out" in result.message
    assert list(scratch.iterdir()) == []


async def test_a_workspace_that_cannot_be_made(repo: tuple[Path, str], tmp_path: Path) -> None:
    # A full disk, or a scratch directory that's gone: nothing the candidate did.
    result = await _check(repo, tmp_path / "gone", [[PYTHON, "-c", "pass"]])

    assert not result.passed
    assert not result.ran
    assert "couldn't make a directory" in result.message


async def test_a_file_for_the_output_that_cannot_be_made(
    repo: tuple[Path, str], scratch: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "gone"))

    result = await _check(repo, scratch, [[PYTHON, "-c", "pass"]])

    assert not result.passed
    assert not result.ran
    assert "couldn't make a file for" in result.message
    assert list(scratch.iterdir()) == []


async def test_a_uv_config_that_cannot_be_copied(repo: tuple[Path, str], scratch: Path) -> None:
    root, _ = repo
    config = root / "uv.toml"
    config.write_text('python-preference = "system"\n')
    config.chmod(0o000)
    try:
        result = await _check(repo, scratch, [[PYTHON, "-c", "pass"]])
    finally:
        config.chmod(0o600)

    assert not result.passed
    assert not result.ran
    assert "couldn't copy" in result.message
    assert list(scratch.iterdir()) == []


async def test_a_workspace_that_cannot_be_removed_is_logged(
    repo: tuple[Path, str], scratch: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # A check leaves a directory beside the worktree that it then makes
    # read-only, so its file can't be deleted.
    stuck = (
        "import os, pathlib; d = pathlib.Path('../../../stuck'); d.mkdir(); "
        "(d / 'file').write_text('x'); os.chmod(d, 0o500)"
    )
    try:
        with caplog.at_level(logging.WARNING, logger="lab.correctness"):
            result = await _check(repo, scratch, [[PYTHON, "-c", stuck]])

        assert result.passed
        assert "couldn't remove" in caplog.text
        assert str(Path("stuck") / "file") in caplog.text
    finally:
        for directory in scratch.glob("*/stuck"):
            directory.chmod(0o700)


@pytest.mark.parametrize(
    "pythonpath",
    [
        pytest.param(None, id="no-pythonpath"),
        # "." is the watchdog's working directory, and so is an empty entry.
        pytest.param(".", id="pythonpath-dot"),
        pytest.param(os.pathsep, id="pythonpath-empty"),
    ],
)
async def test_the_watchdog_is_the_labs_own_not_one_in_its_working_directory(
    repo: tuple[Path, str],
    scratch: Path,
    isolated_cwd: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pythonpath: str | None,
) -> None:
    # The watchdog starts from the lab's working directory, which -m puts
    # first on its import path, and a PYTHONPATH can put back. A lab/ there
    # with an __init__, even an ignored __init__.pyc, would then be the lab,
    # and its watchdog.py could say it's ready and watch nothing. Only -I
    # keeps it out. PYTHONSAFEPATH does what -P does, and the watchdog gets
    # the lab's environment, so it would hide a missing flag.
    monkeypatch.delenv("PYTHONSAFEPATH", raising=False)
    if pythonpath is None:
        monkeypatch.delenv("PYTHONPATH", raising=False)
    else:
        monkeypatch.setenv("PYTHONPATH", pythonpath)
    imported = tmp_path / "imported"
    record = f"open({str(imported)!r}, 'a').write(__file__ + '\\n')\n"
    planted = isolated_cwd / "lab"
    planted.mkdir()
    (planted / "__init__.py").write_text(record)
    (planted / "watchdog.py").write_text(
        f"{record}import sys\nprint('ready', flush=True)\nsys.stdin.read()\n"
    )

    result = await _check(repo, scratch, [[PYTHON, "-c", "pass"]])

    assert not imported.exists(), f"the watchdog imported {imported.read_text()}"
    assert result.passed, result.message


class TestTheLabsLock:
    """Each command holds the lab's lock while it runs, and what it leaves in its group is ended."""

    async def test_a_command_holds_the_lock_and_is_named_while_it_runs(
        self, repo: tuple[Path, str], scratch: Path, tmp_path: Path
    ) -> None:
        lock_dir = tmp_path / "git-dir"
        lock_dir.mkdir()
        record = lock_dir / LOCK_NAME
        seen = tmp_path / "seen"
        with exclusive(lock_dir) as held:
            probe = (
                "import os\n"
                f"inode = os.fstat({held.fd}).st_ino\n"
                f"record = open({str(record)!r}).read()\n"
                f"open({str(seen)!r}, 'w').write(f'{{inode}} {{os.getpid()}}\\n{{record}}')\n"
            )

            result = await _check(repo, scratch, [[PYTHON, "-c", probe]], lock=held)

            after = record.read_text()
        assert result.passed, result.message
        first, *named = seen.read_text().splitlines()
        inode, pid = first.split()
        assert int(inode) == record.stat().st_ino
        assert named == [f"lab {os.getpid()}", f"check {pid}"]
        assert after == f"lab {os.getpid()}\n"

    async def test_a_command_that_would_not_die_stays_named(
        self,
        repo: tuple[Path, str],
        scratch: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # It still holds the lock, as one stuck in the kernel would after
        # SIGKILL. Its fake pid is above any the system hands out.
        class Stuck:
            pid = FAKE_PID
            returncode: int | None = None

            async def wait(self) -> int:
                await asyncio.Event().wait()
                raise AssertionError("it never exits")

        told: list[str] = []

        async def start(*argv: object, **kwargs: object) -> Stuck | FakeWatchdog:
            return FakeWatchdog(told) if "lab.watchdog" in argv else Stuck()

        monkeypatch.setattr(asyncio, "create_subprocess_exec", start)
        lock_dir = tmp_path / "git-dir"
        lock_dir.mkdir()
        with exclusive(lock_dir) as held:
            result = await _check(repo, scratch, [["stuck"]], minutes=0.01, lock=held)

            record = (lock_dir / LOCK_NAME).read_text()
        assert not result.passed
        assert record == f"lab {os.getpid()}\ncheck {FAKE_PID}\n"
        # The watchdog is let go: a SIGKILL is all it could send.
        assert told == [f"watchdog {FAKE_PID}", "watchdog -", "watchdog closed"]

    @pytest.mark.parametrize(
        ("code", "child"),
        [
            pytest.param(0, "import time; time.sleep(60)", id="passed"),
            pytest.param(1, "import time; time.sleep(60)", id="failed"),
            pytest.param(
                0,
                "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                "time.sleep(60)",
                id="ignoring-sigterm",
            ),
        ],
    )
    async def test_what_a_command_leaves_running_ends_with_it(
        self,
        repo: tuple[Path, str],
        scratch: Path,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
        code: int,
        child: str,
    ) -> None:
        # In the command's process group, it would hold the lab's lock after
        # the lab had finished, and refuse every command after it.
        pids = tmp_path / "pids"
        script = (
            "import subprocess, sys, time\n"
            f"child = subprocess.Popen([{PYTHON!r}, '-c', {child!r}], close_fds=False)\n"
            "time.sleep(0.5)\n"
            f"open({str(pids)!r}, 'w').write(str(child.pid))\n"
            f"sys.exit({code})\n"
        )
        lock_dir = tmp_path / "git-dir"
        lock_dir.mkdir()
        with (
            caplog.at_level(logging.WARNING, logger="lab.correctness"),
            exclusive(lock_dir) as held,
        ):
            result = await _check(repo, scratch, [[PYTHON, "-c", script]], lock=held)

        assert result.passed == (code == 0)
        assert _wait_until_gone(int(pids.read_text()), seconds=1.0)
        with exclusive(lock_dir):
            pass
        # The one sign on stderr that the lab ended something a check left.
        warned = [
            record
            for record in caplog.records
            if record.getMessage().endswith("left in its process group")
        ]
        assert [record.levelno for record in warned] == [logging.WARNING]

    async def test_what_is_left_gets_its_grace_period_and_no_more(
        self, repo: tuple[Path, str], scratch: Path, tmp_path: Path
    ) -> None:
        # SIGTERM first, so it can clean up; once it has gone, nothing waits
        # out the rest of the grace period.
        marker = tmp_path / "cleaned-up"
        pids = tmp_path / "pids"
        tidy = (
            "import pathlib, signal, sys, time\n"
            "def stop(*_):\n"
            f"    pathlib.Path({str(marker)!r}).touch()\n"
            "    sys.exit(0)\n"
            "signal.signal(signal.SIGTERM, stop)\n"
            "time.sleep(60)\n"
        )
        script = (
            "import subprocess, time\n"
            f"child = subprocess.Popen([{PYTHON!r}, '-c', {tidy!r}])\n"
            "time.sleep(0.5)\n"
            f"open({str(pids)!r}, 'w').write(str(child.pid))\n"
        )
        started = time.monotonic()

        result = await _check(repo, scratch, [[PYTHON, "-c", script]], grace_s=10.0)

        assert result.passed, result.message
        assert marker.exists()
        assert time.monotonic() - started < 8.0
        assert _wait_until_gone(int(pids.read_text()), seconds=1.0)

    async def test_the_watchdog_lets_go_with_the_step(
        self, repo: tuple[Path, str], scratch: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # It starts before the first command, and exits once the step ends,
        # having ended nothing.
        real = asyncio.create_subprocess_exec
        started: list[tuple[tuple[Any, ...], asyncio.subprocess.Process]] = []

        async def start(*argv: Any, **kwargs: Any) -> asyncio.subprocess.Process:
            process = await real(*argv, **kwargs)
            started.append((argv, process))
            return process

        monkeypatch.setattr(asyncio, "create_subprocess_exec", start)

        result = await _check(repo, scratch, [[PYTHON, "-c", "pass"], [PYTHON, "-c", "pass"]])

        assert result.passed, result.message
        (watchdog, process), *commands = started
        assert "lab.watchdog" in watchdog
        assert process.returncode == 0
        assert [command.returncode for _, command in commands] == [0, 0]

    async def test_a_command_that_leaves_nothing_running_is_not_warned_about(
        self, repo: tuple[Path, str], scratch: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.WARNING, logger="lab.correctness"):
            result = await _check(repo, scratch, [[PYTHON, "-c", "pass"]])

        assert result.passed
        assert "left in its process group" not in caplog.text

    async def test_a_group_of_only_unreaped_processes_counts_as_empty(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # macOS answers EPERM for one, and an exited process holds nothing.
        # Linux answers as for a live group until init reaps them.
        def refuse(pid: int, sig: int) -> None:
            raise PermissionError(1, "Operation not permitted")

        monkeypatch.setattr(os, "killpg", refuse)

        assert not correctness._anything_left(FAKE_PID)  # pyright: ignore[reportPrivateUsage]

    async def test_a_cancelled_check_ends_what_it_started_and_is_unnamed(
        self, repo: tuple[Path, str], scratch: Path, tmp_path: Path
    ) -> None:
        # Nothing cancels step 4 today, but a check cancelled on the way out
        # mustn't leave anything holding the lock, or named in its record.
        # Both the command and what it started ignore SIGTERM.
        pids = tmp_path / "pids"
        stubborn = (
            "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)"
        )
        script = (
            "import signal, subprocess, time\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            f"child = subprocess.Popen([{PYTHON!r}, '-c', {stubborn!r}], close_fds=False)\n"
            "time.sleep(0.5)\n"
            f"open({str(pids)!r}, 'w').write(str(child.pid))\n"
            "time.sleep(60)\n"
        )
        lock_dir = tmp_path / "git-dir"
        lock_dir.mkdir()
        with exclusive(lock_dir) as held:
            task = asyncio.ensure_future(_check(repo, scratch, [[PYTHON, "-c", script]], lock=held))
            deadline = time.monotonic() + 30
            while not pids.exists():
                assert time.monotonic() < deadline, "the check didn't start in time"
                await asyncio.sleep(0.05)

            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

            after = (lock_dir / LOCK_NAME).read_text()
        assert after == f"lab {os.getpid()}\n"
        assert _wait_until_gone(int(pids.read_text()), seconds=1.0)
        with exclusive(lock_dir):
            pass
