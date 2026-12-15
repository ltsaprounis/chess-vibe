"""Integration tests for the lab's git layer, against throwaway repositories."""

from __future__ import annotations

import logging
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

import lab.git as lab_git
import pytest
from lab.git import Git, GitError, NotAFileError, RefUpdate
from lab.preflight import (
    harness_state,
    list_paths,
    require_creatable,
    require_lockable,
)
from lab.refusal import Refused

from tests.helpers import LONG_S, ZWNJ
from tests.repos import commit_files, commit_on, git, init_repo

pytestmark = pytest.mark.integration


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = init_repo(tmp_path / "repo")
    commit_files(root, {"engines/lab-engine/engine.py": "v1\n", "shared/lib.py": "x\n"}, "base")
    return root


class TestLookups:
    def test_commit_resolves_names_to_full_shas(self, repo: Path) -> None:
        head = git(repo, "rev-parse", "HEAD").strip()

        lab = Git(repo)

        assert lab.commit("HEAD") == head
        assert lab.commit("main") == head
        assert lab.commit(head[:10]) == head

    def test_commit_is_none_for_anything_else(self, repo: Path) -> None:
        tree = git(repo, "rev-parse", "HEAD^{tree}").strip()

        lab = Git(repo)

        assert lab.commit("no-such-branch") is None
        assert lab.commit(tree) is None
        assert lab.commit("--all") is None

    def test_ref(self, repo: Path) -> None:
        lab = Git(repo)

        assert lab.ref("refs/heads/lab/main") is None
        git(repo, "branch", "lab/main")
        assert lab.ref("refs/heads/lab/main") == git(repo, "rev-parse", "HEAD").strip()

    def test_parents(self, repo: Path) -> None:
        root = git(repo, "rev-parse", "HEAD").strip()
        child = commit_files(repo, {"a.txt": "a\n"})
        git(repo, "checkout", "-q", "-b", "side", root)
        side = commit_files(repo, {"b.txt": "b\n"})
        git(repo, "merge", "-q", "--no-edit", "main")
        merge = git(repo, "rev-parse", "HEAD").strip()

        lab = Git(repo)

        assert lab.parents(root) == []
        assert lab.parents(child) == [root]
        assert lab.parents(merge) == [side, child]

    def test_message(self, repo: Path) -> None:
        head = git(repo, "rev-parse", "HEAD").strip()
        lab = Git(repo)
        text = "\nOrder captures first\n\n  Why it should help.\n\nMore.\n\n"

        commit = lab.commit_subtree(head, "engines/lab-engine", text)
        without = lab.commit_subtree(head, "engines/lab-engine", "")

        assert lab.message(commit) == "Order captures first\n\n  Why it should help.\n\nMore."
        assert lab.message(without) == ""

    def test_message_is_utf_8_whatever_the_users_log_encoding(self, repo: Path) -> None:
        head = git(repo, "rev-parse", "HEAD").strip()
        lab = Git(repo)
        commit = lab.commit_subtree(head, "engines/lab-engine", "Pr\u00fcfe zuerst\n")
        git(repo, "config", "i18n.logOutputEncoding", "ISO-8859-1")

        assert lab.message(commit) == "Pr\u00fcfe zuerst"

    def test_message_of_a_signed_commit(self, repo: Path, tmp_path: Path) -> None:
        # git log would print what the signature's check says before it.
        gpg = tmp_path / "gpg"
        gpg.write_text(
            "#!/bin/sh\n"
            'case "$*" in *--verify*) echo checked >&2; exit 0 ;; esac\n'
            "cat > /dev/null\n"
            "echo '-----BEGIN PGP SIGNATURE-----'\n"
            "echo '[GNUPG:] SIG_CREATED ' >&2\n"
        )
        gpg.chmod(0o755)
        git(repo, "config", "gpg.format", "openpgp")
        git(repo, "config", "gpg.program", str(gpg))
        git(repo, "config", "log.showSignature", "true")
        git(repo, "commit", "-q", "--allow-empty", "-S", "-m", "Signed")
        assert git(repo, "log", "-1", "--format=%B").startswith("checked\n")

        assert Git(repo).message("HEAD") == "Signed"

    def test_message_that_isnt_utf_8(self, repo: Path) -> None:
        # git commit and commit-tree write UTF-8 or name the encoding, so only
        # another tool leaves such a commit. One bad byte mustn't fail the log.
        tree = git(repo, "rev-parse", "HEAD^{tree}").strip()
        who = "T <t@invalid> 1700000000 +0000"
        raw = f"tree {tree}\nauthor {who}\ncommitter {who}\n\n".encode() + b"Pr\xfcfe zuerst\n"
        made = subprocess.run(
            ["git", "-C", str(repo), "hash-object", "-t", "commit", "-w", "--stdin"],
            input=raw,
            capture_output=True,
            timeout=60,
            check=True,
        )

        assert Git(repo).message(made.stdout.decode().strip()) == "Pr\ufffdfe zuerst"

    def test_is_ancestor(self, repo: Path) -> None:
        first = git(repo, "rev-parse", "HEAD").strip()
        second = commit_files(repo, {"a.txt": "a\n"})
        lab = Git(repo)

        assert lab.is_ancestor(first, second)
        assert lab.is_ancestor(second, second)
        assert not lab.is_ancestor(second, first)

    def test_head_and_toplevel(self, repo: Path) -> None:
        lab = Git(repo)

        assert lab.head() == git(repo, "rev-parse", "HEAD").strip()
        assert lab.toplevel() == repo.resolve()

    @pytest.mark.parametrize("end", [" ", "\t"])
    def test_paths_whose_names_end_in_whitespace(self, tmp_path: Path, end: str) -> None:
        # git ends each path with a newline, and only the newline is git's.
        work = tmp_path / f"work{end}"
        work.mkdir()
        store = tmp_path / f"store{end}"
        git(work, "init", "-q", f"--separate-git-dir={store}")
        lab = Git(work)

        assert lab.toplevel() == work.resolve()
        assert lab.common_dir() == store.resolve()

    def test_common_dir_is_shared_by_worktrees(self, repo: Path, tmp_path: Path) -> None:
        linked = tmp_path / "linked"
        git(repo, "worktree", "add", "-q", "--detach", str(linked), "HEAD")

        assert Git(repo).common_dir() == (repo / ".git").resolve()
        assert Git(linked).common_dir() == (repo / ".git").resolve()

    def test_can_commit_with_an_identity(self, repo: Path) -> None:
        assert Git(repo).can_commit()

    def test_cannot_commit_without_an_identity(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        anonymous = tmp_path / "anonymous"
        anonymous.mkdir()
        git(anonymous, "init", "-q")
        git(anonymous, "config", "user.useConfigOnly", "true")
        home = tmp_path / "home"
        home.mkdir()
        # Hide every config file but the repository's own, and any identity
        # in the environment.
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("XDG_CONFIG_HOME", str(home))
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(home / "gitconfig"))
        monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
        for name in (
            "GIT_AUTHOR_NAME",
            "GIT_AUTHOR_EMAIL",
            "GIT_COMMITTER_NAME",
            "GIT_COMMITTER_EMAIL",
            "EMAIL",
        ):
            monkeypatch.delenv(name, raising=False)

        assert not Git(anonymous).can_commit()


