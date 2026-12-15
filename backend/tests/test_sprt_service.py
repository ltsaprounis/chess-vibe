"""Tests for the SPRT service."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import backend.services.sprt_service as _sprt_mod
import pytest
from backend.services.sprt_service import SPRTProgress, SPRTService
from shared.storage.models import SPRTStatus, SPRTTest
from shared.time_control import FixedTimeControl

_RunningTest = _sprt_mod._RunningTest  # pyright: ignore[reportPrivateUsage]


class TestSPRTServiceRecovery:
    """Tests for SPRT recovery on startup."""

    @pytest.fixture
    def sprt_repo(self) -> MagicMock:
        repo = MagicMock()
        repo.save_sprt_test = MagicMock()
        repo.get_sprt_test = MagicMock()
        repo.list_sprt_tests = MagicMock()
        repo.update_sprt_results = MagicMock()
        return repo

    @pytest.fixture
    def service(self, sprt_repo: MagicMock) -> SPRTService:
        return SPRTService(sprt_repo)

    @pytest.mark.asyncio
    async def test_recover_marks_running_as_cancelled(
        self, service: SPRTService, sprt_repo: MagicMock
    ) -> None:
        stale_test = SPRTTest(
            id="stale-1",
            engine_a="a",
            engine_b="b",
            time_control=FixedTimeControl(movetime_ms=100),
            elo0=0.0,
            elo1=5.0,
            alpha=0.05,
            beta=0.05,
            created_at=datetime(2024, 1, 1, tzinfo=UTC),
            status=SPRTStatus.RUNNING,
        )
        sprt_repo.list_sprt_tests.return_value = [stale_test]

        count = await service.recover_on_startup()
        assert count == 1
        sprt_repo.update_sprt_results.assert_called_once()

        # Verify the updated test has CANCELLED status
        updated = sprt_repo.update_sprt_results.call_args[0][0]
        assert updated.status == SPRTStatus.CANCELLED

    @pytest.mark.asyncio
    async def test_recover_no_stale_tests(self, service: SPRTService, sprt_repo: MagicMock) -> None:
        sprt_repo.list_sprt_tests.return_value = []
        count = await service.recover_on_startup()
        assert count == 0


class TestSPRTProgress:
    """Tests for SPRTProgress dataclass."""

    def test_defaults(self) -> None:
        p = SPRTProgress()
        assert p.wins == 0
        assert p.losses == 0
        assert p.draws == 0
        assert p.llr == 0.0
        assert p.games_total == 0


class TestSPRTServiceProperties:
    """Tests for SPRTService properties."""

    def test_running_tests_empty(self) -> None:
        repo = MagicMock()
        service = SPRTService(repo)
        assert service.running_tests == []

    def test_get_progress_nonexistent(self) -> None:
        repo = MagicMock()
        service = SPRTService(repo)
        assert service.get_progress("nonexistent") is None

    def test_subscribe_nonexistent(self) -> None:
        repo = MagicMock()
        service = SPRTService(repo)
        assert service.subscribe("nonexistent") is None

    @pytest.mark.asyncio
    async def test_cancel_nonexistent(self) -> None:
        repo = MagicMock()
        service = SPRTService(repo)
        result = await service.cancel_test("nonexistent")
        assert result is False


def _json_line(**fields: Any) -> bytes:
    """Encode *fields* as one JSON-lines message from the runner."""
    return json.dumps(fields).encode() + b"\n"


class TestSPRTServiceMonitorTerminalStatus:
    """Tests that ``_monitor`` always writes a terminal status.

    The runner emits ``complete`` only when SPRT reaches a decision. Every
    other way it can stop — a fatal error (which exits 1), SIGTERM, SIGKILL —
    used to leave the record at ``RUNNING`` forever, un-cancellable because
    ``_running`` had already been popped.
    """

    @pytest.fixture
    def sprt_repo(self) -> MagicMock:
        repo = MagicMock()
        repo.get_sprt_test = MagicMock(
            return_value=SPRTTest(
                id="test-1",
                engine_a="a",
                engine_b="b",
                time_control=FixedTimeControl(movetime_ms=100),
                elo0=0.0,
                elo1=5.0,
                alpha=0.05,
                beta=0.05,
                created_at=datetime(2024, 1, 1, tzinfo=UTC),
                status=SPRTStatus.RUNNING,
            )
        )
        repo.update_sprt_results = MagicMock()
        return repo

    @staticmethod
    def _running(lines: list[bytes], *, returncode: int = 0) -> Any:
        stdout = MagicMock()
        stdout.readline = AsyncMock(side_effect=[*lines, b""])
        process = MagicMock()
        process.stdout = stdout
        process.wait = AsyncMock(return_value=returncode)
        process.returncode = returncode
        return _RunningTest(test_id="test-1", process=process)

    @staticmethod
    def _final_status(sprt_repo: MagicMock) -> SPRTStatus:
        assert sprt_repo.update_sprt_results.call_args is not None
        status: SPRTStatus = sprt_repo.update_sprt_results.call_args[0][0].status
        return status

    @pytest.mark.asyncio
    async def test_complete_marks_completed(self, sprt_repo: MagicMock) -> None:
        running = self._running([_json_line(type="complete", result="H1", total_games=10, llr=3.0)])
        service = SPRTService(sprt_repo)

        await service._monitor(running)  # pyright: ignore[reportPrivateUsage]

        assert self._final_status(sprt_repo) == SPRTStatus.COMPLETED

    @pytest.mark.asyncio
    async def test_interrupted_marks_cancelled(self, sprt_repo: MagicMock) -> None:
        """SIGTERM from cancel_test makes the runner emit ``interrupted``."""
        running = self._running([_json_line(type="interrupted", games_played=4)], returncode=1)
        service = SPRTService(sprt_repo)

        await service._monitor(running)  # pyright: ignore[reportPrivateUsage]

        assert self._final_status(sprt_repo) == SPRTStatus.CANCELLED

    @pytest.mark.asyncio
    async def test_fatal_error_exit_marks_failed(self, sprt_repo: MagicMock) -> None:
        """A fail-fast runner exit emits ``error`` and never ``complete``."""
        running = self._running(
            [_json_line(type="error", message="Failed to resolve engines: no such engine")],
            returncode=1,
        )
        service = SPRTService(sprt_repo)

        await service._monitor(running)  # pyright: ignore[reportPrivateUsage]

        assert self._final_status(sprt_repo) == SPRTStatus.FAILED

    @pytest.mark.asyncio
    async def test_clean_exit_without_complete_marks_failed(self, sprt_repo: MagicMock) -> None:
        """An exit of 0 without ``complete`` is still a failure.

        The runner exits 1 after a fatal ``error``, but the status comes
        from the stream, not from the exit code.
        """
        running = self._running(
            [_json_line(type="error", message="All workers died unexpectedly")],
            returncode=0,
        )
        service = SPRTService(sprt_repo)

        await service._monitor(running)  # pyright: ignore[reportPrivateUsage]

        assert self._final_status(sprt_repo) == SPRTStatus.FAILED

    @pytest.mark.asyncio
    async def test_silent_death_marks_failed(self, sprt_repo: MagicMock) -> None:
        """SIGKILL leaves no output at all."""
        running = self._running([], returncode=-9)
        service = SPRTService(sprt_repo)

        await service._monitor(running)  # pyright: ignore[reportPrivateUsage]

        assert self._final_status(sprt_repo) == SPRTStatus.FAILED

    @pytest.mark.asyncio
    async def test_silent_death_after_cancel_marks_cancelled(self, sprt_repo: MagicMock) -> None:
        """A cancelled run that dies before emitting ``interrupted`` is still a cancel."""
        running = self._running([], returncode=-15)
        running.cancel_requested = True
        service = SPRTService(sprt_repo)

        await service._monitor(running)  # pyright: ignore[reportPrivateUsage]

        assert self._final_status(sprt_repo) == SPRTStatus.CANCELLED

    @pytest.mark.asyncio
    async def test_nonfatal_error_does_not_end_the_test(self, sprt_repo: MagicMock) -> None:
        """``error`` is per-game and non-fatal at 2 of its 4 runner call sites.

        A single dead worker must not mark the whole test FAILED — the runner
        carries on and can still reach a decision.
        """
        running = self._running(
            [
                _json_line(type="error", message="Worker for game g1 died unexpectedly (pid=7)"),
                _json_line(type="progress", wins=5, losses=3, draws=2, llr=1.0, games_total=10),
                _json_line(type="complete", result="H1", total_games=10, llr=3.0),
            ]
        )
        service = SPRTService(sprt_repo)

        await service._monitor(running)  # pyright: ignore[reportPrivateUsage]

        assert self._final_status(sprt_repo) == SPRTStatus.COMPLETED

    @pytest.mark.asyncio
    async def test_broadcasts_test_finished_to_subscribers(self, sprt_repo: MagicMock) -> None:
        """Without a terminal message the WS handler's queue.get() blocks forever."""
        running = self._running([_json_line(type="error", message="boom")], returncode=1)
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        running.subscribers.append(queue)
        service = SPRTService(sprt_repo)

        await service._monitor(running)  # pyright: ignore[reportPrivateUsage]

        assert queue.get_nowait()["type"] == "error"
        finished = queue.get_nowait()
        assert finished["type"] == "test_finished"
        assert finished["status"] == "failed"

    @pytest.mark.asyncio
    async def test_removes_test_from_running(self, sprt_repo: MagicMock) -> None:
        running = self._running([], returncode=1)
        service = SPRTService(sprt_repo)
        service._running["test-1"] = running  # pyright: ignore[reportPrivateUsage]

        await service._monitor(running)  # pyright: ignore[reportPrivateUsage]

        assert service.running_tests == []


