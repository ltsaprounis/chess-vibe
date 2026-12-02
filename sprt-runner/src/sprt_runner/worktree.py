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

git, and an engine's build, each lead a session of their own, with no
terminal. If the run is cancelled while one is at work, its process group is
ended before the cancel goes on (see ``_run_in_group``). The first
interrupt while the run removes its worktrees lets git finish them, and a
second ends them (see ``remove_worktrees``).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import shlex
import signal
from collections.abc import Collection, Iterable, Mapping, Sequence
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

# How long, once its group is empty or has had SIGKILL, asyncio gets to
# record that the process leading it has exited.
_EXIT_RECORDED_S = 0.5

# How long the run's removals may go on after an interrupt, such as Ctrl-C,
# before they're ended all the same (see remove_worktrees).
_FINISH_REMOVING_S = 30.0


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

    Attributes:
        made: Those the run checked out, each added before
            ``git worktree add``, so that a checkout git leaves behind when
            it fails part-way is removed too.
        reused: Those it found there as clean checkouts of their commits.
        added: Those of ``made`` that git finished adding, which it unlocked
            as it did: any lock on one is someone's, which its removal
            respects (see ``remove_worktrees``).
        engines: The engines the run plays at each commit, by its full SHA:
            ignored files count as build output only in their directories
            (see ``_reuse_problem``).
    """

    made: list[Path] = field(default_factory=list[Path])
    reused: list[Path] = field(default_factory=list[Path])
    added: list[Path] = field(default_factory=list[Path])
    engines: dict[str, set[str]] = field(default_factory=dict[str, set[str]])

    def owns(self, path: Path) -> bool:
        """Whether the run made or reused the worktree at ``path``."""
        return path in self.made or path in self.reused

    def plan(self, specs: Iterable[EngineSpec]) -> None:
        """Note the engines ``specs`` play at each commit, which ``resolve_commits`` resolved.

        Base and test can share a commit, and so a worktree, whose check
        then counts both engines' build output.
        """
        for spec in specs:
            if spec.commit is not None:
                self.engines.setdefault(spec.commit, set()).add(spec.engine_id)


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


def _parse_worktrees(listing: str, separator: str = "\0") -> list[_ListedWorktree]:
    """Read ``git worktree list --porcelain -z``: NUL after each field, and after each worktree.

    Without ``-z``, a newline comes after each instead.
    """
    worktrees: list[_ListedWorktree] = []
    fields: dict[str, str] = {}
    for line in listing.split(separator):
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
    # git, and a build's own git, run with no terminal to ask on (see
    # _run_in_group): asked for credentials, git fails and says why.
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
    """Whether some process has the id ``pid``, an unreaped zombie included.

    Signal 0 sends nothing. A process someone else owns answers EPERM. On
    macOS, getsid() finds no zombie, as if its id were free.
    """
    try:
        os.kill(pid, 0)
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

    It waits for asyncio to record that ``process`` has exited, not for
    ``wait()``: called before that, ``wait()`` returns only once the pipes
    have closed too, and something that left the group, as with setsid, can
    hold them open for as long as it runs. What it holds is left to it.
    """
    if _still_ours(process):
        _signal_group(process.pid, signal.SIGTERM)
    reading = asyncio.ensure_future(process.communicate())
    loop = asyncio.get_running_loop()
    try:
        try:
            deadline = loop.time() + _STOP_GRACE_S
            while _still_ours(process) and _group_left(process.pid) and loop.time() < deadline:
                await asyncio.sleep(_STOP_POLL_S)
        finally:
            if _still_ours(process) and _group_left(process.pid):
                _signal_group(process.pid, signal.SIGKILL)
        deadline = loop.time() + _EXIT_RECORDED_S
        while process.returncode is None and loop.time() < deadline:
            await asyncio.sleep(_STOP_POLL_S)
    finally:
        reading.cancel()


