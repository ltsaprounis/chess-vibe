"""Checks the lab's commands make before they play anything.

Each raises :class:`~lab.refusal.Refused` with a message that says what's
wrong and what would fix it, so the researcher agent can act on a refusal
without guessing.
"""

from __future__ import annotations

import hashlib
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import tomllib

from lab.git import GitError, NotAFileError, RefUpdate, Repo, Worktree
from lab.layout import (
    ENGINE_DIR,
    HARNESS_DIRS,
    HARNESS_FILES,
    HARNESS_PATHS,
    LAB_MAIN,
    LAB_MAIN_BRANCH,
    RECORDED_REF,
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
    """Return lab/main's tip. Only ``lab init`` creates the branch.

    A lab/main that's gone while refs/lab/recorded isn't was deleted or
    renamed: the refusal says how to put it back, which keeps its ledger,
    where a new one would start an empty ledger.
    """
    tip = git.ref(LAB_MAIN)
    if tip is not None:
        return tip
    recorded = git.ref(RECORDED_REF)
    if git.is_symbolic(LAB_MAIN):
        # git reads a symbolic ref to nothing as missing, but `git branch`
        # would make the branch it points at and leave lab/main symbolic.
        raise Refused("lab-main", _symbolic_lab_main(recorded, "to nothing"))
    if recorded is not None:
        raise Refused(
            "lab-main",
            f"{LAB_MAIN_BRANCH} doesn't exist, but {RECORDED_REF} points at the lab's last "
            f"record, {recorded[:12]}: if {LAB_MAIN_BRANCH} was deleted or renamed, put it back "
            f"there (`git branch {LAB_MAIN_BRANCH} {recorded}`), which keeps its ledger",
        )
    raise Refused(
        "lab-main",
        f"{LAB_MAIN_BRANCH} doesn't exist: start it with `lab init`, which takes "
        f"{ENGINE_DIR}/ from the checkout",
    )


# lab/main's reflog, with each move's message and each commit's subject,
# for the advice that finds the lab's last record: the lab's own moves and
# commits start "lab".
REFLOG_COMMAND = f"git log -g --format='%h %gs / %s' {LAB_MAIN}"
_REFLOG = (
    f"`{REFLOG_COMMAND}` shows where {LAB_MAIN_BRANCH} has been, and which moves were the lab's"
)

# What to do before moving lab/main off a commit made by hand, which no ref
# would hold after.
_KEEP_IT = "keep what's there on a branch of its own first if you want it"


def _symbolic_lab_main(recorded: str | None, what: str) -> str:
    """The refusal for a symbolic lab/main, which points ``what``."""
    where = "" if recorded is None else f" (`git branch {LAB_MAIN_BRANCH} {recorded}`)"
    return (
        f"{LAB_MAIN_BRANCH} is a symbolic ref {what}, which the lab never writes: delete it "
        f"(`git symbolic-ref --delete {LAB_MAIN}`), then put {LAB_MAIN_BRANCH} back at the "
        f"lab's last record{where}"
    )


def symbolic_lab_ref(git: Repo) -> str | None:
    """Which of lab/main and refs/lab/recorded is a symbolic ref, said in a sentence, or None.

    The lab never writes one, and git reads one through to what it points at,
    so a symbolic lab/main would have the lab read, and its advice move, the
    branch it points at, and a symbolic refs/lab/recorded no longer marks the
    lab's last record.
    """
    if git.is_symbolic(LAB_MAIN):
        return (
            f"{LAB_MAIN_BRANCH} is a symbolic ref, which the lab never writes, so git reads it "
            "through to the branch it points at"
        )
    if git.is_symbolic(RECORDED_REF):
        return (
            f"{RECORDED_REF} is a symbolic ref, which the lab never writes, so it no longer "
            "marks the lab's last record"
        )
    return None


def require_plain_lab_refs(git: Repo) -> None:
    """lab/main and refs/lab/recorded must be plain refs (see :func:`symbolic_lab_ref`)."""
    problem = symbolic_lab_ref(git)
    if problem is None:
        return
    if problem.startswith(LAB_MAIN_BRANCH):
        what = "to the branch git reads it through to"
        raise Refused("lab-main", _symbolic_lab_main(git.ref(RECORDED_REF), what))
    raise Refused(
        "tip",
        f"{problem}: put it back as a plain ref at the lab's last record "
        f"(`git update-ref --no-deref {RECORDED_REF} <record>`; {_REFLOG})",
    )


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
        # Checked once lab/main is at refs/lab/recorded: a lab/main moved by
        # hand alone is refused first, with the advice that moves it back.
        raise Refused(
            "layout",
            f"{LAB_MAIN_BRANCH} ({tip[:12]}) holds files besides {ENGINE_DIR}/ and "
            f"{LEDGER_PATH}: {list_paths(extras)}. The lab's own commits hold only the engine "
            f"and its ledger, and {RECORDED_REF}, which it moves with {LAB_MAIN_BRANCH}, is "
            f"there too, so {LAB_MAIN_BRANCH} and {RECORDED_REF} were both moved here by hand: "
            f"{_KEEP_IT} (`git branch <name> {tip}`), then move them both back to the lab's last "
            f"record ({_REFLOG})",
        )


# The engine's own project file, where uv would also read settings.
_PYPROJECT = "pyproject.toml"
ENGINE_PYPROJECT = f"{ENGINE_DIR}/{_PYPROJECT}"

# Names in the engine's directory that uv would read instead of the checkout's
# uv.toml, or that pin the Python it picks.
_ENGINE_UV_NAMES = (UV_CONFIG, ".python-version", ".python-versions")

# Git's file mode for a symlink.
SYMLINK_MODE = "120000"

# The engine's own attributes file, and the attributes in it that make git
# change a file as it checks it out, so that the file uv reads could differ
# from the one the lab reads out of git.
_ATTRIBUTES = ".gitattributes"
_CHECKOUT_ATTRIBUTES = ("working-tree-encoding", "filter", "ident")


def checkout_attributes(text: str) -> list[str]:
    """The attributes an attributes file sets that change a file as git checks it out.

    Unsetting one (``-ident``) or leaving it unspecified (``!ident``) changes
    nothing, and a macro that sets one counts, as it sets it wherever it's used.
    """
    found: list[str] = []
    for line in text.splitlines():
        fields = line.split()
        if not fields or fields[0].startswith("#"):
            continue
        # A set attribute is its bare name, or its name and "=" a value.
        found += [
            name for spec in fields[1:] if (name := spec.split("=", 1)[0]) in _CHECKOUT_ATTRIBUTES
        ]
    return list(dict.fromkeys(found))


class ProjectFileError(Exception):
    """The engine's pyproject.toml or .gitattributes can't be read.

    The lab then can't tell how uv would build the engine.
    """


def _pyproject(git: Repo, commit: str) -> dict[str, Any]:
    """The engine's pyproject.toml at a commit, or empty if it has none.

    Raises:
        ProjectFileError: If it isn't a file, or isn't TOML the lab can read.
    """
    try:
        text = git.read_file(commit, ENGINE_PYPROJECT)
    except GitError as e:
        raise ProjectFileError(f"{ENGINE_PYPROJECT} at {commit[:12]} can't be read: {e}") from e
    if text is None:
        return {}
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise ProjectFileError(f"{ENGINE_PYPROJECT} at {commit[:12]} isn't valid TOML: {e}") from e


def engine_uv_settings(git: Repo, commit: str) -> list[str]:
    """The uv settings the engine carries at ``commit``.

    uv reads the settings nearest the directory it builds in, so a ``uv.toml``
    or ``.python-version`` in the engine, or a ``[tool.uv]`` table in its
    ``pyproject.toml``, would replace the checkout's ``uv.toml`` for it, and
    could build it on another Python than the version it's played against.
    Their names count in any letter case, as uv opens them on a filesystem
    where case doesn't matter, such as macOS's. A symlinked ``pyproject.toml``
    counts too: uv reads the file it points at, which the lab can't. So does
    a ``.gitattributes`` that has git change files as it checks them out,
    such as by re-encoding them, so uv could read another file than the lab.

    Raises:
        ProjectFileError: If the lab can't read the engine's pyproject.toml,
            or its .gitattributes.
    """
    found: list[str] = []
    linked = False
    for name, mode in git.entries(commit, ENGINE_DIR):
        path = f"{ENGINE_DIR}/{name}"
        folded = name.casefold()
        if folded in _ENGINE_UV_NAMES:
            found.append(path)
        elif folded == _PYPROJECT and name != _PYPROJECT:
            found.append(
                f"{path} (which uv opens as {_PYPROJECT} where letter case doesn't matter)"
            )
        elif name == _PYPROJECT and mode == SYMLINK_MODE:
            found.append(f"{path} (a symlink, so uv reads the file it points at)")
            linked = True
        elif folded == _ATTRIBUTES:
            try:
                attributes = checkout_attributes(git.read_file(commit, path) or "")
            except GitError as e:
                raise ProjectFileError(f"{path} at {commit[:12]} can't be read: {e}") from e
            if attributes:
                found.append(
                    f"{path} (which sets {', '.join(attributes)}, so git changes files as it "
                    "checks them out, and uv could read other settings than the lab does)"
                )
    # A symlink's text is only where it points.
    tool = None if linked else _pyproject(git, commit).get("tool")
    if isinstance(tool, dict) and "uv" in tool:
        found.append(f"[tool.uv] in {ENGINE_PYPROJECT}")
    return found


def requires_python(git: Repo, commit: str) -> str | None:
    """The engine's ``requires-python`` at a commit, which uv picks a Python by.

    Raises:
        ProjectFileError: If the lab can't read the engine's pyproject.toml.
    """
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


def _same_place(registered: Path, path: Path) -> bool:
    """Whether git's path for one of its worktrees names ``path``, however git spells it.

    On macOS, git precomposes a path it's given, so a worktree added by its
    full path is spelled in NFC while its folder keeps its own spelling, and
    git keeps the spelling a folder renamed by letter case alone had. The
    filesystem tells neither apart, so the folders are compared as it sees
    them, and the name, a commit's SHA, by its text.
    """
    if registered.name != path.name:
        return False
    try:
        return registered.parent.samefile(path.parent)
    except OSError:
        pass
    # The folder it was in is gone, or isn't where git has it: compare the one around it.
    try:
        return registered.parent.name == path.parent.name and (
            registered.parent.parent.samefile(path.parent.parent)
        )
    except OSError:
        return False


# What `git worktree prune` does besides, said after advice to run it.
_PRUNE_TOO = (
    ", which also forgets any other worktree whose folder is gone (`git worktree prune "
    "--dry-run --verbose` lists them first)"
)


def _in_the_way(folder: Path, commit: str, registered: Sequence[Worktree]) -> str | None:
    """What's at ``folder/<commit>``, where the runner checks ``commit`` out, or None."""
    path = folder / commit
    shown = f"{RUNNER_WORKTREES}/{commit}"
    entry = next((w for w in registered if _same_place(Path(w.path), path)), None)
    there = path.exists(follow_symlinks=False)
    if entry is None:
        if not there:
            return None
        # A symlink counts as itself: what it points at may be someone's worktree.
        advice = (
            "Delete the link itself, not what it points at"
            if path.is_symlink()
            else f"Move it out of {RUNNER_WORKTREES}/ if it's yours, or delete it"
        )
        return (
            f"{shown}, which isn't a worktree git has: the runner would play it as "
            f"{commit[:12]} if it has a `.git` entry, through a symlink too, delete it if it's "
            f"a directory without one, and fail on anything else. {advice}"
        )
    # git neither removes nor prunes a locked worktree, as a runner killed
    # during `git worktree add` leaves its own.
    held = "" if entry.locked is None else ". git has it locked"
    held += f" ({entry.locked})" if entry.locked else ""
    unlock = "" if entry.locked is None else f"unlock it (`git worktree unlock {shown}`), then "
    if path.is_symlink():
        return (
            f"{shown}, a symlink where git has a worktree{held}: delete the link itself, not "
            f"what it points at, then {unlock}run `git worktree prune`{_PRUNE_TOO}"
        )
    if not there:
        return (
            f"{shown}, which was deleted but git still has as a worktree, so the runner "
            f"couldn't make its own there{held}: {unlock}run `git worktree prune`{_PRUNE_TOO}"
        )
    if entry.prunable or not (path / ".git").exists(follow_symlinks=False):
        # git can't remove it without its .git file, but prunes it.
        return (
            f"{shown}, which git has as a worktree, but whose `.git` file is gone{held}: "
            f"{unlock}run `git worktree prune`{_PRUNE_TOO}, then move the folder out of "
            f"{RUNNER_WORKTREES}/ if it's yours, or delete it"
        )
    return (
        f"{shown}, a worktree the runner would play whatever it holds in, instead of checking "
        f"{commit[:12]} out, and then remove{held}: once no runner is running, {unlock}remove "
        f"it with `git worktree remove {shown}`, which git refuses while it holds changes or "
        "untracked files, but not ignored ones, so move any work of yours out first"
    )


def _not_a_folder(folder: Path) -> str:
    """Why ``.worktrees``, which is there, isn't a directory."""
    if not folder.is_symlink():
        return "it isn't a directory"
    target = folder.readlink()
    if not folder.exists():
        return f"it isn't a directory: it's a symlink to {target}, which isn't there"
    return f"it isn't a directory: it's a symlink to {target}, which isn't one either"


def runner_worktree_problem(git: Repo, repo: Path, commits: Iterable[str]) -> str | None:
    """What's in the way where the runner would check the commits out, or None if nothing is.

    The runner builds each ``ENGINE:COMMIT`` in ``.worktrees/<commit>``:

    - a worktree already there it plays, whatever it holds, a commit checked
      out there or uncommitted work included, as that commit, and then
      removes. A runner killed before it cleaned up leaves its own behind,
      and one still running, as a runner whose lab was killed alone is until
      its next line of output, holds them, so the lab doesn't remove them;
    - one deleted by hand that git still has, it can't make again, and one
      git has locked, as a runner killed during its checkout leaves it,
      neither git nor the runner removes;
    - anything else there: what has a ``.git`` entry, through a symlink
      too, it plays as a worktree, whether or not git has it; a directory
      without one, it deletes; and anything else, it fails on;
    - a ``.worktrees`` that isn't a directory, such as a symlink to a disk
      that isn't mounted, it can't check anything out in.

    A symlink there counts as itself, not as what it points at, so it's
    never taken for a worktree git has, whose advice would remove that one.
    A git error, or the filesystem's, counts as something in the way: the
    lab can't vouch for the path.
    """
    folder = repo / RUNNER_WORKTREES
    try:
        if folder.exists(follow_symlinks=False) and not folder.is_dir():
            return (
                f"the runner builds each commit in {RUNNER_WORKTREES}/<commit> at the "
                f"repository root, but {_not_a_folder(folder)}, so the runner couldn't check "
                "anything out there: make it a directory, or mount the disk its symlink points at"
            )
        registered = git.registered_worktrees()
        problems = [
            problem
            for commit in dict.fromkeys(commits)
            if (problem := _in_the_way(folder, commit, registered)) is not None
        ]
    except (GitError, OSError) as e:
        return (
            f"the lab couldn't check {RUNNER_WORKTREES}/, where the runner builds each commit: {e}"
        )
    if not problems:
        return None
    return (
        f"the runner builds each commit in {RUNNER_WORKTREES}/<commit>, and something is in "
        f"its way: {'; '.join(problems)}"
    )


def require_no_runner_worktrees(git: Repo, repo: Path, commits: Iterable[str]) -> None:
    """Nothing may be in the runner's way where it checks the commits out (see above)."""
    problem = runner_worktree_problem(git, repo, commits)
    if problem is not None:
        raise Refused("worktree", problem)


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
                f"the lab couldn't create {ref}, which it writes {when}: {e}. If that's a lock "
                f"a git command left when it was killed: {LOCK_ADVICE}. Otherwise something "
                "other than the lab wrote a ref in the way: move it aside first",
            ) from e


