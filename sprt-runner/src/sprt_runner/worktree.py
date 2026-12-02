"""Git worktree management for commit-based SPRT testing.

Creates git worktrees for ``ENGINE:COMMIT`` specs, reads ``engines.json``
from the worktree (or current tree), optionally builds the engine, and
returns the engine's run command and directory.

A run resolves all its specs' commits first (``resolve_commits``). A commit's
worktree lives at ``.worktrees/<sha>`` under the repository root, named after
the full SHA, so no spec's text can put it anywhere else. If something is
there already, the runner reuses it only if it's a clean checkout of that
commit (see ``_reuse_problem``). Anything else might be someone's work, so the
run stops on a ``WorktreeError`` and leaves it as it was, and the log says
where it is and how to clear it. At its end the run removes only the
worktrees it made or reused, which ``RunWorktrees`` keeps track of, and a
reused one only while it's still a clean checkout (see ``remove_worktrees``).

git, and an engine's build, each lead a process group of their own. If the
run is cancelled while one is at work, its group is ended before the cancel
goes on (see ``_run_in_group``).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import shlex
import signal
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import NoReturn

from shared.engine_registry import EngineEntry, EngineRegistryError, load_registry

logger = logging.getLogger(__name__)

# Where a spec's worktree goes, relative to the repository root.
WORKTREES_DIR = ".worktrees"

# How many paths the log names for one problem.
_SHOWN_PATHS = 5

# Variables that point git at another repository, or change how it reads
# one: those `git rev-parse --local-env-vars` names, and two more. A git
# hook sets them, so a run a hook starts has them, and git would act on
# the hook's repository, or its worktree, instead. No git call here
# passes them on. GIT_CONFIG_COUNT and GIT_CONFIG_PARAMETERS, which git
# lists too, carry config set with `git -c`, or by a container: git keeps
# them when it moves into another repository, and so does the runner.
REPOSITORY_VARIABLES = (
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_CONFIG",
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

# How long git, or an engine's build, gets to end after SIGTERM when the run
# is cancelled, before SIGKILL; and how often to look in the meantime. On
# shutdown, the backend SIGKILLs the runner 5 s after its SIGTERM
# (SPRTService.shutdown), so this leaves the cleanup time to finish first.
_STOP_GRACE_S = 2.0
_STOP_POLL_S = 0.05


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


@dataclass
class RunWorktrees:
    """The worktrees one run made or reused, which it removes at its end (see ``remove_worktrees``).

    A commit only their HEADs hold isn't held by anything that outlives the
    run (see ``_reuse_problem``).

    Attributes:
        made: Those the run checked out, each added before
            ``git worktree add``, so that a checkout git leaves behind when
            it fails part-way is removed too.
        reused: Those it found there as clean checkouts of their commits.
    """

    made: list[Path] = field(default_factory=list[Path])
    reused: list[Path] = field(default_factory=list[Path])

    def owns(self, path: Path) -> bool:
        """Whether the run made or reused the worktree at ``path``."""
        return path in self.made or path in self.reused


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
    neither of which stops anything. Nor does git prompt.
    """
    env = {name: value for name, value in os.environ.items() if name not in REPOSITORY_VARIABLES}
    if ceiling is not None:
        env["GIT_CEILING_DIRECTORIES"] = str(ceiling.absolute())
    # git runs outside the terminal's foreground process group, where a
    # prompt for credentials would stop it: it fails, and says why, instead.
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _signal_group(pgid: int, sig: signal.Signals) -> None:
    """Send ``sig`` to the process group ``pgid``, if anything is left in it.

    An empty group raises ProcessLookupError. On macOS, so does a group
    whose only process is an unreaped zombie, with PermissionError.
    """
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pgid, sig)


def _group_left(pgid: int) -> bool:
    """Whether any process is left in the process group ``pgid``.

    Signal 0 sends nothing. On macOS a group whose only process is an
    unreaped zombie answers EPERM, and counts as empty.
    """
    try:
        os.killpg(pgid, 0)
    except (ProcessLookupError, PermissionError):
        return False
    return True


