"""Git worktree management for commit-based SPRT testing.

A run builds each ``ENGINE:COMMIT`` spec in a git worktree of its own. git
resolves the commit's name to a full SHA first, so no spec's text reaches
the filesystem. Each worktree is a new directory under ``.worktrees/``,
which no other run has, and the run removes exactly the ones it made when
it ends, stopping a build still going in one first. A spec without a commit
builds and runs in the current tree.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import signal
import tempfile
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path

from shared.engine_registry import EngineEntry, EngineRegistryError, load_registry

logger = logging.getLogger(__name__)

# Where a run makes its worktrees, under the repository's root.
WORKTREES_DIR = ".worktrees"

# How long, in seconds, a stopped build has between SIGTERM and SIGKILL.
# Ninja passes SIGTERM on to its jobs, and a compiler exits at once.
BUILD_STOP_GRACE = 3.0

# The variables `git rev-parse --local-env-vars` lists, which point git at a
# repository, or at parts of one. A git hook runs with some of them set, so a
# run started from one would act on the hook's repository instead. No git
# call or build here gets them. git also lists GIT_CONFIG_PARAMETERS and
# GIT_CONFIG_COUNT, which carry config set with `git -c` and through
# GIT_CONFIG_KEY_<n> and GIT_CONFIG_VALUE_<n>: git itself keeps those when it
# moves into another repository, and so does the runner. Older gits list
# GIT_INTERNAL_SUPER_PREFIX too.
REPOSITORY_VARIABLES = frozenset(
    {
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_COMMON_DIR",
        "GIT_CONFIG",
        "GIT_DIR",
        "GIT_GRAFT_FILE",
        "GIT_IMPLICIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_INTERNAL_SUPER_PREFIX",
        "GIT_NO_REPLACE_OBJECTS",
        "GIT_OBJECT_DIRECTORY",
        "GIT_PREFIX",
        "GIT_REPLACE_REF_BASE",
        "GIT_SHALLOW_FILE",
        "GIT_WORK_TREE",
    }
)

# git's warning, in the C locale, that a name could mean more than one thing.
_AMBIGUOUS = re.compile(r"warning: refname '.*' is ambiguous\.")

# A full object name, SHA-1 or SHA-256, as git prints it.
_FULL_SHA = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")


class WorktreeError(Exception):
    """Raised when worktree or engine resolution fails.

    The backend shows the message in the web UI, so it holds no paths, shell
    commands or git's own words. Those go to the log.
    """


@dataclass(frozen=True)
class EngineSpec:
    """Parsed engine specification.

    Attributes:
        engine_id: Engine identifier from engines.json.
        commit: The commit's name as given, its full SHA once
            :func:`resolve_spec` has resolved it, or None for the current
            working tree.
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


def _environment() -> dict[str, str]:
    """The runner's environment without ``REPOSITORY_VARIABLES``, for git and builds."""
    return {name: value for name, value in os.environ.items() if name not in REPOSITORY_VARIABLES}


