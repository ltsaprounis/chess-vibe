"""One lab command at a time in a repository, the runners and checks it starts included.

Two at once would share the machine: each runner plays ``concurrency`` games
at once at the config's time controls, so their engines would think less in
the time their clocks give them. More time losses than ``max_time_losses``
reject a candidate or flag an anchor run, and each engine tree gets one of
each. And once the first has written ``refs/lab/pending``, a second command
would take it for the record of a command that died, and record it as failed
while the first still runs. ``lab attempt`` and ``lab anchor`` each hold an
exclusive lock on ``lab.lock`` in the repository's git directory, shared by
all its worktrees, while they run.

The lock belongs to the open file, not to a process: it goes when the last
process that has the file open closes it, however each one ends. That's how
``flock`` works on a local filesystem. A network filesystem may emulate it
with locks that belong to a process, as Linux's NFS does, and then the lock
goes with the lab, and a runner or check the lab left running doesn't keep
the next command out.

The lab hands the file to every runner it starts, and to each of step 4's
commands, so the lock stays held while one runs, even once the lab has
gone. That's what happens when the lab alone is killed, by a SIGKILL to its
pid, say: its runner plays on until it next writes a line, then cleans up
and stops, and a check runs on until it ends, and until then the next
command is refused. No pid decides whether one still runs, so a pid the
system has since given another process can't mislead it. The file names
the lab's pid and, while a runner or a check runs, its pid too, for the
refusal's message. That record can be out of date: a lab killed as it
starts a runner or a check hasn't named it yet, and a killed lab's pids
stay there until the next command to take the lock replaces them. So the
refusal also says how to list what holds the lock.

The lock can't see a runner started some other way, such as from the web
UI's SPRT page, which shares the machine the same way, so don't start runs
there while the lab runs.
"""

from __future__ import annotations

import fcntl
import logging
import os
import re
import shlex
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from lab.refusal import Refused

logger = logging.getLogger(__name__)

LOCK_NAME = "lab.lock"

# How much of the lock file a refusal reads: its record is two short lines.
_RECORD_LIMIT = 256

_RECORD_LINE = re.compile(r"(lab|runner|check) ([0-9]+)")


class HeldLock:
    """The lab's lock, held by a command, and the record of who holds it.

    Making one records the lab's pid.

    Attributes:
        fd: The open file the lock belongs to. The processes the lab starts
            don't inherit it, unless the lab hands it to one, as it does to
            each runner and each of step 4's commands.
    """

    def __init__(self, fd: int) -> None:
        self.fd = fd
        self._lab = f"lab {os.getpid()}\n"
        self._record = ""
        self._write(self._lab)

    def runner_started(self, pid: int) -> None:
        """Name a runner the lab has handed the lock to, beside the lab, while it runs."""
        self._write(f"{self._lab}runner {pid}\n")

    def runner_stopped(self) -> None:
        """Take the runner out of the record, once it has exited."""
        self._write(self._lab)

    def check_started(self, pid: int) -> None:
        """Name one of step 4's commands, handed the lock, beside the lab, while it runs."""
        self._write(f"{self._lab}check {pid}\n")

    def check_stopped(self) -> None:
        """Take the command out of the record, once it has exited."""
        self._write(self._lab)

    def lab_stopped(self) -> None:
        """Clear the record as the lab lets go of the lock, if it names only the lab.

        Anything else it names, such as a runner or a check the lab couldn't
        stop, still holds the lock, so it stays named.
        """
        if self._record == self._lab:
            self._write("")

    def _write(self, record: str) -> None:
        """Replace the lock file's record with ``record``.

        The old record goes first, so a command that reads it meanwhile finds
        no pids, rather than some of the old ones beside the new. The record
        only names pids for a refusal's message, and the lock is the open file
        itself, so a record that can't be written stops nothing.
        """
        self._record = record
        data = record.encode()
        try:
            os.ftruncate(self.fd, 0)
            if data:
                os.pwrite(self.fd, data, 0)
        except OSError as e:
            logger.warning("Couldn't write the lab's pids into %s: %s", LOCK_NAME, e)