class TestTreesAndPaths:
    def test_changed_paths_lists_both_sides_of_a_rename(self, repo: Path) -> None:
        base = git(repo, "rev-parse", "HEAD").strip()
        git(repo, "mv", "shared/lib.py", "engines/lab-engine/lib.py")
        candidate = commit_files(repo, {"engines/lab-engine/engine.py": "v2\n"})

        paths = Git(repo).changed_paths(base, candidate)

        assert sorted(paths) == [
            "engines/lab-engine/engine.py",
            "engines/lab-engine/lib.py",
            "shared/lib.py",
        ]

    def test_changed_paths_lists_a_mode_change_and_a_deletion(self, repo: Path) -> None:
        base = git(repo, "rev-parse", "HEAD").strip()
        (repo / "shared/lib.py").chmod(0o755)
        git(repo, "add", "shared/lib.py")
        candidate = commit_files(repo, {"engines/lab-engine/engine.py": None})

        assert sorted(Git(repo).changed_paths(base, candidate)) == [
            "engines/lab-engine/engine.py",
            "shared/lib.py",
        ]

    @pytest.mark.parametrize(
        "setting",
        [
            pytest.param("config", id="diff.ignoreSubmodules"),
            pytest.param("gitmodules", id="gitmodules-ignore"),
        ],
    )
    def test_changed_paths_lists_a_submodule_whatever_the_settings(
        self, repo: Path, setting: str
    ) -> None:
        base = git(repo, "rev-parse", "HEAD").strip()
        git(repo, "update-index", "--add", "--cacheinfo", f"160000,{base},sprt-runner/sub")
        candidate = commit_files(repo, {"engines/lab-engine/engine.py": "v2\n"})
        if setting == "config":
            git(repo, "config", "diff.ignoreSubmodules", "all")
        else:
            (repo / ".gitmodules").write_text(
                '[submodule "sub"]\n\tpath = sprt-runner/sub\n\turl = ./sub\n\tignore = all\n'
            )

        assert sorted(Git(repo).changed_paths(base, candidate)) == [
            "engines/lab-engine/engine.py",
            "sprt-runner/sub",
        ]

    def test_changed_paths_of_an_empty_commit(self, repo: Path) -> None:
        base = git(repo, "rev-parse", "HEAD").strip()
        candidate = commit_files(repo, {})

        assert Git(repo).changed_paths(base, candidate) == []

    def test_changed_paths_gives_a_name_that_isnt_utf_8(self, repo: Path) -> None:
        # As a commit made on Linux can hold. Each byte that can't be read
        # becomes U+FFFD, and the rest of the path stays as it is.
        base = git(repo, "rev-parse", "HEAD").strip()
        latin_1 = os.fsdecode(b"shared/caf\xe9.md")
        candidate = commit_on(repo, base, {latin_1: "x\n"})

        assert Git(repo).changed_paths(base, candidate) == ["shared/caf�.md"]

    def test_tree_is_content_addressed(self, repo: Path) -> None:
        first = git(repo, "rev-parse", "HEAD").strip()
        second = commit_files(repo, {"shared/lib.py": "y\n"})
        third = commit_files(repo, {"engines/lab-engine/engine.py": "v2\n"})

        lab = Git(repo)

        assert lab.tree(first, "engines/lab-engine") == lab.tree(second, "engines/lab-engine")
        assert lab.tree(third, "engines/lab-engine") != lab.tree(first, "engines/lab-engine")
        assert (
            lab.tree(first, "engines/lab-engine")
            == git(repo, "rev-parse", f"{first}:engines/lab-engine").strip()
        )

    def test_tree_is_none_for_a_file_or_a_missing_path(self, repo: Path) -> None:
        lab = Git(repo)

        assert lab.tree("HEAD", "shared/lib.py") is None
        assert lab.tree("HEAD", "engines/nothing") is None

    def test_read_file(self, repo: Path) -> None:
        lab = Git(repo)

        assert lab.read_file("HEAD", "shared/lib.py") == "x\n"
        assert lab.read_file("HEAD", "lab/ledger.jsonl") is None

    def test_read_file_refuses_a_directory(self, repo: Path) -> None:
        # Not a failure to run git: what's there isn't a file.
        with pytest.raises(NotAFileError, match="isn't a file"):
            Git(repo).read_file("HEAD", "shared")

    def test_refs_under_lists_the_refs_below_a_prefix(self, repo: Path) -> None:
        lab = Git(repo)
        assert lab.refs_under("refs/lab/rejected/") == []
        for name in (
            "refs/lab/rejected/3",
            "refs/lab/rejected/1",
            "refs/lab/rejected-old/2",
            "refs/lab/other/1",
        ):
            git(repo, "update-ref", name, "HEAD")
        git(repo, "branch", "lab/main")

        assert lab.refs_under("refs/lab/rejected/") == [
            "refs/lab/rejected/1",
            "refs/lab/rejected/3",
        ]

    def test_top_level_names_each_entry_at_the_root_and_its_object(
        self, repo: Path, tmp_path: Path
    ) -> None:
        # Names spelt as git has them, beside the directories a Mac's file
        # system would check them out into, one that isn't UTF-8, as a commit
        # made on Linux can hold, with U+FFFD for the byte that can't be
        # read, and a submodule, whose object is the commit it records.
        base = git(repo, "rev-parse", "HEAD").strip()
        commit = commit_on(
            repo,
            base,
            {
                "Shared/__init__.py": "a\n",
                f"{LONG_S}hared/__init__.py": "b\n",
                "uv.toml": "c\n",
                os.fsdecode(b"caf\xe9.md"): "d\n",
            },
        )
        index = {"GIT_INDEX_FILE": str(tmp_path / "index")}
        git(repo, "read-tree", commit, env=index)
        git(repo, "update-index", "--add", "--cacheinfo", f"160000,{base},sub", env=index)
        tree = git(repo, "write-tree", env=index).strip()
        commit = git(repo, "commit-tree", tree, "-p", commit, "-m", "a submodule").strip()

        def object_of(name: str) -> str:
            return git(repo, "rev-parse", f"{commit}:{name}").strip()

        assert Git(repo).top_level(commit) == [
            ("Shared", object_of("Shared")),
            ("caf�.md", object_of(os.fsdecode(b"caf\xe9.md"))),
            ("engines", object_of("engines")),
            ("shared", object_of("shared")),
            ("sub", base),
            ("uv.toml", object_of("uv.toml")),
            (f"{LONG_S}hared", object_of(f"{LONG_S}hared")),
        ]

    def test_files_lists_every_file_in_a_commit(self, repo: Path) -> None:
        commit = commit_files(repo, {"docs/a b.md": "spaced\n", "shared/lib.py": None})

        assert Git(repo).files(commit) == ["docs/a b.md", "engines/lab-engine/engine.py"]

    def test_trees_in_history_has_every_version_of_a_directory(self, repo: Path) -> None:
        first = git(repo, "rev-parse", "HEAD").strip()
        second = commit_files(repo, {"engines/lab-engine/engine.py": "v2\n"})
        commit_files(repo, {"shared/lib.py": "y\n"})
        gone = commit_files(repo, {"engines/lab-engine/engine.py": None})

        lab = Git(repo)

        first_tree = lab.tree(first, "engines/lab-engine")
        second_tree = lab.tree(second, "engines/lab-engine")
        assert lab.trees_in_history(gone, "engines/lab-engine") == {first_tree, second_tree}
        assert lab.trees_in_history(first, "engines/lab-engine") == {first_tree}
        assert lab.trees_in_history(first, "engines/nothing") == set()

    def test_trees_in_history_ignores_the_users_log_settings(self, repo: Path) -> None:
        # log.showRoot=false hid a root commit's change from git log, and with
        # it lab/main's first version.
        git(repo, "config", "log.follow", "true")
        git(repo, "config", "log.showRoot", "false")
        head = git(repo, "rev-parse", "HEAD").strip()
        lab = Git(repo)
        root = lab.commit_subtree(head, "engines/lab-engine", "start\n")

        assert lab.trees_in_history(root, "engines/lab-engine") == {
            lab.tree(head, "engines/lab-engine")
        }

    def test_trees_in_history_follows_a_merged_branch(self, repo: Path) -> None:
        # The side branch changes the engine and changes it back, so the merge
        # matches main there, and git log would skip the side branch by default.
        first = git(repo, "rev-parse", "HEAD").strip()
        git(repo, "checkout", "-q", "-b", "side")
        detour = commit_files(repo, {"engines/lab-engine/engine.py": "v2\n"})
        commit_files(repo, {"engines/lab-engine/engine.py": "v1\n"})
        git(repo, "checkout", "-q", "main")
        commit_files(repo, {"shared/lib.py": "y\n"})
        git(repo, "merge", "-q", "--no-edit", "side")
        merge = git(repo, "rev-parse", "HEAD").strip()

        lab = Git(repo)

        assert lab.trees_in_history(merge, "engines/lab-engine") == {
            lab.tree(first, "engines/lab-engine"),
            lab.tree(detour, "engines/lab-engine"),
        }


