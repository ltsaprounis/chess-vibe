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

git, and an engine's build, each run in a session of their own, with no
terminal. If the run is cancelled while one is at work, its process group is
ended before the cancel goes on (see ``_run_in_group``), except git's
removal of a worktree, which a cancel never ends: ended part-way, it would
leave a worktree every later run refuses. The removals get up to
``_FINISH_REMOVING_S`` once a signal has stopped the run, or once one comes
while they run; another Ctrl-C, or that limit, stops the wait, and git
finishes the removal under way by itself (see ``remove_worktrees``). Until
git has deleted the worktree, the lock on its git directory that the
removal holds, where it can take one, refuses a run at that commit (see
``cleanup_worktree``).
"""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import functools
import logging
import os
import re
import shlex
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import IO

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
# (SPRTService.shutdown), so this leaves them time to end first. Removing
# the run's worktrees can take longer: SIGKILL then leaves the removal under
# way to git, which finishes it, and the rest where they are.
_STOP_GRACE_S = 2.0
_STOP_POLL_S = 0.05

# How long, once its group is empty or has had SIGKILL, asyncio gets to
# record that the process leading it has exited.
_EXIT_RECORDED_S = 0.5

# How long the run's removals may go on once a signal has stopped the run, or
# comes while they run, before the run stops waiting for them: git finishes
# the removal under way by itself, and the rest are left (see
# remove_worktrees).
_FINISH_REMOVING_S = 30.0

# Runs what it's given with no descriptor but the standard three, holding
# those it was handed until that exits, and exits with its code, nonzero if
# a signal ended it. SIGINT, SIGTERM and SIGHUP end neither it nor, through
# it, what it runs, which gets them as it was given them: its command line
# has the runner's interpreter in it, which `pkill -f` may look for. Not a
# shell: dash, /bin/sh on Debian and Ubuntu, reads a redirection that would
# close a descriptor above 9 as an argument, and one that closes stdout.
_HOLDER = (
    "import signal, subprocess, sys\n"
    "stops = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)\n"
    "given = [(s, signal.signal(s, signal.SIG_IGN)) for s in stops]\n"
    "def as_given():\n"
    "    for s, h in given:\n"
    "        signal.signal(s, h)\n"
    "sys.exit(subprocess.call(sys.argv[1:], preexec_fn=as_given))\n"
)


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
    """

    made: list[Path] = field(default_factory=list[Path])
    reused: list[Path] = field(default_factory=list[Path])
    added: list[Path] = field(default_factory=list[Path])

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


def _environment(ceiling: Path | None = None, *, untranslated: bool = False) -> dict[str, str]:
    """The runner's environment without ``REPOSITORY_VARIABLES``, and with ``ceiling``, if given.

    git doesn't look for a repository above a ceiling, which it ignores
    unless it's absolute. A ``:`` in its path would split it in two,
    neither of which stops anything. Nor does git prompt. ``untranslated``,
    it speaks in the C locale, for words of its that are read.
    """
    env = {name: value for name, value in os.environ.items() if name not in REPOSITORY_VARIABLES}
    if ceiling is not None:
        env["GIT_CEILING_DIRECTORIES"] = str(ceiling.absolute())
    # git, and a build's own git, run with no terminal to ask on (see
    # _run_in_group): asked for credentials, git fails and says why.
    env["GIT_TERMINAL_PROMPT"] = "0"
    if untranslated:
        env["LC_ALL"] = "C"
        env.pop("LANGUAGE", None)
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


async def _run_to_its_end(
    argv: Sequence[str], *, cwd: Path, env: Mapping[str, str], holding: Sequence[int] = ()
) -> tuple[int, str]:
    """Run ``argv`` in ``cwd``, in a session of its own, and return its exit code and stderr.

    Unlike ``_run_in_group``, a cancel only stops the wait: what it runs
    goes on to its end by itself, as git's removal of a worktree must, which
    ended part-way leaves a worktree every later run refuses. asyncio would
    end it with SIGKILL once its transport closed, so it isn't one of
    asyncio's subprocesses, and is looked at until it exits. Its stderr goes
    to a file no one else can open, which it can go on writing to once the
    run has gone, where a write to a pipe no one reads would end it; without
    one, as with a full temporary directory, what it says is lost, which
    what's returned says, but it still runs. A thread then waits for it, so
    that it's reaped. The descriptors in ``holding``, with the lock on what
    each is open on, go to a process that runs it with them closed, and
    waits for it (see ``_HOLDER``): so they're held until it exits, whatever
    the run does, and nothing it starts, as a daemon git may, holds them on
    after that (see ``_lock_removal``). It has no terminal, and reads
    nothing.
    """
    if holding:
        argv = (sys.executable, "-I", "-c", _HOLDER, *argv)
    with contextlib.ExitStack() as files:
        try:
            said: IO[bytes] | None = files.enter_context(tempfile.TemporaryFile())
        except OSError:
            said = None
        process = subprocess.Popen(
            list(argv),
            cwd=cwd,
            env=dict(env),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL if said is None else said,
            start_new_session=True,
            pass_fds=tuple(holding),
        )
        try:
            while (code := process.poll()) is None:
                await asyncio.sleep(_STOP_POLL_S)
        except asyncio.CancelledError:
            threading.Thread(target=process.wait, daemon=True).start()
            raise
        if said is None:
            return code, "what it said wasn't kept: no temporary file could be made for it"
        said.seek(0)
        return code, said.read().decode(errors="replace")


async def _git(
    cwd: Path, *args: str, ceiling: Path | None = None, untranslated: bool = False
) -> tuple[int, str, str]:
    """Run git in ``cwd``, and return its exit code, stdout and stderr.

    git gets the runner's environment without ``REPOSITORY_VARIABLES``,
    and with ``ceiling``, if given (see ``_environment``). It leads a
    session of its own, with any hook it runs, whose process group a cancel
    ends (see ``_run_in_group``). git's own signal handling then removes a
    checkout it hasn't finished.
    """
    env = _environment(ceiling, untranslated=untranslated)
    code, stdout, stderr = await _run_in_group(("git", *args), cwd=cwd, env=env)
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


# Whether a path is there, and what it is. As git does, any error looking
# counts as its not being there: a folder macOS protects, say, or a network
# mount that has dropped, where Path's own methods raise. Not so for the
# run's own .worktrees/<sha>, which it would check out, and remove (see
# _looked_at).


def _looked_at(path: Path) -> os.stat_result | None:
    """What's at ``path``, a symbolic link not followed, or None if looking finds nothing there.

    Raises:
        OSError: If looking fails any other way, as on a drive or a network
            mount that has dropped, for a moment or for good, or in a
            directory that can't be read: what's there may be someone's.
    """
    try:
        return path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return None


def _exists(path: Path) -> bool:
    """Whether ``path`` is there, a symbolic link to nothing not counted."""
    try:
        return path.exists()
    except (OSError, ValueError):
        return False


def _there(path: Path) -> bool:
    """Whether ``path`` is there, a symbolic link to nothing counted."""
    try:
        return path.exists(follow_symlinks=False)
    except (OSError, ValueError):
        return False


def _is_file(path: Path) -> bool:
    """Whether ``path`` is a file, or a symbolic link to one."""
    try:
        return path.is_file()
    except (OSError, ValueError):
        return False


def _is_dir(path: Path) -> bool:
    """Whether ``path`` is a directory, or a symbolic link to one."""
    try:
        return path.is_dir()
    except (OSError, ValueError):
        return False


