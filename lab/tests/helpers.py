"""Builders and checks shared by the lab's tests."""

from __future__ import annotations

import copy
import fcntl
import json
import os
from pathlib import Path
from typing import Any

# A long s, which Unicode's case folding makes an s, so a Mac's APFS opens
# a directory committed as shared/ with a long s in place of its s as shared/.
LONG_S = "\u017f"

# A zero width non-joiner, one of the invisible characters HFS+, the Mac's
# file system before APFS, skips in a name, as git's own check for .git
# lists them: it opens a directory committed as sha<ZWNJ>red/ as shared/.
ZWNJ = "\u200c"

# A complete, valid configuration, as the TOML file's tables.
VALID_CONFIG: dict[str, Any] = {
    "concurrency": 2,
    "book": "books/test.epd",
    "correctness": {
        "commands": [["python3", "-c", "pass"]],
        "timeout_minutes": 5,
    },
    "fast": {
        "tc": "wtime=1000,btime=1000,winc=10,binc=10",
        "elo0": 0.0,
        "elo1": 10.0,
        "alpha": 0.05,
        "beta": 0.05,
        "max_games": 100,
        "max_time_losses": 1,
        "timeout_minutes": 30,
    },
    "confirm": {
        "tc": "wtime=4000,btime=4000,winc=40,binc=40",
        "elo0": 0.0,
        "elo1": 10.0,
        "alpha": 0.05,
        "beta": 0.05,
        "max_games": 200,
        "max_time_losses": 1,
        "timeout_minutes": 60,
    },
    "anchor": {
        "tc": "wtime=1000,btime=1000,winc=10,binc=10",
        "games": 20,
        "max_time_losses": 0,
        "timeout_minutes": 15,
    },
}


def config_data(**changes: Any) -> dict[str, Any]:
    """Return a deep copy of :data:`VALID_CONFIG` with dotted keys changed.

    A value of ``...`` deletes the key, so ``config_data(**{"fast.tc": ...})``
    is a config without ``fast.tc``.
    """
    data = copy.deepcopy(VALID_CONFIG)
    for dotted, value in changes.items():
        *tables, key = dotted.split(".")
        table = data
        for name in tables:
            table = table[name]
        if value is ...:
            del table[key]
        else:
            table[key] = value
    return data


def _toml_value(value: Any) -> str:
    """Write one TOML value: a string, number, boolean or list of them."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str | int | float):
        return json.dumps(value)
    if isinstance(value, list):
        items: list[Any] = value  # type: ignore[reportUnknownVariableType]
        return "[" + ", ".join(_toml_value(item) for item in items) + "]"
    raise TypeError(f"no TOML form for {value!r}")


def toml_dumps(data: dict[str, Any]) -> str:
    """Write a TOML document: top-level keys, then one table per dict value."""
    lines: list[str] = []
    tables: list[tuple[str, dict[str, Any]]] = []
    for key, value in data.items():
        if isinstance(value, dict):
            tables.append((key, value))  # type: ignore[reportUnknownArgumentType]
        else:
            lines.append(f"{key} = {_toml_value(value)}")
    for name, table in tables:
        lines.append(f"\n[{name}]")
        lines.extend(f"{key} = {_toml_value(value)}" for key, value in table.items())
    return "\n".join(lines) + "\n"


def is_the_held_lock(fd: int, lock_file: Path) -> bool:
    """Whether ``fd`` is the open file that holds the lab's lock on ``lock_file``.

    Call it while the lock is held. Locking again through that open file
    succeeds, and changes nothing. Through any other open of the file it
    fails, so a second open of the same file isn't taken for it.
    """
    if not os.path.samestat(os.fstat(fd), lock_file.stat()):
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True
