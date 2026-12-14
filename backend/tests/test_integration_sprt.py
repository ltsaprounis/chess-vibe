"""End-to-end test of the SPRT service starting the real SPRT runner.

Starts the runner's own interpreter, ``sprt-runner/.venv/bin/python``, from a
throwaway repository root under ``tmp_path``, as the backend starts it from
the repository root. The root has no ``engines.json``, so the real runner
stops at once, with an error line saying so.

Marked with ``@pytest.mark.integration`` so unit-test runs can skip it.
Skips automatically if the runner's venv is not built.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Any

import pytest
from backend.services.sprt_service import SPRTService
from shared.storage.file_store import FileSPRTTestRepository

pytestmark = pytest.mark.integration

CHECKOUT = Path(__file__).resolve().parents[2]
RUNNER_PYTHON = CHECKOUT / "sprt-runner" / ".venv" / "bin" / "python"
# The runner stops within a second; this leaves room for a loaded machine.
_RUNNER_TIMEOUT_S = 60
# A planted package's code: it adds its own path to a marker file, and does nothing else.
_PLANTED = "with open({marker!r}, 'a') as out:\n    print(__file__, file=out)\n"


@pytest.fixture
def runner_python() -> Path:
    """The runner's own interpreter. Skips the test if its venv isn't built."""
    if not RUNNER_PYTHON.exists():
        pytest.skip("the runner's venv isn't built: run make setup")
    return RUNNER_PYTHON


async def _until_finished(updates: asyncio.Queue[dict[str, Any]]) -> list[dict[str, Any]]:
    """The messages relayed to a subscriber, up to and including ``test_finished``."""
    messages: list[dict[str, Any]] = []
    while not messages or messages[-1]["type"] != "test_finished":
        messages.append(await updates.get())
    return messages


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "pythonpath",
    [
        pytest.param(None, id="no-pythonpath"),
        # A PYTHONPATH the backend runs with, which puts the root back: "." is
        # the runner's working directory, and so is an empty entry.
        pytest.param(".", id="pythonpath-dot"),
        pytest.param(os.pathsep, id="pythonpath-empty"),
    ],
)
@pytest.mark.parametrize("package", ["sprt_runner", "shared"])
async def test_a_package_at_the_repo_root_does_not_shadow_the_runners_own(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    runner_python: Path,
    sprt_repo: FileSPRTTestRepository,
    package: str,
    pythonpath: str | None,
) -> None:
    """The runner imports its own packages, not same-named ones at the repository root.

    ``python -m`` puts the working directory first on the import path, and
    the backend starts the runner from the repository root. The runner's
    venv puts its own ``sprt_runner`` and ``shared`` on the path after that
    directory, so a package of either name at the root, one with an
    ``__init__``, would be imported in their place, even one git ignores.
    The root's own ``shared/`` has no ``__init__``, so it doesn't count. A
    ``PYTHONPATH`` the runner inherits can put the root back too.

    Finding no ``engines.json`` at the root, the real runner says so in an
    error line that nothing imported in its place could print.
    """
    # PYTHONSAFEPATH does what -P does, so it would hide a missing flag where
    # no PYTHONPATH puts the root back.
    monkeypatch.delenv("PYTHONSAFEPATH", raising=False)
    if pythonpath is None:
        monkeypatch.delenv("PYTHONPATH", raising=False)
    else:
        monkeypatch.setenv("PYTHONPATH", pythonpath)
    root = tmp_path / "repo"
    marker = tmp_path / "imported"
    planted = root / package / "__init__.py"
    planted.parent.mkdir(parents=True)
    planted.write_text(_PLANTED.format(marker=str(marker)))
    service = SPRTService(sprt_repo, runner_python=str(runner_python), repo_root=root)

    test_id = await service.start_test("engine-a", "engine-b", "movetime=100")
    try:
        updates = service.subscribe(test_id)
        assert updates is not None
        messages = await asyncio.wait_for(_until_finished(updates), _RUNNER_TIMEOUT_S)
    finally:
        await service.shutdown()

    assert not marker.exists(), f"imported in place of the runner's own: {marker.read_text()}"
    assert messages == [
        {
            "type": "error",
            "message": (
                "Failed to resolve engines: Can't read engines.json: "
                "the runner's log has the reason"
            ),
        },
        {"type": "test_finished", "status": "failed"},
    ]
