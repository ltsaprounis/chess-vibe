"""Tests for git worktree management.

The unit tests stand a fake in for ``asyncio.create_subprocess_exec``, so
no git or build runs. The ``integration`` tests run the real git in
repositories under ``tmp_path``, with every ``GIT_*`` variable cleared first.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from sprt_runner.worktree import (
    REPOSITORY_VARIABLES,
    EngineSpec,
    RunWorktrees,
    WorktreeError,
    parse_engine_spec,
    resolve_commit,
    resolve_engine_path,
    resolve_spec,
)

SHA = "a1b2c3d4e5f6a7b8c9d0" * 2
OTHER_SHA = "0123456789abcdef0123" * 2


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


# ---------------------------------------------------------------------------
# A fake for asyncio.create_subprocess_exec
# ---------------------------------------------------------------------------


@dataclass
class _Call:
    """A subprocess the code under test started."""

    argv: tuple[str, ...]
    cwd: str | None
    env: dict[str, str] | None


@dataclass
class _Process:
    """A finished subprocess with set output."""

    returncode: int
    stdout: str | bytes = ""
    stderr: str | bytes = ""

    async def communicate(self) -> tuple[bytes, bytes]:
        def _bytes(output: str | bytes) -> bytes:
            return output.encode() if isinstance(output, str) else output

        return _bytes(self.stdout), _bytes(self.stderr)


@dataclass
class _FakeGit:
    """Answers as git in a healthy repository would, and records every call.

    ``rev-parse`` resolves the names in ``commits``, and a full SHA among
    their values to itself, and warns with ``warning`` when not ``--quiet``.
    ``worktree add`` writes the ``.git`` file git would, but only inside
    ``sandbox``, and ``worktree remove`` deletes nothing. ``loud``, ``add``
    and ``remove`` can replace the answers to the lookup without ``--quiet``
    and to those two, and ``build`` answers any other command, such as a
    build's ``sh -c``.
    """

    sandbox: Path
    commits: dict[str, str] = field(default_factory=dict[str, str])
    warning: str = ""
    loud: _Process | None = None
    add: Callable[[Path], _Process] | None = None
    remove: _Process = field(default_factory=lambda: _Process(0))
    build: _Process = field(default_factory=lambda: _Process(0))
    calls: list[_Call] = field(default_factory=list[_Call])

    async def __call__(
        self,
        *argv: str,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        **_: object,
    ) -> _Process:
        self.calls.append(_Call(argv, cwd, env))
        if argv[0] != "git":
            return self.build
        if "rev-parse" in argv:
            return self._rev_parse(argv)
        if argv[1:3] == ("worktree", "add"):
            path = Path(argv[-2])
            assert path.resolve().is_relative_to(self.sandbox.resolve()), path
            if self.add is not None:
                return self.add(path)
            (path / ".git").write_text("gitdir: elsewhere\n")
            return _Process(0)
        if argv[1:3] == ("worktree", "remove"):
            return self.remove
        raise AssertionError(f"unexpected git call: {argv}")

    def _rev_parse(self, argv: tuple[str, ...]) -> _Process:
        name = argv[-1].removesuffix("^{commit}")
        sha = self.commits.get(name) or (name if name in self.commits.values() else None)
        quiet = "--quiet" in argv
        if not quiet and self.loud is not None:
            return self.loud
        if sha is None:
            return (
                _Process(1) if quiet else _Process(128, stderr="fatal: Needed a single revision\n")
            )
        return _Process(0, f"{sha}\n", "" if quiet else self.warning)

    def git(self, *words: str) -> list[_Call]:
        """The git calls whose argv starts with ``git`` and then ``words``."""
        return [c for c in self.calls if c.argv[: len(words) + 1] == ("git", *words)]

    def removals(self) -> list[str]:
        """The path of each ``git worktree remove``, in order."""
        return [c.argv[-1] for c in self.git("worktree", "remove")]


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """An empty directory standing for the repository's root."""
    root = tmp_path / "repo"
    root.mkdir()
    return root


