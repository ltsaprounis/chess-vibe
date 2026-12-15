"""Integration test: ``make build-engines`` lists the builds with shared's own registry.

The Makefile's ``build-engines`` target runs ``shared/.venv/bin/python -c``
from the repository root to list each engine's build command from
``engines.json``, then runs each one. ``-c`` would put the root first on that
interpreter's import path, and a ``PYTHONPATH`` such as ``.`` could put it
back. So a ``shared.py`` or a ``shared/__init__.py`` there, even one git
ignores, would be imported in place of the shared library, and could list
builds of its own.

Marked with ``@pytest.mark.integration`` so unit-test runs can skip it.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.integration

CHECKOUT = Path(__file__).resolve().parents[2]
MAKEFILE = CHECKOUT / "Makefile"

# What a make running these tests would hand the one a test starts.
_MAKE_VARIABLES = frozenset({"MAKEFLAGS", "MAKELEVEL", "MFLAGS"})


@pytest.mark.parametrize(
    "pythonpath",
    [
        pytest.param(None, id="no-pythonpath"),
        # "." is the root, where the recipe runs, and so is an empty entry.
        pytest.param(".", id="pythonpath-dot"),
        pytest.param(os.pathsep, id="pythonpath-empty"),
    ],
)
def test_runs_only_the_builds_engines_json_lists(tmp_path: Path, pythonpath: str | None) -> None:
    if shutil.which("make") is None:
        pytest.skip("make isn't installed")
    root = tmp_path / "root"
    engine = root / "engines" / "fake"
    engine.mkdir(parents=True)
    registry = [
        {"id": "fake", "name": "Fake", "dir": "engines/fake", "build": "touch built", "run": "true"}
    ]
    (root / "engines.json").write_text(json.dumps(registry))
    # The recipe runs shared/.venv/bin/python from the root: this test's own.
    shim = root / "shared" / ".venv" / "bin" / "python"
    shim.parent.mkdir(parents=True)
    shim.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
    shim.chmod(0o755)
    # Imported in place of the shared library, it lists a build of its own.
    (root / "shared" / "__init__.py").write_text(
        'print("engines/fake\\ttouch planted")\nraise SystemExit(0)\n'
    )
    # PYTHONSAFEPATH does what -P does, so it would hide a missing flag where
    # no PYTHONPATH puts the root back.
    dropped = {"PYTHONPATH", "PYTHONSAFEPATH", *_MAKE_VARIABLES}
    env = {name: value for name, value in os.environ.items() if name not in dropped}
    if pythonpath is not None:
        env["PYTHONPATH"] = pythonpath

    result = subprocess.run(
        ["make", "--no-print-directory", "-f", str(MAKEFILE), "-C", str(root), "build-engines"],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )

    output = result.stdout + result.stderr
    assert sorted(path.name for path in engine.iterdir()) == ["built"], output
    assert result.returncode == 0, output
