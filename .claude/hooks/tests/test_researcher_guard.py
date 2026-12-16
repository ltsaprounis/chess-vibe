"""What the guard lets lab-researcher do, and what it refuses."""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest
from layout import Layout, lay_out
from researcher_guard import ToolCall, main, refusal


@pytest.fixture
def layout(tmp_path: Path) -> Layout:
    return lay_out(tmp_path)


def use(tool: str, cwd: Path, **inputs: object) -> str | None:
    """Why the guard refuses a call, or None."""
    return refusal(ToolCall(tool, inputs, cwd))


def run(command: object, cwd: Path) -> str | None:
    """Why the guard refuses a shell command, or None."""
    return use("Bash", cwd, command=command)


# ── Where the researcher works ──────────────────────────────────────


def test_works_in_the_engine_folder_of_a_candidate_worktree(layout: Layout) -> None:
    assert run("git status", layout.engine) is None
    assert run("git status", layout.engine / "src" / "lab_engine") is None


@pytest.mark.parametrize(
    "head",
    [
        "ref: refs/heads/lab/main",
        "ref: refs/heads/lab/Main",
        "ref: refs/heads/main",
        "ref: refs/heads/claude/lab/quiescence",
        "ref: refs/tags/lab/quiescence",
        "2d0cbee5f0c1d2e3a4b5968778695a4b3c2d1e0f",
    ],
)
def test_refuses_any_branch_but_a_candidates(tmp_path: Path, head: str) -> None:
    reason = run("git status", lay_out(tmp_path, head).engine)
    assert reason is not None
    assert "lab/<name>" in reason


def test_refuses_to_work_outside_the_engine_folder(layout: Layout) -> None:
    sibling = layout.worktree / "engines" / "lab-engine-old"
    sibling.mkdir()
    for cwd in (layout.worktree, layout.worktree / "engines", sibling):
        reason = run("git status", cwd)
        assert reason is not None
        assert "engines/lab-engine" in reason


def test_refuses_to_work_in_the_runs_own_checkout(layout: Layout) -> None:
    engine = layout.run / "engines" / "lab-engine"
    engine.mkdir(parents=True)
    assert run("git status", engine) is not None


def test_refuses_to_work_outside_a_repository(tmp_path: Path) -> None:
    engine = tmp_path / "engines" / "lab-engine"
    engine.mkdir(parents=True)
    assert run("git status", engine) is not None


def test_finds_the_git_directory_by_a_relative_path(layout: Layout) -> None:
    (layout.worktree / ".git").write_text("gitdir: ../../.git/worktrees/candidate\n")
    assert run("git status", layout.engine) is None


# ── Files ───────────────────────────────────────────────────────────


@pytest.mark.parametrize("tool", ["Read", "Edit", "Write"])
def test_reads_and_edits_the_engine(layout: Layout, tool: str) -> None:
    for name in ("src/lab_engine/search.py", "training/new.py"):
        assert use(tool, layout.engine, file_path=str(layout.engine / name)) is None


@pytest.mark.parametrize("name", ["lab/RESEARCH.md", "local_docs/lab-log.md"])
def test_reads_the_rules_and_the_log_but_never_edits_them(layout: Layout, name: str) -> None:
    path = str(layout.run / name)
    assert use("Read", layout.engine, file_path=path) is None
    for tool in ("Edit", "Write"):
        reason = use(tool, layout.engine, file_path=path)
        assert reason is not None
        assert path in reason


