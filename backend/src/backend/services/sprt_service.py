"""SPRT test service — launches and monitors SPRT runner subprocesses.

Invokes the SPRT runner as a CLI subprocess via
``asyncio.create_subprocess_exec``, consumes its JSON-lines stdout,
and updates the test repository. Its stderr log is relayed to the
backend's log. Never imports SPRT runner internals.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import signal
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from shared.storage.models import SPRTOutcome, SPRTStatus, SPRTTest, SPRTTestFilter
from shared.storage.repository import SPRTTestRepository

from backend.converters import time_control_from_string

logger = logging.getLogger(__name__)
# The logger the runner's stderr log is relayed to, line by line. It is one
# of its own so the runner's lines stand apart from the service's records,
# and a logging config can set its level separately.
RUNNER_LOGGER_NAME = f"{__name__}.runner"
_runner_logger = logging.getLogger(RUNNER_LOGGER_NAME)

# The runner logs with "%(asctime)s %(levelname)s %(name)s: %(message)s" and
# logging's default time format. A record's later lines have no prefix. It
# logs at INFO and above, so a line in that format at DEBUG is other output,
# such as a build tool's, and goes on with the record before it.
_RUNNER_LOG_PREFIX = re.compile(
    r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3} (INFO|WARNING|ERROR|CRITICAL) "
)
# Relayed in place of what the stderr reader drops when a line outruns its
# limit: the whole line, or the part it has buffered, the rest following as a
# line of its own.
_DROPPED_LINE = b"[dropped a line too long to read]"


def _runner_log_level(line: str, previous: int) -> int:
    """Return the level to relay a line of the runner's log at.

    Args:
        line: A line of the runner's stderr.
        previous: The level the line before it was relayed at.

    Returns:
        The level the line's prefix names. A line without one goes on
        with the record before it, at *previous* but at least WARNING:
        each of the runner's INFO records is a single line, so what
        follows one, such as a crash's traceback, is unexpected.
    """
    prefix = _RUNNER_LOG_PREFIX.match(line)
    if prefix is None:
        return max(previous, logging.WARNING)
    return logging.getLevelNamesMapping()[prefix.group(1)]


@dataclass
class SPRTProgress:
    """Latest progress snapshot for a running SPRT test.

    Attributes:
        wins: Wins for engine_a.
        losses: Losses for engine_a.
        draws: Number of drawn games.
        llr: Current log-likelihood ratio.
        lower_bound: Lower SPRT boundary.
        upper_bound: Upper SPRT boundary.
        games_total: Total games played.
    """

    wins: int = 0
    losses: int = 0
    draws: int = 0
    llr: float = 0.0
    lower_bound: float | None = None
    upper_bound: float | None = None
    games_total: int = 0


@dataclass
class _RunningTest:
    """Internal tracker for a running SPRT subprocess.

    Attributes:
        test_id: SPRT test identifier.
        process: The subprocess handle.
        progress: Latest progress snapshot.
        subscribers: WebSocket queues awaiting updates.
        monitor_task: Background task reading stdout JSON-lines.
        stderr_task: Background task draining stderr.
        cancel_requested: Whether we signalled this run to stop. Lets
            :meth:`SPRTService._monitor` tell a deliberate cancel from a
            crash even when the runner dies before saying anything.
    """

    test_id: str
    process: asyncio.subprocess.Process
    progress: SPRTProgress = field(default_factory=SPRTProgress)
    subscribers: list[asyncio.Queue[dict[str, Any]]] = field(
        default_factory=list[asyncio.Queue[dict[str, Any]]]
    )
    monitor_task: asyncio.Task[None] | None = None
    stderr_task: asyncio.Task[None] | None = None
    cancel_requested: bool = False


class SPRTService:
    """Service for managing SPRT test subprocesses.

    Launches the SPRT runner CLI, reads JSON-lines from its stdout, and
    updates the test repository as results arrive.
    """

    def __init__(
        self,
        test_repo: SPRTTestRepository,
        *,
        runner_python: str = "python",
        repo_root: Path | None = None,
        data_dir: Path | None = None,
    ) -> None:
        """Initialise the service.

        Args:
            test_repo: Repository for persisting test metadata.
            runner_python: Path to the Python interpreter in the
                sprt-runner virtualenv (e.g.
                ``"sprt-runner/.venv/bin/python"``).
            repo_root: Root of the repository for resolving paths.
            data_dir: Root data directory. When set, game files are
                written to ``data_dir/sprt-tests/{test_id}/games/``.
        """
        self._test_repo = test_repo
        self._runner_python = runner_python
        self._repo_root = repo_root or Path.cwd()
        self._data_dir = data_dir
        self._running: dict[str, _RunningTest] = {}

    @property
    def running_tests(self) -> list[str]:
        """IDs of currently running SPRT tests."""
        return list(self._running.keys())

    async def start_test(
        self,
        engine_a: str,
        engine_b: str,
        time_control_str: str,
        *,
        elo0: float = 0.0,
        elo1: float = 5.0,
        alpha: float = 0.05,
        beta: float = 0.05,
        book_path: str | None = None,
        concurrency: int = 1,
    ) -> str:
        """Start a new SPRT test as a background subprocess.

        Runs ``-I -m sprt_runner run`` with the runner's interpreter, in the
        repository root. ``-m`` alone would put that directory first on the
        runner's import path, ahead of its own packages, and a ``PYTHONPATH``
        holding ``.`` or an empty entry would put it back. So a module there
        named like one the runner imports, such as a ``sprt_runner.py`` or a
        ``shared/__init__.py``, could be imported in its place, even one git
        ignores. ``-I`` is ``-E -P -s``: the runner's interpreter ignores
        ``PYTHON*`` variables, ``PYTHONPATH`` included, and doesn't put the
        root on its path. Those variables stay in the environment that the
        engines and builds it starts inherit.

        Args:
            engine_a: First engine identifier.
            engine_b: Second engine identifier.
            time_control_str: Time control string (e.g. ``"movetime=1000"``).
            elo0: Null-hypothesis Elo bound.
            elo1: Alternative-hypothesis Elo bound.
            alpha: Type-I error rate.
            beta: Type-II error rate.
            book_path: Path to opening book, or ``None``.
            concurrency: Number of concurrent workers.

        Returns:
            The new test ID.
        """
        test_id = str(uuid.uuid4())
        tc = time_control_from_string(time_control_str)

        test = SPRTTest(
            id=test_id,
            engine_a=engine_a,
            engine_b=engine_b,
            time_control=tc,
            elo0=elo0,
            elo1=elo1,
            alpha=alpha,
            beta=beta,
            created_at=datetime.now(UTC),
            status=SPRTStatus.RUNNING,
        )
        self._test_repo.save_sprt_test(test)

        cmd = [
            self._runner_python,
            "-I",  # isolated: no root on the import path, no PYTHON* variables
            "-m",
            "sprt_runner",
            "run",
            "--base",
            engine_a,
            "--test",
            engine_b,
            "--tc",
            time_control_str,
            "--elo0",
            str(elo0),
            "--elo1",
            str(elo1),
            "--alpha",
            str(alpha),
            "--beta",
            str(beta),
            "--concurrency",
            str(concurrency),
        ]
        if book_path is not None:
            cmd.extend(["--book", book_path])
        if self._data_dir is not None:
            games_dir = self._data_dir / "sprt-tests" / test_id / "games"
            cmd.extend(["--output-dir", str(games_dir)])
            cmd.extend(["--test-id", test_id])

        process = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(self._repo_root),
        )

        running = _RunningTest(test_id=test_id, process=process)
        self._running[test_id] = running

        running.monitor_task = asyncio.create_task(self._monitor(running))
        running.stderr_task = asyncio.create_task(self._drain_stderr(running))

        logger.info("Started SPRT test %s (pid=%s)", test_id, process.pid)
        return test_id

    def get_progress(self, test_id: str) -> SPRTProgress | None:
        """Get latest progress for a running test.

        Args:
            test_id: The SPRT test identifier.

        Returns:
            Latest progress, or ``None`` if the test is not running.
        """
        running = self._running.get(test_id)
        if running is None:
            return None
        return running.progress

    def subscribe(self, test_id: str) -> asyncio.Queue[dict[str, Any]] | None:
        """Subscribe to live progress updates for a test.

        Args:
            test_id: The SPRT test identifier.

        Returns:
            An asyncio Queue that receives JSON messages, or ``None``
            if the test is not running.
        """
        running = self._running.get(test_id)
        if running is None:
            return None
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        running.subscribers.append(queue)
        return queue

    def unsubscribe(self, test_id: str, queue: asyncio.Queue[dict[str, Any]]) -> None:
        """Remove a subscriber queue.

        Args:
            test_id: The SPRT test identifier.
            queue: The queue to remove.
        """
        running = self._running.get(test_id)
        if running is not None and queue in running.subscribers:
            running.subscribers.remove(queue)

    async def cancel_test(self, test_id: str) -> bool:
        """Send SIGTERM to the runner subprocess for graceful cancellation.

        Args:
            test_id: The SPRT test identifier.

        Returns:
            ``True`` if the signal was sent, ``False`` if the test was
            not found or already finished.
        """
        running = self._running.get(test_id)
        if running is None:
            return False

        try:
            running.process.send_signal(signal.SIGTERM)
            running.cancel_requested = True
            logger.info("Sent SIGTERM to SPRT test %s", test_id)
            return True
        except ProcessLookupError:
            logger.warning("SPRT test %s process already gone", test_id)
            return False

    async def recover_on_startup(self) -> int:
        """Mark any ``RUNNING`` tests as ``CANCELLED`` on startup.

        When the backend restarts, subprocess handles are lost, so any
        tests still marked as running cannot be resumed.

        Returns:
            Number of tests marked as cancelled.
        """
        running_tests = self._test_repo.list_sprt_tests(SPRTTestFilter(status=SPRTStatus.RUNNING))
        count = 0
        for test in running_tests:
            updated = SPRTTest(
                id=test.id,
                engine_a=test.engine_a,
                engine_b=test.engine_b,
                time_control=test.time_control,
                elo0=test.elo0,
                elo1=test.elo1,
                alpha=test.alpha,
                beta=test.beta,
                created_at=test.created_at,
                status=SPRTStatus.CANCELLED,
                wins=test.wins,
                losses=test.losses,
                draws=test.draws,
                llr=test.llr,
                result=test.result,
                completed_at=datetime.now(UTC),
            )
            self._test_repo.update_sprt_results(updated)
            count += 1
            logger.info("Marked stale SPRT test %s as cancelled", test.id)

        return count

    async def shutdown(self) -> None:
        """Terminate all running SPRT subprocesses."""
        for running in list(self._running.values()):
            running.cancel_requested = True
            try:
                running.process.terminate()
                await asyncio.wait_for(running.process.wait(), timeout=5.0)
            except (ProcessLookupError, asyncio.TimeoutError):
                running.process.kill()
            logger.info("Terminated SPRT test %s", running.test_id)
        self._running.clear()

    # -- internal ---------------------------------------------------------

    async def _monitor(self, running: _RunningTest) -> None:
        """Read JSON-lines from the subprocess stdout and dispatch updates.

        The runner emits ``complete`` only when SPRT reaches a decision, and
        ``interrupted`` only on SIGINT/SIGTERM. Every other way it can stop —
        a fail-fast startup error, a fatal error (which exits 1), a SIGKILL —
        produces no terminal message at all, so the terminal status is decided
        from process exit rather than from the stream.

        ``error`` deliberately does not end the test: the runner emits one per
        dead worker and per failed game and then carries on, so treating it as
        terminal would fail tests that go on to reach a decision.
        """
        assert running.process.stdout is not None

        final_status: SPRTStatus | None = None

        try:
            while True:
                raw = await running.process.stdout.readline()
                if not raw:
                    break

                line = raw.decode().strip()
                if not line:
                    continue

                try:
                    msg: dict[str, Any] = json.loads(line)
                except json.JSONDecodeError:
                    logger.warning("Non-JSON line from SPRT runner: %s", line)
                    continue

                msg_type = msg.get("type", "")

                if msg_type == "progress":
                    running.progress = SPRTProgress(
                        wins=msg.get("wins", 0),
                        losses=msg.get("losses", 0),
                        draws=msg.get("draws", 0),
                        llr=msg.get("llr", 0.0),
                        lower_bound=msg.get("lower_bound"),
                        upper_bound=msg.get("upper_bound"),
                        games_total=msg.get("games_total", 0),
                    )
                    self._update_test_from_progress(running)

                elif msg_type == "complete":
                    final_status = SPRTStatus.COMPLETED
                    self._finalise_test(running, final_status, msg.get("result", ""))

                elif msg_type == "interrupted":
                    final_status = SPRTStatus.CANCELLED
                    self._finalise_test(running, final_status)

                # Broadcast to subscribers
                for queue in running.subscribers:
                    await queue.put(msg)

        except Exception:
            logger.exception("Error monitoring SPRT test %s", running.test_id)
        finally:
            await running.process.wait()
            self._running.pop(running.test_id, None)

            if final_status is None:
                final_status = (
                    SPRTStatus.CANCELLED if running.cancel_requested else SPRTStatus.FAILED
                )
                logger.warning(
                    "SPRT test %s ended without a terminal message (exit=%s); marking %s",
                    running.test_id,
                    running.process.returncode,
                    final_status.value,
                )
                self._finalise_test(running, final_status)

            # Subscribers block on an empty queue, so the WebSocket handler
            # needs an explicit end-of-stream to close on.
            for queue in running.subscribers:
                queue.put_nowait({"type": "test_finished", "status": final_status.value})

    async def _drain_stderr(self, running: _RunningTest) -> None:
        """Relay the runner's stderr log to the backend's log, reading to EOF.

        The runner logs paths, commands, build output and git's reasons
        here rather than on its JSON ``error`` lines, which reach the web
        UI. Each line goes to the :data:`RUNNER_LOGGER_NAME` logger at the
        level its prefix names, INFO or above. A line without one goes on
        with the record before it, at that level but at least WARNING: the
        rest of a failed build's ERROR record stays at ERROR, and a crash's
        traceback after an INFO line goes at WARNING. The runner doesn't log
        at DEBUG, so a line in its format at DEBUG is other output and has
        no prefix here.

        When the backend sets logging up, that logger shows WARNING and
        above, so the runner's INFO lines are relayed but not shown.

        Reading on to EOF keeps the pipe from filling up and blocking the
        runner, so neither an undecodable byte, an overlong line nor a
        failure to log a line ends the drain. Only a failed read does, as
        the pipe can't be read on after one.
        """
        assert running.process.stderr is not None
        stderr = running.process.stderr
        level = logging.WARNING

        while True:
            try:
                raw = await stderr.readline()
            except ValueError:
                # The reader drops a line longer than its limit, and reads on.
                raw = _DROPPED_LINE
            except OSError as exc:
                logger.warning("Lost SPRT test %s's runner log: %s", running.test_id, exc)
                return
            if not raw:
                return

            line = raw.decode(errors="replace").rstrip()
            if not line:
                continue
            level = _runner_log_level(line, level)
            try:
                _runner_logger.log(level, "SPRT test %s: %s", running.test_id, line)
            except Exception:
                # Logging itself failed, so reporting that may fail too.
                with contextlib.suppress(Exception):
                    logger.exception(
                        "Couldn't log a line of SPRT test %s's runner log", running.test_id
                    )

    def _update_test_from_progress(self, running: _RunningTest) -> None:
        """Persist progress to the test repository."""
        test = self._test_repo.get_sprt_test(running.test_id)
        if test is None:
            return

        updated = SPRTTest(
            id=test.id,
            engine_a=test.engine_a,
            engine_b=test.engine_b,
            time_control=test.time_control,
            elo0=test.elo0,
            elo1=test.elo1,
            alpha=test.alpha,
            beta=test.beta,
            created_at=test.created_at,
            status=SPRTStatus.RUNNING,
            wins=running.progress.wins,
            losses=running.progress.losses,
            draws=running.progress.draws,
            llr=running.progress.llr,
        )
        try:
            self._test_repo.update_sprt_results(updated)
        except KeyError:
            logger.warning("Test %s not found during progress update", running.test_id)

    def _finalise_test(
        self, running: _RunningTest, status: SPRTStatus, result_str: str = ""
    ) -> None:
        """Write a terminal *status* for a test to the repository.

        Args:
            running: The test whose run has ended.
            status: Terminal status to persist.
            result_str: SPRT outcome from a ``complete`` message, if any.
                Only ``complete`` carries one; every other terminal path
                leaves ``result`` null.
        """
        test = self._test_repo.get_sprt_test(running.test_id)
        if test is None:
            return

        outcome: SPRTOutcome | None = None
        if result_str in ("H0", "H1"):
            outcome = SPRTOutcome(result_str)

        updated = SPRTTest(
            id=test.id,
            engine_a=test.engine_a,
            engine_b=test.engine_b,
            time_control=test.time_control,
            elo0=test.elo0,
            elo1=test.elo1,
            alpha=test.alpha,
            beta=test.beta,
            created_at=test.created_at,
            status=status,
            wins=running.progress.wins,
            losses=running.progress.losses,
            draws=running.progress.draws,
            llr=running.progress.llr,
            result=outcome,
            completed_at=datetime.now(UTC),
        )
        try:
            self._test_repo.update_sprt_results(updated)
        except KeyError:
            logger.warning("Test %s not found during finalisation", running.test_id)