@pytest.fixture(autouse=True)
def in_tmp_path(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Run each test in ``tmp_path``, where a path that lost its root would land."""
    monkeypatch.chdir(tmp_path)


@pytest.fixture
def git(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> _FakeGit:
    """Stand a :class:`_FakeGit` in for ``asyncio.create_subprocess_exec``."""
    fake = _FakeGit(sandbox=tmp_path, commits={"v1": SHA, "main": OTHER_SHA})
    monkeypatch.setattr("asyncio.create_subprocess_exec", fake)
    return fake


def _contents(directory: Path) -> dict[str, bytes]:
    """Every file under ``directory``, by its path relative to it, with its bytes."""
    return {
        str(p.relative_to(directory)): p.read_bytes()
        for p in sorted(directory.rglob("*"))
        if p.is_file()
    }


# ---------------------------------------------------------------------------
# Resolving commits
# ---------------------------------------------------------------------------


class TestResolveCommit:
    """A spec's commit is resolved by git to a full SHA before anything is checked out."""

    @pytest.mark.asyncio
    async def test_git_resolves_the_name_as_a_commit(self, repo: Path, git: _FakeGit) -> None:
        """``^{commit}`` peels a tag, and ``--end-of-options`` keeps a name from being an option."""
        assert await resolve_commit("v1", repo_root=repo) == SHA

        assert [(c.argv, c.cwd) for c in git.git("rev-parse")] == [
            (
                ("git", "rev-parse", "--verify", "--quiet", "--end-of-options", "v1^{commit}"),
                str(repo),
            )
        ]

    @pytest.mark.asyncio
    async def test_a_search_of_commit_messages_is_checked_to_be_a_commit(
        self, repo: Path, git: _FakeGit
    ) -> None:
        """git reads all of ``:/fix`` as the pattern, so ``^{commit}`` goes on its result."""
        git.commits[":/fix"] = SHA

        assert await resolve_commit(":/fix", repo_root=repo) == SHA

        queries = [c.argv[-1] for c in git.git("rev-parse")]
        assert queries == [":/fix", f"{SHA}^{{commit}}"]

    @pytest.mark.asyncio
    async def test_git_is_asked_again_for_its_ambiguity_warning_in_plain_english(
        self, repo: Path, git: _FakeGit, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``--quiet`` hides the warning, which the user's config or locale could also hide."""
        monkeypatch.setenv("LC_ALL", "de_DE.UTF-8")
        monkeypatch.setenv("LANGUAGE", "de")

        await resolve_commit("v1", repo_root=repo)

        (ask,) = git.git("-c")
        assert ask.argv == (
            *("git", "-c", "core.warnAmbiguousRefs=true"),
            *("rev-parse", "--verify", "--end-of-options", "v1^{commit}"),
        )
        assert ask.cwd == str(repo)
        assert ask.env is not None
        assert ask.env["LC_ALL"] == "C"
        assert "LANGUAGE" not in ask.env

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "name",
        ["v1", "it's", "a\u2028b", "a\x85b"],
        ids=["plain", "apostrophe", "line-separator", "next-line"],
    )
    async def test_a_name_git_calls_ambiguous_is_refused(
        self, repo: Path, git: _FakeGit, caplog: pytest.LogCaptureFixture, name: str
    ) -> None:
        """Whatever a ref's name holds: git allows separators other than a newline."""
        git.commits[name] = SHA
        git.warning = f"warning: refname '{name}' is ambiguous.\n"

        with caplog.at_level(logging.WARNING), pytest.raises(WorktreeError) as raised:
            await resolve_commit(name, repo_root=repo)

        message = str(raised.value)
        assert message.startswith(f"'{name}' is ambiguous")
        assert "warning:" not in message
        assert f"warning: refname '{name}' is ambiguous." in caplog.text

    @pytest.mark.asyncio
    async def test_the_warning_is_found_among_other_lines(self, repo: Path, git: _FakeGit) -> None:
        """git follows the warning with advice for a ref named like a full SHA."""
        git.warning = "warning: refname 'v1' is ambiguous.\nGit normally never creates...\n"

        with pytest.raises(WorktreeError, match="ambiguous"):
            await resolve_commit("v1", repo_root=repo)

    @pytest.mark.asyncio
    async def test_a_name_that_names_no_commit_is_refused(
        self, repo: Path, git: _FakeGit, tmp_path: Path
    ) -> None:
        """git exits 1, and no directory is made for it."""
        name = str(tmp_path / "victim")

        with pytest.raises(WorktreeError) as raised:
            await resolve_commit(name, repo_root=repo)

        assert str(raised.value) == f"'{name}' doesn't name a commit in this repository"
        assert not (repo / ".worktrees").exists()

    @pytest.mark.asyncio
    async def test_a_lookup_git_fails_is_refused_with_its_reason_in_the_log(
        self,
        repo: Path,
        git: _FakeGit,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """git exits 128 when it can't look at all, as outside a repository."""

        async def _no_repository(*argv: str, **kwargs: object) -> _Process:
            words = f"fatal: not a git repository: {repo}\n".encode()
            return _Process(128, stderr=words + b"in a locale that isn't UTF-8: \xff\n")

        monkeypatch.setattr("asyncio.create_subprocess_exec", _no_repository)

        with caplog.at_level(logging.WARNING), pytest.raises(WorktreeError) as raised:
            await resolve_commit("v1", repo_root=repo)

        message = str(raised.value)
        assert message == "git couldn't look up 'v1': the runner's log has the reason"
        assert "fatal: not a git repository" in caplog.text

    @pytest.mark.asyncio
    async def test_a_name_git_fails_to_look_up_again_is_refused(
        self, repo: Path, git: _FakeGit, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Without git's second answer, its warning of an ambiguous name can't be ruled out."""
        git.loud = _Process(128, stderr="fatal: bad object v1\n")

        with caplog.at_level(logging.WARNING), pytest.raises(WorktreeError) as raised:
            await resolve_commit("v1", repo_root=repo)

        assert str(raised.value) == "git couldn't look up 'v1': the runner's log has the reason"
        assert "fatal: bad object v1" in caplog.text

    @pytest.mark.asyncio
    async def test_the_resolved_sha_is_logged(
        self, repo: Path, git: _FakeGit, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.INFO):
            await resolve_commit("v1", repo_root=repo)

        assert any("'v1'" in r.message and SHA in r.message for r in caplog.records)


class TestResolveSpec:
    """A spec gets its commit's full SHA, and one without a commit stays as it is."""

    @pytest.mark.asyncio
    async def test_a_spec_with_a_commit(self, repo: Path, git: _FakeGit) -> None:
        spec = await resolve_spec(EngineSpec("random-engine", "v1"), repo_root=repo)

        assert spec == EngineSpec("random-engine", SHA)

    @pytest.mark.asyncio
    async def test_a_spec_without_one_runs_no_git(self, repo: Path, git: _FakeGit) -> None:
        spec = EngineSpec("random-engine", None)

        assert await resolve_spec(spec, repo_root=repo) == spec
        assert git.calls == []

    @pytest.mark.asyncio
    async def test_a_full_sha_is_looked_up_too(self, repo: Path, git: _FakeGit) -> None:
        """It may name no commit, or something else, as a tree does."""
        with pytest.raises(WorktreeError, match="doesn't name a commit"):
            await resolve_spec(EngineSpec("random-engine", "0" * 40), repo_root=repo)

        assert git.git("rev-parse")


# ---------------------------------------------------------------------------
# The run's own worktrees
# ---------------------------------------------------------------------------


class TestCheckout:
    """Each worktree is a new directory under ``.worktrees/`` that only its run has."""

    @pytest.mark.asyncio
    async def test_a_new_directory_named_after_the_commit(self, repo: Path, git: _FakeGit) -> None:
        """``.worktrees`` is made if it's missing, and git checks out the SHA detached there."""
        path = await RunWorktrees(repo).checkout(SHA)

        assert path.parent == repo / ".worktrees"
        assert path.name.startswith(f"{SHA[:12]}-")
        assert [(c.argv, c.cwd) for c in git.git("worktree")] == [
            (("git", "worktree", "add", "--detach", str(path), SHA), str(repo))
        ]

    @pytest.mark.asyncio
    async def test_git_gets_absolute_paths_from_a_relative_root(
        self, repo: Path, git: _FakeGit, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """git runs in the repository, where a path relative to the runner's would miss."""
        monkeypatch.chdir(tmp_path)

        path = await RunWorktrees(Path("repo")).checkout(SHA)

        (add,) = git.git("worktree", "add")
        assert (add.cwd, add.argv[-2]) == (str(repo), str(path))
        assert path.parent == repo / ".worktrees"

    @pytest.mark.asyncio
    async def test_a_sha256_commit_is_checked_out_too(self, repo: Path, git: _FakeGit) -> None:
        sha256 = "ab" * 32

        path = await RunWorktrees(repo).checkout(sha256)

        assert path.name.startswith(f"{sha256[:12]}-")
        assert git.git("worktree", "add")[0].argv[-1] == sha256

    @pytest.mark.asyncio
    async def test_the_directory_is_new_and_empty_when_git_runs(
        self, repo: Path, git: _FakeGit
    ) -> None:
        seen: list[list[Path]] = []

        def _add(path: Path) -> _Process:
            seen.append(list(path.iterdir()))
            (path / ".git").write_text("gitdir: elsewhere\n")
            return _Process(0)

        git.add = _add

        await RunWorktrees(repo).checkout(SHA)

        assert seen == [[]]

    @pytest.mark.asyncio
    async def test_specs_at_one_commit_share_its_worktree(self, repo: Path, git: _FakeGit) -> None:
        worktrees = RunWorktrees(repo)

        first = await worktrees.checkout(SHA)
        second = await worktrees.checkout(SHA)
        other = await worktrees.checkout(OTHER_SHA)

        assert first == second
        assert other not in (first, second)
        assert len(git.git("worktree", "add")) == 2

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "name",
        ["../escape", "../../escape", "a1b2c3d", SHA.upper(), f"{SHA}/x", f"x{SHA}", f"{SHA}\n"],
        ids=["climbs", "climbs-twice", "short", "upper", "slash", "prefixed", "newline"],
    )
    async def test_anything_but_a_full_sha_is_refused_before_the_filesystem(
        self, repo: Path, git: _FakeGit, tmp_path: Path, name: str
    ) -> None:
        """A spec's text never becomes a path, even if a caller skips resolving it.

        Each name stays inside ``tmp_path`` should the refusal ever regress,
        as an absolute one, cut to 12 characters, wouldn't.
        """
        before = sorted(tmp_path.rglob("*"))

        with pytest.raises(ValueError, match="full SHA"):
            await RunWorktrees(repo).checkout(name)

        assert sorted(tmp_path.rglob("*")) == before
        assert git.calls == []

    @pytest.mark.asyncio
    async def test_what_is_already_in_worktrees_is_never_used_or_touched(
        self, repo: Path, git: _FakeGit
    ) -> None:
        """Not a worktree at the same SHA with uncommitted work, nor anything else there."""
        there = repo / ".worktrees"
        for name in (SHA, f"{SHA[:12]}-mine", "other"):
            (there / name).mkdir(parents=True)
            (there / name / ".git").write_text("gitdir: theirs\n")
            (there / name / "work.txt").write_text(f"uncommitted work in {name}\n")
        before = _contents(there)
        worktrees = RunWorktrees(repo)

        path = await worktrees.checkout(SHA)
        await worktrees.remove()

        assert path.name not in (SHA, f"{SHA[:12]}-mine", "other")
        assert git.removals() == [str(path)]
        assert {k: v for k, v in _contents(there).items() if not k.startswith(path.name)} == before

    @pytest.mark.asyncio
    async def test_the_log_names_the_directory_and_what_removes_it(
        self, repo: Path, git: _FakeGit, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A run killed before it removes its worktree leaves it, which no later run uses."""
        with caplog.at_level(logging.INFO):
            path = await RunWorktrees(repo).checkout(SHA)

        assert f"git worktree remove --force --force {path}" in caplog.text

    @pytest.mark.asyncio
    async def test_a_failed_checkout_leaves_no_directory(
        self, repo: Path, git: _FakeGit, caplog: pytest.LogCaptureFixture
    ) -> None:
        """git leaves the directory empty, and its words go to the log only."""
        git.add = lambda path: _Process(128, stderr=f"fatal: invalid reference: {SHA}\n")
        worktrees = RunWorktrees(repo)

        with caplog.at_level(logging.WARNING), pytest.raises(WorktreeError) as raised:
            await worktrees.checkout(SHA)

        assert (
            str(raised.value) == f"Couldn't check out commit {SHA}: the runner's log has the reason"
        )
        assert list((repo / ".worktrees").iterdir()) == []
        assert "fatal: invalid reference" in caplog.text
        git.calls.clear()
        await worktrees.remove()
        assert git.calls == []

    @pytest.mark.asyncio
    async def test_a_checkout_cut_short_is_still_the_runs_to_remove(
        self, repo: Path, git: _FakeGit
    ) -> None:
        """It's the run's own before git starts, so a cancel mid-add leaves it to the cleanup."""

        def _cancelled(path: Path) -> _Process:
            raise asyncio.CancelledError

        git.add = _cancelled
        worktrees = RunWorktrees(repo)

        with pytest.raises(asyncio.CancelledError):
            await worktrees.checkout(SHA)
        (path,) = (repo / ".worktrees").iterdir()
        await worktrees.remove()

        assert not path.exists()
        assert git.removals() == [str(path)]


class TestRemove:
    """At the end, a run removes exactly the worktrees it made."""

    @pytest.mark.asyncio
    async def test_each_of_the_runs_worktrees_and_nothing_else(
        self, repo: Path, git: _FakeGit
    ) -> None:
        """A second ``--force`` overrides the lock an interrupted ``add`` leaves."""
        worktrees = RunWorktrees(repo)
        paths = [await worktrees.checkout(SHA), await worktrees.checkout(OTHER_SHA)]

        await worktrees.remove()

        assert [(c.argv, c.cwd) for c in git.git("worktree", "remove")] == [
            (("git", "worktree", "remove", "--force", "--force", str(p)), str(repo)) for p in paths
        ]

    @pytest.mark.asyncio
    async def test_two_runs_at_one_commit_each_remove_their_own(
        self, repo: Path, git: _FakeGit
    ) -> None:
        mine, theirs = RunWorktrees(repo), RunWorktrees(repo)
        my_path = await mine.checkout(SHA)
        their_path = await theirs.checkout(SHA)

        await mine.remove()

        assert my_path != their_path
        assert git.removals() == [str(my_path)]

    @pytest.mark.asyncio
    async def test_a_removal_git_fails_is_logged_with_the_command_that_removes_it(
        self, repo: Path, git: _FakeGit, caplog: pytest.LogCaptureFixture
    ) -> None:
        git.remove = _Process(128, stderr="fatal: validation failed\n")
        worktrees = RunWorktrees(repo)
        path = await worktrees.checkout(SHA)

        with caplog.at_level(logging.WARNING):
            await worktrees.remove()

        warnings = [r.message for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1
        assert "fatal: validation failed" in warnings[0]
        assert f"git worktree remove --force --force {path}" in warnings[0]

    @pytest.mark.asyncio
    async def test_git_that_cant_be_run_is_logged_and_the_rest_are_still_removed(
        self,
        repo: Path,
        git: _FakeGit,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """The run's cleanup never raises, which would replace the run's own outcome."""
        worktrees = RunWorktrees(repo)
        first = await worktrees.checkout(SHA)
        second = await worktrees.checkout(OTHER_SHA)
        tried: list[str] = []

        async def _first_unrunnable(*argv: str, **kwargs: object) -> _Process:
            tried.append(argv[-1])
            if argv[-1] == str(first):
                raise OSError(24, "Too many open files")
            return _Process(0)

        monkeypatch.setattr("asyncio.create_subprocess_exec", _first_unrunnable)

        with caplog.at_level(logging.WARNING):
            await worktrees.remove()

        assert tried == [str(first), str(second)]
        assert "Too many open files" in caplog.text
        assert f"git worktree remove --force --force {first}" in caplog.text


# ---------------------------------------------------------------------------
# Resolving an engine
# ---------------------------------------------------------------------------


def _write_registry(root: Path, build: str | None = None) -> None:
    """Register ``test-engine`` in ``root``, with ``build`` as its build command."""
    entry = {
        "id": "test-engine",
        "name": "Test",
        "dir": "engines/test-engine",
        "build": build,
        "run": "run_cmd",
    }
    root.mkdir(parents=True, exist_ok=True)
    (root / "engines.json").write_text(json.dumps([entry]))
    (root / "engines" / "test-engine").mkdir(parents=True, exist_ok=True)


class TestResolveEnginePath:
    """Tests for resolving engine binary paths."""

    @pytest.mark.asyncio
    async def test_resolve_without_commit(self, repo: Path, git: _FakeGit) -> None:
        """Without a commit, resolves from current repo root."""
        _write_registry(repo)

        spec = EngineSpec(engine_id="test-engine", commit=None)
        run_cmd, engine_dir = await resolve_engine_path(
            spec, repo_root=repo, worktrees=RunWorktrees(repo)
        )

        assert run_cmd == "run_cmd"
        assert engine_dir == repo / "engines/test-engine"
        assert git.calls == []

    @pytest.mark.asyncio
    async def test_engine_not_in_registry(self, repo: Path, git: _FakeGit) -> None:
        """Unknown engine ID should raise WorktreeError."""
        _write_registry(repo)

        spec = EngineSpec(engine_id="nonexistent", commit=None)
        with pytest.raises(WorktreeError, match="Engine 'nonexistent' not found"):
            await resolve_engine_path(spec, repo_root=repo, worktrees=RunWorktrees(repo))

    @pytest.mark.asyncio
    async def test_a_registry_that_cant_be_read_is_named_without_its_path(
        self, repo: Path, git: _FakeGit, caplog: pytest.LogCaptureFixture
    ) -> None:
        spec = EngineSpec(engine_id="test", commit=None)

        with caplog.at_level(logging.WARNING), pytest.raises(WorktreeError) as raised:
            await resolve_engine_path(spec, repo_root=repo, worktrees=RunWorktrees(repo))

        assert str(raised.value) == "Can't read engines.json: the runner's log has the reason"
        assert str(repo) in caplog.text

    @pytest.mark.asyncio
    async def test_a_commit_is_built_in_the_runs_worktree(self, repo: Path, git: _FakeGit) -> None:
        """The registry at the commit is read, and the engine is built there."""

        def _add(path: Path) -> _Process:
            _write_registry(path, build="make build")
            return _Process(0)

        git.add = _add
        worktrees = RunWorktrees(repo)

        run_cmd, engine_dir = await resolve_engine_path(
            EngineSpec("test-engine", SHA), repo_root=repo, worktrees=worktrees
        )

        (path,) = (repo / ".worktrees").iterdir()
        assert (run_cmd, engine_dir) == ("run_cmd", path / "engines/test-engine")
        (build,) = [c for c in git.calls if c.argv[0] == "sh"]
        assert (build.argv, build.cwd) == (("sh", "-c", "make build"), str(engine_dir))

    @pytest.mark.asyncio
    async def test_worktree_fallback_to_repo_root(self, repo: Path, git: _FakeGit) -> None:
        """When engines.json is missing in the worktree, falls back to repo root."""
        _write_registry(repo)
        git.add = lambda path: _Process(0)

        run_cmd, engine_dir = await resolve_engine_path(
            EngineSpec("test-engine", SHA), repo_root=repo, worktrees=RunWorktrees(repo)
        )

        (path,) = (repo / ".worktrees").iterdir()
        assert run_cmd == "run_cmd"
        # The engine is still resolved in the worktree.
        assert engine_dir == path / "engines/test-engine"

    @pytest.mark.asyncio
    async def test_neither_registry_readable_is_named_without_paths(
        self, repo: Path, git: _FakeGit
    ) -> None:
        git.add = lambda path: _Process(0)

        with pytest.raises(WorktreeError) as raised:
            await resolve_engine_path(
                EngineSpec("test-engine", SHA), repo_root=repo, worktrees=RunWorktrees(repo)
            )

        assert str(raised.value) == (
            f"Can't read engines.json at commit {SHA} or in the working tree: "
            "the runner's log has the reason"
        )

    @pytest.mark.asyncio
    async def test_a_failed_build_puts_its_output_and_paths_in_the_log_only(
        self, repo: Path, git: _FakeGit, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The error is shown in the web UI, so it names the engine and commit, nothing else."""

        def _add(path: Path) -> _Process:
            _write_registry(path, build="make build-secret")
            return _Process(0)

        git.add = _add
        git.build = _Process(2, stdout=b"compiling \xff\n", stderr="boom at /secret/place\n")

        with caplog.at_level(logging.WARNING), pytest.raises(WorktreeError) as raised:
            await resolve_engine_path(
                EngineSpec("test-engine", SHA), repo_root=repo, worktrees=RunWorktrees(repo)
            )

        assert str(raised.value) == (
            f"Engine 'test-engine' at commit {SHA} failed to build (exit 2): "
            "the runner's log has its output"
        )
        for detail in ("make build-secret", "boom at /secret/place", "compiling", str(repo)):
            assert detail in caplog.text

    @pytest.mark.asyncio
    async def test_a_failed_build_in_the_working_tree(self, repo: Path, git: _FakeGit) -> None:
        _write_registry(repo, build="make build")
        git.build = _Process(1)

        with pytest.raises(WorktreeError) as raised:
            await resolve_engine_path(
                EngineSpec("test-engine", None), repo_root=repo, worktrees=RunWorktrees(repo)
            )

        assert str(raised.value) == (
            "Engine 'test-engine' in the working tree failed to build (exit 1): "
            "the runner's log has its output"
        )


class TestRepositoryVariables:
    """git and builds run without the variables ``git rev-parse --local-env-vars`` lists.

    A run started from a hook would otherwise act on the hook's repository.
    """

    @pytest.mark.asyncio
    async def test_no_git_call_or_build_gets_them(
        self, repo: Path, git: _FakeGit, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Config settings, which git keeps across repositories, and the rest stay."""
        for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR"):
            monkeypatch.setenv(name, str(repo / "elsewhere"))
        config = {
            "GIT_CONFIG_PARAMETERS": "'safe.directory'='*'",
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "safe.directory",
            "GIT_CONFIG_VALUE_0": "*",
            "CHESS_VIBE_MARKER": "kept",
        }
        for name, value in config.items():
            monkeypatch.setenv(name, value)

        def _add(path: Path) -> _Process:
            _write_registry(path, build="make build")
            return _Process(0)

        git.add = _add
        worktrees = RunWorktrees(repo)
        spec = await resolve_spec(EngineSpec("test-engine", "v1"), repo_root=repo)
        await resolve_engine_path(spec, repo_root=repo, worktrees=worktrees)
        await worktrees.remove()

        assert {c.argv[0] for c in git.calls} == {"git", "sh"}
        assert len(git.calls) == 5
        for call in git.calls:
            assert call.env is not None
            assert not REPOSITORY_VARIABLES & call.env.keys(), call.argv
            assert {name: call.env.get(name) for name in config} == config

    def test_they_are_what_git_lists_but_its_config(self) -> None:
        """Every name ``--local-env-vars`` lists on git 2.54, but the two that carry config."""
        listed_by_git_2_54 = {
            "GIT_ALTERNATE_OBJECT_DIRECTORIES",
            "GIT_CONFIG",
            "GIT_CONFIG_PARAMETERS",
            "GIT_CONFIG_COUNT",
            "GIT_OBJECT_DIRECTORY",
            "GIT_DIR",
            "GIT_WORK_TREE",
            "GIT_IMPLICIT_WORK_TREE",
            "GIT_GRAFT_FILE",
            "GIT_INDEX_FILE",
            "GIT_NO_REPLACE_OBJECTS",
            "GIT_REPLACE_REF_BASE",
            "GIT_PREFIX",
            "GIT_SHALLOW_FILE",
            "GIT_COMMON_DIR",
        }

        assert listed_by_git_2_54 - {"GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT"} <= (
            REPOSITORY_VARIABLES
        )
        assert not {"GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT"} & REPOSITORY_VARIABLES


# ---------------------------------------------------------------------------
# With the real git
# ---------------------------------------------------------------------------


@pytest.fixture
def real_git(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """Run git with no ``GIT_*`` variable, and no global or system config, for the whole test.

    git's own variables would otherwise point it, from ``tmp_path``, at the
    repository a hook ran pytest from. The code under test inherits the same.
    """
    for name in list(os.environ):
        if name.startswith("GIT_"):
            monkeypatch.delenv(name)
    config = tmp_path / "gitconfig"
    config.write_text("")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    yield


def _run_git(repo: Path, *args: str) -> str:
    """Run git in ``repo`` and return its stdout. The ``real_git`` fixture has cleared ``GIT_*``."""
    assert not REPOSITORY_VARIABLES & os.environ.keys()
    done = subprocess.run(
        ["git", "-c", "user.name=test", "-c", "user.email=test@invalid", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    return done.stdout


def _commit(repo: Path, message: str) -> str:
    """Commit everything in ``repo`` with ``message``, and return the commit's SHA."""
    _run_git(repo, "add", "-A")
    _run_git(repo, "-c", "commit.gpgsign=false", "commit", "-q", "--allow-empty", "-m", message)
    return _run_git(repo, "rev-parse", "HEAD").strip()


@pytest.fixture
def git_repo(tmp_path: Path, real_git: None) -> tuple[Path, list[str]]:
    """A repository under ``tmp_path`` with three commits, and the commits' SHAs, oldest first."""
    root = tmp_path / "repo"
    root.mkdir()
    _run_git(root, "init", "-q", "-b", "main")
    shas: list[str] = []
    for n in range(3):
        (root / "file.txt").write_text(f"version {n}\n")
        shas.append(_commit(root, f"commit {n}"))
    return root, shas


def _listed(repo: Path) -> list[str]:
    """The paths of the repository's worktrees, as ``git worktree list --porcelain`` gives them."""
    lines = _run_git(repo, "worktree", "list", "--porcelain").splitlines()
    return [line.removeprefix("worktree ") for line in lines if line.startswith("worktree ")]


@pytest.mark.integration
class TestResolveCommitWithGit:
    """git's own lookup decides what a name means."""

    @pytest.mark.asyncio
    async def test_names_resolve_to_full_shas(self, git_repo: tuple[Path, list[str]]) -> None:
        """A full SHA, a short one, a branch, tags, a relative name and a message search."""
        repo, shas = git_repo
        _run_git(repo, "branch", "older", shas[0])
        _run_git(repo, "tag", "light", shas[1])
        _run_git(repo, "tag", "-a", "-m", "annotated", "heavy", shas[0])

        names = {
            shas[1]: shas[1],
            shas[1][:7]: shas[1],
            "older": shas[0],
            "light": shas[1],
            "heavy": shas[0],
            "HEAD~1": shas[1],
            ":/commit 0": shas[0],
        }
        for name, sha in names.items():
            assert await resolve_commit(name, repo_root=repo) == sha, name

    @pytest.mark.asyncio
    async def test_a_tag_and_a_branch_both_called_v1_are_refused(
        self, git_repo: tuple[Path, list[str]]
    ) -> None:
        """Even where the repository's config turns git's warning off."""
        repo, shas = git_repo
        _run_git(repo, "tag", "v1", shas[0])
        _run_git(repo, "branch", "v1", shas[2])

        with pytest.raises(WorktreeError, match=r"^'v1' is ambiguous"):
            await resolve_commit("v1", repo_root=repo)
        _run_git(repo, "config", "core.warnAmbiguousRefs", "false")
        with pytest.raises(WorktreeError, match=r"^'v1' is ambiguous"):
            await resolve_commit("v1", repo_root=repo)
        # Named in full, each is one ref.
        assert await resolve_commit("refs/tags/v1", repo_root=repo) == shas[0]
        assert await resolve_commit("refs/heads/v1", repo_root=repo) == shas[2]

    @pytest.mark.asyncio
    async def test_names_that_are_not_commits_never_reach_the_filesystem(
        self, git_repo: tuple[Path, list[str]], tmp_path: Path
    ) -> None:
        """Paths, names that climb out of ``.worktrees/``, options, a tree, a blob, nothing."""
        repo, _ = git_repo
        victim = tmp_path / "victim"
        victim.mkdir()
        (victim / "precious.txt").write_text("keep me\n")
        (repo / "victim").mkdir()
        (repo / "victim" / "precious.txt").write_text("keep me too\n")
        before = _contents(tmp_path)

        for name in (
            str(victim),
            "../victim",
            "../../victim",
            ".worktrees/../victim",
            "--lock",
            "--git-dir",
            "-n",
            "HEAD^{tree}",
            "HEAD:file.txt",
            ":file.txt",
            ":0:file.txt",
            "no-such-branch",
        ):
            with pytest.raises(WorktreeError, match="doesn't name a commit"):
                await resolve_commit(name, repo_root=repo)

        assert _contents(tmp_path) == before
        assert not (repo / ".worktrees").exists()

    @pytest.mark.asyncio
    async def test_a_name_that_climbs_out_but_names_a_commit_is_checked_out_by_its_sha(
        self, git_repo: tuple[Path, list[str]], tmp_path: Path
    ) -> None:
        """``HEAD^{/../../victim}`` searches commit messages, so only the SHA it finds is used."""
        repo, _ = git_repo
        sha = _commit(repo, "see ../../victim")
        victim = tmp_path / "victim"
        victim.mkdir()
        (victim / "precious.txt").write_text("keep me\n")
        worktrees = RunWorktrees(repo)

        resolved = await resolve_commit("HEAD^{/../../victim}", repo_root=repo)
        path = await worktrees.checkout(resolved)
        await worktrees.remove()

        assert resolved == sha
        assert path.parent == repo / ".worktrees"
        assert (victim / "precious.txt").read_text() == "keep me\n"
        assert sorted(p.name for p in tmp_path.iterdir()) == ["gitconfig", "repo", "victim"]


@pytest.mark.integration
class TestRunWorktreesWithGit:
    """Worktrees made and removed by the real git."""

    @pytest.mark.asyncio
    async def test_two_runs_at_one_commit_get_their_own_and_remove_only_those(
        self, git_repo: tuple[Path, list[str]]
    ) -> None:
        """What was in ``.worktrees/`` before, uncommitted work included, is left as it was."""
        repo, shas = git_repo
        sha = shas[1]
        theirs = repo / ".worktrees" / sha
        _run_git(repo, "worktree", "add", "--detach", str(theirs), sha)
        (theirs / "file.txt").write_text("uncommitted edit\n")
        (theirs / "untracked.txt").write_text("untracked\n")
        mine = repo / ".worktrees" / f"{sha[:12]}-mine"
        mine.mkdir()
        (mine / "notes.txt").write_text("not a worktree\n")
        before = _contents(repo / ".worktrees")
        first, second = RunWorktrees(repo), RunWorktrees(repo)

        a, b = await asyncio.gather(first.checkout(sha), second.checkout(sha))

        assert a != b
        assert {a, b}.isdisjoint({theirs, mine})
        assert (a / "file.txt").read_text() == (b / "file.txt").read_text() == "version 1\n"
        assert {str(a), str(b)} <= set(_listed(repo))
        await first.remove()
        assert not a.exists()
        assert str(a) not in _listed(repo)
        assert (b / "file.txt").read_text() == "version 1\n"
        assert {str(b), str(theirs)} <= set(_listed(repo))
        await second.remove()
        assert not b.exists()
        assert _contents(repo / ".worktrees") == before
        assert set(_listed(repo)) == {str(repo), str(theirs)}

    @pytest.mark.asyncio
    async def test_a_checkout_git_refuses_leaves_no_directory(
        self, git_repo: tuple[Path, list[str]]
    ) -> None:
        """A full SHA of nothing in the repository: git exits before it writes anything."""
        repo, _ = git_repo
        worktrees = RunWorktrees(repo)

        with pytest.raises(WorktreeError, match="Couldn't check out commit"):
            await worktrees.checkout("0" * 40)

        assert list((repo / ".worktrees").iterdir()) == []
        assert _listed(repo) == [str(repo)]

    @pytest.mark.asyncio
    async def test_a_checkout_whose_hook_fails_is_removed(
        self, git_repo: tuple[Path, list[str]]
    ) -> None:
        """git exits 1 for a failing post-checkout hook, after it has checked the commit out."""
        repo, shas = git_repo
        hook = repo / ".git" / "hooks" / "post-checkout"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
        worktrees = RunWorktrees(repo)

        with pytest.raises(WorktreeError, match="Couldn't check out commit"):
            await worktrees.checkout(shas[0])

        assert list((repo / ".worktrees").iterdir()) == []
        assert _listed(repo) == [str(repo)]

    @pytest.mark.asyncio
    async def test_a_worktree_git_left_locked_is_removed(
        self, git_repo: tuple[Path, list[str]]
    ) -> None:
        """An ``add`` cut short leaves an "initializing" lock, which one ``--force`` won't lift."""
        repo, shas = git_repo
        worktrees = RunWorktrees(repo)
        path = await worktrees.checkout(shas[0])
        _run_git(repo, "worktree", "lock", "--reason", "initializing", str(path))

        await worktrees.remove()

        assert not path.exists()
        assert _listed(repo) == [str(repo)]

    @pytest.mark.asyncio
    async def test_a_run_started_from_a_git_hook_acts_on_its_own_repository(
        self, git_repo: tuple[Path, list[str]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A hook's ``GIT_DIR``, ``GIT_WORK_TREE`` and ``GIT_INDEX_FILE`` name its repository."""
        repo, shas = git_repo
        _run_git(repo, "branch", "only-here", shas[0])
        hooks_repo = tmp_path / "hooks-repo"
        hooks_repo.mkdir()
        _run_git(hooks_repo, "init", "-q", "-b", "main")
        _commit(hooks_repo, "the hook's repository")
        before = _contents(hooks_repo)
        monkeypatch.setenv("GIT_DIR", str(hooks_repo / ".git"))
        monkeypatch.setenv("GIT_WORK_TREE", str(hooks_repo))
        monkeypatch.setenv("GIT_INDEX_FILE", str(hooks_repo / ".git" / "index"))
        worktrees = RunWorktrees(repo)

        sha = await resolve_commit("only-here", repo_root=repo)
        path = await worktrees.checkout(sha)
        listed_while_there = _listed_without_hook(repo)
        await worktrees.remove()

        assert sha == shas[0]
        assert str(path) in listed_while_there
        assert _contents(hooks_repo) == before
        assert not path.exists()

    def test_the_variables_cover_what_this_git_lists(self, real_git: None, tmp_path: Path) -> None:
        """All but the two that carry config, whatever git version runs the tests."""
        listed = set(_run_git(tmp_path, "rev-parse", "--local-env-vars").split())

        assert listed - {"GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT"} <= REPOSITORY_VARIABLES


def _listed_without_hook(repo: Path) -> list[str]:
    """``_listed``, with the variables the test set for the hook left out."""
    env = {k: v for k, v in os.environ.items() if k not in REPOSITORY_VARIABLES}
    out = subprocess.run(
        ["git", "worktree", "list", "--porcelain"],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    ).stdout
    return [
        line.removeprefix("worktree ") for line in out.splitlines() if line.startswith("worktree ")
    ]
