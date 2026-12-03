"""Tests for git worktree management."""

from __future__ import annotations

import asyncio
import errno
import fcntl
import json
import logging
import os
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import NoReturn, cast
from unittest.mock import AsyncMock, patch

import pytest
import sprt_runner.worktree as _worktree_mod
from sprt_runner.worktree import (
    EngineSpec,
    RunWorktrees,
    WorktreeError,
    cleanup_worktree,
    parse_engine_spec,
    remove_worktrees,
    resolve_commits,
    resolve_engine_path,
)

# Access _create_worktree via the module to avoid pyright reportPrivateUsage
_create_worktree = _worktree_mod._create_worktree  # pyright: ignore[reportPrivateUsage]
_git_in = _worktree_mod._git_in  # pyright: ignore[reportPrivateUsage]
_build_engine = _worktree_mod._build_engine  # pyright: ignore[reportPrivateUsage]
_run_to_its_end = _worktree_mod._run_to_its_end  # pyright: ignore[reportPrivateUsage]
_load_entries = _worktree_mod._load_entries  # pyright: ignore[reportPrivateUsage]


def _owned(worktrees: RunWorktrees) -> list[Path]:
    """The worktrees a run made or reused, which it removes at its end."""
    return [*worktrees.made, *worktrees.reused]


class TestParseEngineSpec:
    """Tests for parsing ENGINE[:COMMIT] specifications."""

    def test_engine_only(self) -> None:
        spec = parse_engine_spec("random-engine")
        assert spec.engine_id == "random-engine"
        assert spec.commit is None

    def test_engine_with_commit(self) -> None:
        spec = parse_engine_spec("random-engine:abc123")
        assert spec.engine_id == "random-engine"
        assert spec.commit == "abc123"

    def test_engine_with_long_sha(self) -> None:
        sha = "abc123def456789012345678901234567890abcd"
        spec = parse_engine_spec(f"my-engine:{sha}")
        assert spec.engine_id == "my-engine"
        assert spec.commit == sha

    def test_empty_engine_raises(self) -> None:
        with pytest.raises(ValueError, match="Engine ID must not be empty"):
            parse_engine_spec("")

    def test_empty_commit_uses_none(self) -> None:
        spec = parse_engine_spec("engine:")
        assert spec.engine_id == "engine"
        assert spec.commit is None


class TestEngineSpec:
    """Tests for EngineSpec dataclass."""

    def test_frozen(self) -> None:
        spec = EngineSpec(engine_id="test", commit=None)
        with pytest.raises(AttributeError):
            spec.engine_id = "other"  # type: ignore[misc]

    def test_equality(self) -> None:
        s1 = EngineSpec(engine_id="eng", commit="abc")
        s2 = EngineSpec(engine_id="eng", commit="abc")
        assert s1 == s2


SHA = "a" * 40
OTHER_SHA = "b" * 40
NULL_SHA = "0" * 40


class _GitResult:
    """A finished git process, as ``asyncio.create_subprocess_exec`` returns one."""

    def __init__(self, code: int, out: str = "", err: str = "") -> None:
        self.returncode = code
        self._out = out.encode()
        self._err = err.encode()

    async def communicate(self) -> tuple[bytes, bytes]:
        return self._out, self._err


def _listing(*worktrees: list[str]) -> str:
    """``git worktree list --porcelain -z`` output, one list of fields per worktree."""
    return "".join("".join(f"{field}\0" for field in fields) + "\0" for fields in worktrees)


GIT_FAILURE = "fatal: at /abs/repo, run `git fsck`"

# The name git gave the worktree's git directory: not always its own name,
# as when another worktree had that name first.
WORKTREE_ID = f"{SHA}1"
EXCLUDE = f"--exclude=worktrees/{WORKTREE_ID}/HEAD"

# The refs a worktree has of its own, which go with it.
OWN_REFS = ("refs/worktree/", "refs/bisect/", "refs/rewritten/")


class _FakeGit:
    """Stands in for git in ``_create_worktree``'s tests: answers each command, and records it.

    By default the commit resolves to ``SHA``, no ref has the name it's
    given, the worktree's git directory is
    ``<repo>/.git/worktrees/<WORKTREE_ID>``, nothing is under way, every
    file is tracked as usual, HEAD's reflog holds only ``SHA``, and the
    worktree has no refs of its own.
    ``--git-path`` names resolve under ``<repo>/gitdir``, so a test makes an
    operation look under way by creating that file there. ``status`` is
    what ``git status --porcelain -z`` prints: a NUL after each entry.
    ``-c`` options are recorded with the command, and given
    ``core.warnAmbiguousRefs=false``, a name more than one ref has is
    named as git would take it, not left out. A commit asked for without
    ``--quiet`` gets git's warning that its name is ambiguous, if it's
    ``ambiguous``. A name in ``peeled`` peels to the commit it gives,
    rather than to the commit everything else resolves to. The refs in
    ``reflogs`` have one. Not ``warns_unless_told``, git behaves as if the
    user's config turned its warning of an ambiguous name off, unless
    ``-c core.warnAmbiguousRefs=true`` turns it on. ``on_status`` runs as
    ``git status`` does, as when another run's git begins removing the
    worktree while it's checked.

    Attributes:
        calls: Each command's arguments after ``git``, in order.
        cwds: The directory each ran in.
        envs: The environment each ran with, or None for the runner's own.
        options: The other options each was started with.
        owned_at_add: The worktrees the run had made when ``git worktree add`` ran.
    """

    def __init__(
        self,
        repo: Path,
        *,
        resolves: str | None = SHA,
        listed: str = "",
        git_dir: str | None = None,
        common_dir: str = ".git",
        status: str = "",
        files: str = "H engines/x/engine.py\n",
        reflog: str = f"{SHA}\n",
        own_refs: str = "",
        refs_present: tuple[str, ...] = (),
        tags_named: tuple[str, ...] = (),
        branches_named: tuple[str, ...] = (),
        ref_code: int = 1,
        unreachable: str = "",
        state_out: str | None = None,
        failing: str | None = None,
        add_code: int = 0,
        resolve_code: int = 1,
        resolve_err: str = "",
        resolve_quiet_err: str | None = None,
        ambiguous: bool = False,
        refs_listed: str = "",
        objects: dict[str, str] | None = None,
        ignored_in: dict[str, str] | None = None,
        list_z_code: int = 0,
        add_leaves: bool = False,
        owned: RunWorktrees | None = None,
        on_add: Callable[[Path], None] | None = None,
        git_dirs: dict[str, str] | None = None,
        peeled: dict[str, str] | None = None,
        reflogs: tuple[str, ...] = (),
        warns_unless_told: bool = True,
        on_status: Callable[[], None] | None = None,
    ) -> None:
        self.calls: list[tuple[str, ...]] = []
        self.cwds: list[object] = []
        self.envs: list[dict[str, str] | None] = []
        self.options: list[dict[str, object]] = []
        self.owned_at_add: list[Path] | None = None
        self._repo = repo
        self._resolves = resolves
        self._listed = listed
        self._git_dir = (
            str(repo / ".git" / "worktrees" / WORKTREE_ID) if git_dir is None else git_dir
        )
        self._common_dir = common_dir
        self._status = status
        self._files = files
        self._reflog = reflog
        self._own_refs = own_refs
        self._refs_present = refs_present
        self._tags_named = tags_named
        self._branches_named = branches_named
        self._ref_code = ref_code
        self._unreachable = unreachable
        self._state_out = state_out
        self._failing = failing
        self._add_code = add_code
        self._resolve_code = resolve_code
        self._resolve_err = resolve_err
        self._resolve_quiet_err = resolve_quiet_err
        self._ambiguous = ambiguous
        self._refs_listed = refs_listed
        self._objects = objects or {}
        self._ignored_in = ignored_in or {}
        self._list_z_code = list_z_code
        self._add_leaves = add_leaves
        self._owned = owned
        self._on_add = on_add
        self._git_dirs = git_dirs or {}
        self._peeled = peeled or {}
        self._reflogs = reflogs
        self._warns_unless_told = warns_unless_told
        self._on_status = on_status

    def _answer(self, what: str, out: str) -> _GitResult:
        if self._failing == what:
            return _GitResult(128, "", GIT_FAILURE)
        return _GitResult(0, out)

    async def __call__(self, *argv: str, **kwargs: object) -> _GitResult:
        assert argv[0] == "git"
        args = argv[1:]
        self.calls.append(args)
        self.cwds.append(kwargs.get("cwd"))
        self.envs.append(cast("dict[str, str] | None", kwargs.get("env")))
        self.options.append({k: v for k, v in kwargs.items() if k not in ("cwd", "env")})
        config: list[str] = []
        while args[:1] == ("-c",):
            config.append(args[1])
            args = args[2:]
        if args[0] == "rev-parse" and args[1].startswith("--disambiguate="):
            if self._failing == "disambiguate":
                return _GitResult(128, "", GIT_FAILURE)
            prefix = args[1].removeprefix("--disambiguate=")
            return _GitResult(0, "".join(f"{o}\n" for o in self._objects if o.startswith(prefix)))
        if args[:2] == ("cat-file", "-t"):
            if self._failing == "cat-file":
                return _GitResult(128, "", GIT_FAILURE)
            return _GitResult(0, f"{self._objects[args[2]]}\n")
        if args[:2] == ("reflog", "exists"):
            return _GitResult(0 if args[2] in self._reflogs else 1)
        if args[0] == "for-each-ref" and "--format=%(refname)" in args:
            return self._answer("ref-list", self._refs_listed)
        if args[:2] == ("--literal-pathspecs", "ls-files"):
            return self._answer("ignored-in", self._ignored_in.get(args[-1], ""))
        if args == ("rev-parse", "--absolute-git-dir"):
            if kwargs.get("cwd") in self._git_dirs:
                return _GitResult(0, f"{self._git_dirs[cast(str, kwargs['cwd'])]}\n")
            return self._answer("git-dir", f"{self._git_dir}\n")
        if args == ("rev-parse", "--git-common-dir"):
            return self._answer("common-dir", f"{self._common_dir}\n")
        if args[0] == "rev-parse" and "--git-path" in args:
            names = [args[i + 1] for i, arg in enumerate(args) if arg == "--git-path"]
            default = "".join(f"{self._repo / 'gitdir' / name}\n" for name in names)
            return self._answer("state", default if self._state_out is None else self._state_out)
        if args[0] == "rev-parse" and (args[-1].endswith("^{commit}") or args[-1][:2] == ":/"):
            if args[-1].removesuffix("^{commit}") in self._peeled:
                return _GitResult(0, f"{self._peeled[args[-1].removesuffix('^{commit}')]}\n")
            if self._resolves is not None:
                if self._ambiguous and "--quiet" not in args:
                    name = args[-1].removesuffix("^{commit}")
                    warning = f"warning: refname '{name}' is ambiguous.\n"
                    return _GitResult(0, f"{self._resolves}\n", warning)
                return _GitResult(0, f"{self._resolves}\n")
            if "--quiet" not in args:
                return _GitResult(self._resolve_code, "", self._resolve_err)
            # --quiet keeps git from saying why it exits 1; at other times it
            # says why all the same, unless told otherwise.
            if self._resolve_quiet_err is not None:
                return _GitResult(self._resolve_code, "", self._resolve_quiet_err)
            quiet = self._resolve_code == 1
            return _GitResult(self._resolve_code, "", "" if quiet else self._resolve_err)
        if args[0] == "rev-parse":
            # Looked up as git looks up a short name: a ref at the top first,
            # then a tag, then a branch.
            name = args[-1]
            found = [
                full
                for full, there in (
                    (name, name in self._refs_present),
                    (f"refs/tags/{name}", name in self._tags_named),
                    (f"refs/heads/{name}", name in self._branches_named),
                )
                if there
            ]
            warns = (
                "core.warnAmbiguousRefs=true" in config
                if not self._warns_unless_told
                else "core.warnAmbiguousRefs=false" not in config
            )
            if len(found) > 1 and warns:
                return _GitResult(0, "", f"error: refname '{name}' is ambiguous")
            if found:
                return _GitResult(0, f"{found[0]}\n")
            failed = self._ref_code not in (0, 1)
            return _GitResult(self._ref_code, "", GIT_FAILURE if failed else "")
        if args[0] == "rev-list" and "--walk-reflogs" in args:
            return self._answer("reflog", self._reflog)
        if args[0] == "rev-list":
            return self._answer("rev-list", self._unreachable)
        if args[:2] == ("worktree", "list"):
            if "-z" in args and self._list_z_code:
                return _GitResult(self._list_z_code, "", "error: unknown switch `z'")
            listed = self._listed if "-z" in args else self._listed.replace("\0", "\n")
            return self._answer("list", listed)
        if "status" in args:
            if self._on_status is not None:
                self._on_status()
            return self._answer("status", self._status)
        if args[0] == "ls-files":
            return self._answer("files", self._files)
        if args[0] == "for-each-ref":
            return self._answer("refs", self._own_refs)
        if args[:2] == ("worktree", "add"):
            self.owned_at_add = None if self._owned is None else list(self._owned.made)
            path = Path(args[-2])
            assert path.resolve().is_relative_to(self._repo.resolve()), args
            if self._add_leaves:
                # As git leaves a worktree it made when a post-checkout hook fails.
                git_dir = self._repo / ".git" / "worktrees" / path.name
                git_dir.mkdir(parents=True)
                (git_dir / "gitdir").write_text(f"{path / '.git'}\n")
                path.mkdir(parents=True)
                (path / ".git").write_text(f"gitdir: {git_dir}\n")
            if self._add_code != 0:
                return _GitResult(self._add_code, "", "fatal: invalid reference: abc123")
            path.mkdir(parents=True)
            if self._on_add is not None:
                self._on_add(path)
            return _GitResult(0)
        raise AssertionError(f"unexpected git call: {args}")

    @property
    def ceilings(self) -> list[str | None]:
        """Each command's ``GIT_CEILING_DIRECTORIES``, if it had one."""
        return [None if env is None else env.get("GIT_CEILING_DIRECTORIES") for env in self.envs]


def _checkout(tmp_path: Path, name: str = SHA) -> Path:
    """Make ``.worktrees/<name>`` under ``tmp_path``, with a file in it that must survive.

    Its ``.git`` is a file, as ``git worktree add`` makes it, naming a git
    directory whose ``gitdir`` file links back to it, and git could open:
    its HEAD names a commit, and its commondir file the repository's git
    directory.
    """
    path = tmp_path / ".worktrees" / name
    path.mkdir(parents=True)
    git_dir = tmp_path / ".git" / "worktrees" / WORKTREE_ID
    git_dir.mkdir(parents=True, exist_ok=True)
    for common in ("objects", "refs"):
        (tmp_path / ".git" / common).mkdir(exist_ok=True)
    (git_dir / "HEAD").write_text(f"{SHA}\n")
    (git_dir / "commondir").write_text("../..\n")
    (git_dir / "gitdir").write_text(f"{path / '.git'}\n")
    (path / ".git").write_text(f"gitdir: {git_dir}\n")
    (path / "work.txt").write_text("someone's work\n")
    return path


def _cannot_look_at(
    monkeypatch: pytest.MonkeyPatch,
    path: Path,
    code: int,
    *,
    when: Callable[[], bool] = lambda: True,
) -> None:
    """Make looking at ``path`` fail with the error ``code``, ``when`` it says so.

    As on a drive or a network mount that has dropped. Looking at anything
    else goes on as usual.
    """
    for name in ("lstat", "stat"):
        real = cast("Callable[..., os.stat_result]", getattr(os, name))

        def failing(
            target: object,
            *args: object,
            real: Callable[..., os.stat_result] = real,
            **kwargs: object,
        ) -> os.stat_result:
            if (
                isinstance(target, (str, os.PathLike))
                and os.fspath(cast("str | os.PathLike[str]", target)) == os.fspath(path)
                and when()
            ):
                raise OSError(code, os.strerror(code), os.fspath(path))
            return real(target, *args, **kwargs)

        monkeypatch.setattr(os, name, failing)


# Stands for the worktree's path in a listing, filled in by the test.
PATH = Path("{path}")


def _registry(*directories: str) -> str:
    """An ``engines.json`` with an engine in each of ``directories``."""
    return json.dumps(
        [
            {"id": f"e{n}", "name": f"e{n}", "dir": d, "build": None, "run": "run"}
            for n, d in enumerate(directories)
        ]
    )


def _detached(path: Path, head: str = SHA, *more: str) -> str:
    """A listing with the repository's own worktree and ``path``, detached at ``head``."""
    return _listing(
        ["worktree /the/repo", f"HEAD {OTHER_SHA}", "branch refs/heads/main"],
        [f"worktree {path}", f"HEAD {head}", "detached", *more],
    )


def _resolve(commit: str = "abc123", *, quiet: bool = True) -> tuple[str, ...]:
    """How the runner asks git for the commit ``commit`` names.

    Not ``quiet``, it asks what git says of the name: why it doesn't
    resolve, or that it's ambiguous, which git warns of even where the
    user's config turns that off.
    """
    name = commit if commit.startswith(":/") else f"{commit}^{{commit}}"
    if quiet:
        return ("rev-parse", "--verify", "--quiet", "--end-of-options", name)
    return (
        *("-c", "core.warnAmbiguousRefs=true"),
        *("rev-parse", "--verify", "--end-of-options", name),
    )


def _refs_query(ref: str) -> tuple[str, ...]:
    """How the runner lists the refs git would weigh for the name ``ref``, and remotes' branches."""
    return (
        "for-each-ref",
        "--format=%(refname)",
        f"refs/{ref}",
        f"refs/tags/{ref}",
        f"refs/heads/{ref}",
        f"refs/remotes/{ref}",
        f"refs/remotes/*/{ref}",
    )


def _ref_lookup(ref: str) -> tuple[str, ...]:
    """How the runner asks git which ref, if any, a name like the start of an object's is."""
    return (
        *("-c", "core.warnAmbiguousRefs=true"),
        *("rev-parse", "--verify", "--quiet", "--symbolic-full-name", "--end-of-options", ref),
    )


RESOLVE = _resolve()
# The commit resolved, then what git says of its name looked at, and, since
# abc123 could be the start of an object's name, which ref it is, if any.
RESOLVING = (RESOLVE, _resolve(quiet=False), _ref_lookup("abc123"))
REFS = ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD")


def _ref_check(ref: str) -> tuple[str, ...]:
    """How the runner asks git whether the worktree has ``ref``, which an operation keeps."""
    return (
        *("-c", "core.warnAmbiguousRefs=false", "rev-parse", "--quiet", "--verify"),
        *("--symbolic-full-name", "--end-of-options", ref),
    )


# How a refusal starts.
EXISTS = f"the worktree directory for commit {SHA} already exists"

# A run at a commit whose worktree git is still removing, for another run,
# which holds the worktree's git directory locked meanwhile, is refused so.
UNDER_WAY = (
    f"git is still removing the worktree directory for commit {SHA}, for another run: start "
    "this run again once it's done"
)


def _hold(path: Path, how: int = fcntl.LOCK_EX) -> int:
    """Hold ``path``, a directory or a file, locked, as a run's removal holds a git directory.

    Returns the descriptor that holds it, for the test to close.
    """
    fd = os.open(path, os.O_RDONLY)
    fcntl.flock(fd, how)
    return fd


