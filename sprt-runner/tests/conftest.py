"""Pytest configuration for sprt-runner tests."""

from __future__ import annotations

import json
import multiprocessing
from collections.abc import Iterator
from pathlib import Path

import pytest
from sprt_runner.worktree import REPOSITORY_VARIABLES

# Variables that point git at another repository, or change how it reads
# one, as a git hook sets them: the runner drops them from its own git
# calls, and tests drop them from the git they run themselves.
GIT_REPOSITORY_VARIABLES = REPOSITORY_VARIABLES


@pytest.fixture(autouse=True)
def no_git_repository_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run every test without the variables that point git at another repository.

    Nor with the developer's own git config, whose hooks, filesystem monitor
    or excludes file would otherwise reach the throwaway repositories.
    """
    for name in GIT_REPOSITORY_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


def _repo_root() -> Path:
    """Return the repository root directory."""
    return Path(__file__).resolve().parents[2]


def _random_engine_command() -> str | None:
    """Resolve the random-engine run command from engines.json.

    Returns the full command string if the engine venv exists, None otherwise.
    """
    engines_json = _repo_root() / "engines.json"
    if not engines_json.exists():
        return None

    engines = json.loads(engines_json.read_text())
    for engine in engines:
        if engine["id"] == "random-engine":
            engine_dir = _repo_root() / engine["dir"]
            venv_python = engine_dir / ".venv" / "bin" / "python"
            if venv_python.exists():
                return f"{venv_python} -m random_engine"
            return None
    return None


@pytest.fixture
def random_engine_command() -> str:
    """Provide the random-engine command string.

    Skips the test if the random-engine venv is not built.
    """
    cmd = _random_engine_command()
    if cmd is None:
        pytest.skip("random-engine venv not built — run 'make setup' first")
    return cmd


@pytest.fixture(autouse=True)
def restore_start_method() -> Iterator[None]:
    """Undo the process-wide start method and forkserver preload main() may set.

    main() selects the forkserver, with a preload, for the whole process.
    Without this, a test that calls main() would change how every later test
    in the same pytest process starts workers. The preload goes back to
    CPython's default, ``["__main__"]``.
    """
    method = multiprocessing.get_start_method(allow_none=True)
    yield
    multiprocessing.set_start_method(method, force=True)
    multiprocessing.set_forkserver_preload(["__main__"])
