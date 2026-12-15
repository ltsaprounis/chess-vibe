"""Checks the lab's commands make before they play anything.

Each raises :class:`~lab.refusal.Refused` with a message that says what's
wrong and what would fix it, so the researcher agent can act on a refusal
without guessing.
"""

from __future__ import annotations

import contextlib
import hashlib
import importlib.machinery
import importlib.util
import os
import sys
import unicodedata
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import tomllib

from lab.git import GitError, NotAFileError, RefUpdate, Repo
from lab.layout import (
    ENGINE_DIR,
    HARNESS_DIRS,
    HARNESS_FILES,
    LAB_MAIN,
    LAB_MAIN_BRANCH,
    RECORDED_REF,
    REJECTED_PREFIX,
    RUNNER_WORKTREES,
    SOURCE_DIR,
    UV_CONFIG,
    fold,
    in_harness,
)
from lab.ledger import LEDGER_PATH, AttemptEntry, Ledger, LedgerError
from lab.refusal import Check, Refused
from lab.runs import RUNNER_PYTHON

# How many paths a refusal lists before summing up the rest.
SHOWN_PATHS = 5

# The harness, for messages: "sprt-runner/, shared/, lab/, engines.json and uv.toml".
_HARNESS_SHOWN = [f"{p}/" for p in HARNESS_DIRS] + list(HARNESS_FILES)
HARNESS_NAMES = ", ".join(_HARNESS_SHOWN[:-1]) + f" and {_HARNESS_SHOWN[-1]}"


# How Python names the files it imports from a folder, source, bytecode and
# extension modules, and a module's cache in __pycache__: by the lab's Python
# version, which `make setup` gives the runner's virtualenv too. Another
# version there would read names these leave out.
_IMPORTED_SUFFIXES = tuple(importlib.machinery.all_suffixes())
_CACHE_SUFFIX = f".{sys.implementation.cache_tag}.pyc"

# A .pyc's 16-byte header starts with its Python's magic number, then its
# flags. These flags mark one kept by its source's hash that Python runs
# without checking that hash.
_PYC_HEADER_BYTES = 16
_PYC_UNCHECKED_HASH = 0b01

# What printf would read as something else in its format: the quote that
# would end the argument, the % that starts a conversion, and the backslash
# that starts an escape.
_PRINTF_ESCAPES = {"'": "\\047", "%": "%%", "\\": "\\\\"}


def _visible(path: str) -> str:
    """A path as a message shows it, so that an invisible character in it can be seen.

    Printed as it is, a name with a zero width non-joiner in it would read as
    the name without, which HFS+ takes it for. Such a name is shown as a
    shell gives it to git, ``"$(printf '...')"``, with each invisible format
    character as its UTF-8 bytes in octal, as ``git ls-files`` shows them.
    Any other name is shown as it is.
    """
    if all(unicodedata.category(c) != "Cf" for c in path):
        return path
    escaped = "".join(
        "".join(f"\\{byte:03o}" for byte in c.encode())
        if unicodedata.category(c) == "Cf"
        else _PRINTF_ESCAPES.get(c, c)
        for c in path
    )
    return f"\"$(printf '{escaped}')\""