def _id_taken(pid: int) -> bool:
    """Whether some process has the id ``pid``: asked of its session, which signals nothing."""
    try:
        os.getsid(pid)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def _still_ours(process: asyncio.subprocess.Process) -> bool:
    """Whether the process group ``process`` leads can still be signalled by its id.

    The id is ``process``'s own, so it's the group's until ``process`` is
    reaped. After that, no new process gets it while anything is left in
    the group, so if a process has it, the group emptied and the id may now
    lead someone else's.
    """
    return process.returncode is None or not _id_taken(process.pid)


async def _end_group(process: asyncio.subprocess.Process) -> None:
    """End the process group ``process`` leads, with everything in it, and wait for that.

    The group gets SIGTERM, then SIGKILL if anything is still in it once
    ``_STOP_GRACE_S`` is up, or at once if this wait is itself cancelled.
    Neither goes out once its id may be someone else's (see
    ``_still_ours``). Its output is read meanwhile, so that nothing in it
    blocks on a full pipe.
    """
    if _still_ours(process):
        _signal_group(process.pid, signal.SIGTERM)
    reading = asyncio.ensure_future(process.communicate())
    try:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _STOP_GRACE_S
        while _still_ours(process) and _group_left(process.pid) and loop.time() < deadline:
            await asyncio.sleep(_STOP_POLL_S)
    finally:
        if _still_ours(process) and _group_left(process.pid):
            _signal_group(process.pid, signal.SIGKILL)
    await process.wait()
    # Something that left the group could keep the pipes open.
    reading.cancel()


async def _run_in_group(
    argv: Sequence[str], *, cwd: Path, env: Mapping[str, str] | None = None
) -> tuple[int, bytes, bytes]:
    """Run ``argv`` in ``cwd``, leading a process group of its own; return its exit code and output.

    What it starts, such as a hook git runs or a build's compiler, joins its
    group, which stays in the runner's session. If the run is cancelled
    meanwhile, as on SIGTERM, the group is ended before the cancel goes on
    (see ``_end_group``), so the run's cleanup finds what it left, not a
    checkout or a build still writing into the worktree. Its stdin is
    empty, and it can't prompt on the terminal: a process group that isn't
    the terminal's foreground one is stopped as it reads from it.
    """
    process = await asyncio.create_subprocess_exec(
        *argv,
        cwd=str(cwd),
        env=None if env is None else dict(env),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        process_group=0,
    )
    try:
        stdout, stderr = await process.communicate()
    except asyncio.CancelledError:
        await _end_group(process)
        raise
    return (process.returncode if process.returncode is not None else -1), stdout, stderr


async def _git(cwd: Path, *args: str, ceiling: Path | None = None) -> tuple[int, str, str]:
    """Run git in ``cwd``, and return its exit code, stdout and stderr.

    git gets the runner's environment without ``REPOSITORY_VARIABLES``,
    and with ``ceiling``, if given (see ``_environment``). It leads a
    process group of its own, with any hook it runs, which a cancel ends
    (see ``_run_in_group``). git's own signal handling then removes a
    checkout it hasn't finished.
    """
    code, stdout, stderr = await _run_in_group(("git", *args), cwd=cwd, env=_environment(ceiling))
    return code, stdout.decode(errors="replace"), stderr.decode(errors="replace")


async def _git_in(worktree_path: Path, *args: str) -> tuple[int, str, str]:
    """Run git in the worktree, and never in a repository above it.

    Without a ``.git`` file there, git would look further up, find the
    repository the worktree sits in, and answer for that instead. The file
    is checked first, and the ceiling covers it going after that.
    """
    return await _git(worktree_path, *args, ceiling=worktree_path.parent)


def _first_few(paths: Sequence[str]) -> str:
    """The first ``_SHOWN_PATHS`` of ``paths``, and how many more there are."""
    more = len(paths) - _SHOWN_PATHS
    return ", ".join(paths[:_SHOWN_PATHS]) + (f" and {more} more" if more > 0 else "")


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