# How to clear a lock a killed git command left, once nothing else holds it.
# On git's reftable backend, git's error names no file.
LOCK_ADVICE = (
    "once no git command is running, remove the lock file git names, or, if it names none, as "
    "on git's reftable backend, `reftable/tables.list.lock` in the git directory the "
    "repository's worktrees share (`git rev-parse --git-common-dir`)"
)


def rejected_ahead(git: Repo, ledger: Ledger, allowed: Collection[str] = ()) -> list[str]:
    """The ``refs/lab/rejected/<id>`` refs whose ids the ledger hasn't reached, by id.

    The lab writes one only as attempt <id> starts, with refs/lab/pending, so
    any other one most likely means lab/main and refs/lab/recorded were both
    moved back past that attempt's record. ``allowed`` names one that's
    there with a pending record of its attempt.
    """
    next_id = ledger.next_id()
    ahead: list[tuple[int, str]] = []
    for name in git.refs_under(REJECTED_PREFIX):
        number = name.removeprefix(REJECTED_PREFIX)
        known = number.isascii() and number.isdigit()
        if known and int(number) >= next_id and name not in allowed:
            ahead.append((int(number), name))
    return [name for _, name in sorted(ahead)]


def rejected_ahead_problem(git: Repo, ledger: Ledger, allowed: Collection[str] = ()) -> str | None:
    """A sentence on the rejected refs ahead of the ledger (see :func:`rejected_ahead`), or None."""
    ahead = rejected_ahead(git, ledger, allowed)
    if not ahead:
        return None
    exist = "already exists" if len(ahead) == 1 else "already exist"
    return f"{list_paths(ahead)} {exist}, though the ledger's next entry is {ledger.next_id()}"