def test_reads_the_rules_of_the_run_not_of_a_checkout_around_it(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    layout = lay_out(tmp_path / ".claude" / "worktrees")
    rules = Path("lab") / "RESEARCH.md"
    assert use("Read", layout.engine, file_path=str(layout.run / rules)) is None
    assert use("Read", layout.engine, file_path=str(tmp_path / rules)) is not None


@pytest.mark.parametrize("tool", ["Read", "Edit", "Write"])
@pytest.mark.parametrize(
    "name",
    [
        "lab/CALIBRATION.md",
        "lab/src/lab/verdict.py",
        "engines/lab-engine/README.md",
        "engines/my-engine/search.py",
        ".worktrees/candidate/lab/ledger.jsonl",
        ".worktrees/candidate/lab/RESEARCH.md",
        ".worktrees/candidate/engines/lab-engine-old/README.md",
        ".worktrees/candidate/engines/lab-engine/../../lab/ledger.jsonl",
    ],
)
def test_refuses_every_other_file_in_the_run(layout: Layout, tool: str, name: str) -> None:
    assert use(tool, layout.engine, file_path=f"{layout.run}/{name}") is not None


@pytest.mark.parametrize("tool", ["Read", "Edit", "Write"])
def test_refuses_files_outside_the_run(layout: Layout, tmp_path: Path, tool: str) -> None:
    assert use(tool, layout.engine, file_path="/etc/hosts") is not None
    assert use(tool, layout.engine, file_path=str(tmp_path / "lab" / "RESEARCH.md")) is not None


def test_a_refused_read_lists_what_can_be_read(layout: Layout, tmp_path: Path) -> None:
    reason = use("Read", layout.engine, file_path="/etc/hosts")
    assert reason is not None
    assert reason.endswith(
        f"you may read {layout.engine}, {layout.run}/lab/RESEARCH.md, "
        f"{layout.run}/local_docs/lab-log.md"
    )
    alone = tmp_path / "alone"
    layout.worktree.rename(alone)
    reason = use("Read", alone / "engines" / "lab-engine", file_path="/etc/hosts")
    assert reason is not None
    assert reason.endswith(f"you may read {alone}/engines/lab-engine")


def test_refuses_a_link_out_of_the_engine_folder(layout: Layout) -> None:
    link = layout.engine / "elsewhere"
    link.symlink_to(layout.run)
    assert use("Read", layout.engine, file_path=str(link / "engines.json")) is not None


@pytest.mark.parametrize("tool", ["Read", "Edit", "Write"])
@pytest.mark.parametrize("inputs", [{}, {"file_path": None}, {"file_path": 7}])
def test_refuses_a_file_call_that_names_no_file(
    layout: Layout, tool: str, inputs: dict[str, object]
) -> None:
    assert use(tool, layout.engine, **inputs) is not None


def test_stops_a_command_that_got_away(layout: Layout) -> None:
    assert use("TaskStop", layout.engine, task_id="b1234") is None


@pytest.mark.parametrize("tool", ["WebFetch", "Grep", "Glob", "NotebookEdit", "Agent", "mcp__x__y"])
def test_refuses_a_tool_it_does_not_know(layout: Layout, tool: str) -> None:
    reason = use(tool, layout.engine)
    assert reason is not None
    assert tool in reason


# ── Commands ────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "command",
    [
        "ls -la src/lab_engine",
        "cd src && ls; pwd",
        "cat pyproject.toml | head -20 || echo none",
        "sed -n '1,40p' src/lab_engine/search.py",
        "mkdir -p scratch && cp README.md scratch/ && rm -r scratch",
        "uv sync --python 3.13",
        "uv run pytest -q -m 'not integration' 2>&1 | tail -20",
        "uv run --python 3.13 pytest -q -m integration tests/test_perft_deep.py",
        "uv run pyright && uv run ruff check . && uv run ruff format .",
        "time uv run python scratch/bench.py > scratch/out.txt 2>/dev/null",
        "uv run python scratch/report.py < scratch/out.txt >> scratch/all.txt",
        "printf 'uci\\nposition startpos\\ngo depth 6\\nquit\\n' | .venv/bin/python -m lab_engine",
        "uv run python -c 'print(7 // 2, 1 / 2)'",
        "uv run python -c 'print({1: 2}, f\"{3}/s\", (4 + 5)/6, [7][0]/8)'",
        "grep '|' README.md && grep '# TODO' README.md || true",
        "cut -d ';' -f 1 README.md | tr -d '()<>&'",
        'grep "|" README.md; grep -c "" README.md',
        'echo "\\"" ";" "# {not} a comment!"',
        "sed -i '' 's/^from x import y$/from x import y, z/' tests/test_evaluate.py",
        "git log --oneline | sed 's/^/- /'",
        "git commit -m 'Speed up `search` by $5'",
        "echo a\\$b \\`c",
        "echo '# Notes, so far' > scratch/notes.md; echo a\\;b \\#c",
        "printf '%s\\n' \"it's done; next\" 'a\nb'",
        'uv run python -c "import lab_engine\nprint(lab_engine)"',
        "git status --short\ngit diff\n\ngit log --oneline -5 lab/main..HEAD",
        "git show refs/lab/rejected/3 -- src/lab_engine/search.py",
        "git show HEAD~1:engines/lab-engine/README.md",
        "git diff HEAD~1:./README.md README.md",
        "git diff HEAD~1 -- . ':!README.md'",
        "git log -L 10,20:src/lab_engine/search.py --format=%h:%s",
        "git commit -m 'Search: order killer moves first! Then main lines.'",
        "git --no-pager diff lab/main",
        "git diff lab/main...HEAD -- src/main.py main.py",
        "git rev-parse HEAD",
        "git add -A && git commit -m 'Add a quiescence search' "
        '-m "It doesn\'t misjudge captures at the horizon; and/or checks. Expect ~100 Elo."',
        "git commit --amend -F scratch/message.txt",
        "git restore --source=HEAD~1 -- src/lab_engine/search.py",
        "git mv src/lab_engine/a.py src/lab_engine/b.py && git rm src/lab_engine/c.py",
        "git blame -L 10,20 src/lab_engine/search.py",
        "git ls-files | sort | uniq -c | tee scratch/files.txt | wc -l",
        "touch scratch/a && mv scratch/a scratch/b; python3 -V",
        "diff -ru scratch/before/lab_engine src/lab_engine &> scratch/diff.txt",
    ],
)
def test_runs_what_the_work_needs(layout: Layout, command: str) -> None:
    assert run(command, layout.engine) is None