async def _resolve_commit(repo_root: Path, commit: str) -> str:
    """The full SHA of the commit ``commit`` names.

    ``^{commit}`` peels a tag to its commit, and has git look for an
    abbreviated name among commits alone. git reads everything after
    ``:/`` as a pattern, which would take that in too, but a name like
    that always names a commit. ``--end-of-options`` keeps a name starting
    with ``-`` from being read as an option.

    Raises:
        WorktreeError: If it names no commit, or more than one, or if git
            can't look it up. git's reason goes to the log only.
    """
    name = commit if commit.startswith(":/") else f"{commit}^{{commit}}"
    code, stdout, stderr = await _git(
        repo_root, "rev-parse", "--verify", "--quiet", "--end-of-options", name
    )
    if code == 0:
        return stdout.strip()
    if code == 1:
        # --quiet keeps git from saying why, such as that two commits'
        # names start that way, which it lists. So it's asked again.
        _, _, stderr = await _git(repo_root, "rev-parse", "--verify", "--end-of-options", name)
        logger.warning("git finds no single commit named '%s': %s", commit, stderr.strip())
        raise WorktreeError(f"'{commit}' doesn't name exactly one commit in this repository")
    logger.warning("git couldn't look up '%s': %s", commit, stderr.strip())
    raise WorktreeError(
        f"git couldn't look up '{commit}' in this repository: the runner's log has its reason"
    )


async def resolve_commits(specs: Sequence[EngineSpec], *, repo_root: Path) -> list[EngineSpec]:
    """Each spec, with the commit it names, if any, resolved to a full SHA.

    A run resolves all its specs before it checks any out, so that a name
    that doesn't resolve stops it before anything is built.

    Args:
        specs: Parsed engine specifications.
        repo_root: Path to the git repository root.

    Returns:
        The specs in the same order, each commit a full SHA.

    Raises:
        WorktreeError: If a commit doesn't resolve (see ``_resolve_commit``).
    """
    resolved: list[EngineSpec] = []
    for spec in specs:
        if spec.commit is None:
            resolved.append(spec)
            continue
        sha = await _resolve_commit(repo_root, spec.commit)
        resolved.append(EngineSpec(engine_id=spec.engine_id, commit=sha))
    return resolved


def _load_entries(effective_root: Path, repo_root: Path) -> list[EngineEntry]:
    """The registry in ``effective_root``, or the repository's if a worktree has none.

    Raises:
        WorktreeError: If neither can be read.
    """
    registry_path = effective_root / "engines.json"
    try:
        return load_registry(registry_path)
    except EngineRegistryError as e:
        if effective_root == repo_root:
            raise WorktreeError(f"Cannot read registry at '{registry_path}'") from e
        logger.info(
            "engines.json not found in worktree %s, falling back to %s",
            effective_root,
            repo_root,
        )
        fallback_path = repo_root / "engines.json"
        try:
            return load_registry(fallback_path)
        except EngineRegistryError as e2:
            raise WorktreeError(
                f"Cannot read registry at '{fallback_path}' (fallback): {e2}"
            ) from e2


def _engine_directories(worktree_path: Path, repo_root: Path) -> list[PurePosixPath]:
    """The directory of each engine the worktree's registry lists, where builds write.

    A worktree whose registry can't be read has none.
    """
    try:
        entries = _load_entries(worktree_path, repo_root)
    except WorktreeError:
        return []
    return [PurePosixPath(entry.dir) for entry in entries]


def _inside(path: str, directory: PurePosixPath) -> bool:
    """Whether ``path``, relative to the worktree, is in ``directory``, or is it."""
    parts = PurePosixPath(path).parts
    return parts[: len(directory.parts)] == directory.parts


@dataclass(frozen=True)
class _Problem:
    """Why a worktree can't be reused, and how its owner could clear it.

    Attributes:
        reason: For the error line, which the web UI shows: no paths, no
            commands and none of git's own words.
        advice: For the log: how to clear it.
        detail: For the log too: the files the reason means, if any.
    """

    reason: str
    advice: str
    detail: str = ""


# How to clear a directory that holds no worktree of this repository.
_DELETE = "if nothing in it is needed, delete the directory by hand"

# How to clear a worktree git can't use as it is: its .git file is
# missing, a link or a directory, or names a git directory that isn't its
# own, or git lists another worktree there, or can't read its HEAD. Each
# git remedy fits only some of these, and the wrong one can cut a git
# directory off from its worktree, for the next prune to delete with any
# commit only its reflog holds.
_INSPECT = (
    "look at it by hand, since git can't use it as it is: don't delete it, or run "
    "`git worktree prune`, until you've checked the git directory its .git file names, if it "
    "has one, for commits you want to keep. Pruning deletes the git directory of a worktree "
    "git can't find, with its HEAD, reflog and refs"
)