async def _git(repo_root: Path, *args: str, untranslated: bool = False) -> tuple[int, str, str]:
    """Run git in ``repo_root`` and return its exit code, stdout and stderr.

    ``untranslated``, git speaks in the C locale, for words of its that are read.
    """
    env = _environment()
    if untranslated:
        env["LC_ALL"] = "C"
        env.pop("LANGUAGE", None)
    process = await asyncio.create_subprocess_exec(
        "git",
        *args,
        cwd=str(repo_root),
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await process.communicate()
    code = process.returncode
    assert code is not None  # set once communicate() returns
    return code, stdout.decode(errors="replace"), stderr.decode(errors="replace")


def _lookup_failed(name: str, what: str, code: int, stderr: str) -> WorktreeError:
    """Log why git couldn't look ``name`` up, and the refusal to show instead."""
    logger.warning("git %s for '%s' exited %d: %s", what, name, code, stderr.strip())
    return WorktreeError(f"git couldn't look up '{name}': the runner's log has the reason")


async def _rev_parse(repo_root: Path, name: str, query: str) -> str:
    """The full SHA git gives ``query``, which looks ``name`` up.

    Raises:
        WorktreeError: If git exits 1, for a name that names no commit, or
            fails some other way.
    """
    code, stdout, stderr = await _git(
        repo_root, "rev-parse", "--verify", "--quiet", "--end-of-options", query
    )
    if code == 0:
        return stdout.strip()
    if code == 1:
        logger.warning("git rev-parse found no commit for '%s': %s", name, stderr.strip())
        raise WorktreeError(f"'{name}' doesn't name a commit in this repository")
    raise _lookup_failed(name, "rev-parse", code, stderr)


async def resolve_commit(name: str, *, repo_root: Path) -> str:
    """The full SHA of the commit ``name`` names in the repository at ``repo_root``.

    ``^{commit}`` peels a tag to its commit, and has git match an
    abbreviated SHA against commits alone. git reads all of a name after
    ``:/`` as a pattern to search commit messages for, a suffix included,
    so such a name is looked up as it is, and its result checked to be a
    commit. ``--end-of-options`` keeps a name that starts with ``-`` from
    being read as an option.

    A name git calls ambiguous, such as a tag and a branch both called
    ``v1``, is refused: git would take one of them, and the run's result
    could be credited to a commit no one meant.

    Args:
        name: A commit's name, as given in an ``ENGINE:COMMIT`` spec.
        repo_root: Path to the git repository root.

    Returns:
        The commit's full SHA.

    Raises:
        WorktreeError: If ``name`` names no commit, git calls it ambiguous,
            or git can't look it up. git's own words go to the log only.
    """
    query = name if name.startswith(":/") else f"{name}^{{commit}}"
    sha = await _rev_parse(repo_root, name, query)
    if name.startswith(":/"):
        sha = await _rev_parse(repo_root, name, f"{sha}^{{commit}}")
    # --quiet keeps git from warning that a name is ambiguous, so it's asked
    # again without: in the C locale, as its words are read, and with the
    # warning on whatever the user's config says.
    code, _, stderr = await _git(
        repo_root,
        *("-c", "core.warnAmbiguousRefs=true"),
        *("rev-parse", "--verify", "--end-of-options", query),
        untranslated=True,
    )
    if code != 0:
        raise _lookup_failed(name, "rev-parse without --quiet", code, stderr)
    # A ref's name may hold a line separator other than a newline.
    if any(_AMBIGUOUS.fullmatch(line) for line in stderr.split("\n")):
        logger.warning("git calls '%s' ambiguous: %s", name, stderr.strip())
        raise WorktreeError(
            f"'{name}' is ambiguous in this repository: name the branch or tag in full, "
            "as refs/heads/<branch> or refs/tags/<tag>, or give the commit's SHA"
        )
    logger.info("Resolved '%s' to commit %s", name, sha)
    return sha


async def resolve_spec(spec: EngineSpec, *, repo_root: Path) -> EngineSpec:
    """``spec``, with its commit, if it has one, resolved to a full SHA.

    Args:
        spec: Parsed engine specification.
        repo_root: Path to the git repository root.

    Returns:
        The spec, its commit a full SHA.

    Raises:
        WorktreeError: If the commit doesn't resolve (see :func:`resolve_commit`).
    """
    if spec.commit is None:
        return spec
    sha = await resolve_commit(spec.commit, repo_root=repo_root)
    return EngineSpec(engine_id=spec.engine_id, commit=sha)


class RunWorktrees:
    """The worktrees one run checks commits out in, which it alone removes, unless it keeps them.

    Each is a new directory under ``.worktrees/``, made by
    :func:`tempfile.mkdtemp` and named after its commit, so neither another
    run nor anything already there has it. Two runs at one commit get one
    each. Within a run, specs at one commit share one.
    """

    def __init__(self, repo_root: Path, *, keep: bool = False) -> None:
        """Start with none, in the git repository at ``repo_root``.

        ``keep`` says the run leaves its worktrees when it ends, as
        ``--keep-worktrees`` asks, rather than removing them.
        """
        self._repo_root = repo_root.absolute()
        self.keep = keep
        self._paths: dict[str, Path] = {}

    async def checkout(self, sha: str) -> Path:
        """The run's worktree at commit ``sha``, made on the first request.

        Args:
            sha: A full SHA, as :func:`resolve_commit` gives.

        Returns:
            The worktree's path.

        Raises:
            ValueError: If ``sha`` isn't a full SHA: no spec's text becomes
                a path.
            WorktreeError: If git can't check the commit out. Its directory
                is removed.
        """
        if not _FULL_SHA.fullmatch(sha):
            raise ValueError(f"Not a full SHA: {sha!r}")
        if sha in self._paths:
            return self._paths[sha]
        parent = self._repo_root / WORKTREES_DIR
        parent.mkdir(exist_ok=True)
        path = Path(tempfile.mkdtemp(dir=parent, prefix=f"{sha[:12]}-"))
        # The run's own from here, so it's removed whatever git does next.
        self._paths[sha] = path
        logger.info(
            "Checking out commit %s in %s. If the run leaves it behind, "
            "`git worktree remove --force --force %s` removes it",
            sha,
            path,
            path,
        )
        code, _, stderr = await _git(self._repo_root, "worktree", "add", "--detach", str(path), sha)
        if code != 0:
            logger.error("git worktree add of %s exited %d: %s", sha, code, stderr.strip())
            await self._remove(path)
            del self._paths[sha]
            raise WorktreeError(f"Couldn't check out commit {sha}: the runner's log has the reason")
        return path

    async def remove(self) -> None:
        """Remove every worktree the run made, and nothing else."""
        for path in self._paths.values():
            await self._remove(path)
        self._paths.clear()

    async def _remove(self, path: Path) -> None:
        """Remove ``path``, one of the run's own, however far git got in making it.

        ``rmdir`` removes the directory if git never wrote to it, and git
        then drops any record it has of it. A second ``--force`` overrides
        the lock git leaves on a worktree whose ``add`` was cut short, which
        is safe because no one else has the path. What git can't remove is
        logged, with the command that removes it, and never raised: the run's
        cleanup mustn't replace its outcome, or stop before the rest.
        """
        with contextlib.suppress(OSError):
            path.rmdir()
        try:
            code, _, stderr = await _git(
                self._repo_root, "worktree", "remove", "--force", "--force", str(path)
            )
        except OSError as e:
            code, stderr = -1, f"git couldn't be run: {e}"
        try:
            left = code != 0 and path.exists()
        except OSError:  # it can't be looked at, so it may be there still
            left = True
        if left:
            logger.warning(
                "Couldn't remove worktree %s (git exited %d: %s). No later run uses it, "
                "and once git can, `git worktree remove --force --force %s` removes it",
                path,
                code,
                stderr.strip(),
                path,
            )


@contextlib.asynccontextmanager
async def _held_group() -> AsyncIterator[asyncio.subprocess.Process]:
    """A process that leads a new process group, and holds it, while the block runs.

    A process group lasts while anything is in it, an exited process until
    it's reaped, and its ID isn't reused until it's gone. So until this
    process has exited, the run can signal the group and reach nothing else,
    however long ago the rest of the group exited. It ignores SIGTERM, dies
    at SIGKILL, and otherwise lasts until its input ends: once the block
    ends, or once the runner exits.

    Raises:
        OSError: If it can't be started, or exits before it ignores SIGTERM.
    """
    holder = await asyncio.create_subprocess_exec(
        "sh",
        "-c",
        # Ignore SIGTERM, which stays ignored through exec, and say so.
        'trap "" TERM && echo && exec cat >/dev/null',
        env=_environment(),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        process_group=0,
    )
    assert holder.stdin is not None and holder.stdout is not None  # piped above
    try:
        if not await holder.stdout.readline():
            raise OSError("The process that holds a build's process group exited as it started")
        yield holder
    finally:
        holder.stdin.close()
        await holder.wait()


def _signal_group(holder: asyncio.subprocess.Process, sig: signal.Signals) -> None:
    """Send ``sig`` to the process group ``holder`` holds, unless it has exited.

    Once it has, the group may be gone, and its ID another's.
    """
    if holder.returncode is not None:
        return
    # An empty group raises ProcessLookupError. On macOS, a group whose only
    # process is an unreaped zombie raises PermissionError. Either is possible
    # if something else has killed the holder and asyncio hasn't seen it yet.
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(holder.pid, sig)


async def _stop_build(
    process: asyncio.subprocess.Process,
    output: asyncio.Future[tuple[bytes, bytes]],
    holder: asyncio.subprocess.Process,
) -> None:
    """Stop a build the run no longer waits for, and wait for it to end.

    SIGTERM goes to the build's process group first, which lets the build
    stop what it started in groups of its own: Ninja passes it on to its
    jobs. SIGCONT follows, so that a process stopped, as at a terminal
    prompt, takes the SIGTERM. The build has ``BUILD_STOP_GRACE`` seconds to
    end, or until the run is stopped again. Then SIGKILL takes whatever's
    left in the group, whether it holds the build's output or not, and the
    run waits for the output to end. A process outside the group that holds
    the output holds the run up until it exits, as it would have held up the
    build's end, or until the run is stopped once more.

    Args:
        process: The build.
        output: The build's ``communicate()``, which a stop mustn't cancel.
            asyncio stops reading a stream it holds too much of unread, so
            the output would never end. It ends once whatever holds it has
            exited, while asyncio sees the build exit once its shell has.
        holder: What holds the build's process group.
    """
    # If the output has ended, or reading it failed, the shell's exit is all
    # there is to wait for.
    ended = output if not output.done() else asyncio.ensure_future(process.wait())
    _signal_group(holder, signal.SIGTERM)
    _signal_group(holder, signal.SIGCONT)
    try:
        await asyncio.wait([ended], timeout=BUILD_STOP_GRACE)
        if not ended.done():
            logger.warning(
                "The engine build hadn't ended within %g s of the stop", BUILD_STOP_GRACE
            )
    finally:
        _signal_group(holder, signal.SIGKILL)
        await asyncio.wait([ended])


async def _build_engine(
    spec: EngineSpec, engine_dir: Path, build_cmd: str, *, kill_on_stop: bool
) -> None:
    """Run the build command for an engine.

    With ``kill_on_stop``, for a build in a worktree the run removes when it
    ends, the build runs in a process group that a process of the run's
    holds (see :func:`_held_group`). If the run stops waiting for it, the
    run stops it, and goes on only once it has ended (see
    :func:`_stop_build`): a build left running could write into the worktree
    after the run has removed it.

    Any other build, in the working tree or in a worktree the run keeps,
    stays in the runner's group, as before. A stop doesn't signal it, and
    once the runner has exited, it dies at its next line of output.
    SIGKILLed mid-write, it could leave a file that the next build there
    takes as built.

    Args:
        spec: The engine's specification.
        engine_dir: Directory where the engine is located.
        build_cmd: Shell command to build the engine.
        kill_on_stop: Whether the build is in a worktree the run removes.

    Raises:
        WorktreeError: If the build fails. Its output goes to the log only.
        OSError: If the build, or what holds its process group, can't be
            started.
    """
    logger.info("Building engine in %s: %s", engine_dir, build_cmd)
    async with _held_group() if kill_on_stop else contextlib.nullcontext() as holder:
        try:
            process = await asyncio.create_subprocess_exec(
                "sh",
                "-c",
                build_cmd,
                cwd=str(engine_dir),
                env=_environment(),
                # Out of the terminal's foreground group, a build that read the
                # terminal would stop there, and hold the run up until it's stopped.
                stdin=None if holder is None else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                process_group=None if holder is None else holder.pid,
            )
        except BaseException:
            # asyncio kills the shell of a build stopped as it starts, but
            # nothing the shell has started.
            if holder is not None:
                _signal_group(holder, signal.SIGKILL)
            raise
        output = asyncio.ensure_future(process.communicate())
        if holder is None:
            stdout, stderr = await output
        else:
            try:
                stdout, stderr = await asyncio.shield(output)
            except BaseException:
                await _stop_build(process, output, holder)
                raise

    if process.returncode != 0:
        logger.error(
            "Engine build failed in %s (exit %s): %s\nstdout: %s\nstderr: %s",
            engine_dir,
            process.returncode,
            build_cmd,
            stdout.decode(errors="replace").strip(),
            stderr.decode(errors="replace").strip(),
        )
        where = "in the working tree" if spec.commit is None else f"at commit {spec.commit}"
        raise WorktreeError(
            f"Engine '{spec.engine_id}' {where} failed to build (exit {process.returncode}): "
            "the runner's log has its output"
        )

    logger.info("Build succeeded in %s", engine_dir)


def _load_entries(spec: EngineSpec, effective_root: Path, repo_root: Path) -> list[EngineEntry]:
    """The registry ``spec`` is built from: at its commit, or else the repo root's.

    Raises:
        WorktreeError: If neither can be read. Why goes to the log only.
    """
    try:
        return load_registry(effective_root / "engines.json")
    except EngineRegistryError as e:
        if spec.commit is None:
            logger.error("Cannot read the engine registry: %s", e)
            raise WorktreeError("Can't read engines.json: the runner's log has the reason") from e
        logger.info("Cannot read the engine registry (%s), falling back to %s", e, repo_root)
    try:
        return load_registry(repo_root / "engines.json")
    except EngineRegistryError as e:
        logger.error("Cannot read the engine registry (fallback): %s", e)
        raise WorktreeError(
            f"Can't read engines.json at commit {spec.commit} or in the working tree: "
            "the runner's log has the reason"
        ) from e


async def resolve_engine_path(
    spec: EngineSpec,
    *,
    repo_root: Path,
    worktrees: RunWorktrees,
) -> tuple[str, Path]:
    """Resolve an engine specification to a run command and directory.

    For specs without a commit, reads ``engines.json`` from the current
    repo root. For specs with a commit, checks the commit out in one of the
    run's worktrees and reads the registry there. If ``engines.json`` can't
    be read in the worktree, falls back to reading from the repo root.

    If the engine has a build command, it is executed before returning.

    Args:
        spec: Parsed engine specification, its commit, if any, a full SHA
            from :func:`resolve_spec`.
        repo_root: Path to the git repository root.
        worktrees: The run's worktrees.

    Returns:
        Tuple of (run_command, engine_directory).

    Raises:
        WorktreeError: If the engine cannot be found or built.
    """
    if spec.commit is not None:
        effective_root = await worktrees.checkout(spec.commit)
    else:
        effective_root = repo_root

    entries = _load_entries(spec, effective_root, repo_root)
    entry = next((e for e in entries if e.id == spec.engine_id), None)
    if entry is None:
        available = [e.id for e in entries]
        raise WorktreeError(
            f"Engine '{spec.engine_id}' not found in registry. Available engines: {available}"
        )

    engine_dir = effective_root / entry.dir

    # Build if needed
    if entry.build is not None:
        await _build_engine(
            spec,
            engine_dir,
            entry.build,
            kill_on_stop=spec.commit is not None and not worktrees.keep,
        )

    return entry.run, engine_dir
