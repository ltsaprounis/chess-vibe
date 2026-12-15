"""The lab's git layer: every git command the lab runs, against one explicit repository.

Every command runs as ``git -C <repo>``, from that directory, with the
environment variables that would point git at another repository removed.
So the lab only ever reads or writes the repository it was given, never the
one it happens to be run from.

Writes never touch a working tree or the real index. A ledger commit is built
with plumbing, through an index file of its own, and isn't signed, and refs
move together in one ``update-ref`` transaction that applies every update or
none.
"""

from __future__ import annotations

import contextlib
import logging
import os
import shutil
import subprocess
import tempfile
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

logger = logging.getLogger(__name__)

# Variables that make git use a repository, index or object store other than
# the one ``-C`` names. A git hook, for one, runs with GIT_DIR set.
REPOSITORY_VARIABLES = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_NAMESPACE",
    "GIT_PREFIX",
)

# Variables that change how git reads the paths it's given. With
# GIT_LITERAL_PATHSPECS, git takes ":(literal)shared" as a name, so the
# harness check's questions would match nothing, and ls-tree refuses the
# glob and icase ones outright, failing every lookup the lab makes.
PATHSPEC_VARIABLES = (
    "GIT_LITERAL_PATHSPECS",
    "GIT_GLOB_PATHSPECS",
    "GIT_NOGLOB_PATHSPECS",
    "GIT_ICASE_PATHSPECS",
)

# How long one git command may take. They all take milliseconds, apart from
# adding a worktree, which checks out every file.
DEFAULT_TIMEOUT_S = 120.0

# How long a ref transaction waits for a lock another git command holds, such
# as packed-refs.lock while `git gc` packs refs, before it fails. git's own
# defaults are a tenth of a second for a ref, a second for packed-refs, and
# a tenth of a second for the one lock of git's reftable backend.
REF_LOCK_TIMEOUT_MS = 10_000


# The options that make a ref transaction wait for a lock, on either of git's
# ref backends: each reads only its own. Every transaction also runs with
# --no-deref, so it never follows a symbolic ref: deleting a symbolic
# refs/lab/pending would otherwise delete whatever it points at.
_REF_LOCK_WAIT = (
    "-c",
    f"core.filesRefLockTimeout={REF_LOCK_TIMEOUT_MS}",
    "-c",
    f"core.packedRefsTimeout={REF_LOCK_TIMEOUT_MS}",
    "-c",
    f"reftable.lockTimeout={REF_LOCK_TIMEOUT_MS}",
)

# git's exit code for options it doesn't know, as a git older than 2.36 gives
# for `git worktree list -z`.
_USAGE_ERROR = 129


class GitError(Exception):
    """A git command failed, or its output wasn't what the lab expects."""


class NotAFileError(GitError):
    """A path in a commit holds something other than a file, such as a directory.

    Unlike a git command that failed, which another try might get past, it's
    what the commit holds.
    """


def clean_environment(drop: Iterable[str] = ()) -> dict[str, str]:
    """This process's environment, without the variables that point git elsewhere.

    Nor those that change how git reads the paths it's given. The lab's git
    commands run with it, and so do the runner, whose worktree commands run
    from the repository root without ``-C``, and step 4's checks.

    Args:
        drop: More variables to leave out.
    """
    dropped = {*REPOSITORY_VARIABLES, *PATHSPEC_VARIABLES, *drop}
    return {k: v for k, v in os.environ.items() if k not in dropped}


@dataclass(frozen=True)
class RefUpdate:
    """One ref to write in a transaction.

    Attributes:
        ref: The full ref name, such as ``refs/heads/lab/main``.
        new: The commit it should point at, or None to delete it.
        old: The commit it must point at now, or None if it must not exist.
    """

    ref: str
    new: str | None
    old: str | None

    def command(self) -> str:
        """The line that makes this update in ``git update-ref --stdin``.

        A ref given its own value as new and old is only verified.
        """
        if self.new is not None and self.new == self.old:
            return f"verify {self.ref} {self.old}"
        if self.new is None:
            if self.old is None:
                raise ValueError(f"deleting {self.ref} needs the commit it points at")
            return f"delete {self.ref} {self.old}"
        if self.old is None:
            return f"create {self.ref} {self.new}"
        return f"update {self.ref} {self.new} {self.old}"