def _remove(path: str) -> str:
    """How to clear a worktree that isn't a clean checkout of the commit, once no one needs it.

    git worktree remove refuses only while the worktree has uncommitted
    changes or untracked files, so a commit made there that nothing else
    holds would go with it, as would its own refs. On a branch with no
    commits yet, git reflog fails, but rev-list still reads the reflog,
    whichever way the repository keeps its refs.
    """
    return (
        "keep any commit made there that you want on a branch: "
        f"`git -C {path} reflog` lists those its HEAD visited (on a branch with no commits yet, "
        f"`git -C {path} rev-list --no-walk --reflog --single-worktree` does), and "
        f"`git -C {path} for-each-ref refs/worktree/` those its own refs hold. Then remove it "
        f"with `git worktree remove {path}`, which git refuses only while it has uncommitted "
        "changes or untracked files, or move it with `git worktree move`"
    )


def _keep_held(path: str, first: str) -> str:
    """How to clear a worktree that holds commits nothing else does."""
    return (
        f"keep the ones you want on a branch: {first} is one, and its reflog "
        f"(`git -C {path} reflog`) and its own refs (`git -C {path} for-each-ref refs/worktree/`) "
        "hold any others. `git branch <name> <commit>` keeps one. The worktrees this run makes "
        "or reuses don't count, since it removes them. Once it holds none that nothing else "
        "does, the next run reuses it; or, if no one needs them, remove it with "
        f"`git worktree remove {path}`, which loses them"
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
        code, stdout, stderr = await _git_in(
            worktree_path,
            "rev-parse",
            "--quiet",
            "--verify",
            "--symbolic-full-name",
            "--end-of-options",
            name,
        )
        # A name like this also finds a ref under refs/, such as a branch
        # called MERGE_HEAD, which git names in full. Given both, git
        # names neither, which counts as under way.
        if code == 0 and not stdout.strip().startswith("refs/"):
            found.append(operation)
        elif code not in (0, 1):
            return _git_failed("state", worktree_path, stderr)
    if not found:
        return None
    return _Problem(
        f"it has a {found[0]} in progress",
        f"finish or abort the {found[0]} there first, or it's lost",
    )


async def _git_dir(worktree_path: Path) -> Path | None:
    """The git directory git uses for the worktree, or None if git can't open it."""
    code, stdout, stderr = await _git_in(worktree_path, "rev-parse", "--absolute-git-dir")
    if code != 0:
        logger.warning("git can't open %s: %s", worktree_path, stderr.strip())
        return None
    return Path(stdout.strip())


async def _removed_with_it(worktree_path: Path, worktrees: RunWorktrees) -> list[str]:
    """The names of the git directories of the other worktrees the run made or reused.

    A worktree's HEAD is listed under the name of the directory git keeps
    it in. One that's gone, or whose .git file isn't one, holds nothing.
    """
    names: list[str] = []
    for other in sorted({*worktrees.made, *worktrees.reused}):
        git_file = other / ".git"
        if other == worktree_path or git_file.is_symlink() or not git_file.is_file():
            continue
        git_dir = await _git_dir(other)
        if git_dir is not None:
            names.append(git_dir.name)
    return names


async def _reuse_problem(
    repo_root: Path, worktree_path: Path, wanted: str, worktrees: RunWorktrees
) -> _Problem | None:
    """Why what's at ``worktree_path`` isn't a clean checkout of ``wanted``, or None if it is.

    A clean checkout is a worktree git has registered for this repository,
    and can open: its ``.git`` is a file, not a link, naming a git directory
    whose ``gitdir`` file links back to it. It's unlocked and detached at
    exactly that commit, with nothing under way there, no files git is told
    not to check, no uncommitted changes, and no untracked files. Ignored
    files count as build output only in an engine's directory, as its
    registry lists them. And it holds no commit that nothing else does:
    neither the commit itself, nor any in its HEAD's reflog or its own
    refs, is one that no branch, tag or other ref, nor another worktree's
    HEAD, holds. Its own HEAD and refs, such as those under
    ``refs/worktree/``, don't count, since removing it would lose them too.
    Nor do the HEADs of the other worktrees the run made or reused, which it
    removes too.

    Git runs in it only once its ``.git`` file is known to be there, and
    never with the variables that point git elsewhere: otherwise git would
    answer for another repository or worktree. An operation under way is
    looked for before where its HEAD is: one such as a bisect usually moves
    HEAD, and removing the worktree would lose it. Hidden files are looked
    for before any advice to remove it, since git worktree remove would take
    their edits with it. Git's own messages, and the paths, go to the log,
    not into the reason.
    """
    quoted = shlex.quote(str(worktree_path))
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
            return _Problem("git doesn't list it at this path", _INSPECT)
        return _Problem("it isn't a worktree of this repository", _DELETE)
    if len(at_path) > 1:
        # As after a worktree was moved by hand onto one whose directory was
        # deleted, then repaired: the listing's first needn't be the one
        # its .git names, whose HEAD git reads there.
        return _Problem("git lists more than one worktree at this path", _INSPECT)
    if git_file.is_symlink():
        return _Problem("its .git is a symbolic link", _INSPECT)
    if listed.prunable or not has_git_file:
        return _Problem("git can't open it", _INSPECT)
    if listed.branch is None and (not listed.detached or not (listed.head or "").strip("0")):
        # git lists a worktree whose HEAD file is damaged as neither on a
        # branch nor detached, and one whose HEAD file is gone as detached
        # at the null SHA. It can't run in either.
        return _Problem("git can't read its HEAD", _INSPECT)
    git_dir = await _git_dir(worktree_path)
    if git_dir is None:
        return _Problem("git can't open it", _INSPECT)
    linked_from = _linked_from(git_dir)
    if linked_from is None or not _same_file(linked_from, git_file):
        # Its .git file names a git directory that isn't its own, whose
        # state git would read for this worktree's.
        logger.warning(
            "%s's .git file names %s, whose gitdir file doesn't name it back",
            worktree_path,
            git_dir,
        )
        return _Problem("git can't open it", _INSPECT)
    code, stdout, stderr = await _git(repo_root, "rev-parse", "--git-common-dir")
    if code != 0:
        return _git_failed("state", worktree_path, stderr)
    if not _same_file(git_dir.parent, repo_root / stdout.strip() / "worktrees"):
        # A clone's worktree, say: its HEAD and its state are another
        # repository's, at any commit, and this one can't remove it.
        logger.warning("%s's git directory, %s, is another repository's", worktree_path, git_dir)
        return _Problem("git can't open it", _INSPECT)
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
            "they're flagged --skip-worktree or --assume-unchanged, which hides any changes to "
            f"them. If it's a sparse checkout, `git -C {quoted} sparse-checkout disable`; "
            f"otherwise clear the flags with `git -C {quoted} update-index --no-skip-worktree "
            f"-- <file>...` and `git -C {quoted} update-index --no-assume-unchanged -- <file>...`, "
            "and look at those files first",
            _first_few(hidden),
        )
    if listed.locked:
        return _Problem(
            "it's locked",
            f"whoever locked it needs it: if they don't any more, `git worktree unlock {quoted}`, "
            f"then {_remove(quoted)}",
        )
    if listed.branch is not None:
        return _Problem(
            f"it has branch {listed.branch.removeprefix('refs/heads/')} checked out",
            f"if no one needs it, {_remove(quoted)}",
        )
    if listed.head != wanted:
        return _Problem(
            f"it is at {(listed.head or 'no commit')[:12]}, not {wanted[:12]}",
            f"if no one needs it, {_remove(quoted)}",
        )
    code, stdout, stderr = await _git_in(
        worktree_path,
        "--no-optional-locks",
        "status",
        "--porcelain",
        "-z",
        "--untracked-files=all",
        "--ignored=matching",
        "--ignore-submodules=none",
    )
    if code != 0:
        return _git_failed("status", worktree_path, stderr)
    changed: list[str] = []
    ignored: list[str] = []
    entries = iter(stdout.split("\0"))
    for entry in entries:
        if entry[:2] == "!!":
            ignored.append(entry[3:])
        elif entry:
            changed.append(entry[3:])
            if "R" in entry[:2] or "C" in entry[:2]:
                # A rename or copy names where it came from next.
                next(entries, None)
    if changed:
        # A commit on the detached HEAD alone would leave nothing holding
        # it, and git worktree remove would then go ahead.
        return _Problem(
            "it has uncommitted changes",
            f"commit them on a branch (`git -C {quoted} switch -c <name>`, then commit) or move "
            f"them out, then {_remove(quoted)}",
            _first_few(changed),
        )
    engines = _engine_directories(worktree_path, repo_root)
    outside = [path for path in ignored if not any(_inside(path, d) for d in engines)]
    if outside:
        # Such as notes, or secrets, which the repository ignores too.
        return _Problem(
            "it holds ignored files outside the engines' directories, which may not be build "
            "output",
            f"move out any you want to keep, then {_remove(quoted)}",
            _first_few(outside),
        )
    code, reflog, stderr = await _git_in(worktree_path, "rev-list", "--walk-reflogs", "HEAD", "--")
    if code != 0:
        return _git_failed("reflog", worktree_path, stderr)
    code, own_refs, stderr = await _git_in(
        worktree_path, "for-each-ref", "--format=%(objectname)", *_OWN_REFS
    )
    if code != 0:
        return _git_failed("refs", worktree_path, stderr)
    commits = sorted(set(reflog.split()) | set(own_refs.split()) | {wanted})
    removed = [git_dir.name, *await _removed_with_it(worktree_path, worktrees)]
    # Run in the repository, --all holds the refs it sees and every
    # worktree's HEAD. The HEADs of this worktree, and of the others the run
    # made or reused, are left out by the names of their git directories,
    # and this one's own refs aren't seen: removing them would lose them all.
    code, stdout, stderr = await _git(
        repo_root,
        "rev-list",
        "--max-count=1",
        *commits,
        "--not",
        *(f"--exclude=worktrees/{name}/HEAD" for name in removed),
        "--all",
    )
    if code != 0:
        return _git_failed("reflog", worktree_path, stderr)
    if stdout.strip():
        return _Problem(
            "it holds commits that no branch, tag or other worktree's HEAD holds, which "
            "removing it would lose",
            _keep_held(quoted, stdout.split()[0]),
        )
    return None