def _is_held(path: Path) -> bool:
    """Whether something holds ``path`` locked."""
    fd = os.open(path, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(fd)
    return False


def _cannot_open(monkeypatch: pytest.MonkeyPatch, path: Path) -> None:
    """Make ``os.open`` of ``path`` fail, as for a directory that can't be read."""
    real_open = os.open

    def opening(
        target: str | os.PathLike[str],
        flags: int,
        mode: int = 0o777,
        *,
        dir_fd: int | None = None,
    ) -> int:
        if Path(target) == path:
            raise OSError(errno.EACCES, os.strerror(errno.EACCES))
        return real_open(target, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "open", opening)


def _cannot_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make every ``flock`` fail, as on a file system without locks."""

    def locking(*args: object, **kwargs: object) -> NoReturn:
        raise OSError(errno.ENOLCK, os.strerror(errno.ENOLCK))

    monkeypatch.setattr(fcntl, "flock", locking)


# The advice for a worktree git can't use as it is: look by hand, keep the
# commits the git directory the repository keeps for it holds before
# deleting it, and never prune, which deletes the git directory of every
# worktree git can't find.
LOOK = "look at it by hand, since git can't use it as it is"
KEEP_FIRST = "Before you delete it, keep any commit you want from the git"
NO_PRUNE = (
    "Don't run `git worktree prune` to clear it: it deletes the git directory of every "
    "worktree git can't find, with its HEAD, reflog and refs"
)
INSPECT = (
    LOOK,
    KEEP_FIRST,
    f"reflog worktrees/{WORKTREE_ID}/HEAD`",
    "for-each-ref refs/worktree/ refs/bisect/ refs/rewritten/`",
    "the commits its HEAD visited and those its own refs hold, which go with it",
    # Where the repository keeps its refs as files, whatever git can open.
    "Where the repository keeps its refs as files, a git directory's own refs are also the files "
    "under its refs/, and its HEAD's reflog is its logs/HEAD",
    NO_PRUNE,
)
# Then, once the directory is deleted, git deletes what it keeps for that
# path alone: unless it's locked, or lists no worktree there. ``{repo}`` and
# ``{path}`` are filled in by the test.
CLEARED = (
    "Then delete it, and `git -C {repo} worktree remove {path}` deletes the git directory git "
    "keeps for this path, and nothing else"
)
UNLOCK = (
    "git keeps it locked, as for a worktree on a drive that isn't always there, so if no one "
    "needs it, `git -C {repo} worktree unlock {path}` first"
)
NOT_LISTED = "Then delete it: git has no worktree registered at this path"
# Where the repository keeps no git directory for it.
NONE_KEPT = (
    LOOK,
    "this repository keeps no git directory for it",
    "Keep any you want before you delete it, and don't run `git worktree prune` there to clear "
    "it: it deletes the git directory of every worktree git can't find",
)


def _advised(log: str, advice: str | tuple[str, ...], repo: Path | None = None) -> bool:
    """Whether the log gives ``advice``, or each part of it, with ``{repo}`` filled in."""
    parts = (advice,) if isinstance(advice, str) else advice
    if repo is not None:
        parts = tuple(part.replace("{repo}", str(repo)) for part in parts)
    return all(part in log for part in parts)


class TestCreateWorktree:
    """``_create_worktree`` makes ``.worktrees/<sha>``, or reuses only a clean checkout of it."""

    @pytest.mark.asyncio
    async def test_a_new_worktree_is_named_after_its_sha_detached_and_owned_first(
        self, tmp_path: Path
    ) -> None:
        owned = RunWorktrees()
        git = _FakeGit(tmp_path, owned=owned)

        with patch("asyncio.create_subprocess_exec", new=git):
            result = await _create_worktree(tmp_path, "abc123", owned)

        path = tmp_path / ".worktrees" / SHA
        assert result == path
        assert git.calls == [*RESOLVING, ("worktree", "add", "--detach", "--", str(path), SHA)]
        assert git.owned_at_add == [path]
        assert owned.made == [path]
        assert owned.added == [path]
        assert owned.reused == []

    @pytest.mark.asyncio
    async def test_a_name_whose_text_climbs_out_stays_inside_worktrees(
        self, tmp_path: Path
    ) -> None:
        # HEAD^{/<regex>} resolves to a commit whose message matches, so its
        # text can hold .. components.
        repo = tmp_path / "repo"
        repo.mkdir()
        owned = RunWorktrees()
        git = _FakeGit(repo, owned=owned)

        with patch("asyncio.create_subprocess_exec", new=git):
            result = await _create_worktree(repo, "HEAD^{/../../victim}", owned)

        assert result == repo / ".worktrees" / SHA
        assert git.calls[0] == _resolve("HEAD^{/../../victim}")
        assert git.calls[1] == _resolve("HEAD^{/../../victim}", quiet=False)
        assert git.calls[2] == ("worktree", "add", "--detach", "--", str(result), SHA)
        assert sorted(p.name for p in tmp_path.iterdir()) == ["repo"]

    @pytest.mark.asyncio
    async def test_a_checkout_that_fails_stays_owned_for_the_cleanup(self, tmp_path: Path) -> None:
        owned = RunWorktrees()
        git = _FakeGit(tmp_path, add_code=128, owned=owned)

        with (
            patch("asyncio.create_subprocess_exec", new=git),
            pytest.raises(WorktreeError) as caught,
        ):
            await _create_worktree(tmp_path, "abc123", owned)

        # git's own words, with its advice, stay in the log.
        assert str(caught.value) == (
            f"git couldn't check out commit {SHA}: the runner's log has its reason"
        )

        assert owned.made == [tmp_path / ".worktrees" / SHA]

    @pytest.mark.asyncio
    async def test_a_commit_that_does_not_resolve_is_refused_first(self, tmp_path: Path) -> None:
        # A name like --lock never resolves.
        named_after_the_text = _checkout(tmp_path, "abc123")
        owned = RunWorktrees()
        git = _FakeGit(tmp_path, resolves=None)

        with (
            patch("asyncio.create_subprocess_exec", new=git),
            pytest.raises(WorktreeError) as caught,
        ):
            await _create_worktree(tmp_path, "abc123", owned)

        assert str(caught.value) == "'abc123' doesn't name a commit in this repository"
        assert git.calls == [
            RESOLVE,
            _resolve(quiet=False),
            ("rev-parse", "--disambiguate=abc123"),
            _refs_query("abc123"),
        ]
        assert _owned(owned) == []
        assert (named_after_the_text / "work.txt").read_text() == "someone's work\n"

    @pytest.mark.asyncio
    async def test_the_runs_own_worktree_is_reused_as_it_is(self, tmp_path: Path) -> None:
        # Base and test at one commit share it, built once already.
        path = _checkout(tmp_path)
        owned = RunWorktrees(made=[path])
        git = _FakeGit(tmp_path)

        with patch("asyncio.create_subprocess_exec", new=git):
            result = await _create_worktree(tmp_path, "abc123", owned)

        assert result == path
        assert git.calls == [*RESOLVING]
        assert owned.made == [path]
        assert owned.reused == []

    @pytest.mark.asyncio
    async def test_a_clean_checkout_of_the_commit_is_reused(self, tmp_path: Path) -> None:
        path = _checkout(tmp_path)
        owned = RunWorktrees()
        git = _FakeGit(tmp_path, listed=_detached(path))

        with patch("asyncio.create_subprocess_exec", new=git):
            result = await _create_worktree(tmp_path, "abc123", owned)

        assert result == path
        assert owned.reused == [path]
        assert owned.made == []
        state = git.calls[len(RESOLVING) + 3]
        assert git.calls == [
            *RESOLVING,
            ("worktree", "list", "--porcelain", "-z"),
            # Where the repository keeps its worktrees' git directories.
            ("rev-parse", "--git-common-dir"),
            ("rev-parse", "--absolute-git-dir"),
            state,
            *(_ref_check(ref) for ref in REFS),
            ("ls-files", "-v"),
            (
                "--no-optional-locks",
                "status",
                "--porcelain",
                "-z",
                "--untracked-files=all",
                "--ignored=matching",
                "--ignore-submodules=none",
            ),
            # Unlike git reflog, rev-list prints nothing more for a signed
            # commit when log.showSignature is set.
            ("rev-list", "--walk-reflogs", "HEAD", "--"),
            ("for-each-ref", "--format=%(objectname)", *OWN_REFS),
            # The commit itself counts: it could be held by nothing but the
            # worktree's HEAD, which the git directory's name excludes.
            ("rev-list", "--max-count=1", SHA, "--not", EXCLUDE, "--all"),
        ]
        assert state[0] == "rev-parse"
        assert [state[i + 1] for i, arg in enumerate(state) if arg == "--git-path"] == [
            "rebase-merge",
            "rebase-apply",
            "sequencer",
            "BISECT_LOG",
        ]

    @pytest.mark.asyncio
    async def test_each_check_runs_where_it_should(self, tmp_path: Path) -> None:
        # rev-list runs in the repository: there --all leaves out the
        # worktree's own refs, which would go with it. In the worktree, git
        # may look no further up than it, or it would find the repository
        # the worktree sits in, and answer for that instead.
        path = _checkout(tmp_path)
        git = _FakeGit(tmp_path, listed=_detached(path), reflog=f"{SHA}\n{OTHER_SHA}\n")

        with patch("asyncio.create_subprocess_exec", new=git):
            await _create_worktree(tmp_path, "abc123", RunWorktrees())

        repo, inside = str(tmp_path), str(path)
        assert git.calls[-1][0] == "rev-list"
        before = len(RESOLVING) + 2
        assert git.cwds == [*[repo] * before, *[inside] * 9, repo]
        ceiling = str(path.parent)
        assert git.ceilings == [*[None] * before, *[ceiling] * 9, None]

    @pytest.mark.asyncio
    async def test_git_never_gets_the_variables_that_point_it_at_another_repository(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # As a git hook sets them, when it starts a run: git would read that
        # repository's state for this worktree's, which a ceiling doesn't stop.
        path = _checkout(tmp_path)
        monkeypatch.setenv("GIT_DIR", "/elsewhere/.git/worktrees/hook")
        monkeypatch.setenv("GIT_WORK_TREE", "/elsewhere/hook")
        monkeypatch.setenv("GIT_INDEX_FILE", "/elsewhere/index")
        monkeypatch.setenv("SPRT_RUNNER_TEST_KEPT", "kept")
        git = _FakeGit(tmp_path, listed=_detached(path), reflog=f"{SHA}\n{OTHER_SHA}\n")

        with patch("asyncio.create_subprocess_exec", new=git):
            await _create_worktree(tmp_path, "abc123", RunWorktrees())

        assert len(git.envs) == len(RESOLVING) + 12
        for env in git.envs:
            assert env is not None
            assert not {"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"} & env.keys()
            assert env["SPRT_RUNNER_TEST_KEPT"] == "kept"
            # git runs with no terminal to ask on: it says what it needed
            # instead.
            assert env["GIT_TERMINAL_PROMPT"] == "0"

    @pytest.mark.asyncio
    async def test_git_worktree_add_never_gets_them_either(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Given a hook's index, git would write the new worktree's index
        # into it, and the new worktree would have none of its own.
        monkeypatch.setenv("GIT_INDEX_FILE", "/elsewhere/index")
        monkeypatch.setenv("GIT_DIR", "/elsewhere/.git")
        git = _FakeGit(tmp_path)

        with patch("asyncio.create_subprocess_exec", new=git):
            path = await _create_worktree(tmp_path, "abc123", RunWorktrees())

        add = git.calls.index(("worktree", "add", "--detach", "--", str(path), SHA))
        env = git.envs[add]
        assert env is not None
        assert not {"GIT_INDEX_FILE", "GIT_DIR"} & env.keys()

    @pytest.mark.asyncio
    async def test_git_config_passed_in_the_environment_reaches_every_git_call(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # As `git -c` passes it on, or as a container sets it. git keeps
        # these when it moves into another repository, and so does the runner.
        path = _checkout(tmp_path)
        config = {
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "safe.directory",
            "GIT_CONFIG_VALUE_0": "*",
            "GIT_CONFIG_PARAMETERS": "'safe.directory'='*'",
        }
        for name, value in config.items():
            monkeypatch.setenv(name, value)
        git = _FakeGit(tmp_path, listed=_detached(path))

        with patch("asyncio.create_subprocess_exec", new=git):
            await _create_worktree(tmp_path, "abc123", RunWorktrees())

        assert len(git.envs) == len(RESOLVING) + 12
        for env in git.envs:
            assert env is not None
            assert {name: env.get(name) for name in config} == config

    @pytest.mark.asyncio
    async def test_the_heads_of_worktrees_that_will_not_last_hold_nothing(
        self, tmp_path: Path
    ) -> None:
        # A run removes the worktree it made or reused at .worktrees/<sha>,
        # this run or another, from this checkout of the repository or from
        # any other, as a linked checkout's, which shares this one's
        # registry. Where .worktrees is a symbolic link, as to a bigger
        # disk, git records the directory it leads to, so any directory named
        # after a whole SHA counts. git worktree prune deletes the git
        # directory of a worktree whose .git is gone, unless it's locked. A
        # commit only their HEADs hold would go with them, as would this
        # one's reflog. A worktree someone made by hand under .worktrees/,
        # named otherwise, is no run's.
        path = _checkout(tmp_path)
        worktrees_dir = tmp_path / ".git" / "worktrees"

        def registered(name: str, linked: Path, *, locked: bool = False) -> None:
            (worktrees_dir / name).mkdir()
            (worktrees_dir / name / "gitdir").write_text(f"{linked}\n")
            if locked:
                (worktrees_dir / name / "locked").write_text("on a drive\n")

        for name, there in (
            ("another-run", tmp_path / ".worktrees" / OTHER_SHA),
            ("another-checkouts-run", tmp_path / "linked" / ".worktrees" / ("c" * 40)),
            ("through-a-link", tmp_path / "bigger" / ("d" * 40)),
            ("by-hand", tmp_path / ".worktrees" / "notes"),
            ("kept", tmp_path / "kept"),
        ):
            there.mkdir(parents=True)
            (there / ".git").write_text(f"gitdir: {worktrees_dir / name}\n")
            registered(name, there / ".git")
        registered("gone", tmp_path / "gone" / ".git")
        registered("gone-but-locked", tmp_path / "drive" / ".git", locked=True)
        (worktrees_dir / "no-gitdir").mkdir()
        git = _FakeGit(tmp_path, listed=_detached(path))

        with patch("asyncio.create_subprocess_exec", new=git):
            result = await _create_worktree(tmp_path, "abc123", RunWorktrees())

        assert result == path
        transient = sorted(
            [
                *(WORKTREE_ID, "another-run", "another-checkouts-run", "through-a-link"),
                *("gone", "no-gitdir"),
            ]
        )
        assert git.calls[-1] == (
            *("rev-list", "--max-count=1", SHA, "--not"),
            *(f"--exclude=worktrees/{name}/HEAD" for name in transient),
            "--all",
        )

    @pytest.mark.asyncio
    async def test_a_registration_where_nothing_can_be_looked_at_counts_as_gone(
        self, tmp_path: Path
    ) -> None:
        # As one in a folder macOS protects, or on a network mount that has
        # dropped: git takes any error looking at it as its being gone, so
        # its HEAD holds nothing, and the run's checks go on.
        if os.geteuid() == 0:
            pytest.skip("root can look into any directory")
        path = _checkout(tmp_path)
        worktrees_dir = tmp_path / ".git" / "worktrees"
        shut = tmp_path / "shut"
        (shut / SHA).mkdir(parents=True)
        (worktrees_dir / "shut").mkdir()
        (worktrees_dir / "shut" / "gitdir").write_text(f"{shut / SHA / '.git'}\n")
        (shut / SHA / ".git").write_text(f"gitdir: {worktrees_dir / 'shut'}\n")
        owned = RunWorktrees()
        git = _FakeGit(tmp_path, listed=_detached(path))
        shut.chmod(0)
        try:
            with patch("asyncio.create_subprocess_exec", new=git):
                await _create_worktree(tmp_path, "abc123", owned)
        finally:
            shut.chmod(0o755)

        assert owned.reused == [path]
        assert git.calls[-1] == (
            *("rev-list", "--max-count=1", SHA, "--not"),
            *(f"--exclude=worktrees/{name}/HEAD" for name in sorted([WORKTREE_ID, "shut"])),
            "--all",
        )

    @pytest.mark.asyncio
    async def test_a_git_directory_that_cannot_be_looked_at_hides_no_other(
        self, tmp_path: Path
    ) -> None:
        # As an entry in the repository's worktrees directory that leads
        # somewhere unreadable: it's skipped, and the others are still found,
        # another run's worktree among them, whose HEAD won't last.
        if os.geteuid() == 0:
            pytest.skip("root can look into any directory")
        path = _checkout(tmp_path)
        worktrees_dir = tmp_path / ".git" / "worktrees"
        another = tmp_path / ".worktrees" / OTHER_SHA
        another.mkdir(parents=True)
        (worktrees_dir / "another-run").mkdir()
        (worktrees_dir / "another-run" / "gitdir").write_text(f"{another / '.git'}\n")
        (another / ".git").write_text(f"gitdir: {worktrees_dir / 'another-run'}\n")
        shut = tmp_path / "shut"
        (shut / "inside").mkdir(parents=True)
        (worktrees_dir / "odd").symlink_to(shut / "inside", target_is_directory=True)
        git = _FakeGit(tmp_path, listed=_detached(path))
        shut.chmod(0)
        try:
            with patch("asyncio.create_subprocess_exec", new=git):
                result = await _create_worktree(tmp_path, "abc123", RunWorktrees())
        finally:
            shut.chmod(0o755)

        assert result == path
        assert git.calls[-1] == (
            *("rev-list", "--max-count=1", SHA, "--not"),
            *(f"--exclude=worktrees/{name}/HEAD" for name in sorted([WORKTREE_ID, "another-run"])),
            "--all",
        )

    @pytest.mark.asyncio
    async def test_a_worktrees_directory_nothing_can_be_looked_into_is_no_path_on_the_error_line(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        # What's in it may be someone's worktree, which git worktree add
        # would refuse, and the run's cleanup would then remove: nothing is
        # checked out, and nothing claimed.
        if os.geteuid() == 0:
            pytest.skip("root can look into any directory")
        (tmp_path / ".worktrees").mkdir()
        owned = RunWorktrees()
        git = _FakeGit(tmp_path, owned=owned)
        (tmp_path / ".worktrees").chmod(0)
        try:
            with (
                patch("asyncio.create_subprocess_exec", new=git),
                caplog.at_level(logging.WARNING, logger="sprt_runner.worktree"),
                pytest.raises(WorktreeError) as caught,
            ):
                await _create_worktree(tmp_path, "abc123", owned)
        finally:
            (tmp_path / ".worktrees").chmod(0o755)

        assert str(caught.value) == (
            f"the worktree directory for commit {SHA} can't be looked at: the runner's log says why"
        )
        assert git.calls == [*RESOLVING]
        assert _owned(owned) == []
        assert f"Can't look at {tmp_path / '.worktrees' / SHA}" in caplog.text

    @pytest.mark.parametrize(
        "code",
        [errno.EIO, errno.ESTALE, errno.ETIMEDOUT, errno.EACCES],
        ids=["io", "stale", "timed-out", "denied"],
    )
    @pytest.mark.asyncio
    async def test_a_path_that_cannot_be_looked_at_is_left_and_claimed_by_nothing(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        code: int,
    ) -> None:
        # As on a drive or a network mount that has dropped, for a moment or
        # for good: only looking that finds nothing there counts as its not
        # being there. Anything else may be someone's worktree, which the
        # run's cleanup would remove, locked or not, as one git didn't finish
        # adding.
        path = tmp_path / ".worktrees" / SHA
        owned = RunWorktrees()
        git = _FakeGit(tmp_path, owned=owned)
        _cannot_look_at(monkeypatch, path, code)

        with (
            patch("asyncio.create_subprocess_exec", new=git),
            caplog.at_level(logging.WARNING, logger="sprt_runner.worktree"),
            pytest.raises(WorktreeError) as caught,
        ):
            await _create_worktree(tmp_path, "abc123", owned)

        assert str(caught.value) == (
            f"the worktree directory for commit {SHA} can't be looked at: the runner's log says why"
        )
        assert git.calls == [*RESOLVING]
        assert _owned(owned) == []
        assert owned.added == []
        assert f"Can't look at {path}" in caplog.text
        assert os.strerror(code) in caplog.text

    @pytest.mark.asyncio
    async def test_a_path_that_can_no_longer_be_looked_at_once_git_fails_is_not_called_gone(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # git refuses a path it still has registered, as when the directory
        # was deleted by hand. One that can't be looked at may be there all
        # the same: the advice for a deleted one, git worktree remove, would
        # delete that worktree's git directory, with its HEAD and index,
        # while the worktree stays.
        path = tmp_path / ".worktrees" / SHA
        git_dir = tmp_path / ".git" / "worktrees" / WORKTREE_ID
        git_dir.mkdir(parents=True)
        (git_dir / "gitdir").write_text(f"{path / '.git'}\n")
        owned = RunWorktrees()
        git = _FakeGit(tmp_path, add_code=128, owned=owned)
        _cannot_look_at(
            monkeypatch,
            path,
            errno.EIO,
            when=lambda: any(call[:2] == ("worktree", "add") for call in git.calls),
        )

        with (
            patch("asyncio.create_subprocess_exec", new=git),
            pytest.raises(WorktreeError) as caught,
        ):
            await _create_worktree(tmp_path, "abc123", owned)

        assert str(caught.value) == (
            f"git couldn't check out commit {SHA}: the runner's log has its reason"
        )

    @pytest.mark.parametrize(
        ("ignored", "reused"),
        [
            pytest.param(
                "!! engines/x/.venv/\0!! engines/x/run.log\0!! engines/y/build/\0",
                True,
                id="in-the-engines-directories",
            ),
            pytest.param("!! engines/z/build/\0", False, id="only-the-repositorys-registry"),
            # As a worktree kept after a run that played e0 and e2 there, used
            # by one that plays e0 alone.
            pytest.param("!! engines/w/build/\0", True, id="another-engines-directory"),
            pytest.param("!! engines/xy/build/\0", False, id="a-directory-sharing-a-prefix"),
            pytest.param("!! engines/\0", False, id="above-them"),
            pytest.param("!! engines/x/\0!! engines/.DS_Store\0", True, id="litter"),
            pytest.param("!! ._engines.json\0!! engines/Thumbs.db\0", True, id="more-litter"),
            # Those are files: git lists a directory it ignores with a "/".
            pytest.param("!! ._drafts/\0", False, id="a-directory-named-like-litter"),
            pytest.param("!! .DS_Store/\0", False, id="another-named-like-litter"),
        ],
    )
    @pytest.mark.asyncio
    async def test_ignored_files_count_as_build_output_only_in_an_engines_directory(
        self, tmp_path: Path, ignored: str, reused: bool
    ) -> None:
        # As the worktree's own registry lists them, since that's what its
        # builds read: every engine's, whichever the run plays.
        path = _checkout(tmp_path)
        (path / "engines.json").write_text(_registry("engines/x", "./engines/y/", "engines/w"))
        # A directory git ignores as a whole is listed once: its files are
        # looked at one by one.
        in_engines = "engines/x/run.log\0engines/v/notes.md\0"
        (tmp_path / "engines.json").write_text(_registry("engines/z"))
        owned = RunWorktrees()
        git = _FakeGit(
            tmp_path, listed=_detached(path), status=ignored, ignored_in={"engines/": in_engines}
        )

        with patch("asyncio.create_subprocess_exec", new=git):
            if reused:
                await _create_worktree(tmp_path, "abc123", owned)
            else:
                with pytest.raises(WorktreeError, match="ignored files outside the engines'"):
                    await _create_worktree(tmp_path, "abc123", owned)

        assert owned.reused == ([path] if reused else [])

    @pytest.mark.parametrize(
        ("directory", "vendor", "reused"),
        [
            pytest.param(".", "", False, id="the-whole-worktree"),
            pytest.param("..", "", False, id="outside-it"),
            pytest.param("vendor/../local_docs", "", False, id="climbing-out-and-back"),
            pytest.param(
                "vendor/ext", "vendor/ext/build/engine\0", True, id="in-an-ignored-directory"
            ),
            pytest.param(
                "vendor/ext",
                "vendor/ext/build/engine\0vendor/notes.md\0",
                False,
                id="beside-it-in-an-ignored-directory",
            ),
        ],
    )
    @pytest.mark.asyncio
    async def test_an_engines_directory_holds_build_output_only_if_its_a_place_in_the_worktree(
        self, tmp_path: Path, directory: str, vendor: str, reused: bool
    ) -> None:
        # The registry allows "." for an engine at the top, which would take
        # in notes and secrets anywhere in the worktree. git lists a directory
        # it ignores as a whole once, so one around an engine's is looked into.
        path = _checkout(tmp_path)
        (path / "engines.json").write_text(_registry(directory))
        owned = RunWorktrees()
        git = _FakeGit(
            tmp_path,
            listed=_detached(path),
            status="!! vendor/\0" if vendor else "!! local_docs/\0",
            ignored_in={"vendor/": vendor},
        )

        with patch("asyncio.create_subprocess_exec", new=git):
            if reused:
                await _create_worktree(tmp_path, "abc123", owned)
            else:
                with pytest.raises(WorktreeError, match="ignored files outside the engines'"):
                    await _create_worktree(tmp_path, "abc123", owned)

        assert owned.reused == ([path] if reused else [])

    @pytest.mark.asyncio
    async def test_a_worktree_with_no_registry_reads_the_repositorys(self, tmp_path: Path) -> None:
        # As its builds do.
        path = _checkout(tmp_path)
        (tmp_path / "engines.json").write_text(_registry("engines/z"))
        owned = RunWorktrees()
        git = _FakeGit(tmp_path, listed=_detached(path), status="!! engines/z/build/\0")

        with patch("asyncio.create_subprocess_exec", new=git):
            await _create_worktree(tmp_path, "abc123", owned)

        assert owned.reused == [path]

    @pytest.mark.asyncio
    async def test_the_ceiling_is_absolute_from_a_relative_repository_path(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # git ignores a relative ceiling.
        monkeypatch.chdir(tmp_path)
        git = _FakeGit(tmp_path)

        with patch("asyncio.create_subprocess_exec", new=git):
            await _git_in(Path(".worktrees") / SHA, "ls-files", "-v")

        assert git.ceilings == [str(tmp_path / ".worktrees")]

    @pytest.mark.asyncio
    async def test_a_worktree_git_spells_another_way_is_still_found(self, tmp_path: Path) -> None:
        # git lists real paths, which a symbolic link in the repository's
        # path, such as macOS's /var for /private/var, spells differently.
        path = _checkout(tmp_path)
        alias = tmp_path / "alias"
        alias.symlink_to(tmp_path, target_is_directory=True)
        owned = RunWorktrees()
        listed = _detached(alias / ".worktrees" / SHA)

        with patch("asyncio.create_subprocess_exec", new=_FakeGit(tmp_path, listed=listed)):
            result = await _create_worktree(tmp_path, "abc123", owned)

        assert result == path
        assert owned.reused == [path]

    @pytest.mark.parametrize(
        ("fake", "reason", "advice"),
        [
            pytest.param(
                {"git_dir": "/the/repo/.git"},
                "git can't open it",
                INSPECT,
                id="its-git-file-names-no-worktree",
            ),
            pytest.param(
                {"listed": _listing(["worktree {path}", f"HEAD {SHA}", "detached", "locked mine"])},
                "it's locked",
                "`, then keep any commit made there that you want on a branch",
                id="locked",
            ),
            pytest.param(
                {"listed": _listing(["worktree {path}", f"HEAD {SHA}", "branch refs/heads/mine"])},
                "it has branch mine checked out",
                # On a branch with no commits yet, git reflog fails, but rev-list
                # reads every reflog the worktree sees.
                "rev-list --no-walk --reflog --single-worktree` lists those in every reflog it "
                "sees, its HEAD's among them)",
                id="branch",
            ),
            pytest.param(
                # git worktree remove would take a hidden edit with it.
                {
                    "listed": _listing(
                        ["worktree {path}", f"HEAD {SHA}", "branch refs/heads/mine"]
                    ),
                    "files": "S engines/x/b.py\n",
                },
                "it has files git is told not to check",
                "(engines/x/b.py). To clear it, they're flagged",
                id="branch-and-hidden",
            ),
            pytest.param(
                {"listed": _listing(["worktree {path}", f"HEAD {OTHER_SHA}", "detached"])},
                f"it is at {OTHER_SHA[:12]}, not {SHA[:12]}",
                "for-each-ref refs/worktree/` those its own refs hold. Then remove it with "
                "`git worktree remove",
                id="another-commit",
            ),
            pytest.param(
                {"status": " M engines/x/engine.py\0?? draft.py\0"},
                "it has uncommitted changes.",
                "(engines/x/engine.py, draft.py). To clear it, commit them on a branch (`git -C",
                id="changes",
            ),
            pytest.param(
                {"status": "".join(f"?? file{n}.py\0" for n in range(5))},
                "it has uncommitted changes.",
                "(file0.py, file1.py, file2.py, file3.py, file4.py). To clear it",
                id="five-changes",
            ),
            pytest.param(
                {"status": "".join(f"?? file{n}.py\0" for n in range(7))},
                "it has uncommitted changes.",
                "(file0.py, file1.py, file2.py, file3.py, file4.py and 2 more). To clear it",
                id="seven-changes",
            ),
            pytest.param(
                # A rename names where it came from next, which isn't a change of its own.
                {"status": "R  engines/x/new.py\0engines/x/old.py\0?? draft.py\0"},
                "it has uncommitted changes.",
                "(engines/x/new.py, draft.py). To clear it",
                id="a-rename",
            ),
            pytest.param(
                # With no registry, no ignored file can be told from build output.
                {"status": "!! .env\0!! engines/x/build/\0"},
                "it holds ignored files, and the engines.json that says where build output goes "
                "can't be read.",
                # The worktree's is tracked: fixed, it would read as a change.
                "(.env, engines/x/build/). To clear it, fix the repository's engines.json, which "
                "is read when the worktree's can't be, and the next run checks it again",
                id="ignored-files-and-no-registry",
            ),
            pytest.param(
                {"files": "H engines/x/a.py\nh engines/x/b.py\n"},
                "it has files git is told not to check",
                "(engines/x/b.py). To clear it, they're flagged --skip-worktree or "
                "--assume-unchanged",
                id="assume-unchanged",
            ),
            pytest.param(
                {"files": "H engines/x/a.py\nS engines/x/b.py\nS engines/x/c.py\n"},
                "it has files git is told not to check",
                # One command per flag: given both, update-index applies only one.
                "update-index --no-skip-worktree -- <file>...` and `git -C",
                id="skip-worktree",
            ),
            pytest.param(
                {"files": "".join(f"S engines/x/f{n}.py\n" for n in range(7))},
                "it has files git is told not to check",
                "(engines/x/f0.py, engines/x/f1.py, engines/x/f2.py, engines/x/f3.py, "
                "engines/x/f4.py and 2 more)",
                id="seven-hidden",
            ),
            pytest.param(
                {"reflog": f"{SHA}\n{OTHER_SHA}\n{SHA}\n", "unreachable": f"{OTHER_SHA}\n"},
                "it holds commits that no branch, tag or other worktree's HEAD holds, which "
                "removing it would lose",
                f"{OTHER_SHA} is one, and its reflog (`git -C",
                id="commits-only-its-reflog-holds",
            ),
            pytest.param(
                # Never on its HEAD, so no reflog lists it either.
                {"own_refs": f"{OTHER_SHA}\n", "unreachable": f"{OTHER_SHA}\n"},
                "it holds commits that no branch, tag or other worktree's HEAD holds, which "
                "removing it would lose",
                "and its own refs (`git -C",
                id="a-commit-only-its-own-refs-hold",
            ),
            pytest.param(
                # As when the commit's branch went after an earlier run kept it.
                {"unreachable": f"{SHA}\n"},
                "it holds commits that no branch, tag or other worktree's HEAD holds, which "
                "removing it would lose",
                f"{SHA} is one, and its reflog",
                id="the-commit-only-its-head-holds",
            ),
        ],
    )
    @pytest.mark.asyncio
    async def test_anything_else_there_is_refused_and_left_alone(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
        fake: dict[str, str],
        reason: str,
        advice: str | tuple[str, ...],
    ) -> None:
        path = _checkout(tmp_path)
        owned = RunWorktrees()
        settings = {"listed": _detached(path), **fake}
        settings["listed"] = settings["listed"].replace("{path}", str(path))
        git = _FakeGit(tmp_path, **settings)  # type: ignore[arg-type]

        with (
            patch("asyncio.create_subprocess_exec", new=git),
            caplog.at_level(logging.WARNING, logger="sprt_runner.worktree"),
            pytest.raises(WorktreeError) as caught,
        ):
            await _create_worktree(tmp_path, "abc123", owned)

        message = str(caught.value)
        assert message.startswith(f"{EXISTS}, but {reason}")
        assert message.endswith("its log says where it is and how to clear it")
        # The web UI shows it: no paths, which stay in the log, nor commands.
        assert "/" not in message
        assert "`" not in message
        assert "git worktree" not in message
        assert _advised(caplog.text, advice, tmp_path)
        assert _owned(owned) == []
        assert (path / "work.txt").read_text() == "someone's work\n"
        assert not any(
            call[:2] in (("worktree", "add"), ("worktree", "remove")) for call in git.calls
        )

    @pytest.mark.parametrize(
        ("dot_git", "listed", "reason", "advice"),
        [
            pytest.param(
                "missing",
                "",
                "it isn't a worktree of this repository",
                "delete the directory by hand",
                id="unregistered",
            ),
            pytest.param(
                # As when it was put here from elsewhere.
                "file",
                "",
                "git doesn't list it at this path",
                NONE_KEPT,
                id="unregistered-with-a-git-file",
            ),
            pytest.param(
                "file",
                _listing(["worktree /somewhere/else", f"HEAD {SHA}", "detached"]),
                "git doesn't list it at this path",
                (*INSPECT, NOT_LISTED),
                id="listed-elsewhere",
            ),
            pytest.param(
                # As after a worktree was moved by hand onto one whose directory
                # was deleted, then repaired: which one git uses isn't the listing's.
                "file",
                _listing(
                    [f"worktree {PATH}", f"HEAD {SHA}", "detached"],
                    [f"worktree {PATH}", f"HEAD {OTHER_SHA}", "detached"],
                ),
                "git lists more than one worktree at this path",
                (
                    *INSPECT,
                    "Then delete it, and `git -C {repo} worktree remove {path}`, run once for "
                    "each of the 2 worktrees git lists there, deletes the git directories git "
                    "keeps for this path, and nothing else",
                ),
                id="listed-twice",
            ),
            pytest.param(
                # Whatever its .git looks like: git knows better.
                "file",
                _detached(PATH, SHA, "prunable gitdir file points to non-existent location"),
                "git can't open it",
                (*INSPECT, CLEARED),
                id="prunable",
            ),
            pytest.param(
                # git never calls a locked worktree prunable.
                "missing",
                _detached(PATH, SHA, "locked on a drive"),
                "git can't open it",
                (*INSPECT, f"{CLEARED}: {UNLOCK}"),
                id="no-git-file-locked",
            ),
            pytest.param(
                # git lists both faults this way; the .git comes first.
                "missing",
                _detached(PATH, NULL_SHA, "prunable gitdir file points to non-existent location"),
                "git can't open it",
                (*INSPECT, CLEARED),
                id="no-git-file-and-no-head",
            ),
            pytest.param(
                "directory",
                _detached(PATH),
                "git can't open it",
                (*INSPECT, CLEARED),
                id="git-directory",
            ),
            pytest.param(
                "symlink",
                _detached(PATH),
                "its .git is a symbolic link",
                (*INSPECT, CLEARED),
                id="git-symlink",
            ),
            pytest.param(
                "symlink",
                "",
                "it isn't a worktree of this repository",
                "delete the directory by hand",
                id="unregistered-with-a-git-symlink",
            ),
            pytest.param(
                "file",
                _listing([f"worktree {PATH}", f"HEAD {NULL_SHA}"]),
                "git can't read its HEAD",
                (*INSPECT, CLEARED),
                id="damaged-head",
            ),
            pytest.param(
                "file",
                _detached(PATH, NULL_SHA),
                "git can't read its HEAD",
                (*INSPECT, CLEARED),
                id="missing-head",
            ),
            pytest.param(
                "file",
                _listing([f"worktree {PATH}", f"HEAD {NULL_SHA}", "locked mine"]),
                "git can't read its HEAD",
                (*INSPECT, f"{CLEARED}: {UNLOCK}"),
                id="damaged-head-locked",
            ),
        ],
    )
    @pytest.mark.asyncio
    async def test_what_git_cannot_open_is_refused_before_git_runs_in_it(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
        dot_git: str,
        listed: str,
        reason: str,
        advice: str | tuple[str, ...],
    ) -> None:
        # Run in it, git would look further up, find the repository the
        # worktree sits in, and answer for that instead. git has a remedy for
        # each of these states, but each fits only some, and the wrong one
        # can cut a git directory off from its worktree, for a prune to
        # delete: the advice is to look by hand, at the git directory the
        # repository keeps for it, and only what's safe.
        path = _checkout(tmp_path)
        if not listed:
            # git lists every worktree whose git directory it keeps.
            shutil.rmtree(tmp_path / ".git" / "worktrees")
        if dot_git != "file":
            (path / ".git").unlink()
        if dot_git == "directory":
            (path / ".git").mkdir()
        if dot_git == "symlink":
            (tmp_path / "elsewhere.git").write_text("gitdir: /elsewhere\n")
            (path / ".git").symlink_to(tmp_path / "elsewhere.git")
        owned = RunWorktrees()
        git = _FakeGit(tmp_path, listed=listed.replace(str(PATH), str(path)))

        with (
            patch("asyncio.create_subprocess_exec", new=git),
            caplog.at_level(logging.WARNING, logger="sprt_runner.worktree"),
            pytest.raises(WorktreeError) as caught,
        ):
            await _create_worktree(tmp_path, "abc123", owned)

        assert str(caught.value).startswith(f"{EXISTS}, but {reason}.")
        parts = (advice,) if isinstance(advice, str) else advice
        assert _advised(caplog.text, tuple(p.format(repo=tmp_path, path=path) for p in parts))
        assert not [word for word in ("repair", "update-ref", "--force") if word in caplog.text]
        assert set(git.cwds) == {str(tmp_path)}
        assert _owned(owned) == []
        assert (path / "work.txt").read_text() == "someone's work\n"

    @pytest.mark.parametrize(
        ("made", "ref", "operation"),
        [
            pytest.param("rebase-merge", None, "rebase", id="rebase"),
            pytest.param("rebase-apply", None, "rebase or am", id="rebase-or-am"),
            pytest.param("sequencer", None, "cherry-pick or revert", id="sequencer"),
            pytest.param("BISECT_LOG", None, "bisect", id="bisect"),
            pytest.param(None, "MERGE_HEAD", "merge", id="merge"),
            pytest.param(None, "CHERRY_PICK_HEAD", "cherry-pick", id="cherry-pick"),
            pytest.param(None, "REVERT_HEAD", "revert", id="revert"),
        ],
    )
    @pytest.mark.asyncio
    async def test_an_operation_under_way_is_refused(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
        made: str | None,
        ref: str | None,
        operation: str,
    ) -> None:
        # Its HEAD and status can look clean, as at a rebase's edit stop.
        path = _checkout(tmp_path)
        if made is not None:
            (tmp_path / "gitdir").mkdir()
            (tmp_path / "gitdir" / made).write_text("under way\n")
        owned = RunWorktrees()
        refs = () if ref is None else (ref,)
        git = _FakeGit(tmp_path, listed=_detached(path), refs_present=refs)

        with (
            patch("asyncio.create_subprocess_exec", new=git),
            caplog.at_level(logging.WARNING, logger="sprt_runner.worktree"),
            pytest.raises(WorktreeError) as caught,
        ):
            await _create_worktree(tmp_path, "abc123", owned)

        assert str(caught.value).startswith(f"{EXISTS}, but it has a {operation} in progress.")
        assert f"finish or abort the {operation} there first" in caplog.text
        assert _owned(owned) == []
        assert not any("status" in call for call in git.calls)

    @pytest.mark.parametrize(
        ("listed", "made", "operation"),
        [
            pytest.param(
                f"HEAD {OTHER_SHA}\0detached", "BISECT_LOG", "bisect", id="bisect-moved-head"
            ),
            pytest.param(
                f"HEAD {OTHER_SHA}\0detached", "rebase-merge", "rebase", id="rebase-moved-head"
            ),
            pytest.param(
                f"HEAD {SHA}\0detached\0locked", "rebase-apply", "rebase or am", id="locked-too"
            ),
            pytest.param(
                f"HEAD {SHA}\0branch refs/heads/mine",
                "sequencer",
                "cherry-pick or revert",
                id="branch-too",
            ),
        ],
    )
    @pytest.mark.asyncio
    async def test_an_operation_under_way_is_named_before_anything_else(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
        listed: str,
        made: str,
        operation: str,
    ) -> None:
        # A bisect or a rebase usually moves HEAD; removing the worktree, as
        # the advice for another commit would, loses the operation.
        path = _checkout(tmp_path)
        (tmp_path / "gitdir").mkdir()
        (tmp_path / "gitdir" / made).write_text("under way\n")
        fields = [f"worktree {path}", *listed.split("\0")]
        git = _FakeGit(tmp_path, listed=_listing(fields))

        with (
            patch("asyncio.create_subprocess_exec", new=git),
            caplog.at_level(logging.WARNING, logger="sprt_runner.worktree"),
            pytest.raises(WorktreeError) as caught,
        ):
            await _create_worktree(tmp_path, "abc123", RunWorktrees())

        assert f"but it has a {operation} in progress." in str(caught.value)
        assert "git worktree remove" not in caplog.text

    @pytest.mark.asyncio
    async def test_the_first_operation_found_is_named(self, tmp_path: Path) -> None:
        path = _checkout(tmp_path)
        (tmp_path / "gitdir").mkdir()
        (tmp_path / "gitdir" / "rebase-merge").write_text("under way\n")
        git = _FakeGit(tmp_path, listed=_detached(path), refs_present=("MERGE_HEAD",))

        with (
            patch("asyncio.create_subprocess_exec", new=git),
            pytest.raises(WorktreeError, match="but it has a rebase in progress"),
        ):
            await _create_worktree(tmp_path, "abc123", RunWorktrees())

    @pytest.mark.asyncio
    async def test_an_operation_under_way_beside_a_branch_named_like_it_is_refused(
        self, tmp_path: Path
    ) -> None:
        # Given both, git takes the merge's MERGE_HEAD, which it names as it is.
        path = _checkout(tmp_path)
        git = _FakeGit(
            tmp_path, listed=_detached(path), refs_present=("MERGE_HEAD",), branches_named=REFS
        )

        with (
            patch("asyncio.create_subprocess_exec", new=git),
            pytest.raises(WorktreeError, match="but it has a merge in progress"),
        ):
            await _create_worktree(tmp_path, "abc123", RunWorktrees())

    @pytest.mark.asyncio
    async def test_branches_named_like_an_operation_under_way_are_no_reason_to_refuse(
        self, tmp_path: Path
    ) -> None:
        # Those names find a branch too, which git names in full.
        path = _checkout(tmp_path)
        owned = RunWorktrees()
        git = _FakeGit(tmp_path, listed=_detached(path), branches_named=REFS)

        with patch("asyncio.create_subprocess_exec", new=git):
            result = await _create_worktree(tmp_path, "abc123", owned)

        assert result == path
        assert owned.reused == [path]

    @pytest.mark.asyncio
    async def test_a_branch_and_a_tag_named_like_an_operation_under_way_are_no_reason_to_refuse(
        self, tmp_path: Path
    ) -> None:
        # Given a branch and a tag of that name, git would name neither, so
        # it's told to take the one it would use, the tag.
        path = _checkout(tmp_path)
        owned = RunWorktrees()
        git = _FakeGit(tmp_path, listed=_detached(path), branches_named=REFS, tags_named=REFS)

        with patch("asyncio.create_subprocess_exec", new=git):
            result = await _create_worktree(tmp_path, "abc123", owned)

        assert result == path
        assert owned.reused == [path]

    @pytest.mark.parametrize(
        "ref_code", [pytest.param(128, id="error"), pytest.param(-9, id="killed-by-a-signal")]
    )
    @pytest.mark.asyncio
    async def test_a_ref_check_git_fails_is_a_refusal(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture, ref_code: int
    ) -> None:
        # 1 means the ref is absent; anything else means git couldn't tell,
        # as when a signal kills it, which asyncio reports as a negative code.
        # The commit is named as a branch, whose name git doesn't look up as a
        # ref's on its own, as it would a name like the start of an object's.
        path = _checkout(tmp_path)
        git = _FakeGit(tmp_path, listed=_detached(path), ref_code=ref_code)

        with (
            patch("asyncio.create_subprocess_exec", new=git),
            caplog.at_level(logging.WARNING, logger="sprt_runner.worktree"),
            pytest.raises(WorktreeError, match="but git couldn't read its state"),
        ):
            await _create_worktree(tmp_path, "main", RunWorktrees())

        assert GIT_FAILURE in caplog.text

    @pytest.mark.asyncio
    async def test_commits_a_branch_holds_in_its_reflog_are_no_reason_to_refuse(
        self, tmp_path: Path
    ) -> None:
        path = _checkout(tmp_path)
        owned = RunWorktrees()
        git = _FakeGit(
            tmp_path, listed=_detached(path), reflog=f"{SHA}\n{OTHER_SHA}\n{OTHER_SHA}\n"
        )

        with patch("asyncio.create_subprocess_exec", new=git):
            result = await _create_worktree(tmp_path, "abc123", owned)

        assert result == path
        assert owned.reused == [path]
        assert git.calls[-1] == (
            *("rev-list", "--max-count=1", SHA, OTHER_SHA, "--not", EXCLUDE, "--all"),
        )

    @pytest.mark.asyncio
    async def test_the_commit_itself_is_looked_at_with_no_reflog(self, tmp_path: Path) -> None:
        # As where git keeps no reflogs: only HEAD itself would then hold it.
        path = _checkout(tmp_path)
        git = _FakeGit(tmp_path, listed=_detached(path), reflog="")

        with patch("asyncio.create_subprocess_exec", new=git):
            await _create_worktree(tmp_path, "abc123", RunWorktrees())

        assert git.calls[-1] == ("rev-list", "--max-count=1", SHA, "--not", EXCLUDE, "--all")

    @pytest.mark.parametrize(
        ("fake", "quoted"),
        [
            pytest.param(
                {"status": "?? draft.py\0"},
                (
                    "`git -C '{path}' switch -c <name>`",
                    "`git -C '{path}' reflog`",
                    "`git -C '{path}' rev-list --no-walk --reflog --single-worktree`",
                    "`git -C '{path}' for-each-ref refs/worktree/`",
                    "`git worktree remove '{path}'`",
                ),
                id="changes",
            ),
            pytest.param(
                {"listed": _listing(["worktree {path}", f"HEAD {SHA}", "detached", "locked"])},
                ("`git worktree unlock '{path}'`", "`git worktree remove '{path}'`"),
                id="locked",
            ),
            pytest.param(
                {"files": "S engines/x/b.py\n"},
                (
                    "`git -C '{path}' sparse-checkout disable`",
                    "`git -C '{path}' update-index --no-skip-worktree -- <file>...`",
                ),
                id="hidden",
            ),
            pytest.param(
                {"unreachable": f"{SHA}\n"},
                (
                    "`git -C '{path}' reflog`",
                    "`git -C '{path}' for-each-ref refs/worktree/`",
                    "`git worktree remove '{path}'`",
                ),
                id="held",
            ),
        ],
    )
    @pytest.mark.asyncio
    async def test_paths_in_the_advice_are_quoted_for_the_shell(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
        fake: dict[str, str],
        quoted: tuple[str, ...],
    ) -> None:
        repo = tmp_path / "my repo"
        path = _checkout(repo)
        settings = {"listed": _detached(path), **fake}
        settings["listed"] = settings["listed"].replace("{path}", str(path))
        git = _FakeGit(repo, **settings)  # type: ignore[arg-type]

        with (
            patch("asyncio.create_subprocess_exec", new=git),
            caplog.at_level(logging.WARNING, logger="sprt_runner.worktree"),
            pytest.raises(WorktreeError),
        ):
            await _create_worktree(repo, "abc123", RunWorktrees())

        assert [one for one in quoted if one.format(path=path) not in caplog.text] == []

    @pytest.mark.asyncio
    async def test_the_commits_its_own_refs_hold_are_looked_at_too(self, tmp_path: Path) -> None:
        # They go with it, as its HEAD does, even if HEAD never visited them.
        path = _checkout(tmp_path)
        own = "c" * 40
        git = _FakeGit(tmp_path, listed=_detached(path), own_refs=f"{own}\n{own}\n")

        with patch("asyncio.create_subprocess_exec", new=git):
            await _create_worktree(tmp_path, "abc123", RunWorktrees())

        assert git.calls[-1] == ("rev-list", "--max-count=1", SHA, own, "--not", EXCLUDE, "--all")

    @pytest.mark.asyncio
    async def test_a_git_file_naming_another_worktrees_git_directory_is_refused(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        # Every check would read that other worktree's state. The repository
        # keeps a git directory for each, either of which may hold commits.
        path = _checkout(tmp_path)
        other = tmp_path / ".git" / "worktrees" / "other"
        other.mkdir()
        (other / "gitdir").write_text(f"{tmp_path / 'other' / '.git'}\n")
        (tmp_path / "other").mkdir()
        (tmp_path / "other" / ".git").write_text(f"gitdir: {other}\n")
        (path / ".git").write_text(f"gitdir: {other}\n")
        git = _FakeGit(tmp_path, listed=_detached(path), git_dir=str(other))

        with (
            patch("asyncio.create_subprocess_exec", new=git),
            caplog.at_level(logging.WARNING, logger="sprt_runner.worktree"),
            pytest.raises(WorktreeError, match="but git can't open it"),
        ):
            await _create_worktree(tmp_path, "abc123", RunWorktrees())

        assert _advised(caplog.text, (*INSPECT, "reflog worktrees/other/HEAD`"), tmp_path)
        assert "repair" not in caplog.text
        assert not any("status" in call or call[0] == "ls-files" for call in git.calls)

    @pytest.mark.parametrize("old_directory", ["gone", "still-there"])
    @pytest.mark.asyncio
    async def test_a_worktree_moved_here_by_hand_is_left_to_be_looked_at(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture, old_directory: str
    ) -> None:
        # Its git directory still names where it was, and this path has a
        # git directory of its own. git worktree repair would point its .git
        # at this path's, leaving its own, and the commits only it holds, to a
        # prune; and moving it back fits only if the old directory is gone.
        path = _checkout(tmp_path)
        mine = tmp_path / ".git" / "worktrees" / "mine"
        mine.mkdir()
        (mine / "gitdir").write_text(f"{tmp_path / '.worktrees' / 'mine' / '.git'}\n")
        if old_directory == "still-there":
            (tmp_path / ".worktrees" / "mine").mkdir()
        (path / ".git").write_text(f"gitdir: {mine}\n")
        git = _FakeGit(tmp_path, listed=_detached(path), git_dir=str(mine))

        with (
            patch("asyncio.create_subprocess_exec", new=git),
            caplog.at_level(logging.WARNING, logger="sprt_runner.worktree"),
            pytest.raises(WorktreeError, match="but git can't open it"),
        ):
            await _create_worktree(tmp_path, "abc123", RunWorktrees())

        assert _advised(caplog.text, (*INSPECT, "reflog worktrees/mine/HEAD`"), tmp_path)
        assert "repair" not in caplog.text
        assert "move it back" not in caplog.text

    @pytest.mark.asyncio
    async def test_the_repositorys_own_git_directory_is_asked_of_git(self, tmp_path: Path) -> None:
        # As for a repository made with --separate-git-dir: its worktrees'
        # git directories aren't under its .git.
        path = _checkout(tmp_path)
        store = tmp_path / "store"
        git_dir = store / "worktrees" / WORKTREE_ID
        git_dir.mkdir(parents=True)
        (git_dir / "gitdir").write_text(f"{path / '.git'}\n")
        git = _FakeGit(
            tmp_path, listed=_detached(path), git_dir=str(git_dir), common_dir=str(store)
        )
        owned = RunWorktrees()

        with patch("asyncio.create_subprocess_exec", new=git):
            result = await _create_worktree(tmp_path, "abc123", owned)

        assert result == path
        assert owned.reused == [path]

    @pytest.mark.asyncio
    async def test_a_worktree_of_another_repository_is_refused(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        # Its git directory links back, but holds another repository's
        # state: its HEAD could be any commit.
        path = _checkout(tmp_path)
        shutil.rmtree(tmp_path / ".git" / "worktrees" / WORKTREE_ID)
        theirs = tmp_path / "theirs" / ".git" / "worktrees" / "x"
        theirs.mkdir(parents=True)
        (theirs / "gitdir").write_text(f"{path / '.git'}\n")
        (path / ".git").write_text(f"gitdir: {theirs}\n")
        git = _FakeGit(tmp_path, listed=_detached(path), git_dir=str(theirs))

        with (
            patch("asyncio.create_subprocess_exec", new=git),
            caplog.at_level(logging.WARNING, logger="sprt_runner.worktree"),
            pytest.raises(WorktreeError, match="but git can't open it"),
        ):
            await _create_worktree(tmp_path, "abc123", RunWorktrees())

        assert _advised(caplog.text, NONE_KEPT)
        assert "repair" not in caplog.text
        assert not any("status" in call or call[0] == "ls-files" for call in git.calls)

    @pytest.mark.asyncio
    async def test_a_git_file_git_cannot_read_is_left_to_be_looked_at(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        path = _checkout(tmp_path)
        git = _FakeGit(tmp_path, listed=_detached(path), failing="git-dir")

        with (
            patch("asyncio.create_subprocess_exec", new=git),
            caplog.at_level(logging.WARNING, logger="sprt_runner.worktree"),
            pytest.raises(WorktreeError, match="but git can't open it"),
        ):
            await _create_worktree(tmp_path, "abc123", RunWorktrees())

        assert _advised(caplog.text, INSPECT, tmp_path)
        assert GIT_FAILURE in caplog.text

    @pytest.mark.asyncio
    async def test_a_link_back_relative_to_the_git_directory_is_followed(
        self, tmp_path: Path
    ) -> None:
        # As git writes it with worktree.useRelativePaths.
        path = _checkout(tmp_path)
        git_dir = tmp_path / ".git" / "worktrees" / WORKTREE_ID
        (git_dir / "gitdir").write_text("../../../.worktrees/" + SHA + "/.git\n")
        owned = RunWorktrees()

        with patch(
            "asyncio.create_subprocess_exec", new=_FakeGit(tmp_path, listed=_detached(path))
        ):
            result = await _create_worktree(tmp_path, "abc123", owned)

        assert result == path
        assert owned.reused == [path]

    @pytest.mark.parametrize(
        "state_out",
        [
            pytest.param("", id="nothing"),
            pytest.param("/a\n/b\n/c\n", id="too-few"),
            pytest.param("/a\n/b\n/c\n/d\n/e\n", id="too-many"),
            pytest.param("/a\n/b\n/c\n/d", id="no-final-newline"),
            pytest.param("/a\n/b\n/c\n/d\npart", id="a-fragment-after-the-last"),
        ],
    )
    @pytest.mark.asyncio
    async def test_a_state_that_does_not_line_up_is_a_refusal(
        self, tmp_path: Path, state_out: str
    ) -> None:
        # As from a git directory whose path holds a newline.
        path = _checkout(tmp_path)
        git = _FakeGit(tmp_path, listed=_detached(path), state_out=state_out)

        with (
            patch("asyncio.create_subprocess_exec", new=git),
            pytest.raises(WorktreeError, match="but git couldn't read its state"),
        ):
            await _create_worktree(tmp_path, "abc123", RunWorktrees())

    @pytest.mark.parametrize(
        ("failing", "reason"),
        [
            pytest.param("list", "git couldn't list the repository's worktrees", id="list"),
            pytest.param("git-dir", "git can't open it", id="git-dir"),
            pytest.param("common-dir", "git couldn't read its state", id="common-dir"),
            pytest.param("state", "git couldn't read its state", id="state"),
            pytest.param("status", "git couldn't read its status", id="status"),
            pytest.param("files", "git couldn't read its files", id="files"),
            pytest.param("reflog", "git couldn't read its reflog", id="reflog"),
            pytest.param("refs", "git couldn't read its refs", id="refs"),
            pytest.param("rev-list", "git couldn't read its reflog", id="rev-list"),
        ],
    )
    @pytest.mark.asyncio
    async def test_a_git_failure_while_checking_is_a_refusal_that_keeps_gits_words_to_the_log(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture, failing: str, reason: str
    ) -> None:
        path = _checkout(tmp_path)
        owned = RunWorktrees()
        git = _FakeGit(
            tmp_path, listed=_detached(path), failing=failing, reflog=f"{SHA}\n{OTHER_SHA}\n"
        )

        with (
            patch("asyncio.create_subprocess_exec", new=git),
            caplog.at_level(logging.WARNING, logger="sprt_runner.worktree"),
            pytest.raises(WorktreeError) as caught,
        ):
            await _create_worktree(tmp_path, "abc123", owned)

        message = str(caught.value)
        assert message.startswith(f"{EXISTS}, but {reason}.")
        assert "/abs/repo" not in message
        assert GIT_FAILURE in caplog.text
        assert _owned(owned) == []
        assert (path / "work.txt").read_text() == "someone's work\n"

    @pytest.mark.asyncio
    async def test_a_symbolic_link_is_refused_without_following_it(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        target = tmp_path / "elsewhere"
        target.mkdir()
        (target / "work.txt").write_text("someone's work\n")
        path = tmp_path / ".worktrees" / SHA
        path.parent.mkdir()
        path.symlink_to(target)
        owned = RunWorktrees()
        git = _FakeGit(tmp_path)

        with (
            patch("asyncio.create_subprocess_exec", new=git),
            caplog.at_level(logging.WARNING, logger="sprt_runner.worktree"),
            pytest.raises(WorktreeError, match="it's a symbolic link"),
        ):
            await _create_worktree(tmp_path, "abc123", owned)

        assert _owned(owned) == []
        assert git.calls == [*RESOLVING]
        assert "delete the link itself, not what it leads to" in caplog.text
        assert (target / "work.txt").read_text() == "someone's work\n"

    @pytest.mark.asyncio
    async def test_a_dangling_symbolic_link_is_refused_too(self, tmp_path: Path) -> None:
        path = tmp_path / ".worktrees" / SHA
        path.parent.mkdir()
        path.symlink_to(tmp_path / "gone")
        git = _FakeGit(tmp_path)

        with (
            patch("asyncio.create_subprocess_exec", new=git),
            pytest.raises(WorktreeError, match="it's a symbolic link"),
        ):
            await _create_worktree(tmp_path, "abc123", RunWorktrees())

        assert git.calls == [*RESOLVING]
        assert path.is_symlink()


class TestWhatGitKeepsForAWorktree:
    """The advice for a worktree git can't use names the git directories git keeps for its path.

    git worktree prune deletes the git directory of a worktree git can't
    find, with any commit only its reflog holds. Where git worktree repair
    reconnects the worktree to the only one, which nothing else uses, the
    advice is to repair it.
    """

    @staticmethod
    async def _advice(tmp_path: Path, caplog: pytest.LogCaptureFixture, listed: str) -> str:
        """The log's line on the worktree at ``.worktrees/<SHA>``, which the run refused."""
        with (
            patch("asyncio.create_subprocess_exec", new=_FakeGit(tmp_path, listed=listed)),
            caplog.at_level(logging.WARNING, logger="sprt_runner.worktree"),
            pytest.raises(WorktreeError),
        ):
            await _create_worktree(tmp_path, "abc123", RunWorktrees())
        return next(line for line in caplog.text.splitlines() if "Not using" in line)

    @pytest.mark.asyncio
    async def test_a_worktree_moved_here_whose_git_directory_names_where_it_was_is_repaired(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        # Its .git file names its git directory, which names where it was.
        path = _checkout(tmp_path)
        was = tmp_path / "was" / SHA
        (tmp_path / ".git" / "worktrees" / WORKTREE_ID / "gitdir").write_text(f"{was}/.git\n")
        listed = _detached(was, SHA, "prunable gitdir file points to non-existent location")

        advice = await self._advice(tmp_path, caplog, listed)

        assert "git doesn't list it at this path" in advice
        assert f"reconnect it with `git -C {tmp_path} worktree repair {path}`" in advice
        assert f"git keeps its git directory as worktrees/{WORKTREE_ID}" in advice
        assert "Don't delete it, or run `git worktree prune`, before that" in advice

    @pytest.mark.asyncio
    async def test_a_worktree_of_a_repository_that_moved_is_repaired(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        # Both its .git file and its git directory name where they were. git
        # worktree repair finds the git directory by its name.
        path = _checkout(tmp_path)
        old = tmp_path / "old-place"
        (path / ".git").write_text(f"gitdir: {old}/.git/worktrees/{WORKTREE_ID}\n")
        (tmp_path / ".git" / "worktrees" / WORKTREE_ID / "gitdir").write_text(
            f"{old}/.worktrees/{SHA}/.git\n"
        )
        listed = _detached(old / ".worktrees" / SHA, SHA, "prunable gitdir file points away")

        advice = await self._advice(tmp_path, caplog, listed)

        assert f"reconnect it with `git -C {tmp_path} worktree repair {path}`" in advice
        assert f"worktrees/{WORKTREE_ID}" in advice

    @pytest.mark.asyncio
    async def test_a_copy_of_a_worktree_is_not_repaired(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        # Its git directory names the worktree it's a copy of, which is still
        # there: repair would take that git directory from it.
        _checkout(tmp_path)
        original = tmp_path / "original"
        original.mkdir()
        (original / ".git").write_text(f"gitdir: {tmp_path / '.git' / 'worktrees' / WORKTREE_ID}\n")
        (tmp_path / ".git" / "worktrees" / WORKTREE_ID / "gitdir").write_text(f"{original}/.git\n")
        listed = _detached(original, SHA)

        advice = await self._advice(tmp_path, caplog, listed)

        assert "repair" not in advice
        assert _advised(advice, INSPECT, tmp_path)

    @pytest.mark.asyncio
    async def test_each_git_directory_kept_for_a_path_git_lists_twice_is_named(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        path = _checkout(tmp_path)
        twice = tmp_path / ".git" / "worktrees" / "twice"
        twice.mkdir()
        (twice / "gitdir").write_text(f"{path}/.git\n")
        listed = _listing(
            [f"worktree {path}", f"HEAD {SHA}", "detached"],
            [f"worktree {path}", f"HEAD {OTHER_SHA}", "detached"],
        )

        advice = await self._advice(tmp_path, caplog, listed)

        assert "git lists more than one worktree at this path" in advice
        assert NO_PRUNE in advice
        assert f"`git -C {tmp_path} reflog worktrees/{WORKTREE_ID}/HEAD`" in advice
        assert f"`git -C {tmp_path} reflog worktrees/twice/HEAD`" in advice
        assert "list the commits its HEAD visited" in advice
        # git can't open the second, whose HEAD and commondir files are gone;
        # the first is mended in neither.
        assert (
            f"git won't open {twice} while its commondir file, which names the repository's git "
            f"directory, is damaged or gone: `echo ../.. > {twice}/commondir` mends it."
        ) in advice
        assert (
            f"git won't open {twice} while its HEAD file is damaged: `echo 'ref: "
            f"refs/heads/.invalid' > {twice}/HEAD` mends it"
        ) in advice
        assert f"git won't open {tmp_path / '.git' / 'worktrees' / WORKTREE_ID} " not in advice
        assert (
            f"`git -C {tmp_path} worktree remove {path}`, run once for each of the 2 worktrees "
            "git lists there"
        ) in advice
        assert "repair" not in advice

    @pytest.mark.asyncio
    async def test_a_lock_on_either_of_two_registrations_at_its_path_is_cleared_where_it_is(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        # git worktree unlock on the path reaches only the first git lists
        # there, and git worktree remove then refuses the second while it's
        # locked. The lock is a file in its git directory.
        path = _checkout(tmp_path)
        twice = tmp_path / ".git" / "worktrees" / "twice"
        twice.mkdir()
        (twice / "gitdir").write_text(f"{path}/.git\n")
        (twice / "locked").write_text("on a drive\n")
        listed = _listing(
            [f"worktree {path}", f"HEAD {SHA}", "detached"],
            [f"worktree {path}", f"HEAD {OTHER_SHA}", "detached", "locked on a drive"],
        )

        advice = await self._advice(tmp_path, caplog, listed)

        assert (
            f"`git -C {tmp_path} worktree remove {path}`, run once for each of the 2 worktrees git "
            "lists there, deletes the git directories git keeps for this path, and nothing else: "
            "git keeps one of them locked, as for a worktree on a drive that isn't always there, "
            "and `git worktree unlock` on this path reaches only the first git lists, so if no "
            f"one needs it, `rm {twice / 'locked'}` first"
        ) in advice

    @pytest.mark.asyncio
    async def test_a_lock_on_a_git_directory_kept_for_another_path_is_not_cleared(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        # Another checkout's worktree at <elsewhere>/<sha>, on a drive that
        # isn't plugged in, and locked for it, is kept for this path too, by
        # its name: deleting its lock would let a prune delete it, and the
        # commits only it holds. Neither registration at this path is locked.
        path = _checkout(tmp_path)
        twice = tmp_path / ".git" / "worktrees" / "twice"
        twice.mkdir()
        (twice / "gitdir").write_text(f"{path}/.git\n")
        usb = tmp_path / ".git" / "worktrees" / "usb"
        usb.mkdir()
        (usb / "gitdir").write_text(f"{tmp_path / 'usb' / SHA}/.git\n")
        (usb / "locked").write_text("on a drive that isn't plugged in\n")
        listed = _listing(
            [f"worktree {path}", f"HEAD {SHA}", "detached"],
            [f"worktree {path}", f"HEAD {OTHER_SHA}", "detached"],
        )

        advice = await self._advice(tmp_path, caplog, listed)

        assert "reflog worktrees/usb/HEAD" in advice
        assert "locked" not in advice.split("Then delete it")[1]

    @pytest.mark.asyncio
    async def test_only_the_locks_registered_at_its_path_are_cleared(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        # The second registration at this path is locked, and so is another
        # checkout's worktree on a drive that isn't plugged in, kept for this
        # path by its name: only the first lock is this path's to clear.
        path = _checkout(tmp_path)
        twice = tmp_path / ".git" / "worktrees" / "twice"
        twice.mkdir()
        (twice / "gitdir").write_text(f"{path}/.git\n")
        (twice / "locked").write_text("mine\n")
        usb = tmp_path / ".git" / "worktrees" / "usb"
        usb.mkdir()
        (usb / "gitdir").write_text(f"{tmp_path / 'usb' / SHA}/.git\n")
        (usb / "locked").write_text("on a drive that isn't plugged in\n")
        listed = _listing(
            [f"worktree {path}", f"HEAD {SHA}", "detached"],
            [f"worktree {path}", f"HEAD {OTHER_SHA}", "detached", "locked mine"],
        )

        advice = await self._advice(tmp_path, caplog, listed)

        assert f"so if no one needs it, `rm {twice / 'locked'}` first" in advice
        assert f"{usb / 'locked'}" not in advice

    @pytest.mark.asyncio
    async def test_a_repository_of_its_own_in_it_is_named_before_it_is_deleted(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        # Its .git is a directory, as when a clone was put in its place:
        # deleting the worktree's directory would take that repository's
        # commits with it.
        path = _checkout(tmp_path)
        (path / ".git").unlink()
        (path / ".git").mkdir()
        listed = _detached(path, SHA)

        advice = await self._advice(tmp_path, caplog, listed)

        assert "git can't open it" in advice
        assert (
            "look at it by hand, since git can't use it as it is. Its .git is a directory, a "
            "repository of its own, whose branches and reflogs go with it: keep any commit you "
            "want from them first. Before you delete it, keep any commit"
        ) in advice

    @pytest.mark.asyncio
    async def test_the_git_directory_kept_for_a_worktree_with_no_git_file_is_named(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        # Its git directory is all that's left of it to git. git worktree
        # remove refuses it until the directory is gone, and then deletes
        # that git directory alone, where a prune would delete every one
        # whose worktree git can't find, as one that's on a drive that isn't
        # there, or that another view of the checkout repaired.
        path = _checkout(tmp_path)
        (path / ".git").unlink()
        listed = _detached(path, SHA, "prunable gitdir file points to non-existent location")

        advice = await self._advice(tmp_path, caplog, listed)

        assert "git can't open it" in advice
        assert _advised(advice, (*INSPECT, CLEARED.format(repo=tmp_path, path=path)), tmp_path)
        assert advice.index(KEEP_FIRST) < advice.index("Then delete it")
        assert "unlock" not in advice
        assert "repair" not in advice

    @pytest.mark.asyncio
    async def test_a_locked_one_is_unlocked_first(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        # As for a worktree on a drive that isn't always there, which git
        # worktree remove refuses until it's unlocked. git keeps the lock in
        # its git directory, whatever its listing says.
        path = _checkout(tmp_path)
        (path / ".git").unlink()
        (tmp_path / ".git" / "worktrees" / WORKTREE_ID / "locked").write_text("on a drive\n")
        listed = _detached(path, SHA)

        advice = await self._advice(tmp_path, caplog, listed)

        cleared = CLEARED.format(repo=tmp_path, path=path)
        assert f"{cleared}: {UNLOCK.format(repo=tmp_path, path=path)}" in advice

    @pytest.mark.asyncio
    async def test_a_directory_git_keeps_a_git_directory_for_from_before_a_move_is_looked_at(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        # With no .git file left, git lists it nowhere, but the git directory
        # git kept for a directory of its name, where the repository was,
        # may hold commits. Nothing is registered at this path to remove.
        path = _checkout(tmp_path)
        (path / ".git").unlink()
        (tmp_path / ".git" / "worktrees" / WORKTREE_ID / "gitdir").write_text(
            f"{tmp_path / 'old-place' / '.worktrees' / SHA}/.git\n"
        )

        advice = await self._advice(tmp_path, caplog, "")

        assert "git doesn't list it at this path" in advice
        assert _advised(advice, (*INSPECT, NOT_LISTED), tmp_path)
        assert "worktree remove" not in advice

    @pytest.mark.asyncio
    async def test_its_own_refs_are_listed_from_its_git_directory(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        # They go with it: git worktree remove deletes the git directory that
        # holds them, and git for-each-ref run in the repository doesn't list
        # another worktree's.
        path = _checkout(tmp_path)
        (path / ".git").unlink()
        listed = _detached(path, SHA)

        advice = await self._advice(tmp_path, caplog, listed)

        git_dir = tmp_path / ".git" / "worktrees" / WORKTREE_ID
        assert (
            f"`git -C {tmp_path} reflog worktrees/{WORKTREE_ID}/HEAD` and "
            f"`git --git-dir={git_dir} for-each-ref refs/worktree/ refs/bisect/ refs/rewritten/` "
            "list the commits its HEAD visited and those its own refs hold, which go with it. "
            "Where the repository keeps its refs as files, a git directory's own refs are also the "
            "files under its refs/, and its HEAD's reflog is its logs/HEAD. `git branch <name> "
            "<commit>` keeps one."
        ) in advice

    @pytest.mark.parametrize(
        ("head", "damaged"),
        [
            pytest.param(f"{SHA}\n", False, id="detached"),
            pytest.param("ref: refs/heads/main\n", False, id="on-a-branch"),
            pytest.param("ref:refs/heads/main", False, id="no-space"),
            pytest.param("ref: refs/heads/.invalid\n", False, id="a-reftable-repositorys"),
            pytest.param(f"{'c' * 64}\n", False, id="sha-256"),
            pytest.param("damaged\n", True, id="damaged"),
            pytest.param("", True, id="empty"),
            pytest.param("ref: heads/main\n", True, id="outside-refs"),
            pytest.param(f"{SHA[:39]}\n", True, id="too-short"),
            pytest.param(None, True, id="gone"),
        ],
    )
    @pytest.mark.asyncio
    async def test_a_head_file_is_mended_only_where_git_will_not_read_it(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture, head: str | None, damaged: bool
    ) -> None:
        # A HEAD file git reads holds where the worktree is, or names its
        # branch: written over, that's lost, and git still can't open the
        # git directory if something else is wrong.
        path = _checkout(tmp_path)
        (path / ".git").unlink()
        git_dir = tmp_path / ".git" / "worktrees" / WORKTREE_ID
        if head is None:
            (git_dir / "HEAD").unlink()
        else:
            (git_dir / "HEAD").write_text(head)

        advice = await self._advice(tmp_path, caplog, _detached(path, SHA))

        mend = (
            f"git won't open {git_dir} while its HEAD file is damaged: `echo 'ref: "
            f"refs/heads/.invalid' > {git_dir}/HEAD` mends it, whichever way the repository "
            f"keeps its refs, and then `git --git-dir={git_dir} rev-list --no-walk --reflog "
            "--single-worktree` lists the commits in every reflog it sees, its HEAD's among them."
        )
        assert (mend in advice) is damaged
        assert "its commondir file" not in advice

    @pytest.mark.asyncio
    async def test_a_head_file_that_links_into_refs_is_not_mended(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        # As git once wrote HEAD, and still reads it.
        path = _checkout(tmp_path)
        (path / ".git").unlink()
        git_dir = tmp_path / ".git" / "worktrees" / WORKTREE_ID
        (git_dir / "HEAD").unlink()
        (git_dir / "HEAD").symlink_to("refs/heads/main")

        advice = await self._advice(tmp_path, caplog, _detached(path, SHA))

        assert "refs/heads/.invalid" not in advice

    @pytest.mark.parametrize(
        ("commondir", "damaged"),
        [
            pytest.param("../..\n", False, id="as-git-writes-it"),
            pytest.param("../..\r\n", False, id="a-crlf"),
            pytest.param(None, True, id="gone"),
            pytest.param("", True, id="empty"),
            pytest.param("garbage\n", True, id="garbage"),
            pytest.param("..\n", True, id="another-directory"),
        ],
    )
    @pytest.mark.asyncio
    async def test_a_commondir_file_is_mended_only_where_it_names_no_repository(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
        commondir: str | None,
        damaged: bool,
    ) -> None:
        # git looks for objects and refs where it points, and without it in
        # the git directory itself, which has neither. Its HEAD is fine.
        path = _checkout(tmp_path)
        (path / ".git").unlink()
        git_dir = tmp_path / ".git" / "worktrees" / WORKTREE_ID
        if commondir is None:
            (git_dir / "commondir").unlink()
        else:
            (git_dir / "commondir").write_text(commondir)

        advice = await self._advice(tmp_path, caplog, _detached(path, SHA))

        mend = (
            f"git won't open {git_dir} while its commondir file, which names the repository's "
            f"git directory, is damaged or gone: `echo ../.. > {git_dir}/commondir` mends it."
        )
        assert (mend in advice) is damaged
        assert "refs/heads/.invalid" not in advice

    @pytest.mark.asyncio
    async def test_an_absolute_commondir_naming_the_repository_is_not_mended(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        path = _checkout(tmp_path)
        (path / ".git").unlink()
        git_dir = tmp_path / ".git" / "worktrees" / WORKTREE_ID
        (git_dir / "commondir").write_text(f"{tmp_path / '.git'}\n")

        advice = await self._advice(tmp_path, caplog, _detached(path, SHA))

        assert "its commondir file" not in advice

    @pytest.mark.asyncio
    async def test_a_path_git_lists_nothing_at_needs_no_unlock(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        # The lock is on a git directory registered elsewhere, which git
        # worktree remove on this path doesn't touch.
        path = _checkout(tmp_path)
        (path / ".git").unlink()
        git_dir = tmp_path / ".git" / "worktrees" / WORKTREE_ID
        (git_dir / "gitdir").write_text(f"{tmp_path / 'old-place' / '.worktrees' / SHA}/.git\n")
        (git_dir / "locked").write_text("on a drive\n")

        advice = await self._advice(tmp_path, caplog, "")

        assert NOT_LISTED in advice
        assert "unlock" not in advice

    @pytest.mark.asyncio
    async def test_a_git_directory_named_for_the_shell_is_quoted(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        # git keeps quotes, $(...) and ; in the names it gives them, which a
        # pasted command would otherwise run.
        path = _checkout(tmp_path)
        (path / ".git").unlink()
        odd = tmp_path / ".git" / "worktrees" / "x$(touch y);'"
        odd.mkdir()
        (odd / "gitdir").write_text(f"{path}/.git\n")
        listed = _detached(path, SHA)

        advice = await self._advice(tmp_path, caplog, listed)

        assert f"`git -C {tmp_path} reflog 'worktrees/x$(touch y);'\"'\"'/HEAD'`" in advice

    @pytest.mark.asyncio
    async def test_a_repository_that_keeps_none_says_to_keep_commits_before_deleting(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        # Its .git names another repository's git directory, which holds its
        # HEAD and reflog, and which a prune there would delete.
        path = _checkout(tmp_path)
        shutil.rmtree(tmp_path / ".git" / "worktrees")
        (path / ".git").write_text(f"gitdir: {tmp_path / 'theirs' / '.git' / 'worktrees' / 'x'}\n")

        advice = await self._advice(tmp_path, caplog, "")

        assert advice.endswith(
            "this repository keeps no git directory for it, but its .git file, if it has one, may "
            "name another repository's, whose reflog lists the commits its HEAD visited. Keep any "
            "you want before you delete it, and don't run `git worktree prune` there to clear "
            "it: it deletes the git directory of every worktree git can't find, with its HEAD, "
            "reflog and refs"
        )


class TestWhatGitCannotRead:
    """When git fails while checking a worktree, the advice is to let it say why, and touch nothing.

    Deleted or pruned before git can read it, the worktree could take a
    commit only its reflog holds with it.
    """

    @pytest.mark.asyncio
    async def test_the_advice_is_to_wait_for_git(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        path = _checkout(tmp_path)
        git = _FakeGit(tmp_path, listed=_detached(path), failing="status")

        with (
            patch("asyncio.create_subprocess_exec", new=git),
            caplog.at_level(logging.WARNING, logger="sprt_runner.worktree"),
            pytest.raises(WorktreeError, match="git couldn't read its status"),
        ):
            await _create_worktree(tmp_path, "abc123", RunWorktrees())

        line = next(line for line in caplog.text.splitlines() if "Not using" in line)
        assert line.endswith(
            "To clear it, git's message above says what's wrong. Once git can read it, the next "
            "run checks it again. Don't delete it, or run `git worktree prune`, before that: "
            "either can lose a commit only its reflog holds"
        )


class TestIgnoredFilesInTheAdvice:
    """Every advice to remove a worktree names the ignored files outside the engines' directories.

    git worktree remove deletes them without a word, as it does the ignored
    build output it's for.
    """

    @pytest.mark.parametrize(
        ("listed", "status", "reason"),
        [
            pytest.param(["locked mine"], "", "it's locked", id="locked"),
            pytest.param(["branch"], "", "it has branch mine checked out", id="branch"),
            pytest.param(["elsewhere"], "", "it is at", id="another-commit"),
            pytest.param([], "?? draft.py\0", "it has uncommitted changes", id="changes"),
        ],
    )
    @pytest.mark.asyncio
    async def test_they_are_named_whatever_else_is_there(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
        listed: list[str],
        status: str,
        reason: str,
    ) -> None:
        path = _checkout(tmp_path)
        (path / "engines.json").write_text(_registry("engines/x"))
        fields = [f"worktree {path}", f"HEAD {OTHER_SHA if listed == ['elsewhere'] else SHA}"]
        if listed == ["branch"]:
            fields.append("branch refs/heads/mine")
        else:
            fields += ["detached", *(f for f in listed if f != "elsewhere")]
        git = _FakeGit(
            tmp_path,
            listed=_listing(fields),
            status=f"{status}!! engines/x/build/\0!! .env\0!! local_docs/\0",
        )

        with (
            patch("asyncio.create_subprocess_exec", new=git),
            caplog.at_level(logging.WARNING, logger="sprt_runner.worktree"),
            pytest.raises(WorktreeError, match=reason),
        ):
            await _create_worktree(tmp_path, "abc123", RunWorktrees())

        # Before the command it warns of.
        assert (
            "those its own refs hold. Removing it also deletes the ignored files it holds outside "
            "the engines' directories (.env, local_docs/), so move out any you want to keep "
            "first. Then remove it with `git worktree remove"
        ) in caplog.text


class TestOlderGit:
    """git before 2.36 can't list worktrees with -z: the runner lists them without."""

    @pytest.mark.asyncio
    async def test_a_clean_checkout_is_still_reused(self, tmp_path: Path) -> None:
        path = _checkout(tmp_path)
        owned = RunWorktrees()
        git = _FakeGit(tmp_path, listed=_detached(path), list_z_code=129)

        with patch("asyncio.create_subprocess_exec", new=git):
            result = await _create_worktree(tmp_path, "abc123", owned)

        assert result == path
        assert owned.reused == [path]
        listing = len(RESOLVING)
        assert git.calls[listing : listing + 2] == [
            ("worktree", "list", "--porcelain", "-z"),
            ("worktree", "list", "--porcelain"),
        ]

    @pytest.mark.asyncio
    async def test_a_lock_is_read_where_git_keeps_it(self, tmp_path: Path) -> None:
        # git before 2.31 lists neither locks nor what it would prune, as
        # this listing doesn't: git keeps a lock as a file in the
        # worktree's git directory.
        path = _checkout(tmp_path)
        (tmp_path / ".git" / "worktrees" / WORKTREE_ID / "locked").write_text("mine\n")
        owned = RunWorktrees()
        git = _FakeGit(tmp_path, listed=_detached(path), list_z_code=129)

        with (
            patch("asyncio.create_subprocess_exec", new=git),
            pytest.raises(WorktreeError, match="but it's locked"),
        ):
            await _create_worktree(tmp_path, "abc123", owned)

        assert owned.reused == []

    @pytest.mark.asyncio
    async def test_any_other_failure_is_a_refusal(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        _checkout(tmp_path)
        git = _FakeGit(tmp_path, list_z_code=128)

        with (
            patch("asyncio.create_subprocess_exec", new=git),
            caplog.at_level(logging.WARNING, logger="sprt_runner.worktree"),
            pytest.raises(WorktreeError, match="git couldn't list the repository's worktrees"),
        ):
            await _create_worktree(tmp_path, "abc123", RunWorktrees())

        assert ("worktree", "list", "--porcelain") not in git.calls
        assert "git worktree list failed (exit 128)" in caplog.text


class TestAPathGitStillHasRegistered:
    """A ``.worktrees/<sha>`` whose directory is gone, but which git still has registered.

    git worktree add refuses it, and advises pruning it, which would delete
    the git directory git keeps for it, with any commit only its reflog holds.
    """

    @pytest.mark.asyncio
    async def test_its_git_directory_is_named_with_how_to_keep_its_commits(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        path = _checkout(tmp_path)
        shutil.rmtree(path)
        owned = RunWorktrees()
        git = _FakeGit(tmp_path, add_code=128, owned=owned)

        with (
            patch("asyncio.create_subprocess_exec", new=git),
            caplog.at_level(logging.WARNING, logger="sprt_runner.worktree"),
            pytest.raises(WorktreeError) as caught,
        ):
            await _create_worktree(tmp_path, "abc123", owned)

        assert str(caught.value) == (
            f"the worktree directory for commit {SHA} is gone, but git still has it registered: "
            "the runner's log says where it was and how to clear it"
        )
        git_dir = tmp_path / ".git" / "worktrees" / WORKTREE_ID
        assert (
            f"`git -C {tmp_path} reflog worktrees/{WORKTREE_ID}/HEAD` and "
            f"`git --git-dir={git_dir} for-each-ref refs/worktree/ refs/bisect/ refs/rewritten/` "
            "list the commits its HEAD visited and those its own refs hold, which go with it"
        ) in caplog.text
        # git worktree prune would delete what git keeps for every worktree
        # whose directory is gone, not only this one.
        assert (
            f"Then `git -C {tmp_path} worktree remove {path}` deletes what git keeps for it, and "
            "nothing else"
        ) in caplog.text
        assert "worktree prune" not in caplog.text
        assert "unlock" not in caplog.text
        # Nothing was made, so the cleanup finds nothing there.
        assert not path.exists()

    @pytest.mark.asyncio
    async def test_a_locked_one_is_unlocked_first(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        # As for a worktree on a drive that isn't always there: git worktree
        # remove refuses it until it's unlocked.
        path = _checkout(tmp_path)
        shutil.rmtree(path)
        (tmp_path / ".git" / "worktrees" / WORKTREE_ID / "locked").write_text("on a drive\n")
        git = _FakeGit(tmp_path, add_code=128)

        with (
            patch("asyncio.create_subprocess_exec", new=git),
            caplog.at_level(logging.WARNING, logger="sprt_runner.worktree"),
            pytest.raises(WorktreeError),
        ):
            await _create_worktree(tmp_path, "abc123", RunWorktrees())

        assert (
            f"Then `git -C {tmp_path} worktree remove {path}` deletes what git keeps for it, and "
            "nothing else: git keeps it locked, as for a worktree on a drive that isn't always "
            f"there, so if no one needs it, `git -C {tmp_path} worktree unlock {path}` first"
        ) in caplog.text

    @pytest.mark.asyncio
    async def test_a_worktree_git_made_before_failing_is_not_called_gone(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        # As when a post-checkout hook fails: git keeps the worktree, and
        # exits 1. The run removes it at its end, as one it made.
        owned = RunWorktrees()
        git = _FakeGit(tmp_path, add_code=1, add_leaves=True, owned=owned)

        with (
            patch("asyncio.create_subprocess_exec", new=git),
            caplog.at_level(logging.WARNING, logger="sprt_runner.worktree"),
            pytest.raises(WorktreeError) as caught,
        ):
            await _create_worktree(tmp_path, "abc123", owned)

        assert str(caught.value) == (
            f"git couldn't check out commit {SHA}: the runner's log has its reason"
        )
        assert owned.made == [tmp_path / ".worktrees" / SHA]
        assert owned.added == []
        assert owned.added == []


# Before git begins deleting, what git has yet to remove reads as a clean
# checkout; once it has begun, the files it deleted read as changes, and the
# build output the deleted .gitignore hid as untracked files.
_REMOVAL_STAGES = [
    pytest.param("", id="not-begun"),
    pytest.param(" D .gitignore\0 D engines/x/engine.py\0?? engines/x/build/0\0", id="begun"),
]


class TestAWorktreeGitIsRemoving:
    """A ``.worktrees/<sha>`` git is removing, for another run, is no one's work, and isn't reused.

    A run that stops waiting for its removals, or ends, leaves git to remove
    the worktree, and holds the worktree's git directory locked until git is
    done. A run at that commit meanwhile is refused, saying so: what git has
    deleted would read as changes, and the advice for those, followed once
    git has deleted the worktree's .git, would act on the repository around
    it. Nor is what git hasn't deleted yet reused, for git to delete under
    the run. Only the git directory registered at the path counts.
    """

    @staticmethod
    def _git_dir(tmp_path: Path) -> Path:
        return tmp_path / ".git" / "worktrees" / WORKTREE_ID

    @pytest.mark.parametrize("status", _REMOVAL_STAGES)
    @pytest.mark.asyncio
    async def test_it_is_refused_saying_so_before_it_is_checked(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture, status: str
    ) -> None:
        path = _checkout(tmp_path)
        git_dir = self._git_dir(tmp_path)
        held = _hold(git_dir)
        owned = RunWorktrees()
        git = _FakeGit(tmp_path, listed=_detached(path), status=status)

        try:
            with (
                patch("asyncio.create_subprocess_exec", new=git),
                caplog.at_level(logging.WARNING, logger="sprt_runner.worktree"),
                pytest.raises(WorktreeError) as caught,
            ):
                await _create_worktree(tmp_path, "abc123", owned)
        finally:
            os.close(held)

        assert str(caught.value) == UNDER_WAY
        assert git.calls == [
            *RESOLVING,
            ("worktree", "list", "--porcelain", "-z"),
            ("rev-parse", "--git-common-dir"),
        ]
        assert _owned(owned) == []
        assert (
            f"Not using {path}: git is still removing it, for another run. To clear it, wait "
            "until git is done: unless git refuses, it's gone then, and a run at this commit "
            f"checks it out afresh. Until then its git directory, {git_dir}, is locked: "
            f"`lsof {shlex.quote(str(git_dir))}` names what holds it"
        ) in caplog.text
        assert "switch -c" not in caplog.text
        assert (path / "work.txt").read_text() == "someone's work\n"

    @pytest.mark.asyncio
    async def test_one_whose_git_file_git_has_deleted_is_refused_saying_so(
        self, tmp_path: Path
    ) -> None:
        # git deletes the worktree's files in no set order, its .git among
        # them: the git directory whose gitdir file names the path is still
        # held locked.
        path = _checkout(tmp_path)
        (path / ".git").unlink()
        held = _hold(self._git_dir(tmp_path))
        owned = RunWorktrees()
        git = _FakeGit(tmp_path, listed=_detached(path))

        try:
            with (
                patch("asyncio.create_subprocess_exec", new=git),
                pytest.raises(WorktreeError) as caught,
            ):
                await _create_worktree(tmp_path, "abc123", owned)
        finally:
            os.close(held)

        assert str(caught.value) == UNDER_WAY
        assert _owned(owned) == []

    @pytest.mark.parametrize("status", _REMOVAL_STAGES)
    @pytest.mark.asyncio
    async def test_a_removal_that_begins_while_it_is_checked_is_not_taken_for_its_state(
        self, tmp_path: Path, status: str
    ) -> None:
        # The lock is looked for again once the checks are done.
        path = _checkout(tmp_path)
        git_dir = self._git_dir(tmp_path)
        held: list[int] = []
        owned = RunWorktrees()
        git = _FakeGit(
            tmp_path,
            listed=_detached(path),
            status=status,
            on_status=lambda: held.append(_hold(git_dir)),
        )

        try:
            with (
                patch("asyncio.create_subprocess_exec", new=git),
                pytest.raises(WorktreeError) as caught,
            ):
                await _create_worktree(tmp_path, "abc123", owned)
        finally:
            for fd in held:
                os.close(fd)

        assert str(caught.value) == UNDER_WAY
        assert _owned(owned) == []

    @pytest.mark.asyncio
    async def test_another_run_looking_at_it_at_the_same_moment_counts_for_nothing(
        self, tmp_path: Path
    ) -> None:
        # Another run at that commit, checking it as this one does, holds it
        # shared: neither refuses the other.
        path = _checkout(tmp_path)
        held = _hold(self._git_dir(tmp_path), fcntl.LOCK_SH)
        owned = RunWorktrees()
        git = _FakeGit(tmp_path, listed=_detached(path))

        try:
            with patch("asyncio.create_subprocess_exec", new=git):
                result = await _create_worktree(tmp_path, "abc123", owned)
        finally:
            os.close(held)

        assert result == path
        assert owned.reused == [path]

    @pytest.mark.parametrize("failing", ["opening", "locking"])
    @pytest.mark.asyncio
    async def test_one_whose_lock_cant_be_looked_at_counts_for_nothing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failing: str
    ) -> None:
        # As one that can't be read, or on a file system without locks,
        # where no removal could have locked it either.
        path = _checkout(tmp_path)
        if failing == "opening":
            _cannot_open(monkeypatch, self._git_dir(tmp_path))
        else:
            _cannot_lock(monkeypatch)
        owned = RunWorktrees()
        git = _FakeGit(tmp_path, listed=_detached(path))

        with patch("asyncio.create_subprocess_exec", new=git):
            result = await _create_worktree(tmp_path, "abc123", owned)

        assert result == path
        assert owned.reused == [path]

    @pytest.mark.asyncio
    async def test_one_kept_for_a_directory_of_the_same_name_elsewhere_counts_for_nothing(
        self, tmp_path: Path
    ) -> None:
        # As another checkout of the repository, which shares its git
        # directories, whose git is removing its own .worktrees/<sha>.
        path = _checkout(tmp_path)
        elsewhere = tmp_path / ".git" / "worktrees" / SHA
        elsewhere.mkdir()
        other = tmp_path / "other-checkout" / ".worktrees" / SHA / ".git"
        (elsewhere / "gitdir").write_text(f"{other}\n")
        held = _hold(elsewhere)
        owned = RunWorktrees()
        git = _FakeGit(tmp_path, listed=_detached(path))

        try:
            with patch("asyncio.create_subprocess_exec", new=git):
                await _create_worktree(tmp_path, "abc123", owned)
        finally:
            os.close(held)

        assert owned.reused == [path]

    @pytest.mark.asyncio
    async def test_a_registration_naming_what_no_path_can_be_counts_for_nothing(
        self, tmp_path: Path
    ) -> None:
        # A NUL in another git directory's gitdir file, which no path can
        # hold: neither the look for a removal nor the rest of the check
        # stops on it.
        path = _checkout(tmp_path)
        garbled = tmp_path / ".git" / "worktrees" / "garbled"
        garbled.mkdir()
        (garbled / "gitdir").write_text("/no\0where/.git\n")
        owned = RunWorktrees()
        git = _FakeGit(tmp_path, listed=_detached(path))

        with patch("asyncio.create_subprocess_exec", new=git):
            result = await _create_worktree(tmp_path, "abc123", owned)

        assert result == path
        assert owned.reused == [path]

    @pytest.mark.asyncio
    async def test_one_whose_directory_git_has_deleted_is_refused_saying_so(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        # git deletes a worktree's files, then its git directory: in between,
        # git worktree add refuses the path, which git still has registered.
        path = _checkout(tmp_path)
        shutil.rmtree(path)
        held = _hold(self._git_dir(tmp_path))
        owned = RunWorktrees()
        git = _FakeGit(tmp_path, add_code=128, owned=owned)

        try:
            with (
                patch("asyncio.create_subprocess_exec", new=git),
                caplog.at_level(logging.WARNING, logger="sprt_runner.worktree"),
                pytest.raises(WorktreeError) as caught,
            ):
                await _create_worktree(tmp_path, "abc123", owned)
        finally:
            os.close(held)

        assert str(caught.value) == UNDER_WAY
        assert f"Not using {path}: git is still removing it, for another run" in caplog.text
        assert "keep any commit you want" not in caplog.text

    @pytest.mark.asyncio
    async def test_once_its_directory_is_gone_one_kept_elsewhere_still_counts_for_nothing(
        self, tmp_path: Path
    ) -> None:
        # git worktree add fails here, where git still has the path
        # registered, while another checkout's git removes its own
        # .worktrees/<sha>: that removal isn't this path's.
        path = _checkout(tmp_path)
        shutil.rmtree(path)
        elsewhere = tmp_path / ".git" / "worktrees" / SHA
        elsewhere.mkdir()
        other = tmp_path / "other-checkout" / ".worktrees" / SHA / ".git"
        (elsewhere / "gitdir").write_text(f"{other}\n")
        held = _hold(elsewhere)
        git = _FakeGit(tmp_path, add_code=128)

        try:
            with (
                patch("asyncio.create_subprocess_exec", new=git),
                pytest.raises(WorktreeError) as caught,
            ):
                await _create_worktree(tmp_path, "abc123", RunWorktrees())
        finally:
            os.close(held)

        assert str(caught.value) == (
            f"the worktree directory for commit {SHA} is gone, but git still has it registered: "
            "the runner's log says where it was and how to clear it"
        )

    @pytest.mark.asyncio
    async def test_a_reused_one_git_is_removing_for_another_run_is_left_to_git(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        # Two runs reused it, and the other's git is removing it.
        path = _checkout(tmp_path)
        held = _hold(self._git_dir(tmp_path))
        removal = _Removal()
        monkeypatch.setattr(_worktree_mod, "_run_to_its_end", removal)
        git = _FakeGit(tmp_path, listed=_detached(path))

        try:
            with (
                patch("asyncio.create_subprocess_exec", new=git),
                caplog.at_level(logging.INFO, logger="sprt_runner.worktree"),
            ):
                await remove_worktrees(RunWorktrees(reused=[path]), repo_root=tmp_path)
        finally:
            os.close(held)

        assert removal.calls == []
        assert (
            f"Leaving {path}, which this run reused, to git, which is removing it for another run"
        ) in caplog.text


# A process id no system hands out, so that nothing real is ever signalled.
_FAKE_PID = 4_200_001

# How long after its group empties asyncio records a process's exit. A
# cancel looking at the group meanwhile finds it empty, as on macOS, where a
# group whose leader is an unreaped zombie reads as empty.
_RECORDED_AFTER_S = 0.05


class _GroupProcess:
    """A process leading a group of its own, which ``group`` stands in for.

    Told to end, it writes the rest of its output, so it exits, and the group
    empties, only once that's read. asyncio records the exit a moment later.
    As asyncio's does, ``wait()`` called before then returns only once its
    pipes have closed too, which something that left the group may hold open.
    """

    def __init__(self, group: _Group) -> None:
        self.pid = _FAKE_PID
        self.returncode: int | None = None
        self.reads = 0
        self._group = group
        self._recorded = asyncio.Event()

    async def _exits(self) -> None:
        await self._group.done.wait()
        self._group.emptied()
        await asyncio.sleep(_RECORDED_AFTER_S)
        if self.returncode is None:
            self.returncode = -15 if self._group.sent else 0
        self._recorded.set()

    async def communicate(self) -> tuple[bytes, bytes]:
        self.reads += 1
        await self._exits()
        await self._group.closed.wait()
        return b"the rest", b""

    async def wait(self) -> int:
        if self.returncode is None:
            await self._recorded.wait()
            await self._group.closed.wait()
        assert self.returncode is not None
        return self.returncode


class _Group:
    """Stands in for the process group a ``_GroupProcess`` leads, and for signalling it.

    SIGTERM tells its process to end, unless it ``ignores_sigterm``, and
    SIGKILL empties it at once. Its process's pipes close as it empties,
    unless something that left it holds them open: ``held_open``.

    Attributes:
        sent: Each signal sent to the group, and to which group.
        done: Set once its process may end: on a signal, or by ``finish``.
        empty: Set once nothing is left in the group.
        closed: Set once its process's pipes have closed.
    """

    def __init__(self, *, ignores_sigterm: bool = False, held_open: bool = False) -> None:
        self.sent: list[tuple[int, signal.Signals]] = []
        self.done = asyncio.Event()
        self.empty = asyncio.Event()
        self.closed = asyncio.Event()
        self._ignores_sigterm = ignores_sigterm
        self._held_open = held_open

    def finish(self) -> None:
        """Let its process end of its own accord."""
        self.done.set()

    def emptied(self) -> None:
        """Nothing is left in the group: its pipes close, unless they're held open."""
        self.empty.set()
        if not self._held_open:
            self.closed.set()

    def signal(self, pgid: int, sig: signal.Signals) -> None:
        self.sent.append((pgid, sig))
        if sig == signal.SIGKILL:
            self.done.set()
            self.emptied()
        elif not self._ignores_sigterm:
            self.done.set()

    def left(self, pgid: int) -> bool:
        assert pgid == _FAKE_PID
        return not self.empty.is_set()


@pytest.fixture
def quick_grace(monkeypatch: pytest.MonkeyPatch) -> None:
    """Give a process group a tenth of a second to end after SIGTERM, looking every hundredth."""
    monkeypatch.setattr(_worktree_mod, "_STOP_GRACE_S", 0.1)
    monkeypatch.setattr(_worktree_mod, "_STOP_POLL_S", 0.01)


async def _started[T](call: asyncio.Future[T]) -> None:
    """Let ``call`` run until it's waiting for its process."""
    for _ in range(5):
        await asyncio.sleep(0)
    assert not call.done()


class TestCancelWhileGitOrABuildRuns:
    """git and engine builds lead process groups of their own, which a cancel ends before going on.

    So the run's cleanup finds what they left, not a checkout or a build still
    writing into the worktree, and no hook or build outlives the run.
    """

    @staticmethod
    def _patch(
        monkeypatch: pytest.MonkeyPatch, group: _Group, started: list[dict[str, object]]
    ) -> _GroupProcess:
        process = _GroupProcess(group)

        async def create(*argv: str, **kwargs: object) -> _GroupProcess:
            started.append({"argv": argv, **kwargs})
            return process

        monkeypatch.setattr(_worktree_mod, "_signal_group", group.signal)
        monkeypatch.setattr(_worktree_mod, "_group_left", group.left)
        monkeypatch.setattr(asyncio, "create_subprocess_exec", create)
        return process

    @pytest.mark.asyncio
    async def test_git_leads_a_session_of_its_own_and_reads_nothing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Its process group's id is its own, as in a group of its own, and it
        # has no terminal: in the runner's session, out of the terminal's
        # foreground group, a read from the terminal would stop it.
        group = _Group()
        started: list[dict[str, object]] = []
        self._patch(monkeypatch, group, started)
        group.finish()

        code, out, _ = await _worktree_mod._git(tmp_path, "status")  # pyright: ignore[reportPrivateUsage]

        assert (code, out) == (0, "the rest")
        assert started[0]["argv"] == ("git", "status")
        assert started[0]["start_new_session"] is True
        assert "process_group" not in started[0]
        assert started[0]["stdin"] == asyncio.subprocess.DEVNULL
        assert group.sent == []

    @pytest.mark.asyncio
    async def test_a_cancel_ends_gits_group_and_waits_for_it(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # git's own signal handling then removes a checkout it hasn't
        # finished. Once the group is empty, the cancel goes on at once.
        monkeypatch.setattr(_worktree_mod, "_STOP_GRACE_S", 5.0)
        monkeypatch.setattr(_worktree_mod, "_STOP_POLL_S", 0.01)
        group = _Group()
        process = self._patch(monkeypatch, group, [])
        loop = asyncio.get_running_loop()
        call = asyncio.ensure_future(
            _worktree_mod._git(tmp_path, "worktree", "add")  # pyright: ignore[reportPrivateUsage]
        )
        await _started(call)

        cancelled = loop.time()
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(call, 2.0)

        assert loop.time() - cancelled < 1.0
        assert group.sent == [(_FAKE_PID, signal.SIGTERM)]
        assert group.empty.is_set()
        # Its output was read meanwhile, so it couldn't block on a full pipe.
        assert process.reads == 2

    @pytest.mark.asyncio
    async def test_a_cancel_does_not_wait_for_what_holds_its_output_open(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # A hook or a build's child that left the group, as with setsid, can
        # keep its pipes open for as long as it runs. asyncio's wait() would
        # wait for them too, but asyncio sets the exit code as it reaps git.
        monkeypatch.setattr(_worktree_mod, "_STOP_GRACE_S", 5.0)
        monkeypatch.setattr(_worktree_mod, "_STOP_POLL_S", 0.01)
        group = _Group(held_open=True)
        process = self._patch(monkeypatch, group, [])
        loop = asyncio.get_running_loop()
        call = asyncio.ensure_future(
            _worktree_mod._git(tmp_path, "worktree", "add")  # pyright: ignore[reportPrivateUsage]
        )
        await _started(call)

        cancelled = loop.time()
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(call, 2.0)

        assert loop.time() - cancelled < 1.0
        assert group.sent == [(_FAKE_PID, signal.SIGTERM)]
        assert process.returncode == -15

    @pytest.mark.asyncio
    async def test_what_ignores_sigterm_gets_sigkill_once_the_grace_period_is_up(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, quick_grace: None
    ) -> None:
        # As a hook that's stuck, or traps SIGTERM.
        group = _Group(ignores_sigterm=True)
        self._patch(monkeypatch, group, [])
        loop = asyncio.get_running_loop()
        call = asyncio.ensure_future(
            _worktree_mod._git(tmp_path, "worktree", "add")  # pyright: ignore[reportPrivateUsage]
        )
        await _started(call)

        cancelled = loop.time()
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(call, 2.0)

        assert group.sent == [(_FAKE_PID, signal.SIGTERM), (_FAKE_PID, signal.SIGKILL)]
        assert loop.time() - cancelled >= 0.1

    @pytest.mark.parametrize(
        ("taken", "sent"),
        [
            pytest.param(True, [], id="its-id-taken"),
            pytest.param(False, [(_FAKE_PID, signal.SIGTERM)], id="its-id-free"),
        ],
    )
    @pytest.mark.asyncio
    async def test_a_group_whose_leader_has_gone_is_signalled_only_while_its_id_is_free(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        quick_grace: None,
        taken: bool,
        sent: list[tuple[int, signal.Signals]],
    ) -> None:
        # The leader was reaped while something kept its output open. No new
        # process gets the id while anything is left in its group, so if a
        # process has it, the group emptied and the id is someone else's.
        group = _Group()
        process = self._patch(monkeypatch, group, [])

        def id_taken(pid: int) -> bool:
            assert pid == _FAKE_PID
            return taken

        monkeypatch.setattr(_worktree_mod, "_id_taken", id_taken)
        call = asyncio.ensure_future(
            _worktree_mod._git(tmp_path, "worktree", "add")  # pyright: ignore[reportPrivateUsage]
        )
        await _started(call)
        process.returncode = 0

        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(call, 2.0)

        assert group.sent == sent

    def test_an_id_is_taken_while_a_process_has_it(self) -> None:
        # Asked with signal 0, which signals nothing.
        id_taken = _worktree_mod._id_taken  # pyright: ignore[reportPrivateUsage]

        assert id_taken(os.getpid())
        assert not id_taken(_FAKE_PID)

    @pytest.mark.integration
    def test_an_id_is_taken_while_a_zombie_has_it(self) -> None:
        # No new process gets the id until the zombie is reaped. On macOS,
        # getsid() finds no zombie, as if its id were free.
        child = subprocess.Popen(["true"])
        try:
            # Waits for it to exit, and leaves it unreaped.
            os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOWAIT)

            assert _worktree_mod._id_taken(child.pid)  # pyright: ignore[reportPrivateUsage]
        finally:
            child.wait()

    @pytest.mark.asyncio
    async def test_a_second_cancel_while_waiting_still_sends_sigkill(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # As when SIGTERM comes twice: nothing is left running.
        group = _Group(ignores_sigterm=True)
        self._patch(monkeypatch, group, [])
        call = asyncio.ensure_future(
            _worktree_mod._git(tmp_path, "worktree", "add")  # pyright: ignore[reportPrivateUsage]
        )
        await _started(call)
        call.cancel()
        await _started(call)

        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(call, 2.0)

        assert group.sent == [(_FAKE_PID, signal.SIGTERM), (_FAKE_PID, signal.SIGKILL)]

    @pytest.mark.asyncio
    async def test_a_build_runs_in_its_engines_directory_leading_a_session_of_its_own(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # With no terminal, a build that asks a question there fails at once.
        group = _Group()
        started: list[dict[str, object]] = []
        self._patch(monkeypatch, group, started)
        group.finish()

        await _build_engine(tmp_path, "make build")

        assert started[0]["argv"] == ("sh", "-c", "make build")
        assert started[0]["cwd"] == str(tmp_path)
        assert started[0]["start_new_session"] is True
        assert "process_group" not in started[0]
        assert started[0]["stdin"] == asyncio.subprocess.DEVNULL

    @pytest.mark.asyncio
    async def test_a_build_gets_neither_a_hooks_repository_nor_gits_prompts(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # A run a git hook starts has the hook's GIT_DIR and GIT_INDEX_FILE,
        # which a build's own git would act on.
        monkeypatch.setenv("GIT_DIR", "/elsewhere/.git")
        monkeypatch.setenv("GIT_INDEX_FILE", "/elsewhere/.git/index")
        group = _Group()
        started: list[dict[str, object]] = []
        self._patch(monkeypatch, group, started)
        group.finish()

        await _build_engine(tmp_path, "make build")

        env = cast("dict[str, str]", started[0]["env"])
        assert "GIT_DIR" not in env
        assert "GIT_INDEX_FILE" not in env
        assert env["GIT_TERMINAL_PROMPT"] == "0"
        assert env["PATH"] == os.environ["PATH"]

    @pytest.mark.asyncio
    async def test_a_failed_builds_output_need_not_be_utf8(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # One byte that isn't UTF-8 would otherwise hide the build's error.
        async def run_in_group(
            argv: Sequence[str], *, cwd: Path, env: Mapping[str, str] | None = None
        ) -> tuple[int, bytes, bytes]:
            return 2, b"compiling \xff", b"error: no such file\n"

        monkeypatch.setattr(_worktree_mod, "_run_in_group", run_in_group)

        with pytest.raises(WorktreeError) as caught:
            await _build_engine(tmp_path, "make build")

        assert "compiling �" in str(caught.value)
        assert "error: no such file" in str(caught.value)

    @pytest.mark.asyncio
    async def test_a_cancelled_build_is_ended_before_the_cancel_goes_on(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, quick_grace: None
    ) -> None:
        # Left running, a build could write into the worktree after the
        # run's cleanup removed it, which every later run would then refuse.
        group = _Group()
        self._patch(monkeypatch, group, [])
        call = asyncio.ensure_future(_build_engine(tmp_path, "make build"))
        await _started(call)

        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(call, 2.0)

        assert group.sent == [(_FAKE_PID, signal.SIGTERM)]
        assert group.empty.is_set()


class TestResolveCommits:
    """Both specs' commits are resolved first; for a name that doesn't resolve, the log says why."""

    @staticmethod
    async def _refused(git: _FakeGit, tmp_path: Path, commit: str) -> str:
        """What the error says when the runner refuses to resolve ``commit``."""
        with (
            patch("asyncio.create_subprocess_exec", new=git),
            pytest.raises(WorktreeError) as caught,
        ):
            await resolve_commits([EngineSpec(engine_id="a", commit=commit)], repo_root=tmp_path)
        return str(caught.value)

    @pytest.mark.asyncio
    async def test_each_commit_is_resolved_to_its_full_sha(self, tmp_path: Path) -> None:
        git = _FakeGit(tmp_path)
        specs = [
            EngineSpec(engine_id="a", commit="main"),
            EngineSpec(engine_id="b", commit=None),
            EngineSpec(engine_id="c", commit="v1"),
        ]

        with patch("asyncio.create_subprocess_exec", new=git):
            resolved = await resolve_commits(specs, repo_root=tmp_path)

        assert resolved == [
            EngineSpec(engine_id="a", commit=SHA),
            EngineSpec(engine_id="b", commit=None),
            EngineSpec(engine_id="c", commit=SHA),
        ]
        assert git.calls == [
            _resolve("main"),
            _resolve("main", quiet=False),
            _resolve("v1"),
            _resolve("v1", quiet=False),
        ]

    @pytest.mark.asyncio
    async def test_what_git_says_of_a_name_is_read_untranslated(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Its words are what's read: in the C locale, git's own.
        monkeypatch.setenv("LC_ALL", "de_DE.UTF-8")
        monkeypatch.setenv("LANGUAGE", "de")
        git = _FakeGit(tmp_path)

        with patch("asyncio.create_subprocess_exec", new=git):
            await resolve_commits([EngineSpec(engine_id="a", commit="main")], repo_root=tmp_path)

        said = git.envs[1]
        assert said is not None
        assert said["LC_ALL"] == "C"
        assert "LANGUAGE" not in said

    @pytest.mark.parametrize(
        ("name", "listed", "said"),
        [
            # Both a tag and a branch.
            pytest.param(
                "v1",
                "refs/heads/v1\nrefs/tags/v1\n",
                "could mean refs/tags/v1 or refs/heads/v1, and git would take refs/tags/v1: give "
                "the full name of the one you mean",
                id="tag-and-branch",
            ),
            # As v1~2 names the commit two before the one v1 does.
            pytest.param(
                "v1~2",
                "refs/heads/v1\nrefs/tags/v1\n",
                "could mean refs/tags/v1 or refs/heads/v1, and git would take refs/tags/v1: give "
                "the full name of the one you mean",
                id="with-a-suffix",
            ),
            # A branch named like a remote's, beside that remote's own.
            pytest.param(
                "origin/main",
                "refs/heads/origin/main\nrefs/remotes/origin/main\n",
                "could mean refs/heads/origin/main or refs/remotes/origin/main, and git would "
                "take refs/heads/origin/main: give the full name of the one you mean",
                id="branch-and-remote",
            ),
            # A branch named like a remote, whose HEAD git weighs last.
            pytest.param(
                "main",
                "refs/heads/main\nrefs/remotes/main/HEAD\n",
                "could mean refs/heads/main or refs/remotes/main/HEAD, and git would take "
                "refs/heads/main: give the full name of the one you mean",
                id="branch-and-remotes-head",
            ),
            # The branch checked out before, whose name is a tag's too.
            pytest.param(
                "@{-1}",
                "",
                "could mean more than one ref, or a ref and a commit, and git would take the "
                "first it finds: give the full name of the one you mean, such as "
                "refs/heads/<branch>, refs/tags/<tag> or the commit's SHA",
                id="previous-branch",
            ),
            # A branch, and a tag macOS's filesystem finds for it in another
            # case, which git's weighing of the name doesn't list.
            pytest.param(
                "release",
                "refs/heads/release\n",
                "could mean more than one ref, or a ref and a commit, and git would take the "
                "first it finds: give the full name of the one you mean, such as "
                "refs/heads/release or the commit's SHA",
                id="case-folded",
            ),
        ],
    )
    @pytest.mark.asyncio
    async def test_a_name_git_calls_ambiguous_is_refused(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture, name: str, listed: str, said: str
    ) -> None:
        # git takes whichever it weighs first, and --quiet keeps it from
        # saying the name is ambiguous: the run's result would be credited to
        # a commit no one meant. The refs that clash are named where git's
        # weighing of the name lists them.
        git = _FakeGit(tmp_path, ambiguous=True, refs_listed=listed)

        with caplog.at_level(logging.WARNING, logger="sprt_runner.worktree"):
            refused = await self._refused(git, tmp_path, name)

        assert refused == f"'{name}' {said}"
        assert git.calls[:2] == [_resolve(name), _resolve(name, quiet=False)]
        assert f"would take {SHA}" in caplog.text
        assert "is ambiguous." in caplog.text

    @pytest.mark.parametrize(
        "name",
        [
            # Its words split at a line separator in a ref's name.
            "v\u20281",
            # A whole SHA-256 name, in a SHA-1 repository, is a ref's.
            "c" * 64,
        ],
        ids=["line-separator", "sha-256-long"],
    )
    @pytest.mark.asyncio
    async def test_a_name_git_calls_ambiguous_is_refused_however_it_is_spelled(
        self, tmp_path: Path, name: str
    ) -> None:
        git = _FakeGit(tmp_path, ambiguous=True)

        refused = await self._refused(git, tmp_path, name)

        assert refused.startswith(f"'{name}' could mean more than one ref")

    @pytest.mark.parametrize(
        ("name", "objects", "peeled", "branches", "warned", "refused"),
        [
            # A blob's name starts with the tag's: no commit could be meant.
            pytest.param("abc1", {"abc1" + "0" * 36: "blob"}, {}, (), True, False, id="a-blob"),
            # A commit's name starts with it: that commit could be meant.
            pytest.param("abc1", {"abc1" + "0" * 36: "commit"}, {}, (), True, True, id="a-commit"),
            # A branch has its name too, as git finds refs.
            pytest.param(
                "abc1", {"abc1" + "0" * 36: "blob"}, {}, ("abc1",), True, True, id="another-ref"
            ),
            # The tag is named after its own commit's short SHA, as is common:
            # nothing else could be meant.
            pytest.param("aaaa", {SHA: "commit"}, {}, (), True, False, id="its-own-commit"),
            pytest.param("aaaa~1", {SHA: "commit"}, {}, (), True, False, id="its-own-commit~1"),
            # Neither a commit and a blob both named that way makes git warn,
            # though the commit could be meant.
            pytest.param(
                "abc1",
                {"abc1" + "0" * 36: "commit", "abc1" + "1" * 36: "blob"},
                {},
                (),
                False,
                True,
                id="a-commit-and-a-blob",
            ),
            # Nor does a tag object whose commit isn't the tag's.
            pytest.param(
                "abc1",
                {"abc1" + "0" * 36: "tag"},
                {"abc1" + "0" * 36: OTHER_SHA},
                (),
                True,
                True,
                id="a-tag-of-another-commit",
            ),
            pytest.param(
                "abc1",
                {"abc1" + "0" * 36: "tag"},
                {"abc1" + "0" * 36: SHA},
                (),
                True,
                False,
                id="a-tag-of-its-commit",
            ),
            # More objects than are looked at: any could be a commit.
            pytest.param(
                "abc1",
                {f"abc1{n:036x}": "blob" for n in range(33)},
                {},
                (),
                False,
                True,
                id="too-many-to-tell",
            ),
        ],
    )
    @pytest.mark.asyncio
    async def test_a_ref_named_like_the_start_of_an_objects_name_is_weighed_as_git_would(
        self,
        tmp_path: Path,
        name: str,
        objects: dict[str, str],
        peeled: dict[str, str],
        branches: tuple[str, ...],
        warned: bool,
        refused: bool,
    ) -> None:
        # git takes the ref. It warns when the ref's name is also the start
        # of one object's name, or of more than one where config says which
        # kind to take, but not of more than one otherwise: a commit or a tag
        # of one named that way is looked for either way.
        ref = name.split("~")[0]
        git = _FakeGit(
            tmp_path,
            ambiguous=warned,
            objects=objects,
            peeled=peeled,
            tags_named=(ref,),
            branches_named=branches,
        )

        with patch("asyncio.create_subprocess_exec", new=git):
            if refused:
                with pytest.raises(WorktreeError, match="could mean more than one ref"):
                    await resolve_commits(
                        [EngineSpec(engine_id="a", commit=name)], repo_root=tmp_path
                    )
            else:
                resolved = await resolve_commits(
                    [EngineSpec(engine_id="a", commit=name)], repo_root=tmp_path
                )
                assert resolved == [EngineSpec(engine_id="a", commit=SHA)]

    @pytest.mark.parametrize("name", ["c2370b@{0}", "c2370b@{1}", "c2370b@{u}"])
    @pytest.mark.asyncio
    async def test_a_hex_named_branchs_reflog_is_read_whatever_objects_share_its_start(
        self, tmp_path: Path, name: str
    ) -> None:
        # git warns, reading the name as an object's too, but no object has
        # a reflog or an upstream: only another ref could be meant.
        git = _FakeGit(
            tmp_path,
            ambiguous=True,
            objects={"c2370b" + "0" * 34: "commit"},
            branches_named=("c2370b",),
        )

        with patch("asyncio.create_subprocess_exec", new=git):
            resolved = await resolve_commits(
                [EngineSpec(engine_id="a", commit=name)], repo_root=tmp_path
            )

        assert resolved == [EngineSpec(engine_id="a", commit=SHA)]
        assert not any(call[1].startswith("--disambiguate") for call in git.calls[2:])

    @pytest.mark.parametrize(
        ("reflogs", "refused"),
        [
            # A tag has none unless made with --create-reflog.
            pytest.param(("refs/heads/c2370b",), False, id="the-branch-alone"),
            pytest.param(("refs/heads/c2370b", "refs/tags/c2370b"), True, id="the-tag-too"),
        ],
    )
    @pytest.mark.asyncio
    async def test_a_hex_named_reflog_is_refused_only_where_more_than_one_ref_has_one(
        self, tmp_path: Path, reflogs: tuple[str, ...], refused: bool
    ) -> None:
        # git reads the reflog of each ref it weighs that has one, and the
        # tag's first, warning only if there's more than one: a tag with the
        # branch's name but no reflog is no reason to refuse.
        git = _FakeGit(
            tmp_path,
            objects={"c2370b" + "0" * 34: "commit"},
            branches_named=("c2370b",),
            tags_named=("c2370b",),
            refs_listed="refs/heads/c2370b\nrefs/tags/c2370b\n",
            reflogs=reflogs,
        )

        with patch("asyncio.create_subprocess_exec", new=git):
            if refused:
                with pytest.raises(WorktreeError) as caught:
                    await resolve_commits(
                        [EngineSpec(engine_id="a", commit="c2370b@{1}")], repo_root=tmp_path
                    )
                assert str(caught.value) == (
                    "'c2370b@{1}' could mean refs/tags/c2370b or refs/heads/c2370b, and git "
                    "would take refs/tags/c2370b: give the full name of the one you mean"
                )
            else:
                resolved = await resolve_commits(
                    [EngineSpec(engine_id="a", commit="c2370b@{1}")], repo_root=tmp_path
                )
                assert resolved == [EngineSpec(engine_id="a", commit=SHA)]

    @pytest.mark.parametrize(
        ("fake", "said"),
        [
            pytest.param({"ref_code": 128}, "which ref has the name", id="which-ref"),
            pytest.param(
                {"failing": "disambiguate"},
                "which objects' names start with it",
                id="which-objects",
            ),
            pytest.param(
                {"failing": "cat-file", "objects": {"abc1" + "0" * 36: "commit"}},
                "what an object named like it is",
                id="what-kind",
            ),
        ],
    )
    @pytest.mark.asyncio
    async def test_a_git_failure_while_weighing_a_hex_named_ref_is_a_refusal(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
        fake: dict[str, object],
        said: str,
    ) -> None:
        # Taken for "nothing else could be meant", it would play a ref beside
        # commits named like it, and say nothing.
        refs = {} if "ref_code" in fake else {"tags_named": ("abc1",)}
        git = _FakeGit(tmp_path, **refs, **fake)  # type: ignore[arg-type]

        with caplog.at_level(logging.WARNING, logger="sprt_runner.worktree"):
            refused = await self._refused(git, tmp_path, "abc1")

        assert refused == (
            "git couldn't look up 'abc1' in this repository: the runner's log has its reason"
        )
        assert f"git can't weigh 'abc1' ({said}, exit 128)" in caplog.text
        assert GIT_FAILURE in caplog.text

    @pytest.mark.parametrize("mark", ["@{u}", "@{UPSTREAM}", "@{push}"])
    @pytest.mark.asyncio
    async def test_a_hex_named_branchs_upstream_is_read_whatever_reflogs_share_its_name(
        self, tmp_path: Path, mark: str
    ) -> None:
        # git reads a branch for these, in any case, never a tag, whatever
        # reflogs either has.
        git = _FakeGit(
            tmp_path,
            objects={"c2370b" + "0" * 34: "commit"},
            branches_named=("c2370b",),
            tags_named=("c2370b",),
            refs_listed="refs/heads/c2370b\nrefs/tags/c2370b\n",
            reflogs=("refs/heads/c2370b", "refs/tags/c2370b"),
        )

        with patch("asyncio.create_subprocess_exec", new=git):
            resolved = await resolve_commits(
                [EngineSpec(engine_id="a", commit=f"c2370b{mark}")], repo_root=tmp_path
            )

        assert resolved == [EngineSpec(engine_id="a", commit=SHA)]

    @pytest.mark.asyncio
    async def test_refs_that_clash_are_seen_whatever_the_users_config_says(
        self, tmp_path: Path
    ) -> None:
        # With core.warnAmbiguousRefs off, git would name the first of two
        # refs, the tag, as the one the name means.
        git = _FakeGit(
            tmp_path,
            ambiguous=True,
            tags_named=("abc1",),
            branches_named=("abc1",),
            warns_unless_told=False,
        )

        refused = await self._refused(git, tmp_path, "abc1")

        assert refused.startswith("'abc1' could mean")

    @pytest.mark.asyncio
    async def test_a_whole_sha_a_ref_has_as_its_name_is_played(self, tmp_path: Path) -> None:
        # git takes the object for a whole SHA, and warns of the ref.
        git = _FakeGit(tmp_path, ambiguous=True)

        with patch("asyncio.create_subprocess_exec", new=git):
            resolved = await resolve_commits(
                [
                    EngineSpec(engine_id="a", commit=SHA),
                    EngineSpec(engine_id="b", commit=f"{SHA}~2"),
                ],
                repo_root=tmp_path,
            )

        assert resolved == [
            EngineSpec(engine_id="a", commit=SHA),
            EngineSpec(engine_id="b", commit=SHA),
        ]
        assert git.calls == [
            _resolve(SHA),
            _resolve(SHA, quiet=False),
            _resolve(f"{SHA}~2"),
            _resolve(f"{SHA}~2", quiet=False),
        ]

    @pytest.mark.parametrize("name", ["v1@{0}", "v1@{1}", "v1@{u}", "v1@{push}"])
    @pytest.mark.asyncio
    async def test_a_name_git_reads_one_way_is_played_whatever_refs_share_its_start(
        self, tmp_path: Path, name: str
    ) -> None:
        # With v1 both a branch and a tag, git reads the branch's reflog, and
        # its upstream: a tag has neither, unless made with --create-reflog,
        # when git says the name is ambiguous.
        git = _FakeGit(tmp_path, refs_listed="refs/heads/v1\nrefs/tags/v1\n")

        with patch("asyncio.create_subprocess_exec", new=git):
            resolved = await resolve_commits(
                [EngineSpec(engine_id="a", commit=name)], repo_root=tmp_path
            )

        assert resolved == [EngineSpec(engine_id="a", commit=SHA)]
        assert git.calls == [_resolve(name), _resolve(name, quiet=False)]

    @pytest.mark.parametrize("name", [SHA, "@{-1}", "@"])
    @pytest.mark.asyncio
    async def test_a_name_that_starts_with_no_ref_is_looked_up_as_any_other(
        self, tmp_path: Path, name: str
    ) -> None:
        # A full SHA, the branch checked out before, and HEAD.
        git = _FakeGit(tmp_path)

        with patch("asyncio.create_subprocess_exec", new=git):
            resolved = await resolve_commits(
                [EngineSpec(engine_id="a", commit=name)], repo_root=tmp_path
            )

        assert resolved == [EngineSpec(engine_id="a", commit=SHA)]
        assert git.calls == [_resolve(name), _resolve(name, quiet=False)]

    @pytest.mark.asyncio
    async def test_a_search_of_commit_messages_is_looked_up_once_as_it_is(
        self, tmp_path: Path
    ) -> None:
        # git reads everything after :/ as a pattern, so nothing can follow
        # it, and a pattern can't be ambiguous: the search, which can take a
        # long history a while, isn't run again to ask.
        git = _FakeGit(tmp_path)

        with patch("asyncio.create_subprocess_exec", new=git):
            resolved = await resolve_commits(
                [EngineSpec(engine_id="a", commit=":/the engine")], repo_root=tmp_path
            )

        assert git.calls == [
            ("rev-parse", "--verify", "--quiet", "--end-of-options", ":/the engine")
        ]
        assert resolved == [EngineSpec(engine_id="a", commit=SHA)]

    @pytest.mark.asyncio
    async def test_a_name_that_names_no_commit_is_refused_with_gits_reason_in_the_log(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        # --quiet keeps git from saying why, so it's asked again.
        git = _FakeGit(tmp_path, resolves=None, resolve_err="fatal: Needed a single revision")

        with caplog.at_level(logging.WARNING, logger="sprt_runner.worktree"):
            refused = await self._refused(git, tmp_path, "no-such-name")

        assert refused == "'no-such-name' doesn't name a commit in this repository"
        assert git.calls == [
            _resolve("no-such-name"),
            _resolve("no-such-name", quiet=False),
            _refs_query("no-such-name"),
        ]
        assert (
            "git can't resolve 'no-such-name' (exit 1): fatal: Needed a single revision"
            in caplog.text
        )

    @pytest.mark.asyncio
    async def test_the_start_of_more_than_one_commits_name_is_refused_as_such(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        # The web UI's commit field suggests an abbreviated name. A blob's
        # name starting the same way doesn't count: git looks among commits.
        ambiguous = "error: short object ID abc1 is ambiguous\nhint:   abc1234 commit one"
        objects = {
            "abc1234" + "0" * 33: "commit",
            "abc1999" + "0" * 33: "commit",
            "abc1777" + "0" * 33: "blob",
        }
        git = _FakeGit(tmp_path, resolves=None, resolve_err=ambiguous, objects=objects)

        with caplog.at_level(logging.WARNING, logger="sprt_runner.worktree"):
            refused = await self._refused(git, tmp_path, "abc1")

        assert refused == (
            "'abc1' is the start of more than one commit's name in this repository: give more of it"
        )
        assert git.calls == [
            _resolve("abc1"),
            _resolve("abc1", quiet=False),
            ("rev-parse", "--disambiguate=abc1"),
            *(("cat-file", "-t", name) for name in objects),
        ]
        assert "short object ID abc1 is ambiguous" in caplog.text
        assert "abc1234 commit one" in caplog.text

    @pytest.mark.asyncio
    async def test_a_name_only_other_objects_names_start_with_names_no_commit(
        self, tmp_path: Path
    ) -> None:
        # Two blobs, say: git looks among commits, and finds none.
        objects = {"abc1234" + "0" * 33: "blob", "abc1999" + "0" * 33: "tree"}
        git = _FakeGit(tmp_path, resolves=None, objects=objects)

        refused = await self._refused(git, tmp_path, "abc1")

        assert refused == "'abc1' doesn't name a commit in this repository"

    @pytest.mark.parametrize(
        ("listed", "hint"),
        [
            pytest.param(
                "refs/remotes/origin/feature-x\n",
                ", but origin/feature-x does: name that instead",
                id="one-remote",
            ),
            pytest.param(
                "refs/remotes/origin/feature-x\nrefs/remotes/upstream/feature-x\n",
                ", but origin/feature-x and upstream/feature-x do: name one of those instead",
                id="two-remotes",
            ),
        ],
    )
    @pytest.mark.asyncio
    async def test_a_branch_only_a_remote_has_is_named_in_the_hint(
        self, tmp_path: Path, listed: str, hint: str
    ) -> None:
        # git worktree add would have made a local branch from it.
        git = _FakeGit(tmp_path, resolves=None, refs_listed=listed)

        refused = await self._refused(git, tmp_path, "feature-x")

        assert refused == f"'feature-x' doesn't name a commit in this repository{hint}"

    @pytest.mark.parametrize("name", ["main~50", "main@{50}", "HEAD@{50}"])
    @pytest.mark.asyncio
    async def test_a_name_whose_suffix_names_no_commit_gets_no_hint(
        self, tmp_path: Path, name: str
    ) -> None:
        # The ref it starts with is there; the rest is what fails, and a
        # remote's branch of that name would be another commit.
        listed = "refs/heads/main\nrefs/remotes/origin/main\nrefs/remotes/origin/HEAD\n"
        git = _FakeGit(tmp_path, resolves=None, refs_listed=listed)

        refused = await self._refused(git, tmp_path, name)

        assert refused == f"'{name}' doesn't name a commit in this repository"

    @pytest.mark.asyncio
    async def test_a_name_a_local_ref_has_gets_no_hint(self, tmp_path: Path) -> None:
        # As a tag of that name that names a tree: a remote's branch of that
        # name is something else.
        listed = "refs/tags/feature-x\nrefs/remotes/origin/feature-x\n"
        git = _FakeGit(tmp_path, resolves=None, refs_listed=listed)

        refused = await self._refused(git, tmp_path, "feature-x")

        assert refused == "'feature-x' doesn't name a commit in this repository"

    @pytest.mark.asyncio
    async def test_a_reflog_entry_past_its_end_names_no_commit(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        # git exits 128 for it, not 1, and says why only without --quiet.
        reason = "fatal: log for 'HEAD' only has 2 entries"
        git = _FakeGit(
            tmp_path, resolves=None, resolve_code=128, resolve_quiet_err="", resolve_err=reason
        )

        with caplog.at_level(logging.WARNING, logger="sprt_runner.worktree"):
            refused = await self._refused(git, tmp_path, "HEAD@{5}")

        assert refused == "'HEAD@{5}' doesn't name a commit in this repository"
        # HEAD is there: no remote's branch is looked for.
        assert git.calls == [_resolve("HEAD@{5}"), _resolve("HEAD@{5}", quiet=False)]
        assert f"git can't resolve 'HEAD@{{5}}' (exit 128): {reason}" in caplog.text

    @pytest.mark.asyncio
    async def test_an_entry_of_an_emptied_reflog_names_no_commit(self, tmp_path: Path) -> None:
        # As after git reflog expire: git exits 128 for it too.
        reason = "fatal: log for refs/heads/main is empty"
        git = _FakeGit(
            tmp_path, resolves=None, resolve_code=128, resolve_quiet_err="", resolve_err=reason
        )

        refused = await self._refused(git, tmp_path, "main@{1}")

        assert refused == "'main@{1}' doesn't name a commit in this repository"

    @pytest.mark.parametrize(
        ("code", "said"),
        [
            pytest.param(
                128,
                "fatal: detected dubious ownership in repository at '/abs/repo'",
                id="a-repository-git-wont-open",
            ),
            pytest.param(
                # It says so even with --quiet.
                128,
                "error: inflate: data stream error (incorrect header check)\n"
                "fatal: loose object abc123 (stored in .git/objects/ab/c123) is corrupt",
                id="a-corrupt-commit",
            ),
            pytest.param(128, "fatal: unexpected line in .git/packed-refs", id="damaged-refs"),
            pytest.param(-9, "", id="killed"),
        ],
    )
    @pytest.mark.asyncio
    async def test_a_name_git_cannot_look_up_is_not_blamed(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture, code: int, said: str
    ) -> None:
        # git exits 128 for a reflog entry past its end, and for anything that
        # keeps it from looking: only its words tell which.
        git = _FakeGit(tmp_path, resolves=None, resolve_code=code, resolve_err=said)

        with caplog.at_level(logging.WARNING, logger="sprt_runner.worktree"):
            refused = await self._refused(git, tmp_path, "abc123")

        assert refused == (
            "git couldn't look up 'abc123' in this repository: the runner's log has its reason"
        )
        assert git.calls == [RESOLVE, _resolve(quiet=False)]
        assert f"git can't resolve 'abc123' (exit {code}): {said or 'it said nothing'}" in (
            caplog.text
        )

    @pytest.mark.asyncio
    async def test_a_git_that_says_nothing_still_leaves_its_exit_code_in_the_log(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        git = _FakeGit(tmp_path, resolves=None, resolve_code=-9)

        with caplog.at_level(logging.WARNING, logger="sprt_runner.worktree"):
            await self._refused(git, tmp_path, "abc123")

        assert "git can't resolve 'abc123' (exit -9): it said nothing" in caplog.text


class TestRemoveWorktrees:
    """At its end the run removes what it made, and what it reused only while that's still clean."""

    @staticmethod
    def _patch(
        monkeypatch: pytest.MonkeyPatch, problems: dict[Path, object]
    ) -> tuple[list[tuple[Path, str]], list[tuple[Path, bool, bool]]]:
        checked: list[tuple[Path, str]] = []
        removed: list[tuple[Path, bool, bool]] = []

        async def reuse_problem(repo_root: Path, path: Path, wanted: str) -> object:
            checked.append((path, wanted))
            problem = problems[path]
            if isinstance(problem, Exception):
                raise problem
            return problem

        async def cleanup(
            path: Path,
            *,
            repo_root: Path,
            force: bool = True,
            even_locked: bool = False,
            on_locked: object = None,
        ) -> None:
            removed.append((path, force, even_locked))

        monkeypatch.setattr(_worktree_mod, "_reuse_problem", reuse_problem)
        monkeypatch.setattr(_worktree_mod, "cleanup_worktree", cleanup)
        return checked, removed

    @pytest.mark.asyncio
    async def test_a_reused_worktree_is_checked_again_and_left_if_it_has_changed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        # The check came at the start of the run, maybe hours ago, and
        # someone may have worked there since.
        made = tmp_path / ".worktrees" / SHA
        clean = tmp_path / ".worktrees" / OTHER_SHA
        changed = tmp_path / ".worktrees" / ("c" * 40)
        broken = tmp_path / ".worktrees" / ("d" * 40)
        for path in (made, clean, changed, broken):
            path.mkdir(parents=True)
        problem = _worktree_mod._Problem(  # pyright: ignore[reportPrivateUsage]
            "it has uncommitted changes", "commit them on a branch", "notes.txt"
        )
        checked, removed = self._patch(
            monkeypatch, {clean: None, changed: problem, broken: OSError("no git")}
        )
        unfinished = tmp_path / ".worktrees" / ("e" * 40)
        unfinished.mkdir(parents=True)
        worktrees = RunWorktrees(
            made=[made, unfinished], reused=[changed, broken, clean], added=[made]
        )

        with caplog.at_level(logging.WARNING, logger="sprt_runner.worktree"):
            await remove_worktrees(worktrees, repo_root=tmp_path)

        # What the run made goes with its build output, unless someone has
        # locked it since git added it; one git didn't finish adding goes
        # locked too, as git leaves it. What the run reused goes without
        # --force, which git refuses if it changes in between.
        assert removed == [(made, True, False), (unfinished, True, True), (clean, False, False)]
        assert checked == [
            (changed, changed.name),
            (broken, broken.name),
            (clean, clean.name),
        ]
        assert (
            f"Leaving {changed}, which this run reused, as it is: it has uncommitted changes "
            "(notes.txt) now. To clear it, commit them on a branch"
        ) in caplog.text
        assert f"Leaving {broken}: couldn't check it again" in caplog.text


class TestInterruptedWhileRemoving:
    """An interrupt lets the removals finish; a second, or the time limit, stops the wait.

    git runs in a session of its own, which a terminal's interrupt doesn't
    reach: ended part-way through a removal, it would leave a worktree that
    every later run refuses. So when the wait stops, git goes on with the
    removal under way by itself, those not yet started are left, and the log
    says which.
    """

    @staticmethod
    def _patch(
        monkeypatch: pytest.MonkeyPatch,
    ) -> tuple[asyncio.Event, list[Path], list[Path]]:
        release = asyncio.Event()
        removed: list[Path] = []
        stopped: list[Path] = []

        # It reports no lock, as where none can be taken: nothing then
        # refuses a run at that commit, so the log says it should wait.
        async def cleanup(path: Path, **_: object) -> None:
            try:
                await release.wait()
            except asyncio.CancelledError:
                stopped.append(path)
                raise
            removed.append(path)

        monkeypatch.setattr(_worktree_mod, "cleanup_worktree", cleanup)
        return release, removed, stopped

    @pytest.mark.asyncio
    async def test_the_removals_finish_before_the_interrupt_goes_on(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        release, removed, stopped = self._patch(monkeypatch)
        made = [tmp_path / ".worktrees" / SHA, tmp_path / ".worktrees" / OTHER_SHA]
        call = asyncio.ensure_future(remove_worktrees(RunWorktrees(made=made), repo_root=tmp_path))
        await _started(call)

        call.cancel()
        await _started(call)
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(call, 2.0)

        assert removed == made
        assert stopped == []

    @pytest.mark.asyncio
    async def test_a_second_interrupt_stops_the_wait_and_says_what_is_left(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        _, removed, stopped = self._patch(monkeypatch)
        under_way, made_later = tmp_path / ".worktrees" / SHA, tmp_path / ".worktrees" / OTHER_SHA
        reused = tmp_path / ".worktrees" / ("c" * 40)
        for path in (under_way, made_later, reused):
            path.mkdir(parents=True)
        worktrees = RunWorktrees(
            made=[under_way, made_later], reused=[reused], added=[under_way, made_later]
        )
        call = asyncio.ensure_future(remove_worktrees(worktrees, repo_root=tmp_path))
        await _started(call)
        call.cancel()
        await _started(call)

        with caplog.at_level(logging.WARNING, logger="sprt_runner.worktree"):
            call.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(call, 2.0)

        assert removed == []
        assert stopped == [under_way]
        assert (
            "Finishing the removal of this run's worktrees first: Ctrl-C again stops the wait, "
            "and git finishes the removal under way by itself"
        ) in caplog.text
        assert (
            "Stopped waiting for this run's worktrees to be removed, after another interrupt. "
            f"git goes on removing {under_way} by itself: a run at that commit should wait until "
            f"it's done. Those this run made that are left: {made_later}; `git -C {tmp_path} "
            "worktree remove --force <path>` removes one. Those it reused are left as they were: "
            f"{reused}"
        ) in caplog.text

    @pytest.mark.asyncio
    async def test_what_the_runs_own_cleanup_would_not_remove_is_not_named(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        # A path joins the worktrees the run made before git worktree add
        # runs, which git refuses where it still has a worktree registered
        # whose directory was deleted: what git keeps for that, with any
        # commit only its reflog holds, was never the run's, and the log has
        # already said how to keep those commits. Nor is a link put in place
        # of one, which the cleanup leaves.
        _, _, stopped = self._patch(monkeypatch)
        under_way, gone, linked = (
            tmp_path / ".worktrees" / name for name in (SHA, OTHER_SHA, "c" * 40)
        )
        under_way.mkdir(parents=True)
        linked.symlink_to(tmp_path, target_is_directory=True)
        worktrees = RunWorktrees(made=[under_way, gone, linked], added=[under_way])
        call = asyncio.ensure_future(remove_worktrees(worktrees, repo_root=tmp_path))
        await _started(call)
        call.cancel()
        await _started(call)

        with caplog.at_level(logging.WARNING, logger="sprt_runner.worktree"):
            call.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(call, 2.0)

        assert stopped == [under_way]
        line = next(line for line in caplog.text.splitlines() if "Stopped waiting" in line)
        assert line.endswith(
            "Stopped waiting for this run's worktrees to be removed, after another interrupt. "
            f"git goes on removing {under_way} by itself: a run at that commit should wait until "
            "it's done"
        )

    @pytest.mark.asyncio
    async def test_what_is_left_is_said_before_the_removals_have_ended(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Ending a check of a reused worktree waits for git to end, for up to
        # 2 s: what's left is said first, in case the run is killed meanwhile,
        # as the backend's SIGKILL kills it 5 s after its SIGTERM.
        events: list[str] = []
        release = asyncio.Event()

        async def reuse_problem(repo_root: Path, path: Path, wanted: str) -> None:
            try:
                await release.wait()
            except asyncio.CancelledError:
                await asyncio.sleep(0.1)
                events.append("ended")
                raise

        class _Said(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                if "Stopped waiting" in record.getMessage():
                    events.append("said")

        monkeypatch.setattr(_worktree_mod, "_reuse_problem", reuse_problem)
        reused = tmp_path / ".worktrees" / SHA
        reused.mkdir(parents=True)
        said = _Said()
        logger = logging.getLogger("sprt_runner.worktree")
        logger.addHandler(said)
        try:
            call = asyncio.ensure_future(
                remove_worktrees(RunWorktrees(reused=[reused]), repo_root=tmp_path)
            )
            await _started(call)
            call.cancel()
            await _started(call)
            call.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(call, 2.0)
        finally:
            logger.removeHandler(said)

        assert events == ["said", "ended"]

    @pytest.mark.asyncio
    async def test_only_those_git_did_not_finish_adding_are_to_be_removed_locked(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        # git leaves one it was stopped adding locked, which takes --force
        # twice; a lock on one it finished adding is someone's.
        _, _, stopped = self._patch(monkeypatch)
        under_way, finished, unfinished = (
            tmp_path / ".worktrees" / name for name in (SHA, OTHER_SHA, "c" * 40)
        )
        for path in (under_way, finished, unfinished):
            path.mkdir(parents=True)
        worktrees = RunWorktrees(
            made=[under_way, finished, unfinished], added=[under_way, finished]
        )
        call = asyncio.ensure_future(remove_worktrees(worktrees, repo_root=tmp_path))
        await _started(call)
        call.cancel()
        await _started(call)

        with caplog.at_level(logging.WARNING, logger="sprt_runner.worktree"):
            call.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(call, 2.0)

        assert stopped == [under_way]
        assert (
            f"Those this run made that are left: {finished}; `git -C {tmp_path} worktree remove "
            f"--force <path>` removes one. Those git didn't finish adding that are left: "
            f"{unfinished}; `git -C {tmp_path} worktree remove --force --force <path>` removes "
            "one, which git may have left locked"
        ) in caplog.text

    @pytest.mark.asyncio
    async def test_the_time_limit_stops_the_wait_too(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        monkeypatch.setattr(_worktree_mod, "_FINISH_REMOVING_S", 0.05)
        _, removed, stopped = self._patch(monkeypatch)
        made = [tmp_path / ".worktrees" / SHA]
        call = asyncio.ensure_future(remove_worktrees(RunWorktrees(made=made), repo_root=tmp_path))
        await _started(call)

        with caplog.at_level(logging.WARNING, logger="sprt_runner.worktree"):
            call.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(call, 2.0)

        assert removed == []
        assert stopped == made
        assert (
            "Stopped waiting for this run's worktrees to be removed, after 0.05 s. git goes on "
            f"removing {made[0]} by itself"
        ) in caplog.text

    @pytest.mark.asyncio
    async def test_a_run_already_stopping_gets_the_time_limit_from_the_start(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        # As when a signal stopped the games: the cancel it made is spent, and
        # no other may come, as when the backend sends nothing but SIGTERM.
        monkeypatch.setattr(_worktree_mod, "_FINISH_REMOVING_S", 0.05)
        _, removed, stopped = self._patch(monkeypatch)
        made = [tmp_path / ".worktrees" / SHA]

        with caplog.at_level(logging.WARNING, logger="sprt_runner.worktree"):
            await asyncio.wait_for(
                remove_worktrees(RunWorktrees(made=made), repo_root=tmp_path, stopping=True), 2.0
            )

        assert removed == []
        assert stopped == made
        assert "Finishing the removal of this run's worktrees first" in caplog.text
        assert (
            "Stopped waiting for this run's worktrees to be removed, after 0.05 s. git goes on "
            f"removing {made[0]} by itself"
        ) in caplog.text

    @pytest.mark.asyncio
    async def test_a_run_already_stopping_stops_the_wait_at_the_next_interrupt(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        _, removed, stopped = self._patch(monkeypatch)
        made = [tmp_path / ".worktrees" / SHA]
        call = asyncio.ensure_future(
            remove_worktrees(RunWorktrees(made=made), repo_root=tmp_path, stopping=True)
        )
        await _started(call)

        with caplog.at_level(logging.WARNING, logger="sprt_runner.worktree"):
            call.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(call, 2.0)

        assert removed == []
        assert stopped == made
        assert (
            "Stopped waiting for this run's worktrees to be removed, after another interrupt"
            in (caplog.text)
        )

    @pytest.mark.asyncio
    async def test_a_run_already_stopping_lets_the_removals_finish_within_the_limit(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        release, removed, stopped = self._patch(monkeypatch)
        made = [tmp_path / ".worktrees" / SHA]
        call = asyncio.ensure_future(
            remove_worktrees(RunWorktrees(made=made), repo_root=tmp_path, stopping=True)
        )
        await _started(call)

        release.set()
        await asyncio.wait_for(call, 2.0)

        assert removed == made
        assert stopped == []
        assert "Stopped waiting" not in caplog.text

    @pytest.mark.asyncio
    async def test_a_run_already_stopping_with_nothing_to_remove_says_nothing(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.WARNING, logger="sprt_runner.worktree"):
            await asyncio.wait_for(
                remove_worktrees(RunWorktrees(), repo_root=tmp_path, stopping=True), 2.0
            )

        assert caplog.text == ""

    @pytest.mark.asyncio
    async def test_a_stop_while_a_reused_worktree_is_checked_again_leaves_it(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        # git only reads it then, and is ended: no removal is under way.
        release = asyncio.Event()

        async def reuse_problem(repo_root: Path, path: Path, wanted: str) -> None:
            await release.wait()

        monkeypatch.setattr(_worktree_mod, "_reuse_problem", reuse_problem)
        reused = tmp_path / ".worktrees" / SHA
        reused.mkdir(parents=True)
        call = asyncio.ensure_future(
            remove_worktrees(RunWorktrees(reused=[reused]), repo_root=tmp_path)
        )
        await _started(call)
        call.cancel()
        await _started(call)

        with caplog.at_level(logging.WARNING, logger="sprt_runner.worktree"):
            call.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(call, 2.0)

        assert "goes on removing" not in caplog.text
        assert f"Those it reused are left as they were: {reused}" in caplog.text

    @pytest.mark.asyncio
    async def test_a_stop_while_a_reused_worktree_is_removed_leaves_its_removal_to_git(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        # Checked again, it's still clean, and git is removing it.
        _, removed, stopped = self._patch(monkeypatch)

        async def reuse_problem(repo_root: Path, path: Path, wanted: str) -> None:
            return None

        monkeypatch.setattr(_worktree_mod, "_reuse_problem", reuse_problem)
        reused = tmp_path / ".worktrees" / SHA
        reused.mkdir(parents=True)
        call = asyncio.ensure_future(
            remove_worktrees(RunWorktrees(reused=[reused]), repo_root=tmp_path)
        )
        await _started(call)
        call.cancel()
        await _started(call)

        with caplog.at_level(logging.WARNING, logger="sprt_runner.worktree"):
            call.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(call, 2.0)

        assert removed == []
        assert stopped == [reused]
        assert f"git goes on removing {reused} by itself" in caplog.text
        assert "Those it reused are left" not in caplog.text


class TestAStopAfterTheRemovalsEnded:
    """The stop's word on what's left doesn't hang on how the removals ended."""

    @pytest.mark.asyncio
    async def test_removals_ended_by_an_interrupt_still_leave_word_of_what_is_left(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        # As a KeyboardInterrupt raised in them, by a second Ctrl-C while they
        # ran something synchronous: the stop goes on as any other.
        stop_waiting = _worktree_mod._stop_waiting  # pyright: ignore[reportPrivateUsage]
        removals = _worktree_mod._Removals  # pyright: ignore[reportPrivateUsage]
        made = tmp_path / ".worktrees" / SHA
        made.mkdir(parents=True)
        removing: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        removing.set_exception(KeyboardInterrupt())
        worktrees = RunWorktrees(made=[made], added=[made])

        with caplog.at_level(logging.WARNING, logger="sprt_runner.worktree"):
            try:
                await stop_waiting(
                    removing, worktrees, removals(), "after another interrupt", repo_root=tmp_path
                )
            except KeyboardInterrupt:
                pytest.fail("the interrupt went on before what's left was named")

        assert f"Those this run made that are left: {made}" in caplog.text


@pytest.mark.integration
class TestARemovalLeftToGit:
    """git removes a worktree in a session of its own, which a cancel stops waiting for, not ends.

    Ended part-way, it would leave a worktree that every later run refuses.
    asyncio would end it too, with SIGKILL, once its transport closed: so
    it's run outside asyncio's subprocesses, and looked at until it exits.
    These start real processes, as only real ones show that.
    """

    @pytest.mark.asyncio
    async def test_its_exit_code_and_what_it_said_come_back(self, tmp_path: Path) -> None:
        code, said = await _run_to_its_end(
            ("sh", "-c", "echo out; echo oops >&2; exit 3"), cwd=tmp_path, env=dict(os.environ)
        )

        assert (code, said) == (3, "oops\n")

    @pytest.mark.asyncio
    async def test_it_leads_a_session_of_its_own_and_reads_nothing(self, tmp_path: Path) -> None:
        script = (
            "import os, sys; "
            "sys.stderr.write(f'{os.getsid(0)} {os.getpid()} {os.getcwd()} {sys.stdin.read()!r}')"
        )

        code, said = await _run_to_its_end(
            (sys.executable, "-c", script), cwd=tmp_path, env=dict(os.environ)
        )

        sid, pid, cwd, read = said.split(" ")
        assert code == 0
        assert sid == pid
        assert Path(cwd).resolve() == tmp_path.resolve()
        assert read == "''"

    @pytest.mark.asyncio
    async def test_what_it_runs_writes_nothing_to_the_runners_output(
        self, tmp_path: Path, capfd: pytest.CaptureFixture[str]
    ) -> None:
        # The runner's stdout carries its JSON lines.
        code, said = await _run_to_its_end(
            ("sh", "-c", "echo out"), cwd=tmp_path, env=dict(os.environ)
        )

        assert (code, said) == (0, "")
        assert capfd.readouterr().out == ""

    @pytest.mark.asyncio
    async def test_without_a_temporary_file_it_still_runs(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # As with a full or read-only temporary directory: git's words are
        # lost, not the removal.
        def no_room() -> object:
            raise OSError(28, "No space left on device")

        monkeypatch.setattr(_worktree_mod.tempfile, "TemporaryFile", no_room)
        done = tmp_path / "done"

        code, said = await _run_to_its_end(
            ("sh", "-c", f"echo oops >&2; touch {shlex.quote(str(done))}; exit 3"),
            cwd=tmp_path,
            env=dict(os.environ),
        )

        assert (code, said) == (
            3,
            "what it said wasn't kept: no temporary file could be made for it",
        )
        assert done.exists()

    @pytest.mark.asyncio
    async def test_what_it_leaves_running_is_reaped_once_it_ends(self, tmp_path: Path) -> None:
        # Not left a zombie until the runner exits. Signal 0 sends nothing:
        # it only asks whether the process, a zombie included, is there.
        pid_file = tmp_path / "pid"
        script = f"echo $$ > {shlex.quote(str(pid_file))}; sleep 0.3"
        call = asyncio.ensure_future(
            _run_to_its_end(("sh", "-c", script), cwd=tmp_path, env=dict(os.environ))
        )
        deadline = time.monotonic() + 5
        while not pid_file.exists() or not pid_file.read_text().strip():
            assert time.monotonic() < deadline, "the process didn't start within 5 s"
            await asyncio.sleep(0.01)

        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call

        pid = int(pid_file.read_text())
        while True:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            assert time.monotonic() < deadline, f"{pid} was left unreaped"
            await asyncio.sleep(0.05)

    @pytest.mark.asyncio
    async def test_a_cancel_stops_the_wait_and_leaves_it_to_finish(self, tmp_path: Path) -> None:
        # It goes on writing what it says, which it couldn't into a pipe no
        # one reads any more.
        done = tmp_path / "done"
        script = f"sleep 0.3; echo later >&2; echo finished > {shlex.quote(str(done))}"
        call = asyncio.ensure_future(
            _run_to_its_end(("sh", "-c", script), cwd=tmp_path, env=dict(os.environ))
        )
        await asyncio.sleep(0.1)

        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call

        assert not done.exists()
        deadline = time.monotonic() + 5
        while not done.exists():
            assert time.monotonic() < deadline, "what was left didn't finish within 5 s"
            await asyncio.sleep(0.05)
        assert done.read_text() == "finished\n"

    @pytest.mark.asyncio
    async def test_a_lock_it_is_handed_is_held_until_it_exits(self, tmp_path: Path) -> None:
        # As a worktree's git directory, once the run has let go of it.
        locked = tmp_path / "locked"
        locked.mkdir()
        fd = _hold(locked)
        done = tmp_path / "done"
        call = asyncio.ensure_future(
            _run_to_its_end(
                ("sh", "-c", f"sleep 0.5; touch {shlex.quote(str(done))}"),
                cwd=tmp_path,
                env=dict(os.environ),
                holding=(fd,),
            )
        )
        await asyncio.sleep(0.1)
        os.close(fd)

        held_while_it_ran = _is_held(locked)
        code, _ = await call

        assert held_while_it_ran
        assert (code, done.exists()) == (0, True)
        assert not _is_held(locked)

    @pytest.mark.asyncio
    async def test_handed_a_lock_its_exit_code_and_what_it_said_still_come_back(
        self, tmp_path: Path
    ) -> None:
        fd = _hold(tmp_path)
        try:
            code, said = await _run_to_its_end(
                ("sh", "-c", "echo out; echo oops >&2; exit 3"),
                cwd=tmp_path,
                env=dict(os.environ),
                holding=(fd,),
            )
        finally:
            os.close(fd)

        assert (code, said) == (3, "oops\n")

    @pytest.mark.asyncio
    async def test_a_lock_handed_on_a_high_numbered_descriptor_changes_nothing_it_runs(
        self, tmp_path: Path
    ) -> None:
        # dash, /bin/sh on Debian and Ubuntu, reads a redirection of a
        # descriptor above 9 as an argument, and one of stdout: here it's
        # the sh found first, where there's one.
        env = dict(os.environ)
        dash = shutil.which("dash")
        if dash is not None:
            bin_dir = tmp_path / "bin"
            bin_dir.mkdir()
            (bin_dir / "sh").symlink_to(dash)
            env["PATH"] = f"{bin_dir}{os.pathsep}{env['PATH']}"
        locked = tmp_path / "locked"
        locked.mkdir()
        low = _hold(locked)
        fd = fcntl.fcntl(low, fcntl.F_DUPFD, 20)
        os.close(low)
        script = (
            "import os, sys; "
            "print(sys.argv[1:], os.path.exists(f'/dev/fd/{sys.argv[1]}'), file=sys.stderr)"
        )
        try:
            code, said = await _run_to_its_end(
                (sys.executable, "-c", script, str(fd)), cwd=tmp_path, env=env, holding=(fd,)
            )
        finally:
            os.close(fd)

        assert (code, said) == (0, f"['{fd}'] False\n")

    @pytest.mark.asyncio
    async def test_what_it_starts_does_not_hold_a_lock_it_is_handed(self, tmp_path: Path) -> None:
        # As a daemon git starts, which would hold it long after git is done,
        # and refuse every run at that commit meanwhile. Signal 0 sends
        # nothing: it only asks whether the child it left is still there.
        locked = tmp_path / "locked"
        locked.mkdir()
        fd = _hold(locked)
        left = tmp_path / "left"
        script = f"sleep 2 & echo $! > {shlex.quote(str(left))}"
        try:
            code, _ = await _run_to_its_end(
                ("sh", "-c", script), cwd=tmp_path, env=dict(os.environ), holding=(fd,)
            )
        finally:
            os.close(fd)

        child = int(left.read_text())
        os.kill(child, 0)
        assert code == 0
        assert not _is_held(locked)
        deadline = time.monotonic() + 5
        while True:
            try:
                os.kill(child, 0)
            except ProcessLookupError:
                break
            assert time.monotonic() < deadline, f"{child} didn't end within 5 s"
            await asyncio.sleep(0.05)

    @pytest.mark.parametrize(
        "sig", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP], ids=["int", "term", "hup"]
    )
    @pytest.mark.asyncio
    async def test_a_signal_to_what_holds_a_lock_ends_neither_it_nor_what_it_runs(
        self, tmp_path: Path, sig: signal.Signals
    ) -> None:
        # As `pkill -f` on the runner's interpreter sends one: git, ended
        # part-way, would leave a worktree every later run refuses, and the
        # lock, let go of, would no longer refuse a run at that commit. What
        # it runs takes those signals as it would have: none is ignored
        # there. The signal goes to the process this test started, which is
        # what it runs's parent.
        locked = tmp_path / "locked"
        locked.mkdir()
        fd = _hold(locked)
        parent, done = tmp_path / "parent", tmp_path / "done"
        script = (
            "import os, signal, sys, time; "
            "stops = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP); "
            "ignored = [signal.getsignal(s) == signal.SIG_IGN for s in stops]; "
            f"open({str(parent)!r}, 'w').write(str(os.getppid())); "
            "time.sleep(0.5); "
            f"open({str(done)!r}, 'w').write('done'); "
            "print(ignored, file=sys.stderr)"
        )
        call = asyncio.ensure_future(
            _run_to_its_end(
                (sys.executable, "-c", script),
                cwd=tmp_path,
                env=dict(os.environ),
                holding=(fd,),
            )
        )
        try:
            deadline = time.monotonic() + 5
            while not parent.exists() or not parent.read_text():
                assert time.monotonic() < deadline, "what it runs didn't start within 5 s"
                await asyncio.sleep(0.01)
        finally:
            os.close(fd)
        os.kill(int(parent.read_text()), sig)
        await asyncio.sleep(0.1)

        held_after_the_signal = _is_held(locked)
        code, said = await call

        assert held_after_the_signal
        assert (code, said, done.exists()) == (0, "[False, False, False]\n", True)
        assert not _is_held(locked)


class TestRemoveWorktreesThatHaveGone:
    """A reused worktree that's gone by the end of the run needs no check, nor any advice."""

    @pytest.mark.asyncio
    async def test_a_reused_worktree_removed_during_the_run_is_skipped(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        checked: list[Path] = []

        async def reuse_problem(repo_root: Path, path: Path, wanted: str) -> None:
            checked.append(path)

        monkeypatch.setattr(_worktree_mod, "_reuse_problem", reuse_problem)
        gone = tmp_path / ".worktrees" / SHA

        with (
            patch("asyncio.create_subprocess_exec", new_callable=AsyncMock) as mock_exec,
            caplog.at_level(logging.WARNING, logger="sprt_runner.worktree"),
        ):
            await remove_worktrees(RunWorktrees(reused=[gone]), repo_root=tmp_path)

        assert checked == []
        mock_exec.assert_not_called()
        assert caplog.text == ""


class TestARegistryThatIsNotUtf8:
    """An engines.json that isn't UTF-8 is one that can't be read, as any other.

    So a worktree's falls back to the repository's, and none of the codec's
    words reach the error line, which the web UI shows. So does one the JSON
    parser gives up on, nested too deep, or with too long a number.
    """

    @pytest.mark.parametrize(
        "text",
        ["[" * 10_000 + "]" * 10_000, "[" + "1" * 5_000 + "]"],
        ids=["nested-too-deep", "a-number-too-long"],
    )
    def test_one_the_parser_gives_up_on_falls_back_too(self, tmp_path: Path, text: str) -> None:
        worktree = tmp_path / ".worktrees" / SHA
        worktree.mkdir(parents=True)
        (worktree / "engines.json").write_text(text)
        (tmp_path / "engines.json").write_text(_registry("engines/x"))

        entries = _load_entries(worktree, tmp_path)

        assert [entry.id for entry in entries] == ["e0"]

    def test_a_worktrees_falls_back_to_the_repositorys(self, tmp_path: Path) -> None:
        worktree = tmp_path / ".worktrees" / SHA
        worktree.mkdir(parents=True)
        (worktree / "engines.json").write_bytes('[{"id": "café"}]'.encode("latin-1"))
        (tmp_path / "engines.json").write_text(_registry("engines/x"))

        entries = _load_entries(worktree, tmp_path)

        assert [entry.id for entry in entries] == ["e0"]

    def test_when_neither_can_be_read_the_log_says_why(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        worktree = tmp_path / ".worktrees" / SHA
        worktree.mkdir(parents=True)
        (worktree / "engines.json").write_bytes('[{"id": "café"}]'.encode("latin-1"))
        (tmp_path / "engines.json").write_bytes(b"\xe9")

        with (
            caplog.at_level(logging.WARNING, logger="sprt_runner.worktree"),
            pytest.raises(WorktreeError) as caught,
        ):
            _load_entries(worktree, tmp_path)

        assert str(caught.value) == (
            "neither the worktree's engines.json nor the repository's can be read: the runner's "
            "log says why"
        )
        assert "can't decode" in caplog.text

    def test_the_repositorys_own_says_so_too(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        (tmp_path / "engines.json").write_bytes(b"\xe9")

        with (
            caplog.at_level(logging.WARNING, logger="sprt_runner.worktree"),
            pytest.raises(WorktreeError) as caught,
        ):
            _load_entries(tmp_path, tmp_path)

        assert str(caught.value) == (
            "the repository's engines.json can't be read: the runner's log says why"
        )
        assert "can't decode" in caplog.text


class TestParseWorktrees:
    """Reading ``git worktree list --porcelain -z``."""

    def test_each_worktree_with_its_head_branch_lock_and_state(self) -> None:
        listed = _worktree_mod._parse_worktrees(  # pyright: ignore[reportPrivateUsage]
            _listing(
                ["worktree /repo", f"HEAD {SHA}", "branch refs/heads/main"],
                ["worktree /repo/.worktrees/x", f"HEAD {OTHER_SHA}", "detached", "locked"],
                ["worktree /gone", f"HEAD {SHA}", "detached", "prunable gitdir file points away"],
            )
        )

        assert [(w.path, w.head, w.branch, w.detached, w.locked, w.prunable) for w in listed] == [
            ("/repo", SHA, "refs/heads/main", False, False, False),
            ("/repo/.worktrees/x", OTHER_SHA, None, True, True, False),
            ("/gone", SHA, None, True, False, True),
        ]

    def test_a_path_with_spaces_and_newlines(self) -> None:
        listed = _worktree_mod._parse_worktrees(  # pyright: ignore[reportPrivateUsage]
            _listing(["worktree /a b/c\nd", f"HEAD {SHA}", "detached"])
        )

        assert [w.path for w in listed] == ["/a b/c\nd"]

    def test_nothing_listed(self) -> None:
        assert _worktree_mod._parse_worktrees("") == []  # pyright: ignore[reportPrivateUsage]


class TestResolveEnginePath:
    """Tests for resolving engine binary paths."""

    @pytest.mark.asyncio
    async def test_resolve_without_commit(self, tmp_path: Path) -> None:
        """Without a commit, resolves from current repo root."""
        import json

        registry = [
            {
                "id": "test-engine",
                "name": "Test Engine",
                "dir": "engines/test-engine",
                "build": None,
                "run": ".venv/bin/python -m test_engine",
            }
        ]
        registry_path = tmp_path / "engines.json"
        registry_path.write_text(json.dumps(registry))

        spec = EngineSpec(engine_id="test-engine", commit=None)
        run_cmd, engine_dir = await resolve_engine_path(
            spec, repo_root=tmp_path, worktrees=RunWorktrees()
        )
        assert run_cmd == ".venv/bin/python -m test_engine"
        assert engine_dir == tmp_path / "engines/test-engine"

    @pytest.mark.asyncio
    async def test_engine_not_in_registry(self, tmp_path: Path) -> None:
        """Unknown engine ID should raise WorktreeError."""
        import json

        registry: list[dict[str, str | None]] = [
            {
                "id": "other-engine",
                "name": "Other",
                "dir": "engines/other",
                "build": None,
                "run": "run_cmd",
            }
        ]
        registry_path = tmp_path / "engines.json"
        registry_path.write_text(json.dumps(registry))

        spec = EngineSpec(engine_id="nonexistent", commit=None)
        with pytest.raises(WorktreeError, match="Engine 'nonexistent' not found"):
            await resolve_engine_path(spec, repo_root=tmp_path, worktrees=RunWorktrees())

    @pytest.mark.asyncio
    async def test_missing_registry(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """Missing engines.json should raise WorktreeError, whose message names no path."""
        spec = EngineSpec(engine_id="test", commit=None)
        with (
            caplog.at_level(logging.WARNING, logger="sprt_runner.worktree"),
            pytest.raises(WorktreeError) as caught,
        ):
            await resolve_engine_path(spec, repo_root=tmp_path, worktrees=RunWorktrees())

        assert str(caught.value) == (
            "the repository's engines.json can't be read: the runner's log says why"
        )
        assert str(tmp_path / "engines.json") in caplog.text

    @pytest.mark.asyncio
    async def test_resolve_with_commit_creates_worktree(self, tmp_path: Path) -> None:
        """With a commit, should attempt to create a worktree."""
        import json

        registry = [
            {
                "id": "test-engine",
                "name": "Test",
                "dir": "engines/test-engine",
                "build": None,
                "run": "run_cmd",
            }
        ]
        registry_path = tmp_path / "engines.json"
        registry_path.write_text(json.dumps(registry))

        spec = EngineSpec(engine_id="test-engine", commit="abc123")
        worktree_path = tmp_path / ".worktrees" / SHA
        owned = RunWorktrees()

        def checkout(path: Path) -> None:
            (path / "engines.json").write_text(json.dumps(registry))

        with patch("asyncio.create_subprocess_exec", new=_FakeGit(tmp_path, on_add=checkout)):
            run_cmd, _engine_dir = await resolve_engine_path(
                spec, repo_root=tmp_path, worktrees=owned
            )
        assert run_cmd == "run_cmd"
        assert owned.made == [worktree_path]

    @pytest.mark.asyncio
    async def test_resolve_with_build_runs_build(self, tmp_path: Path) -> None:
        """If engine has a build command, it should be executed."""
        import json

        registry = [
            {
                "id": "test-engine",
                "name": "Test",
                "dir": "engines/test-engine",
                "build": "make build",
                "run": "./engine",
            }
        ]
        registry_path = tmp_path / "engines.json"
        registry_path.write_text(json.dumps(registry))

        # Create the engine directory
        engine_dir = tmp_path / "engines/test-engine"
        engine_dir.mkdir(parents=True, exist_ok=True)

        spec = EngineSpec(engine_id="test-engine", commit=None)

        mock_process = AsyncMock()
        mock_process.returncode = 0
        mock_process.communicate = AsyncMock(return_value=(b"build output", b""))

        with patch("asyncio.create_subprocess_exec", new_callable=AsyncMock) as mock_exec:
            mock_exec.return_value = mock_process
            run_cmd, _resolved_dir = await resolve_engine_path(
                spec, repo_root=tmp_path, worktrees=RunWorktrees()
            )
            assert run_cmd == "./engine"
            # Build should have been invoked
            mock_exec.assert_called_once()

    @pytest.mark.asyncio
    async def test_worktree_fallback_to_repo_root(self, tmp_path: Path) -> None:
        """When engines.json is missing in worktree, falls back to repo root."""
        import json

        registry = [
            {
                "id": "test-engine",
                "name": "Test",
                "dir": "engines/test-engine",
                "build": None,
                "run": "run_cmd",
            }
        ]
        # engines.json only in repo root, NOT in worktree
        registry_path = tmp_path / "engines.json"
        registry_path.write_text(json.dumps(registry))

        spec = EngineSpec(engine_id="test-engine", commit="abc123")
        worktree_path = tmp_path / ".worktrees" / SHA

        # The commit's checkout has no engines.json.
        with patch("asyncio.create_subprocess_exec", new=_FakeGit(tmp_path)):
            run_cmd, engine_dir = await resolve_engine_path(
                spec, repo_root=tmp_path, worktrees=RunWorktrees()
            )
        assert run_cmd == "run_cmd"
        # Engine dir should be resolved from worktree root
        assert engine_dir == worktree_path / "engines/test-engine"

    @pytest.mark.asyncio
    async def test_no_fallback_without_commit(self, tmp_path: Path) -> None:
        """Without a commit, missing engines.json should still raise."""
        spec = EngineSpec(engine_id="test", commit=None)
        with pytest.raises(WorktreeError, match=r"the repository's engines\.json can't be read"):
            await resolve_engine_path(spec, repo_root=tmp_path, worktrees=RunWorktrees())


class _Removal:
    """Stands in for ``_run_to_its_end`` under ``cleanup_worktree``: records each command.

    Attributes:
        calls: Each command, with the directory and environment it ran in.
        holding: The descriptors each was given to hold, as the lock on a
            worktree's git directory.
        held: Whether ``watching``, if given, was held locked while each ran.
    """

    def __init__(
        self,
        code: int = 0,
        said: str = "",
        error: Exception | None = None,
        watching: Path | None = None,
    ) -> None:
        self.calls: list[tuple[tuple[str, ...], Path, Mapping[str, str]]] = []
        self.holding: list[tuple[int, ...]] = []
        self.held: list[bool] = []
        self._code = code
        self._said = said
        self._error = error
        self._watching = watching

    async def __call__(
        self,
        argv: Sequence[str],
        *,
        cwd: Path,
        env: Mapping[str, str],
        holding: Sequence[int] = (),
    ) -> tuple[int, str]:
        self.calls.append((tuple(argv), cwd, env))
        self.holding.append(tuple(holding))
        if self._watching is not None:
            self.held.append(_is_held(self._watching))
        if self._error is not None:
            raise self._error
        return self._code, self._said


class TestCleanupWorktree:
    """Tests for worktree cleanup."""

    @pytest.mark.asyncio
    async def test_cleanup_runs_git_worktree_remove(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """cleanup_worktree should run git worktree remove --force, without a hook's GIT_DIR."""
        monkeypatch.setenv("GIT_DIR", "/elsewhere/.git")
        worktree_path = tmp_path / ".worktrees" / "abc123"
        worktree_path.mkdir(parents=True, exist_ok=True)
        removal = _Removal()
        monkeypatch.setattr(_worktree_mod, "_run_to_its_end", removal)

        await cleanup_worktree(worktree_path, repo_root=tmp_path)

        # Given once, --force leaves a worktree someone locked.
        [(argv, cwd, env)] = removal.calls
        assert argv == ("git", "worktree", "remove", "--force", str(worktree_path))
        assert cwd == tmp_path
        assert "GIT_DIR" not in env
        assert env["GIT_TERMINAL_PROMPT"] == "0"

    @pytest.mark.asyncio
    async def test_a_worktree_git_was_stopped_adding_is_removed_though_locked(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # git locks a worktree as it adds it ("initializing"), and unlocks it
        # once it's done. Given twice, --force removes it locked.
        worktree_path = tmp_path / ".worktrees" / "abc123"
        worktree_path.mkdir(parents=True, exist_ok=True)
        removal = _Removal()
        monkeypatch.setattr(_worktree_mod, "_run_to_its_end", removal)

        await cleanup_worktree(worktree_path, repo_root=tmp_path, even_locked=True)

        assert removal.calls[0][0] == (
            *("git", "worktree", "remove", "--force", "--force"),
            str(worktree_path),
        )

    @pytest.mark.asyncio
    async def test_without_force_git_may_refuse(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # As it does while the worktree has uncommitted changes or untracked files.
        worktree_path = tmp_path / ".worktrees" / "abc123"
        worktree_path.mkdir(parents=True, exist_ok=True)
        removal = _Removal()
        monkeypatch.setattr(_worktree_mod, "_run_to_its_end", removal)

        await cleanup_worktree(worktree_path, repo_root=tmp_path, force=False)

        assert removal.calls[0][0] == ("git", "worktree", "remove", str(worktree_path))

    @pytest.mark.asyncio
    async def test_cleanup_logs_warning_on_failure(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Failed worktree removal should log a warning, not raise."""
        worktree_path = tmp_path / ".worktrees" / "abc123"
        worktree_path.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(_worktree_mod, "_run_to_its_end", _Removal(1, "removal failed"))

        with caplog.at_level(logging.WARNING):
            await cleanup_worktree(worktree_path, repo_root=tmp_path)

        assert f"Failed to remove worktree at {worktree_path}: removal failed" in caplog.text

    @pytest.mark.asyncio
    async def test_cleanup_logs_warning_on_exception(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Unexpected exceptions during cleanup should be caught and logged."""
        worktree_path = tmp_path / ".worktrees" / "abc123"
        worktree_path.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(
            _worktree_mod, "_run_to_its_end", _Removal(error=OSError("git not found"))
        )

        with caplog.at_level(logging.WARNING):
            await cleanup_worktree(worktree_path, repo_root=tmp_path)

        assert any("Failed to remove worktree" in msg for msg in caplog.messages)

    @pytest.mark.parametrize("force", [True, False])
    @pytest.mark.asyncio
    async def test_a_symbolic_link_is_left_with_what_it_leads_to(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        force: bool,
    ) -> None:
        # git worktree remove would remove the worktree behind it, as when
        # someone put a link in place of the run's worktree while it ran.
        theirs = tmp_path / "theirs"
        theirs.mkdir()
        (theirs / "work.txt").write_text("someone's work\n")
        link = tmp_path / ".worktrees" / SHA
        link.parent.mkdir()
        link.symlink_to(theirs, target_is_directory=True)

        removal = _Removal()
        monkeypatch.setattr(_worktree_mod, "_run_to_its_end", removal)

        with caplog.at_level(logging.WARNING, logger="sprt_runner.worktree"):
            await cleanup_worktree(link, repo_root=tmp_path, force=force)

        assert removal.calls == []
        assert link.is_symlink()
        assert (theirs / "work.txt").read_text() == "someone's work\n"
        assert f"Leaving {link}: it's a symbolic link" in caplog.text

    @pytest.mark.asyncio
    async def test_cleanup_nonexistent_path_is_noop(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Cleaning up a path that doesn't exist should be a no-op."""
        worktree_path = tmp_path / ".worktrees" / "nonexistent"
        removal = _Removal()
        monkeypatch.setattr(_worktree_mod, "_run_to_its_end", removal)

        with caplog.at_level(logging.DEBUG):
            await cleanup_worktree(worktree_path, repo_root=tmp_path)

        assert removal.calls == []


class TestTheLockOfARemoval:
    """While git removes a worktree, the worktree's git directory is held locked, till git is done.

    The run locks it before git starts, and hands the lock to the process
    that runs git and waits for it, which holds it for as long as git runs,
    the run's own wait aside. A removal another run's git holds it for is
    left to that git. Where it can't be locked, the removal goes ahead
    without, as before.
    """

    @staticmethod
    def _git_dir(tmp_path: Path) -> Path:
        return tmp_path / ".git" / "worktrees" / WORKTREE_ID

    @pytest.mark.asyncio
    async def test_the_lock_on_the_worktrees_git_directory_is_handed_on(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        path = _checkout(tmp_path)
        git_dir = self._git_dir(tmp_path)
        seen: list[tuple[bool, bool]] = []
        handed: list[int] = []

        async def removal(
            argv: Sequence[str], *, cwd: Path, env: Mapping[str, str], holding: Sequence[int] = ()
        ) -> tuple[int, str]:
            handed.extend(holding)
            [fd] = holding
            seen.append((os.path.samestat(os.fstat(fd), os.stat(git_dir)), _is_held(git_dir)))
            return 0, ""

        monkeypatch.setattr(_worktree_mod, "_run_to_its_end", removal)

        with caplog.at_level(logging.INFO, logger="sprt_runner.worktree"):
            await cleanup_worktree(path, repo_root=tmp_path)

        assert seen == [(True, True)]
        assert f"Removing worktree at {path}" in caplog.messages
        # The run lets go of its own hold, and leaves nothing behind.
        with pytest.raises(OSError, match="Bad file descriptor"):
            os.fstat(handed[0])
        assert not _is_held(git_dir)
        assert sorted(p.name for p in git_dir.iterdir()) == ["HEAD", "commondir", "gitdir"]

    @pytest.mark.asyncio
    async def test_a_removal_git_refuses_leaves_nothing_held(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # As for a worktree someone locked while the run went on: git keeps
        # it, with its git directory, which nothing holds once git is done.
        path = _checkout(tmp_path)
        git_dir = self._git_dir(tmp_path)
        removal = _Removal(128, "fatal: cannot remove a locked working tree", watching=git_dir)
        monkeypatch.setattr(_worktree_mod, "_run_to_its_end", removal)

        await cleanup_worktree(path, repo_root=tmp_path)

        assert removal.held == [True]
        assert not _is_held(git_dir)

    @pytest.mark.asyncio
    async def test_a_stopped_wait_leaves_the_lock_to_git_until_it_is_done(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        path = _checkout(tmp_path)
        git_dir = self._git_dir(tmp_path)
        gits: list[int] = []
        started = asyncio.Event()

        async def removal(
            argv: Sequence[str], *, cwd: Path, env: Mapping[str, str], holding: Sequence[int] = ()
        ) -> tuple[int, str]:
            # What git's side inherits: the descriptor, and its lock with it.
            gits.extend(os.dup(fd) for fd in holding)
            started.set()
            await asyncio.Event().wait()
            return 0, ""

        monkeypatch.setattr(_worktree_mod, "_run_to_its_end", removal)
        call = asyncio.ensure_future(cleanup_worktree(path, repo_root=tmp_path))
        await started.wait()

        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call

        try:
            assert _is_held(git_dir)
        finally:
            for fd in gits:
                os.close(fd)
        # git is done, and the run held nothing more.
        assert not _is_held(git_dir)

    @pytest.mark.parametrize("failing", ["opening", "locking"])
    @pytest.mark.asyncio
    async def test_without_a_lock_the_removal_still_goes_ahead(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failing: str
    ) -> None:
        # As where the git directory can't be read, or on a file system
        # without locks.
        path = _checkout(tmp_path)
        if failing == "opening":
            _cannot_open(monkeypatch, self._git_dir(tmp_path))
        else:
            _cannot_lock(monkeypatch)
        removal = _Removal()
        monkeypatch.setattr(_worktree_mod, "_run_to_its_end", removal)

        await cleanup_worktree(path, repo_root=tmp_path)

        assert [argv for argv, _, _ in removal.calls] == [
            ("git", "worktree", "remove", "--force", str(path))
        ]
        assert removal.holding == [()]

    @pytest.mark.asyncio
    async def test_one_another_runs_removal_holds_is_left_to_it(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        # As when two runs at one commit remove it at once: a second git
        # would race the first through the same files.
        path = _checkout(tmp_path)
        held = _hold(self._git_dir(tmp_path))
        removal = _Removal()
        monkeypatch.setattr(_worktree_mod, "_run_to_its_end", removal)

        try:
            with caplog.at_level(logging.INFO, logger="sprt_runner.worktree"):
                await cleanup_worktree(path, repo_root=tmp_path)
        finally:
            os.close(held)

        assert removal.calls == []
        assert f"Leaving {path} to git, which is removing it for another run" in caplog.text

    @pytest.mark.asyncio
    async def test_a_run_looking_at_it_is_not_taken_for_a_removal(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        # Another run at that commit, checking it as the removal starts,
        # holds it shared. Here it holds it throughout, so the removal goes
        # ahead without the lock.
        path = _checkout(tmp_path)
        held = _hold(self._git_dir(tmp_path), fcntl.LOCK_SH)
        removal = _Removal()
        monkeypatch.setattr(_worktree_mod, "_run_to_its_end", removal)

        try:
            with caplog.at_level(logging.INFO, logger="sprt_runner.worktree"):
                await cleanup_worktree(path, repo_root=tmp_path)
        finally:
            os.close(held)

        assert [argv for argv, _, _ in removal.calls] == [
            ("git", "worktree", "remove", "--force", str(path))
        ]
        assert removal.holding == [()]
        assert "which is removing it for another run" not in caplog.text

    @pytest.mark.asyncio
    async def test_a_run_that_looks_for_a_moment_is_waited_out(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # As a run's look does: it lets go, well within the time the
        # removal gives it, and the removal takes the lock.
        path = _checkout(tmp_path)
        git_dir = self._git_dir(tmp_path)
        held = _hold(git_dir, fcntl.LOCK_SH)
        removal = _Removal(watching=git_dir)
        monkeypatch.setattr(_worktree_mod, "_run_to_its_end", removal)
        letting_go = threading.Timer(0.01, os.close, (held,))

        letting_go.start()
        try:
            await cleanup_worktree(path, repo_root=tmp_path)
        finally:
            letting_go.join()

        assert [len(fds) for fds in removal.holding] == [1]
        assert removal.held == [True]

    @pytest.mark.asyncio
    async def test_a_git_directory_that_does_not_name_the_worktree_back_is_not_locked(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The one its .git file names is another worktree's, whose removal
        # this isn't.
        path = _checkout(tmp_path)
        git_dir = self._git_dir(tmp_path)
        (git_dir / "gitdir").write_text(f"{tmp_path / 'elsewhere' / '.git'}\n")
        removal = _Removal(watching=git_dir)
        monkeypatch.setattr(_worktree_mod, "_run_to_its_end", removal)

        await cleanup_worktree(path, repo_root=tmp_path)

        assert removal.holding == [()]
        assert removal.held == [False]

    @pytest.mark.asyncio
    async def test_a_git_file_naming_what_no_path_can_be_is_removed_unlocked(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # A NUL in the name, which no path can hold: git decides what it is,
        # as it would without the lock.
        path = _checkout(tmp_path)
        (path / ".git").write_text("gitdir: /no\0where\n")
        removal = _Removal()
        monkeypatch.setattr(_worktree_mod, "_run_to_its_end", removal)

        await cleanup_worktree(path, repo_root=tmp_path)

        assert [argv for argv, _, _ in removal.calls] == [
            ("git", "worktree", "remove", "--force", str(path))
        ]
        assert removal.holding == [()]

    @pytest.mark.parametrize(
        ("locked", "said"),
        [
            pytest.param(
                True, ", and a run at that commit is refused until it's done", id="locked"
            ),
            # Its .git gone, it names no git directory to lock: nothing then
            # refuses such a run.
            pytest.param(
                False, ": a run at that commit should wait until it's done", id="unlocked"
            ),
        ],
    )
    @pytest.mark.asyncio
    async def test_when_the_wait_stops_the_log_says_whether_a_run_at_that_commit_is_refused(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        locked: bool,
        said: str,
    ) -> None:
        path = _checkout(tmp_path)
        if not locked:
            (path / ".git").unlink()

        async def removal(
            argv: Sequence[str], *, cwd: Path, env: Mapping[str, str], holding: Sequence[int] = ()
        ) -> tuple[int, str]:
            await asyncio.Event().wait()
            return 0, ""

        monkeypatch.setattr(_worktree_mod, "_run_to_its_end", removal)
        worktrees = RunWorktrees(made=[path], added=[path])
        call = asyncio.ensure_future(remove_worktrees(worktrees, repo_root=tmp_path))
        await _started(call)
        call.cancel()
        await _started(call)

        with caplog.at_level(logging.WARNING, logger="sprt_runner.worktree"):
            call.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(call, 2.0)

        line = next(line for line in caplog.text.splitlines() if "Stopped waiting" in line)
        assert line.endswith(
            "Stopped waiting for this run's worktrees to be removed, after another interrupt. "
            f"git goes on removing {path} by itself{said}"
        )

    @pytest.mark.asyncio
    async def test_a_removal_without_the_lock_says_a_run_at_that_commit_should_wait(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        # Said as it starts, before anything, such as the backend's SIGKILL,
        # could stop the run from saying it when the wait stops.
        path = _checkout(tmp_path)
        _cannot_lock(monkeypatch)
        monkeypatch.setattr(_worktree_mod, "_run_to_its_end", _Removal())

        with caplog.at_level(logging.INFO, logger="sprt_runner.worktree"):
            await cleanup_worktree(path, repo_root=tmp_path)

        assert (
            f"Removing worktree at {path}, without a lock on its git directory: a run at that "
            "commit should wait until git is done"
        ) in caplog.messages

    @pytest.mark.asyncio
    async def test_when_the_wait_stops_on_a_reused_ones_removal_a_run_is_said_to_be_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        # One the run reused is checked again, then removed, locked too.
        path = _checkout(tmp_path)

        async def removal(
            argv: Sequence[str], *, cwd: Path, env: Mapping[str, str], holding: Sequence[int] = ()
        ) -> tuple[int, str]:
            await asyncio.Event().wait()
            return 0, ""

        monkeypatch.setattr(_worktree_mod, "_run_to_its_end", removal)
        git = _FakeGit(tmp_path, listed=_detached(path))

        with (
            patch("asyncio.create_subprocess_exec", new=git),
            caplog.at_level(logging.WARNING, logger="sprt_runner.worktree"),
        ):
            call = asyncio.ensure_future(
                remove_worktrees(RunWorktrees(reused=[path]), repo_root=tmp_path)
            )
            await _started(call)
            call.cancel()
            await _started(call)
            call.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(call, 2.0)

        line = next(line for line in caplog.text.splitlines() if "Stopped waiting" in line)
        assert line.endswith(
            f"git goes on removing {path} by itself, and a run at that commit is refused until "
            "it's done"
        )

    @pytest.mark.asyncio
    async def test_an_unlocked_removal_after_a_locked_one_is_not_taken_for_one(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        # The run made two worktrees: the first's git directory is locked as
        # git removes it; the second, with no .git, has none to lock.
        first = _checkout(tmp_path)
        second = tmp_path / ".worktrees" / OTHER_SHA
        second.mkdir()

        async def removal(
            argv: Sequence[str], *, cwd: Path, env: Mapping[str, str], holding: Sequence[int] = ()
        ) -> tuple[int, str]:
            if argv[-1] == str(first):
                return 0, ""
            await asyncio.Event().wait()
            return 0, ""

        monkeypatch.setattr(_worktree_mod, "_run_to_its_end", removal)
        worktrees = RunWorktrees(made=[first, second], added=[first, second])
        call = asyncio.ensure_future(remove_worktrees(worktrees, repo_root=tmp_path))
        await _started(call)
        call.cancel()
        await _started(call)

        with caplog.at_level(logging.WARNING, logger="sprt_runner.worktree"):
            call.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(call, 2.0)

        line = next(line for line in caplog.text.splitlines() if "Stopped waiting" in line)
        assert line.endswith(
            f"git goes on removing {second} by itself: a run at that commit should wait until "
            "it's done"
        )
