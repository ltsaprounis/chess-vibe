"""Tests for ``lab log``: every ledger entry written up in Markdown."""

from __future__ import annotations

import pytest
from lab.layout import ENGINE_DIR, LAB_MAIN, RECORDED_REF
from lab.ledger import LEDGER_PATH, Ledger
from lab.log import log_text
from lab.refusal import Refused

from tests.entries import anchor, attempt, match, stage
from tests.fake_repo import FakeRepo
from tests.history import record_anchor, record_attempt


@pytest.fixture
def git() -> FakeRepo:
    """A repository where ``lab init`` has started lab/main, with nothing recorded yet."""
    repo = FakeRepo()
    start = repo.add_commit({f"{ENGINE_DIR}/engine.py": "v1\n"})
    repo.refs[LAB_MAIN] = repo.refs[RECORDED_REF] = start
    return repo


def _rows(text: str) -> list[str]:
    """The table's rows, without its header."""
    return [line for line in text.splitlines() if line.startswith("| ")][1:]


def _section(text: str, number: int) -> str:
    """One entry's section, from its heading to the next one's."""
    _, found = text.split(f"\n## {number}. ")
    return f"## {number}. " + found.split(f"\n## {number + 1}. ")[0]


LOST_EVERY_GAME = {
    "result": "H0",
    "games": 12,
    "wins": 0,
    "losses": 12,
    "draws": 0,
    "llr": -2.95,
    "elo": None,
    "elo_lower": None,
    "elo_upper": None,
    "outcome": "reject",
    "reasons": ["time_losses", "h0"],
}
NO_RESULT = {
    "result": None,
    "games": 5,
    "wins": 3,
    "losses": 1,
    "draws": 1,
    "llr": None,
    "terminations": None,
    "elo": None,
    "elo_lower": None,
    "elo_upper": None,
    "outcome": "fail",
    "reasons": ["interrupted"],
}


def test_a_full_log(git: FakeRepo) -> None:
    first = record_attempt(
        git,
        attempt(
            hypothesis="Good captures first cut more of the tree",
            message="accepted: fast SPRT H1 after 100 games; confirmation SPRT H1 after 100 games",
        ),
        message="Order captures first\n\nMoves come in no order.\n\n- This sorts them.\n",
    )
    record_anchor(
        git,
        anchor(
            message="milestone 1: lab/main at ffffffffffff is clearly stronger than random-engine"
        ),
    )
    third = record_attempt(
        git,
        attempt(
            hypothesis="Bad captures waste time",
            verdict="rejected",
            reasons=["time_losses", "h0"],
            stages=[stage("fast", **LOST_EVERY_GAME)],
            message="rejected: at the fast SPRT, H0 after 12 games; SPRT accepted H0",
        ),
        message="Prune bad captures\n",
    )
    fourth = record_attempt(
        git,
        attempt(
            hypothesis="Checks need a deeper look",
            verdict="failed",
            reasons=["interrupted"],
            stages=[stage("fast", **NO_RESULT)],
            message="failed: at the fast SPRT, the runner was stopped by a signal",
        ),
        message="Extend checks\n",
    )
    tip = git.refs[LAB_MAIN]

    assert (
        log_text(git)
        == f"""\
# Lab experiments

Written by `lab log` from the ledger on lab/main at `{tip[:12]}`. Don't edit it: `lab log` \
writes it afresh each time.

An attempt's title, hypothesis and commit message were written before its test, by whoever \
proposed the change, so a result they claim is only a claim. The verdicts and results come from \
the ledger, and `lab report` prints any warnings about it. Only what the lab recorded is here: no \
refusals, and no run still going.

| # | Experiment | Verdict | Fast SPRT (Elo) | Confirmation (Elo) | Hours |
|---|---|---|---|---|---|
| 1 | Order captures first | accepted | +70.4 [+20.1, +122.7], 100 games | \
+70.4 [+20.1, +122.7], 100 games | 1.5 |
| 2 | Anchor run | milestone 1 |  |  | 1.5 |
| 3 | Prune bad captures | rejected (time_losses, h0) | -inf [-inf, -inf], 12 games | \
not run | 1.5 |
| 4 | Extend checks | failed (interrupted) | no result, 5 games | not run | 1.5 |

## 1. Order captures first: accepted

**Hypothesis:** Good captures first cut more of the tree

**Commit message:**

```text
Moves come in no order.

- This sorts them.
```

- **Result:** accepted: fast SPRT H1 after 100 games; confirmation SPRT H1 after 100 games
- **Changed:** engine.py (`git show {first.candidate[:12]}`)
- **Run:** 2026-11-13 15:00 UTC, 1.5 hours, harness commit `dddddddddddd`

## 2. Anchor run: milestone 1

- **Result:** milestone 1: lab/main at ffffffffffff is clearly stronger than random-engine
- **Against random-engine:** W 19 L 0 D 1, Elo +636.0 [+390.0, +inf]
- **Run:** 2026-11-13 15:00 UTC, 1.5 hours, harness commit `dddddddddddd`

## 3. Prune bad captures: rejected

**Hypothesis:** Bad captures waste time

- **Result:** rejected: at the fast SPRT, H0 after 12 games; SPRT accepted H0
- **Changed:** engine.py (`git show {third.candidate[:12]}`)
- **Run:** 2026-11-13 15:00 UTC, 1.5 hours, harness commit `dddddddddddd`

## 4. Extend checks: failed

**Hypothesis:** Checks need a deeper look

- **Result:** failed: at the fast SPRT, the runner was stopped by a signal
- **Changed:** engine.py (`git show {fourth.candidate[:12]}`)
- **Run:** 2026-11-13 15:00 UTC, 1.5 hours, harness commit `dddddddddddd`
"""
    )


