"""lab/main histories as the lab records them, for the unit tests.

The lab builds only on its own commits, so a test that starts from a ledger
builds it the way the lab does: one commit per entry, on the commit that
entry names, with ``refs/lab/recorded`` moved to it as lab/main is.
"""

from __future__ import annotations

from lab.layout import ENGINE_DIR, LAB_MAIN, RECORDED_REF
from lab.ledger import LEDGER_PATH, AnchorEntry, AttemptEntry, Ledger

from tests.fake_repo import FakeRepo


def _ledger(git: FakeRepo, tip: str) -> Ledger:
    return Ledger.parse(git.read_file(tip, LEDGER_PATH) or "")


def record_attempt(
    git: FakeRepo, entry: AttemptEntry, *, engine: str | None = None, message: str = "a candidate"
) -> AttemptEntry:
    """Record an attempt on lab/main as the lab would, and return it as recorded.

    Its id is the ledger's next, its base lab/main's tip, and its candidate a
    new commit there whose ``engine.py`` is ``engine`` (by default a text of
    its own), with that commit's engine tree and ``message``. Accepted, its
    ledger line goes on the candidate, and otherwise on the tip.
    """
    tip = git.refs[LAB_MAIN]
    ledger = _ledger(git, tip)
    text = f"attempt {ledger.next_id()}\n" if engine is None else engine
    candidate = git.add_commit({f"{ENGINE_DIR}/engine.py": text}, [tip], message)
    recorded = entry.model_copy(
        update={
            "id": ledger.next_id(),
            "base": tip,
            "candidate": candidate,
            "engine_tree": git.tree(candidate, ENGINE_DIR),
        }
    )
    parent = candidate if recorded.verdict == "accepted" else tip
    git.refs[LAB_MAIN] = git.add_commit({LEDGER_PATH: ledger.append(recorded)}, [parent])
    git.refs[RECORDED_REF] = git.refs[LAB_MAIN]
    return recorded


def record_anchor(git: FakeRepo, entry: AnchorEntry) -> AnchorEntry:
    """Record an anchor run of lab/main's tip as the lab would, and return it as recorded.

    Its id is the ledger's next, and its version lab/main's tip, with the
    tip's engine tree. Its milestone number is left as given.
    """
    tip = git.refs[LAB_MAIN]
    ledger = _ledger(git, tip)
    recorded = entry.model_copy(
        update={"id": ledger.next_id(), "version": tip, "engine_tree": git.tree(tip, ENGINE_DIR)}
    )
    git.refs[LAB_MAIN] = git.add_commit({LEDGER_PATH: ledger.append(recorded)}, [tip])
    git.refs[RECORDED_REF] = git.refs[LAB_MAIN]
    return recorded