class TestDirty:
    def test_a_clean_tree(self, repo: Path) -> None:
        assert Git(repo).dirty(["shared", "sprt-runner"]) == []

    @pytest.mark.parametrize(
        "setting",
        [
            pytest.param("config", id="diff.ignoreSubmodules"),
            pytest.param("gitmodules", id="gitmodules-ignore"),
        ],
    )
    def test_a_changed_submodule_counts_whatever_the_settings(
        self, repo: Path, setting: str
    ) -> None:
        # Its checkout has moved on from the commit the repository records.
        sub = init_repo(repo / "sprt-runner" / "sub")
        recorded = commit_files(sub, {"f": "1\n"}, "one")
        commit_files(sub, {"f": "2\n"}, "two")
        git(repo, "update-index", "--add", "--cacheinfo", f"160000,{recorded},sprt-runner/sub")
        commit_files(repo, {}, "add a submodule")
        if setting == "config":
            git(repo, "config", "diff.ignoreSubmodules", "all")
        else:
            (repo / ".gitmodules").write_text(
                '[submodule "sub"]\n\tpath = sprt-runner/sub\n\turl = ./sub\n\tignore = all\n'
            )

        assert Git(repo).dirty(["sprt-runner"]) == ["sprt-runner/sub"]

    def test_lists_changes_under_the_paths_only(self, repo: Path) -> None:
        (repo / "shared/lib.py").write_text("edited\n")
        (repo / "shared/new.py").write_text("new\n")
        (repo / "engines/lab-engine/engine.py").write_text("edited\n")
        (repo / ".gitignore").write_text("*.log\n")
        (repo / "shared/run.log").write_text("ignored\n")

        assert sorted(Git(repo).dirty(["shared", "sprt-runner"])) == [
            "shared/lib.py",
            "shared/new.py",
        ]

    def test_a_staged_rename_counts(self, repo: Path) -> None:
        git(repo, "mv", "shared/lib.py", "shared/renamed.py")

        assert sorted(Git(repo).dirty(["shared"])) == ["shared/lib.py", "shared/renamed.py"]

    def test_unwatched_lists_the_files_flagged_to_hide_their_changes(self, repo: Path) -> None:
        git(repo, "update-index", "--skip-worktree", "shared/lib.py")
        git(repo, "update-index", "--assume-unchanged", "engines/lab-engine/engine.py")
        (repo / "shared/lib.py").write_text("edited\n")
        lab = Git(repo)

        assert lab.dirty(["shared"]) == []
        assert lab.unwatched(["shared", "sprt-runner"]) == ["shared/lib.py"]
        assert lab.unwatched(["engines", "uv.toml"]) == ["engines/lab-engine/engine.py"]
        git(repo, "update-index", "--no-skip-worktree", "shared/lib.py")
        assert lab.unwatched(["shared"]) == []

    def test_the_harness_refusal_says_how_to_clear_both_flags(self, repo: Path) -> None:
        # Run as the refusal gives them, its commands clear both flags.
        git(repo, "update-index", "--skip-worktree", "shared/lib.py")
        git(repo, "update-index", "--assume-unchanged", "shared/lib.py")
        with pytest.raises(Refused) as refused:
            harness_state(Git(repo), repo, "book.epd")
        commands = re.findall(r"`(git [^`]*)`", refused.value.message)

        assert commands
        for command in commands:
            git(repo, *shlex.split(command.replace("<file>", "shared/lib.py"))[1:])

        assert Git(repo).unwatched(["shared"]) == []

    def test_paths_are_names_not_patterns(self, repo: Path) -> None:
        (repo / "shared/lib.py").write_text("edited\n")
        git(repo, "update-index", "--assume-unchanged", "engines/lab-engine/engine.py")
        lab = Git(repo)

        assert lab.dirty(["s*"]) == []
        assert lab.dirty(["shared"]) == ["shared/lib.py"]
        assert lab.unwatched(["e*"]) == []
        assert lab.unwatched(["engines"]) == ["engines/lab-engine/engine.py"]

    def test_no_paths_ask_about_nothing(self, repo: Path) -> None:
        # Not the whole tree, as git status with no paths would.
        (repo / "shared/lib.py").write_text("edited\n")
        git(repo, "update-index", "--assume-unchanged", "engines/lab-engine/engine.py")

        assert Git(repo).dirty([]) == []
        assert Git(repo).unwatched([]) == []

    def test_untracked_files_count_whatever_the_settings(self, repo: Path) -> None:
        git(repo, "config", "status.showUntrackedFiles", "no")
        (repo / "shared/new.py").write_text("new\n")

        assert Git(repo).dirty(["shared"]) == ["shared/new.py"]

    def test_a_rename_in_the_working_tree_lists_both_paths(self, repo: Path) -> None:
        # A file moved, and its new path added with --intent-to-add.
        (repo / "shared/lib.py").rename(repo / "shared/moved.py")
        git(repo, "add", "--intent-to-add", "--", "shared/moved.py")

        assert sorted(Git(repo).dirty(["shared"])) == ["shared/lib.py", "shared/moved.py"]

    def test_index_top_level_names_the_root_of_each_path_git_tracks(self, repo: Path) -> None:
        # Added to the index only, and one name that isn't UTF-8, as a commit
        # made on Linux can hold, with U+FFFD for the byte that can't be read.
        blob = git(repo, "hash-object", "-w", "--stdin", stdin="x\n").strip()
        for name in ("Shared/new.py", os.fsdecode(b"caf\xe9.md")):
            git(repo, "update-index", "--add", "--cacheinfo", f"100644,{blob},{name}")

        assert Git(repo).index_top_level() == ["Shared", "caf\ufffd.md", "engines", "shared"]