def _is_link(path: Path) -> bool:
    """Whether ``path`` is a symbolic link."""
    try:
        return path.is_symlink()
    except (OSError, ValueError):
        return False


def _same_file(one: Path, other: Path) -> bool:
    """Whether ``one`` and ``other`` are the same file; False if either is missing.

    Or if either names what no path can be, as with a NUL in a name read
    from a damaged gitdir file.
    """
    try:
        return one.samefile(other)
    except (OSError, ValueError):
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


_HEX = frozenset("0123456789abcdefABCDEF")


def _full_sha(name: str, length: int | None = None) -> bool:
    """Whether ``name`` is a whole object name: ``length`` digits, or a SHA-1's or SHA-256's."""
    lengths = (40, 64) if length is None else (length,)
    return len(name) in lengths and all(c in _HEX for c in name)


def _abbreviation(name: str, length: int = 64) -> bool:
    """Whether ``name`` could be the start of an object's name, as git reads one.

    ``length`` is the length of a whole one, as in the repository.
    """
    return 4 <= len(name) < length and all(c in _HEX for c in name)


def _ref_part(name: str, length: int | None = None) -> str | None:
    """The ref name ``name`` starts with, as git would look it up, or None if it starts with none.

    A whole SHA names no ref, ``length`` digits long if given, nor does a
    search of commit messages (``:/``), nor ``@``, which is HEAD, nor a
    name such as ``@{-1}``.
    """
    if _full_sha(name, length):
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


# git's own words, in the C locale, for a name it could take more than one
# way: more than one ref, or a ref and the start of an object's name. It
# takes the first it weighs, and says so only without --quiet.
_AMBIGUOUS = re.compile(r"warning: refname '.*' is ambiguous\.")

# What follows a branch's name to mean its upstream, or where it's pushed,
# in any case: git reads a branch for these, never a tag.
_BRANCH_MARK = re.compile(r"@\{(?:u|upstream|push)\}", re.IGNORECASE)

# The names that name nothing for which git exits 128, not 1: a reflog
# entry past its end, or of a reflog that's empty, as after git reflog
# expire. Otherwise it exits 128 when something keeps it from looking, as
# for a repository it won't open, or a corrupt object.
_NO_SUCH_ENTRY = re.compile(r"fatal: log for '.*' only has \d+ entries|fatal: log for .+ is empty")


async def _unresolved(repo_root: Path, commit: str, code: int, said: str) -> WorktreeError:
    """Why ``commit`` didn't resolve, given ``git rev-parse --verify --quiet``'s exit code.

    git exits 1 for a name that names no commit. It exits 128 for a reflog
    entry past its end, or of an empty reflog, and when something keeps it
    from looking, which only what it ``said`` asked again without
    ``--quiet`` tells apart. A git killed by a signal, which asyncio reports
    as a negative code, tells nothing. Its words are split into lines at
    newlines alone: a ref's name may hold other line separators.
    """
    failed = WorktreeError(
        f"git couldn't look up '{commit}' in this repository: the runner's log has its reason"
    )
    if code < 0:
        return failed
    if code != 1 and not any(_NO_SUCH_ENTRY.fullmatch(line) for line in said.split("\n")):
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


def _weighing_failed(name: str, what: str, code: int, stderr: str) -> WorktreeError:
    """The refusal of a name git failed to weigh: it can't be told that nothing else is meant."""
    logger.warning(
        "git can't weigh '%s' (%s, exit %d): %s",
        name,
        what,
        code,
        stderr.strip() or "it said nothing",
    )
    return WorktreeError(
        f"git couldn't look up '{name}' in this repository: the runner's log has its reason"
    )


async def _full_ref_name(repo_root: Path, ref: str) -> str | None:
    """The full name of the ref named ``ref``: None if no ref has the name, or more than one does.

    As git finds refs: under another case too, on a filesystem that doesn't
    tell cases apart. Where the user's config turns git's warning of an
    ambiguous name off, git would name the first of several, so it's on.

    Raises:
        WorktreeError: If git fails to look.
    """
    code, stdout, stderr = await _git(
        repo_root,
        *("-c", "core.warnAmbiguousRefs=true"),
        *("rev-parse", "--verify", "--quiet", "--symbolic-full-name", "--end-of-options", ref),
    )
    # git exits 1 for a name that isn't one, as the start of more than one
    # object's name that no ref has.
    if code not in (0, 1):
        raise _weighing_failed(ref, "which ref has the name", code, stderr)
    return stdout.strip() or None


async def _logs_named(repo_root: Path, ref: str) -> int:
    """How many of the refs git weighs for the name ``ref`` have a reflog, which ``ref@{n}`` reads.

    Raises:
        WorktreeError: If git can't list the refs (see ``_refs_named``).
    """
    count = 0
    for full in (await _refs_named(repo_root, ref)).weighed:
        code, _, _ = await _git(repo_root, "reflog", "exists", full)
        if code == 0:
            count += 1
    return count


async def _commits_meant(repo_root: Path, prefix: str) -> set[str] | None:
    """The commits an object whose name starts with ``prefix`` would mean, or None if too many.

    A commit means itself, and a tag, the commit it peels to. Past
    ``_MOST_CANDIDATES`` objects, which ones are commits isn't told.

    Raises:
        WorktreeError: If git fails to list them, or to tell what one is.
    """
    code, stdout, stderr = await _git(repo_root, "rev-parse", f"--disambiguate={prefix}")
    if code != 0:
        raise _weighing_failed(prefix, "which objects' names start with it", code, stderr)
    names = stdout.split()
    if len(names) > _MOST_CANDIDATES:
        return None
    commits: set[str] = set()
    for name in names:
        code, kind, stderr = await _git(repo_root, "cat-file", "-t", name)
        if code != 0:
            raise _weighing_failed(prefix, "what an object named like it is", code, stderr)
        if kind.strip() == "commit":
            commits.add(name)
        elif kind.strip() == "tag":
            # git exits 1 for a tag of something other than a commit.
            code, peeled, stderr = await _git(
                repo_root,
                "rev-parse",
                "--verify",
                "--quiet",
                "--end-of-options",
                f"{name}^{{commit}}",
            )
            if code == 0:
                commits.add(peeled.strip())
            elif code != 1:
                raise _weighing_failed(prefix, "what an object named like it is", code, stderr)
    return commits


async def _another_meant(repo_root: Path, commit: str, sha: str, *, warned: bool) -> bool:
    """Whether ``commit``, which git resolved to ``sha``, could mean another commit too.

    git takes a whole object name, as long as ``sha``, as that object, and
    warns if a ref has the name too: nothing else is meant. A ref named like
    the start of an object's name is weighed whether or not git ``warned``:
    git warns when one object's name starts that way, and takes the ref, but
    not when more than one does. Another commit could be meant if another
    ref has the name, which git warns of, or if a commit, or a tag of one,
    other than the one the ref names, starts that way. After ``@{``, git
    reads a reflog, or a branch's upstream, which no object has: a branch is
    all an upstream can mean, and a reflog, any of the refs git weighs that
    has one. For any other name, git's warning that it's ambiguous decides.
    """
    length = len(sha)
    ref = _ref_part(commit, length)
    if _full_sha(commit, length) or (ref is not None and _full_sha(ref, length)):
        return False
    if ref is None or not _abbreviation(ref, length):
        return warned
    rest = commit[len(ref) :]
    if rest.startswith("@{"):
        return not _BRANCH_MARK.match(rest) and await _logs_named(repo_root, ref) > 1
    full = await _full_ref_name(repo_root, ref)
    if full is None:
        # More than one ref has the name, which git warns of, or none does,
        # and git took the start of a commit's name.
        return warned
    code, named, _ = await _git(
        repo_root, "rev-parse", "--verify", "--quiet", "--end-of-options", f"{full}^{{commit}}"
    )
    if code != 0:
        return True
    meant = await _commits_meant(repo_root, ref)
    return meant is None or bool(meant - {named.strip()})