def require_no_rejected_ahead(git: Repo, ledger: Ledger) -> None:
    """No rejected ref may be ahead of the ledger (see :func:`rejected_ahead`).

    A command would otherwise take that attempt's id for its own entry, which
    makes moving lab/main back permanent, and lets that engine code be tried
    again.
    """
    problem = rejected_ahead_problem(git, ledger)
    if problem is not None:
        raise Refused(
            "rejected-ref",
            f"{problem}. The lab writes {REJECTED_PREFIX}<id> only as attempt <id> starts, so "
            f"most likely {LAB_MAIN_BRANCH} and {RECORDED_REF} were both moved back past that "
            "attempt's record, which drops it from the ledger and would let its engine code be "
            "tried again: move them both forward to the lab's last record, not to that attempt's "
            f"own, which would drop any record after it ({_REFLOG}). Only if something other "
            "than the lab wrote one, move it aside",
        )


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
    except NotAFileError as e:
        return f"the ledger before it can't be read: {e}"
    if not ledger.text.startswith(before) or ledger.text.count("\n") != before.count("\n") + 1:
        return "its ledger isn't the one before it with one line added"
    return None


def previous_record(git: Repo, commit: str) -> str | None:
    """Where lab/main was before the lab recorded ``commit``, if it's one of the lab's records.

    A record adds one line to the ledger and changes nothing else, on the
    commit its entry names (see :func:`lab_tip_problem`), and an accepted
    attempt's candidate is one commit on its base. None for anything else,
    ``lab init``'s commit included, which starts the ledger.

    Raises:
        GitError: If git fails, so a caller can't take that for "no record".
    """
    try:
        ledger = Ledger.parse(git.read_file(commit, LEDGER_PATH) or "")
        if not ledger.entries or lab_tip_problem(git, commit, ledger) is not None:
            return None
        newest = ledger.entries[-1]
        if not isinstance(newest, AttemptEntry):
            return newest.version
        if newest.verdict == "accepted" and git.parents(newest.candidate) != [newest.base]:
            return None
        return newest.base
    except (NotAFileError, LedgerError):
        return None