class TestIgnored:
    """Untracked files git ignores, as the disk has them, which git status leaves out."""

    @staticmethod
    def _ignore(repo: Path, *patterns: str) -> None:
        (repo / ".gitignore").write_text("".join(f"{pattern}\n" for pattern in patterns))

    @staticmethod
    def _write(repo: Path, *paths: str) -> None:
        for path in paths:
            (repo / path).parent.mkdir(parents=True, exist_ok=True)
            (repo / path).write_text("x\n")

    def test_lists_the_ones_under_the_paths_only(self, repo: Path) -> None:
        self._ignore(repo, "*.so")
        self._write(
            repo,
            "shared/lib.cpython-313-darwin.so",
            "engines/lab-engine/engine.so",
            # Untracked but not ignored: git status shows it.
            "shared/new.py",
        )
        lab = Git(repo)

        assert lab.ignored(["shared", "sprt-runner"]) == ["shared/lib.cpython-313-darwin.so"]
        assert lab.dirty(["shared"]) == ["shared/new.py"]

    def test_every_ignore_rule_git_follows_counts(self, repo: Path, tmp_path: Path) -> None:
        # .gitignore, the repository's own exclude file and the user's global one.
        self._ignore(repo, "*.so")
        exclude = repo / ".git" / "info" / "exclude"
        exclude.parent.mkdir(exist_ok=True)
        exclude.write_text("*.pyc\n")
        everywhere = tmp_path / "excludes"
        everywhere.write_text("*.pyd\n")
        git(repo, "config", "core.excludesFile", str(everywhere))
        self._write(repo, "shared/a.so", "shared/b.pyc", "shared/c.pyd")

        assert sorted(Git(repo).ignored(["shared"])) == [
            "shared/a.so",
            "shared/b.pyc",
            "shared/c.pyd",
        ]

    def test_names_each_file_in_an_ignored_directory(self, repo: Path) -> None:
        # Not the directory alone, whose name doesn't say what's in it.
        self._ignore(repo, "__pycache__/", "build/")
        self._write(repo, "shared/__pycache__/lib.cpython-313.pyc", "shared/build/lib.so")

        assert sorted(Git(repo).ignored(["shared"])) == [
            "shared/__pycache__/lib.cpython-313.pyc",
            "shared/build/lib.so",
        ]

    def test_names_whole_a_folder_git_does_not_look_inside(
        self, repo: Path, tmp_path: Path
    ) -> None:
        # Another repository's, a worktree's, and a link to a folder.
        self._ignore(repo, "nested/", "worktree/", "link")
        init_repo(repo / "shared" / "nested")
        self._write(repo, "shared/nested/__init__.py")
        git(repo, "worktree", "add", "-q", "--detach", str(repo / "shared" / "worktree"))
        (tmp_path / "elsewhere").mkdir()
        (repo / "shared" / "link").symlink_to(tmp_path / "elsewhere")

        lab = Git(repo)

        assert sorted(lab.ignored(["shared"])) == [
            "shared/link",
            "shared/nested/",
            "shared/worktree/",
        ]
        assert lab.dirty(["shared"]) == []

    def test_a_tracked_file_is_not_one_though_a_rule_matches_it(self, repo: Path) -> None:
        self._write(repo, "shared/vendored.so")
        git(repo, "add", "shared/vendored.so")
        git(repo, "commit", "-q", "-m", "vendor it")
        self._ignore(repo, "*.so")

        assert Git(repo).ignored(["shared"]) == []

    def test_paths_are_names_not_patterns(self, repo: Path) -> None:
        self._ignore(repo, "*.so")
        self._write(repo, "shared/lib.so")

        assert Git(repo).ignored(["s*"]) == []
        assert Git(repo).ignored(["shared"]) == ["shared/lib.so"]

    def test_no_paths_ask_about_nothing(self, repo: Path) -> None:
        # Not the whole tree, as git ls-files with no paths would.
        self._ignore(repo, "*.so")
        self._write(repo, "shared/lib.so")

        assert Git(repo).ignored([]) == []


def test_a_repository_hidden_in_a_harness_package_is_refused(repo: Path) -> None:
    # Committed, shared/src/shared/uci_client.py: Python would import the
    # hidden folder's package in its place, and git status shows nothing.
    commit_files(repo, {"shared/src/shared/uci_client.py": "x\n"}, "a module")
    (repo / ".git" / "info").mkdir(exist_ok=True)
    (repo / ".git" / "info" / "exclude").write_text("uci_client/\n")
    hidden = init_repo(repo / "shared" / "src" / "shared" / "uci_client")
    (hidden / "__init__.py").write_text("x\n")
    (repo / "book.epd").write_text("x\n")
    commit_files(repo, {"book.epd": "x\n"}, "a book")
    assert Git(repo).dirty(["shared"]) == []

    with pytest.raises(Refused) as refused:
        harness_state(Git(repo), repo, "book.epd")

    assert refused.value.check == "harness"
    assert "shared/src/shared/uci_client/" in refused.value.message