class Repo(Protocol):
    """The git operations the lab's commands use: :class:`Git`, or a fake in unit tests."""

    def commit(self, rev: str) -> str | None:
        """The full SHA of the commit ``rev`` names, or None."""
        ...

    def ref(self, name: str) -> str | None:
        """What a ref points at, or None."""
        ...

    def refs_under(self, prefix: str) -> list[str]:
        """Every ref below ``prefix``, which ends with ``/``, sorted."""
        ...

    def parents(self, commit: str) -> list[str]:
        """A commit's parents."""
        ...

    def message(self, commit: str) -> str:
        """A commit's message, without the blank lines around it."""
        ...

    def is_ancestor(self, ancestor: str, commit: str) -> bool:
        """Whether ``ancestor`` is ``commit`` or in its history."""
        ...

    def head(self) -> str | None:
        """The commit checked out."""
        ...

    def can_commit(self) -> bool:
        """Whether git has an identity to commit with."""
        ...

    def changed_paths(self, old: str, new: str) -> list[str]:
        """Every path that differs between two commits."""
        ...

    def tree(self, commit: str, path: str) -> str | None:
        """A directory's tree object at a commit, or None."""
        ...

    def top_level(self, commit: str) -> list[tuple[str, str]]:
        """Each entry at the root of a commit's tree: its name and its object."""
        ...

    def index_top_level(self) -> list[str]:
        """Each name at the root of the index: the first component of every path git tracks."""
        ...

    def files(self, commit: str) -> list[str]:
        """Every file in a commit."""
        ...

    def entries(self, commit: str, path: str) -> list[tuple[str, str]]:
        """A directory's entries at a commit: each one's name and git file mode, sorted."""
        ...

    def trees_in_history(self, tip: str, path: str) -> set[str]:
        """Every tree a directory has had in the commits reachable from ``tip``."""
        ...

    def read_file(self, commit: str, path: str) -> str | None:
        """A file's text at a commit, or None."""
        ...

    def dirty(self, paths: Sequence[str]) -> list[str]:
        """Changed or untracked files at or under the given paths, each taken literally."""
        ...

    def unwatched(self, paths: Sequence[str]) -> list[str]:
        """Tracked files at or under the given paths whose changes git status doesn't show."""
        ...

    def ignored(self, paths: Sequence[str]) -> list[str]:
        """Untracked files git ignores at or under the given paths, each taken literally.

        git names a folder it doesn't look inside whole: see :meth:`Git.ignored`.
        """
        ...

    def checked_out_branches(self) -> set[str]:
        """Every branch checked out in a worktree."""
        ...

    def commit_file(self, parent: str, path: str, content: str, message: str) -> str:
        """A new commit changing one file."""
        ...

    def commit_subtree(self, source: str, path: str, message: str) -> str:
        """A new commit with no parent, holding only a directory as it is at ``source``."""
        ...

    def update_refs(self, updates: Sequence[RefUpdate], message: str) -> None:
        """Write refs in one transaction."""
        ...

    def is_symbolic(self, name: str) -> bool:
        """Whether a ref is a symbolic ref, pointing at another ref."""
        ...

    def check_updates(self, updates: Sequence[RefUpdate]) -> None:
        """Check that a transaction would go through, and write nothing."""
        ...


def parse_status(output: str) -> list[str]:
    """Read the paths from ``git status --porcelain=v1 -z``.

    A rename or a copy names two paths, and both are returned, whether git
    found it in the index or in the working tree, as it does for a file
    deleted beside one added with ``--intent-to-add``.
    """
    entries = output.split("\0")
    paths: list[str] = []
    index = 0
    while index < len(entries):
        entry = entries[index]
        index += 1
        if not entry:
            continue
        status, path = entry[:2], entry[3:]
        paths.append(path)
        if any(column in "RC" for column in status) and index < len(entries):
            paths.append(entries[index])
            index += 1
    return paths