def records_since(git: Repo, recorded: str, tip: str) -> int | None:
    """How many of the lab's records lead from ``recorded`` to ``tip``, or None if none do.

    Raises:
        GitError: If git fails, so a caller can't take that for "none do".
    """
    if not git.is_ancestor(recorded, tip):
        return None
    count, commit = 0, tip
    while commit != recorded:
        before = previous_record(git, commit)
        if before is None:
            return None
        commit, count = before, count + 1
    return count


def moved_problem(git: Repo, tip: str, recorded: str) -> tuple[str, bool]:
    """Why lab/main, at ``tip``, isn't at the lab's last record, ``recorded``.

    Returns:
        The reason, and whether lab/main is ahead of refs/lab/recorded through
        records shaped as the lab's own: the ref was moved back, or those
        records were made by hand.
    """
    ahead = records_since(git, recorded, tip)
    if ahead:
        return (
            f"{LAB_MAIN_BRANCH} is at {tip[:12]}, {ahead} of the lab's records ahead of "
            f"{RECORDED_REF}, at {recorded[:12]}, which the lab moves with it: the ref was moved "
            "back by hand, or those records were made by hand",
            True,
        )
    return (
        f"{LAB_MAIN_BRANCH} is at {tip[:12]}, but the lab's last record is {recorded[:12]}: it "
        "was moved by hand",
        False,
    )