class TestHarnessSpeltAnotherWay:
    """The harness's checks on a file committed under a harness path spelt another way.

    Each is committed with git's plumbing, as any machine can commit it, then
    checked out. A Mac's file system puts it in the harness directory, and
    one where letter case matters keeps it apart, but git names it as it was
    committed either way.
    """

    @pytest.mark.parametrize(
        ("name", "shown"),
        [
            ("Shared/__init__.py", "Shared/__init__.py"),
            (f"{LONG_S}hared/__init__.py", f"{LONG_S}hared/__init__.py"),
            (f"sha{ZWNJ}red/__init__.py", "\"$(printf 'sha\\342\\200\\214red/__init__.py')\""),
        ],
    )
    def test_an_uncommitted_change(self, repo: Path, name: str, shown: str) -> None:
        base = git(repo, "rev-parse", "HEAD").strip()
        git(repo, "reset", "-q", "--hard", commit_on(repo, base, {name: "print('ran')\n"}))
        (repo / name).write_text("print('edited')\n")

        with pytest.raises(Refused) as refused:
            harness_state(Git(repo), repo, "book.epd")

        assert refused.value.check == "harness"
        assert shown in refused.value.message

    def test_the_advice_clears_a_flag_on_a_name_with_an_invisible_character(
        self, repo: Path
    ) -> None:
        # Run in a shell as the refusal gives them, with the name as it's
        # listed, its commands clear both flags.
        name = f"sha{ZWNJ}red/__init__.py"
        base = git(repo, "rev-parse", "HEAD").strip()
        git(repo, "reset", "-q", "--hard", commit_on(repo, base, {name: "x\n"}))
        git(repo, "update-index", "--skip-worktree", "--", name)
        git(repo, "update-index", "--assume-unchanged", "--", name)
        with pytest.raises(Refused) as refused:
            harness_state(Git(repo), repo, "book.epd")
        message = refused.value.message
        listed = message.split("the code that ran: ", 1)[1].split(". Clear the flags", 1)[0]
        commands = re.findall(r"`(git [^`]*)`", message)

        assert ZWNJ not in message
        assert commands
        for command in commands:
            subprocess.run(["sh", "-c", command.replace("<file>", listed)], cwd=repo, check=True)

        assert Git(repo).unwatched([f"sha{ZWNJ}red"]) == []

    @pytest.mark.parametrize("shell", ["/bin/sh", "/bin/bash", "/bin/zsh"])
    def test_a_name_listed_as_printf_gives_a_shell_the_name(self, shell: str) -> None:
        # The characters printf would read otherwise, a quote, %, and a
        # backslash, come back too.
        if not Path(shell).exists():
            pytest.skip(f"no {shell} here")
        name = f"sha{ZWNJ}red/a'b%c\\d"

        printed = subprocess.run(
            [shell, "-c", f"printf %s {list_paths([name])}"], capture_output=True, check=True
        )

        assert printed.stdout == name.encode()

    def test_a_file_whose_changes_git_status_hides(self, repo: Path) -> None:
        base = git(repo, "rev-parse", "HEAD").strip()
        git(repo, "reset", "-q", "--hard", commit_on(repo, base, {"Shared/__init__.py": "x\n"}))
        git(repo, "update-index", "--skip-worktree", "Shared/__init__.py")

        with pytest.raises(Refused) as refused:
            harness_state(Git(repo), repo, "book.epd")

        assert "--skip-worktree" in refused.value.message
        assert "Shared/__init__.py" in refused.value.message

    def test_a_commit_that_adds_one(self, repo: Path, tmp_path: Path) -> None:
        # As between two runs of one command.
        book = tmp_path / "book.epd"
        book.write_text("book\n")
        lab = Git(repo)
        before = harness_state(lab, repo, str(book))
        base = git(repo, "rev-parse", "HEAD").strip()
        git(repo, "reset", "-q", "--hard", commit_on(repo, base, {"Shared/__init__.py": "x\n"}))

        assert not harness_state(lab, repo, str(book)).same_code(before)

    def test_one_deleted_from_the_index_and_the_disk(self, repo: Path) -> None:
        # Only HEAD still has it, so the commit the lab records isn't the code
        # that would run.
        base = git(repo, "rev-parse", "HEAD").strip()
        git(repo, "reset", "-q", "--hard", commit_on(repo, base, {"Shared/__init__.py": "x\n"}))
        git(repo, "rm", "-q", "--", "Shared/__init__.py")

        with pytest.raises(Refused) as refused:
            harness_state(Git(repo), repo, "book.epd")

        assert "Shared/__init__.py" in refused.value.message

    def test_one_only_in_the_index(self, repo: Path) -> None:
        blob = git(repo, "hash-object", "-w", "--stdin", stdin="x\n").strip()
        git(repo, "update-index", "--add", "--cacheinfo", f"100644,{blob},Shared/new.py")

        with pytest.raises(Refused) as refused:
            harness_state(Git(repo), repo, "book.epd")

        assert "Shared/new.py" in refused.value.message

    def test_one_only_on_the_disk(self, repo: Path) -> None:
        # Nothing here is called uv.toml, so a Mac opens this one as uv.toml.
        (repo / "UV.toml").write_text('python-preference = "only-managed"\n')

        with pytest.raises(Refused) as refused:
            harness_state(Git(repo), repo, "book.epd")

        assert "UV.toml" in refused.value.message

    def test_a_harness_file_moved_out_beside_a_copy_added_with_intent_to_add(
        self, repo: Path
    ) -> None:
        # Asked about the whole tree, git would report the pair as a rename in
        # the working tree, from shared/lib.py to the copy.
        (repo / "shared/lib.py").rename(repo / "lib.py.bak")
        git(repo, "add", "--intent-to-add", "--", "lib.py.bak")

        with pytest.raises(Refused) as refused:
            harness_state(Git(repo), repo, "book.epd")

        assert "shared/lib.py" in refused.value.message

    def test_a_broken_submodule_outside_the_harness(self, repo: Path, tmp_path: Path) -> None:
        # Its git directory is gone, which fails git status over the whole tree.
        book = tmp_path / "book.epd"
        book.write_text("book\n")
        head = git(repo, "rev-parse", "HEAD").strip()
        git(repo, "update-index", "--add", "--cacheinfo", f"160000,{head},engines/external/sub")
        commit_files(repo, {}, "add a submodule")
        sub = repo / "engines/external/sub"
        sub.mkdir(parents=True)
        (sub / ".git").write_text("gitdir: ../../../.git/modules/missing\n")

        assert (
            harness_state(Git(repo), repo, str(book)).commit
            == git(repo, "rev-parse", "HEAD").strip()
        )

    def test_a_name_that_isnt_utf_8_outside_the_harness(self, repo: Path, tmp_path: Path) -> None:
        # As a commit made on Linux can hold.
        book = tmp_path / "book.epd"
        book.write_text("book\n")
        blob = git(repo, "hash-object", "-w", "--stdin", stdin="x\n").strip()
        name = os.fsdecode(b"frontend/caf\xe9.tsx")
        git(repo, "update-index", "--add", "--cacheinfo", f"100644,{blob},{name}")
        commit_files(repo, {}, "add it")
        git(repo, "rm", "-q", "--cached", "--", name)

        assert (
            harness_state(Git(repo), repo, str(book)).commit
            == git(repo, "rev-parse", "HEAD").strip()
        )


class TestLeavesTheIndexAlone:
    def test_status_does_not_rewrite_the_index(self, repo: Path) -> None:
        index = repo / ".git" / "index"
        before = index.read_bytes()
        # A file touched but not changed: git status would refresh its stat
        # data in the index, and write the index, if it took the lock.
        lib = repo / "shared" / "lib.py"
        stat = lib.stat()
        os.utime(lib, (stat.st_atime + 100, stat.st_mtime + 100))

        assert Git(repo).dirty(["shared"]) == []

        assert index.read_bytes() == before


