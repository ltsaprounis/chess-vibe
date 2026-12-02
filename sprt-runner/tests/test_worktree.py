"""Tests for git worktree management."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
from collections.abc import Callable
from pathlib import Path
from typing import cast
from unittest.mock import ANY, AsyncMock, patch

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

    By default the commit resolves to ``SHA``, the worktree's git directory
    is ``<repo>/.git/worktrees/<WORKTREE_ID>``, nothing is under way, every
    file is tracked as usual, HEAD's reflog holds only ``SHA``, and the
    worktree has no refs of its own.
    ``--git-path`` names resolve under ``<repo>/gitdir``, so a test makes an
    operation look under way by creating that file there. ``status`` is
    what ``git status --porcelain -z`` prints: a NUL after each entry.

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
        refs_ambiguous: tuple[str, ...] = (),
        branches_named: tuple[str, ...] = (),
        ref_code: int = 1,
        unreachable: str = "",
        state_out: str | None = None,
        failing: str | None = None,
        add_code: int = 0,
        resolve_code: int = 1,
        resolve_err: str = "",
        owned: RunWorktrees | None = None,
        on_add: Callable[[Path], None] | None = None,
        git_dirs: dict[str, str] | None = None,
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
        self._refs_ambiguous = refs_ambiguous
        self._branches_named = branches_named
        self._ref_code = ref_code
        self._unreachable = unreachable
        self._state_out = state_out
        self._failing = failing
        self._add_code = add_code
        self._resolve_code = resolve_code
        self._resolve_err = resolve_err
        self._owned = owned
        self._on_add = on_add
        self._git_dirs = git_dirs or {}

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
            if self._resolves is None:
                quiet = self._resolve_code == 1 and "--quiet" in args
                return _GitResult(self._resolve_code, "", "" if quiet else self._resolve_err)
            return _GitResult(0, f"{self._resolves}\n")
        if args[0] == "rev-parse":
            if args[-1] in self._refs_present:
                return _GitResult(0, f"{args[-1]}\n")
            if args[-1] in self._refs_ambiguous:
                # Both a pseudoref and a branch, say: git names neither.
                return _GitResult(0, "", f"error: refname '{args[-1]}' is ambiguous")
            if args[-1] in self._branches_named:
                return _GitResult(0, f"refs/heads/{args[-1]}\n")
            failed = self._ref_code not in (0, 1)
            return _GitResult(self._ref_code, "", GIT_FAILURE if failed else "")
        if args[0] == "rev-list" and "--walk-reflogs" in args:
            return self._answer("reflog", self._reflog)
        if args[0] == "rev-list":
            return self._answer("rev-list", self._unreachable)
        if args[:2] == ("worktree", "list"):
            return self._answer("list", self._listed)
        if "status" in args:
            return self._answer("status", self._status)
        if args[0] == "ls-files":
            return self._answer("files", self._files)
        if args[0] == "for-each-ref":
            return self._answer("refs", self._own_refs)
        if args[:2] == ("worktree", "add"):
            self.owned_at_add = None if self._owned is None else list(self._owned.made)
            path = Path(args[-2])
            assert path.resolve().is_relative_to(self._repo.resolve()), args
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
    directory whose ``gitdir`` file links back to it.
    """
    path = tmp_path / ".worktrees" / name
    path.mkdir(parents=True)
    git_dir = tmp_path / ".git" / "worktrees" / WORKTREE_ID
    git_dir.mkdir(parents=True, exist_ok=True)
    (git_dir / "gitdir").write_text(f"{path / '.git'}\n")
    (path / ".git").write_text(f"gitdir: {git_dir}\n")
    (path / "work.txt").write_text("someone's work\n")
    return path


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
    """How the runner asks git for the commit ``commit`` names; not ``quiet`` when asking why."""
    name = commit if commit.startswith(":/") else f"{commit}^{{commit}}"
    return ("rev-parse", "--verify", *(("--quiet",) if quiet else ()), "--end-of-options", name)


RESOLVE = _resolve()
REFS = ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD")

# How a refusal starts.
EXISTS = f"the worktree directory for commit {SHA} already exists"