# Why the lab needs refs/lab/recorded, for a ref that's missing.
_RECORDED_MISSING = (
    f"{RECORDED_REF}, which points at the lab's last record on {LAB_MAIN_BRANCH}, is missing, so "
    f"the lab can't tell whether {LAB_MAIN_BRANCH} has been moved: it wasn't started by `lab "
    "init`, or the ref was deleted"
)


def recorded_problem(git: Repo, tip: str) -> str | None:
    """Why lab/main isn't at the lab's last record, refs/lab/recorded, or None if it is."""
    recorded = git.ref(RECORDED_REF)
    if recorded is None:
        return _RECORDED_MISSING
    if recorded != tip:
        return moved_problem(git, tip, recorded)[0]
    return None


def require_recorded(git: Repo) -> str:
    """Return the lab's last record, refs/lab/recorded, which must be there."""
    recorded = git.ref(RECORDED_REF)
    if recorded is None:
        # `lab init` refuses while lab/main exists, so the record has to be found.
        raise Refused(
            "tip",
            f"{_RECORDED_MISSING}. Find the lab's last record in `{REFLOG_COMMAND}`, which "
            f"lists where {LAB_MAIN_BRANCH} has been, newest first: it's the newest commit the "
            'lab moved it to, whose move\'s message starts with "lab", unless a command then '
            f"finished a record {LAB_MAIN_BRANCH} had been moved onto by hand, which is then the "
            f"last. Put the ref there (`git update-ref {RECORDED_REF} <record>`), with "
            f"{LAB_MAIN_BRANCH} too if it's elsewhere. If {LAB_MAIN_BRANCH} wasn't started by "
            "`lab init`, rename it "
            f"(`git branch -m {LAB_MAIN_BRANCH} <new name>`) and run `lab init --from <new name>` "
            "instead",
        )
    return recorded