class TestWorktrees:
    def test_checked_out_branches(self, repo: Path, tmp_path: Path) -> None:
        git(repo, "branch", "lab/main")
        git(repo, "worktree", "add", "-q", str(tmp_path / "wt"), "lab/main")
        git(repo, "worktree", "add", "-q", "--detach", str(tmp_path / "detached"), "HEAD")

        assert Git(repo).checked_out_branches() == {"refs/heads/main", "refs/heads/lab/main"}

    def test_checked_out_branches_whatever_a_worktree_path_holds(
        self, repo: Path, tmp_path: Path
    ) -> None:
        # git ends each line of its porcelain output with a NUL, but a path can
        # hold characters Python's splitlines counts as line ends, and what
        # follows one would pass for a line of its own.
        git(repo, "branch", "side")
        odd = tmp_path / "odd\rbranch refs" / "heads" / "lab" / "main"
        git(repo, "worktree", "add", "-q", str(odd), "side")

        assert Git(repo).checked_out_branches() == {"refs/heads/main", "refs/heads/side"}

    def test_a_git_older_than_the_option_for_nul_ends(
        self, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # `git worktree list -z` came in git 2.36: an older git, such as Ubuntu
        # 22.04's, refuses the option as a usage error, and lists by line.
        real = shutil.which("git")
        assert real is not None
        git(repo, "branch", "lab/main")
        git(repo, "worktree", "add", "-q", str(tmp_path / "wt"), "lab/main")
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        stand_in = bin_dir / "git"
        stand_in.write_text(
            f"#!{sys.executable}\n"
            "import os, sys\n"
            "args = sys.argv[1:]\n"
            "if 'worktree' in args and '-z' in args:\n"
            '    sys.stderr.write("error: unknown switch `z\'\\n")\n'
            "    sys.exit(129)\n"
            f"os.execv({real!r}, [{real!r}, *args])\n"
        )
        stand_in.chmod(0o755)
        monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")

        assert Git(repo).checked_out_branches() == {"refs/heads/main", "refs/heads/lab/main"}

    def test_add_and_remove_a_detached_worktree(self, repo: Path, tmp_path: Path) -> None:
        base = git(repo, "rev-parse", "HEAD").strip()
        commit_files(repo, {"engines/lab-engine/engine.py": "v2\n"})
        path = tmp_path / "check" / "tree"
        lab = Git(repo)

        lab.add_worktree(path, base)

        assert (path / "engines/lab-engine/engine.py").read_text() == "v1\n"
        assert git(path, "rev-parse", "HEAD").strip() == base
        assert git(path, "rev-parse", "--abbrev-ref", "HEAD").strip() == "HEAD"  # detached

        lab.remove_worktree(path)

        assert not path.exists()
        assert str(path) not in git(repo, "worktree", "list", "--porcelain")


class TestWriting:
    def test_commit_file_adds_a_commit_without_touching_the_checkout(self, repo: Path) -> None:
        base = git(repo, "rev-parse", "HEAD").strip()
        (repo / "staged.txt").write_text("staged\n")
        git(repo, "add", "staged.txt")
        status_before = git(repo, "status", "--porcelain")

        commit = Git(repo).commit_file(base, "lab/ledger.jsonl", '{"id": 1}\n', "lab: record 1")

        assert git(repo, "rev-parse", f"{commit}^").strip() == base
        assert git(repo, "show", f"{commit}:lab/ledger.jsonl") == '{"id": 1}\n'
        assert git(repo, "show", f"{commit}:shared/lib.py") == "x\n"
        assert git(repo, "log", "-1", "--format=%B", commit).strip() == "lab: record 1"
        assert git(repo, "diff", "--name-only", base, commit).split() == ["lab/ledger.jsonl"]
        assert git(repo, "rev-parse", "HEAD").strip() == base
        assert git(repo, "status", "--porcelain") == status_before
        assert not (repo / "lab").exists()

    def test_commit_file_never_signs(self, repo: Path) -> None:
        # Signing could wait on a passphrase prompt after hours of games.
        git(repo, "config", "commit.gpgsign", "true")
        git(repo, "config", "gpg.program", "false")

        commit = Git(repo).commit_file("HEAD", "lab/ledger.jsonl", "x\n", "record")

        assert git(repo, "cat-file", "-p", commit).count("gpgsig") == 0

    def test_commit_subtree_starts_a_history_with_only_that_directory(self, repo: Path) -> None:
        head = git(repo, "rev-parse", "HEAD").strip()
        status = git(repo, "status", "--porcelain")
        refs = git(repo, "for-each-ref")

        commit = Git(repo).commit_subtree(head, "engines/lab-engine", "start\n")

        assert git(repo, "rev-list", "--parents", "-n", "1", commit).split() == [commit]
        assert git(repo, "ls-tree", "-r", "--name-only", commit).splitlines() == [
            "engines/lab-engine/engine.py"
        ]
        assert (
            git(repo, "rev-parse", f"{commit}:engines/lab-engine").strip()
            == git(repo, "rev-parse", f"{head}:engines/lab-engine").strip()
        )
        assert git(repo, "log", "-1", "--format=%B", commit).strip() == "start"
        assert git(repo, "rev-parse", "HEAD").strip() == head
        assert git(repo, "status", "--porcelain") == status
        assert git(repo, "for-each-ref") == refs

    def test_commit_subtree_never_signs(self, repo: Path) -> None:
        git(repo, "config", "commit.gpgsign", "true")
        git(repo, "config", "gpg.program", "false")

        commit = Git(repo).commit_subtree("HEAD", "engines/lab-engine", "start\n")

        assert git(repo, "cat-file", "-p", commit).count("gpgsig") == 0

    def test_a_temporary_directory_that_cannot_be_made(
        self, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # A full disk, or a TMPDIR that's gone, as the lab writes its record.
        monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "gone"))
        lab = Git(repo)

        with pytest.raises(GitError, match="temporary directory"):
            lab.commit_file("HEAD", "lab/ledger.jsonl", "x\n", "record")
        with pytest.raises(GitError, match="temporary directory"):
            lab.commit_subtree("HEAD", "engines/lab-engine", "start\n")

    def test_commit_subtree_of_a_missing_directory_fails(self, repo: Path) -> None:
        with pytest.raises(GitError, match="read-tree"):
            Git(repo).commit_subtree("HEAD", "engines/nothing", "start\n")

    def test_commit_file_replaces_an_existing_file(self, repo: Path) -> None:
        lab = Git(repo)
        first = lab.commit_file("HEAD", "lab/ledger.jsonl", "a\n", "one")
        second = lab.commit_file(first, "lab/ledger.jsonl", "a\nb\n", "two")

        assert git(repo, "show", f"{second}:lab/ledger.jsonl") == "a\nb\n"
        assert git(repo, "rev-parse", f"{second}^").strip() == first

    def test_update_refs_creates_and_moves_refs_together(self, repo: Path) -> None:
        base = git(repo, "rev-parse", "HEAD").strip()
        git(repo, "branch", "lab/main")
        newer = Git(repo).commit_file(base, "lab/ledger.jsonl", "x\n", "record")

        Git(repo).update_refs(
            [
                RefUpdate("refs/heads/lab/main", newer, base),
                RefUpdate("refs/lab/rejected/1", base, None),
            ],
            "lab: attempt 1",
        )

        assert git(repo, "rev-parse", "refs/heads/lab/main").strip() == newer
        assert git(repo, "rev-parse", "refs/lab/rejected/1").strip() == base

    def test_update_refs_changes_nothing_if_one_update_fails(self, repo: Path) -> None:
        base = git(repo, "rev-parse", "HEAD").strip()
        git(repo, "branch", "lab/main")
        newer = Git(repo).commit_file(base, "lab/ledger.jsonl", "x\n", "record")
        git(repo, "update-ref", "refs/lab/rejected/1", base)

        with pytest.raises(GitError):
            Git(repo).update_refs(
                [
                    RefUpdate("refs/heads/lab/main", newer, base),
                    RefUpdate("refs/lab/rejected/1", newer, None),
                ],
                "lab: attempt 1",
            )

        assert git(repo, "rev-parse", "refs/heads/lab/main").strip() == base
        assert git(repo, "rev-parse", "refs/lab/rejected/1").strip() == base

    def test_update_refs_refuses_a_stale_old_value(self, repo: Path) -> None:
        base = git(repo, "rev-parse", "HEAD").strip()
        moved = commit_files(repo, {"a.txt": "a\n"})
        git(repo, "branch", "lab/main", moved)

        with pytest.raises(GitError):
            Git(repo).update_refs([RefUpdate("refs/heads/lab/main", base, base)], "lab")

        assert git(repo, "rev-parse", "refs/heads/lab/main").strip() == moved