def test_an_empty_ledger(git: FakeRepo) -> None:
    text = log_text(git)

    assert text.startswith("# Lab experiments\n\n")
    assert text.endswith("\n\nNothing is recorded yet.\n")
    assert "|" not in text


@pytest.mark.parametrize(
    ("written", "shown"),
    [
        pytest.param("cut a | b", r"cut a \| b", id="table-cell"),
        pytest.param("a *fast* _cut_", r"a \*fast\* \_cut\_", id="emphasis"),
        pytest.param("drop `qsearch`", r"drop \`qsearch\`", id="code"),
        pytest.param("depth <b> & &lt;", r"depth \<b> \& \&lt;", id="html"),
        pytest.param("see [a](b)", r"see \[a](b)", id="link"),
        pytest.param("~~cut~~", r"\~\~cut\~\~", id="strikethrough"),
        pytest.param("a \\| b", r"a \\\| b", id="backslash"),
        # GitHub links these itself, and takes what's escaped after them as Markdown.
        pytest.param("see https://a.b/c_d<b>", r"see https\://a.b/c\_d\<b>", id="address"),
        pytest.param("see www.a.b/c_d<b>", r"see www\.a.b/c\_d\<b>", id="www-address"),
    ],
)
def test_markdown_in_a_title_or_a_hypothesis_is_only_text(
    git: FakeRepo, written: str, shown: str
) -> None:
    record_attempt(git, attempt(hypothesis=f"{written}\nand more"), message=f"{written}\nand more")

    text = log_text(git)

    assert _rows(text)[0].startswith(f"| 1 | {shown} and more | accepted | ")
    assert f"\n## 1. {shown} and more: accepted\n" in text
    assert f"\n**Hypothesis:** {shown} and more\n" in text


def test_markdown_in_a_result_is_only_text(git: FakeRepo) -> None:
    record_attempt(git, attempt(message="failed: `git worktree remove <path>`"))
    record_anchor(git, anchor(message="failed: no <path>"))

    text = log_text(git)

    assert "\n- **Result:** failed: \\`git worktree remove \\<path>\\`\n" in text
    assert "\n- **Result:** failed: no \\<path>\n" in text


@pytest.mark.parametrize(
    ("body", "fence"),
    [
        pytest.param("Plain.", "```", id="no-backticks"),
        pytest.param("Sorts `moves`.", "```", id="a-short-run"),
        pytest.param("Sorts `moves`:\n```\n## 2. Another: accepted", "````", id="a-fence"),
        pytest.param("`````", "``````", id="a-longer-fence"),
    ],
)
def test_a_commit_message_cant_end_its_block(git: FakeRepo, body: str, fence: str) -> None:
    record_attempt(git, attempt(), message=f"A title\n\n{body}\n")

    assert f"\n\n{fence}text\n{body}\n{fence}\n\n- **Result:** " in log_text(git)


def test_a_commit_message_keeps_its_layout(git: FakeRepo) -> None:
    # git takes a line with only spaces as blank, so it ends the title too.
    body = "  Indented.\n\n\n\tTabbed | *plain*"
    record_attempt(git, attempt(), message=f"A title\n \n{body}\n")

    text = log_text(git)

    assert "\n## 1. A title: accepted\n" in text
    assert f"\n```text\n{body}\n```\n" in text


