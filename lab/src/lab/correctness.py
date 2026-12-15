"""Step 4 of ``lab attempt``: the candidate's own checks, at the candidate commit.

The commands come from the config's ``[correctness]`` table: the engine's
unit tests and its deep perft, in the repository's config. Each runs without
a shell, in ``engines/lab-engine/`` of a detached worktree at the candidate.
The worktree is made in a scratch directory outside the repository and
removed afterwards, whatever happens. So the checks see exactly the
candidate's code, never the working tree's, and leave nothing behind. A
lab/main commit holds only the engine, so uv wouldn't find the repository's
``uv.toml`` from there. A copy at the worktree's root is found instead, the
way the runner's engine builds find the real one from inside the repository,
so the checks build on the same Python. Naming it in ``UV_CONFIG_FILE``
instead would make uv ignore the user's own uv config, such as the package
index it installs from.

Each command starts in a session of its own, so it leads a process group of
its own. At the time limit, or on a stop request, the lab ends that group:
the command, and whatever it started that's still in the group (``uv run``
starts Python, which pytest may fork). A failed check refuses the attempt:
nothing about the candidate's strength was measured, so nothing is recorded.

Each command holds the lab's lock too, as the runner does (see
:mod:`lab.lock`): it inherits the open file the lock belongs to, and the
lock's record names it while it runs. Unlike the runner's, what a command
starts may inherit the file as well, so once a command has exited, whatever
is left in its process group is ended too: it would hold the lock as long as
it ran, after the lab had finished.

A lab that dies during step 4, from a SIGKILL to its pid, say, is no longer
there to end the command at its time limit. So step 4 first starts a
watchdog (see :mod:`lab.watchdog`) in a session of its own, waits until it's
ready, and tells it each command as it starts, and again once the lab can do
no more to end it. When the lab goes, the watchdog ends the process group of
the command still running, with whatever is left in it, so that the lock is
freed: SIGTERM, then SIGKILL once the grace period is up. Without a watchdog,
because it couldn't start or has exited, step 4 runs no more commands. A
process that has left that group, as a daemon does, isn't ended. If it kept
the lock's descriptor, it holds the lock until it exits, named nowhere, and
``lsof`` on the lock's file lists it; if it didn't, it runs on without the
lock.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import shlex
import shutil
import signal
import sys
import tempfile
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Literal, Protocol

from lab.config import CorrectnessSettings
from lab.git import Git, GitError, clean_environment
from lab.layout import ENGINE_DIR, UV_CONFIG
from lab.watchdog import READY

logger = logging.getLogger(__name__)

# How much of a failed command's output the log quotes.
OUTPUT_TAIL_LINES = 20

# How long a command has to exit after SIGTERM before its group gets SIGKILL.
DEFAULT_GRACE_S = 10.0

# How long the watchdog has to say it's ready, which it does once Python has
# started and imported it.
_WATCHDOG_START_S = 30.0

# How long the watchdog has to exit once the lab lets it go, beyond a grace
# period. It exits at once, since by then the lab has told it no command is
# left to end; this only bounds the wait. It also bounds the wait for one the
# lab has killed because it didn't start, and for what it wrote on stderr.
_WATCHDOG_EXIT_S = 5.0

# How much of the end of a failed command's output is read for its tail.
_TAIL_BYTES = 64 * 1024

# Variables a check mustn't inherit, beside those that point git at another
# repository. VIRTUAL_ENV names the lab's own venv when the lab runs under
# ``uv run``, and uv warns about it in another project.
_DROPPED_VARIABLES = ("VIRTUAL_ENV",)


class CheckLock(Protocol):
    """The lab's lock, which each command holds too, from its start until it exits.

    :class:`lab.lock.HeldLock`.
    """

    @property
    def fd(self) -> int:
        """The open file the lock belongs to, which each command inherits."""
        ...

    def check_started(self, pid: int) -> None:
        """Name the command in the lock's record, once it has started."""
        ...

    def check_stopped(self) -> None:
        """Take it out of the record, once it has exited."""
        ...


@dataclass(frozen=True)
class CorrectnessResult:
    """How the checks went.

    Attributes:
        passed: Whether every command exited 0 in time.
        stopped: Whether a stop request ended them.
        duration_s: Wall-clock time, from checkout to cleanup.
        message: What happened, for a person.
        ran: False if the checks couldn't run at all, for reasons that aren't
            the candidate's: its worktree couldn't be made, a command
            couldn't start, as when ``uv`` isn't on the PATH, or the checks'
            watchdog couldn't start, or exited.
    """

    passed: bool
    stopped: bool
    duration_s: float
    message: str
    ran: bool = True


@dataclass(frozen=True)
class _Failure:
    stopped: bool
    message: str
    ran: bool = True