class TestSPRTServiceCancelFlag:
    """Tests that a deliberate cancel is distinguishable from a crash."""

    @pytest.mark.asyncio
    async def test_cancel_test_records_the_request(self) -> None:
        process = MagicMock()
        process.send_signal = MagicMock()
        running = _RunningTest(test_id="test-1", process=process)
        service = SPRTService(MagicMock())
        service._running["test-1"] = running  # pyright: ignore[reportPrivateUsage]

        assert await service.cancel_test("test-1") is True
        assert running.cancel_requested is True

    @pytest.mark.asyncio
    async def test_failed_signal_does_not_record_a_cancel(self) -> None:
        process = MagicMock()
        process.send_signal = MagicMock(side_effect=ProcessLookupError)
        running = _RunningTest(test_id="test-1", process=process)
        service = SPRTService(MagicMock())
        service._running["test-1"] = running  # pyright: ignore[reportPrivateUsage]

        assert await service.cancel_test("test-1") is False
        assert running.cancel_requested is False


class TestSPRTServiceRunnerCommand:
    """The command ``start_test`` starts the runner with."""

    @pytest.mark.asyncio
    # create_app always gives the service a data directory, and a test names
    # a book only when the user picks one: each adds arguments of its own.
    @pytest.mark.parametrize(
        "book", [pytest.param(None, id="no-book"), pytest.param("books/test.epd", id="a-book")]
    )
    @pytest.mark.parametrize(
        "with_data_dir",
        [pytest.param(False, id="no-data-dir"), pytest.param(True, id="a-data-dir")],
    )
    async def test_starts_the_runner_from_the_repo_root_isolated_before_m(
        self, tmp_path: Path, with_data_dir: bool, book: str | None
    ) -> None:
        """``-I`` keeps the repository root, the working directory, off the runner's import path.

        ``-m`` puts the working directory first on it, and a ``PYTHONPATH``
        such as ``.`` could put it back, so a module there named like one the
        runner imports, such as a ``sprt_runner.py`` or a
        ``shared/__init__.py``, could be imported in its place. ``-I`` is
        ``-E -P -s``: no ``-m`` prepend, and no ``PYTHON*`` variables. Options
        after ``-m sprt_runner`` go to the runner, not to Python, so ``-I``
        must come before ``-m``.
        """
        repo_root = tmp_path / "repo"
        service = SPRTService(
            MagicMock(),
            runner_python="/runner/bin/python",
            repo_root=repo_root,
            data_dir=tmp_path / "data" if with_data_dir else None,
        )

        with (
            patch("asyncio.create_subprocess_exec", new_callable=AsyncMock) as mock_exec,
            patch("asyncio.create_task") as mock_create_task,
        ):
            await service.start_test("engine_a", "engine_b", "movetime=100", book_path=book)
            # The mocked create_task never runs the monitor and the drain;
            # close them so they aren't reported as never awaited.
            for task_call in mock_create_task.call_args_list:
                task_call.args[0].close()

        argv = mock_exec.call_args.args
        assert argv[:5] == ("/runner/bin/python", "-I", "-m", "sprt_runner", "run")
        assert mock_exec.call_args.kwargs["cwd"] == str(repo_root)
        # The runner inherits the backend's environment, PYTHON* variables
        # included, for the engines and builds it starts.
        assert "env" not in mock_exec.call_args.kwargs
        assert ("--output-dir" in argv, "--book" in argv) == (with_data_dir, book is not None)