def test_commands_may_name_the_engine_folder_in_full(layout: Layout) -> None:
    assert run(f"cd {layout.engine} && cat {layout.engine}/README.md", layout.engine) is None


@pytest.mark.parametrize(
    ("command", "named"),
    [
        ("cat /etc/hosts", "/etc/hosts"),
        ("ls /", "/"),
        ("ls ..", ".."),
        ("cat ../../lab/ledger.jsonl", "../../lab/ledger.jsonl"),
        ("cat src/../../../lab/ledger.jsonl", "src/../../../lab/ledger.jsonl"),
        ("cat ~/notes.txt", "~/notes.txt"),
        ("cat ~root/notes.txt", "~root/notes.txt"),
        ("ls ~", "~"),
        ("cat README.md > /tmp/copy", "/tmp/copy"),
        ("cat README.md 2>/tmp/copy", "/tmp/copy"),
        ("cat </etc/hosts", "/etc/hosts"),
        ("grep --file=/etc/hosts x", "/etc/hosts"),
        ("grep -f/etc/hosts x", "/etc/hosts"),
        ("git commit -F../message.txt", "../message.txt"),
        ("uv run pyright -p..", ".."),
        ("sort -o~/sorted README.md", "~/sorted"),
        ("ls -d /[tv]*", "/"),
        ("git diff --output=/tmp/copy", "/tmp/copy"),
        ("git show HEAD:../../lab/ledger.jsonl", "../../lab/ledger.jsonl"),
        ("uv run python -c 'print(open(\"/etc/hosts\").read())'", "/etc/hosts"),
        ("uv run python -c 'print(open(\"../x\").read())'", "../x"),
        ("uv run python -c 'import os; os.path.expanduser(\"~/x\")'", "~/x"),
        ("/usr/bin/git status", "/usr/bin/git"),
    ],
)
def test_refuses_a_command_that_names_a_path_outside(
    layout: Layout, command: str, named: str
) -> None:
    reason = run(command, layout.engine)
    assert reason is not None
    assert f"`{named}`" in reason


