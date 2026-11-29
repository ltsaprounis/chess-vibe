"""``lab init``: start lab/main as a commit with no parent that holds only the engine.

lab/main holds the lab engine and its ledger, and nothing else. The runner,
the shared library and the lab itself run from the checkout, and the runner
builds every version of the engine with the checkout's ``engines.json``,
which it falls back to when a commit has none. So nothing on lab/main can
fall out of step with the checkout.

The engine keeps its tree object, so its tree hash on lab/main is the same
as at the commit it came from. lab/main shares no history with that commit:
the root commit's message names it instead.
"""

from __future__ import annotations

import contextlib
import logging
import signal
from collections.abc import Iterator
from types import FrameType

from lab.git import GitError, RefUpdate, Repo
from lab.layout import (
    ENGINE_DIR,
    LAB_MAIN,
    LAB_MAIN_BRANCH,
    PENDING_REF,
    RECORDED_REF,
    REJECTED_PREFIX,
)
from lab.outcome import Outcome
from lab.preflight import (
    ProjectFileError,
    engine_uv_settings,
    list_paths,
    require_creatable,
    require_identity,
    require_not_checked_out,
    resolve_commit,
)
from lab.refusal import Refused

logger = logging.getLogger(__name__)

# The signals a terminal, or whatever runs the lab, stops it with.
_HELD_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)


@contextlib.contextmanager
def _holding_signals() -> Iterator[None]:
    """Log SIGINT, SIGTERM and SIGHUP rather than stop, until lab/main is written.

    Left to Python, a Ctrl-C raises KeyboardInterrupt, on which
    ``subprocess.run`` kills git half-way through its ref transaction, and
    the lock file git leaves refuses the next ``lab init``. The write takes
    a moment, and init ends as soon as it's done.
    """

    def on_signal(signum: int, frame: FrameType | None) -> None:
        name = signal.Signals(signum).name
        logger.warning("Received %s while writing %s, which finishes first", name, LAB_MAIN_BRANCH)

    previous = {sig: signal.signal(sig, on_signal) for sig in _HELD_SIGNALS}
    try:
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def run_init(git: Repo, source: str) -> Outcome:
    """Start lab/main from the engine at ``source``.

    Args:
        git: The repository.
        source: The commit whose ``engines/lab-engine/`` lab/main starts from.

    Returns:
        A ``created`` outcome.

    Raises:
        Refused: If git has no identity to commit with, lab/main already
            exists or is checked out, rejected refs or a pending record are
            left from an earlier lab/main, ``source`` names no commit, that
            commit has no ``engines/lab-engine/`` or one with uv settings of
            its own, or a ref is in the way of the ones the lab writes.
    """
    require_identity(git)
    existing = git.ref(LAB_MAIN)
    if existing is not None:
        raise Refused(
            "lab-main",
            f"{LAB_MAIN_BRANCH} already exists, at {existing[:12]}: `lab init` only starts it",
        )
    # Checked out unborn, as `git switch --orphan` leaves it, the new branch
    # would show that worktree the engine as deleted.
    require_not_checked_out(git)
    leftovers = git.refs_under(REJECTED_PREFIX)
    if leftovers:
        raise Refused(
            "rejected-ref",
            "rejected refs left from an earlier lab/main would clash with a new ledger's "
            f"ids, which count from 1 again: {list_paths(leftovers)}. Move them aside "
            "first, for example under refs/lab/old/",
        )
    if git.ref(RECORDED_REF) is not None:
        raise Refused(
            "lab-main",
            f"{RECORDED_REF} is left from an earlier {LAB_MAIN_BRANCH}, where it pointed at "
            "the lab's last record: move it aside first, for example under refs/lab/old/",
        )
    if git.ref(PENDING_REF) is not None:
        raise Refused(
            "pending",
            f"{PENDING_REF} holds the record of a command on an earlier {LAB_MAIN_BRANCH}, which "
            "the first command on a new one would record there: move it aside first, for "
            "example under refs/lab/old/",
        )
    commit = resolve_commit(git, source, "--from")
    tree = git.tree(commit, ENGINE_DIR)
    if tree is None:
        raise Refused(
            "source",
            f"--from {source!r} ({commit[:12]}) has no {ENGINE_DIR}/ to start "
            f"{LAB_MAIN_BRANCH} from",
        )
    try:
        settings = engine_uv_settings(git, commit)
    except ProjectFileError as e:
        raise Refused(
            "source", f"--from {source!r}: {e}, so the lab can't tell how uv would build it"
        ) from e
    if settings:
        raise Refused(
            "source",
            f"--from {source!r} ({commit[:12]}) gives {ENGINE_DIR}/ uv settings of its own: "
            f"{list_paths(settings)}. The lab builds every version with the checkout's "
            "uv.toml, which these would replace, so keep them in the repository's uv.toml",
        )
    # Refs in the way of the ones the commands on lab/main write, such as a
    # ref called refs/lab/rejected, which leaves no room for refs/lab/rejected/1.
    require_creatable(
        git,
        commit,
        [(PENDING_REF, "pending"), (f"{REJECTED_PREFIX}1", "rejected-ref")],
        "for the commands on lab/main",
    )
    try:
        with _holding_signals():
            root = git.commit_subtree(
                commit,
                ENGINE_DIR,
                f"lab: start {LAB_MAIN_BRANCH} from {ENGINE_DIR}/ at {commit}\n",
            )
            git.update_refs(
                [RefUpdate(LAB_MAIN, root, None), RefUpdate(RECORDED_REF, root, None)],
                f"lab init: start {LAB_MAIN_BRANCH} from {commit[:12]}",
            )
    except GitError as e:
        # The commit couldn't be written, as on a full disk; another command
        # created the branch after the check above; or git refuses the name,
        # as it does beside a branch called "lab". A root commit written
        # stays unreachable, for git's garbage collection.
        raise Refused("lab-main", f"{LAB_MAIN_BRANCH} couldn't be created: {e}") from e
    return Outcome(
        "created",
        f"{LAB_MAIN_BRANCH} started at {root[:12]}, holding {ENGINE_DIR}/ from "
        f"{commit[:12]} (tree {tree[:12]})",
    )
