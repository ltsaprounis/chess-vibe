"""The guard as lab-researcher's definition sets it up: its own process, and a real git worktree."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from layout import Layout

PROJECT = Path(__file__).parents[3]
DEFINITION = (PROJECT / ".claude" / "agents" / "lab-researcher.md").read_text(encoding="utf-8")


def setting(name: str) -> str:
    """A setting's value in the agent's definition, as written there."""
    found = re.findall(rf"^[\s-]*{name}: *(.+)$", DEFINITION, flags=re.MULTILINE)
    assert len(found) == 1, f"{name} should be set once in the agent's definition"
    return str(found[0]).strip('"')


def hook_command() -> list[str]:
    """The command Claude Code runs the hook with, without a shell."""
    args = json.loads(setting("args"))
    return [setting("command"), *(a.replace("${CLAUDE_PROJECT_DIR}", str(PROJECT)) for a in args)]


def without_this_virtualenv() -> dict[str, str]:
    """The environment Claude Code finds python3 in: these tests' virtualenv has one of its own."""
    own = Path(sys.prefix, "bin")
    folders = [f for f in os.environ["PATH"].split(os.pathsep) if Path(f) != own]
    return {**os.environ, "PATH": os.pathsep.join(folders)}


def run_hook(text: str) -> subprocess.CompletedProcess[str]:
    """Run the hook with ``text`` on its stdin."""
    return subprocess.run(
        hook_command(),
        input=text,
        env=without_this_virtualenv(),
        capture_output=True,
        text=True,
        timeout=30,
    )


def check(cwd: Path, tool: str, **inputs: object) -> subprocess.CompletedProcess[str]:
    """Run the hook on a tool call."""
    return run_hook(json.dumps({"cwd": str(cwd), "tool_name": tool, "tool_input": inputs}))


def test_the_hook_checks_every_tool_the_agent_has() -> None:
    assert setting("matcher").split("|") == setting("tools").split(", ")


def test_a_hook_that_fails_blocks_the_call() -> None:
    assert setting("onFailure") == "block"


@pytest.fixture
def worktree(tmp_path: Path) -> Layout:
    """A repository with a candidate worktree, made by git as the loop makes it."""
    run = tmp_path / "run"
    layout = Layout(
        run,
        run / ".worktrees" / "candidate",
        run / ".worktrees" / "candidate" / "engines" / "lab-engine",
    )
    (run / "engines" / "lab-engine").mkdir(parents=True)
    (run / "engines" / "lab-engine" / "README.md").touch()
    # A git hook sets GIT_DIR and others, which would point these at its own repository, and
    # the user's own config could sign the commit or run their hooks.
    env = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    env |= {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    identity = ["-c", "user.name=t", "-c", "user.email=t@invalid"]
    for args in (
        ["init", "-q", "-b", "main"],
        ["add", "engines"],
        [*identity, "commit", "-q", "-m", "engine"],
        ["branch", "lab/main"],
        ["worktree", "add", "-q", "-b", "lab/quiescence", str(layout.worktree), "lab/main"],
    ):
        subprocess.run(["git", *args], cwd=run, env=env, check=True, capture_output=True)
    return layout


@pytest.mark.integration
def test_the_process_lets_allowed_calls_through(worktree: Layout) -> None:
    for tool, inputs in (
        ("Bash", {"command": "git commit --allow-empty -m 'Try x'"}),
        ("Edit", {"file_path": str(worktree.engine / "README.md")}),
        ("Read", {"file_path": str(worktree.run / "lab" / "RESEARCH.md")}),
    ):
        done = check(worktree.engine, tool, **inputs)
        assert (done.returncode, done.stdout, done.stderr) == (0, "", "")


@pytest.mark.integration
def test_the_process_blocks_refused_calls(worktree: Layout) -> None:
    for cwd, tool, inputs in (
        (worktree.engine, "Bash", {"command": "git push"}),
        (worktree.engine, "Edit", {"file_path": str(worktree.run / "engines.json")}),
        (worktree.run / "engines" / "lab-engine", "Bash", {"command": "git status"}),
    ):
        done = check(cwd, tool, **inputs)
        assert (done.returncode, done.stdout) == (2, "")
        assert done.stderr.startswith("Refused: ")


@pytest.mark.integration
def test_the_process_fails_on_a_call_it_cannot_read() -> None:
    assert run_hook("{").returncode not in (0, 2)


@pytest.mark.integration
def test_the_process_is_not_this_virtualenvs_python() -> None:
    """Otherwise these tests would say nothing about the Python the hook really runs on."""
    shown = subprocess.run(
        [setting("command"), "-c", "import sys; print(sys.prefix)"],
        env=without_this_virtualenv(),
        capture_output=True,
        text=True,
        check=True,
    )
    assert Path(shown.stdout.strip()) != Path(sys.prefix)