@pytest.mark.parametrize(
    ("command", "named"),
    [
        ("git show main:lab/CALIBRATION.md", "main:lab/CALIBRATION.md"),
        ("git show HEAD:engines/my-engine/search.py", "HEAD:engines/my-engine/search.py"),
        ("git show HEAD:engines/lab-engine-old/README.md", "HEAD:engines/lab-engine-old/README.md"),
        ("git diff main:README.md README.md", "main:README.md"),
        ("git show main:", "main:"),
        ("git diff main", "main"),
        ("git diff main...HEAD", "main...HEAD"),
        ("git log -p HEAD..main", "HEAD..main"),
        ("git log -p main~3", "main~3"),
        ("git show origin/main", "origin/main"),
        ("git show refs/heads/main", "refs/heads/main"),
        ("git log ^main lab/main", "^main"),
        ("git show :lab/ledger.jsonl", ":lab/ledger.jsonl"),
        ("git rm -r :/", ":/"),
        ("git restore ':(top)lab/ledger.jsonl'", ":(top)lab/ledger.jsonl"),
    ],
)
def test_refuses_a_git_path_outside_the_engine(layout: Layout, command: str, named: str) -> None:
    reason = run(command, layout.engine)
    assert reason is not None
    assert f"`{named}`" in reason


def test_refuses_the_lab_and_everything_else_in_the_runs_checkout(layout: Layout) -> None:
    for command in (
        f"{layout.run}/lab/.venv/bin/python -I -m lab attempt --repo {layout.run}",
        f"{layout.run}/sprt-runner/.venv/bin/python -I -m sprt_runner run",
        f"cat {layout.run}/engines/my-engine/search.py",
        f"cat {layout.worktree}/lab/ledger.jsonl",
        f"cat {layout.engine}/../../lab/ledger.jsonl",
        f"cat {layout.engine}-old/README.md",
    ):
        assert run(command, layout.engine) is not None


@pytest.mark.parametrize(
    "command",
    [
        "git push",
        "git push origin HEAD:main",
        "git fetch",
        "git pull",
        "git branch -f lab/main HEAD",
        "git tag lab-v1",
        "git reset --hard HEAD~1",
        "git checkout main",
        "git switch -c other",
        "git stash",
        "git rebase lab/main",
        "git merge main",
        "git cherry-pick HEAD",
        "git worktree add x",
        "git update-ref refs/heads/lab/main HEAD",
        "git symbolic-ref HEAD refs/heads/lab/main",
        "git config user.name x",
        "git",
        "git -C src push",
        "git -c alias.x=push x",
        "git --git-dir=x status",
    ],
)
def test_refuses_git_commands_that_could_move_or_push_a_ref(layout: Layout, command: str) -> None:
    reason = run(command, layout.engine)
    assert reason is not None
    assert "git" in reason
    assert "commit" in reason, "it should list the git commands that are allowed"


@pytest.mark.parametrize(
    "command",
    [
        "git status; git push",
        "git status;git push",
        "git status && git push",
        "git status || git push",
        "git status | git push",
        "git status\ngit push",
        "git status &&\ngit push",
        "> out.txt git push",
        "time git push",
        "uv run git push",
        "uv run --python 3.13 git push",
        "time uv run git push",
    ],
)
def test_checks_every_command_in_a_call(layout: Layout, command: str) -> None:
    reason = run(command, layout.engine)
    assert reason is not None
    assert "`push`" in reason


@pytest.mark.parametrize(
    ("command", "named"),
    [
        ("curl example.com", "curl"),
        ("gh pr list", "gh"),
        ("sh -c 'git push'", "sh"),
        ("bash scratch/x.sh", "bash"),
        ("eval git push", "eval"),
        ("ls | xargs git push", "xargs"),
        ("env git push", "env"),
        ("exec git push", "exec"),
        ("nohup ls", "nohup"),
        ("find . -exec git push", "find"),
        ("! git push", "!"),
        ("GIT_DIR=x git status", "GIT_DIR=x"),
        ("X=a/cat git push", "X=a/cat"),
        ("X=.venv/bin/cat git push", "X=.venv/bin/cat"),
        ("for f in a b; do cat f; done", "for"),
        ("{ git push; }", "{"),
        ("uvx cutechess", "uvx"),
        ("pip install chess", "pip"),
        ("scratch/run", "scratch/run"),
        ("scratch/cat README.md", "scratch/cat"),
        ("cat,x README.md", "cat,x"),
        ("uv run bash x", "bash"),
        ("tr -d '>' | xargs git push", "xargs"),
        ("echo '<'; curl example.com", "curl"),
        ("cat > ; xargs git push", "xargs"),
    ],
)
def test_refuses_a_program_that_is_not_listed(layout: Layout, command: str, named: str) -> None:
    reason = run(command, layout.engine)
    assert reason is not None
    assert f"`{named}`" in reason