class _WatchdogError(Exception):
    """The checks' watchdog couldn't start."""


class _Watchdog:
    """Step 4's watchdog (see :mod:`lab.watchdog`), and the lab's end of its stdin."""

    def __init__(self, process: asyncio.subprocess.Process) -> None:
        self._process = process

    @classmethod
    async def start(cls, grace_s: float) -> _Watchdog:
        """Start it, in a session of its own, so no signal meant for the lab reaches it.

        It gets no descriptor of the lab's lock, which is never inheritable,
        and only ``pass_fds`` would hand it over. Nor does it get the lab's
        stdin, stdout or stderr, which it would hold open after the lab had
        gone: each is a pipe of the lab's own.

        It starts from the lab's working directory, which ``-m`` alone would
        put first on its import path, and a ``PYTHONPATH`` holding ``.`` or
        an empty entry would put back. A ``lab/`` there with an ``__init__``,
        even an ignored ``__init__.pyc``, could then be imported in place of
        the lab, and its ``watchdog`` could say it's ready and watch nothing.
        ``-I`` is ``-E -P -s``: the watchdog's interpreter ignores ``PYTHON*``
        variables and doesn't put the directory on its path.

        Raises:
            _WatchdogError: If it didn't say it was ready.
        """
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-I",
            "-m",
            "lab.watchdog",
            str(grace_s),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        assert process.stdin is not None
        assert process.stdout is not None
        assert process.stderr is not None
        silent = False
        try:
            said = await asyncio.wait_for(process.stdout.readline(), _WATCHDOG_START_S)
        except TimeoutError:
            said, silent = b"", True
        if said == f"{READY}\n".encode():
            return cls(process)
        with contextlib.suppress(ProcessLookupError):
            process.kill()
        process.stdin.close()
        # Bounded: one stuck in the kernel wouldn't exit even after SIGKILL.
        complaint, code = b"", None
        with contextlib.suppress(TimeoutError):
            complaint = await asyncio.wait_for(process.stderr.read(), _WATCHDOG_EXIT_S)
            code = await asyncio.wait_for(process.wait(), _WATCHDOG_EXIT_S)
        if silent:
            raise _WatchdogError(f"it didn't say it was ready within {_WATCHDOG_START_S:g} s")
        if said:
            text = said.decode(errors="replace").strip()
            raise _WatchdogError(f"it said {text!r}, not {READY!r}")
        last = [line.strip() for line in complaint.decode(errors="replace").splitlines()]
        last = [line for line in last if line]
        raise _WatchdogError(last[-1] if last else f"it exited {code}")

    def exited(self) -> int | None:
        """Its exit code, or None while it runs."""
        return self._process.returncode

    def watch(self, pid: int) -> None:
        """Name a command that has started, and leads process group ``pid``."""
        self._tell(f"{pid}\n")

    def unwatch(self) -> None:
        """Say the lab can do no more to end the command named last, or what it left.

        The command has been reaped, or sent SIGKILL with its group, and
        anything it left in the group has been sent SIGKILL too, or was gone.
        """
        self._tell("-\n")

    def _tell(self, line: str) -> None:
        stdin = self._process.stdin
        assert stdin is not None
        stdin.write(line.encode())

    async def close(self, grace_s: float) -> None:
        """End its stdin, as the lab's exit would, and wait for it to exit."""
        stdin = self._process.stdin
        assert stdin is not None
        stdin.close()
        try:
            code = await asyncio.wait_for(self._process.wait(), grace_s + _WATCHDOG_EXIT_S)
        except TimeoutError:
            logger.warning("correctness: the checks' watchdog hasn't exited")
            return
        if code != 0:
            logger.warning("correctness: the checks' watchdog exited %s", code)


def _limit(minutes: float) -> str:
    """Describe a time limit, such as ``20-minute limit``."""
    if minutes >= 1.0:
        return f"{minutes:g}-minute limit"
    return f"{minutes * 60:g}-second limit"


def _environment() -> dict[str, str]:
    """The lab's environment, without what points at another repository or venv."""
    return clean_environment(drop=_DROPPED_VARIABLES)


def _last_written(output: IO[bytes]) -> bytes:
    """The end of what a command has written to its output file so far, for its tail.

    It's read without moving the file's offset, which whatever the command
    left running shares, and may still write at. Only the last part is read:
    the tail is a few lines, and one read of over 2 GiB fails on macOS. A
    line cut short by where that part starts is left out, unless it's the
    only one there: a byte more, from before the part, says whether its first
    line is whole.
    """
    fd = output.fileno()
    size = os.fstat(fd).st_size
    if size <= _TAIL_BYTES:
        return os.pread(fd, size, 0)
    lines = os.pread(fd, _TAIL_BYTES + 1, size - _TAIL_BYTES - 1).splitlines(keepends=True)
    return b"".join(lines[1:] if len(lines) > 1 else lines)