def _literally(paths: Sequence[str]) -> list[str]:
    """Pathspecs that match each path as it's spelt, never as a pattern."""
    return [f":(literal){path}" for path in paths]


def _porcelain_lines(output: str, nul: bool) -> list[str]:
    """The lines of ``git worktree list --porcelain``, with ``-z`` if ``nul``.

    With ``-z``, each line ends with a NUL, so a path can hold any other
    character, a newline included. Without it, as from a git older than 2.36,
    a newline in a path splits it.
    """
    return output.split("\0" if nul else "\n")


def parse_worktree_branches(output: str, *, nul: bool = True) -> set[str]:
    """Read the branches checked out in any worktree from ``git worktree list --porcelain``."""
    prefix = "branch "
    return {
        line.removeprefix(prefix)
        for line in _porcelain_lines(output, nul)
        if line.startswith(prefix)
    }


def parse_ls_tree(output: str) -> tuple[str, str] | None:
    """Read the type and object of the one entry ``git ls-tree -z <commit> -- <path>`` gives."""
    entry = output.split("\0", 1)[0]
    if not entry:
        return None
    info = entry.split("\t", 1)[0]
    _, kind, obj = info.split(" ")
    return kind, obj


def _warn_unremoved(function: Callable[..., object], path: str, error: BaseException) -> None:
    """Log what a cleanup couldn't delete, and let it go on with the rest."""
    logger.warning("git: couldn't remove %s: %s", path, error)


@contextlib.contextmanager
def _scratch_index() -> Iterator[dict[str, str]]:
    """An index file of the lab's own, in a new temporary directory, as git's environment.

    Raises:
        GitError: If the directory can't be made, as on a full disk, so a
            caller recording a result reports it as it does any git failure.
    """
    try:
        scratch = tempfile.mkdtemp(prefix="lab-index-")
    except OSError as e:
        raise GitError(f"couldn't make a temporary directory for git's index: {e}") from e
    try:
        yield {"GIT_INDEX_FILE": str(Path(scratch) / "index")}
    finally:
        # The commit is made by then: a directory left behind can't undo it.
        shutil.rmtree(scratch, onexc=_warn_unremoved)