# The advice for a worktree git can't use as it is.
INSPECT = _worktree_mod._INSPECT  # pyright: ignore[reportPrivateUsage]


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
        assert git.calls == [RESOLVE, ("worktree", "add", "--detach", "--", str(path), SHA)]
        assert git.owned_at_add == [path]
        assert owned.made == [path]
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
        assert git.calls[1] == ("worktree", "add", "--detach", "--", str(result), SHA)
        assert sorted(p.name for p in tmp_path.iterdir()) == ["repo"]

    @pytest.mark.asyncio
    async def test_a_checkout_that_fails_stays_owned_for_the_cleanup(self, tmp_path: Path) -> None:
        owned = RunWorktrees()
        git = _FakeGit(tmp_path, add_code=128, owned=owned)

        with (
            patch("asyncio.create_subprocess_exec", new=git),
            pytest.raises(WorktreeError, match="Failed to create worktree"),
        ):
            await _create_worktree(tmp_path, "abc123", owned)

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

        assert str(caught.value) == "'abc123' doesn't name exactly one commit in this repository"
        assert git.calls == [RESOLVE, _resolve(quiet=False)]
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
        assert git.calls == [RESOLVE]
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
        state = git.calls[4]
        assert git.calls == [
            RESOLVE,
            ("worktree", "list", "--porcelain", "-z"),
            ("rev-parse", "--absolute-git-dir"),
            ("rev-parse", "--git-common-dir"),
            state,
            *(
                (
                    "rev-parse",
                    "--quiet",
                    "--verify",
                    "--symbolic-full-name",
                    "--end-of-options",
                    ref,
                )
                for ref in REFS
            ),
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
        assert git.cwds == [repo, repo, inside, repo, *[inside] * 8, repo]
        ceiling = str(path.parent)
        assert git.ceilings == [None, None, ceiling, None, *[ceiling] * 8, None]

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

        assert len(git.envs) == 13
        for env in git.envs:
            assert env is not None
            assert not {"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"} & env.keys()
            assert env["SPRT_RUNNER_TEST_KEPT"] == "kept"
            # git runs outside the terminal's foreground group, where a
            # prompt would stop it: it says what it needed instead.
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

        assert len(git.envs) == 13
        for env in git.envs:
            assert env is not None
            assert {name: env.get(name) for name in config} == config

    @pytest.mark.parametrize("held_as", ["made", "reused"])
    @pytest.mark.asyncio
    async def test_the_heads_of_the_other_worktrees_the_run_made_or_reused_hold_nothing(
        self, tmp_path: Path, held_as: str
    ) -> None:
        # As the base's worktree, made first: the run removes it with this
        # one, so a commit only it holds would go too, as would this one's reflog.
        path = _checkout(tmp_path)
        other = tmp_path / ".worktrees" / OTHER_SHA
        other.mkdir()
        (other / ".git").write_text("gitdir: elsewhere\n")
        linked = tmp_path / ".worktrees" / ("d" * 40)
        linked.mkdir()
        (linked / ".git").symlink_to(other / ".git")
        missing = tmp_path / ".worktrees" / ("c" * 40)
        owned = RunWorktrees(made=[linked, missing])
        if held_as == "made":
            owned.made.append(other)
        else:
            owned.reused.append(other)
        the_other = tmp_path / ".git" / "worktrees" / "the-other"
        git = _FakeGit(tmp_path, listed=_detached(path), git_dirs={str(other): str(the_other)})

        with patch("asyncio.create_subprocess_exec", new=git):
            result = await _create_worktree(tmp_path, "abc123", owned)

        assert result == path
        exclude_other = "--exclude=worktrees/the-other/HEAD"
        assert git.calls[-1] == (
            *("rev-list", "--max-count=1", SHA, "--not", EXCLUDE, exclude_other, "--all"),
        )
        # Only the other worktree, whose .git is a file, was asked about.
        asked = [cwd for cwd in git.cwds if cwd != str(path)]
        assert str(other) in asked
        assert str(linked) not in asked
        assert str(missing) not in asked

    @pytest.mark.parametrize(
        ("ignored", "reused"),
        [
            pytest.param(
                "!! engines/x/.venv/\0!! engines/x/run.log\0!! engines/y/build/\0",
                True,
                id="in-the-engines-directories",
            ),
            pytest.param("!! engines/z/build/\0", False, id="only-the-repositorys-registry"),
            pytest.param("!! engines/xy/build/\0", False, id="a-directory-sharing-a-prefix"),
            pytest.param("!! engines/\0", False, id="above-them"),
        ],
    )
    @pytest.mark.asyncio
    async def test_ignored_files_count_as_build_output_only_in_an_engines_directory(
        self, tmp_path: Path, ignored: str, reused: bool
    ) -> None:
        # As the worktree's own registry lists them, since that's what its
        # builds read.
        path = _checkout(tmp_path)
        (path / "engines.json").write_text(_registry("engines/x", "./engines/y/"))
        (tmp_path / "engines.json").write_text(_registry("engines/z"))
        owned = RunWorktrees()
        git = _FakeGit(tmp_path, listed=_detached(path), status=ignored)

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
                "rev-list --no-walk --reflog --single-worktree` does)",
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
                # With no registry, no ignored file is in an engine's directory.
                {"status": "!! .env\0!! local_docs/\0"},
                "it holds ignored files outside the engines' directories, which may not be "
                "build output.",
                "(.env, local_docs/). To clear it, move out any you want to keep, then keep any "
                "commit made there",
                id="ignored-files",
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
        advice: str,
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
        assert advice in caplog.text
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
                # As when it, or the repository, was moved by hand.
                "file",
                "",
                "git doesn't list it at this path",
                INSPECT,
                id="unregistered-with-a-git-file",
            ),
            pytest.param(
                "file",
                _listing(["worktree /somewhere/else", f"HEAD {SHA}", "detached"]),
                "git doesn't list it at this path",
                INSPECT,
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
                INSPECT,
                id="listed-twice",
            ),
            pytest.param(
                # Whatever its .git looks like: git knows better.
                "file",
                _detached(PATH, SHA, "prunable gitdir file points to non-existent location"),
                "git can't open it",
                INSPECT,
                id="prunable",
            ),
            pytest.param(
                # git never calls a locked worktree prunable.
                "missing",
                _detached(PATH, SHA, "locked on a drive"),
                "git can't open it",
                INSPECT,
                id="no-git-file-locked",
            ),
            pytest.param(
                # git lists both faults this way; the .git comes first.
                "missing",
                _detached(PATH, NULL_SHA, "prunable gitdir file points to non-existent location"),
                "git can't open it",
                INSPECT,
                id="no-git-file-and-no-head",
            ),
            pytest.param(
                "directory",
                _detached(PATH),
                "git can't open it",
                INSPECT,
                id="git-directory",
            ),
            pytest.param(
                "symlink",
                _detached(PATH),
                "its .git is a symbolic link",
                INSPECT,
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
                INSPECT,
                id="damaged-head",
            ),
            pytest.param(
                "file",
                _detached(PATH, NULL_SHA),
                "git can't read its HEAD",
                INSPECT,
                id="missing-head",
            ),
            pytest.param(
                "file",
                _listing([f"worktree {PATH}", f"HEAD {NULL_SHA}", "locked mine"]),
                "git can't read its HEAD",
                INSPECT,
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
        advice: str,
    ) -> None:
        # Run in it, git would look further up, find the repository the
        # worktree sits in, and answer for that instead. git has a remedy for
        # each of these states, but each fits only some, and the wrong one
        # can cut a git directory off from its worktree, for a prune to
        # delete: the advice is to look by hand, and only what's safe.
        path = _checkout(tmp_path)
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
        assert advice in caplog.text
        assert not [word for word in ("repair", "update-ref", "remove") if word in caplog.text]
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
        # Given a merge and a branch called MERGE_HEAD, git names neither.
        path = _checkout(tmp_path)
        git = _FakeGit(tmp_path, listed=_detached(path), refs_ambiguous=("MERGE_HEAD",))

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

    @pytest.mark.parametrize(
        "ref_code", [pytest.param(128, id="error"), pytest.param(-9, id="killed-by-a-signal")]
    )
    @pytest.mark.asyncio
    async def test_a_ref_check_git_fails_is_a_refusal(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture, ref_code: int
    ) -> None:
        # 1 means the ref is absent; anything else means git couldn't tell,
        # as when a signal kills it, which asyncio reports as a negative code.
        path = _checkout(tmp_path)
        git = _FakeGit(tmp_path, listed=_detached(path), ref_code=ref_code)

        with (
            patch("asyncio.create_subprocess_exec", new=git),
            caplog.at_level(logging.WARNING, logger="sprt_runner.worktree"),
            pytest.raises(WorktreeError, match="but git couldn't read its state"),
        ):
            await _create_worktree(tmp_path, "abc123", RunWorktrees())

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
        # Every check would read that other worktree's state.
        path = _checkout(tmp_path)
        other = tmp_path / ".git" / "worktrees" / "other"
        other.mkdir()
        (other / "gitdir").write_text(f"{tmp_path / 'other' / '.git'}\n")
        (tmp_path / "other").mkdir()
        (tmp_path / "other" / ".git").write_text(f"gitdir: {other}\n")
        git = _FakeGit(tmp_path, listed=_detached(path), git_dir=str(other))

        with (
            patch("asyncio.create_subprocess_exec", new=git),
            caplog.at_level(logging.WARNING, logger="sprt_runner.worktree"),
            pytest.raises(WorktreeError, match="but git can't open it"),
        ):
            await _create_worktree(tmp_path, "abc123", RunWorktrees())

        assert INSPECT in caplog.text
        assert not any("status" in call or call[0] == "ls-files" for call in git.calls)

    @pytest.mark.parametrize("old_directory", ["gone", "still-there"])
    @pytest.mark.asyncio
    async def test_a_worktree_moved_here_by_hand_is_left_to_be_looked_at(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture, old_directory: str
    ) -> None:
        # Its git directory still names where it was. git worktree repair
        # would point its .git at this path's own registration instead,
        # leaving that git directory, and the commits only it holds, to a
        # prune; and moving it back fits only if the old directory is gone.
        path = _checkout(tmp_path)
        mine = tmp_path / ".git" / "worktrees" / "mine"
        mine.mkdir()
        (mine / "gitdir").write_text(f"{tmp_path / '.worktrees' / 'mine' / '.git'}\n")
        if old_directory == "still-there":
            (tmp_path / ".worktrees" / "mine").mkdir()
        git = _FakeGit(tmp_path, listed=_detached(path), git_dir=str(mine))

        with (
            patch("asyncio.create_subprocess_exec", new=git),
            caplog.at_level(logging.WARNING, logger="sprt_runner.worktree"),
            pytest.raises(WorktreeError, match="but git can't open it"),
        ):
            await _create_worktree(tmp_path, "abc123", RunWorktrees())

        assert INSPECT in caplog.text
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
        theirs = tmp_path / "theirs" / ".git" / "worktrees" / "x"
        theirs.mkdir(parents=True)
        (theirs / "gitdir").write_text(f"{path / '.git'}\n")
        git = _FakeGit(tmp_path, listed=_detached(path), git_dir=str(theirs))

        with (
            patch("asyncio.create_subprocess_exec", new=git),
            caplog.at_level(logging.WARNING, logger="sprt_runner.worktree"),
            pytest.raises(WorktreeError, match="but git can't open it"),
        ):
            await _create_worktree(tmp_path, "abc123", RunWorktrees())

        assert INSPECT in caplog.text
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

        assert INSPECT in caplog.text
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
        assert git.calls == [RESOLVE]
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

        assert git.calls == [RESOLVE]
        assert path.is_symlink()