async def _resolve_commit(repo_root: Path, commit: str) -> str:
    """The full SHA of the commit ``commit`` names.

    ``^{commit}`` peels a tag to its commit, and has git look for an
    abbreviated name among commits alone. git reads everything after
    ``:/`` as a pattern, which would take that in too, but a name like
    that always names a commit. ``--end-of-options`` keeps a name starting
    with ``-`` from being read as an option.

    A name git calls ambiguous is refused: more than one ref, such as a tag
    and a branch, or a ref and the start of a commit's name. git takes the
    first it weighs, the tag, and ``--quiet`` keeps it from saying so, so
    the run's result would be credited to a commit no one meant. git's
    verdict is the one that counts: it weighs root refs such as
    ``ORIG_HEAD``, expands ``@{-1}`` to a branch's name, finds a tag on
    macOS's filesystem by a name in another case, and reads a branch's
    reflog or upstream for ``v1@{1}`` or ``v1@{u}``, which a tag has none of.
    It warns of more than that, though, and of a ref named like the start
    of a commit's name, of less: see ``_another_meant``. The refusal names
    the refs that clash where git's weighing of the name lists them (see
    ``_RefsNamed``). A search of commit messages, which can't be ambiguous,
    isn't run again to ask.

    Raises:
        WorktreeError: If it names no commit, starts more than one commit's
            name, or is ambiguous, or if git can't look it up. git's reason
            goes to the log only.
    """
    name = commit if commit.startswith(":/") else f"{commit}^{{commit}}"
    code, stdout, _ = await _git(
        repo_root, "rev-parse", "--verify", "--quiet", "--end-of-options", name
    )
    if code == 0 and commit.startswith(":/"):
        return stdout.strip()
    # --quiet keeps git from saying why a name doesn't resolve, such as which
    # commits' names start that way, or how short a reflog is, and that it's
    # ambiguous. So it's asked again without, untranslated, as its words are
    # read, and warning of an ambiguous name where the user's config doesn't.
    _, _, said = await _git(
        repo_root,
        *("-c", "core.warnAmbiguousRefs=true"),
        *("rev-parse", "--verify", "--end-of-options", name),
        untranslated=True,
    )
    if code != 0:
        logger.warning(
            "git can't resolve '%s' (exit %d): %s", commit, code, said.strip() or "it said nothing"
        )
        raise await _unresolved(repo_root, commit, code, said)
    sha = stdout.strip()
    # A ref's name may hold a line separator other than a newline.
    warned = any(_AMBIGUOUS.fullmatch(line) for line in said.split("\n"))
    if await _another_meant(repo_root, commit, sha, warned=warned):
        logger.warning(
            "git finds more than one thing '%s' could mean, and would take %s: %s",
            commit,
            sha,
            said.strip() or "it didn't say so",
        )
        ref = _ref_part(commit, len(sha))
        weighed = [] if ref is None else (await _refs_named(repo_root, ref)).weighed
        if len(weighed) > 1:
            raise WorktreeError(
                f"'{commit}' could mean {', '.join(weighed[:-1])} or {weighed[-1]}, and git would "
                f"take {weighed[0]}: give the full name of the one you mean"
            )
        such = weighed[0] if weighed else "refs/heads/<branch>, refs/tags/<tag>"
        raise WorktreeError(
            f"'{commit}' could mean more than one ref, or a ref and a commit, and git would take "
            f"the first it finds: give the full name of the one you mean, such as {such} or the "
            "commit's SHA"
        )
    return sha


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
    """The registry in ``effective_root``, or the repository's if a worktree's can't be read.

    The error line, which the web UI shows, names no path, and none of the
    parser's words: those go to the log. A registry that isn't UTF-8 is one
    that can't be read, as any other, as is one the JSON parser gives up on,
    nested too deep, or with too long a number.

    Raises:
        WorktreeError: If neither can be read.
    """
    registry_path = effective_root / "engines.json"
    try:
        return load_registry(registry_path)
    except (EngineRegistryError, ValueError, RecursionError) as e:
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
        except (EngineRegistryError, ValueError, RecursionError) as e2:
            logger.warning("Can't read %s (%s), nor %s: %s", registry_path, e, fallback_path, e2)
            raise WorktreeError(
                "neither the worktree's engines.json nor the repository's can be read: the "
                "runner's log says why"
            ) from e2


def _engine_directories(worktree_path: Path, repo_root: Path) -> list[PurePosixPath]:
    """The directories of the engines the registry lists, where their builds write.

    As the worktree's registry lists them, or the repository's if it has
    none, since that's what its builds read. Every engine's counts, not only
    those a run plays: a worktree kept after a run that played two engines
    at its commit holds both's output.

    Raises:
        WorktreeError: If neither registry can be read (see ``_load_entries``).
    """
    return [PurePosixPath(entry.dir) for entry in _load_entries(worktree_path, repo_root)]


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
    """Whether ``path`` is a file an operating system left (see ``_LITTER``).

    Those are files: git lists a directory it ignores with a trailing
    ``/``, and one named like them, such as ``._drafts/``, is someone's.
    """
    name = PurePosixPath(path).name
    return not path.endswith("/") and (name in _LITTER or name.startswith("._"))


