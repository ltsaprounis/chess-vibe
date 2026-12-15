"""``lab log``: every ledger entry written up in Markdown, for people to read.

A table with a row for each entry, then a section for each: what was tried,
why, and how it ended. The results come from the ledger. The title and the
reasons come from the commit message of the change tested, written before
the test: the ledger names the commit, and a commit's hash covers its
message.

Text from either is escaped, so Markdown in it shows as it was written: a
title can't add a row to the table, and a message can't pass for a section.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from lab.elo import describe_elo
from lab.git import Repo
from lab.layout import ENGINE_DIR, LAB_MAIN_BRANCH
from lab.ledger import AnchorEntry, AttemptEntry, Entry
from lab.preflight import list_paths, read_ledger, require_lab_main
from lab.report import SECONDS_PER_HOUR, describe_match
from lab.verdict import UNRECORDED

_TABLE_HEAD = (
    "| # | Experiment | Verdict | Fast SPRT (Elo) | Confirmation (Elo) | Hours |\n"
    "|---|---|---|---|---|---|"
)

# What Markdown can take as formatting in the middle of a line, HTML and
# GitHub's tables and strikethrough included. The last two are in an address
# that GitHub makes a link by itself, taking the backslashes after them as
# part of the address, so that they show and escape nothing.
_MARKUP = re.compile(r"[\\`*_\[<|~&]|:(?=//)|(?<=www)\.")


def _plain(text: str) -> str:
    """Text as one line of Markdown that shows it as it is."""
    return _MARKUP.sub(r"\\\g<0>", " ".join(text.split()))


def _verbatim(text: str) -> str:
    """Text as a Markdown code block, its fence longer than any run of backticks in the text."""
    longest = max((len(run) for run in re.findall("`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}text\n{text}\n{fence}"


@dataclass(frozen=True)
class _Change:
    """What git has of the change an attempt tested.

    Attributes:
        title: Its commit's subject. The attempt's hypothesis if the commit
            has no message, or is gone.
        message: The rest of its commit message, or empty.
        files: Which files it changed, and how to see it, in Markdown.
    """

    title: str
    message: str
    files: str


def _change(git: Repo, entry: AttemptEntry) -> _Change:
    """Look up the change an attempt tested."""
    commit = entry.candidate[:12]
    if git.commit(entry.candidate) is None:
        gone = f"unknown: its commit, `{commit}`, isn't in the repository"
        return _Change(entry.hypothesis, "", gone)
    subject, *rest = re.split(r"\n\s*\n", git.message(entry.candidate), maxsplit=1)
    changed = git.changed_paths(entry.base, entry.candidate)
    files = list_paths([path.removeprefix(f"{ENGINE_DIR}/") for path in changed])
    return _Change(
        subject or entry.hypothesis, "".join(rest), f"{_plain(files)} (`git show {commit}`)"
    )


def _verdict(entry: Entry) -> str:
    if isinstance(entry, AttemptEntry):
        return entry.verdict
    return entry.outcome if entry.milestone is None else f"milestone {entry.milestone}"


def _hours(entry: Entry) -> str:
    return f"{entry.duration_s / SECONDS_PER_HOUR:.1f}"


def _row(entry: Entry, title: str, fast: str, confirm: str) -> str:
    """An entry's row in the table."""
    reasons = f" ({', '.join(entry.reasons)})" if entry.reasons else ""
    cells = (str(entry.id), title, f"{_verdict(entry)}{reasons}", fast, confirm, _hours(entry))
    return f"| {' | '.join(cells)} |"


def _run(entry: Entry) -> str:
    """When an entry ran, for how long, and on which harness."""
    return (
        f"- **Run:** {entry.started_at:%Y-%m-%d %H:%M} UTC, {_hours(entry)} hours, "
        f"harness commit `{entry.harness[:12]}`"
    )


def _sprt(entry: AttemptEntry, name: str) -> str:
    """One of an attempt's SPRTs, for its cell in the table."""
    stage = next((stage for stage in entry.stages if stage.name == name), None)
    if stage is None:
        # An attempt the lab never got to record itself is recorded without
        # its SPRTs, however far they got.
        return "not recorded" if UNRECORDED in entry.reasons else "not run"
    if stage.result is None:
        return f"no result, {stage.games} games"
    elo = describe_elo(
        stage.wins, stage.losses, stage.draws, stage.elo, stage.elo_lower, stage.elo_upper
    )
    return f"{elo}, {stage.games} games"


def _attempt(git: Repo, entry: AttemptEntry) -> tuple[str, str]:
    """An attempt's row in the table, and its section."""
    change = _change(git, entry)
    title = _plain(change.title)
    blocks = [
        f"## {entry.id}. {title}: {_verdict(entry)}",
        f"**Hypothesis:** {_plain(entry.hypothesis)}",
        f"- **Result:** {_plain(entry.message)}\n- **Changed:** {change.files}\n{_run(entry)}",
    ]
    if change.message:
        blocks[2:2] = ["**Commit message:**", _verbatim(change.message)]
    row = _row(entry, title, _sprt(entry, "fast"), _sprt(entry, "confirm"))
    return row, "\n\n".join(blocks)


def _anchor(entry: AnchorEntry) -> tuple[str, str]:
    """An anchor run's row in the table, and its section."""
    title = "Anchor run"
    lines = [
        f"- **Result:** {_plain(entry.message)}",
        *(f"- **Against {m.opponent}:** {describe_match(m)}" for m in entry.matches),
        _run(entry),
    ]
    section = f"## {entry.id}. {title}: {_verdict(entry)}\n\n" + "\n".join(lines)
    return _row(entry, title, "", ""), section


def log_text(git: Repo) -> str:
    """Write up every entry in lab/main's ledger, oldest first.

    Args:
        git: The repository.

    Returns:
        The log, in Markdown, ending with a newline.

    Raises:
        Refused: If lab/main doesn't exist, or its ledger can't be read.
    """
    tip = require_lab_main(git)
    entries = [
        _attempt(git, entry) if isinstance(entry, AttemptEntry) else _anchor(entry)
        for entry in read_ledger(git, tip).entries
    ]
    if entries:
        table = "\n".join([_TABLE_HEAD, *(row for row, _ in entries)])
        written = [table, *(section for _, section in entries)]
    else:
        written = ["Nothing is recorded yet."]
    blocks = [
        "# Lab experiments",
        f"Written by `lab log` from the ledger on {LAB_MAIN_BRANCH} at `{tip[:12]}`. Don't edit "
        "it: `lab log` writes it afresh each time.",
        "An attempt's title, hypothesis and commit message were written before its test, by "
        "whoever proposed the change, so a result they claim is only a claim. The verdicts and "
        "results come from the ledger, and `lab report` prints any warnings about it. Only what "
        "the lab recorded is here: no refusals, and no run still going.",
        *written,
    ]
    return "\n\n".join(blocks) + "\n"
