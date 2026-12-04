"""Tests for git worktree management.

The unit tests stand a fake in for ``asyncio.create_subprocess_exec``, so
no git or build runs, and record the signals the code sends instead of
sending them. The ``integration`` tests run the real git in repositories
under ``tmp_path``, with every ``GIT_*`` variable cleared first.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import signal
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

# A fake process's pid, past any real one: Linux allows at most 4,194,304,
# and macOS 99,999. A signal sent to it can't reach a process.
_FAKE_PID = 4_200_000
_HOLDER_PID = 4_200_001
_REAL_KILL = os.kill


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
    options: dict[str, object] = field(default_factory=dict[str, object])


@dataclass
class _Process:
    """A finished subprocess with set output."""

    returncode: int
    stdout: str | bytes = ""
    stderr: str | bytes = ""
    pid: int = _FAKE_PID

    async def communicate(self) -> tuple[bytes, bytes]:
        def _bytes(output: str | bytes) -> bytes:
            return output.encode() if isinstance(output, str) else output

        return _bytes(self.stdout), _bytes(self.stderr)

    async def wait(self) -> int:
        return self.returncode


@dataclass
class _HeldBuild:
    """A build that runs until the test makes it exit, as a signal would.

    ``returncode`` is None until then, unless the test sets it to stand for
    a shell that has exited while something it left holds the output on.
    ``communicate()`` sets ``running``, then raises ``error`` if there is
    one, or else returns once the build has exited, since only then does its
    output end; ``reading_cancelled`` records whether it was cancelled
    first. ``wait()`` sets ``waiting`` and, as asyncio's does, returns at once
    if ``returncode`` is set, or else once the build has exited.
    """

    returncode: int | None = None
    error: Exception | None = None
    pid: int = _FAKE_PID
    running: asyncio.Event = field(default_factory=asyncio.Event)
    waiting: asyncio.Event = field(default_factory=asyncio.Event)
    reading_cancelled: bool = False
    _exited: asyncio.Event = field(default_factory=asyncio.Event)

    def exit(self, code: int = -9) -> None:
        self.returncode = code
        self._exited.set()

    async def communicate(self) -> tuple[bytes, bytes]:
        self.running.set()
        if self.error is not None:
            raise self.error
        try:
            await self._exited.wait()
        except asyncio.CancelledError:
            self.reading_cancelled = True
            raise
        return b"", b""

    async def wait(self) -> int:
        self.waiting.set()
        if self.returncode is None:
            await self._exited.wait()
        assert self.returncode is not None
        return self.returncode


@dataclass
class _HolderInput:
    """The holder's input, which the run closes to let it go."""

    closed: bool = False

    def close(self) -> None:
        self.closed = True


@dataclass
class _HolderOutput:
    """The holder's output: the line it says it's ready with, or b"" if it exited first."""

    line: bytes = b"\n"

    async def readline(self) -> bytes:
        return self.line


@dataclass
class _Holder:
    """Stands in for the process that holds a build's process group.

    ``returncode`` is None while it runs. ``waited`` records whether the run
    waited for it, which it may do only once it has closed its input.
    """

    pid: int = _HOLDER_PID
    returncode: int | None = None
    stdin: _HolderInput = field(default_factory=_HolderInput)
    stdout: _HolderOutput = field(default_factory=_HolderOutput)
    waited: bool = False

    async def wait(self) -> int:
        assert self.stdin.closed, "waited for with its input still open"
        self.waited = True
        return 0 if self.returncode is None else self.returncode