@dataclass(frozen=True)
class _Problem:
    """Why a worktree can't be reused, and how its owner could clear it.

    Attributes:
        reason: For the error line, which the web UI shows: no paths, no
            commands and none of git's own words.
        advice: For the log: how to clear it.
        detail: For the log too: the files the reason means, if any.
        under_way: Whether it's that git is removing it, for another run:
            no one's work, which git means to delete (see
            ``_being_removed``).
    """

    reason: str
    advice: str
    detail: str = ""
    under_way: bool = False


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
        git_dir: Where it is, with the worktree's own refs.
        orphaned: Whether the ``.git`` its gitdir file names is missing, so
            that ``git worktree prune`` would delete it.
        named: Whether the worktree's ``.git`` file names it, or would by
            its name, as ``git worktree repair`` finds it.
        locked: Whether git keeps it locked, as a worktree on a drive that
            isn't always there would be, which ``git worktree remove``
            refuses until it's unlocked.
        head_damaged: Whether its HEAD file is one git won't open it with
            (see ``_head_damaged``).
        commondir_damaged: Whether its commondir file names no repository's
            git directory, so that git won't open it (see
            ``_commondir_damaged``).
        at_path: Whether it's the git directory of a worktree registered
            at the path, rather than one kept for a directory elsewhere of
            the same name, as on a drive that isn't plugged in.
    """

    name: str
    git_dir: Path
    orphaned: bool
    named: bool
    locked: bool
    head_damaged: bool = False
    commondir_damaged: bool = False
    at_path: bool = False


# A HEAD file git opens a git directory with, by its first 255 bytes: a
# symbolic ref into refs/, or an object's name.
_SOUND_HEAD = re.compile(rb"ref:[ \t\n\v\f\r]*refs/|[0-9a-fA-F]{40}")


def _head_damaged(git_dir: Path) -> bool:
    """Whether git won't open ``git_dir`` for its HEAD file, as git checks it.

    ``ref: refs/<name>``, an object's name, or a symbolic link into
    ``refs/`` will do. A HEAD file git reads holds where the worktree is, or
    names its branch, so it's never one to write over.
    """
    head = git_dir / "HEAD"
    try:
        if head.is_symlink():
            return not os.readlink(head).startswith("refs/")
        with head.open("rb") as file:
            start = file.read(255)
    except (OSError, ValueError):
        return True
    return _SOUND_HEAD.match(start) is None


def _commondir_damaged(git_dir: Path) -> bool:
    """Whether ``git_dir``'s commondir file names no repository's git directory, as git reads it.

    git looks for ``objects`` and ``refs`` in the directory it names,
    relative to ``git_dir`` unless it's absolute; without the file, in
    ``git_dir`` itself, which a worktree's git directory doesn't have.
    """
    try:
        named = (git_dir / "commondir").read_bytes().rstrip(b"\r\n")
    except FileNotFoundError:
        named = b"."
    except OSError:
        return True
    common = git_dir / os.fsdecode(named)
    return not named or not (_is_dir(common / "objects") and _is_dir(common / "refs"))


def _git_dirs(worktrees_dir: Path) -> list[Path]:
    """The git directories the repository keeps for its linked worktrees, in ``worktrees_dir``."""
    try:
        entries = list(worktrees_dir.iterdir())
    except OSError:
        return []
    return sorted(entry for entry in entries if _is_dir(entry))


def _named_in(git_file: Path) -> Path | None:
    """The git directory a worktree's ``.git`` file names, if it's a file that names one."""
    if _is_link(git_file) or not _is_file(git_file):
        return None
    try:
        text = git_file.read_text()
    except (OSError, UnicodeDecodeError):
        return None
    if not text.startswith("gitdir:"):
        return None
    return git_file.parent / text.removeprefix("gitdir:").strip()


def _named_by(git_file: Path, worktrees_dir: Path) -> str | None:
    """The name of the git directory in ``worktrees_dir`` that ``git_file`` names, if any.

    If the one it names is gone, as after the repository moved, one of the
    same name in ``worktrees_dir`` counts, as ``git worktree repair`` takes it.
    """
    named = _named_in(git_file)
    if named is None:
        return None
    if _same_file(named.parent, worktrees_dir):
        return named.name
    if not _exists(named) and named.name and _is_dir(worktrees_dir / named.name):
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
        orphaned = linked is None or not _exists(linked)
        at_path = (
            linked is not None
            and linked.name == ".git"
            and _same_file(linked.parent, worktree_path)
        )
        here = at_path or (
            linked is not None
            and linked.name == ".git"
            and orphaned
            and linked.parent.name == worktree_path.name
        )
        if here or git_dir.name == named:
            locked = _exists(git_dir / "locked")
            kept.append(
                _Kept(
                    git_dir.name,
                    git_dir,
                    orphaned,
                    git_dir.name == named,
                    locked,
                    _head_damaged(git_dir),
                    _commondir_damaged(git_dir),
                    at_path,
                )
            )
    return kept


def _transient(worktrees_dir: Path) -> list[str]:
    """The names of the git directories of worktrees whose HEADs won't last.

    Those a run may remove at its end, this one or another, run from this
    checkout of the repository or from any other, as a linked checkout,
    which shares this one's registry: every worktree whose directory is
    named after a whole SHA, as a run's ``.worktrees/<sha>`` is. git records
    the directory a link leads to, as when ``.worktrees`` leads to a bigger
    disk, so where it is doesn't count; one someone named so by hand counts
    too, which only refuses more. And those ``git worktree prune`` would
    delete: unlocked, with the ``.git`` their gitdir file names gone.
    """
    names: list[str] = []
    for git_dir in _git_dirs(worktrees_dir):
        linked = _linked_from(git_dir)
        if linked is None or not _exists(linked):
            if not _exists(git_dir / "locked"):
                names.append(git_dir.name)
        elif _full_sha(linked.parent.name):
            names.append(git_dir.name)
    return names


def _lock_held(git_dir: Path) -> bool:
    """Whether a run's removal holds ``git_dir`` locked: git is removing its worktree.

    Nothing else locks a worktree's git directory, and a removal that has
    ended, or that git refused, holds nothing. It's tried shared, as another
    run looking at the same moment tries it, so that neither stops the other.
    """
    try:
        fd = os.open(git_dir, os.O_RDONLY | os.O_DIRECTORY)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except OSError:
        return False
    finally:
        os.close(fd)
    return False


def _names_path(linked: Path | None, worktree_path: Path) -> bool:
    """Whether ``linked``, as a gitdir file names it, is ``worktree_path``'s ``.git``, or was.

    The directory may be gone, as git deletes a worktree's files before its
    git directory: then the names are compared, once resolved as git
    resolves them.
    """
    if linked is None or linked.name != ".git":
        return False
    if _same_file(linked.parent, worktree_path):
        return True
    try:
        return os.path.realpath(linked.parent) == os.path.realpath(worktree_path)
    except ValueError:
        # A NUL in the name, which no path can hold.
        return False


def _being_removed(worktrees_dir: Path, worktree_path: Path) -> Path | None:
    """The git directory of ``worktree_path`` a run's removal holds locked, if any.

    git is removing the worktree, for that run (see ``_lock_removal``). It's
    one whose gitdir file names that path's ``.git``, there or deleted
    already: git deletes the worktree's files, in no set order, before the
    git directory. Not one kept for a directory of the same name elsewhere,
    as in another checkout of the repository.
    """
    for git_dir in _git_dirs(worktrees_dir):
        if _names_path(_linked_from(git_dir), worktree_path) and _lock_held(git_dir):
            return git_dir
    return None


def _removal_problem(git_dir: Path) -> _Problem:
    """That git is removing the worktree, for another run, which holds ``git_dir`` locked."""
    return _Problem(
        "git is still removing it, for another run",
        "wait until git is done: unless git refuses, it's gone then, and a run at this commit "
        f"checks it out afresh. Until then its git directory, {git_dir}, is locked: "
        f"`lsof {shlex.quote(str(git_dir))}` names what holds it",
        under_way=True,
    )


def _holdings(repo: str, kept: Sequence[_Kept]) -> str:
    """How to list the commits what git keeps for a worktree holds, which go with it.

    Its HEAD's reflog, and its own refs, such as ``refs/worktree/``, which
    git run in the repository doesn't list. git won't open a git directory
    whose HEAD file it can't read, nor one whose commondir file doesn't name
    the repository's git directory, whichever way the repository keeps its
    refs: where either is damaged, the advice is to mend that one, and never
    a HEAD git reads. A reftable repository's worktrees' HEAD files only name
    a branch that can't exist, which mends a damaged one under either way:
    git reflog then fails, as on any branch with no commits, but rev-list
    reads the reflogs git sees. A repository that keeps its refs as files
    can be read as files too, whatever git can open.
    """
    listings = " and ".join(
        f"`git -C {repo} reflog {shlex.quote(f'worktrees/{k.name}/HEAD')}` and "
        f"`git --git-dir={shlex.quote(str(k.git_dir))} for-each-ref {' '.join(_OWN_REFS)}`"
        for k in kept
    )
    mends: list[str] = []
    for k in kept:
        git_dir = shlex.quote(str(k.git_dir))
        if k.commondir_damaged:
            mends.append(
                f" git won't open {git_dir} while its commondir file, which names the "
                "repository's git directory, is damaged or gone: "
                f"`echo ../.. > {shlex.quote(str(k.git_dir / 'commondir'))}` mends it."
            )
        if k.head_damaged:
            mends.append(
                f" git won't open {git_dir} while its HEAD file is damaged: `echo 'ref: "
                f"refs/heads/.invalid' > {shlex.quote(str(k.git_dir / 'HEAD'))}` mends it, "
                f"whichever way the repository keeps its refs, and then `git --git-dir={git_dir} "
                "rev-list --no-walk --reflog --single-worktree` lists the commits in every "
                "reflog it sees, its HEAD's among them."
            )
    return (
        f"{listings} list the commits its HEAD visited and those its own refs hold, which go "
        f"with it.{''.join(mends)} Where the repository keeps its refs as files, a git "
        "directory's own refs are also the files under its refs/, and its HEAD's reflog is its "
        "logs/HEAD"
    )


# What never to clear a worktree with.
_NO_PRUNE = (
    "Don't run `git worktree prune` to clear it: it deletes the git directory of every worktree "
    "git can't find, with its HEAD, reflog and refs"
)


def _locked(repo: str, path: str, kept: Sequence[_Kept] = (), listed: int = 1) -> str:
    """How to clear git's lock on the worktree at ``path``, which git worktree remove refuses.

    git worktree unlock on a path reaches only the first of the worktrees
    git lists there, so where it ``listed`` more than one, each lock is
    cleared where git keeps it: a file in that one's git directory. Only
    those registered at the path count: a lock on one kept for a directory
    elsewhere is someone's, as for a drive that isn't plugged in.
    """
    locked = [k for k in kept if k.locked and k.at_path]
    if listed > 1 and locked:
        which, them = (
            ("one of them", "it") if len(locked) == 1 else (f"{len(locked)} of them", "them")
        )
        files = " and ".join(f"`rm {shlex.quote(str(k.git_dir / 'locked'))}`" for k in locked)
        return (
            f"git keeps {which} locked, as for a worktree on a drive that isn't always there, and "
            "`git worktree unlock` on this path reaches only the first git lists, so if no one "
            f"needs {them}, {files} first"
        )
    return (
        "git keeps it locked, as for a worktree on a drive that isn't always there, so if no one "
        f"needs it, `git -C {repo} worktree unlock {path}` first"
    )


def _inspect(
    repo: str,
    path: str,
    kept: Sequence[_Kept],
    *,
    repair: bool,
    listed: int,
    locked: bool,
    nested: bool = False,
) -> str:
    """How to clear a worktree git can't use as it is, and keep what git keeps for it.

    git keeps a git directory for each worktree, with its HEAD, reflog and
    refs, and ``git worktree prune`` deletes the git directory of every
    worktree git can't find: one on a drive that isn't there, say, or one
    another view of the checkout, as from a container, has repaired. So the
    advice names each git directory the repository keeps for the path, and
    how to list the commits it holds (see ``_holdings``); then, once the directory is
    deleted, has git delete what it keeps for that path alone, ``git
    worktree remove``, once for each of the worktrees git ``listed`` there,
    unlocked first if it's ``locked``. If ``git worktree repair`` would
    reconnect the worktree to the only one, which nothing else uses, as
    after the repository or the worktree moved, that's the advice instead.
    A ``.git`` that's a directory, ``nested``, is a repository of its own,
    whose commits deleting it would take too.
    """
    if repair:
        return (
            f"reconnect it with `git -C {repo} worktree repair {path}`, and the next run checks it "
            f"again: git keeps its git directory as worktrees/{kept[0].name}, which nothing else "
            "uses. Don't delete it, or run `git worktree prune`, before that: pruning deletes the "
            "git directory of every worktree git can't find, this one's included, with its HEAD, "
            "reflog and refs"
        )
    own = (
        " Its .git is a directory, a repository of its own, whose branches and reflogs go with "
        "it: keep any commit you want from them first."
        if nested
        else ""
    )
    if not kept:
        return (
            "look at it by hand, since git can't use it as it is: this repository keeps no git "
            "directory for it, but its .git file, if it has one, may name another repository's, "
            "whose reflog lists the commits its HEAD visited. Keep any you want before you "
            "delete it, and don't run `git worktree prune` there to clear it: it deletes the git "
            "directory of every worktree git can't find, with its HEAD, reflog and refs"
        )
    which = "directory" if len(kept) == 1 else "directories"
    if not listed:
        clear = "Then delete it: git has no worktree registered at this path"
    elif listed == 1:
        clear = (
            f"Then delete it, and `git -C {repo} worktree remove {path}` deletes the git "
            "directory git keeps for this path, and nothing else"
        )
    else:
        clear = (
            f"Then delete it, and `git -C {repo} worktree remove {path}`, run once for each of the "
            f"{listed} worktrees git lists there, deletes the git directories git keeps for this "
            "path, and nothing else"
        )
    if listed and locked:
        clear += f": {_locked(repo, path, kept, listed)}"
    return (
        f"look at it by hand, since git can't use it as it is.{own} Before you delete it, keep "
        f"any commit you want from the git {which} this repository keeps for it: "
        f"{_holdings(repo, kept)}. `git branch <name> <commit>` keeps one. {clear}. {_NO_PRUNE}"
    )


def _remove(path: str, ignored: Sequence[str] = ()) -> str:
    """How to clear a worktree that isn't a clean checkout of the commit, once no one needs it.

    git worktree remove refuses only while the worktree has uncommitted
    changes or untracked files, so a commit made there that nothing else
    holds would go with it, as would its own refs, and the ignored files it
    holds, such as notes. Those outside the engines' directories are named
    (``ignored``), before the command that would delete them. On a branch
    with no commits yet, git reflog fails, but rev-list still reads the
    reflogs the worktree sees, whichever way the repository keeps its refs.
    """
    deleted = (
        " Removing it also deletes the ignored files it holds outside the engines' directories "
        f"({_first_few(ignored)}), so move out any you want to keep first."
        if ignored
        else ""
    )
    return (
        "keep any commit made there that you want on a branch: "
        f"`git -C {path} reflog` lists those its HEAD visited (on a branch with no commits yet, "
        f"`git -C {path} rev-list --no-walk --reflog --single-worktree` lists those in every "
        f"reflog it sees, its HEAD's among them), and `git -C {path} for-each-ref refs/worktree/` "
        f"those its own refs hold.{deleted} Then remove it with `git worktree remove {path}`, "
        "which git refuses only while it has uncommitted changes or untracked files, or move it "
        "with `git worktree move`"
    )


def _keep_held(path: str, first: str) -> str:
    """How to clear a worktree that holds commits nothing else does."""
    return (
        f"keep the ones you want on a branch: {first} is one, and its reflog "
        f"(`git -C {path} reflog`) and its own refs (`git -C {path} for-each-ref refs/worktree/`) "
        "hold any others. `git branch <name> <commit>` keeps one. The HEADs of worktrees whose "
        "directories are named after a whole commit SHA, as those runs make at "
        ".worktrees/<commit> are, don't count, since a run may remove them, nor do those of "
        "worktrees git would prune. Once it holds "
        "none that nothing else does, the next run reuses it; or, if no one needs them, remove "
        f"it with `git worktree remove {path}`, which loses them"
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
        if _exists(worktree_path / line)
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


async def _reuse_problem(repo_root: Path, worktree_path: Path, wanted: str) -> _Problem | None:
    """Why what's at ``worktree_path`` isn't a clean checkout of ``wanted``, or None if it is.

    A clean checkout is a worktree git has registered for this repository,
    and can open: its ``.git`` is a file, not a link, naming a git directory
    whose ``gitdir`` file links back to it. It's unlocked and detached at
    exactly that commit, with nothing under way there, no files git is told
    not to check, no uncommitted changes, and no untracked files. Ignored
    files count as build output only in the engines' directories, as its
    registry lists them, apart from those an operating system leaves. And
    it holds no commit that nothing lasting does: neither the commit itself,
    nor any in its HEAD's reflog or its own refs, is one that no branch, tag
    or other ref, nor another worktree's HEAD, holds. Its own HEAD and refs,
    such as those under ``refs/worktree/``, don't count, since removing it
    would lose them too. Nor do the HEADs of other worktrees whose
    directories are named after a whole SHA, as those runs make at
    ``.worktrees/<sha>`` are, which a run may remove, or of those ``git
    worktree prune`` would delete (see ``_transient``). A lock is read where
    git keeps it, which git before 2.31 doesn't list.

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

    First, and again once the rest is looked at, it looks for a removal git
    has under way there, for another run, which leaves no one's work: what
    git has deleted would read as changes, and what it hasn't yet, as a
    clean checkout it would delete under this run. That run holds the
    worktree's git directory locked until git has deleted the worktree,
    where it can (see ``_being_removed``).
    """
    listing = await _list_worktrees(repo_root)
    if listing is None:
        return _Problem("git couldn't list the repository's worktrees", _ASK_GIT)
    code, stdout, stderr = await _git(repo_root, "rev-parse", "--git-common-dir")
    if code != 0:
        return _git_failed("state", worktree_path, code, stderr)
    worktrees_dir = repo_root / stdout.strip() / "worktrees"
    locked = _being_removed(worktrees_dir, worktree_path)
    if locked is not None:
        return _removal_problem(locked)
    problem = await _checkout_problem(repo_root, worktree_path, wanted, listing, worktrees_dir)
    # git may have begun meanwhile: what it has deleted would read as
    # changes, and what it hasn't, as a clean checkout it's about to delete.
    locked = _being_removed(worktrees_dir, worktree_path)
    if locked is not None:
        return _removal_problem(locked)
    return problem


async def _checkout_problem(
    repo_root: Path,
    worktree_path: Path,
    wanted: str,
    listing: Sequence[_ListedWorktree],
    worktrees_dir: Path,
) -> _Problem | None:
    """The rest of ``_reuse_problem``, given the worktrees git lists, and where it keeps them."""
    quoted = shlex.quote(str(worktree_path))
    kept = _kept_for(worktrees_dir, worktree_path)
    at_path = [w for w in listing if _same_path(w.path, worktree_path)]
    listed = at_path[0] if at_path else None
    git_file = worktree_path / ".git"
    has_git_file = _is_file(git_file) and not _is_link(git_file)

    def inspect(reason: str) -> _Problem:
        # git worktree repair reconnects a worktree to the git directory its
        # .git file names, which the repository then lists at its path. That's
        # safe only if it's the one git keeps for the path, and nothing else
        # uses it.
        reconnects = [k for k in kept if k.named and k.orphaned]
        repair = has_git_file and len(kept) == 1 and len(reconnects) == 1
        locked = any(w.locked for w in at_path) or any(k.locked and k.at_path for k in kept)
        advice = _inspect(
            shlex.quote(str(repo_root)),
            quoted,
            kept,
            repair=repair,
            listed=len(at_path),
            locked=locked,
            nested=_is_dir(git_file) and not _is_link(git_file),
        )
        return _Problem(reason, advice)

    if listed is None:
        if has_git_file or kept:
            return inspect("git doesn't list it at this path")
        return _Problem("it isn't a worktree of this repository", _DELETE)
    if len(at_path) > 1:
        # As after a worktree was moved by hand onto one whose directory was
        # deleted, then repaired: the listing's first needn't be the one
        # its .git names, whose HEAD git reads there.
        return inspect("git lists more than one worktree at this path")
    if _is_link(git_file):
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
        engines: list[PurePosixPath] | None = _engine_directories(worktree_path, repo_root)
    except WorktreeError:
        # The log says why. Until it can be read, every ignored file counts.
        engines = None
    outside = await _ignored_outside(worktree_path, ignored, engines or [])
    if isinstance(outside, _Problem):
        return outside
    if listed.locked or _exists(git_dir / "locked"):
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
            # The worktree's is tracked: fixed, it would read as a change.
            "fix the repository's engines.json, which is read when the worktree's can't be, and "
            "the next run checks it again; or move out any you want to keep, then "
            f"{_remove(quoted)}",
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
    removed = sorted({git_dir.name, *_transient(worktrees_dir)})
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


def _refusal(sha: str, worktree_path: Path, problem: _Problem) -> WorktreeError:
    """Log why the run won't use ``worktree_path``, and how to clear it; return the error."""
    detail = f" ({problem.detail})" if problem.detail else ""
    logger.warning(
        "Not using %s: %s%s. To clear it, %s",
        worktree_path,
        problem.reason,
        detail,
        problem.advice,
    )
    if problem.under_way:
        return WorktreeError(
            f"git is still removing the worktree directory for commit {sha}, for another run: "
            "start this run again once it's done"
        )
    return WorktreeError(
        f"the worktree directory for commit {sha} already exists, but {problem.reason}. The "
        "runner reuses one only if it's a clean checkout of that commit, and leaves anything "
        "else as it is: its log says where it is and how to clear it"
    )


