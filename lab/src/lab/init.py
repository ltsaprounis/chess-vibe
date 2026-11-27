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

from lab.git import GitError, RefUpdate, Repo
from lab.layout import ENGINE_DIR, LAB_MAIN, LAB_MAIN_BRANCH, REJECTED_PREFIX
from lab.outcome import Outcome
from lab.preflight import list_paths, require_identity, require_not_checked_out, resolve_commit
from lab.refusal import Refused


def run_init(git: Repo, source: str) -> Outcome:
    """Start lab/main from the engine at ``source``.

    Args:
        git: The repository.
        source: The commit whose ``engines/lab-engine/`` lab/main starts from.

    Returns:
        A ``created`` outcome.

    Raises:
        Refused: If git has no identity to commit with, lab/main already
            exists or is checked out, rejected refs are left from an earlier
            lab/main, ``source`` names no commit, or that commit has no
            ``engines/lab-engine/``.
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
    commit = resolve_commit(git, source, "--from")
    tree = git.tree(commit, ENGINE_DIR)
    if tree is None:
        raise Refused(
            "source",
            f"--from {source!r} ({commit[:12]}) has no {ENGINE_DIR}/ to start "
            f"{LAB_MAIN_BRANCH} from",
        )
    root = git.commit_subtree(
        commit, ENGINE_DIR, f"lab: start {LAB_MAIN_BRANCH} from {ENGINE_DIR}/ at {commit}\n"
    )
    try:
        git.update_refs(
            [RefUpdate(LAB_MAIN, root, None)],
            f"lab init: start {LAB_MAIN_BRANCH} from {commit[:12]}",
        )
    except GitError as e:
        # Another command created it after the check above, or git refuses
        # the name, as it does beside a branch called "lab". The root commit
        # stays unreachable, for git's garbage collection.
        raise Refused("lab-main", f"{LAB_MAIN_BRANCH} couldn't be created: {e}") from e
    return Outcome(
        "created",
        f"{LAB_MAIN_BRANCH} started at {root[:12]}, holding {ENGINE_DIR}/ from "
        f"{commit[:12]} (tree {tree[:12]})",
    )