def _tail(data: bytes) -> list[str]:
    lines = [line.rstrip() for line in data.decode(errors="replace").splitlines()]
    return [line for line in lines if line][-OUTPUT_TAIL_LINES:]


def _warn_unremoved(function: Callable[..., object], path: str, error: BaseException) -> None:
    """Log what the cleanup couldn't delete, and let it go on with the rest."""
    logger.warning("correctness: couldn't remove %s: %s", path, error)


def _signal_group(pid: int, sig: signal.Signals) -> None:
    """Signal the process group a command leads, ignoring one that has already gone.

    macOS answers EPERM for a group whose only member is an exited process not
    yet reaped, and ESRCH once it is. While any member lives, its group id
    can't be handed to another process; once none does, reusing it would take
    the system's pids to wrap round within the grace period.
    """
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pid, sig)


async def _wait(
    process: asyncio.subprocess.Process, deadline: float, stop: asyncio.Event
) -> Literal["timeout", "stopped"] | None:
    """Wait for a command to exit (None), its time limit, or a stop request."""
    loop = asyncio.get_running_loop()
    exited = asyncio.ensure_future(process.wait())
    stopping = asyncio.ensure_future(stop.wait())
    try:
        done, _ = await asyncio.wait(
            {exited, stopping},
            timeout=max(0.0, deadline - loop.time()),
            return_when=asyncio.FIRST_COMPLETED,
        )
    finally:
        stopping.cancel()
    if exited in done:
        return None
    exited.cancel()
    return "stopped" if stopping in done else "timeout"


def _anything_left(pid: int) -> bool:
    """Whether any process is left in the process group a command led.

    One whose only members have exited, not yet reaped, counts as empty on
    macOS, which answers EPERM for it, and an exited process holds nothing
    open. Linux answers for such a group as for a live one until they're
    reaped, which init does at once wherever there is an init. Where nothing
    reaps orphans, as in a container whose first process isn't an init, the
    sweep then waits out its grace period.
    """
    try:
        os.killpg(pid, 0)
    except (ProcessLookupError, PermissionError):
        return False
    return True


async def _end_what_is_left(pid: int, shown: str, grace_s: float) -> None:
    """End what's left in the process group of a command that has exited: SIGTERM, then SIGKILL.

    It would hold the lab's lock, which it may have inherited, for as long as
    it ran. The SIGKILL goes out even if the wait for SIGTERM is cancelled.
    """
    if not _anything_left(pid):
        return
    logger.warning("correctness: ending what `%s` left in its process group", shown)
    _signal_group(pid, signal.SIGTERM)
    try:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + grace_s
        while _anything_left(pid) and loop.time() < deadline:
            await asyncio.sleep(0.05)
    finally:
        _signal_group(pid, signal.SIGKILL)


async def _end_group(process: asyncio.subprocess.Process, grace_s: float) -> None:
    """SIGTERM the command's whole group, then SIGKILL whatever is left, and reap the command.

    The SIGKILL goes out, and the command is reaped, even if the wait for
    SIGTERM is cancelled.
    """
    _signal_group(process.pid, signal.SIGTERM)
    try:
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(process.wait(), grace_s)
    finally:
        _signal_group(process.pid, signal.SIGKILL)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(process.wait(), grace_s)


async def _run(
    command: Sequence[str],
    workdir: Path,
    environment: dict[str, str],
    deadline: float,
    limit: str,
    stop: asyncio.Event,
    grace_s: float,
    lock: CheckLock,
    watchdog: _Watchdog,
) -> _Failure | None:
    """Run one command to the end: None if it exits 0, else why it failed."""
    shown = shlex.join(command)
    with contextlib.ExitStack() as files:
        try:
            output = files.enter_context(tempfile.TemporaryFile())
        except OSError as e:
            return _Failure(False, f"couldn't make a file for `{shown}`'s output: {e}", ran=False)
        try:
            process = await asyncio.create_subprocess_exec(
                *command,
                cwd=workdir,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=output,
                stderr=asyncio.subprocess.STDOUT,
                start_new_session=True,
                env=environment,
                pass_fds=(lock.fd,),
            )
        except OSError as e:
            return _Failure(False, f"`{shown}` couldn't start: {e}", ran=False)
        # The watchdog first: the lab could die at any moment.
        watchdog.watch(process.pid)
        lock.check_started(process.pid)
        logger.info("correctness: running `%s`", shown)
        ending: Literal["timeout", "stopped"] | None = None
        ended = False
        written = b""
        try:
            ending = await _wait(process, deadline, stop)
            if ending is None:
                if process.returncode != 0:
                    # Before what it left is ended, and can add its last words.
                    written = _last_written(output)
            else:
                try:
                    await _end_group(process, grace_s)
                finally:
                    # Sent SIGKILL by now, even if cancelled meanwhile.
                    ended = True
        finally:
            try:
                if not ended:
                    if process.returncode is None:
                        # Cancelled while it ran: end it as at its time limit.
                        await _end_group(process, grace_s)
                    else:
                        await _end_what_is_left(process.pid, shown, grace_s)
            finally:
                # It has been reaped, or sent SIGKILL: the watchdog could do
                # no more.
                watchdog.unwatch()
                if process.returncode is None:
                    # It still holds the lock, so it stays named.
                    logger.warning("correctness: `%s` didn't exit after SIGKILL", shown)
                else:
                    lock.check_stopped()
        if ending == "stopped":
            return _Failure(True, f"stopped by a signal during `{shown}`")
        if ending == "timeout":
            return _Failure(False, f"`{shown}` ran past the checks' {limit}")
        if process.returncode == 0:
            return None
    tail = _tail(written)
    logger.error("correctness: `%s` exited %s; its output ended:", shown, process.returncode)
    for line in tail:
        logger.error("  %s", line)
    exited = f"`{shown}` exited {process.returncode}"
    return _Failure(False, f"{exited}: {tail[-1]}" if tail else exited)