# A process id no system hands out, so that nothing real is ever signalled.
_FAKE_PID = 4_200_001


class _GroupProcess:
    """A process leading a group of its own, which ``group`` stands in for.

    Told to end, it writes the rest of its output, so it exits, and the group
    empties, only once that's read.
    """

    def __init__(self, group: _Group) -> None:
        self.pid = _FAKE_PID
        self.returncode: int | None = None
        self.reads = 0
        self._group = group

    async def communicate(self) -> tuple[bytes, bytes]:
        self.reads += 1
        await self._group.done.wait()
        self._group.empty.set()
        self.returncode = -15 if self._group.sent else 0
        return b"the rest", b""

    async def wait(self) -> int:
        if self.returncode is None:
            await self._group.empty.wait()
            self.returncode = -15 if self._group.sent else 0
        return self.returncode


class _Group:
    """Stands in for the process group a ``_GroupProcess`` leads, and for signalling it.

    SIGTERM tells its process to end, unless it ``ignores_sigterm``, and
    SIGKILL empties it at once.

    Attributes:
        sent: Each signal sent to the group, and to which group.
        done: Set once its process may end: on a signal, or by ``finish``.
        empty: Set once nothing is left in the group.
    """

    def __init__(self, *, ignores_sigterm: bool = False) -> None:
        self.sent: list[tuple[int, signal.Signals]] = []
        self.done = asyncio.Event()
        self.empty = asyncio.Event()
        self._ignores_sigterm = ignores_sigterm

    def finish(self) -> None:
        """Let its process end of its own accord."""
        self.done.set()

    def signal(self, pgid: int, sig: signal.Signals) -> None:
        self.sent.append((pgid, sig))
        if sig == signal.SIGKILL:
            self.done.set()
            self.empty.set()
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
    async def test_git_leads_a_group_of_its_own_and_reads_nothing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The group stays in the runner's session. On a terminal, a group
        # that isn't the foreground one is stopped as it reads.
        group = _Group()
        started: list[dict[str, object]] = []
        self._patch(monkeypatch, group, started)
        group.finish()

        code, out, _ = await _worktree_mod._git(tmp_path, "status")  # pyright: ignore[reportPrivateUsage]

        assert (code, out) == (0, "the rest")
        assert started[0]["argv"] == ("git", "status")
        assert started[0]["process_group"] == 0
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
        # Asked of the process's session, which signals nothing.
        id_taken = _worktree_mod._id_taken  # pyright: ignore[reportPrivateUsage]

        assert id_taken(os.getpid())
        assert not id_taken(_FAKE_PID)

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
    async def test_a_build_runs_in_its_engines_directory_leading_a_group_of_its_own(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        group = _Group()
        started: list[dict[str, object]] = []
        self._patch(monkeypatch, group, started)
        group.finish()

        await _build_engine(tmp_path, "make build")

        assert started[0]["argv"] == ("sh", "-c", "make build")
        assert started[0]["cwd"] == str(tmp_path)
        assert started[0]["process_group"] == 0
        assert started[0]["stdin"] == asyncio.subprocess.DEVNULL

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
        assert git.calls == [_resolve("main"), _resolve("v1")]

    @pytest.mark.asyncio
    async def test_a_search_of_commit_messages_is_looked_up_as_it_is(self, tmp_path: Path) -> None:
        # git reads everything after :/ as a pattern, so nothing can follow it.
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
    async def test_a_name_no_single_commit_has_is_refused_with_gits_reason_in_the_log(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        # --quiet keeps git from saying, as that two commits' names start
        # that way, so it's asked again.
        ambiguous = "error: short object ID abc1 is ambiguous\nhint:   abc1234 commit one"
        git = _FakeGit(tmp_path, resolves=None, resolve_err=ambiguous)

        with (
            patch("asyncio.create_subprocess_exec", new=git),
            caplog.at_level(logging.WARNING, logger="sprt_runner.worktree"),
            pytest.raises(WorktreeError) as caught,
        ):
            await resolve_commits(
                [EngineSpec(engine_id="a", commit="abc1"), EngineSpec(engine_id="b", commit="v1")],
                repo_root=tmp_path,
            )

        assert str(caught.value) == "'abc1' doesn't name exactly one commit in this repository"
        assert git.calls == [_resolve("abc1"), _resolve("abc1", quiet=False)]
        assert "short object ID abc1 is ambiguous" in caplog.text
        assert "abc1234 commit one" in caplog.text

    @pytest.mark.parametrize("code", [128, -9])
    @pytest.mark.asyncio
    async def test_a_name_git_cannot_look_up_is_refused_with_gits_reason_in_the_log(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture, code: int
    ) -> None:
        # As in a repository git won't open, which it says even with --quiet.
        dubious = "fatal: detected dubious ownership in repository at '/abs/repo'"
        git = _FakeGit(tmp_path, resolves=None, resolve_code=code, resolve_err=dubious)

        with (
            patch("asyncio.create_subprocess_exec", new=git),
            caplog.at_level(logging.WARNING, logger="sprt_runner.worktree"),
            pytest.raises(WorktreeError) as caught,
        ):
            await resolve_commits([EngineSpec(engine_id="a", commit="abc123")], repo_root=tmp_path)

        assert str(caught.value) == (
            "git couldn't look up 'abc123' in this repository: the runner's log has its reason"
        )
        assert git.calls == [RESOLVE]
        assert dubious in caplog.text


class TestRemoveWorktrees:
    """At its end the run removes what it made, and what it reused only while that's still clean."""

    @staticmethod
    def _patch(
        monkeypatch: pytest.MonkeyPatch, problems: dict[Path, object]
    ) -> tuple[list[tuple[Path, str, RunWorktrees]], list[tuple[Path, bool]]]:
        checked: list[tuple[Path, str, RunWorktrees]] = []
        removed: list[tuple[Path, bool]] = []

        async def reuse_problem(
            repo_root: Path, path: Path, wanted: str, worktrees: RunWorktrees
        ) -> object:
            checked.append((path, wanted, worktrees))
            problem = problems[path]
            if isinstance(problem, Exception):
                raise problem
            return problem

        async def cleanup(path: Path, *, repo_root: Path, force: bool = True) -> None:
            removed.append((path, force))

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
        worktrees = RunWorktrees(made=[made], reused=[changed, broken, clean])

        with caplog.at_level(logging.WARNING, logger="sprt_runner.worktree"):
            await remove_worktrees(worktrees, repo_root=tmp_path)

        # What the run made goes with its build output; what it reused goes
        # without --force, which git refuses if it changes in between.
        assert removed == [(made, True), (clean, False)]
        assert [(path, wanted) for path, wanted, _ in checked] == [
            (changed, changed.name),
            (broken, broken.name),
            (clean, clean.name),
        ]
        assert all(passed is worktrees for _, _, passed in checked)
        assert (
            f"Leaving {changed}, which this run reused, as it is: it has uncommitted changes "
            "(notes.txt) now. To clear it, commit them on a branch"
        ) in caplog.text
        assert f"Leaving {broken}: couldn't check it again" in caplog.text


class TestRemoveWorktreesThatHaveGone:
    """A reused worktree that's gone by the end of the run needs no check, nor any advice."""

    @pytest.mark.asyncio
    async def test_a_reused_worktree_removed_during_the_run_is_skipped(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        checked: list[Path] = []

        async def reuse_problem(
            repo_root: Path, path: Path, wanted: str, worktrees: RunWorktrees
        ) -> None:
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
    async def test_missing_registry(self, tmp_path: Path) -> None:
        """Missing engines.json should raise WorktreeError."""
        spec = EngineSpec(engine_id="test", commit=None)
        with pytest.raises(WorktreeError, match="Cannot read registry"):
            await resolve_engine_path(spec, repo_root=tmp_path, worktrees=RunWorktrees())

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
        with pytest.raises(WorktreeError, match="Cannot read registry"):
            await resolve_engine_path(spec, repo_root=tmp_path, worktrees=RunWorktrees())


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

        mock_process = AsyncMock()
        mock_process.returncode = 0
        mock_process.communicate = AsyncMock(return_value=(b"", b""))

        with patch("asyncio.create_subprocess_exec", new_callable=AsyncMock) as mock_exec:
            mock_exec.return_value = mock_process
            await cleanup_worktree(worktree_path, repo_root=tmp_path)

            mock_exec.assert_called_once_with(
                "git",
                "worktree",
                "remove",
                "--force",
                str(worktree_path),
                cwd=str(tmp_path),
                env=ANY,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                process_group=0,
            )
            assert "GIT_DIR" not in mock_exec.call_args.kwargs["env"]

    @pytest.mark.asyncio
    async def test_without_force_git_may_refuse(self, tmp_path: Path) -> None:
        # As it does while the worktree has uncommitted changes or untracked files.
        worktree_path = tmp_path / ".worktrees" / "abc123"
        worktree_path.mkdir(parents=True, exist_ok=True)

        mock_process = AsyncMock()
        mock_process.returncode = 0
        mock_process.communicate = AsyncMock(return_value=(b"", b""))

        with patch("asyncio.create_subprocess_exec", new_callable=AsyncMock) as mock_exec:
            mock_exec.return_value = mock_process
            await cleanup_worktree(worktree_path, repo_root=tmp_path, force=False)

        assert mock_exec.call_args.args == ("git", "worktree", "remove", str(worktree_path))

    @pytest.mark.asyncio
    async def test_cleanup_logs_warning_on_failure(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Failed worktree removal should log a warning, not raise."""
        worktree_path = tmp_path / ".worktrees" / "abc123"
        worktree_path.mkdir(parents=True, exist_ok=True)

        mock_process = AsyncMock()
        mock_process.returncode = 1
        mock_process.communicate = AsyncMock(return_value=(b"", b"removal failed"))

        with patch("asyncio.create_subprocess_exec", new_callable=AsyncMock) as mock_exec:
            mock_exec.return_value = mock_process
            with caplog.at_level(logging.WARNING):
                await cleanup_worktree(worktree_path, repo_root=tmp_path)

        assert any("Failed to remove worktree" in msg for msg in caplog.messages)

    @pytest.mark.asyncio
    async def test_cleanup_logs_warning_on_exception(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Unexpected exceptions during cleanup should be caught and logged."""
        worktree_path = tmp_path / ".worktrees" / "abc123"
        worktree_path.mkdir(parents=True, exist_ok=True)

        with (
            patch(
                "asyncio.create_subprocess_exec",
                new_callable=AsyncMock,
                side_effect=OSError("git not found"),
            ),
            caplog.at_level(logging.WARNING),
        ):
            await cleanup_worktree(worktree_path, repo_root=tmp_path)

        assert any("Failed to remove worktree" in msg for msg in caplog.messages)

    @pytest.mark.parametrize("force", [True, False])
    @pytest.mark.asyncio
    async def test_a_symbolic_link_is_left_with_what_it_leads_to(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture, force: bool
    ) -> None:
        # git worktree remove would remove the worktree behind it, as when
        # someone put a link in place of the run's worktree while it ran.
        theirs = tmp_path / "theirs"
        theirs.mkdir()
        (theirs / "work.txt").write_text("someone's work\n")
        link = tmp_path / ".worktrees" / SHA
        link.parent.mkdir()
        link.symlink_to(theirs, target_is_directory=True)

        with (
            patch("asyncio.create_subprocess_exec", new_callable=AsyncMock) as mock_exec,
            caplog.at_level(logging.WARNING, logger="sprt_runner.worktree"),
        ):
            await cleanup_worktree(link, repo_root=tmp_path, force=force)

        mock_exec.assert_not_called()
        assert link.is_symlink()
        assert (theirs / "work.txt").read_text() == "someone's work\n"
        assert f"Leaving {link}: it's a symbolic link" in caplog.text

    @pytest.mark.asyncio
    async def test_cleanup_nonexistent_path_is_noop(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Cleaning up a path that doesn't exist should be a no-op."""
        worktree_path = tmp_path / ".worktrees" / "nonexistent"

        with patch("asyncio.create_subprocess_exec", new_callable=AsyncMock) as mock_exec:
            with caplog.at_level(logging.DEBUG):
                await cleanup_worktree(worktree_path, repo_root=tmp_path)

            mock_exec.assert_not_called()