def list_paths(paths: list[str]) -> str:
    """List paths for a message, the first few by name, any invisible character shown."""
    shown = ", ".join(_visible(path) for path in paths[:SHOWN_PATHS])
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
    Their names count however a Mac's file systems take them (see
    :func:`lab.layout.fold`): in any letter case, as uv opens them where
    case doesn't matter, such as on macOS, or with an invisible character
    HFS+ skips. A symlinked ``pyproject.toml`` counts too: uv reads the file
    it points at, which the lab can't. So does a ``.gitattributes`` that has
    git change files as it checks them out, such as by re-encoding them, so
    uv could read another file than the lab.

    Raises:
        ProjectFileError: If the lab can't read the engine's pyproject.toml,
            or its .gitattributes.
    """
    found: list[str] = []
    linked = False
    for name, mode in git.entries(commit, ENGINE_DIR):
        path = f"{ENGINE_DIR}/{name}"
        folded = fold(name)
        if folded in _ENGINE_UV_NAMES:
            found.append(path)
        elif folded == _PYPROJECT and name != _PYPROJECT:
            found.append(
                f"{_visible(path)} (which uv opens as {_PYPROJECT} on a Mac, where a file "
                "system can take the two names for one)"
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
                    f"{_visible(path)} (which sets {', '.join(attributes)}, so git changes "
                    "files as it checks them out, and uv could read other settings than the "
                    "lab does)"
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


def _uv_settings_flaw(folder: Path) -> str | None:
    """Why uv's settings in ``folder`` won't do for the runner's worktrees, or None.

    uv looks for its settings in each folder up from where it runs: a
    ``uv.toml``, or a ``pyproject.toml`` with a ``[tool.uv]`` table. It
    looks past a ``pyproject.toml`` that isn't there, as a symlink to
    nothing isn't, that it can't parse, or that has no such table, and stops
    on one it can't read.
    """
    instead = (
        "which uv would read for the runner's worktrees instead of the repository's "
        f"`uv.toml`, so they could be built on another Python: move it out of {RUNNER_WORKTREES}/"
    )
    if (folder / UV_CONFIG).exists(follow_symlinks=False):
        return f"it holds {UV_CONFIG}, {instead}"
    try:
        project = tomllib.loads((folder / _PYPROJECT).read_text(encoding="utf-8"))
    except (FileNotFoundError, tomllib.TOMLDecodeError):
        return None
    except (OSError, UnicodeDecodeError) as e:
        return (
            f"it holds {_PYPROJECT}, which uv can't read ({e}), so every build in the runner's "
            f"worktrees would fail: move it out of {RUNNER_WORKTREES}/"
        )
    tool = project.get("tool")
    if isinstance(tool, dict) and "uv" in tool:
        return f"it holds {_PYPROJECT}, with a [tool.uv] table, {instead}"
    return None


def _worktrees_folder_flaw(repo: Path) -> str | None:
    """Why ``.worktrees``, as it is, won't do for the runner's worktrees, or None if it will."""
    folder = repo / RUNNER_WORKTREES
    if folder.is_symlink():
        return (
            f"it's a symlink, to {folder.readlink()}, and through one a worktree can be outside "
            "the repository, where uv doesn't find the repository's `uv.toml`, and be built on "
            "another Python: make it a directory in the repository"
        )
    if not folder.exists():
        if os.access(repo, os.W_OK | os.X_OK):
            return None
        return (
            "it isn't there, and you can't write in the repository's root, so the runner "
            "couldn't make it: give yourself write access to the root"
        )
    if not folder.is_dir():
        return "it isn't a directory, so the runner couldn't make any: move it out of the way"
    if not os.access(folder, os.W_OK | os.X_OK):
        return (
            "it's a directory you can't write in, as an empty mount point is while its disk "
            "isn't mounted, so the runner couldn't make any: mount the disk, or give yourself "
            "write access"
        )
    return _uv_settings_flaw(folder)


def worktrees_folder_problem(repo: Path) -> str | None:
    """Why the runner can't make its worktrees under ``.worktrees`` as the lab needs, or None.

    The runner checks each commit out in a new directory of its own under
    ``.worktrees`` at the repository root and removes it when the run ends:
    it never uses or touches anything else there. It makes ``.worktrees``
    too, if it isn't there, which takes write access to the repository's
    root. Otherwise it has to be a directory in the repository that the
    runner can write in, with no uv settings of its own:

    - something that isn't a directory, or one the runner can't write in,
      fails the run;
    - through a symlink, even to a directory, a worktree can be outside the
      repository, where uv doesn't find the repository's ``uv.toml``, so
      the versions would be built on another Python than the lab's;
    - uv settings in ``.worktrees``, uv reads for the runner's worktrees
      before the repository's ``uv.toml``, with the same effect.

    A filesystem error counts as a problem: the lab can't vouch for the folder.
    """
    try:
        flaw = _worktrees_folder_flaw(repo)
    except OSError as e:
        return (
            f"the lab couldn't check {RUNNER_WORKTREES}, where the runner makes its worktrees: {e}"
        )
    if flaw is None:
        return None
    return (
        f"the runner makes its worktrees under {RUNNER_WORKTREES}/ at the repository root, but "
        f"{flaw}"
    )


def require_worktrees_folder(repo: Path) -> None:
    """The runner must be able to make its worktrees under ``.worktrees`` (see above)."""
    problem = worktrees_folder_problem(repo)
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
        objects: Each entry at the root of that commit that's a harness path,
            however it spells it (see :func:`lab.layout.in_harness`): its name
            and its object, a tree for a directory, a blob for a file.
        book_sha256: The book's SHA-256.
    """

    commit: str
    objects: tuple[tuple[str, str], ...]
    book_sha256: str

    def same_code(self, other: Harness) -> bool:
        """Whether the book and every committed harness file, docs and tests too, are unchanged.

        A commit that adds a harness path spelt another way, such as
        ``Shared/__init__.py``, changes the harness: a Mac checks it out
        into ``shared/``.
        """
        return (self.objects, self.book_sha256) == (other.objects, other.book_sha256)