class TestEnvironment:
    def test_ignores_a_repository_named_by_the_environment(
        self, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        other = init_repo(tmp_path / "other")
        commit_files(other, {"other.txt": "o\n"})
        monkeypatch.setenv("GIT_DIR", str(other / ".git"))
        monkeypatch.setenv("GIT_WORK_TREE", str(other))
        monkeypatch.setenv("GIT_INDEX_FILE", str(other / ".git" / "index"))

        lab = Git(repo)

        assert lab.read_file("HEAD", "shared/lib.py") == "x\n"
        assert lab.toplevel() == repo.resolve()

    @pytest.mark.parametrize(
        "variable",
        [
            "GIT_LITERAL_PATHSPECS",
            "GIT_GLOB_PATHSPECS",
            "GIT_NOGLOB_PATHSPECS",
            "GIT_ICASE_PATHSPECS",
        ],
    )
    def test_ignores_the_users_pathspec_settings(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch, variable: str
    ) -> None:
        # Each changes how git reads the paths it's given: with
        # GIT_LITERAL_PATHSPECS, :(literal)shared is a name, which matches
        # nothing, and ls-tree refuses the glob and icase ones outright.
        engine = git(repo, "rev-parse", "HEAD:engines/lab-engine").strip()
        (repo / "shared/lib.py").write_text("edited\n")
        monkeypatch.setenv(variable, "1")
        lab = Git(repo)

        assert lab.dirty(["shared"]) == ["shared/lib.py"]
        assert lab.tree("HEAD", "engines/lab-engine") == engine

    def test_a_failure_names_the_command(self, repo: Path) -> None:
        with pytest.raises(GitError, match="git cat-file"):
            Git(repo).run("cat-file", "-p", "no-such-object")

    def test_git_runs_in_a_session_of_its_own_with_no_input(
        self, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Out of the lab's session, git can't be killed half-way through writing
        # the ledger by a Ctrl-C or a hangup sent to the lab's process group.
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        stand_in = bin_dir / "git"
        stand_in.write_text(
            f"#!{sys.executable}\n"
            "import os\n"
            "print(os.getsid(0), os.path.samestat(os.fstat(0), os.stat(os.devnull)))\n"
        )
        stand_in.chmod(0o755)
        monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
        # This process's stdin is a pipe for the call, as a terminal would be
        # something other than /dev/null.
        read_end, write_end = os.pipe()
        saved = os.dup(0)
        os.dup2(read_end, 0)
        try:
            session, no_input = Git(repo).run("status").split()
        finally:
            os.dup2(saved, 0)
            for fd in (saved, read_end, write_end):
                os.close(fd)

        assert int(session) != os.getsid(0)
        assert no_input == "True"

    def test_messages_git_prints_in_another_encoding(
        self, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Translated for a locale, git's messages on stderr needn't be UTF-8: a
        # warning doesn't fail the command, and an error keeps what can be read.
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        stand_in = bin_dir / "git"
        stand_in.write_text(
            f"#!{sys.executable}\n"
            "import sys\n"
            "sys.stderr.buffer.write(b'warnung: \\xfcber\\n')\n"
            "print('out')\n"
            "sys.exit(int(sys.argv[-1]))\n"
        )
        stand_in.chmod(0o755)
        monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
        lab = Git(repo)

        assert lab.run("status", "0") == "out\n"
        with pytest.raises(GitError, match="warnung"):
            lab.run("status", "1")

    def test_is_symbolic_names_gits_error(
        self, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # An exit other than 0 or 1 is an error, quoted in whatever language git uses.
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        stand_in = bin_dir / "git"
        stand_in.write_text(
            f"#!{sys.executable}\n"
            "import sys\n"
            "sys.stderr.write('fatal: the stand-in failed\\n')\n"
            "sys.exit(128)\n"
        )
        stand_in.chmod(0o755)
        monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")

        with pytest.raises(GitError, match="the stand-in failed"):
            Git(repo).is_symbolic("refs/lab/pending")

    def test_text_git_cannot_take_is_a_git_error(self, repo: Path) -> None:
        # A lone surrogate, as Python decodes bytes in argv that aren't UTF-8.
        with pytest.raises(GitError, match="git hash-object"):
            Git(repo).run("hash-object", "--stdin", stdin="caf\udce9")


class TestRefTransactions:
    def test_update_refs_deletes_a_ref_at_its_old_value(self, repo: Path) -> None:
        head = git(repo, "rev-parse", "HEAD").strip()
        git(repo, "update-ref", "refs/lab/pending", head)

        Git(repo).update_refs([RefUpdate("refs/lab/pending", None, head)], "lab")

        assert "refs/lab/pending" not in git(repo, "for-each-ref", "--format=%(refname)")

    def test_update_refs_keeps_a_ref_whose_old_value_is_stale(self, repo: Path) -> None:
        head = git(repo, "rev-parse", "HEAD").strip()
        moved = commit_files(repo, {"a.txt": "a\n"})
        git(repo, "update-ref", "refs/lab/pending", moved)

        with pytest.raises(GitError):
            Git(repo).update_refs([RefUpdate("refs/lab/pending", None, head)], "lab")

        assert git(repo, "rev-parse", "refs/lab/pending").strip() == moved

    def test_check_updates_writes_nothing(self, repo: Path) -> None:
        head = git(repo, "rev-parse", "HEAD").strip()

        Git(repo).check_updates(
            [
                RefUpdate("refs/lab/pending", head, None),
                RefUpdate("refs/lab/rejected/1", head, None),
            ]
        )

        assert git(repo, "for-each-ref", "--format=%(refname)", "refs/lab") == ""

    @pytest.mark.parametrize(
        ("existing", "created"),
        [
            ("refs/lab/rejected", "refs/lab/rejected/1"),
            ("refs/lab/pending/1", "refs/lab/pending"),
            ("refs/lab/rejected/1", "refs/lab/rejected/1"),
        ],
    )
    def test_check_updates_fails_for_a_ref_in_the_way(
        self, repo: Path, existing: str, created: str
    ) -> None:
        head = git(repo, "rev-parse", "HEAD").strip()
        git(repo, "update-ref", existing, head)

        with pytest.raises(GitError, match=existing):
            Git(repo).check_updates([RefUpdate(created, head, None)])

        assert git(repo, "for-each-ref", "--format=%(refname)", "refs/lab").split() == [existing]

    def test_a_ref_given_its_own_value_is_verified_and_left_alone(self, repo: Path) -> None:
        head = git(repo, "rev-parse", "HEAD").strip()
        moved = commit_files(repo, {"a.txt": "a\n"})
        git(repo, "update-ref", "refs/heads/lab/main", head)
        lab = Git(repo)

        lab.update_refs([RefUpdate("refs/heads/lab/main", head, head)], "lab")

        with pytest.raises(GitError):
            lab.update_refs([RefUpdate("refs/heads/lab/main", moved, moved)], "lab")
        assert git(repo, "rev-parse", "refs/heads/lab/main").strip() == head
        assert "lab" not in git(repo, "reflog", "--format=%gs", "refs/heads/lab/main")

    def test_a_symbolic_ref_is_deleted_itself_never_what_it_points_at(self, repo: Path) -> None:
        head = git(repo, "rev-parse", "HEAD").strip()
        git(repo, "update-ref", "refs/heads/lab/main", head)
        git(repo, "symbolic-ref", "refs/lab/pending", "refs/heads/lab/main")
        lab = Git(repo)
        assert lab.is_symbolic("refs/lab/pending")
        assert not lab.is_symbolic("refs/heads/lab/main")

        lab.update_refs([RefUpdate("refs/lab/pending", None, head)], "lab")

        assert git(repo, "rev-parse", "refs/heads/lab/main").strip() == head
        assert not lab.is_symbolic("refs/lab/pending")

    def test_update_refs_waits_out_a_lock_another_git_holds_briefly(self, repo: Path) -> None:
        head = git(repo, "rev-parse", "HEAD").strip()
        moved = commit_files(repo, {"a.txt": "a\n"})
        git(repo, "update-ref", "refs/heads/lab/main", head)
        lock = repo / ".git" / "refs" / "heads" / "lab" / "main.lock"
        lock.write_text("")
        releaser = threading.Timer(0.5, lock.unlink)
        releaser.start()
        try:
            Git(repo).update_refs([RefUpdate("refs/heads/lab/main", moved, head)], "lab")
        finally:
            releaser.join()

        assert git(repo, "rev-parse", "refs/heads/lab/main").strip() == moved

    def test_update_refs_waits_out_a_packed_refs_lock_through_a_delete(self, repo: Path) -> None:
        # Every delete takes packed-refs.lock, which `git pack-refs` holds while
        # it packs: git's own wait for it is a second.
        head = git(repo, "rev-parse", "HEAD").strip()
        git(repo, "update-ref", "refs/lab/pending", head)
        lock = repo / ".git" / "packed-refs.lock"
        lock.write_text("")
        releaser = threading.Timer(2.5, lock.unlink)
        releaser.start()
        try:
            Git(repo).update_refs([RefUpdate("refs/lab/pending", None, head)], "lab")
        finally:
            releaser.join()

        assert "refs/lab/pending" not in git(repo, "for-each-ref", "--format=%(refname)")

    def test_an_index_directory_that_cannot_be_removed_only_warns(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        # The commit is made by then, so a cleanup failure mustn't undo the record.
        if os.geteuid() == 0:
            pytest.skip("root removes a directory whatever its permissions")
        real_mkdtemp = tempfile.mkdtemp
        stuck: list[Path] = []

        def mkdtemp(prefix: str | None = None) -> str:
            made = Path(real_mkdtemp(prefix=prefix))
            held = made / "held"
            held.mkdir()
            (held / "file").write_text("x\n")
            held.chmod(0o500)
            stuck.append(held)
            return str(made)

        monkeypatch.setattr(lab_git.tempfile, "mkdtemp", mkdtemp)
        base = git(repo, "rev-parse", "HEAD").strip()
        try:
            with caplog.at_level(logging.WARNING, logger="lab.git"):
                commit = Git(repo).commit_file(base, "lab/ledger.jsonl", "{}\n", "record")
        finally:
            for held in stuck:
                held.chmod(0o700)

        assert stuck
        assert git(repo, "cat-file", "-t", commit).strip() == "commit"
        assert "couldn't remove" in caplog.text

    def test_entries_name_a_directorys_children_with_their_modes(self, repo: Path) -> None:
        (repo / "engines" / "lab-engine" / "src").mkdir(parents=True)
        (repo / "engines" / "lab-engine" / "src" / "a.py").write_text("a\n")
        (repo / "engines" / "lab-engine" / "pyproject.toml").symlink_to("../elsewhere.toml")
        git(repo, "add", "-A")
        commit = commit_files(repo, {}, "entries")

        assert Git(repo).entries(commit, "engines/lab-engine") == [
            ("engine.py", "100644"),
            ("pyproject.toml", "120000"),
            ("src", "040000"),
        ]

    def test_a_held_packed_refs_lock_is_found_by_a_dry_run_of_the_deletes(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # A delete takes packed-refs.lock, which a git killed while holding it
        # leaves behind. A create doesn't, so only a dry run of the deletes finds it.
        head = git(repo, "rev-parse", "HEAD").strip()
        git(repo, "update-ref", "refs/heads/lab/main", head)
        git(repo, "update-ref", "refs/lab/recorded", head)
        brief = ("-c", "core.filesRefLockTimeout=100", "-c", "core.packedRefsTimeout=100")
        monkeypatch.setattr(lab_git, "_REF_LOCK_WAIT", brief)
        lock = repo / ".git" / "packed-refs.lock"
        lock.write_text("")
        lab = Git(repo)
        lab.check_updates([RefUpdate("refs/lab/pending", head, None)])

        with pytest.raises(Refused) as refused:
            require_lockable(lab)

        assert refused.value.check == "ref-lock"
        assert "packed-refs.lock" in refused.value.message
        lock.unlink()
        require_lockable(lab)
        assert git(repo, "rev-parse", "refs/heads/lab/main", "refs/lab/recorded").split() == [
            head,
            head,
        ]
        assert "refs/lab/pending" not in git(repo, "for-each-ref", "--format=%(refname)")


def _reftable_repo(root: Path) -> Path:
    """A repository on git's reftable backend, which keeps refs in tables under one lock."""
    root.mkdir(parents=True)
    made = subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "init",
            "-q",
            "-b",
            "main",
            "--template=",
            "--ref-format=reftable",
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if made.returncode != 0:
        pytest.skip(f"this git has no reftable backend: {made.stderr.strip()}")
    for key, value in (
        ("user.name", "Lab Test"),
        ("user.email", "lab-test@invalid"),
        ("commit.gpgsign", "false"),
        ("core.hooksPath", os.devnull),
    ):
        git(root, "config", key, value)
    commit_files(root, {"engines/lab-engine/engine.py": "v1\n"}, "base")
    return root


def _waits_for_the_tables_lock(repo: Path, head: str) -> bool:
    """Whether this git waits for reftable's lock as long as reftable.lockTimeout says."""
    lock = repo / ".git" / "reftable" / "tables.list.lock"
    lock.write_text("")
    releaser = threading.Timer(0.3, lock.unlink)
    releaser.start()
    try:
        waits = ("-c", "reftable.lockTimeout=5000")
        probe = subprocess.run(
            ["git", "-C", str(repo), *waits, "update-ref", "refs/lab/probe", head],
            capture_output=True,
            timeout=60,
            check=False,
        )
    finally:
        releaser.join()
    if probe.returncode == 0:
        git(repo, "update-ref", "-d", "refs/lab/probe")
    return probe.returncode == 0


class TestReftable:
    def test_update_refs_waits_out_the_tables_lock(self, tmp_path: Path) -> None:
        # git's own wait for it is a tenth of a second, as a fetch or a
        # compaction holds it.
        repo = _reftable_repo(tmp_path / "reftable")
        head = git(repo, "rev-parse", "HEAD").strip()
        if not _waits_for_the_tables_lock(repo, head):
            pytest.skip("this git has no reftable.lockTimeout")
        lock = repo / ".git" / "reftable" / "tables.list.lock"
        lock.write_text("")
        releaser = threading.Timer(0.5, lock.unlink)
        releaser.start()
        try:
            Git(repo).update_refs([RefUpdate("refs/lab/recorded", head, None)], "lab")
        finally:
            releaser.join()

        assert git(repo, "rev-parse", "refs/lab/recorded").strip() == head

    def test_the_lock_advice_names_the_lock_git_does_not(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # git says only "cannot lock references" there.
        repo = _reftable_repo(tmp_path / "reftable")
        head = git(repo, "rev-parse", "HEAD").strip()
        git(repo, "update-ref", "refs/heads/lab/main", head)
        git(repo, "update-ref", "refs/lab/recorded", head)
        brief = (
            "-c",
            "core.filesRefLockTimeout=100",
            "-c",
            "core.packedRefsTimeout=100",
            "-c",
            "reftable.lockTimeout=100",
        )
        monkeypatch.setattr(lab_git, "_REF_LOCK_WAIT", brief)
        (repo / ".git" / "reftable" / "tables.list.lock").write_text("")

        with pytest.raises(Refused) as refused:
            require_lockable(Git(repo))

        assert refused.value.check == "ref-lock"
        assert "tables.list.lock" in refused.value.message

    def test_the_create_check_names_the_lock_git_does_not(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # It's the first check to meet the lock, and the only one `lab init` makes.
        repo = _reftable_repo(tmp_path / "reftable")
        head = git(repo, "rev-parse", "HEAD").strip()
        brief = ("-c", "reftable.lockTimeout=100")
        monkeypatch.setattr(lab_git, "_REF_LOCK_WAIT", brief)
        (repo / ".git" / "reftable" / "tables.list.lock").write_text("")

        with pytest.raises(Refused) as refused:
            require_creatable(Git(repo), head, [("refs/lab/pending", "pending")], "first")

        assert refused.value.check == "pending"
        assert "tables.list.lock" in refused.value.message