def _refuse(sha: str, worktree_path: Path, problem: _Problem) -> NoReturn:
    detail = f" ({problem.detail})" if problem.detail else ""
    logger.warning(
        "Not using %s: %s%s. To clear it, %s",
        worktree_path,
        problem.reason,
        detail,
        problem.advice,
    )
    raise WorktreeError(
        f"the worktree directory for commit {sha} already exists, but {problem.reason}. The "
        "runner reuses one only if it's a clean checkout of that commit, and leaves anything "
        "else as it is: its log says where it is and how to clear it"
    )


async def _create_worktree(repo_root: Path, commit: str, worktrees: RunWorktrees) -> Path:
    """Check out ``commit`` at ``.worktrees/<sha>``, or reuse a clean checkout of it there.

    A new worktree is detached at the commit, as a reused one must be.

    Args:
        repo_root: Path to the git repository root.
        commit: The commit, as the spec names it: a SHA, a branch, a tag,
            or a remote-tracking branch such as ``origin/<branch>``.
        worktrees: The run's worktrees. One it already made or reused is
            used as it is, as when base and test share a commit. One this
            call makes or reuses is added, for the run to remove at its end
            (see ``RunWorktrees``).

    Returns:
        Path to the worktree directory.

    Raises:
        WorktreeError: If the commit doesn't resolve, if something other
            than a clean checkout of the commit is there, which is then left
            as it was, or if the checkout fails.
    """
    sha = await _resolve_commit(repo_root, commit)
    worktree_path = repo_root / WORKTREES_DIR / sha
    if worktrees.owns(worktree_path):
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
        problem = await _reuse_problem(repo_root, worktree_path, sha, worktrees)
        if problem is not None:
            _refuse(sha, worktree_path, problem)
        logger.info("Reusing worktree %s, a clean checkout of %s", worktree_path, commit)
        worktrees.reused.append(worktree_path)
        return worktree_path

    logger.info("Creating worktree at %s for commit %s", worktree_path, commit)
    worktrees.made.append(worktree_path)
    code, _, stderr = await _git(
        repo_root, "worktree", "add", "--detach", "--", str(worktree_path), sha
    )
    if code != 0:
        raise WorktreeError(f"Failed to create worktree for commit '{commit}': {stderr.strip()}")
    return worktree_path


