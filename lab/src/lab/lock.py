"""One lab command at a time in a repository, the runners it starts included.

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
goes with the lab, and a runner the lab left running doesn't keep the next
command out.

The lab hands the file to every runner it starts, so the lock stays held
while a runner runs, even once the lab has gone. That's what happens when
the lab alone is killed, by a SIGKILL to its pid, say: its runner plays on
until it next writes a line, then cleans up and stops, and until then the
next command is refused. No pid decides whether a runner still runs, so a
pid the system has since given another process can't mislead it. The file
names the lab's pid and, while a runner runs, the runner's, for the
refusal's message.

The lock can't see a runner started some other way, such as from the web
UI's SPRT page, which shares the machine the same way, so don't start runs
there while the lab runs.
"""

from __future__ import annotations

import fcntl
import logging
import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from lab.refusal import Refused

logger = logging.getLogger(__name__)

LOCK_NAME = "lab.lock"

# How much of the lock file a refusal reads: its record is two short lines.
_RECORD_LIMIT = 256

_RECORD_LINE = re.compile(r"(lab|runner) ([0-9]+)")


def _write(fd: int, text: str) -> None:
    """Replace the lock file's record with ``text``.

    The record only names pids for a refusal's message, and the lock is the
    open file itself, so a record that can't be written stops nothing.
    """
    data = text.encode()
    try:
        os.pwrite(fd, data, 0)
        os.ftruncate(fd, len(data))
    except OSError as e:
        logger.warning("Couldn't write the lab's pids into %s: %s", LOCK_NAME, e)


class HeldLock:
    """The lab's lock, held by a command, and the record of who holds it.

    Making one records the lab's pid.

    Attributes:
        fd: The open file the lock belongs to. The processes the lab starts
            don't inherit it, unless the lab hands it to one, as it does to
            each runner.
    """

    def __init__(self, fd: int) -> None:
        self.fd = fd
        self._lab = f"lab {os.getpid()}\n"
        _write(fd, self._lab)

    def runner_started(self, pid: int) -> None:
        """Name a runner the lab has handed the lock to, beside the lab, while it runs."""
        _write(self.fd, f"{self._lab}runner {pid}\n")

    def runner_stopped(self) -> None:
        """Take the runner out of the record, once it has exited."""
        _write(self.fd, self._lab)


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


def _busy(record: bytes) -> Refused:
    """The refusal for a lock held by another command, or by a runner it started."""
    pids: dict[str, str] = {}
    for line in record.decode(errors="replace").splitlines():
        found = _RECORD_LINE.fullmatch(line)
        if found is not None:
            pids[found[1]] = found[2]
    holder = f"another lab command is running in this repository (pid {pids.get('lab', 'unknown')})"
    runner = pids.get("runner")
    if runner is None:
        return Refused("busy", f"{holder}: wait for it to finish")
    return Refused(
        "busy",
        f"{holder}, with the runner it started (pid {runner}): wait for it to finish. If that "
        "command was killed, its runner holds the lock until it stops by itself, at its next "
        "line of output, usually within a game",
    )


@contextmanager
def exclusive(directory: Path) -> Iterator[HeldLock]:
    """Hold the lab's lock in ``directory``, or refuse if a command or its runner holds it.

    Args:
        directory: The repository's git directory.

    Yields:
        The lock, which the command hands to each runner it starts.

    Raises:
        Refused: If another lab command holds the lock, or a runner one
            started does. Its message gives their pids.
    """
    fd = _open(directory)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise _busy(os.pread(fd, _RECORD_LIMIT, 0)) from None
        yield HeldLock(fd)
    finally:
        os.close(fd)
