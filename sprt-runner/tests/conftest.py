"""Pytest configuration for sprt-runner tests."""

from __future__ import annotations

import json
import multiprocessing
import os
import re
from collections.abc import Iterator
from pathlib import Path

import pytest
from sprt_runner.worktree import REPOSITORY_VARIABLES

# The environment pytest started with, before any test changed it.
_STARTING_ENVIRONMENT = dict(os.environ)

# Variables that carry git config, as `git -c` passes it on, and as a
# container may set it. The runner passes them on to git, as git itself
# does, but tests run git without the developer's config.
_GIT_CONFIG_VARIABLE = re.compile(r"GIT_CONFIG_(COUNT|PARAMETERS|KEY_[0-9]+|VALUE_[0-9]+)")


@pytest.fixture(scope="session")
def neutral_git_config(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A global git config that reads no global excludes or attributes file.

    Without one, git reads ``git/ignore`` and ``git/attributes`` under
    ``XDG_CONFIG_HOME``, or ``~/.config``, whatever ``GIT_CONFIG_GLOBAL``
    names. ``XDG_CONFIG_HOME`` itself stays, since other tools read their
    config there, as uv does its package index.
    """
    path = tmp_path_factory.mktemp("git") / "config"
    path.write_text("[core]\n\texcludesFile = /dev/null\n\tattributesFile = /dev/null\n")
    return path


@pytest.fixture(autouse=True)
def no_git_repository_variables(monkeypatch: pytest.MonkeyPatch, neutral_git_config: Path) -> None:
    """Run every test without the variables that point git at another repository.

    Nor with the developer's own git config, whose hooks, filesystem monitor
    or excludes file would otherwise reach the throwaway repositories (see
    ``neutral_git_config``), nor with their ceiling, which the runner passes
    on to git in the repository.
    """
    for name in list(os.environ):
        if (
            name in REPOSITORY_VARIABLES
            or name == "GIT_CEILING_DIRECTORIES"
            or _GIT_CONFIG_VARIABLE.fullmatch(name)
        ):
            monkeypatch.delenv(name)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(neutral_git_config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


@pytest.fixture
def developer_git_environment() -> dict[str, str]:
    """The environment pytest started with, for git to read the developer's own checkout.

    It keeps the developer's git config, which may trust the checkout through
    ``safe.directory`` when someone else owns it, as in a container. Only
    the variables that point git at another repository are left out.
    """
    return {
        name: value
        for name, value in _STARTING_ENVIRONMENT.items()
        if name not in REPOSITORY_VARIABLES
    }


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
