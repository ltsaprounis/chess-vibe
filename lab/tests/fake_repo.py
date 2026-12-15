"""An in-memory git repository for the unit tests of the lab's commands.

It does what the lab asks of :class:`lab.git.Git`, with commits as
dictionaries of file contents, and refs updated all together or not at all,
as ``update-ref --stdin`` does. Trees are content-addressed: the same files
give the same tree, whichever commit they're in.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from lab.git import GitError, NotAFileError, RefUpdate


def _under(found: Sequence[str], paths: Sequence[str]) -> list[str]:
    """The paths in ``found`` at or below any of ``paths``, each taken literally, as git does."""
    return [p for p in found if any(p == x or p.startswith(f"{x}/") for x in paths)]


@dataclass(frozen=True)
class FakeCommit:
    parents: tuple[str, ...]
    files: Mapping[str, str]
    message: str


@dataclass
class FakeRepo:
    """Commits, refs and a working tree's state, all in memory."""

    commits: dict[str, FakeCommit] = field(default_factory=lambda: dict[str, FakeCommit]())
    refs: dict[str, str] = field(default_factory=lambda: dict[str, str]())
    head_commit: str | None = None
    dirty_paths: list[str] = field(default_factory=lambda: list[str]())
    unwatched_paths: list[str] = field(default_factory=lambda: list[str]())
    # Untracked files git ignores, such as a build's.
    ignored_paths: list[str] = field(default_factory=lambda: list[str]())
    checked_out: set[str] = field(default_factory=lambda: {"refs/heads/main"})
    identity: bool = True
    ref_messages: list[str] = field(default_factory=lambda: list[str]())
    # Refs whose lock git can't take, as a stale ``.lock`` file stops it, and
    # "packed-refs" for packed-refs.lock, which any delete needs.
    locked: set[str] = field(default_factory=lambda: set[str]())
    symbolic: set[str] = field(default_factory=lambda: set[str]())
    # File modes other than 100644, by commit and path, such as 120000 for a symlink.
    modes: dict[tuple[str, str], str] = field(default_factory=lambda: dict[tuple[str, str], str]())

    def add_commit(
        self, files: Mapping[str, str | None], parents: Sequence[str] = (), message: str = "c"
    ) -> str:
        """Make a commit: the first parent's files, changed by ``files`` (None deletes)."""
        merged = dict(self.commits[parents[0]].files) if parents else {}
        for path, content in files.items():
            if content is None:
                merged.pop(path, None)
            else:
                merged[path] = content
        digest = hashlib.sha1(
            repr((tuple(parents), sorted(merged.items()), message, len(self.commits))).encode()
        ).hexdigest()
        self.commits[digest] = FakeCommit(tuple(parents), merged, message)
        return digest

    def _get(self, commit: str) -> FakeCommit:
        """A commit, or GitError for anything else, as git fails on an object it can't read."""
        if commit not in self.commits:
            raise GitError(f"fatal: not a valid commit: {commit}")
        return self.commits[commit]

    def commit(self, rev: str) -> str | None:
        if rev in self.commits:
            return rev
        for name in (rev, f"refs/heads/{rev}"):
            if name in self.refs:
                return self.refs[name]
        if rev == "HEAD":
            return self.head_commit
        return None

    def ref(self, name: str) -> str | None:
        return self.refs.get(name)

    def refs_under(self, prefix: str) -> list[str]:
        return sorted(name for name in self.refs if name.startswith(prefix))

    def parents(self, commit: str) -> list[str]:
        return list(self._get(commit).parents)

    def message(self, commit: str) -> str:
        return self._get(commit).message.strip()

    def head(self) -> str | None:
        return self.head_commit

    def can_commit(self) -> bool:
        return self.identity

    def changed_paths(self, old: str, new: str) -> list[str]:
        before, after = self._get(old).files, self._get(new).files
        return sorted(p for p in before.keys() | after.keys() if before.get(p) != after.get(p))

    def tree(self, commit: str, path: str) -> str | None:
        prefix = f"{path}/"
        inside = sorted((p, c) for p, c in self._get(commit).files.items() if p.startswith(prefix))
        if not inside:
            return None
        return hashlib.sha1(repr(inside).encode()).hexdigest()

    def top_level(self, commit: str) -> list[tuple[str, str]]:
        files = self._get(commit).files
        found: list[tuple[str, str]] = []
        for name in sorted({path.split("/", 1)[0] for path in files}):
            if name in files:
                found.append((name, hashlib.sha1(f"blob {files[name]}".encode()).hexdigest()))
            else:
                found.append((name, self.tree(commit, name) or ""))
        return found

    def entries(self, commit: str, path: str) -> list[tuple[str, str]]:
        prefix = f"{path}/"
        found: dict[str, str] = {}
        for name in self._get(commit).files:
            if name.startswith(prefix):
                rest = name[len(prefix) :]
                child = rest.split("/", 1)[0]
                mode = "040000" if "/" in rest else self.modes.get((commit, name), "100644")
                found[child] = mode
        return sorted(found.items())

    def files(self, commit: str) -> list[str]:
        return sorted(self._get(commit).files)

    def trees_in_history(self, tip: str, path: str) -> set[str]:
        trees: set[str] = set()
        seen: set[str] = set()
        todo = [tip]
        while todo:
            commit = todo.pop()
            if commit in seen:
                continue
            seen.add(commit)
            tree = self.tree(commit, path)
            if tree is not None:
                trees.add(tree)
            todo.extend(self.commits[commit].parents)
        return trees

    def read_file(self, commit: str, path: str) -> str | None:
        files = self._get(commit).files
        if path not in files and any(p.startswith(f"{path}/") for p in files):
            raise NotAFileError(f"{path} at {commit} isn't a file, it's a tree")
        return files.get(path)

    def is_ancestor(self, ancestor: str, commit: str) -> bool:
        seen: set[str] = set()
        todo = [commit]
        while todo:
            current = todo.pop()
            if current == ancestor:
                return True
            if current not in seen:
                seen.add(current)
                todo.extend(self._get(current).parents)
        return False

    def dirty(self, paths: Sequence[str]) -> list[str]:
        return _under(self.dirty_paths, paths)

    def unwatched(self, paths: Sequence[str]) -> list[str]:
        return _under(self.unwatched_paths, paths)

    def ignored(self, paths: Sequence[str]) -> list[str]:
        return _under(self.ignored_paths, paths)

    def index_top_level(self) -> list[str]:
        """The names of every path git could list, as the fake keeps no index of its own.

        git status and ls-files list a path only under a name in the index,
        in HEAD's tree or on the disk, and the fake's lists stand for all three.
        """
        head = [] if self.head_commit is None else list(self._get(self.head_commit).files)
        found = (*head, *self.dirty_paths, *self.unwatched_paths, *self.ignored_paths)
        return sorted({path.split("/", 1)[0] for path in found})

    def checked_out_branches(self) -> set[str]:
        return set(self.checked_out)

    def commit_file(self, parent: str, path: str, content: str, message: str) -> str:
        return self.add_commit({path: content}, [parent], message)

    def commit_subtree(self, source: str, path: str, message: str) -> str:
        prefix = f"{path}/"
        inside = {p: c for p, c in self.commits[source].files.items() if p.startswith(prefix)}
        if not inside:
            raise GitError(f"{path} isn't a directory at {source}")
        return self.add_commit(inside, (), message)

    def is_symbolic(self, name: str) -> bool:
        return name in self.symbolic

    def check_updates(self, updates: Sequence[RefUpdate]) -> None:
        for update in updates:
            if update.ref in self.locked or (update.new is None and "packed-refs" in self.locked):
                held = "packed-refs" if update.ref not in self.locked else update.ref
                raise GitError(f"Unable to create '{held}.lock': File exists")
            current = self.refs.get(update.ref)
            if current != update.old:
                raise GitError(f"{update.ref} is {current}, expected {update.old}")
            if update.old is None:
                # As git, which keeps a ref as a file named by its path.
                for other in self.refs:
                    if update.ref.startswith(f"{other}/") or other.startswith(f"{update.ref}/"):
                        raise GitError(f"cannot lock ref '{update.ref}': '{other}' exists")

    def update_refs(self, updates: Sequence[RefUpdate], message: str) -> None:
        self.check_updates(updates)
        for update in updates:
            if update.new is None:
                del self.refs[update.ref]
                self.symbolic.discard(update.ref)
            elif update.new != update.old:
                self.refs[update.ref] = update.new
        self.ref_messages.append(message)