@dataclass
class _FakeGit:
    """Answers as git in a healthy repository would, and records every call.

    ``rev-parse`` resolves the names in ``commits``, and a full SHA among
    their values to itself, and warns with ``warning`` when not ``--quiet``.
    ``worktree add`` writes the ``.git`` file git would, but only inside
    ``sandbox``, and ``worktree remove`` deletes nothing. ``loud``, ``add``
    and ``remove`` can replace the answers to the lookup without ``--quiet``
    and to those two. ``holder`` answers the command started with its input
    piped, which the run closes to let it go: the one that holds a build's
    process group. ``build`` answers any other, such as a build's ``sh -c``,
    unless ``build_error`` is set: then that's raised, as when a build can't
    be started, or is stopped as it starts.
    """

    sandbox: Path
    commits: dict[str, str] = field(default_factory=dict[str, str])
    warning: str = ""
    loud: _Process | None = None
    add: Callable[[Path], _Process] | None = None
    remove: _Process = field(default_factory=lambda: _Process(0))
    holder: _Holder = field(default_factory=_Holder)
    build: _Process | _HeldBuild = field(default_factory=lambda: _Process(0))
    build_error: BaseException | None = None
    calls: list[_Call] = field(default_factory=list[_Call])

    async def __call__(
        self,
        *argv: str,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        **options: object,
    ) -> _Process | _HeldBuild | _Holder:
        self.calls.append(_Call(argv, cwd, env, options))
        if options.get("stdin") == asyncio.subprocess.PIPE:
            return self.holder
        if argv[0] != "git":
            if self.build_error is not None:
                raise self.build_error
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

    def holders(self) -> list[_Call]:
        """The commands started with their input piped: the holders."""
        return [c for c in self.calls if c.options.get("stdin") == asyncio.subprocess.PIPE]

    def builds(self) -> list[_Call]:
        """The commands started that are neither git nor a holder: the builds."""
        return [c for c in self.calls if c.argv[0] != "git" and c not in self.holders()]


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


@dataclass
class _Signals:
    """The signals the code under test sent, recorded instead of sent.

    Attributes:
        killed: The arguments of each ``os.killpg`` call, in order.
        signalled: Signals ``os.kill`` was asked to send to a process other
            than this one. The fixture fails the test if there are any.
        errors: Raised by the next ``os.killpg`` calls, one each, in order.
    """

    killed: list[tuple[int, int]] = field(default_factory=list[tuple[int, int]])
    signalled: list[tuple[int, int]] = field(default_factory=list[tuple[int, int]])
    errors: list[OSError] = field(default_factory=list[OSError])

    def killpg(self, pgid: int, sig: int) -> None:
        self.killed.append((pgid, sig))
        if self.errors:
            raise self.errors.pop(0)

    def kill(self, pid: int, sig: int) -> None:
        if pid == os.getpid():
            _REAL_KILL(pid, sig)
        else:
            self.signalled.append((pid, sig))


@pytest.fixture(autouse=True)
def signals(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Signals]:
    """Record the signals the code under test sends instead of sending them.

    The fake processes' pids are made up, and a group's signal could reach
    anything in it, so none goes out. Only a signal ``os.kill`` sends to
    this process goes through; one aimed at any other fails the test.
    """
    recorded = _Signals()
    monkeypatch.setattr(os, "killpg", recorded.killpg)
    monkeypatch.setattr(os, "kill", recorded.kill)
    yield recorded
    assert recorded.signalled == [], f"signalled other processes: {recorded.signalled}"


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
        (build,) = git.builds()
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


def _resolving(
    spec: EngineSpec, repo: Path, worktrees: RunWorktrees
) -> asyncio.Task[tuple[str, Path]]:
    """Resolve ``spec`` in a task of its own, which a test can cancel as a stop does."""
    return asyncio.create_task(resolve_engine_path(spec, repo_root=repo, worktrees=worktrees))


# What a stop sends the build's group first: SIGTERM, then SIGCONT, which lets
# a process stopped at a terminal prompt take the SIGTERM. Then SIGKILL.
_TERM = [(_HOLDER_PID, signal.SIGTERM), (_HOLDER_PID, signal.SIGCONT)]
_KILL = (_HOLDER_PID, signal.SIGKILL)