def _harness_roots(git: Repo, repo: Path, committed: Iterable[str]) -> list[str]:
    """Every name at the repository's top that's a harness path, however it spells one.

    git lists a path only under a name in HEAD's tree (``committed``), in
    the index or on the disk, so asking it about each of these by name finds
    every change in the harness, and nothing outside the harness, such as a
    broken submodule elsewhere, can fail the question. A Mac checks a path
    that spells a harness path another way out into it (see
    :func:`lab.layout.in_harness`).

    Raises:
        Refused: If the lab can't list the repository's top-level folder.
    """
    try:
        on_disk = os.listdir(repo)
    except OSError as e:
        raise Refused(
            "harness",
            f"the lab couldn't list the repository's top-level folder to find the harness: {e}",
        ) from e
    names = {*committed, *git.index_top_level(), *on_disk}
    return sorted(name for name in names if in_harness(name))


def _harness_sources(repo: Path, roots: Iterable[str]) -> list[str]:
    """Every src/ in a harness directory on the disk, however it's spelt.

    The runner's and the lab's virtualenvs put each one on Python's import
    path, and a Mac opens it under another spelling too (see
    :func:`lab.layout.fold`).

    Args:
        repo: The repository.
        roots: The harness's top-level names, as :func:`_harness_roots` finds them.

    Raises:
        Refused: If the lab can't list a harness directory, or a folder under
            a src/. git names nothing there, without failing, but Python finds
            a package's ``__init__`` by name, without listing its folder, so
            it could still import that package.
    """

    def refuse(error: OSError) -> None:
        folder = Path(error.filename).relative_to(repo).as_posix()
        raise Refused(
            "harness",
            f"the lab couldn't list {list_paths([folder])}, where git finds nothing, so it can't "
            f"tell what Python could import there: {error.strerror}",
        ) from error

    sources: list[str] = []
    for root in roots:
        try:
            names = os.listdir(repo / root)
        except (FileNotFoundError, NotADirectoryError):
            # Only in HEAD or the index, or a file such as engines.json: the
            # disk has no src/ there, and so nothing in it that git ignores.
            continue
        except OSError as e:
            raise Refused(
                "harness", f"the lab couldn't list {root} to find its {SOURCE_DIR}/: {e}"
            ) from e
        for name in names:
            if fold(name) == fold(SOURCE_DIR):
                for _ in os.walk(repo / root / name, onerror=refuse):
                    pass
                sources.append(f"{root}/{name}")
    return sources


def _imports(name: str) -> bool:
    """Whether Python imports a file with this name from a folder, as the module it names."""
    return any(
        (module := name.removesuffix(suffix)) != name and module.isidentifier()
        for suffix in _IMPORTED_SUFFIXES
    )


def _runs_unchecked(cache: Path) -> bool:
    """Whether Python would run a module's cache in __pycache__ without checking its source.

    It does when the cache is its own version's and its header says so, as
    ``python -m compileall --invalidation-mode unchecked-hash`` writes one.
    It checks any other against the source's size and modification time, to
    the second, or its hash, and compiles the source when they differ, or
    when it can't read the cache. So one that another version of the source
    left matching both its size and its time isn't caught, nor one forged to.
    """
    try:
        with cache.open("rb") as file:
            header = file.read(_PYC_HEADER_BYTES)
    except OSError:
        return False
    flags = int.from_bytes(header[4:8], "little")
    return (
        len(header) == _PYC_HEADER_BYTES
        and header.startswith(importlib.util.MAGIC_NUMBER)
        and flags == _PYC_UNCHECKED_HASH
    )