async def _not_added(repo_root: Path, sha: str, worktree_path: Path, stderr: str) -> WorktreeError:
    """Why ``git worktree add`` didn't check out ``sha`` at ``worktree_path``, which wasn't there.

    git refuses a path it still has registered, as when the directory was
    deleted by hand, and advises pruning it. That it's gone counts only if
    looking finds nothing there. A prune would delete the git
    directory of every worktree whose directory is gone, with any commit
    only its reflog holds, and ``git worktree remove`` that of this one
    alone, which it refuses while the worktree is locked. So the error line
    has none of git's words, and the log, the advice to keep those commits
    first. A worktree git did make, as when a post-checkout hook fails, the
    run removes as one it made. git, removing a worktree for another run,
    deletes its git directory once its files are gone: then, while that run
    holds it locked, the error says git is removing it (see
    ``_being_removed``).
    """
    logger.warning("git worktree add failed for %s: %s", worktree_path, stderr.strip())
    failed = WorktreeError(f"git couldn't check out commit {sha}: the runner's log has its reason")
    try:
        if _looked_at(worktree_path) is not None:
            return failed
    except OSError:
        # It may be there all the same, which git takes as its being gone.
        return failed
    code, stdout, _ = await _git(repo_root, "rev-parse", "--git-common-dir")
    if code != 0:
        return failed
    worktrees_dir = repo_root / stdout.strip() / "worktrees"
    locked = _being_removed(worktrees_dir, worktree_path)
    if locked is not None:
        return _refusal(sha, worktree_path, _removal_problem(locked))
    # With the directory gone, each git directory kept for it names a .git
    # that's gone too.
    kept = _kept_for(worktrees_dir, worktree_path)
    if not kept:
        return failed
    repo = shlex.quote(str(repo_root))
    path = shlex.quote(str(worktree_path))
    locked = f": {_locked(repo, path)}" if any(k.locked for k in kept) else ""
    logger.warning(
        "Not using %s: its directory is gone, but git still keeps a git directory for it. To "
        "clear it, keep any commit you want on a branch first: %s. `git branch <name> <commit>` "
        "keeps one. Then `git -C %s worktree remove %s` deletes what git keeps for it, and "
        "nothing else%s",
        worktree_path,
        _holdings(repo, kept),
        repo,
        path,
        locked,
    )
    return WorktreeError(
        f"the worktree directory for commit {sha} is gone, but git still has it registered: "
        "the runner's log says where it was and how to clear it"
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
            than a clean checkout of the commit is there, or if looking
            there fails other than by finding nothing, which is then left
            as it was; or if the checkout fails.
    """
    sha = await _resolve_commit(repo_root, commit)
    worktree_path = repo_root / WORKTREES_DIR / sha
    if worktrees.owns(worktree_path):
        return worktree_path
    try:
        there = _looked_at(worktree_path)
    except OSError as e:
        # It may be someone's worktree, which git worktree add would refuse,
        # and the run's cleanup would then remove as one it made.
        logger.warning("Can't look at %s, so it's left as it is: %s", worktree_path, e)
        raise WorktreeError(
            f"the worktree directory for commit {sha} can't be looked at: the runner's log says why"
        ) from e
    if there is not None and stat.S_ISLNK(there.st_mode):
        # It could lead to someone's registered worktree, which git would
        # then match, so it's refused before anything reads through it.
        raise _refusal(
            sha,
            worktree_path,
            _Problem("it's a symbolic link", "delete the link itself, not what it leads to"),
        )
    if there is not None:
        problem = await _reuse_problem(repo_root, worktree_path, sha)
        if problem is not None:
            raise _refusal(sha, worktree_path, problem)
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


def _own_git_dir(worktree_path: Path) -> Path | None:
    """The git directory the worktree's ``.git`` file names, if its gitdir file names it back."""
    git_file = worktree_path / ".git"
    try:
        git_dir = _named_in(git_file)
        linked = None if git_dir is None else _linked_from(git_dir)
        if git_dir is None or linked is None or not _same_file(linked, git_file):
            return None
    except ValueError:
        # A NUL in a name, which no path can hold.
        return None
    return git_dir


class _UnderWay(Exception):
    """Another run's removal holds the worktree's git directory locked: git is removing it."""


# How many times, and how far apart, a removal tries for the lock on a
# worktree's git directory while only runs looking at it hold it, shared, for
# a moment each, before it goes ahead without.
_LOCK_TRIES = 50
_LOCK_RETRY_S = 0.002


def _lock_removal(worktree_path: Path) -> int | None:
    """Lock the worktree's git directory for its removal; return the descriptor holding it.

    Handed to the process that runs git (see ``_run_to_its_end``), the lock
    is held for as long as git runs, whatever the run does, and refuses a run
    at the worktree's commit until git has deleted the worktree (see
    ``_being_removed``): git deletes the git directory last, once the
    worktree's files are gone. Without a git directory of its
    own, or where it can't be locked, as on a file system without locks,
    there's none, and the removal goes ahead without one. Runs looking at it
    hold it shared, for a moment: they're waited out, briefly.

    Raises:
        _UnderWay: If another run's removal holds it already.
    """
    git_dir = _own_git_dir(worktree_path)
    if git_dir is None:
        return None
    try:
        fd = os.open(git_dir, os.O_RDONLY | os.O_DIRECTORY)
    except OSError as e:
        logger.debug("No lock for the removal of %s: %s", worktree_path, e)
        return None
    for _ in range(_LOCK_TRIES):
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if _lock_held(git_dir):
                os.close(fd)
                raise _UnderWay from None
            time.sleep(_LOCK_RETRY_S)
        except OSError as e:
            os.close(fd)
            logger.debug("No lock for the removal of %s: %s", worktree_path, e)
            return None
        else:
            return fd
    os.close(fd)
    logger.debug("No lock for the removal of %s: runs looking at it held it", worktree_path)
    return None


async def cleanup_worktree(
    worktree_path: Path,
    *,
    repo_root: Path,
    force: bool = True,
    even_locked: bool = False,
    on_locked: Callable[[bool], object] | None = None,
) -> None:
    """Remove a git worktree (best-effort).

    If the worktree path does not exist, this is a no-op. A symbolic link
    is left, with a warning: git worktree remove would remove the worktree
    it leads to. If removal fails (non-zero exit code or unexpected
    exception), a warning is logged but the error is not propagated. A
    cancel stops the wait, but git, in a session of its own, goes on to
    finish the removal by itself (see ``_run_to_its_end``). Until git has
    deleted the worktree, its git directory is held locked, where it can
    be, which refuses a run at its commit: that run would take what git has
    deleted for changes, or reuse what it hasn't yet, for git to delete
    under it (see ``_lock_removal``). Where it can't be, the log says such
    a run should wait. One another run's removal holds is left to that
    run's git.

    Args:
        worktree_path: Path to the worktree directory.
        repo_root: Path to the git repository root.
        force: Whether to remove it with whatever is in it. Without
            ``--force``, git refuses while it has uncommitted changes or
            untracked files, and with it, while it's locked.
        even_locked: Whether to remove it locked too, as git leaves a
            worktree it was stopped in the middle of adding ("initializing").
            It takes ``--force`` twice.
        on_locked: Told, before git starts, whether its git directory is
            held locked for the removal.
    """
    if _is_link(worktree_path):
        # As when someone put a link in place of the run's worktree while it ran.
        logger.warning(
            "Leaving %s: it's a symbolic link, and removing it would remove what it leads to",
            worktree_path,
        )
        return
    if not _exists(worktree_path):
        logger.debug("Worktree path does not exist, skipping cleanup: %s", worktree_path)
        return
    try:
        held = _lock_removal(worktree_path)
    except _UnderWay:
        # A second git would only race the first through the same files.
        logger.info("Leaving %s to git, which is removing it for another run", worktree_path)
        return

    if held is not None:
        logger.info("Removing worktree at %s", worktree_path)
    else:
        # Said now, as nothing may get to say it when the wait stops.
        logger.info(
            "Removing worktree at %s, without a lock on its git directory: a run at that commit "
            "should wait until git is done",
            worktree_path,
        )
    argv = (
        *("git", "worktree", "remove"),
        *(("--force",) if force else ()),
        *(("--force",) if force and even_locked else ()),
        str(worktree_path),
    )
    if on_locked is not None:
        on_locked(held is not None)
    try:
        code, stderr = await _run_to_its_end(
            argv,
            cwd=repo_root,
            env=_environment(),
            holding=() if held is None else (held,),
        )
        if code != 0:
            logger.warning(
                "Failed to remove worktree at %s: %s",
                worktree_path,
                stderr.strip() or "git said nothing",
            )
    except Exception:
        logger.warning("Failed to remove worktree at %s", worktree_path, exc_info=True)
    finally:
        if held is not None:
            # git's side, once started, holds it on by itself.
            os.close(held)


@dataclass
class _Removals:
    """How far a run's removals have got.

    Attributes:
        done: The worktrees dealt with: removed, or left, with the log
            saying why.
        under_way: The worktree git is removing, if any.
        locked: Whether that removal holds the worktree's git directory
            locked, which refuses a run at its commit until git has deleted
            the worktree (see ``_lock_removal``).
    """

    done: list[Path] = field(default_factory=list[Path])
    under_way: Path | None = None
    locked: bool = False

    def note_locked(self, locked: bool) -> None:
        """Note whether the removal under way holds its worktree's git directory locked."""
        self.locked = locked


async def remove_worktrees(
    worktrees: RunWorktrees, *, repo_root: Path, stopping: bool = False, interruptible: bool = True
) -> None:
    """Remove the worktrees the run made, and those it reused that are still clean checkouts.

    One the run made goes with whatever is in it, such as its build output,
    unless someone locked it after git added it; one git didn't finish
    adding goes locked too, as git leaves it. One it reused is checked again
    first, since someone may have worked there while the run went on, maybe
    for hours: if it's no longer a clean checkout of its commit, it's left as
    it is, and the log says why, and if git is removing it for another run,
    it's left to that git. Otherwise it goes without ``--force``, so that
    git still refuses if a tracked file there changes, or an untracked one
    appears, in between. One that has gone is skipped. Best-effort: a
    failure is logged, and the rest are still removed.

    git, in a session of its own, doesn't see a signal, and ended part-way
    through a removal, would leave a worktree that every later run refuses.
    So a cancel, as ``run_sprt`` makes of a signal, lets the removals finish
    first, for up to ``_FINISH_REMOVING_S``, then goes on. A run that's
    ``stopping`` already, as when a signal stopped its games, gets that limit
    from the start: the cancel was spent, and no other may come. Another
    cancel, as ``run_sprt`` makes of a further Ctrl-C, or the limit, stops
    the wait: git finishes the removal under way by itself, and a run at
    that commit is refused until git has deleted the worktree, where the
    removal holds its git directory locked (see ``cleanup_worktree``);
    those not yet started are left, and the log names them.

    Args:
        worktrees: The run's worktrees.
        repo_root: Path to the git repository root.
        stopping: Whether the run is stopping on a signal.
        interruptible: Whether Ctrl-C reaches the run, which one started
            ignoring SIGINT, as a background job, doesn't: the log says what
            stops the wait.
    """
    progress = _Removals()
    removing = asyncio.ensure_future(_remove_each(worktrees, progress, repo_root=repo_root))
    finish = functools.partial(
        _finish_or_stop,
        removing,
        worktrees,
        progress,
        repo_root=repo_root,
        interruptible=interruptible,
    )
    if stopping and (worktrees.made or worktrees.reused):
        await finish()
        return
    try:
        await asyncio.shield(removing)
    except asyncio.CancelledError:
        if not removing.done():
            await finish()
        raise


async def _finish_or_stop(
    removing: asyncio.Future[None],
    worktrees: RunWorktrees,
    progress: _Removals,
    *,
    repo_root: Path,
    interruptible: bool,
) -> None:
    """Let the removals finish, within ``_FINISH_REMOVING_S``: a cancel, or the limit, stops it."""
    if interruptible:
        logger.warning(
            "Finishing the removal of this run's worktrees first: Ctrl-C again stops the wait, "
            "and git finishes the removal under way by itself"
        )
    else:
        logger.warning(
            "Finishing the removal of this run's worktrees first, for up to %g s: after that, "
            "git finishes the removal under way by itself",
            _FINISH_REMOVING_S,
        )
    try:
        await asyncio.wait_for(asyncio.shield(removing), _FINISH_REMOVING_S)
    except TimeoutError:
        limit = f"after {_FINISH_REMOVING_S:g} s"
        await _stop_waiting(removing, worktrees, progress, limit, repo_root=repo_root)
    except asyncio.CancelledError:
        when = "after another interrupt"
        await _stop_waiting(removing, worktrees, progress, when, repo_root=repo_root)
        raise


async def _stop_waiting(
    removing: asyncio.Future[None],
    worktrees: RunWorktrees,
    progress: _Removals,
    when: str,
    *,
    repo_root: Path,
) -> None:
    """Stop waiting for the removals, and say which worktrees are left.

    git, which a cancel leaves to finish a removal under way by itself, is
    named, with whether a run at that commit is refused meanwhile, as where
    the removal holds the worktree's git directory locked, or should wait;
    so is each worktree not yet removed that the run's own cleanup would
    have removed, with how to remove it. A made path that isn't there,
    as one git refused to check out because it still had it registered, was
    never the run's to remove, and the log has already said what to do with
    it; nor is a link, which the cleanup leaves. One it reused is left as it
    was, which the next run may reuse. All that is said before the removals
    are awaited, which may have ended some other way.
    """
    removing.cancel()
    left = [
        path
        for path in worktrees.made
        if path not in progress.done
        and path != progress.under_way
        and not _is_link(path)
        and _exists(path)
    ]
    added = [path for path in left if path in worktrees.added]
    unfinished = [path for path in left if path not in worktrees.added]
    unchecked = [p for p in worktrees.reused if p not in progress.done and p != progress.under_way]
    said = [f"Stopped waiting for this run's worktrees to be removed, {when}"]
    if progress.under_way is not None and progress.locked:
        said.append(
            f"git goes on removing {progress.under_way} by itself, and a run at that commit is "
            "refused until it's done"
        )
    elif progress.under_way is not None:
        # Until it's done, a run at that commit could take what's left for
        # someone's work, or reuse it and lose it to git.
        said.append(
            f"git goes on removing {progress.under_way} by itself: a run at that commit should "
            "wait until it's done"
        )
    repo = shlex.quote(str(repo_root))
    if added:
        said.append(
            f"Those this run made that are left: {_first_few([str(p) for p in added])}; "
            f"`git -C {repo} worktree remove --force <path>` removes one"
        )
    if unfinished:
        said.append(
            "Those git didn't finish adding that are left: "
            f"{_first_few([str(p) for p in unfinished])}; `git -C {repo} worktree remove --force "
            "--force <path>` removes one, which git may have left locked"
        )
    if unchecked:
        said.append(
            f"Those it reused are left as they were: {_first_few([str(p) for p in unchecked])}"
        )
    logger.warning(". ".join(said))
    # The removals end on the cancel, or have ended already, as on a
    # KeyboardInterrupt raised in them: either way, it's a stop.
    with contextlib.suppress(BaseException):
        await removing


async def _remove_each(worktrees: RunWorktrees, progress: _Removals, *, repo_root: Path) -> None:
    """Remove each of the run's worktrees, as ``remove_worktrees`` describes, noting how far."""
    for path in worktrees.made:
        progress.under_way = path
        await cleanup_worktree(
            path,
            repo_root=repo_root,
            even_locked=path not in worktrees.added,
            on_locked=progress.note_locked,
        )
        progress.under_way = None
        progress.done.append(path)
    for path in worktrees.reused:
        await _remove_reused(path, progress, repo_root=repo_root)
        progress.under_way = None
        progress.done.append(path)


async def _remove_reused(path: Path, progress: _Removals, *, repo_root: Path) -> None:
    """Remove a worktree the run reused, if it's still a clean checkout of its commit."""
    if not _there(path):
        logger.debug("Worktree %s has gone, skipping cleanup", path)
        return
    try:
        problem = await _reuse_problem(repo_root, path, path.name)
    except Exception:
        logger.warning("Leaving %s: couldn't check it again", path, exc_info=True)
        return
    if problem is not None and problem.under_way:
        logger.info(
            "Leaving %s, which this run reused, to git, which is removing it for another run", path
        )
        return
    if problem is not None:
        detail = f" ({problem.detail})" if problem.detail else ""
        logger.warning(
            "Leaving %s, which this run reused, as it is: %s%s now. To clear it, %s",
            path,
            problem.reason,
            detail,
            problem.advice,
        )
        return
    progress.under_way = path
    await cleanup_worktree(path, repo_root=repo_root, force=False, on_locked=progress.note_locked)