async def _build_engine(engine_dir: Path, build_cmd: str) -> None:
    """Run the build command for an engine.

    The build leads a process group of its own, which a cancel ends before
    it goes on (see ``_run_in_group``): left running, a build could write
    into the worktree after the run's cleanup removed it.

    Args:
        engine_dir: Directory where the engine is located.
        build_cmd: Shell command to build the engine.

    Raises:
        WorktreeError: If the build fails.
    """
    logger.info("Building engine in %s: %s", engine_dir, build_cmd)
    code, stdout, stderr = await _run_in_group(("sh", "-c", build_cmd), cwd=engine_dir)

    if code != 0:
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
    worktrees: RunWorktrees,
) -> tuple[str, Path]:
    """Resolve an engine specification to a run command and directory.

    For specs without a commit, reads ``engines.json`` from the current
    repo root. For specs with a commit, creates a git worktree at that
    commit, or reuses a clean checkout of it, and reads the registry from
    there. If ``engines.json`` is absent in the worktree, falls back to
    reading from the repo root.

    If the engine has a build command, it is executed before returning.

    Args:
        spec: Parsed engine specification, its commit resolved by
            ``resolve_commits``.
        repo_root: Path to the git repository root.
        worktrees: The caller's run's worktrees, which a worktree made or
            reused here joins, for the caller to remove (see
            ``_create_worktree``).

    Returns:
        Tuple of (run_command, engine_directory).

    Raises:
        WorktreeError: If the engine cannot be found or built, or if its
            worktree can't be made or reused.
    """
    if spec.commit is not None:
        effective_root = await _create_worktree(repo_root, spec.commit, worktrees)
    else:
        effective_root = repo_root

    entries = _load_entries(effective_root, repo_root)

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