async def _until(condition: Callable[[], bool]) -> None:
    """Let the event loop run until ``condition`` holds; fail the test after 5 s."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 5
    while not condition():
        if loop.time() > deadline:
            pytest.fail("not within 5 s")
        await asyncio.sleep(0)


class TestAStoppedBuild:
    """A stop ends a build in a worktree the run removes, and waits for it, before going on.

    The run removes its worktrees next. A build left running could write
    into one after that, by an absolute path, and leave a directory that git
    no longer lists. The build runs in a process group a process of the run's
    holds, so the group's ID stays the run's to signal until the run lets it
    go. Any other build is left as before.
    """

    @staticmethod
    def _at_the_commit(git: _FakeGit, build: _Process | _HeldBuild) -> None:
        """Register ``test-engine`` at the commit, with ``build`` standing for its build."""

        def _add(path: Path) -> _Process:
            _write_registry(path, build="make build")
            return _Process(0)

        git.add = _add
        git.build = build

    @staticmethod
    def _elsewhere(
        where: str, repo: Path, git: _FakeGit, build: _Process | _HeldBuild
    ) -> tuple[EngineSpec, RunWorktrees]:
        """A spec built in the working tree or in a kept worktree, and the run's worktrees."""
        if where == "working-tree":
            _write_registry(repo, build="make build")
            git.build = build
            return EngineSpec("test-engine", None), RunWorktrees(repo)
        TestAStoppedBuild._at_the_commit(git, build)
        return EngineSpec("test-engine", SHA), RunWorktrees(repo, keep=True)

    @staticmethod
    def _grace(monkeypatch: pytest.MonkeyPatch, seconds: float) -> None:
        """Give a stopped build ``seconds`` between SIGTERM and SIGKILL."""
        monkeypatch.setattr("sprt_runner.worktree.BUILD_STOP_GRACE", seconds)

    @pytest.mark.asyncio
    async def test_a_build_in_a_worktree_the_run_removes_runs_in_a_group_the_run_holds(
        self, repo: Path, git: _FakeGit
    ) -> None:
        """The holder leads a new group, which the build joins with no input.

        The holder ignores SIGTERM, which a stop sends the group, says so, and
        lasts until its input ends, so the run lets it go once the build is
        over. The CLI tests check that it does. Out of the terminal's
        foreground group, a build reading the terminal would stop there.
        """
        self._at_the_commit(git, _Process(0))

        await resolve_engine_path(
            EngineSpec("test-engine", SHA), repo_root=repo, worktrees=RunWorktrees(repo)
        )

        holders = git.holders()
        assert len(holders) == 1, holders
        assert holders[0].argv == ("sh", "-c", 'trap "" TERM && echo && exec cat >/dev/null')
        assert holders[0].options.get("process_group") == 0
        assert holders[0].options.get("stdout") == asyncio.subprocess.PIPE
        (build,) = git.builds()
        assert build.options["process_group"] == git.holder.pid
        assert build.options["stdin"] == asyncio.subprocess.DEVNULL
        assert git.holder.waited

    @pytest.mark.asyncio
    @pytest.mark.parametrize("where", ["working-tree", "kept-worktree"])
    async def test_any_other_build_stays_in_the_runners_group(
        self, repo: Path, git: _FakeGit, where: str
    ) -> None:
        """As before: a terminal's Ctrl-C reaches it, and it has the runner's input."""
        spec, worktrees = self._elsewhere(where, repo, git, _Process(0))

        await resolve_engine_path(spec, repo_root=repo, worktrees=worktrees)

        assert git.holders() == []
        (build,) = git.builds()
        assert build.options.get("process_group") is None
        assert build.options.get("stdin") is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("ending", ["stop", "error"])
    async def test_its_group_gets_sigterm_and_the_run_waits_for_it_to_exit(
        self,
        repo: Path,
        git: _FakeGit,
        signals: _Signals,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        ending: str,
    ) -> None:
        """SIGTERM lets the build stop what it started, as Ninja stops its jobs.

        Ninja runs each job in a process group of its own. The run reads on:
        asyncio stops reading a stream it holds too much of, and would then
        never see the build exit. Whether the run stops or its wait for the
        build fails, it goes on only once the build has exited. Then it
        SIGKILLs what's left in the group, and lets the holder go.
        """
        self._grace(monkeypatch, 60)
        error = RuntimeError("the build's output couldn't be read")
        build = _HeldBuild(error=error if ending == "error" else None)
        self._at_the_commit(git, build)
        task = _resolving(EngineSpec("test-engine", SHA), repo, RunWorktrees(repo))
        await build.running.wait()
        if ending == "stop":
            task.cancel()

        await _until(lambda: bool(signals.killed))
        await asyncio.sleep(0.1)
        assert signals.killed == _TERM
        assert not task.done()
        assert not git.holder.stdin.closed
        build.exit(-signal.SIGTERM)

        with pytest.raises(asyncio.CancelledError if ending == "stop" else RuntimeError):
            await asyncio.wait_for(task, timeout=5)
        assert signals.killed == [*_TERM, _KILL]
        assert not build.reading_cancelled
        assert git.holder.waited
        assert "hadn't ended" not in caplog.text

    @pytest.mark.asyncio
    async def test_a_build_still_going_after_the_grace_is_sigkilled_and_waited_for(
        self,
        repo: Path,
        git: _FakeGit,
        signals: _Signals,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        self._grace(monkeypatch, 0.05)
        build = _HeldBuild()
        self._at_the_commit(git, build)
        task = _resolving(EngineSpec("test-engine", SHA), repo, RunWorktrees(repo))
        await build.running.wait()

        task.cancel()
        await _until(lambda: len(signals.killed) == 3)
        assert signals.killed == [*_TERM, _KILL]
        assert "The engine build hadn't ended within 0.05 s of the stop" in caplog.text
        await asyncio.sleep(0.1)
        assert not task.done()
        assert not git.holder.stdin.closed
        build.exit()

        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=5)
        assert not build.reading_cancelled
        assert git.holder.waited

    @pytest.mark.asyncio
    async def test_a_second_stop_sigkills_at_once(
        self,
        repo: Path,
        git: _FakeGit,
        signals: _Signals,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """As a second Ctrl-C would. The run still waits for the build to exit."""
        self._grace(monkeypatch, 60)
        build = _HeldBuild()
        self._at_the_commit(git, build)
        task = _resolving(EngineSpec("test-engine", SHA), repo, RunWorktrees(repo))
        await build.running.wait()
        task.cancel()
        await _until(lambda: bool(signals.killed))

        task.cancel()
        await _until(lambda: len(signals.killed) == 3)
        assert signals.killed == [*_TERM, _KILL]
        await asyncio.sleep(0.1)
        assert not task.done()
        build.exit()

        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=5)
        assert git.holder.waited
        assert "hadn't ended" not in caplog.text

    @pytest.mark.asyncio
    async def test_a_third_stop_waits_no_longer(
        self, repo: Path, git: _FakeGit, signals: _Signals, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Only a process outside the group, which SIGKILL didn't reach, could hold it up still.

        The build never exits here. Once the test is over, it does, so a run
        that ignored the stop would end rather than hang the test.
        """
        self._grace(monkeypatch, 60)
        build = _HeldBuild()
        self._at_the_commit(git, build)
        task = _resolving(EngineSpec("test-engine", SHA), repo, RunWorktrees(repo))
        await build.running.wait()
        task.cancel()
        await _until(lambda: bool(signals.killed))
        task.cancel()
        await _until(lambda: len(signals.killed) == 3)

        task.cancel()

        try:
            await asyncio.wait([task], timeout=5)
            assert task.done(), "the run still waits for the build"
            assert task.cancelled()
            assert git.holder.waited
        finally:
            build.exit()
            await asyncio.wait([task], timeout=5)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("code", [0, 2])
    async def test_a_build_whose_shell_has_exited_is_still_stopped(
        self,
        repo: Path,
        git: _FakeGit,
        signals: _Signals,
        monkeypatch: pytest.MonkeyPatch,
        code: int,
    ) -> None:
        """What the shell left holding its output gets SIGTERM, however the shell exited.

        The shell's ID may be another's, but the group's is the run's while
        the holder holds it. The run waits for the output to end, not for the
        shell, which asyncio sees has exited.
        """
        self._grace(monkeypatch, 60)
        build = _HeldBuild(returncode=code)
        self._at_the_commit(git, build)
        task = _resolving(EngineSpec("test-engine", SHA), repo, RunWorktrees(repo))
        await build.running.wait()

        task.cancel()
        await _until(lambda: bool(signals.killed))
        await asyncio.sleep(0.1)
        assert signals.killed == _TERM
        assert not task.done()
        build.exit(code)

        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=5)
        assert signals.killed == [*_TERM, _KILL]
        assert not build.reading_cancelled

    @pytest.mark.asyncio
    async def test_the_group_isnt_signalled_once_its_holder_has_exited(
        self, repo: Path, git: _FakeGit, signals: _Signals, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Killed by something else, the holder may have left the group gone, and its ID another's.

        The run still waits for the build to exit.
        """
        self._grace(monkeypatch, 0.05)
        build = _HeldBuild()
        self._at_the_commit(git, build)
        task = _resolving(EngineSpec("test-engine", SHA), repo, RunWorktrees(repo))
        await build.running.wait()
        git.holder.returncode = -signal.SIGKILL

        task.cancel()
        await asyncio.sleep(0.2)
        assert not task.done()
        build.exit()

        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=5)
        assert signals.killed == []
        assert git.holder.waited

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "gone",
        [ProcessLookupError, PermissionError],
        ids=["empty-group", "unreaped-zombie-on-macos"],
    )
    async def test_a_group_already_gone_still_stops_the_run(
        self,
        repo: Path,
        git: _FakeGit,
        signals: _Signals,
        monkeypatch: pytest.MonkeyPatch,
        gone: type[OSError],
    ) -> None:
        """As when the holder has died, but asyncio hasn't seen it exit yet."""
        self._grace(monkeypatch, 0.05)
        build = _HeldBuild()
        self._at_the_commit(git, build)
        signals.errors.extend([gone(), gone(), gone()])
        task = _resolving(EngineSpec("test-engine", SHA), repo, RunWorktrees(repo))
        await build.running.wait()

        task.cancel()
        await _until(lambda: len(signals.killed) == 3)
        build.exit()

        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=5)
        assert signals.killed == [*_TERM, _KILL]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("where", ["working-tree", "kept-worktree"])
    async def test_any_other_build_is_not_signalled_or_waited_for(
        self, repo: Path, git: _FakeGit, signals: _Signals, where: str
    ) -> None:
        """As before. SIGKILLed mid-write, it could leave a file the next build takes as built."""
        build = _HeldBuild()
        spec, worktrees = self._elsewhere(where, repo, git, build)
        task = _resolving(spec, repo, worktrees)
        await build.running.wait()

        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=5)
        assert signals.killed == []
        assert build.reading_cancelled
        assert not build.waiting.is_set()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("code", [0, 2])
    async def test_a_build_that_ends_is_not_signalled(
        self, repo: Path, git: _FakeGit, signals: _Signals, code: int
    ) -> None:
        self._at_the_commit(git, _Process(code))

        with contextlib.suppress(WorktreeError):
            await resolve_engine_path(
                EngineSpec("test-engine", SHA), repo_root=repo, worktrees=RunWorktrees(repo)
            )

        assert signals.killed == []
        assert git.holder.waited

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "error",
        [asyncio.CancelledError(), FileNotFoundError("no such directory")],
        ids=["stopped", "failed"],
    )
    async def test_a_build_stopped_or_failing_as_it_starts_has_its_group_sigkilled(
        self, repo: Path, git: _FakeGit, signals: _Signals, error: BaseException
    ) -> None:
        """asyncio kills the shell of a build stopped as it starts, but nothing it has started."""
        self._at_the_commit(git, _Process(0))
        git.build_error = error

        with pytest.raises(type(error)):
            await resolve_engine_path(
                EngineSpec("test-engine", SHA), repo_root=repo, worktrees=RunWorktrees(repo)
            )

        assert signals.killed == [_KILL]
        assert git.holder.waited

    @pytest.mark.asyncio
    @pytest.mark.parametrize("where", ["working-tree", "kept-worktree"])
    async def test_any_other_build_stopped_as_it_starts_is_not_signalled(
        self, repo: Path, git: _FakeGit, signals: _Signals, where: str
    ) -> None:
        """It has no holder, so nothing the run could signal: the stop goes on as it came."""
        spec, worktrees = self._elsewhere(where, repo, git, _Process(0))
        git.build_error = asyncio.CancelledError()

        with pytest.raises(asyncio.CancelledError):
            await resolve_engine_path(spec, repo_root=repo, worktrees=worktrees)

        assert signals.killed == []

    @pytest.mark.asyncio
    async def test_no_build_starts_if_its_holder_exits_as_it_starts(
        self, repo: Path, git: _FakeGit
    ) -> None:
        """The group would have nothing to hold its ID."""
        self._at_the_commit(git, _Process(0))
        git.holder.stdout.line = b""

        with pytest.raises(OSError, match="exited as it started"):
            await resolve_engine_path(
                EngineSpec("test-engine", SHA), repo_root=repo, worktrees=RunWorktrees(repo)
            )

        assert git.builds() == []
        assert git.holder.waited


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
        # Four git calls, the build, and what holds the build's process group.
        assert len(git.calls) == 6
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