def _modules(folder: Path) -> list[str]:
    """The modules with a source in a folder, whose caches Python looks for in its __pycache__."""
    try:
        names = os.listdir(folder)
    except OSError:
        # Gone since the lab listed it, and its caches with it.
        return []
    return [name.removesuffix(".py") for name in names if name.endswith(".py") and _imports(name)]


def _is_cache(entry: Path) -> bool:
    """Whether a file in __pycache__ is what Python opens as a module's cache beside that folder."""
    for module in _modules(entry.parent.parent):
        cache = entry.parent / f"{module}{_CACHE_SUFFIX}"
        if fold(cache.name) == fold(entry.name):
            with contextlib.suppress(OSError):
                if os.path.samefile(cache, entry):
                    return True
    return False


def _python_could_run(source: Path, path: str) -> bool:
    """Whether Python could import what git ignores at ``path`` below a harness src/.

    ``path`` is as :meth:`lab.git.Repo.ignored` names it: a file, or a folder
    git names whole, without looking inside. Python imports by name from the
    packages' folders: an extension module ahead of the ``.py`` beside it, a
    folder with an ``__init__`` ahead of either, a ``.pyc`` with no source,
    and, when it starts, a ``sitecustomize`` in an import root, unless it
    ships its own. From ``__pycache__`` it reads only the caches of the
    modules beside that folder (see :func:`_runs_unchecked`), which it opens
    by their paths, so on a Mac, one whose name differs only in letter case.

    Args:
        source: The src/ directory on the disk.
        path: A path git ignores, from ``source``.
    """
    entry = source / path
    *folders, name = path.removesuffix("/").split("/")
    if not all(folder.isidentifier() for folder in folders):
        return False
    # os.path, not pathlib, which raises for a path into a folder it can't
    # search, where Python finds nothing either.
    if os.path.isdir(entry):
        if name == "__pycache__":
            caches = (f"{module}{_CACHE_SUFFIX}" for module in _modules(entry.parent))
            return any(_runs_unchecked(entry / cache) for cache in caches)
        return name.isidentifier() and any(
            os.path.isfile(entry / f"__init__{suffix}") for suffix in _IMPORTED_SUFFIXES
        )
    if folders[-1:] == ["__pycache__"]:
        return _is_cache(entry) and _runs_unchecked(entry)
    return _imports(name) and os.path.isfile(entry)


def harness_state(git: Repo, repo: Path, book: str) -> Harness:
    """The harness must be clean, so the recorded commit describes the code that runs.

    A path that spells a harness path another way is part of the harness, as
    a Mac checks it out there (see :func:`lab.layout.in_harness`).
    """
    head = git.head()
    top = [] if head is None else git.top_level(head)
    roots = _harness_roots(git, repo, (name for name, _ in top))
    dirty = git.dirty(roots)
    if dirty:
        raise Refused(
            "harness",
            f"the harness ({HARNESS_NAMES}) has uncommitted changes, so the commit the lab "
            f"records wouldn't be the code that ran: {list_paths(dirty)}",
        )
    unwatched = git.unwatched(roots)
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
    unseen = [
        path
        for source in _harness_sources(repo, roots)
        for path in git.ignored([source])
        if _python_could_run(repo / source, path.removeprefix(f"{source}/"))
    ]
    if unseen:
        raise Refused(
            "harness",
            f"the harness ({HARNESS_NAMES}) has files under its {SOURCE_DIR}/ that git ignores "
            "but Python could import, such as an in-place build leaves, so the commit the lab "
            f"records might not be the code that ran: {list_paths(unseen)}. Delete them, or move "
            f"them out of {SOURCE_DIR}/",
        )
    if head is None:
        raise Refused("harness", "the repository has no commit checked out")
    objects = tuple(entry for entry in top if in_harness(entry[0]))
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