class TestSPRTServiceStderr:
    """Tests for SPRT service stderr draining."""

    @pytest.mark.asyncio
    async def test_drain_stderr_logs_output(self) -> None:
        """_drain_stderr reads and logs stderr lines without hanging."""
        stderr_lines = [b"warning: something\n", b"debug info\n", b""]
        stderr_mock = MagicMock()
        stderr_mock.readline = AsyncMock(side_effect=stderr_lines)

        process = MagicMock()
        process.stderr = stderr_mock

        running = _RunningTest(test_id="test-1", process=process)
        service = SPRTService(MagicMock())

        await service._drain_stderr(running)  # pyright: ignore[reportPrivateUsage]

        assert stderr_mock.readline.call_count == 3

    @pytest.mark.asyncio
    async def test_drain_stderr_handles_empty_stream(self) -> None:
        """_drain_stderr handles immediate EOF gracefully."""
        stderr_mock = MagicMock()
        stderr_mock.readline = AsyncMock(return_value=b"")

        process = MagicMock()
        process.stderr = stderr_mock

        running = _RunningTest(test_id="test-2", process=process)
        service = SPRTService(MagicMock())

        await service._drain_stderr(running)  # pyright: ignore[reportPrivateUsage]

        stderr_mock.readline.assert_called_once()

    @pytest.mark.asyncio
    async def test_start_test_spawns_stderr_drain_task(self) -> None:
        """start_test creates a background task to drain stderr."""
        repo = MagicMock()
        repo.save_sprt_test = MagicMock()
        service = SPRTService(repo)

        mock_process = MagicMock()
        mock_process.pid = 42
        mock_process.stdout = MagicMock()
        mock_process.stderr = MagicMock()

        with (
            patch("asyncio.create_subprocess_exec", new_callable=AsyncMock) as mock_exec,
            patch("asyncio.create_task") as mock_create_task,
        ):
            mock_exec.return_value = mock_process
            await service.start_test(
                engine_a="engine_a",
                engine_b="engine_b",
                time_control_str="movetime=100",
                elo0=0.0,
                elo1=5.0,
            )

            # Two tasks should be created: _monitor and _drain_stderr
            assert mock_create_task.call_count == 2
            coroutines = [call.args[0] for call in mock_create_task.call_args_list]
            coroutine_names = [coroutine.cr_code.co_qualname for coroutine in coroutines]
            assert "SPRTService._monitor" in coroutine_names
            assert "SPRTService._drain_stderr" in coroutine_names
            # The mocked create_task never runs them; close them so they
            # aren't reported as never awaited.
            for coroutine in coroutines:
                coroutine.close()