def require_lockable(git: Repo) -> None:
    """git must be able to lock the refs a record moves, as a dry run that deletes them finds.

    A delete also locks packed-refs, so this finds a lock file left by a git
    command that was killed, which would otherwise stop the record after the
    games, and stays until it's removed. Each ref is deleted at what it
    holds now, so a ref that moved is left to the checks that say so.
    """
    updates = [
        RefUpdate(ref, None, value)
        for ref in (LAB_MAIN, RECORDED_REF)
        if (value := git.ref(ref)) is not None
    ]
    try:
        git.check_updates(updates)
    except GitError as e:
        raise Refused(
            "ref-lock",
            f"git can't lock the refs the lab records with: {e}. A lock file a git command "
            f"leaves when it's killed stays until it's removed: {LOCK_ADVICE}, and run the "
            "command again",
        ) from e


def require_lab_tip(git: Repo, tip: str, ledger: Ledger) -> None:
    """lab/main's tip must be a commit the lab made (see :func:`lab_tip_problem`).

    It's checked once lab/main is at refs/lab/recorded, which only the lab
    moves, so both were moved there by hand.
    """
    problem = lab_tip_problem(git, tip, ledger)
    if problem is not None:
        raise Refused(
            "tip",
            f"{LAB_MAIN_BRANCH}'s tip, {tip[:12]}, isn't a commit the lab made: {problem}. The "
            f"lab builds only on its own commits, and {RECORDED_REF}, which it moves with "
            f"{LAB_MAIN_BRANCH}, is there too, so {LAB_MAIN_BRANCH} and {RECORDED_REF} were both "
            f"moved by hand: {_KEEP_IT} (`git branch <name> {tip}`), then move them both back to "
            f"the lab's last record ({_REFLOG}), and bring an engine change in as a candidate "
            "for `lab attempt`",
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
            "one at a time, as git clears only one per command: "
            "`git update-index --no-skip-worktree -- <file>`, then "
            "`git update-index --no-assume-unchanged -- <file>`",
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