def test_a_commit_without_a_message_takes_its_hypothesis_as_its_title(git: FakeRepo) -> None:
    record_attempt(git, attempt(hypothesis="Order captures by MVV-LVA"), message="\n")

    text = log_text(git)

    assert "\n## 1. Order captures by MVV-LVA: accepted\n" in text
    assert "**Commit message:**" not in text
    assert "```" not in text


def test_a_change_git_no_longer_has(git: FakeRepo) -> None:
    gone = record_attempt(
        git,
        attempt(hypothesis="Prune more", verdict="rejected", reasons=["h0"]),
        message="Prune bad captures\n\nWhy.\n",
    )
    del git.commits[gone.candidate]

    text = log_text(git)

    assert _rows(text)[0].startswith("| 1 | Prune more | rejected (h0) | ")
    assert _section(text, 1).startswith(
        "## 1. Prune more: rejected\n\n**Hypothesis:** Prune more\n"
    )
    assert (
        f"\n- **Changed:** unknown: its commit, `{gone.candidate[:12]}`, isn't in the repository\n"
        in text
    )


def test_the_files_a_change_touched_are_named_from_the_engine(git: FakeRepo) -> None:
    tip = git.refs[LAB_MAIN]
    paths = ("src/lab_engine/__init__.py", "src/lab_engine/search.py")
    candidate = git.add_commit({f"{ENGINE_DIR}/{path}": "v2\n" for path in paths}, [tip], "Two")
    ledger = Ledger.parse("").append(attempt(base=tip, candidate=candidate))
    git.refs[LAB_MAIN] = git.add_commit({LEDGER_PATH: ledger}, [candidate])

    # Markdown would show __init__.py as init.py, in bold.
    shown = r"src/lab\_engine/\_\_init\_\_.py, src/lab\_engine/search.py"
    assert f"\n- **Changed:** {shown} (`git show {candidate[:12]}`)\n" in log_text(git)


@pytest.mark.parametrize(
    ("reason", "shown"),
    [
        # The lab died during the SPRTs, so nothing says how far they got.
        pytest.param("unrecorded", "not recorded", id="the-lab-died"),
        pytest.param("interrupted", "not run", id="stopped-before-the-first"),
    ],
)
def test_an_attempt_recorded_without_its_sprts(git: FakeRepo, reason: str, shown: str) -> None:
    record_attempt(
        git, attempt(verdict="failed", reasons=[reason], stages=[]), message="Extend checks"
    )

    assert _rows(log_text(git)) == [
        f"| 1 | Extend checks | failed ({reason}) | {shown} | {shown} | 1.5 |"
    ]


def test_an_anchor_run_lists_every_match(git: FakeRepo) -> None:
    lost = match(
        "milestone 1",
        games=3,
        wins=2,
        losses=0,
        draws=1,
        terminations=None,
        elo=None,
        elo_lower=None,
        elo_upper=None,
        outcome="fail",
        reasons=["runner"],
    )
    unclean = match(outcome="reject", reasons=["time_losses"])
    record_anchor(
        git,
        anchor(milestone=None, outcome="failed", reasons=["runner"], matches=[unclean, lost]),
    )

    text = log_text(git)

    assert _rows(text) == ["| 1 | Anchor run | failed (runner) |  |  | 1.5 |"]
    assert text.count("\n## 1. Anchor run: failed\n") == 1
    assert (
        "\n- **Against random-engine:** W 19 L 0 D 1, Elo +636.0 [+390.0, +inf]  (time_losses)\n"
        in text
    )
    assert "\n- **Against milestone 1:** no result after 3 games, W 2 L 0 D 1  (runner)\n" in text


def test_an_anchor_run_recorded_without_its_matches(git: FakeRepo) -> None:
    record_anchor(git, anchor(milestone=None, outcome="failed", reasons=["unrecorded"], matches=[]))

    assert "Against" not in _section(log_text(git), 1)


def test_refuses_without_lab_main() -> None:
    with pytest.raises(Refused) as refused:
        log_text(FakeRepo())

    assert refused.value.check == "lab-main"


def test_refuses_a_ledger_it_cant_read(git: FakeRepo) -> None:
    git.refs[LAB_MAIN] = git.add_commit({LEDGER_PATH: "not json\n"}, [git.refs[LAB_MAIN]])

    with pytest.raises(Refused) as refused:
        log_text(git)

    assert refused.value.check == "ledger"
