"""Git worktree management for commit-based SPRT testing.

Creates git worktrees for ``ENGINE[:COMMIT]`` specs, reads ``engines.json``
from the worktree (or current tree), optionally builds the engine, and
returns the engine's run command and directory.

A spec's commit is resolved first, and its worktree lives at
``.worktrees/<sha>`` under the repository root, named after the full SHA, so
no spec's text can put it anywhere else. If something is there already, the
runner reuses it only if it's a clean checkout of that commit (see
``_reuse_problem``). Anything else might be someone's work, so the run stops
on a ``WorktreeError`` and leaves it as it was, and the log says how to clear
it. The caller removes only the worktrees a run made or reused, which it
keeps a list of (see ``_create_worktree``).
"""

from __future__ import annotations

import asyncio
import logging
import os
import shlex
from dataclasses import dataclass
from pathlib import Path
from typing import NoReturn

from shared.engine_registry import EngineRegistryError, load_registry

logger = logging.getLogger(__name__)

# Where a spec's worktree goes, relative to the repository root.
WORKTREES_DIR = ".worktrees"

# How many paths a refusal, or its advice, names.
_SHOWN_PATHS = 5

# Variables that point git at another repository, or change how it reads
# one: those `git rev-parse --local-env-vars` names, and two more. A git
# hook sets them, so a run a hook starts has them, and git would act on
# the hook's repository, or its worktree, instead. No git call here
# passes them on.
REPOSITORY_VARIABLES = (
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_CONFIG",
    "GIT_CONFIG_COUNT",
    "GIT_CONFIG_PARAMETERS",
    "GIT_DIR",
    "GIT_GRAFT_FILE",
    "GIT_IMPLICIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_INTERNAL_SUPER_PREFIX",
    "GIT_NAMESPACE",
    "GIT_NO_REPLACE_OBJECTS",
    "GIT_OBJECT_DIRECTORY",
    "GIT_PREFIX",
    "GIT_REPLACE_REF_BASE",
    "GIT_SHALLOW_FILE",
    "GIT_WORK_TREE",
)

# The refs a worktree has of its own, which go with it.
_OWN_REFS = ("refs/worktree/", "refs/bisect/", "refs/rewritten/")


class WorktreeError(Exception):
    """Raised when worktree or engine resolution fails."""


@dataclass(frozen=True)
class EngineSpec:
    """Parsed engine specification.

    Attributes:
        engine_id: Engine identifier from engines.json.
        commit: Git commit SHA, or None for the current working tree.
    """

    engine_id: str
    commit: str | None


def parse_engine_spec(spec: str) -> EngineSpec:
    """Parse an ``ENGINE[:COMMIT]`` specification string.

    Args:
        spec: Engine specification, e.g. ``"random-engine"`` or
            ``"random-engine:abc123"``.

    Returns:
        Parsed EngineSpec.

    Raises:
        ValueError: If the engine ID is empty.
    """
    if ":" in spec:
        engine_id, commit = spec.split(":", 1)
        commit = commit if commit else None
    else:
        engine_id = spec
        commit = None

    if not engine_id:
        raise ValueError("Engine ID must not be empty")

    return EngineSpec(engine_id=engine_id, commit=commit)


@dataclass(frozen=True)
class _ListedWorktree:
    """One worktree, as ``git worktree list --porcelain`` describes it.

    Attributes:
        path: Where it is, as git spells it.
        head: The commit checked out: all zeros if git can't read it, None
            for a bare repository.
        branch: The branch checked out, as a full ref, or None.
        detached: Whether its HEAD is detached.
        locked: Whether someone has locked it.
        prunable: Whether git considers it gone, or broken.
    """

    path: str
    head: str | None
    branch: str | None
    detached: bool
    locked: bool
    prunable: bool


def _parse_worktrees(listing: str) -> list[_ListedWorktree]:
    """Read ``git worktree list --porcelain -z``: NUL after each field, and after each worktree."""
    worktrees: list[_ListedWorktree] = []
    fields: dict[str, str] = {}
    for line in listing.split("\0"):
        if line:
            key, _, value = line.partition(" ")
            fields[key] = value
            continue
        if "worktree" in fields:
            worktrees.append(
                _ListedWorktree(
                    path=fields["worktree"],
                    head=fields.get("HEAD"),
                    branch=fields.get("branch"),
                    detached="detached" in fields,
                    locked="locked" in fields,
                    prunable="prunable" in fields,
                )
            )
        fields = {}
    return worktrees