def _open(directory: Path) -> int:
    """Open the lock file, at a descriptor above stdin, stdout and stderr.

    A lab started with one of those closed would otherwise open the file in
    its place. The runner, started with its own stdin, stdout and stderr,
    would then get one of those there instead, and hold no lock.
    """
    fd = os.open(directory / LOCK_NAME, os.O_RDWR | os.O_CREAT, 0o644)
    if fd > 2:
        return fd
    try:
        return fcntl.fcntl(fd, fcntl.F_DUPFD_CLOEXEC, 3)
    finally:
        os.close(fd)


def _group_left(pgid: int) -> bool:
    """Whether process group ``pgid`` still has a process in it, for a refusal's wording only.

    While it has, the system can't give its id to another group, so it's
    safe to advise killing it. 0 and 1 never are: ``kill -- -0`` signals the
    reader's own group.
    """
    if pgid <= 1:
        return False
    try:
        os.killpg(pgid, 0)
    except (ProcessLookupError, OverflowError):
        return False
    except PermissionError:
        # It's there, if only as an exited process not yet reaped.
        return True
    return True


def _busy(record: bytes, lock_file: Path) -> Refused:
    """The refusal for a lock held by another command, or by a runner or check it started.

    The pids come from the record, which can be out of date, so the message
    also says how to list what holds the lock.
    """
    pids: dict[str, str] = {}
    for line in record.decode(errors="replace").splitlines():
        found = _RECORD_LINE.fullmatch(line)
        if found is not None:
            pids[found[1]] = found[2]
    holder = f"another lab command is running in this repository (pid {pids.get('lab', 'unknown')})"
    listed = f"`lsof {shlex.quote(str(lock_file))}` lists what has its file open"
    check = pids.get("check")
    if check is not None and not _group_left(int(check)):
        return Refused(
            "busy",
            f"{holder}, and step 4's check it started (pid {check}) has ended, but something "
            f"it started still holds the lock: {listed}",
        )
    if check is not None:
        # Each check leads a process group of its own, which its pid names.
        return Refused(
            "busy",
            f"{holder}, with step 4's check it started (pid {check}): wait for it to finish. "
            "If that command was killed, its check holds the lock until it ends by itself. "
            f"Once the lab's own pid has gone, `pgrep -g {check}` lists what's left of the "
            f"check, and `kill -- -{check}` ends it: an attempt killed during its checks "
            "hasn't been recorded, so it can be made again. If it has already ended, something "
            f"else holds the lock: {listed}",
        )
    runner = pids.get("runner")
    if runner is None:
        return Refused(
            "busy",
            f"{holder}: wait for it to finish. If that command has gone, something it started "
            f"still holds the lock: {listed}",
        )
    return Refused(
        "busy",
        f"{holder}, with the runner it started (pid {runner}): wait for it to finish. If that "
        "command was killed, its runner holds the lock until it stops by itself, at its next "
        "line of output, usually within a game. If it has already stopped, something else "
        f"holds the lock: {listed}",
    )


@contextmanager
def exclusive(directory: Path) -> Iterator[HeldLock]:
    """Hold the lab's lock in ``directory``, or refuse if a command, or what it started, does.

    Args:
        directory: The repository's git directory.

    Yields:
        The lock, which the command hands to each runner and check it starts.
        The record names the command until it lets go of the lock, and after
        that while a runner or check it started still holds it.

    Raises:
        Refused: If another lab command holds the lock, or a runner or a
            check one started does. Its message gives their pids as the
            record names them, and the ``lsof`` command that lists what holds
            the lock.
    """
    fd = _open(directory)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise _busy(os.pread(fd, _RECORD_LIMIT, 0), directory / LOCK_NAME) from None
        held = HeldLock(fd)
        try:
            yield held
        finally:
            held.lab_stopped()
    finally:
        os.close(fd)
