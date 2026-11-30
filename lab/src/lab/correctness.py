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

Each command runs in a session of its own, so the lab can end it and every
process it started (``uv run`` starts Python, which pytest may fork) at the
time limit or on a stop request. A failed check refuses the attempt: nothing
about the candidate's strength was measured, so nothing is recorded.

Each command holds the lab's lock too, as the runner does (see
:mod:`lab.lock`): it inherits the open file the lock belongs to, and the lock's
record names it while it runs. So a lab killed during step 4 leaves the next
command refused until the check it left has ended. Unlike the runner's, what
a check starts may inherit the file as well, so whatever is left in a
command's process group once it has exited is ended too: it would hold the
lock as long as it ran, after the lab had finished. A process that leaves
that group, as a daemon does, isn't ended with it, and holds the lock, named
nowhere, until it exits; ``lsof`` on the lock's file lists it.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import shlex
import shutil
import signal
import tempfile
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol

from lab.config import CorrectnessSettings
from lab.git import Git, GitError, clean_environment
from lab.layout import ENGINE_DIR, UV_CONFIG

logger = logging.getLogger(__name__)

# How much of a failed command's output the log quotes.
OUTPUT_TAIL_LINES = 20

# How long a command has to exit after SIGTERM before its group gets SIGKILL.
DEFAULT_GRACE_S = 10.0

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
            the candidate's: its worktree couldn't be made, or a command
            couldn't start, as when ``uv`` isn't on the PATH.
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


def _limit(minutes: float) -> str:
    """Describe a time limit, such as ``20-minute limit``."""
    if minutes >= 1.0:
        return f"{minutes:g}-minute limit"
    return f"{minutes * 60:g}-second limit"


def _environment() -> dict[str, str]:
    """The lab's environment, without what points at another repository or venv."""
    return clean_environment(drop=_DROPPED_VARIABLES)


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

    One whose only members have exited, not yet reaped, counts as empty:
    macOS answers EPERM for it, and an exited process holds nothing open.
    """
    try:
        os.killpg(pid, 0)
    except (ProcessLookupError, PermissionError):
        return False
    return True


async def _end_what_is_left(pid: int, shown: str, grace_s: float) -> None:
    """End what's left in a command's process group: SIGTERM, then SIGKILL.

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
    """SIGTERM the command's whole group, then SIGKILL whatever is left."""
    _signal_group(process.pid, signal.SIGTERM)
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(process.wait(), grace_s)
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
    lock: CheckLock | None,
) -> _Failure | None:
    """Run one command to the end: None if it exits 0, else why it failed."""
    shown = shlex.join(command)
    handed = () if lock is None else (lock.fd,)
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
                pass_fds=handed,
            )
        except OSError as e:
            return _Failure(False, f"`{shown}` couldn't start: {e}", ran=False)
        if lock is not None:
            lock.check_started(process.pid)
        logger.info("correctness: running `%s`", shown)
        try:
            ending = await _wait(process, deadline, stop)
            if ending is not None:
                await _end_group(process, grace_s)
        finally:
            await _end_what_is_left(process.pid, shown, grace_s)
            if process.returncode is None:
                # Killed just now, as when the check is cancelled: reap it.
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(process.wait(), grace_s)
            # A command that wouldn't die still holds the lock, so it stays named.
            if lock is not None and process.returncode is not None:
                lock.check_stopped()
        if ending is not None:
            if ending == "stopped":
                return _Failure(True, f"stopped by a signal during `{shown}`")
            return _Failure(False, f"`{shown}` ran past the checks' {limit}")
        if process.returncode == 0:
            return None
        output.seek(0)
        tail = _tail(output.read())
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
    scratch: Path | None = None,
    grace_s: float = DEFAULT_GRACE_S,
    clock: Callable[[], float] = time.monotonic,
    lock: CheckLock | None = None,
) -> CorrectnessResult:
    """Run the configured checks in a worktree at the candidate.

    Args:
        git: The repository.
        candidate: The commit to check.
        settings: The commands, and the time allowed for all of them.
        stop: Set to stop the checks early, as a signal handler does.
        scratch: Where to make the worktree's directory; the system's
            temporary directory by default.
        grace_s: How long a command has to exit after SIGTERM.
        clock: Seconds, for timing the checks.
        lock: The lab's lock, which each command is handed, and named in
            while it runs, or None to hand it nothing.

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
        loop = asyncio.get_running_loop()
        deadline = loop.time() + settings.timeout_minutes * 60.0
        limit = _limit(settings.timeout_minutes)
        for command in settings.commands:
            if stop.is_set():
                return result(False, True, "stopped by a signal")
            failure = await _run(
                command, tree / ENGINE_DIR, environment, deadline, limit, stop, grace_s, lock
            )
            if failure is not None:
                return result(False, failure.stopped, failure.message, failure.ran)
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