def _environment(ceiling: Path | None = None) -> dict[str, str]:
    """The runner's environment without ``REPOSITORY_VARIABLES``, and with ``ceiling``, if given.

    git doesn't look for a repository above a ceiling, which it ignores
    unless it's absolute. A ``:`` in its path would split it in two,
    neither of which stops anything.
    """
    env = {name: value for name, value in os.environ.items() if name not in REPOSITORY_VARIABLES}
    if ceiling is not None:
        env["GIT_CEILING_DIRECTORIES"] = str(ceiling.absolute())
    return env


async def _git(cwd: Path, *args: str, ceiling: Path | None = None) -> tuple[int, str, str]:
    """Run git in ``cwd``, and return its exit code, stdout and stderr.

    git gets the runner's environment without ``REPOSITORY_VARIABLES``,
    and with ``ceiling``, if given (see ``_environment``).

    If the run is cancelled, as on SIGTERM, git is still read to its end, so
    that it can't block on a full pipe, and left to finish: the run's
    cleanup then finds what git left, not a checkout still under way, which
    git would refuse to remove.
    """
    process = await asyncio.create_subprocess_exec(
        "git",
        *args,
        cwd=str(cwd),
        env=_environment(ceiling),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await process.communicate()
    except asyncio.CancelledError:
        await process.communicate()
        raise
    code = process.returncode if process.returncode is not None else -1
    return code, stdout.decode(errors="replace"), stderr.decode(errors="replace")


async def _git_in(worktree_path: Path, *args: str) -> tuple[int, str, str]:
    """Run git in the worktree, and never in a repository above it.

    Without a ``.git`` file there, git would look further up, find the
    repository the worktree sits in, and answer for that instead. The file
    is checked first, and the ceiling covers it going after that.
    """
    return await _git(worktree_path, *args, ceiling=worktree_path.parent)


def _first_few(paths: list[str], separator: str) -> str:
    """The first ``_SHOWN_PATHS`` of ``paths``, and how many more there are."""
    more = len(paths) - _SHOWN_PATHS
    return separator.join(paths[:_SHOWN_PATHS]) + (f" and {more} more" if more > 0 else "")


def _linked_from(git_dir: Path) -> Path | None:
    """The ``.git`` file a worktree's git directory names back, or None if it names none.

    A worktree's git directory has a ``gitdir`` file naming the worktree's
    ``.git``, which git worktree remove checks too. It may be relative to
    the git directory.
    """
    try:
        return git_dir / (git_dir / "gitdir").read_text().strip()
    except OSError:
        return None


def _same_file(one: Path, other: Path) -> bool:
    """Whether ``one`` and ``other`` are the same file; False if either is missing."""
    try:
        return one.samefile(other)
    except OSError:
        return False


def _same_path(listed: str, path: Path) -> bool:
    """Whether a path git listed is ``path``, however either is spelled."""
    try:
        return Path(listed).samefile(path)
    except OSError:
        return False


async def _resolve_commit(repo_root: Path, commit: str) -> str | None:
    """The full SHA of the commit a spec names, or None if it names none.

    ``--end-of-options`` keeps a name starting with ``-`` from being read as
    an option.
    """
    code, stdout, _ = await _git(
        repo_root, "rev-parse", "--verify", "--quiet", "--end-of-options", f"{commit}^{{commit}}"
    )
    return stdout.strip() if code == 0 else None


@dataclass(frozen=True)
class _Problem:
    """Why a worktree can't be reused, and how its owner could clear it.

    Attributes:
        reason: For the error line, which the web UI shows: no absolute
            paths, no commands and none of git's own words.
        advice: For the log.
    """

    reason: str
    advice: str


# How to clear a directory that holds no worktree of this repository.
_DELETE = "if nothing in it is needed, delete the directory by hand"

# How to clear a directory with a .git file that git doesn't list where it
# is, as when it or the repository was moved by hand. Its git directory may
# hold commits only its reflog does, which a prune would delete.
_RECONNECT = (
    "if it's a worktree of this repository that was moved here, or whose repository was "
    "moved, `git worktree repair {path}`, run in the repository, reconnects it, and the "
    "runner then checks it in full; otherwise, " + _DELETE
)

# How to clear a worktree whose .git file is gone, or names another git
# directory. git worktree remove can't remove it, and git worktree prune
# would delete its HEAD, reflog and refs, while repair keeps them.
_REPAIR = (
    "run `git worktree repair` in the repository, which mends its .git file, then run "
    "again: the runner then checks it in full"
)

# The same, when a directory stands where its .git file should be, which
# git worktree repair won't replace.
_MOVE_AND_REPAIR = (
    "its .git is a directory, where git expects the file `git worktree add` makes: move "
    "it out of the way, since it could be someone's, then " + _REPAIR
)

# The same, when a symbolic link does, which git worktree repair would
# write through.
_UNLINK_AND_REPAIR = "delete the link itself, not what it leads to, then " + _REPAIR

# How to clear a worktree moved here by hand from a place its git directory
# still names, which is gone. git worktree repair would point its .git at
# the git directory registered for this path instead, cutting it off from
# its own, which the next prune would delete, with any commit only it
# holds. If that place is still there, repair writes a new .git into it,
# which keeps its git directory.
_MOVE_BACK = (
    "its .git file names the git directory of a worktree at {old}, which isn't there: if "
    "it was moved here from there, move it back to {old}, which keeps that git directory"
)

# How to clear a worktree whose .git names another repository's git
# directory: that repository's worktree, or this one's, taken over by a
# copy of this repository that ran git worktree repair.
_OTHER_REPOSITORY = (
    "its .git file names a git directory of another repository, {git_dir}: if the worktree "
    "is that repository's, move it with that repository's `git worktree move`; if it's "
    "this one's, as when a copy of this repository ran `git worktree repair`, running "
    "`git worktree repair` here points it back"
)

# For a path git lists more than one worktree at.
_LISTED_TWICE = "which one is there isn't clear: `git worktree list --porcelain` shows them"

# How to clear a worktree whose HEAD git can't read: writing a commit into
# the file mends it, and keeps its reflog, index and refs, which pruning it
# would delete. A reftable keeps HEAD's ref in the table instead, where git
# update-ref mends it.
_MEND_HEAD = (
    "its HEAD file, in the git directory its .git file names, is damaged or missing: write "
    "{sha}, the commit it's named after, into that file, or, if the repository keeps its "
    "refs in a reftable, run `git -C {path} update-ref --no-deref HEAD {sha}`, then run "
    "again. The runner then checks it in full, and its reflog keeps any later commit"
)

# Goes before advice that needs the worktree unlocked: git worktree remove
# refuses a locked worktree.
_UNLOCK_FIRST = (
    "whoever locked it needs it: if they don't any more, `git worktree unlock {path}`, then "
)

# How to clear a worktree that isn't a clean checkout of the commit, once no
# one needs it. git worktree remove refuses only while the worktree has
# uncommitted changes or untracked files, so a commit made there that
# nothing else holds would go with it, as would its own refs. On a branch
# with no commits yet, git reflog fails, but rev-list still reads the
# reflog, whichever way the repository keeps its refs.
_REMOVE = (
    "keep any commit made there that you want on a branch: `git -C {path} reflog` lists "
    "those its HEAD visited (on a branch with no commits yet, "
    "`git -C {path} rev-list --no-walk --reflog --single-worktree` does), and "
    "`git -C {path} for-each-ref refs/worktree/` those its own refs hold. Then remove it "
    "with `git worktree remove {path}`, which git refuses only while it has uncommitted "
    "changes or untracked files, or move it with `git worktree move`"
)

# How to clear a worktree that holds commits nothing else does.
_KEEP_HELD = (
    "keep the ones you want on a branch: {first} is one, and its reflog "
    "(`git -C {path} reflog`) and its own refs (`git -C {path} for-each-ref refs/worktree/`) "
    "hold any others. `git branch <name> <commit>` keeps one. Once it holds none that "
    "nothing else does, the next run reuses it; or, if no one needs them, remove it with "
    "`git worktree remove {path}`, which loses them"
)

# What git keeps in a worktree's git directory while an operation is under
# way there, and what to call it. The worktree's HEAD and status can look
# clean in the middle of one, as at a rebase's ``edit`` stop.
_IN_PROGRESS_PATHS = (
    ("rebase-merge", "rebase"),
    ("rebase-apply", "rebase or am"),
    ("sequencer", "cherry-pick or revert"),
    ("BISECT_LOG", "bisect"),
)

# The same, kept as refs: files in some repositories, and refs in a
# reftable one, so they're read as refs.
_IN_PROGRESS_REFS = (
    ("MERGE_HEAD", "merge"),
    ("CHERRY_PICK_HEAD", "cherry-pick"),
    ("REVERT_HEAD", "revert"),
)


def _git_failed(what: str, worktree_path: Path, stderr: str) -> _Problem:
    logger.warning("git %s failed for %s: %s", what, worktree_path, stderr.strip())
    return _Problem(f"git couldn't read its {what}", "see git's message above")


async def _operation_under_way(worktree_path: Path) -> _Problem | None:
    """A rebase, am, merge, cherry-pick, revert or bisect under way in the worktree, if any."""
    paths = [arg for name, _ in _IN_PROGRESS_PATHS for arg in ("--git-path", name)]
    code, stdout, stderr = await _git_in(worktree_path, "rev-parse", *paths)
    lines = stdout.split("\n")
    if code != 0 or len(lines) != len(_IN_PROGRESS_PATHS) + 1 or lines[-1]:
        return _git_failed("state", worktree_path, stderr)
    found = [
        operation
        for (_, operation), line in zip(_IN_PROGRESS_PATHS, lines[:-1], strict=True)
        if (worktree_path / line).exists()
    ]
    for name, operation in _IN_PROGRESS_REFS:
        code, _, stderr = await _git_in(
            worktree_path, "rev-parse", "--quiet", "--verify", "--end-of-options", name
        )
        if code == 0:
            found.append(operation)
        elif code != 1:
            return _git_failed("state", worktree_path, stderr)
    if not found:
        return None
    return _Problem(
        f"it has a {found[0]} in progress",
        f"finish or abort the {found[0]} there first, or it's lost",
    )


async def _reuse_problem(repo_root: Path, worktree_path: Path, wanted: str) -> _Problem | None:
    """Why what's at ``worktree_path`` isn't a clean checkout of ``wanted``, or None if it is.

    A clean checkout is a worktree git has registered for this repository,
    and can open: its ``.git`` is a file, not a link, naming a git directory
    whose ``gitdir`` file links back to it. It's unlocked and detached at
    exactly that commit, with nothing under way there, no files git is told
    not to check, no uncommitted changes, and no untracked files (ignored
    ones, such as build output, don't count). And it holds no commit that
    nothing else does: neither the commit itself, nor any in its HEAD's
    reflog or its own refs, is one that no branch, tag or other ref, nor
    another worktree's HEAD, holds. Its own HEAD and refs, such as those
    under ``refs/worktree/``, don't count, since removing it would lose
    them too.

    Git runs in it only once its ``.git`` file is known to be there, and
    never with the variables that point git elsewhere: otherwise git would
    answer for another repository or worktree. An operation under way is
    looked for before where its HEAD is: one such as a bisect usually moves
    HEAD, and removing the worktree would lose it. Hidden files are looked
    for before any advice to remove it, since git worktree remove would take
    their edits with it. Git's own messages go to the log, not into the
    reason.
    """
    quoted = shlex.quote(str(worktree_path))
    remove = "if no one needs it, " + _REMOVE.format(path=quoted)
    code, stdout, stderr = await _git(repo_root, "worktree", "list", "--porcelain", "-z")
    if code != 0:
        logger.warning("git worktree list failed: %s", stderr.strip())
        return _Problem("git couldn't list the repository's worktrees", "see git's message above")
    at_path = [w for w in _parse_worktrees(stdout) if _same_path(w.path, worktree_path)]
    listed = at_path[0] if at_path else None
    git_file = worktree_path / ".git"
    has_git_file = git_file.is_file() and not git_file.is_symlink()
    if listed is None:
        if has_git_file:
            return _Problem("git doesn't list it at this path", _RECONNECT.format(path=quoted))
        return _Problem("it isn't a worktree of this repository", _DELETE)
    if len(at_path) > 1:
        # As after a worktree was moved by hand onto one whose directory was
        # deleted, then repaired: the listing's first needn't be the one
        # its .git names, whose HEAD git reads there.
        return _Problem("git lists more than one worktree at this path", _LISTED_TWICE)
    if git_file.is_symlink():
        return _Problem("its .git is a symbolic link", _UNLINK_AND_REPAIR)
    if listed.prunable or not has_git_file:
        return _Problem("git can't open it", _MOVE_AND_REPAIR if git_file.is_dir() else _REPAIR)
    if listed.branch is None and (not listed.detached or not (listed.head or "").strip("0")):
        # git lists a worktree whose HEAD file is damaged as neither on a
        # branch nor detached, and one whose HEAD file is gone as detached
        # at the null SHA. It can't run in either.
        return _Problem("git can't read its HEAD", _MEND_HEAD.format(sha=wanted, path=quoted))
    code, stdout, stderr = await _git_in(worktree_path, "rev-parse", "--absolute-git-dir")
    if code != 0:
        logger.warning("git can't open %s: %s", worktree_path, stderr.strip())
        return _Problem("git can't open it", _REPAIR)
    git_dir = Path(stdout.strip())
    linked_from = _linked_from(git_dir)
    if linked_from is None or not _same_file(linked_from, git_file):
        # Its .git file names a git directory that isn't its own, whose
        # state git would read for this worktree's.
        logger.warning(
            "%s's .git file names %s, whose gitdir file doesn't name it back",
            worktree_path,
            git_dir,
        )
        if linked_from is not None and not linked_from.parent.exists(follow_symlinks=False):
            old = shlex.quote(str(linked_from.parent))
            return _Problem("git can't open it", _MOVE_BACK.format(old=old))
        return _Problem("git can't open it", _REPAIR)
    code, stdout, stderr = await _git(repo_root, "rev-parse", "--git-common-dir")
    if code != 0:
        return _git_failed("state", worktree_path, stderr)
    if not _same_file(git_dir.parent, repo_root / stdout.strip() / "worktrees"):
        # A clone's worktree, say: its HEAD and its state are another
        # repository's, at any commit, and this one can't remove it.
        logger.warning("%s's git directory, %s, is another repository's", worktree_path, git_dir)
        git_dir_quoted = shlex.quote(str(git_dir))
        return _Problem("git can't open it", _OTHER_REPOSITORY.format(git_dir=git_dir_quoted))
    under_way = await _operation_under_way(worktree_path)
    if under_way is not None:
        return under_way
    code, stdout, stderr = await _git_in(worktree_path, "ls-files", "-v")
    if code != 0:
        return _git_failed("files", worktree_path, stderr)
    hidden = [line[2:] for line in stdout.splitlines() if line[:1].islower() or line[:1] == "S"]
    if hidden:
        # update-index applies only one of --no-skip-worktree and
        # --no-assume-unchanged, given both, so each has a command.
        return _Problem(
            "it has files git is told not to check",
            f"{_first_few(hidden, ' ')} {'is' if len(hidden) == 1 else 'are'} flagged "
            "--skip-worktree or --assume-unchanged, which hides any changes to them. If it's a "
            f"sparse checkout, `git -C {quoted} sparse-checkout disable`; otherwise clear the "
            f"flags with `git -C {quoted} update-index --no-skip-worktree -- <file>...` and "
            f"`git -C {quoted} update-index --no-assume-unchanged -- <file>...`, and look at "
            "those files first",
        )
    if listed.locked:
        return _Problem(
            "it's locked", _UNLOCK_FIRST.format(path=quoted) + _REMOVE.format(path=quoted)
        )
    if listed.branch is not None:
        return _Problem(
            f"it has branch {listed.branch.removeprefix('refs/heads/')} checked out", remove
        )
    if listed.head != wanted:
        return _Problem(f"it is at {(listed.head or 'no commit')[:12]}, not {wanted[:12]}", remove)
    code, stdout, stderr = await _git_in(
        worktree_path,
        "--no-optional-locks",
        "status",
        "--porcelain",
        "--untracked-files=all",
        "--ignore-submodules=none",
    )
    if code != 0:
        return _git_failed("status", worktree_path, stderr)
    changed = [line[3:] for line in stdout.splitlines() if line.strip()]
    if changed:
        # A commit on the detached HEAD alone would leave nothing holding
        # it, and git worktree remove would then go ahead.
        return _Problem(
            f"it has uncommitted changes: {_first_few(changed, ', ')}",
            f"commit them on a branch (`git -C {quoted} switch -c <name>`, then commit) "
            "or move them out, then " + _REMOVE.format(path=quoted),
        )
    code, reflog, stderr = await _git_in(worktree_path, "reflog", "--format=%H", "HEAD", "--")
    if code != 0:
        return _git_failed("reflog", worktree_path, stderr)
    code, own_refs, stderr = await _git_in(
        worktree_path, "for-each-ref", "--format=%(objectname)", *_OWN_REFS
    )
    if code != 0:
        return _git_failed("refs", worktree_path, stderr)
    commits = sorted(set(reflog.split()) | set(own_refs.split()) | {wanted})
    # Run in the repository, --all holds the refs it sees and every
    # worktree's HEAD. This worktree's HEAD is left out by the name of its
    # git directory, and its own refs aren't seen: removing it would lose
    # them all.
    code, stdout, stderr = await _git(
        repo_root,
        "rev-list",
        "--max-count=1",
        *commits,
        "--not",
        f"--exclude=worktrees/{git_dir.name}/HEAD",
        "--all",
    )
    if code != 0:
        return _git_failed("reflog", worktree_path, stderr)
    if stdout.strip():
        return _Problem(
            "it holds commits that no branch, tag or other worktree's HEAD holds, which "
            "removing it would lose",
            _KEEP_HELD.format(path=quoted, first=stdout.split()[0]),
        )
    return None


def _refuse(sha: str, worktree_path: Path, problem: _Problem) -> NoReturn:
    logger.warning(
        "Not using %s: %s. To clear it, %s", worktree_path, problem.reason, problem.advice
    )
    raise WorktreeError(
        f"{WORKTREES_DIR}/{sha} already exists, but {problem.reason}. The runner reuses one "
        "only if it's a clean checkout of that commit, and leaves anything else as it is: its "
        "log says how to clear it"
    )


async def _create_worktree(repo_root: Path, commit: str, worktrees: list[Path]) -> Path:
    """Check out ``commit`` at ``.worktrees/<sha>``, or reuse a clean checkout of it there.

    A new worktree is detached at the commit, as a reused one must be.

    Args:
        repo_root: Path to the git repository root.
        commit: The commit, as the spec names it: a SHA, a branch, a tag,
            or a remote-tracking branch such as ``origin/<branch>``.
        worktrees: The worktrees the run owns, for it to remove at its end.
            One already in it is reused as it is, as when base and test share
            a commit. One this call makes, or reuses, is added: a new one
            before ``git worktree add``, so that a checkout git leaves behind
            when it fails part-way is removed too.

    Returns:
        Path to the worktree directory.

    Raises:
        WorktreeError: If the commit doesn't resolve, if something other
            than a clean checkout of the commit is there, which is then left
            as it was, or if the checkout fails.
    """
    sha = await _resolve_commit(repo_root, commit)
    if sha is None:
        raise WorktreeError(f"'{commit}' doesn't name a commit in this repository")
    worktree_path = repo_root / WORKTREES_DIR / sha
    if worktree_path in worktrees:
        return worktree_path
    if worktree_path.is_symlink():
        # It could lead to someone's registered worktree, which git would
        # then match, so it's refused before anything reads through it.
        _refuse(
            sha,
            worktree_path,
            _Problem("it's a symbolic link", "delete the link itself, not what it leads to"),
        )
    if worktree_path.exists():
        problem = await _reuse_problem(repo_root, worktree_path, sha)
        if problem is not None:
            _refuse(sha, worktree_path, problem)
        logger.info("Reusing worktree %s, a clean checkout of %s", worktree_path, commit)
        worktrees.append(worktree_path)
        return worktree_path

    logger.info("Creating worktree at %s for commit %s", worktree_path, commit)
    worktrees.append(worktree_path)
    code, _, stderr = await _git(
        repo_root, "worktree", "add", "--detach", "--", str(worktree_path), sha
    )
    if code != 0:
        raise WorktreeError(f"Failed to create worktree for commit '{commit}': {stderr.strip()}")
    return worktree_path


async def _build_engine(engine_dir: Path, build_cmd: str) -> None:
    """Run the build command for an engine.

    Args:
        engine_dir: Directory where the engine is located.
        build_cmd: Shell command to build the engine.

    Raises:
        WorktreeError: If the build fails.
    """
    logger.info("Building engine in %s: %s", engine_dir, build_cmd)
    process = await asyncio.create_subprocess_exec(
        "sh",
        "-c",
        build_cmd,
        cwd=str(engine_dir),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await process.communicate()

    if process.returncode != 0:
        raise WorktreeError(
            f"Engine build failed in '{engine_dir}':\n"
            f"stdout: {stdout.decode().strip()}\n"
            f"stderr: {stderr.decode().strip()}"
        )

    logger.info("Build succeeded in %s", engine_dir)


async def resolve_engine_path(
    spec: EngineSpec,
    *,
    repo_root: Path,
    worktrees: list[Path],
) -> tuple[str, Path]:
    """Resolve an engine specification to a run command and directory.

    For specs without a commit, reads ``engines.json`` from the current
    repo root. For specs with a commit, creates a git worktree at that
    commit, or reuses a clean checkout of it, and reads the registry from
    there. If ``engines.json`` is absent in the worktree, falls back to
    reading from the repo root.

    If the engine has a build command, it is executed before returning.

    Args:
        spec: Parsed engine specification.
        repo_root: Path to the git repository root.
        worktrees: The worktrees the caller's run owns, which a worktree
            made or reused here joins, for the caller to remove (see
            ``_create_worktree``).

    Returns:
        Tuple of (run_command, engine_directory).

    Raises:
        WorktreeError: If the engine cannot be found or built, or if its
            worktree can't be made or reused.
    """
    if spec.commit is not None:
        worktree_path = await _create_worktree(repo_root, spec.commit, worktrees)
        effective_root = worktree_path
    else:
        effective_root = repo_root

    # Load engine registry — fall back to repo root when absent in worktree
    registry_path = effective_root / "engines.json"
    try:
        entries = load_registry(registry_path)
    except EngineRegistryError as e:
        if effective_root != repo_root:
            logger.info(
                "engines.json not found in worktree %s, falling back to %s",
                effective_root,
                repo_root,
            )
            fallback_path = repo_root / "engines.json"
            try:
                entries = load_registry(fallback_path)
            except EngineRegistryError as e2:
                raise WorktreeError(
                    f"Cannot read registry at '{fallback_path}' (fallback): {e2}"
                ) from e2
        else:
            raise WorktreeError(f"Cannot read registry at '{registry_path}'") from e

    # Find the engine entry
    entry = None
    for e in entries:
        if e.id == spec.engine_id:
            entry = e
            break

    if entry is None:
        available = [e.id for e in entries]
        raise WorktreeError(
            f"Engine '{spec.engine_id}' not found in registry. Available engines: {available}"
        )

    engine_dir = effective_root / entry.dir

    # Build if needed
    if entry.build is not None:
        await _build_engine(engine_dir, entry.build)

    return entry.run, engine_dir


async def cleanup_worktree(worktree_path: Path, *, repo_root: Path) -> None:
    """Remove a git worktree (best-effort).

    If the worktree path does not exist, this is a no-op. If removal fails
    (non-zero exit code or unexpected exception), a warning is logged but
    the error is not propagated.

    Args:
        worktree_path: Path to the worktree directory.
        repo_root: Path to the git repository root.
    """
    if not worktree_path.exists():
        logger.debug("Worktree path does not exist, skipping cleanup: %s", worktree_path)
        return

    logger.info("Removing worktree at %s", worktree_path)
    try:
        process = await asyncio.create_subprocess_exec(
            "git",
            "worktree",
            "remove",
            "--force",
            str(worktree_path),
            cwd=str(repo_root),
            env=_environment(),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await process.communicate()

        if process.returncode != 0:
            logger.warning(
                "Failed to remove worktree at %s: %s",
                worktree_path,
                stderr.decode().strip(),
            )
    except Exception:
        logger.warning("Failed to remove worktree at %s", worktree_path, exc_info=True)
