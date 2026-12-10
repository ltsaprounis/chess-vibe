"""Step 4's watchdog: it ends the check that's running if the lab dies.

``python -P -m lab.watchdog GRACE``

Step 4 starts one watchdog before its first command, in a session of its own,
so that nothing sent to the lab's terminal or process group reaches it, and
waits for it to say it's ready on stdout. It holds no descriptor of the lab's
lock. The lab keeps the other end of its stdin and writes a line there as
each command starts: the command's pid, which also names the process group
the command leads. Once the lab can do no more to end that command, or what
it left in its group, it writes ``-``: the command has been reaped, or sent
SIGKILL with its group, and anything it left has been sent SIGKILL too, or
was gone.

The watchdog reads until its stdin ends, which happens when the lab closes it
at the end of step 4, or when the lab exits, however it ends. If a command is
still named then, the lab died while it ran, and nothing else would end it:
the watchdog ends its process group, with SIGTERM, then SIGKILL once GRACE
seconds are up, or sooner once nothing is left. So a check that a killed lab
leaves running, hung or not, holds the lab's lock only that long. A process
that has left the group, as a daemon does, isn't ended.
"""

from __future__ import annotations

import contextlib
import os
import signal
import sys
import time
from collections.abc import Iterable, Sequence

# What the watchdog writes on stdout once it has started.
READY = "ready"

# How often the watchdog looks whether anything is left in the group.
_POLL_S = 0.05


def named(lines: Iterable[str]) -> int | None:
    """The process group the lab's lines leave named: its command still running.

    A line that names no command, such as 0 (the reader's own group) or 1
    (init's), changes nothing.
    """
    pgid: int | None = None
    for line in lines:
        text = line.strip()
        if text == "-":
            pgid = None
        elif text.isdigit() and int(text) > 1:
            pgid = int(text)
    return pgid


def _left(pgid: int) -> bool:
    """Whether any process is left in group ``pgid``.

    One whose only members have exited, not yet reaped, counts as empty on
    macOS, which answers EPERM for it. Linux answers for it as for a live
    group, until init reaps them, which it does at once wherever there is
    an init.
    """
    try:
        os.killpg(pgid, 0)
    except (ProcessLookupError, PermissionError):
        return False
    return True


def end_group(pgid: int, grace_s: float) -> None:
    """End process group ``pgid``: SIGTERM, then SIGKILL once ``grace_s`` is up.

    While any member is left, the group's id can't be given to another
    group, so the SIGKILL goes only to a group still there.
    """
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pgid, signal.SIGTERM)
    deadline = time.monotonic() + grace_s
    while _left(pgid):
        if time.monotonic() >= deadline:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(pgid, signal.SIGKILL)
            return
        time.sleep(_POLL_S)


def main(argv: Sequence[str] | None = None) -> int:
    """Read the lab's lines until they end, then end the command still named, if any."""
    args = sys.argv[1:] if argv is None else argv
    grace_s = float(args[0])
    print(READY, flush=True)
    pgid = named(sys.stdin)
    if pgid is not None:
        end_group(pgid, grace_s)
    return 0


if __name__ == "__main__":
    sys.exit(main())