class Git:
    """Runs git in one repository."""

    def __init__(self, repo: Path, *, timeout_s: float = DEFAULT_TIMEOUT_S) -> None:
        """Set up git for a repository.

        Args:
            repo: The repository's top-level directory.
            timeout_s: Time allowed for each command.
        """
        self.repo = repo
        self._timeout_s = timeout_s

    def _result(
        self,
        args: Sequence[str],
        stdin: str | None,
        env: Mapping[str, str] | None,
        errors: str = "strict",
    ) -> subprocess.CompletedProcess[str]:
        environment = clean_environment()
        if env is not None:
            environment.update(env)
        # Each command runs in a session of its own, so a Ctrl-C or a hangup
        # sent to the lab's process group, as the lab stops, can't kill git
        # half-way through recording what the lab is stopping for.
        try:
            result = subprocess.run(
                ["git", "-C", str(self.repo), *args],
                cwd=self.repo,
                input=None if stdin is None else stdin.encode("utf-8"),
                capture_output=True,
                timeout=self._timeout_s,
                env=environment,
                check=False,
                start_new_session=True,
                stdin=subprocess.DEVNULL if stdin is None else None,
            )
            # Decoded here, not in text mode, which would turn every \r into
            # \n: a path git prints can hold a \r. stderr is only ever quoted,
            # and git translates it into the locale's encoding, which needn't
            # be UTF-8, so what can't be read doesn't fail the command.
            return subprocess.CompletedProcess(
                result.args,
                result.returncode,
                result.stdout.decode("utf-8", errors=errors),
                result.stderr.decode("utf-8", errors="replace"),
            )
        except (subprocess.TimeoutExpired, OSError, UnicodeError) as e:
            # A hung or missing git, or text git can't be given, is a failure
            # the lab reports, like any other git error, rather than a crash
            # after hours of games.
            raise GitError(f"git {' '.join(args)} failed: {e}") from e

    def run(
        self,
        *args: str,
        stdin: str | None = None,
        env: Mapping[str, str] | None = None,
        errors: str = "strict",
    ) -> str:
        """Run a git command and return its stdout.

        Args:
            *args: The command and its arguments, after ``git -C <repo>``.
            stdin: Text to write to its stdin.
            env: Environment variables to add.
            errors: What to do with stdout that isn't UTF-8, as ``bytes.decode``
                takes it: by default the command fails.

        Returns:
            Its stdout.

        Raises:
            GitError: If it exits other than 0, or its stdout can't be decoded.
                The message names the command and quotes its stderr.
        """
        result = self._result(args, stdin, env, errors)
        if result.returncode != 0:
            raise GitError(
                f"git {' '.join(args)} failed ({result.returncode}): {result.stderr.strip()}"
            )
        return result.stdout

    def _lookup(self, *args: str) -> str | None:
        """Run a ``--verify --quiet`` lookup: its output, or None if there's no such object.

        Such a lookup exits 1 when the name resolves to nothing of the kind
        asked for, sometimes still explaining on stderr (a tree asked for as
        a commit). A real error, such as a missing repository, exits 128.
        """
        result = self._result(args, None, None)
        if result.returncode == 1:
            return None
        if result.returncode != 0:
            raise GitError(
                f"git {' '.join(args)} failed ({result.returncode}): {result.stderr.strip()}"
            )
        return result.stdout.strip()

    def commit(self, rev: str) -> str | None:
        """The full SHA of the commit ``rev`` names, or None if it names no commit."""
        return self._lookup(
            "rev-parse", "--verify", "--quiet", "--end-of-options", f"{rev}^{{commit}}"
        )

    def ref(self, name: str) -> str | None:
        """What a ref points at, or None if it doesn't exist."""
        return self._lookup("rev-parse", "--verify", "--quiet", "--end-of-options", name)

    def refs_under(self, prefix: str) -> list[str]:
        """Every ref below ``prefix``, such as ``refs/lab/rejected/``, sorted.

        The prefix ends with ``/``: git matches whole path components, so
        ``refs/lab/rej`` would match nothing.
        """
        output = self.run("for-each-ref", "--format=%(refname)", prefix)
        return sorted(output.split())

    def parents(self, commit: str) -> list[str]:
        """A commit's parents, first parent first."""
        return self.run("rev-list", "--parents", "-n", "1", commit, "--").split()[1:]

    def message(self, commit: str) -> str:
        """A commit's message, without the blank lines around it.

        It uses ``rev-list``, as :meth:`trees_in_history` does, since ``git
        log`` can put a signature's check before the message, if the user's
        ``log.showSignature`` asks for one. git gives a message written in
        another encoding as UTF-8, and a byte that can't be read comes back
        as U+FFFD.
        """
        output = self.run(
            "rev-list",
            "-n",
            "1",
            "--format=%B",
            "--encoding=UTF-8",
            commit,
            "--",
            errors="replace",
        )
        # The first line names the commit.
        return output.partition("\n")[2].strip()

    def is_ancestor(self, ancestor: str, commit: str) -> bool:
        """Whether ``ancestor`` is ``commit`` or in its history."""
        args = ["merge-base", "--is-ancestor", ancestor, commit]
        result = self._result(args, None, None)
        if result.returncode not in (0, 1):
            raise GitError(
                f"git {' '.join(args)} failed ({result.returncode}): {result.stderr.strip()}"
            )
        return result.returncode == 0

    def head(self) -> str | None:
        """The commit checked out, or None on an unborn branch."""
        return self._lookup("rev-parse", "--verify", "--quiet", "HEAD")

    def _path(self, *args: str) -> Path:
        """The path a command prints, which ends with git's newline and nothing else of git's.

        A directory's name can end in a space or a tab, so only the newline goes.
        """
        return Path(self.run(*args).removesuffix("\n")).resolve()

    def toplevel(self) -> Path:
        """The top-level directory of the repository or worktree."""
        return self._path("rev-parse", "--show-toplevel")

    def common_dir(self) -> Path:
        """The git directory every worktree of the repository shares."""
        return self._path("rev-parse", "--path-format=absolute", "--git-common-dir")

    def can_commit(self) -> bool:
        """Whether git has an author and committer identity to commit with."""
        return all(
            self._result(["var", name], None, None).returncode == 0
            for name in ("GIT_AUTHOR_IDENT", "GIT_COMMITTER_IDENT")
        )

    def changed_paths(self, old: str, new: str) -> list[str]:
        """Every path that differs between two commits.

        Renames aren't detected, so a file moved between directories names
        both its old and its new path. A submodule counts too, whatever the
        user's ``diff.ignoreSubmodules`` or a ``.gitmodules`` file says. A
        name that isn't UTF-8, as a commit made on Linux can hold, comes
        back with U+FFFD for each byte that can't be read, and every other
        character as it is, so a check of its directories or its extension
        still holds.

        Every path, rather than those a pathspec picks: git matches one byte
        for byte, or ignoring only ASCII letters' case, so a pathspec for
        ``shared`` misses ``Shared/__init__.py``, and the same path spelt
        with a long s (U+017F) in place of the s, both of which a Mac checks
        out into ``shared/``. The lab sorts the paths out itself (see
        :func:`lab.layout.place_in`). Two commits' trees are compared, so no
        submodule is opened, and nothing outside them can fail the diff.
        """
        output = self.run(
            "diff",
            "--name-only",
            "--no-renames",
            "--ignore-submodules=none",
            "-z",
            old,
            new,
            "--",
            errors="replace",
        )
        return [path for path in output.split("\0") if path]

    def _entry(self, commit: str, path: str) -> tuple[str, str] | None:
        return parse_ls_tree(self.run("ls-tree", "-z", commit, "--", path))

    def tree(self, commit: str, path: str) -> str | None:
        """The tree object of a directory at a commit, or None if it isn't a directory there.

        The same contents give the same tree, whichever commit they're in.
        """
        entry = self._entry(commit, path)
        if entry is None or entry[0] != "tree":
            return None
        return entry[1]

    def top_level(self, commit: str) -> list[tuple[str, str]]:
        """Each entry at the root of a commit's tree, in git's order: its name and its object.

        The object is a tree for a directory, a blob for a file, and a commit
        for a submodule. A name that isn't UTF-8 comes back as
        :meth:`changed_paths` gives one.
        """
        output = self.run("ls-tree", "-z", commit, "--", errors="replace")
        found: list[tuple[str, str]] = []
        for entry in output.split("\0"):
            if entry:
                info, name = entry.split("\t", 1)
                found.append((name, info.split(" ")[2]))
        return found

    def index_top_level(self) -> list[str]:
        """Each name at the root of the index, sorted: the first component of every path git tracks.

        It reads only the index, so no submodule is opened. A name that isn't
        UTF-8 comes back as :meth:`changed_paths` gives one.
        """
        output = self.run("ls-files", "-z", errors="replace")
        return sorted({path.split("/", 1)[0] for path in output.split("\0") if path})

    def files(self, commit: str) -> list[str]:
        """Every file in a commit, by its path from the repository root."""
        output = self.run("ls-tree", "-r", "-z", "--name-only", commit, "--")
        return [path for path in output.split("\0") if path]

    def entries(self, commit: str, path: str) -> list[tuple[str, str]]:
        """A directory's entries at a commit: each one's name and git file mode, sorted.

        The mode is 040000 for a directory, 120000 for a symlink, and 100644
        or 100755 for a file. Empty if there's no directory at that path.
        """
        prefix = f"{path}/"
        output = self.run("ls-tree", "-z", commit, "--", prefix)
        found: list[tuple[str, str]] = []
        for entry in output.split("\0"):
            if entry:
                info, name = entry.split("\t", 1)
                found.append((name.removeprefix(prefix), info.split(" ", 1)[0]))
        return sorted(found)

    def trees_in_history(self, tip: str, path: str) -> set[str]:
        """Every tree a directory has had in the commits reachable from ``tip``.

        It reads only the commits that changed the directory, in two git
        commands however long the history is. It uses ``rev-list``, which the
        user's ``log.*`` settings don't change, as they would ``git log``'s.
        """
        commits = self.run("rev-list", "--full-history", tip, "--", path).split()
        if not commits:
            return set()
        names = "".join(f"{commit}:{path}\n" for commit in commits)
        # A commit that deleted the directory prints "<commit>:<path> missing".
        output = self.run("cat-file", "--batch-check=%(objectname) %(objecttype)", stdin=names)
        found = (line.split(" ") for line in output.splitlines())
        return {fields[0] for fields in found if fields[1:] == ["tree"]}

    def read_file(self, commit: str, path: str) -> str | None:
        """A file's text at a commit, or None if there's nothing at that path.

        Raises:
            NotAFileError: If the path is something other than a file.
            GitError: If git fails.
        """
        entry = self._entry(commit, path)
        if entry is None:
            return None
        kind, obj = entry
        if kind != "blob":
            raise NotAFileError(f"{path} at {commit} isn't a file, it's a {kind}")
        return self.run("cat-file", "blob", obj)

    def dirty(self, paths: Sequence[str]) -> list[str]:
        """Changed or untracked files at or under the given paths of the working tree.

        Each path is taken literally, as it's spelt, never as a pattern, and
        no paths ask about nothing, rather than the whole tree. Ignored files
        don't count. A changed submodule does, whatever the user's
        ``diff.ignoreSubmodules`` or a ``.gitmodules`` file says. git names a
        tracked file as it was committed, and an untracked one as the disk
        has it.
        """
        if not paths:
            return []
        # Without optional locks, status doesn't refresh and rewrite the
        # index, which a concurrent git command of the user's might hold.
        output = self.run(
            "--no-optional-locks",
            "status",
            "--porcelain=v1",
            "-z",
            "--untracked-files=all",
            "--ignore-submodules=none",
            "--",
            *_literally(paths),
        )
        return parse_status(output)

    def unwatched(self, paths: Sequence[str]) -> list[str]:
        """Tracked files at or under the given paths whose changes git status doesn't show.

        They're flagged ``--skip-worktree`` (which ``ls-files -v`` tags ``S``)
        or ``--assume-unchanged`` (tagged in lower case), as a local tweak to a
        tracked file is often kept out of commits. The paths are taken as
        :meth:`dirty` takes them.
        """
        if not paths:
            return []
        output = self.run("ls-files", "-v", "-z", "--", *_literally(paths))
        return [
            entry[2:]
            for entry in output.split("\0")
            if entry and (entry[0] == "S" or entry[0].islower())
        ]

    def ignored(self, paths: Sequence[str]) -> list[str]:
        """Untracked files git ignores at or under the given paths, which git status leaves out.

        Each is named as the disk has it, the ones in an ignored folder too,
        whatever rule ignores it: a ``.gitignore``, the repository's exclude
        file or the user's. A folder git doesn't look inside, another
        repository's or a worktree's, is named whole, ending in a slash, and
        a link to any folder is named as the link, without one. The paths are
        taken as :meth:`dirty` takes them.
        """
        if not paths:
            return []
        output = self.run(
            "ls-files",
            "-z",
            "--others",
            "--ignored",
            "--exclude-standard",
            "--",
            *_literally(paths),
        )
        return [path for path in output.split("\0") if path]

    def _worktree_list(self) -> tuple[str, bool]:
        """``git worktree list --porcelain``'s output, and whether its lines end with NULs.

        ``-z`` came in git 2.36: an older git refuses it as a usage error, and
        lists by line instead.
        """
        args = ["worktree", "list", "--porcelain", "-z"]
        result = self._result(args, None, None)
        if result.returncode == _USAGE_ERROR:
            return self.run(*args[:-1]), False
        if result.returncode != 0:
            raise GitError(
                f"git {' '.join(args)} failed ({result.returncode}): {result.stderr.strip()}"
            )
        return result.stdout, True

    def checked_out_branches(self) -> set[str]:
        """Every branch checked out in any of the repository's worktrees, as full ref names."""
        output, nul = self._worktree_list()
        return parse_worktree_branches(output, nul=nul)

    def add_worktree(self, path: Path, commit: str) -> None:
        """Check out a commit, detached, in a new worktree at ``path``."""
        self.run("worktree", "add", "--quiet", "--detach", str(path), commit)

    def remove_worktree(self, path: Path) -> None:
        """Remove a worktree the lab added, with whatever is in it."""
        self.run("worktree", "remove", "--force", str(path))

    def commit_file(self, parent: str, path: str, content: str, message: str) -> str:
        """Make a commit that changes one file, without touching any checkout.

        Args:
            parent: The commit to build on. The new commit has its tree, with
                ``path`` added or replaced.
            path: The file's path from the repository root.
            content: The file's new text.
            message: The commit message.

        Returns:
            The new commit. No ref points at it yet.
        """
        with _scratch_index() as env:
            self.run("read-tree", parent, env=env)
            blob = self.run("hash-object", "-w", "--stdin", stdin=content).strip()
            self.run("update-index", "--add", "--cacheinfo", f"100644,{blob},{path}", env=env)
            tree = self.run("write-tree", env=env).strip()
        # Never signed: a signing prompt would hang an unattended run. git 2.54's
        # commit-tree doesn't sign by config anyway, but says so explicitly.
        return self.run("commit-tree", "--no-gpg-sign", tree, "-p", parent, stdin=message).strip()

    def commit_subtree(self, source: str, path: str, message: str) -> str:
        """Make a commit with no parent that holds only a directory, as it is at ``source``.

        Like :meth:`commit_file`, it's built through an index file of its own,
        touches no checkout, and isn't signed. The directory keeps its tree
        object, so its tree hash is the same as at ``source``.

        Args:
            source: The commit to take the directory from.
            path: The directory's path from the repository root.
            message: The commit message.

        Returns:
            The new commit. No ref points at it yet.

        Raises:
            GitError: If ``path`` isn't a directory at ``source``.
        """
        with _scratch_index() as env:
            self.run("read-tree", f"--prefix={path}/", f"{source}:{path}", env=env)
            tree = self.run("write-tree", env=env).strip()
        return self.run("commit-tree", "--no-gpg-sign", tree, stdin=message).strip()

    def update_refs(self, updates: Sequence[RefUpdate], message: str) -> None:
        """Write refs in one transaction: every update happens, or none does.

        Raises:
            GitError: If any ref doesn't hold its expected old value, which
                includes a ref to be created that already exists, or another
                ref is in the way of one to be created, as ``refs/lab/rejected``
                is of ``refs/lab/rejected/1``.
        """
        lines = "".join(f"{update.command()}\n" for update in updates)
        self.run(*_REF_LOCK_WAIT, "update-ref", "--no-deref", "-m", message, "--stdin", stdin=lines)

    def check_updates(self, updates: Sequence[RefUpdate]) -> None:
        """Check that a transaction would go through, as :meth:`update_refs`, and write nothing.

        git prepares it, which locks each ref and so finds any ref in the
        way, then aborts it.

        Raises:
            GitError: If it wouldn't go through.
        """
        lines = "".join(f"{update.command()}\n" for update in updates)
        self.run(
            *_REF_LOCK_WAIT,
            "update-ref",
            "--no-deref",
            "--stdin",
            stdin=f"start\n{lines}prepare\nabort\n",
        )

    def is_symbolic(self, name: str) -> bool:
        """Whether a ref is a symbolic ref, pointing at another ref, which the lab never writes."""
        result = self._result(["symbolic-ref", "-q", name], None, None)
        if result.returncode not in (0, 1):
            raise GitError(
                f"git symbolic-ref -q {name} failed ({result.returncode}): {result.stderr.strip()}"
            )
        return result.returncode == 0