_RELAY_LOGGER = "backend.services.sprt_service.runner"
_SERVICE_LOGGER = "backend.services.sprt_service"
_TEST_ID = "test-7"


def _log_line(level: str, message: str, *, name: str = "sprt_runner.runner") -> str:
    """One line of the runner's log, in the format its ``basicConfig`` sets."""
    return f"2026-12-04 00:42:44,251 {level} {name}: {message}"


def _closed_stderr(*lines: str | bytes, limit: int = 2**16) -> asyncio.StreamReader:
    """A stderr pipe the runner wrote *lines* to, then closed.

    The reader binds to the running event loop, so build it inside a test.
    """
    stderr = asyncio.StreamReader(limit=limit)
    for line in lines:
        stderr.feed_data((line.encode() if isinstance(line, str) else line) + b"\n")
    stderr.feed_eof()
    return stderr


def _running_on(stderr: asyncio.StreamReader, *, test_id: str = _TEST_ID) -> _RunningTest:
    """A running test whose runner's stderr is *stderr*."""
    process = MagicMock()
    process.stderr = stderr
    return _RunningTest(test_id=test_id, process=process)


def _relayed(caplog: pytest.LogCaptureFixture) -> list[tuple[str, str]]:
    """Level name and runner line of each record relayed from ``_TEST_ID``'s runner."""
    prefix = f"SPRT test {_TEST_ID}: "
    relayed: list[tuple[str, str]] = []
    for record in caplog.records:
        if record.name == _RELAY_LOGGER:
            message = record.getMessage()
            assert message.startswith(prefix), message
            relayed.append((record.levelname, message.removeprefix(prefix)))
    return relayed


