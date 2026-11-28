"""Checks the lab's commands make before they play anything.

Each raises :class:`~lab.refusal.Refused` with a message that says what's
wrong and what would fix it, so the researcher agent can act on a refusal
without guessing.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import tomllib

from lab.git import GitError, RefUpdate, Repo
from lab.layout import (
    ENGINE_DIR,
    HARNESS_DIRS,
    HARNESS_FILES,
    HARNESS_PATHS,
    LAB_MAIN,
    LAB_MAIN_BRANCH,
    REJECTED_PREFIX,
    RUNNER_WORKTREES,
    UV_CONFIG,
)
from lab.ledger import LEDGER_PATH, AttemptEntry, Ledger, LedgerError
from lab.refusal import Check, Refused
from lab.runs import RUNNER_PYTHON

# How many paths a refusal lists before summing up the rest.
SHOWN_PATHS = 5

# The harness, for messages: "sprt-runner/, shared/, lab/, engines.json and uv.toml".
_HARNESS_SHOWN = [f"{p}/" for p in HARNESS_DIRS] + list(HARNESS_FILES)
HARNESS_NAMES = ", ".join(_HARNESS_SHOWN[:-1]) + f" and {_HARNESS_SHOWN[-1]}"


def list_paths(paths: list[str]) -> str:
    """List paths for a message, the first few by name."""
    shown = ", ".join(paths[:SHOWN_PATHS])
    rest = len(paths) - SHOWN_PATHS
    return f"{shown} and {rest} more" if rest > 0 else shown


def require_identity(git: Repo) -> None:
    """Git must have an identity, or the ledger's commit would fail after the games."""
    if not git.can_commit():
        raise Refused(
            "identity",
            "git has no identity to commit the ledger with: set user.name and user.email",
        )


def require_lab_main(git: Repo) -> str:
    """Return lab/main's tip. Only ``lab init`` creates the branch."""
    tip = git.ref(LAB_MAIN)
    if tip is None:
        raise Refused(
            "lab-main",
            f"{LAB_MAIN_BRANCH} doesn't exist: start it with `lab init`, which takes "
            f"{ENGINE_DIR}/ from the checkout",
        )
    return tip


def lab_main_extras(git: Repo, tip: str) -> list[str]:
    """The files on lab/main besides the engine and its ledger."""
    return [p for p in git.files(tip) if not p.startswith(f"{ENGINE_DIR}/") and p != LEDGER_PATH]


def require_engine_only(git: Repo, tip: str) -> None:
    """lab/main must hold only the engine and its ledger, as ``lab init`` starts it.

    The lab builds every version with the checkout's engines.json, so anything
    else on lab/main is a copy that nothing reads, and an engines.json there
    would take over how the engine is built.
    """
    extras = lab_main_extras(git, tip)
    if extras:
        raise Refused(
            "layout",
            f"{LAB_MAIN_BRANCH} ({tip[:12]}) holds files besides {ENGINE_DIR}/ and "
            f"{LEDGER_PATH}: {list_paths(extras)}. It must hold only the engine and its "
            "ledger, as `lab init` starts it: rename this one "
            f"(`git branch -m {LAB_MAIN_BRANCH} <new name>`), move {REJECTED_PREFIX}* aside, "
            "then run `lab init --from <new name>` to keep its engine",
        )


# The engine's own project file, where uv would also read settings.
ENGINE_PYPROJECT = f"{ENGINE_DIR}/pyproject.toml"

# Files in the engine that uv would read instead of the checkout's uv.toml, or
# that pin the Python it picks.
_ENGINE_UV_FILES = (
    f"{ENGINE_DIR}/{UV_CONFIG}",
    f"{ENGINE_DIR}/.python-version",
    f"{ENGINE_DIR}/.python-versions",
)


def _pyproject(git: Repo, commit: str) -> dict[str, Any]:
    """The engine's pyproject.toml at a commit; empty if it has none, or uv couldn't read it."""
    try:
        text = git.read_file(commit, ENGINE_PYPROJECT)
        return {} if text is None else tomllib.loads(text)
    except (GitError, tomllib.TOMLDecodeError):
        # uv couldn't build such an engine either, so its checks refuse it.
        return {}


def engine_uv_settings(git: Repo, commit: str) -> list[str]:
    """The uv settings the engine carries at ``commit``.

    uv reads the settings nearest the directory it builds in, so a ``uv.toml``
    or ``.python-version`` in the engine, or a ``[tool.uv]`` table in its
    ``pyproject.toml``, would replace the checkout's ``uv.toml`` for it, and
    could build it on another Python than the version it's played against.
    """
    found = [path for path in _ENGINE_UV_FILES if git.object_at(commit, path) is not None]
    tool = _pyproject(git, commit).get("tool")
    if isinstance(tool, dict) and "uv" in tool:
        found.append(f"[tool.uv] in {ENGINE_PYPROJECT}")
    return found