async def cleanup_worktree(worktree_path: Path, *, repo_root: Path, force: bool = True) -> None:
    """Remove a git worktree (best-effort).

    If the worktree path does not exist, this is a no-op. A symbolic link
    is left, with a warning: git worktree remove would remove the worktree
    it leads to. If removal fails (non-zero exit code or unexpected
    exception), a warning is logged but the error is not propagated.

    Args:
        worktree_path: Path to the worktree directory.
        repo_root: Path to the git repository root.
        force: Whether to remove it with whatever is in it. Without
            ``--force``, git refuses while it has uncommitted changes or
            untracked files.
    """
    if worktree_path.is_symlink():
        # As when someone put a link in place of the run's worktree while it ran.
        logger.warning(
            "Leaving %s: it's a symbolic link, and removing it would remove what it leads to",
            worktree_path,
        )
        return
    if not worktree_path.exists():
        logger.debug("Worktree path does not exist, skipping cleanup: %s", worktree_path)
        return

    logger.info("Removing worktree at %s", worktree_path)
    try:
        code, _, stderr = await _git(
            repo_root, "worktree", "remove", *(("--force",) if force else ()), str(worktree_path)
        )
        if code != 0:
            logger.warning("Failed to remove worktree at %s: %s", worktree_path, stderr.strip())
    except Exception:
        logger.warning("Failed to remove worktree at %s", worktree_path, exc_info=True)


async def remove_worktrees(worktrees: RunWorktrees, *, repo_root: Path) -> None:
    """Remove the worktrees the run made, and those it reused that are still clean checkouts.

    One the run made goes with whatever is in it, such as its build output.
    One it reused is checked again first, since someone may have worked
    there while the run went on, maybe for hours: if it's no longer a clean
    checkout of its commit, it's left as it is, and the log says why.
    Otherwise it goes without ``--force``, so that git still refuses if a
    file there changes in between. One that has gone is skipped.
    Best-effort: a failure is logged, and the rest are still removed.

    Args:
        worktrees: The run's worktrees.
        repo_root: Path to the git repository root.
    """
    for path in worktrees.made:
        await cleanup_worktree(path, repo_root=repo_root)
    for path in worktrees.reused:
        if not path.exists(follow_symlinks=False):
            logger.debug("Worktree %s has gone, skipping cleanup", path)
            continue
        try:
            problem = await _reuse_problem(repo_root, path, path.name, worktrees)
        except Exception:
            logger.warning("Leaving %s: couldn't check it again", path, exc_info=True)
            continue
        if problem is not None:
            detail = f" ({problem.detail})" if problem.detail else ""
            logger.warning(
                "Leaving %s, which this run reused, as it is: %s%s now. To clear it, %s",
                path,
                problem.reason,
                detail,
                problem.advice,
            )
            continue
        await cleanup_worktree(path, repo_root=repo_root, force=False)