def _service_records(caplog: pytest.LogCaptureFixture, level: int) -> list[logging.LogRecord]:
    """The service's own records at *level*, as opposed to relayed runner lines."""
    return [r for r in caplog.records if r.name == _SERVICE_LOGGER and r.levelno == level]


class TestSPRTServiceStderrRelay:
    """The runner's stderr log reaches the backend's log, at the runner's own levels.

    The runner keeps paths, commands, build output and git's reasons off its
    JSON ``error`` lines, which reach the web UI, and logs them to stderr
    instead, so its stderr is where a failed run's reasons are.
    """

    @pytest.fixture(autouse=True)
    def _capture_relayed_lines(self, caplog: pytest.LogCaptureFixture) -> None:
        caplog.set_level(logging.DEBUG, logger=_RELAY_LOGGER)

    @pytest.mark.asyncio
    async def test_relays_each_line_at_the_level_its_prefix_names(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The runner logs at INFO and above, so those are the levels a prefix names."""
        levels = ["INFO", "WARNING", "ERROR", "CRITICAL"]
        lines = [_log_line(level, f"a {level.lower()} record") for level in levels]
        running = _running_on(_closed_stderr(*lines))

        await SPRTService(MagicMock())._drain_stderr(running)  # pyright: ignore[reportPrivateUsage]

        assert _relayed(caplog) == list(zip(levels, lines, strict=True))

    @pytest.mark.asyncio
    async def test_a_line_without_a_prefix_goes_at_the_level_before_it_but_at_least_warning(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The rest of an ERROR record stays at ERROR; after an INFO line, WARNING.

        Each of the runner's INFO records is a single line. A traceback keeps
        its indentation.
        """
        lines = [
            _log_line("ERROR", "Game g1 failed"),
            "Traceback (most recent call last):",
            '  File "game.py", line 12, in play',
            "RuntimeError: engine died",
            _log_line("INFO", "Game g2 started"),
            "    an indented continuation",
            _log_line("CRITICAL", "Stopping"),
            "    the rest of a critical record",
        ]
        running = _running_on(_closed_stderr(*lines))

        await SPRTService(MagicMock())._drain_stderr(running)  # pyright: ignore[reportPrivateUsage]

        assert _relayed(caplog) == [
            ("ERROR", lines[0]),
            ("ERROR", lines[1]),
            ("ERROR", lines[2]),
            ("ERROR", lines[3]),
            ("INFO", lines[4]),
            ("WARNING", lines[5]),
            ("CRITICAL", lines[6]),
            ("CRITICAL", lines[7]),
        ]

    @pytest.mark.asyncio
    async def test_a_traceback_after_an_info_line_goes_at_warning(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Such as a crash's, right after a game's engine started.

        With the runner's INFO lines shown only from WARNING, as the
        backend sets them up, the traceback still shows.
        """
        lines = [
            _log_line(
                "INFO", "Started engine process: /x/engines/w/run (pid=7)", name="shared.uci_client"
            ),
            "Traceback (most recent call last):",
            '  File "runner.py", line 640, in worker_entry',
            "BrokenPipeError: [Errno 32] Broken pipe",
        ]
        running = _running_on(_closed_stderr(*lines))

        await SPRTService(MagicMock())._drain_stderr(running)  # pyright: ignore[reportPrivateUsage]

        assert _relayed(caplog) == [
            ("INFO", lines[0]),
            ("WARNING", lines[1]),
            ("WARNING", lines[2]),
            ("WARNING", lines[3]),
        ]

    @pytest.mark.asyncio
    async def test_lines_before_any_prefix_go_at_warning(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Such as a crash's traceback, which the runner prints without a prefix."""
        lines = [
            "Traceback (most recent call last):",
            '  File "<frozen runpy>", line 198, in _run_module_as_main',
            "ImportError: cannot import name 'run'",
            _log_line("INFO", "Started"),
        ]
        running = _running_on(_closed_stderr(*lines))

        await SPRTService(MagicMock())._drain_stderr(running)  # pyright: ignore[reportPrivateUsage]

        assert _relayed(caplog) == [
            ("WARNING", lines[0]),
            ("WARNING", lines[1]),
            ("WARNING", lines[2]),
            ("INFO", lines[3]),
        ]

    @pytest.mark.asyncio
    async def test_relays_a_failed_build_entirely_at_error(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A failed build's record goes on with the build's stdout and stderr.

        A blank line in the build's output is skipped, and doesn't end the drain.
        """
        worktree = "sprt_runner.worktree"
        lines = [
            _log_line("INFO", "Building engine in /x/engines/w: make", name=worktree),
            _log_line("ERROR", "Engine build failed in /x/engines/w (exit 3): make", name=worktree),
            "stdout: cc -O2 -c search.c",
            "",
            "search.c:10:5: error: expected ';' after expression",
            "stderr: make: *** [Makefile:4: search.o] Error 3",
            _log_line("INFO", "Shutting down"),
        ]
        running = _running_on(_closed_stderr(*lines))

        await SPRTService(MagicMock())._drain_stderr(running)  # pyright: ignore[reportPrivateUsage]

        assert _relayed(caplog) == [
            ("INFO", lines[0]),
            ("ERROR", lines[1]),
            ("ERROR", lines[2]),
            ("ERROR", lines[4]),
            ("ERROR", lines[5]),
            ("INFO", lines[6]),
        ]

    @pytest.mark.asyncio
    async def test_a_line_like_a_debug_record_goes_on_with_the_record_before_it(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The runner logs at INFO and above, so such a line is other output.

        Such as a build tool's that prints logging's format. Read as a DEBUG
        record, it and the build's error after it would be dropped.
        """
        lines = [
            _log_line(
                "ERROR",
                "Engine build failed in /x/engines/w (exit 2): make",
                name="sprt_runner.worktree",
            ),
            _log_line("DEBUG", "probing compiler", name="buildtool"),
            "search.c:10:5: error: expected ';' after expression",
            "stderr: make: *** [Makefile:4: search.o] Error 2",
        ]
        running = _running_on(_closed_stderr(*lines))

        await SPRTService(MagicMock())._drain_stderr(running)  # pyright: ignore[reportPrivateUsage]

        assert _relayed(caplog) == [("ERROR", line) for line in lines]

    @pytest.mark.asyncio
    async def test_only_the_runners_own_prefix_starts_a_record(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Output that starts with a level, or quotes the runner's prefix, stays with its record.

        Read as an INFO record, the first would be hidden, as the backend
        shows the runner's log from WARNING.
        """
        lines = [
            _log_line("ERROR", "Engine build failed in /x/engines/w (exit 2): make"),
            "INFO build, assertions on",
            f"note: last good build logged {_log_line('INFO', 'Build succeeded')}",
        ]
        running = _running_on(_closed_stderr(*lines))

        await SPRTService(MagicMock())._drain_stderr(running)  # pyright: ignore[reportPrivateUsage]

        assert _relayed(caplog) == [("ERROR", line) for line in lines]

    @pytest.mark.asyncio
    async def test_each_relayed_record_names_its_test(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        service = SPRTService(MagicMock())
        first = _log_line("ERROR", "Engine build failed")
        second = _log_line("INFO", "Started")

        await service._drain_stderr(  # pyright: ignore[reportPrivateUsage]
            _running_on(_closed_stderr(first, "stderr: boom"), test_id="run-a")
        )
        await service._drain_stderr(  # pyright: ignore[reportPrivateUsage]
            _running_on(_closed_stderr(second), test_id="run-b")
        )

        assert [r.getMessage() for r in caplog.records if r.name == _RELAY_LOGGER] == [
            f"SPRT test run-a: {first}",
            "SPRT test run-a: stderr: boom",
            f"SPRT test run-b: {second}",
        ]

    @pytest.mark.asyncio
    async def test_reads_until_the_runner_closes_stderr(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        stderr = asyncio.StreamReader()
        drain = asyncio.create_task(
            SPRTService(MagicMock())._drain_stderr(_running_on(stderr))  # pyright: ignore[reportPrivateUsage]
        )
        first = _log_line("INFO", "Game g1 started")
        later = _log_line("INFO", "Game g1 finished")

        stderr.feed_data(f"{first}\n".encode())
        for _ in range(5):
            await asyncio.sleep(0)
        assert not drain.done()
        stderr.feed_data(f"{later}\n".encode())
        stderr.feed_eof()
        await asyncio.wait_for(drain, timeout=5)

        assert _relayed(caplog) == [("INFO", first), ("INFO", later)]

    @pytest.mark.asyncio
    async def test_undecodable_bytes_do_not_end_the_drain(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        head = _log_line("ERROR", "Engine build failed")
        stderr = _closed_stderr(head, b"stdout: bad \xff\xfe bytes", "stderr: after")

        await SPRTService(MagicMock())._drain_stderr(_running_on(stderr))  # pyright: ignore[reportPrivateUsage]

        assert _relayed(caplog) == [
            ("ERROR", head),
            ("ERROR", "stdout: bad \N{REPLACEMENT CHARACTER}\N{REPLACEMENT CHARACTER} bytes"),
            ("ERROR", "stderr: after"),
        ]
        assert stderr.at_eof()

    @pytest.mark.asyncio
    async def test_an_overlong_line_does_not_end_the_drain(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The reader drops a line longer than its limit; the drain says so and reads on."""
        head = _log_line("ERROR", "Build failed")
        stderr = _closed_stderr(head, "x" * 200, "stderr: after", limit=64)

        await SPRTService(MagicMock())._drain_stderr(_running_on(stderr))  # pyright: ignore[reportPrivateUsage]

        assert _relayed(caplog) == [
            ("ERROR", head),
            ("ERROR", "[dropped a line too long to read]"),
            ("ERROR", "stderr: after"),
        ]
        assert stderr.at_eof()

    @pytest.mark.asyncio
    async def test_a_failure_to_log_a_line_does_not_end_the_drain(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A filter or handler that raises is reported, and the drain reads on."""

        def _explode(record: logging.LogRecord) -> bool:
            if "explode" in record.getMessage():
                raise RuntimeError("broken filter")
            return True

        relay_logger = logging.getLogger(_RELAY_LOGGER)
        stderr = _closed_stderr(_log_line("ERROR", "explode"), "stderr: after")
        relay_logger.addFilter(_explode)
        try:
            await SPRTService(MagicMock())._drain_stderr(_running_on(stderr))  # pyright: ignore[reportPrivateUsage]
        finally:
            relay_logger.removeFilter(_explode)

        assert _relayed(caplog) == [("ERROR", "stderr: after")]
        assert stderr.at_eof()
        (report,) = _service_records(caplog, logging.ERROR)
        assert _TEST_ID in report.getMessage()
        assert report.exc_info is not None

    @pytest.mark.asyncio
    async def test_a_failure_to_report_a_logging_failure_does_not_end_the_drain(self) -> None:
        """Logging can be broken for the service's own records as well."""

        def _explode(record: logging.LogRecord) -> bool:
            raise RuntimeError("broken filter")

        broken = [logging.getLogger(_RELAY_LOGGER), logging.getLogger(_SERVICE_LOGGER)]
        stderr = _closed_stderr(_log_line("ERROR", "Engine build failed"), "stderr: after")
        for broken_logger in broken:
            broken_logger.addFilter(_explode)
        try:
            await SPRTService(MagicMock())._drain_stderr(_running_on(stderr))  # pyright: ignore[reportPrivateUsage]
        finally:
            for broken_logger in broken:
                broken_logger.removeFilter(_explode)

        assert stderr.at_eof()

    @pytest.mark.asyncio
    async def test_a_failed_read_ends_the_drain_with_a_warning(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The drain stops at a failed read and says the log is lost.

        A reader raises a failed read's error again on every later read, so
        reading on would spin. This one fails the test instead.
        """
        stderr = MagicMock()
        stderr.readline = AsyncMock(
            side_effect=[
                OSError(5, "Input/output error"),
                AssertionError("read on after a failed read"),
            ]
        )

        await SPRTService(MagicMock())._drain_stderr(_running_on(stderr))  # pyright: ignore[reportPrivateUsage]

        assert stderr.readline.await_count == 1
        (warning,) = _service_records(caplog, logging.WARNING)
        assert warning.getMessage() == (
            f"Lost SPRT test {_TEST_ID}'s runner log: [Errno 5] Input/output error"
        )