def requires_python(git: Repo, commit: str) -> str | None:
    """The engine's ``requires-python`` at a commit, which uv picks a Python by."""
    project: object = _pyproject(git, commit).get("project")
    if not isinstance(project, dict):
        return None
    value = cast("dict[str, object]", project).get("requires-python")
    return None if value is None else str(value)


def require_not_checked_out(git: Repo) -> None:
    """lab/main mustn't be checked out: the lab moves it without updating any checkout."""
    if LAB_MAIN in git.checked_out_branches():
        raise Refused(
            "checked-out",
            f"{LAB_MAIN_BRANCH} is checked out in a worktree, which the lab would leave out "
            "of step when it moves the branch: switch that worktree to a detached HEAD "
            "(`git checkout --detach`)",
        )


def resolve_commit(git: Repo, rev: str, flag: str) -> str:
    """The full SHA of the commit an option names."""
    commit = git.commit(rev)
    if commit is None:
        raise Refused("unknown-commit", f"{flag} {rev!r} doesn't name a commit in this repository")
    return commit


def require_runner(repo: Path) -> None:
    """The runner's interpreter must be there to start the runner."""
    if not (repo / RUNNER_PYTHON).is_file():
        raise Refused(
            "runner", f"the runner's interpreter, {RUNNER_PYTHON}, isn't there: run `make setup`"
        )


def require_no_runner_worktrees(repo: Path, commits: Iterable[str]) -> None:
    """The runner mustn't find a worktree already at ``.worktrees/<commit>`` for a commit it gets.

    It would play whatever that worktree holds, a commit checked out there or
    uncommitted work included, as that commit, and then remove it. A runner
    killed before it cleaned up leaves its own behind, and a runner still
    running holds them. A runner the lab started holds the lab's lock until
    it exits, so a command doesn't get this far while one runs, but a runner
    started some other way, such as from the web UI, doesn't: the lab can't
    tell which it is, so it refuses rather than removing them.
    """
    found = [
        f"{RUNNER_WORKTREES}/{commit}"
        for commit in dict.fromkeys(commits)
        if (repo / RUNNER_WORKTREES / commit).exists()
    ]
    if found:
        raise Refused(
            "worktree",
            f"the runner would play what {list_paths(found)} holds instead of checking that "
            "commit out, and then remove it. A runner killed before it cleaned up leaves its "
            "worktrees there, and a runner still running holds them: once no runner is "
            "running, remove each with `git worktree remove <path>`, which git refuses while "
            "it holds changes, and if one is a worktree of yours, move your work out first",
        )


def require_creatable(git: Repo, oid: str, refs: Sequence[tuple[str, Check]], when: str) -> None:
    """Nothing may be in the way of the refs a command will create, as git's dry run finds.

    Args:
        git: The repository.
        oid: A commit the refs could point at.
        refs: Each ref, and the check that refuses if something is in its way.
        when: When the command creates them, for the message.
    """
    for ref, check in refs:
        try:
            git.check_updates([RefUpdate(ref, oid, None)])
        except GitError as e:
            raise Refused(
                check,
                f"the lab couldn't create {ref}, which it writes {when}: {e}. Something other "
                "than the lab wrote a ref in the way, so move it aside first",
            ) from e


def read_ledger(git: Repo, tip: str) -> Ledger:
    """Read the ledger at lab/main's tip; a branch without one has none yet."""
    try:
        text = git.read_file(tip, LEDGER_PATH)
        return Ledger.parse(text or "")
    except (GitError, LedgerError) as e:
        raise Refused(
            "ledger", f"{LEDGER_PATH} on {LAB_MAIN_BRANCH} ({tip[:12]}) can't be read: {e}"
        ) from e