async def check_correctness(
    git: Git,
    candidate: str,
    settings: CorrectnessSettings,
    stop: asyncio.Event,
    *,
    lock: CheckLock,
    scratch: Path | None = None,
    grace_s: float = DEFAULT_GRACE_S,
    clock: Callable[[], float] = time.monotonic,
) -> CorrectnessResult:
    """Run the configured checks in a worktree at the candidate.

    Args:
        git: The repository.
        candidate: The commit to check.
        settings: The commands, and the time allowed for all of them.
        stop: Set to stop the checks early, as a signal handler does.
        lock: The lab's lock, which each command is handed, and named in
            while it runs.
        scratch: Where to make the worktree's directory; the system's
            temporary directory by default.
        grace_s: How long a command has to exit after SIGTERM.
        clock: Seconds, for timing the checks.

    Returns:
        Whether every command exited 0 in time.
    """
    started = clock()

    def result(passed: bool, stopped: bool, message: str, ran: bool = True) -> CorrectnessResult:
        return CorrectnessResult(passed, stopped, clock() - started, message, ran)

    # A full disk, or a temporary directory that's gone, is nothing the
    # candidate did: like a command that can't start, the checks didn't run.
    try:
        workspace = Path(tempfile.mkdtemp(prefix="lab-correctness-", dir=scratch))
    except OSError as e:
        return result(False, False, f"couldn't make a directory for the checks: {e}", ran=False)
    tree = workspace / "candidate"
    try:
        try:
            git.add_worktree(tree, candidate)
        except GitError as e:
            return result(False, False, f"couldn't check out the candidate: {e}", ran=False)
        config = git.repo / UV_CONFIG
        try:
            if config.is_file():
                shutil.copyfile(config, tree / UV_CONFIG)
        except OSError as e:
            message = f"couldn't copy {UV_CONFIG} into the candidate's worktree: {e}"
            return result(False, False, message, ran=False)
        environment = _environment()
        try:
            watchdog = await _Watchdog.start(grace_s)
        except (OSError, _WatchdogError) as e:
            return result(False, False, f"the checks' watchdog couldn't start: {e}", ran=False)
        try:
            loop = asyncio.get_running_loop()
            deadline = loop.time() + settings.timeout_minutes * 60.0
            limit = _limit(settings.timeout_minutes)
            for command in settings.commands:
                if stop.is_set():
                    return result(False, True, "stopped by a signal")
                exited = watchdog.exited()
                if exited is not None:
                    message = (
                        f"the checks' watchdog exited {exited} before `{shlex.join(command)}`: "
                        "without it, a lab killed during a check would leave the check running"
                    )
                    return result(False, False, message, ran=False)
                failure = await _run(
                    command,
                    tree / ENGINE_DIR,
                    environment,
                    deadline,
                    limit,
                    stop,
                    grace_s,
                    lock,
                    watchdog,
                )
                if failure is not None:
                    return result(False, failure.stopped, failure.message, failure.ran)
        finally:
            await watchdog.close(grace_s)
        count = len(settings.commands)
        noun = "command" if count == 1 else "commands"
        return result(True, False, f"{count} {noun} passed in {clock() - started:.1f} s")
    finally:
        if tree.exists():
            try:
                git.remove_worktree(tree)
            except GitError as e:
                logger.warning("correctness: couldn't remove the worktree at %s: %s", tree, e)
        shutil.rmtree(workspace, onexc=_warn_unremoved)