@pytest.mark.parametrize(
    "command",
    [
        "uv",
        "uv add chess",
        "uv pip install chess",
        "uv run --with chess python",
        "uv run --no-sync pytest",
        "uv run --python 3.12 python",
    ],
)
def test_uv_only_syncs_and_runs(layout: Layout, command: str) -> None:
    reason = run(command, layout.engine)
    assert reason is not None
    assert "uv run" in reason


@pytest.mark.parametrize("command", ["cd", "cd -", "cd src tests", "ls && cd"])
def test_cd_names_one_folder(layout: Layout, command: str) -> None:
    reason = run(command, layout.engine)
    assert reason is not None
    assert "cd" in reason


@pytest.mark.parametrize(
    "command",
    [
        "cat $HOME/x",
        'cat "$HOME/x"',
        'echo "$(git push)"',
        "echo `git push`",
        'git commit -m "Speed up `search`"',
        "echo '$x' $(git push)",
        'echo "it\'s" `git push` "it\'s"',
        "cat <<'EOF'\ngit push\nEOF",
        "cat <<< x",
        "cat <(git push)",
        "(git push)",
        "ls (",
        "ls )",
        "sleep() { ls; }",
        "ls &",
        "ls &\ngit push",
        "ls |& cat",
        "ls # git push",
        "# don't\ngit push # it's",
        "git \\\npush",
        "cat .\\\n./lab/ledger.jsonl",
        "cat <\ngit status",
        "echo 'unclosed",
        "ls {src,tests}",
        "cat {README.md,/etc/hosts}",
        "cat .{./.,x}./lab/ledger.jsonl",
        ">! ls git push",
        "echo $'\\'' ; git push ; echo $'\\''",
        "ls ;; ls",
    ],
)
def test_refuses_shell_syntax_it_cannot_follow(layout: Layout, command: str) -> None:
    assert run(command, layout.engine) is not None


def test_names_the_shell_syntax_it_cannot_follow(layout: Layout) -> None:
    for command, named in (("ls &", "'&'"), ("cat <\ngit status", "'<\\n'")):
        reason = run(command, layout.engine)
        assert reason is not None
        assert named in reason


def test_refuses_to_leave_a_command_running(layout: Layout) -> None:
    reason = use("Bash", layout.engine, command="ls", run_in_background=True)
    assert reason is not None
    assert "background" in reason
    assert use("Bash", layout.engine, command="ls", run_in_background=False) is None


@pytest.mark.parametrize("command", [None, 7, ["git", "push"]])
def test_refuses_a_command_that_is_not_text(layout: Layout, command: object) -> None:
    assert run(command, layout.engine) is not None


# ── As Claude Code runs it ──────────────────────────────────────────


def hook_input(layout: Layout, command: str) -> str:
    """What Claude Code writes to the hook's stdin, with the fields the guard doesn't read."""
    return json.dumps(
        {
            "session_id": "s",
            "hook_event_name": "PreToolUse",
            "cwd": str(layout.engine),
            "tool_name": "Bash",
            "tool_input": {"command": command, "description": "d"},
        }
    )


def test_lets_an_allowed_call_through_without_a_word(
    layout: Layout, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO(hook_input(layout, "git status")))
    assert main() == 0
    assert capsys.readouterr() == ("", "")


def test_blocks_a_refused_call_and_says_why_on_stderr(
    layout: Layout, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO(hook_input(layout, "git push")))
    assert main() == 2
    out, err = capsys.readouterr()
    assert out == ""
    assert "`push`" in err