def lab_tip_problem(git: Repo, tip: str, ledger: Ledger) -> str | None:
    """Why lab/main's tip isn't a commit the lab made, or None if it is.

    The lab makes two kinds of commit there: ``lab init``'s, which has no
    parent and no ledger, and a ledger commit, which adds one line to the
    ledger and changes nothing else, on the commit its entry names: an
    accepted attempt's candidate, another attempt's base, or an anchor run's
    version. Each command checks the tip it builds on, so a commit put on
    lab/main some other way, such as an engine change committed there, or a
    stale checkout's ledger, is caught by the next command.

    Args:
        git: The repository.
        tip: lab/main's tip.
        ledger: The ledger at ``tip``.
    """
    parents = git.parents(tip)
    if not ledger.entries:
        if not parents:
            return None
        return (
            "it has no ledger entries, so it should be the commit `lab init` started "
            f"{LAB_MAIN_BRANCH} with, which has no parent, but it has one"
        )
    newest = ledger.entries[-1]
    if isinstance(newest, AttemptEntry):
        accepted = newest.verdict == "accepted"
        expected = newest.candidate if accepted else newest.base
        named = f"attempt {newest.id}'s {'candidate' if accepted else 'base'}"
    else:
        expected, named = newest.version, f"anchor run {newest.id}'s version"
    if parents != [expected]:
        return (
            f"its ledger's last entry is recorded on {named}, {expected[:12]}, but its "
            f"parents are {', '.join(p[:12] for p in parents) or 'none'}"
        )
    changed = [path for path in git.changed_paths(expected, tip) if path != LEDGER_PATH]
    if changed:
        return f"besides the ledger, it changes {list_paths(changed)}"
    try:
        before = git.read_file(expected, LEDGER_PATH) or ""
    except GitError as e:
        return f"the ledger before it can't be read: {e}"
    if not ledger.text.startswith(before) or ledger.text.count("\n") != before.count("\n") + 1:
        return "its ledger isn't the one before it with one line added"
    return None


def require_lab_tip(git: Repo, tip: str, ledger: Ledger) -> None:
    """lab/main's tip must be a commit the lab made (see :func:`lab_tip_problem`)."""
    problem = lab_tip_problem(git, tip, ledger)
    if problem is not None:
        raise Refused(
            "tip",
            f"{LAB_MAIN_BRANCH}'s tip, {tip[:12]}, isn't a commit the lab made: {problem}. The "
            f"lab builds only on its own commits: move {LAB_MAIN_BRANCH} back to its last "
            "one, and bring an engine change in as a candidate for `lab attempt`",
        )


def book_sha256(repo: Path, book: str) -> str:
    """The SHA-256 of the book the runner will read."""
    try:
        data = (repo / book).read_bytes()
    except OSError as e:
        raise Refused("book", f"the opening book {book} can't be read ({e.strerror or e})") from e
    return hashlib.sha256(data).hexdigest()


@dataclass(frozen=True)
class Harness:
    """What plays, scores and judges the games, as the working tree has it.

    Attributes:
        commit: The commit checked out, recorded with every entry.
        objects: The object at each harness path at that commit: a tree for
            a directory, a blob for a file.
        book_sha256: The book's SHA-256.
    """

    commit: str
    objects: tuple[str | None, ...]
    book_sha256: str

    def same_code(self, other: Harness) -> bool:
        """Whether the harness's code and the book are unchanged."""
        return (self.objects, self.book_sha256) == (other.objects, other.book_sha256)


def harness_state(git: Repo, repo: Path, book: str) -> Harness:
    """The harness must be clean, so the recorded commit describes the code that runs."""
    dirty = git.dirty(HARNESS_PATHS)
    if dirty:
        raise Refused(
            "harness",
            f"the harness ({HARNESS_NAMES}) has uncommitted changes, so the commit the lab "
            f"records wouldn't be the code that ran: {list_paths(dirty)}",
        )
    unwatched = git.unwatched(HARNESS_PATHS)
    if unwatched:
        raise Refused(
            "harness",
            f"the harness ({HARNESS_NAMES}) has files flagged --skip-worktree or "
            "--assume-unchanged, whose changes git status doesn't show, so the commit the lab "
            f"records might not be the code that ran: {list_paths(unwatched)}. Clear the flags "
            "(`git update-index --no-skip-worktree --no-assume-unchanged -- <file>`)",
        )
    head = git.head()
    if head is None:
        raise Refused("harness", "the repository has no commit checked out")
    objects = tuple(git.object_at(head, path) for path in HARNESS_PATHS)
    return Harness(head, objects, book_sha256(repo, book))


def harness_change(git: Repo, repo: Path, book: str, before: Harness) -> str | None:
    """Describe how the harness or the book changed since ``before``, or None if they didn't.

    A command checks before each run, since a run starts the runner afresh
    from the working tree, and the ledger records one harness commit. A git
    error while checking counts as a change: the lab can't vouch for the
    harness, and the run that played before it is still recorded.
    """
    try:
        now = harness_state(git, repo, book)
    except Refused as e:
        return e.message
    except GitError as e:
        return f"the lab couldn't check the harness: {e}"
    if not now.same_code(before):
        return f"the harness ({HARNESS_NAMES}) or the book changed"
    return None