async def _run_in_group(
    argv: Sequence[str], *, cwd: Path, env: Mapping[str, str] | None = None
) -> tuple[int, bytes, bytes]:
    """Run ``argv`` in ``cwd``, leading a session of its own; return its exit code and output.

    It leads a process group of its own, with the session, which what it
    starts joins, such as a hook git runs or a build's compiler. If the run
    is cancelled meanwhile, as on SIGTERM, the group is ended before the
    cancel goes on (see ``_end_group``), so the run's cleanup finds what it
    left, not a checkout or a build still writing into the worktree. Its
    stdin is empty, and it has no terminal: one that asks there fails at
    once. In the runner's session, out of the terminal's foreground group,
    a read from the terminal would stop it, and the run with it.
    """
    process = await asyncio.create_subprocess_exec(
        *argv,
        cwd=str(cwd),
        env=None if env is None else dict(env),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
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
    session of its own, with any hook it runs, whose process group a cancel
    ends (see ``_run_in_group``). git's own signal handling then removes a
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
        linked = (git_dir / "gitdir").read_text().strip()
    except (OSError, UnicodeDecodeError):
        return None
    return git_dir / linked if linked else None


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


# Where a ref's name ends in a longer one, as in v1~2, main^ or main@{1}:
# none of these can be part of a ref's name (see git check-ref-format), nor
# can whitespace, or any of the characters in _NOT_IN_A_REF.
_AFTER_A_REF = ("~", "^", ":", "@{")
_NOT_IN_A_REF = frozenset("?*[\\")

# How many objects whose names start the same way are looked at, to tell
# whether more than one of them is a commit.
_MOST_CANDIDATES = 32


def _full_sha(name: str) -> bool:
    """Whether ``name`` is a whole SHA-1 or SHA-256 object name."""
    return len(name) in (40, 64) and all(c in "0123456789abcdefABCDEF" for c in name)


def _abbreviation(name: str) -> bool:
    """Whether ``name`` could be the start of an object's name, as git reads one."""
    return 4 <= len(name) < 64 and all(c in "0123456789abcdefABCDEF" for c in name)


def _ref_part(name: str) -> str | None:
    """The ref name ``name`` starts with, as git would look it up, or None if it starts with none.

    A whole SHA names no ref, nor does a search of commit messages (``:/``),
    nor ``@``, which is HEAD, nor a name such as ``@{-1}``.
    """
    if _full_sha(name):
        return None
    ends = [i for i in (name.find(after) for after in _AFTER_A_REF) if i >= 0]
    ref = name[: min(ends, default=len(name))]
    if ref in ("", "@") or any(c in _NOT_IN_A_REF or c.isspace() or ord(c) < 32 for c in ref):
        return None
    return ref


@dataclass(frozen=True)
class _RefsNamed:
    """The refs a name could mean.

    Attributes:
        weighed: Those git weighs for it, in the order it takes them: a ref
            directly under ``refs/``, a tag, a branch, then a
            remote-tracking branch, or a remote's HEAD.
        remote: Remote-tracking branches it's the rest of the name of, as
            ``<remote>/<name>``, which ``git worktree add`` would make a
            branch from.
    """

    weighed: list[str]
    remote: list[str]


async def _refs_named(repo_root: Path, ref: str) -> _RefsNamed:
    """The refs ``ref`` could mean (see ``_RefsNamed``). A root ref such as HEAD isn't looked for.

    git lists a pattern's refs, and any under it as a directory, so only the
    whole names are kept. Its ``*`` doesn't match a ``/``.

    Raises:
        WorktreeError: If git can't list them.
    """
    weighed = (
        f"refs/{ref}",
        f"refs/tags/{ref}",
        f"refs/heads/{ref}",
        f"refs/remotes/{ref}",
        f"refs/remotes/{ref}/HEAD",
    )
    code, stdout, stderr = await _git(
        repo_root, "for-each-ref", "--format=%(refname)", *weighed[:4], f"refs/remotes/*/{ref}"
    )
    if code != 0:
        logger.warning(
            "git can't list the refs named '%s' (exit %d): %s", ref, code, stderr.strip()
        )
        raise WorktreeError(
            f"git couldn't look up '{ref}' in this repository: the runner's log has its reason"
        )
    listed = set(stdout.split())
    return _RefsNamed(
        weighed=[name for name in weighed if name in listed],
        # refs/remotes/<remote>/<ref>, for a remote whose name has no "/".
        remote=sorted(
            name.removeprefix("refs/remotes/")
            for name in listed
            if name.startswith("refs/remotes/")
            and name.endswith(f"/{ref}")
            and name.count("/") == ref.count("/") + 3
        ),
    )


async def _commits_starting(repo_root: Path, prefix: str) -> list[str]:
    """The commits whose names start with ``prefix``, up to ``_MOST_CANDIDATES`` objects' worth."""
    code, stdout, _ = await _git(repo_root, "rev-parse", f"--disambiguate={prefix}")
    if code != 0:
        return []
    commits: list[str] = []
    for name in stdout.split()[:_MOST_CANDIDATES]:
        code, kind, _ = await _git(repo_root, "cat-file", "-t", name)
        if code == 0 and kind.strip() == "commit":
            commits.append(name)
    return commits


async def _unresolved(repo_root: Path, commit: str, code: int) -> WorktreeError:
    """Why ``commit`` didn't resolve, given the exit code of ``git rev-parse --verify --quiet``.

    git exits 1 for a name that names no commit. It exits 128 both when it
    can't open the repository and for some names, such as a reflog entry
    past its end, so on 128 the repository is tried by itself. A git killed
    by a signal, which asyncio reports as a negative code, tells nothing.
    """
    failed = WorktreeError(
        f"git couldn't look up '{commit}' in this repository: the runner's log has its reason"
    )
    if code < 0:
        return failed
    if code != 1:
        opens, _, _ = await _git(repo_root, "rev-parse", "--git-dir")
        if opens != 0:
            return failed
    if _abbreviation(commit) and len(await _commits_starting(repo_root, commit)) > 1:
        return WorktreeError(
            f"'{commit}' is the start of more than one commit's name in this repository: give "
            "more of it"
        )
    # A remote's branch is the commit meant only if the name is that
    # branch's whole name, and no ref here has it: in main~50 or HEAD@{50},
    # it's the rest that names nothing, and origin/main, another commit.
    named = await _refs_named(repo_root, commit) if _ref_part(commit) == commit else None
    remote = [] if named is None or named.weighed else named.remote
    if len(remote) == 1:
        hint = f", but {remote[0]} does: name that instead"
    elif remote:
        hint = f", but {', '.join(remote[:-1])} and {remote[-1]} do: name one of those instead"
    else:
        hint = ""
    return WorktreeError(f"'{commit}' doesn't name a commit in this repository{hint}")


async def _resolve_commit(repo_root: Path, commit: str) -> str:
    """The full SHA of the commit ``commit`` names.

    ``^{commit}`` peels a tag to its commit, and has git look for an
    abbreviated name among commits alone. git reads everything after
    ``:/`` as a pattern, which would take that in too, but a name like
    that always names a commit. ``--end-of-options`` keeps a name starting
    with ``-`` from being read as an option.

    A name more than one ref has, such as a tag and a branch, is refused:
    git takes the first it weighs, the tag, and ``--quiet`` keeps it from
    saying the name is ambiguous, so the run's result would be credited to
    a commit no one meant (see ``_RefsNamed``).

    Raises:
        WorktreeError: If it names no commit, starts more than one commit's
            name, or could mean more than one ref, or if git can't look it
            up. git's reason goes to the log only.
    """
    name = commit if commit.startswith(":/") else f"{commit}^{{commit}}"
    code, stdout, _ = await _git(
        repo_root, "rev-parse", "--verify", "--quiet", "--end-of-options", name
    )
    if code != 0:
        # --quiet keeps git from saying why, such as which commits' names
        # start that way, or how short a reflog is. So it's asked again.
        _, _, why = await _git(repo_root, "rev-parse", "--verify", "--end-of-options", name)
        logger.warning(
            "git can't resolve '%s' (exit %d): %s", commit, code, why.strip() or "it said nothing"
        )
        raise await _unresolved(repo_root, commit, code)
    ref = _ref_part(commit)
    if ref is not None:
        weighed = (await _refs_named(repo_root, ref)).weighed
        if len(weighed) > 1:
            raise WorktreeError(
                f"'{commit}' could mean {', '.join(weighed[:-1])} or {weighed[-1]}, and git would "
                f"take {weighed[0]}: give the full name of the one you mean"
            )
    return stdout.strip()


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

    The error line, which the web UI shows, names no path, and none of the
    parser's words: those go to the log.

    Raises:
        WorktreeError: If neither can be read.
    """
    registry_path = effective_root / "engines.json"
    try:
        return load_registry(registry_path)
    except EngineRegistryError as e:
        if effective_root == repo_root:
            logger.warning("Can't read %s: %s", registry_path, e)
            raise WorktreeError(
                "the repository's engines.json can't be read: the runner's log says why"
            ) from e
        logger.info(
            "engines.json not found in worktree %s, falling back to %s",
            effective_root,
            repo_root,
        )
        fallback_path = repo_root / "engines.json"
        try:
            return load_registry(fallback_path)
        except EngineRegistryError as e2:
            logger.warning("Can't read %s (%s), nor %s: %s", registry_path, e, fallback_path, e2)
            raise WorktreeError(
                "neither the worktree's engines.json nor the repository's can be read: the "
                "runner's log says why"
            ) from e2


def _engine_directories(
    worktree_path: Path, repo_root: Path, engine_ids: Collection[str]
) -> list[PurePosixPath]:
    """The directories of the engines ``engine_ids`` names, where their builds write.

    As the worktree's registry lists them, or the repository's if it has
    none, since that's what its builds read.

    Raises:
        WorktreeError: If neither registry can be read (see ``_load_entries``).
    """
    entries = _load_entries(worktree_path, repo_root)
    return [PurePosixPath(entry.dir) for entry in entries if entry.id in engine_ids]


def _inside(path: str, directory: PurePosixPath) -> bool:
    """Whether ``path``, relative to the worktree, is in an engine's ``directory``, or is it.

    A directory with no parts, as ``.`` has none, would take in the whole
    worktree, so it holds nothing. Nor does one that's absolute, or climbs
    out with ``..``: git lists no path that starts the same way.
    """
    parts = PurePosixPath(path).parts
    return bool(directory.parts) and parts[: len(directory.parts)] == directory.parts


def _above(path: str, directory: PurePosixPath) -> bool:
    """Whether ``path``, relative to the worktree, is a directory that ``directory`` is in."""
    parts = PurePosixPath(path).parts
    return len(parts) < len(directory.parts) and directory.parts[: len(parts)] == parts


# Files an operating system leaves in a directory it shows, which a
# repository may ignore: macOS's Finder, its AppleDouble files, and Windows
# Explorer's thumbnails.
_LITTER = (".DS_Store", "Thumbs.db")


def _litter(path: str) -> bool:
    """Whether ``path`` is a file an operating system left (see ``_LITTER``)."""
    name = PurePosixPath(path).name
    return name in _LITTER or name.startswith("._")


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

# How to clear what git couldn't read, whose words the log has just before.
_ASK_GIT = (
    "git's message above says what's wrong. Once git can read it, the next run checks it again. "
    "Don't delete it, or run `git worktree prune`, before that: either can lose a commit only "
    "its reflog holds"
)


@dataclass(frozen=True)
class _Kept:
    """A git directory this repository keeps for a worktree, in its worktrees directory.

    Attributes:
        name: Its name there: git reads its HEAD's reflog as
            ``worktrees/<name>/HEAD``.
        orphaned: Whether the ``.git`` its gitdir file names is missing, so
            that ``git worktree prune`` would delete it.
        named: Whether the worktree's ``.git`` file names it, or would by
            its name, as ``git worktree repair`` finds it.
    """

    name: str
    orphaned: bool
    named: bool


def _git_dirs(worktrees_dir: Path) -> list[Path]:
    """The git directories the repository keeps for its linked worktrees, in ``worktrees_dir``."""
    try:
        return sorted(entry for entry in worktrees_dir.iterdir() if entry.is_dir())
    except OSError:
        return []


def _named_by(git_file: Path, worktrees_dir: Path) -> str | None:
    """The name of the git directory in ``worktrees_dir`` that ``git_file`` names, if any.

    If the one it names is gone, as after the repository moved, one of the
    same name in ``worktrees_dir`` counts, as ``git worktree repair`` takes it.
    """
    if git_file.is_symlink() or not git_file.is_file():
        return None
    try:
        text = git_file.read_text()
    except (OSError, UnicodeDecodeError):
        return None
    if not text.startswith("gitdir:"):
        return None
    named = git_file.parent / text.removeprefix("gitdir:").strip()
    if _same_file(named.parent, worktrees_dir):
        return named.name
    if not named.exists() and named.name and (worktrees_dir / named.name).is_dir():
        return named.name
    return None


def _kept_for(worktrees_dir: Path, worktree_path: Path) -> list[_Kept]:
    """The git directories the repository keeps for ``worktree_path``, or may have kept.

    Those whose gitdir file names its ``.git``; the one its ``.git`` file
    names (see ``_named_by``); and, among those whose gitdir file names a
    ``.git`` that's gone, those that named one in a directory of the same
    name, as after the repository moved.
    """
    named = _named_by(worktree_path / ".git", worktrees_dir)
    kept: list[_Kept] = []
    for git_dir in _git_dirs(worktrees_dir):
        linked = _linked_from(git_dir)
        orphaned = linked is None or not linked.exists()
        here = (
            linked is not None
            and linked.name == ".git"
            and (
                _same_file(linked.parent, worktree_path)
                or (orphaned and linked.parent.name == worktree_path.name)
            )
        )
        if here or git_dir.name == named:
            kept.append(_Kept(git_dir.name, orphaned, git_dir.name == named))
    return kept


def _transient(worktrees_dir: Path, repo_root: Path) -> list[str]:
    """The names of the git directories of worktrees whose HEADs won't last.

    Those under ``.worktrees/``, which a run may remove at its end, this
    one or another; and those ``git worktree prune`` would delete: unlocked,
    with the ``.git`` their gitdir file names gone.
    """
    names: list[str] = []
    for git_dir in _git_dirs(worktrees_dir):
        linked = _linked_from(git_dir)
        if linked is None or not linked.exists():
            if not (git_dir / "locked").exists():
                names.append(git_dir.name)
        elif _same_file(linked.parent.parent, repo_root / WORKTREES_DIR):
            names.append(git_dir.name)
    return names


def _inspect(repo: str, path: str, kept: Sequence[_Kept], *, repair: bool) -> str:
    """How to clear a worktree git can't use as it is, and keep what git keeps for it.

    ``git worktree prune`` deletes the git directory of a worktree git can't
    find, with its HEAD, reflog and refs. So the advice names each git
    directory the repository keeps for the path, and how to list the commits
    its HEAD visited. If ``git worktree repair`` would reconnect the worktree
    to the only one, which nothing else uses, as after the repository or the
    worktree moved, that's the advice instead.
    """
    if repair:
        return (
            f"reconnect it with `git -C {repo} worktree repair {path}`, and the next run checks it "
            f"again: git keeps its git directory as worktrees/{kept[0].name}, which nothing else "
            "uses. Don't delete it, or run `git worktree prune`, before that: pruning deletes the "
            "git directory of every worktree git can't find, this one's included, with its HEAD, "
            "reflog and refs"
        )
    if not kept:
        return (
            "look at it by hand, since git can't use it as it is: this repository keeps no git "
            "directory for it, but its .git file, if it has one, may name another's, whose reflog "
            "lists the commits its HEAD visited"
        )
    reflogs = " and ".join(f"`git -C {repo} reflog worktrees/{k.name}/HEAD`" for k in kept)
    which, lists = ("directory", "lists") if len(kept) == 1 else ("directories", "list")
    return (
        "look at it by hand, since git can't use it as it is. Don't delete it, or run "
        f"`git worktree prune`, until you've kept any commit you want from the git {which} this "
        f"repository keeps for it: {reflogs} {lists} the commits its HEAD visited, and "
        "`git branch <name> <commit>` keeps one. Pruning deletes the git directory of every "
        "worktree git can't find, with its HEAD, reflog and refs"
    )


def _remove(path: str, ignored: Sequence[str] = ()) -> str:
    """How to clear a worktree that isn't a clean checkout of the commit, once no one needs it.

    git worktree remove refuses only while the worktree has uncommitted
    changes or untracked files, so a commit made there that nothing else
    holds would go with it, as would its own refs, and the ignored files it
    holds, such as notes. Those outside the engines' directories are named
    (``ignored``). On a branch with no commits yet, git reflog fails, but
    rev-list still reads the reflog, whichever way the repository keeps its
    refs.
    """
    deleted = (
        ". Removing it also deletes the ignored files it holds outside the engines' directories "
        f"({_first_few(ignored)}): move out any you want to keep first"
        if ignored
        else ""
    )
    return (
        "keep any commit made there that you want on a branch: "
        f"`git -C {path} reflog` lists those its HEAD visited (on a branch with no commits yet, "
        f"`git -C {path} rev-list --no-walk --reflog --single-worktree` does), and "
        f"`git -C {path} for-each-ref refs/worktree/` those its own refs hold. Then remove it "
        f"with `git worktree remove {path}`, which git refuses only while it has uncommitted "
        f"changes or untracked files, or move it with `git worktree move`{deleted}"
    )


def _keep_held(path: str, first: str) -> str:
    """How to clear a worktree that holds commits nothing else does."""
    return (
        f"keep the ones you want on a branch: {first} is one, and its reflog "
        f"(`git -C {path} reflog`) and its own refs (`git -C {path} for-each-ref refs/worktree/`) "
        "hold any others. `git branch <name> <commit>` keeps one. The HEADs of the worktrees in "
        "the worktrees directory don't count, since a run may remove them, nor do those of "
        "worktrees git would prune. Once it holds none that nothing else does, the next run "
        "reuses it; or, if no one needs them, remove it with "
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


def _git_failed(what: str, worktree_path: Path, code: int, stderr: str) -> _Problem:
    logger.warning(
        "git couldn't read the %s of %s (exit %d): %s",
        what,
        worktree_path,
        code,
        stderr.strip() or "it said nothing",
    )
    return _Problem(f"git couldn't read its {what}", _ASK_GIT)


async def _operation_under_way(worktree_path: Path) -> _Problem | None:
    """A rebase, am, merge, cherry-pick, revert or bisect under way in the worktree, if any."""
    paths = [arg for name, _ in _IN_PROGRESS_PATHS for arg in ("--git-path", name)]
    code, stdout, stderr = await _git_in(worktree_path, "rev-parse", *paths)
    lines = stdout.split("\n")
    if code != 0 or len(lines) != len(_IN_PROGRESS_PATHS) + 1 or lines[-1]:
        return _git_failed("state", worktree_path, code, stderr)
    found = [
        operation
        for (_, operation), line in zip(_IN_PROGRESS_PATHS, lines[:-1], strict=True)
        if (worktree_path / line).exists()
    ]
    for name, operation in _IN_PROGRESS_REFS:
        # A name like this also finds a ref under refs/, such as a branch
        # called MERGE_HEAD, which git names in full. Given more than one,
        # git would name none, so it's told to name the one it would take:
        # the operation's, first, then a tag, then a branch.
        code, stdout, stderr = await _git_in(
            worktree_path,
            *("-c", "core.warnAmbiguousRefs=false"),
            "rev-parse",
            "--quiet",
            "--verify",
            "--symbolic-full-name",
            "--end-of-options",
            name,
        )
        if code == 0 and not stdout.strip().startswith("refs/"):
            found.append(operation)
        elif code not in (0, 1):
            return _git_failed("state", worktree_path, code, stderr)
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
        logger.warning("git can't open %s (exit %d): %s", worktree_path, code, stderr.strip())
        return None
    return Path(stdout.strip())


async def _list_worktrees(repo_root: Path) -> list[_ListedWorktree] | None:
    """The repository's worktrees, as ``git worktree list --porcelain`` lists them, or None.

    git before 2.36 has no ``-z`` there, and exits 129 on it, so it's asked
    again without. Then a path with a newline in it reads as two lines, and
    that worktree isn't found at its path: which only refuses it.
    """
    code, stdout, stderr = await _git(repo_root, "worktree", "list", "--porcelain", "-z")
    if code == 0:
        return _parse_worktrees(stdout)
    if code == 129:
        code, stdout, stderr = await _git(repo_root, "worktree", "list", "--porcelain")
        if code == 0:
            return _parse_worktrees(stdout, "\n")
    logger.warning("git worktree list failed (exit %d): %s", code, stderr.strip())
    return None


def _changes(status: str) -> tuple[list[str], list[str]]:
    """The changed paths, and the ignored ones, ``git status --porcelain -z`` lists."""
    changed: list[str] = []
    ignored: list[str] = []
    entries = iter(status.split("\0"))
    for entry in entries:
        if entry[:2] == "!!":
            ignored.append(entry[3:])
        elif entry:
            changed.append(entry[3:])
            if "R" in entry[:2] or "C" in entry[:2]:
                # A rename or copy names where it came from next.
                next(entries, None)
    return changed, ignored


async def _ignored_outside(
    worktree_path: Path, ignored: Sequence[str], engines: Sequence[PurePosixPath]
) -> list[str] | _Problem:
    """Those of the ``ignored`` paths that aren't build output: in no engine's directory.

    git lists a directory it ignores as a whole once, so one that an
    engine's directory is in, such as ``vendor/`` around ``vendor/ext``, is
    looked into, file by file. What an operating system leaves, such as
    ``.DS_Store``, isn't anyone's work (see ``_LITTER``).
    """
    outside: list[str] = []
    for path in ignored:
        if any(_above(path, directory) for directory in engines):
            code, stdout, stderr = await _git_in(
                worktree_path,
                *("--literal-pathspecs", "ls-files", "--others", "--ignored"),
                *("--exclude-standard", "-z", "--", path),
            )
            if code != 0:
                return _git_failed("ignored files", worktree_path, code, stderr)
            within = [file for file in stdout.split("\0") if file]
        else:
            within = [path]
        outside += [
            file
            for file in within
            if not _litter(file) and not any(_inside(file, d) for d in engines)
        ]
    return outside


async def _reuse_problem(
    repo_root: Path, worktree_path: Path, wanted: str, engine_ids: Collection[str]
) -> _Problem | None:
    """Why what's at ``worktree_path`` isn't a clean checkout of ``wanted``, or None if it is.

    A clean checkout is a worktree git has registered for this repository,
    and can open: its ``.git`` is a file, not a link, naming a git directory
    whose ``gitdir`` file links back to it. It's unlocked and detached at
    exactly that commit, with nothing under way there, no files git is told
    not to check, no uncommitted changes, and no untracked files. Ignored
    files count as build output only in the directories of ``engine_ids``,
    the engines the run plays at that commit, as its registry lists them.
    And it holds no commit that nothing lasting does: neither the commit
    itself, nor any in its HEAD's reflog or its own refs, is one that no
    branch, tag or other ref, nor another worktree's HEAD, holds. Its own
    HEAD and refs, such as those under ``refs/worktree/``, don't count,
    since removing it would lose them too. Nor do the HEADs of the other
    worktrees under ``.worktrees/``, which a run may remove, or of those
    ``git worktree prune`` would delete (see ``_transient``).

    Git runs in it only once its ``.git`` file is known to be there, and
    never with the variables that point git elsewhere: otherwise git would
    answer for another repository or worktree. An operation under way is
    looked for before where its HEAD is: one such as a bisect usually moves
    HEAD, and removing the worktree would lose it. Hidden files, and the
    ignored files outside the engines' directories, are looked for before
    any advice to remove it, since git worktree remove would take them with
    it. The advice for what git can't use as it is names the git directories
    the repository keeps for it (see ``_inspect``). Git's own messages, and
    the paths, go to the log, not into the reason.
    """
    quoted = shlex.quote(str(worktree_path))
    listing = await _list_worktrees(repo_root)
    if listing is None:
        return _Problem("git couldn't list the repository's worktrees", _ASK_GIT)
    code, stdout, stderr = await _git(repo_root, "rev-parse", "--git-common-dir")
    if code != 0:
        return _git_failed("state", worktree_path, code, stderr)
    worktrees_dir = repo_root / stdout.strip() / "worktrees"
    kept = _kept_for(worktrees_dir, worktree_path)
    at_path = [w for w in listing if _same_path(w.path, worktree_path)]
    listed = at_path[0] if at_path else None
    git_file = worktree_path / ".git"
    has_git_file = git_file.is_file() and not git_file.is_symlink()

    def inspect(reason: str) -> _Problem:
        # git worktree repair reconnects a worktree to the git directory its
        # .git file names, which the repository then lists at its path. That's
        # safe only if it's the one git keeps for the path, and nothing else
        # uses it.
        reconnects = [k for k in kept if k.named and k.orphaned]
        repair = has_git_file and len(kept) == 1 and len(reconnects) == 1
        return _Problem(reason, _inspect(shlex.quote(str(repo_root)), quoted, kept, repair=repair))

    if listed is None:
        if has_git_file or kept:
            return inspect("git doesn't list it at this path")
        return _Problem("it isn't a worktree of this repository", _DELETE)
    if len(at_path) > 1:
        # As after a worktree was moved by hand onto one whose directory was
        # deleted, then repaired: the listing's first needn't be the one
        # its .git names, whose HEAD git reads there.
        return inspect("git lists more than one worktree at this path")
    if git_file.is_symlink():
        return inspect("its .git is a symbolic link")
    if listed.prunable or not has_git_file:
        return inspect("git can't open it")
    if listed.branch is None and (not listed.detached or not (listed.head or "").strip("0")):
        # git lists a worktree whose HEAD file is damaged as neither on a
        # branch nor detached, and one whose HEAD file is gone as detached
        # at the null SHA. It can't run in either.
        return inspect("git can't read its HEAD")
    git_dir = await _git_dir(worktree_path)
    if git_dir is None:
        return inspect("git can't open it")
    linked_from = _linked_from(git_dir)
    if linked_from is None or not _same_file(linked_from, git_file):
        # Its .git file names a git directory that isn't its own, whose
        # state git would read for this worktree's.
        logger.warning(
            "%s's .git file names %s, whose gitdir file doesn't name it back",
            worktree_path,
            git_dir,
        )
        return inspect("git can't open it")
    if not _same_file(git_dir.parent, worktrees_dir):
        # A clone's worktree, say: its HEAD and its state are another
        # repository's, at any commit, and this one can't remove it.
        logger.warning("%s's git directory, %s, is another repository's", worktree_path, git_dir)
        return inspect("git can't open it")
    under_way = await _operation_under_way(worktree_path)
    if under_way is not None:
        return under_way
    code, stdout, stderr = await _git_in(worktree_path, "ls-files", "-v")
    if code != 0:
        return _git_failed("files", worktree_path, code, stderr)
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
        return _git_failed("status", worktree_path, code, stderr)
    changed, ignored = _changes(stdout)
    try:
        engines: list[PurePosixPath] | None = _engine_directories(
            worktree_path, repo_root, engine_ids
        )
    except WorktreeError:
        # The log says why. Until it can be read, every ignored file counts.
        engines = None
    outside = await _ignored_outside(worktree_path, ignored, engines or [])
    if isinstance(outside, _Problem):
        return outside
    if listed.locked:
        return _Problem(
            "it's locked",
            f"whoever locked it needs it: if they don't any more, `git worktree unlock {quoted}`, "
            f"then {_remove(quoted, outside)}",
        )
    if listed.branch is not None:
        return _Problem(
            f"it has branch {listed.branch.removeprefix('refs/heads/')} checked out",
            f"if no one needs it, {_remove(quoted, outside)}",
        )
    if listed.head != wanted:
        return _Problem(
            f"it is at {(listed.head or 'no commit')[:12]}, not {wanted[:12]}",
            f"if no one needs it, {_remove(quoted, outside)}",
        )
    if changed:
        # A commit on the detached HEAD alone would leave nothing holding
        # it, and git worktree remove would then go ahead.
        return _Problem(
            "it has uncommitted changes",
            f"commit them on a branch (`git -C {quoted} switch -c <name>`, then commit) or move "
            f"them out, then {_remove(quoted, outside)}",
            _first_few(changed),
        )
    if outside and engines is None:
        # Without the engines' directories, no ignored file can be told
        # from build output.
        return _Problem(
            "it holds ignored files, and the engines.json that says where build output goes "
            "can't be read",
            "fix its engines.json, or the repository's if it has none, and the next run checks it "
            f"again; or move out any you want to keep, then {_remove(quoted)}",
            _first_few(outside),
        )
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
        return _git_failed("reflog", worktree_path, code, stderr)
    code, own_refs, stderr = await _git_in(
        worktree_path, "for-each-ref", "--format=%(objectname)", *_OWN_REFS
    )
    if code != 0:
        return _git_failed("refs", worktree_path, code, stderr)
    commits = sorted(set(reflog.split()) | set(own_refs.split()) | {wanted})
    removed = sorted({git_dir.name, *_transient(worktrees_dir, repo_root)})
    # Run in the repository, --all holds the refs it sees and every
    # worktree's HEAD. The HEADs that won't last are left out by the names
    # of their git directories, and this one's own refs aren't seen:
    # removing it would lose them all.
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
        return _git_failed("reflog", worktree_path, code, stderr)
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


async def _not_added(repo_root: Path, sha: str, worktree_path: Path, stderr: str) -> WorktreeError:
    """Why ``git worktree add`` didn't check out ``sha`` at ``worktree_path``, which wasn't there.

    git refuses a path it still has registered, as when the directory was
    deleted by hand, and advises pruning it. A prune would delete the git
    directory of every worktree whose directory is gone, with any commit
    only its reflog holds, and ``git worktree remove`` that of this one
    alone. So the error line has none of git's words, and the log, the
    advice to keep those commits first. A worktree git did make, as when a
    post-checkout hook fails, the run removes as one it made.
    """
    logger.warning("git worktree add failed for %s: %s", worktree_path, stderr.strip())
    failed = WorktreeError(f"git couldn't check out commit {sha}: the runner's log has its reason")
    if worktree_path.exists(follow_symlinks=False):
        return failed
    code, stdout, _ = await _git(repo_root, "rev-parse", "--git-common-dir")
    if code != 0:
        return failed
    # With the directory gone, each git directory kept for it names a .git
    # that's gone too.
    kept = _kept_for(repo_root / stdout.strip() / "worktrees", worktree_path)
    if not kept:
        return failed
    repo = shlex.quote(str(repo_root))
    reflogs = " and ".join(f"`git -C {repo} reflog worktrees/{k.name}/HEAD`" for k in kept)
    logger.warning(
        "Not using %s: its directory is gone, but git still keeps a git directory for it. To "
        "clear it, keep any commit you want on a branch first: %s lists those its HEAD "
        "visited, and `git branch <name> <commit>` keeps one. Then `git -C %s worktree remove "
        "%s` deletes what git keeps for it",
        worktree_path,
        reflogs,
        repo,
        shlex.quote(str(worktree_path)),
    )
    return WorktreeError(
        f"the worktree directory for commit {sha} is gone, but git still has it registered: "
        "the runner's log says where it was and how to clear it"
    )


async def _create_worktree(
    repo_root: Path, commit: str, worktrees: RunWorktrees, engine_id: str | None = None
) -> Path:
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
        engine_id: The engine the run plays from it. Ignored files count as
            build output only in the directories of the engines the run
            plays at the commit (see ``RunWorktrees.plan``).

    Returns:
        Path to the worktree directory.

    Raises:
        WorktreeError: If the commit doesn't resolve, if something other
            than a clean checkout of the commit is there, which is then left
            as it was, or if the checkout fails.
    """
    sha = await _resolve_commit(repo_root, commit)
    engine_ids = worktrees.engines.setdefault(sha, set())
    if engine_id is not None:
        engine_ids.add(engine_id)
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
        problem = await _reuse_problem(repo_root, worktree_path, sha, engine_ids)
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
        raise await _not_added(repo_root, sha, worktree_path, stderr)
    worktrees.added.append(worktree_path)
    return worktree_path


async def _build_engine(engine_dir: Path, build_cmd: str) -> None:
    """Run the build command for an engine.

    The build leads a session of its own, whose process group a cancel ends
    before it goes on (see ``_run_in_group``): left running, a build could
    write into the worktree after the run's cleanup removed it. It has no
    terminal, and gets the environment git does, without the variables
    that would point its own git at a hook's repository (see
    ``_environment``).

    Args:
        engine_dir: Directory where the engine is located.
        build_cmd: Shell command to build the engine.

    Raises:
        WorktreeError: If the build fails.
    """
    logger.info("Building engine in %s: %s", engine_dir, build_cmd)
    code, stdout, stderr = await _run_in_group(
        ("sh", "-c", build_cmd), cwd=engine_dir, env=_environment()
    )

    if code != 0:
        raise WorktreeError(
            f"Engine build failed in '{engine_dir}':\n"
            f"stdout: {stdout.decode(errors='replace').strip()}\n"
            f"stderr: {stderr.decode(errors='replace').strip()}"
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
        effective_root = await _create_worktree(repo_root, spec.commit, worktrees, spec.engine_id)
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


async def cleanup_worktree(
    worktree_path: Path, *, repo_root: Path, force: bool = True, even_locked: bool = False
) -> None:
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
            untracked files, and with it, while it's locked.
        even_locked: Whether to remove it locked too, as git leaves a
            worktree it was stopped in the middle of adding ("initializing").
            It takes ``--force`` twice.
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
            repo_root,
            "worktree",
            "remove",
            *(("--force",) if force else ()),
            *(("--force",) if force and even_locked else ()),
            str(worktree_path),
        )
        if code != 0:
            logger.warning("Failed to remove worktree at %s: %s", worktree_path, stderr.strip())
    except Exception:
        logger.warning("Failed to remove worktree at %s", worktree_path, exc_info=True)


async def remove_worktrees(worktrees: RunWorktrees, *, repo_root: Path) -> None:
    """Remove the worktrees the run made, and those it reused that are still clean checkouts.

    One the run made goes with whatever is in it, such as its build output,
    unless someone locked it after git added it; one git didn't finish
    adding goes locked too, as git leaves it. One it reused is checked again
    first, since someone may have worked
    there while the run went on, maybe for hours: if it's no longer a clean
    checkout of its commit, it's left as it is, and the log says why.
    Otherwise it goes without ``--force``, so that git still refuses if a
    tracked file there changes, or an untracked one appears, in between. One
    that has gone is skipped. Best-effort: a failure is logged, and the rest
    are still removed.

    A cancel, as ``run_sprt`` makes of each SIGINT (Ctrl-C), SIGTERM or
    SIGHUP, lets the removals finish first, for up to
    ``_FINISH_REMOVING_S``, then goes on. git, in a session of its own,
    doesn't see the signal, and only a cancel would end it, part-way through
    a removal, leaving a worktree that every later run refuses. A second
    cancel, or the time limit, ends them all the same.

    Args:
        worktrees: The run's worktrees.
        repo_root: Path to the git repository root.
    """
    removing = asyncio.ensure_future(_remove_each(worktrees, repo_root=repo_root))
    try:
        await asyncio.shield(removing)
    except asyncio.CancelledError:
        if not removing.done():
            logger.warning(
                "Finishing the removal of this run's worktrees first: interrupt again to stop "
                "at once"
            )
            try:
                await asyncio.wait_for(asyncio.shield(removing), _FINISH_REMOVING_S)
            except TimeoutError:
                await _end(removing)
            except asyncio.CancelledError:
                await _end(removing)
                raise
        raise


async def _end(task: asyncio.Future[None]) -> None:
    """Cancel ``task``, and wait for it to end."""
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


async def _remove_each(worktrees: RunWorktrees, *, repo_root: Path) -> None:
    """Remove each of the run's worktrees, as ``remove_worktrees`` describes."""
    for path in worktrees.made:
        await cleanup_worktree(path, repo_root=repo_root, even_locked=path not in worktrees.added)
    for path in worktrees.reused:
        if not path.exists(follow_symlinks=False):
            logger.debug("Worktree %s has gone, skipping cleanup", path)
            continue
        try:
            problem = await _reuse_problem(
                repo_root, path, path.name, worktrees.engines.get(path.name, set())
            )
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
