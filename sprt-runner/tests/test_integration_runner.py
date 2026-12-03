"""Integration tests for the SPRT runner with real engine subprocesses.

Exercises the complete test orchestration loop:
``runner.py`` → ``game.py`` → ``UCIClient`` → engine subprocess.

Uses ``random-engine`` vs itself with very wide SPRT bounds so tests
terminate quickly (2-4 games). Marked with ``@pytest.mark.integration``
so unit-test runs can skip them.

The ``random-engine`` tests skip automatically if its venv is not built. The
real-time clock tests use the scripted engine in ``scripted_uci_engine.py``,
which runs on this venv's interpreter and needs no build.
"""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import hashlib
import itertools
import json
import multiprocessing
import os
import re
import select
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import IO, cast

import chess
import pytest
from shared.storage.models import GameResult
from shared.time_control import (
    DepthTimeControl,
    FixedTimeControl,
    IncrementTimeControl,
    TimeControl,
)
from shared.uci_client import UCIClient
from sprt_runner.adjudication import AdjudicationConfig
from sprt_runner.game import GameConfig, TerminationReason, play_game
from sprt_runner.openings import load_openings, shuffle_openings
from sprt_runner.runner import (
    DEFAULT_BOOK,
    RunConfig,
    WorkerTask,
    _play_single_game,  # type: ignore[reportPrivateUsage]
    run_sprt,
)
from sprt_runner.worktree import REPOSITORY_VARIABLES

pytestmark = pytest.mark.integration

# Repo root — two levels up from this test file.
_REPO_ROOT = Path(__file__).resolve().parents[2]

# The refs a worktree has of its own, which go with it.
_OWN_REFS = ("refs/worktree/", "refs/bisect/", "refs/rewritten/")


def _add_initial_position_book(root: Path) -> None:
    """Give a temporary repo root the book the CLI plays without ``--book``: the initial position.

    Runs from these roots then play every game from the initial position, as
    they did before the CLI had a default book (#12). Some of their tests
    rely on every game being the same, which the real book, shuffled for
    each run, would vary from run to run.
    """
    book = root / DEFAULT_BOOK
    book.parent.mkdir(parents=True, exist_ok=True)
    book.write_text(f"{chess.STARTING_FEN}\n")


def _parse_json_lines(raw: str) -> list[dict[str, object]]:
    """Parse newline-delimited JSON output into a list of dicts."""
    messages: list[dict[str, object]] = []
    for line in raw.splitlines():
        stripped = line.strip()
        if stripped:
            messages.append(json.loads(stripped))
    return messages


@pytest.fixture
def sprt_repo_root(tmp_path: Path) -> Path:
    """Create a temporary repo root with engines.json pointing at the pre-built engine.

    The real ``engines.json`` rebuilds the engine's venv on every run, which
    would replace the repo's own venv under every test that uses it. This
    fixture creates a lightweight directory structure with ``build: null``
    and symlinks the real engine directory so ``resolve_engine_path`` can
    locate the engine without rebuilding.
    """
    # Write engines.json without a build step
    engines_json = tmp_path / "engines.json"
    engines_json.write_text(
        json.dumps(
            [
                {
                    "id": "random-engine",
                    "name": "Random Engine",
                    "dir": "engines/random-engine",
                    "build": None,
                    "run": ".venv/bin/python -m random_engine",
                }
            ]
        )
    )

    # Symlink the engine directory so the run command resolves correctly
    engines_dir = tmp_path / "engines"
    engines_dir.mkdir()
    (engines_dir / "random-engine").symlink_to(
        _REPO_ROOT / "engines" / "random-engine",
        target_is_directory=True,
    )

    return tmp_path


class TestSPRTRunnerIntegration:
    """End-to-end SPRT runner tests with real engine subprocesses."""

    @pytest.mark.asyncio
    async def test_abbreviated_sprt_completes(
        self,
        random_engine_command: str,  # triggers skip if venv absent
        sprt_repo_root: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Run a short SPRT test and verify it reaches a statistical decision.

        Uses very wide bounds (elo0=-200, elo1=200) so the test converges
        in only 2-4 games. Verifies:
        - Real engine subprocesses are spawned and UCI handshake completes
        - Games are played to completion with legal moves
        - SPRT statistics accumulate correctly (wins + draws + losses = total)
        - Test terminates with H0 or H1 decision
        """
        config = RunConfig(
            base="random-engine",
            test="random-engine",
            time_control=FixedTimeControl(movetime_ms=100),
            elo0=-200.0,
            elo1=200.0,
            concurrency=1,
            adjudication=AdjudicationConfig(
                # Disable adjudication — let games end naturally
                win_consecutive_moves=0,
                draw_consecutive_moves=0,
            ),
            repo_root=sprt_repo_root,
        )

        await run_sprt(config)

        captured = capsys.readouterr()
        messages = _parse_json_lines(captured.out)

        # --- Must have at least one game_result and one complete message ---
        game_results = [m for m in messages if m["type"] == "game_result"]
        progress_msgs = [m for m in messages if m["type"] == "progress"]
        complete_msgs = [m for m in messages if m["type"] == "complete"]
        error_msgs = [m for m in messages if m["type"] == "error"]

        assert len(error_msgs) == 0, f"Unexpected errors: {error_msgs}"
        assert len(game_results) >= 1, "Expected at least one game result"
        assert len(complete_msgs) == 1, "Expected exactly one complete message"

        # --- Verify game results have correct structure ---
        for gr in game_results:
            assert gr["result"] in ("1-0", "0-1", "1/2-1/2")
            assert isinstance(gr["move_count"], int)
            assert gr["move_count"] > 0
            assert gr["termination"] in (
                "checkmate",
                "stalemate",
                "draw_rule",
                "adjudication",
                "timeout",
                "max_moves",
            )

        # --- Verify SPRT statistics accumulate correctly ---
        final_progress = progress_msgs[-1]
        wins = final_progress["wins"]
        losses = final_progress["losses"]
        draws = final_progress["draws"]
        total = final_progress["games_total"]
        assert isinstance(wins, int)
        assert isinstance(losses, int)
        assert isinstance(draws, int)
        assert isinstance(total, int)
        assert wins + losses + draws == total
        assert total == len(game_results)
        assert total >= 1

        # --- Verify SPRT decision ---
        complete = complete_msgs[0]
        assert complete["result"] in ("H0", "H1")
        assert isinstance(complete["total_games"], int)
        assert complete["total_games"] == total
        assert isinstance(complete["llr"], (int, float))

    @pytest.mark.asyncio
    async def test_sprt_with_opening_book(
        self,
        random_engine_command: str,  # triggers skip if venv absent
        sprt_repo_root: Path,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Run SPRT with a small EPD opening book and verify it works.

        Verifies that opening book loading and position setup work correctly
        with real engine subprocesses.
        """
        # Create a small EPD file with 2 positions
        book_path = tmp_path / "openings.epd"
        book_path.write_text(
            # Sicilian Defense and French Defense
            "rnbqkbnr/pp1ppppp/8/2p5/4P3/8/PPPP1PPP/RNBQKBNR w KQkq c6 0 2\n"
            "rnbqkbnr/pppp1ppp/4p3/8/4P3/8/PPPP1PPP/RNBQKBNR w KQkq - 0 2\n"
        )

        config = RunConfig(
            base="random-engine",
            test="random-engine",
            time_control=FixedTimeControl(movetime_ms=100),
            elo0=-200.0,
            elo1=200.0,
            concurrency=1,
            book_path=book_path,
            adjudication=AdjudicationConfig(
                win_consecutive_moves=0,
                draw_consecutive_moves=0,
            ),
            repo_root=sprt_repo_root,
        )

        await run_sprt(config)

        captured = capsys.readouterr()
        messages = _parse_json_lines(captured.out)

        game_results = [m for m in messages if m["type"] == "game_result"]
        complete_msgs = [m for m in messages if m["type"] == "complete"]
        error_msgs = [m for m in messages if m["type"] == "error"]

        assert len(error_msgs) == 0, f"Unexpected errors: {error_msgs}"
        assert len(game_results) >= 1
        assert len(complete_msgs) == 1
        assert complete_msgs[0]["result"] in ("H0", "H1")


_SCRIPTED_ENGINE = Path(__file__).with_name("scripted_uci_engine.py")
_NO_ADJUDICATION = AdjudicationConfig(win_consecutive_moves=0, draw_consecutive_moves=0)


def _scripted_engine_client(*engine_args: str) -> UCIClient:
    """Build a client for the scripted engine with a 50 ms default timeout.

    That is far below the scripted search time, so a ``go`` falling back to the
    default would forfeit the first move.
    """
    command = shlex.join([sys.executable, str(_SCRIPTED_ENGINE), *engine_args])
    return UCIClient(command, default_timeout=0.05)


def _logged_clock(go_line: str, name: str) -> int:
    """Read one clock value from a logged ``go`` line."""
    tokens = go_line.split()
    return int(tokens[tokens.index(name) + 1])


class TestRealEngineClock:
    """The whole path over real pipes, in real time."""

    @pytest.mark.asyncio
    async def test_real_engine_sees_falling_clocks_and_flags_on_expected_move(
        self, tmp_path: Path
    ) -> None:
        """500 ms per move from 1200 ms: 1200, 700, 200, then 500 > 200 + 100.

        Flagging a move early would need over 300 ms of scheduling jitter, and
        the upper bounds hold because a sleep never returns early.
        """
        white_log = tmp_path / "white_go.log"
        black_log = tmp_path / "black_go.log"
        white = _scripted_engine_client("--sleep-ms", "500", "--go-log", str(white_log))
        black = _scripted_engine_client("--go-log", str(black_log))
        config = GameConfig(
            time_control=IncrementTimeControl(wtime_ms=1200, btime_ms=1200),
            adjudication=_NO_ADJUDICATION,
            time_margin_ms=100,
        )

        try:
            for engine in (white, black):
                await engine.start()
                await engine.uci(timeout=30.0)
                await engine.isready(timeout=30.0)
            outcome = await play_game(white=white, black=black, config=config)
        finally:
            await white.quit()
            await black.quit()

        assert outcome.termination == TerminationReason.TIMEOUT
        assert outcome.result == GameResult.BLACK_WIN
        assert len(outcome.moves) == 4

        white_clocks = [_logged_clock(line, "wtime") for line in white_log.read_text().splitlines()]
        assert len(white_clocks) == 3
        assert white_clocks[0] == 1200
        assert 400 < white_clocks[1] <= 700
        assert 0 <= white_clocks[2] <= 200

        black_lines = black_log.read_text().splitlines()
        assert len(black_lines) == 2
        assert 400 < _logged_clock(black_lines[0], "wtime") <= 700
        assert 0 <= _logged_clock(black_lines[1], "wtime") <= 200
        assert _logged_clock(black_lines[0], "btime") == 1200

        white_after_first = outcome.moves[0].clock_white_ms
        assert white_after_first is not None
        assert 400 < white_after_first <= 700

    @pytest.mark.parametrize(
        "tc",
        [
            FixedTimeControl(movetime_ms=100),
            IncrementTimeControl(wtime_ms=100, btime_ms=100),
            DepthTimeControl(depth=1),
        ],
        ids=["movetime", "clock", "depth"],
    )
    @pytest.mark.asyncio
    async def test_hung_engine_flags_at_the_limit(self, tc: TimeControl) -> None:
        """An engine that never replies loses when the client's deadline fires.

        ``go`` never returns here, so the post-go check cannot catch this: only
        the deadline can. The guard turns a dead deadline into a failure rather
        than a hang. Every limit below works out to 200 ms.
        """
        white = _scripted_engine_client("--sleep-ms", "3600000")
        black = _scripted_engine_client()
        config = GameConfig(
            time_control=tc,
            adjudication=_NO_ADJUDICATION,
            time_margin_ms=100,
            move_timeout_ms=200,
        )

        try:
            for engine in (white, black):
                await engine.start()
                await engine.uci(timeout=30.0)
                await engine.isready(timeout=30.0)
            start_s = time.monotonic()
            outcome = await asyncio.wait_for(
                play_game(white=white, black=black, config=config), timeout=5.0
            )
            elapsed_s = time.monotonic() - start_s
        finally:
            await white.quit()
            await black.quit()

        assert outcome.termination == TerminationReason.TIMEOUT
        assert outcome.result == GameResult.BLACK_WIN
        assert outcome.moves == []
        assert 0.2 <= elapsed_s < 2.0


class TestRealTimeMoveLimits:
    """Real slow moves against real clients with the default 10 s ``default_timeout``."""

    @staticmethod
    async def _play_with_slow_first_move(tc: TimeControl, first_sleep_ms: int) -> None:
        """Play two full moves where only White's first search is slow, and check it survived."""
        slow = shlex.join(
            [sys.executable, str(_SCRIPTED_ENGINE), "--first-sleep-ms", str(first_sleep_ms)]
        )
        fast = shlex.join([sys.executable, str(_SCRIPTED_ENGINE)])
        white = UCIClient(slow)
        black = UCIClient(fast)
        config = GameConfig(time_control=tc, adjudication=_NO_ADJUDICATION, max_moves=2)

        try:
            for engine in (white, black):
                await engine.start()
                await engine.uci()
                await engine.isready()
            outcome = await play_game(white=white, black=black, config=config)
        finally:
            await white.quit()
            await black.quit()

        assert outcome.termination == TerminationReason.MAX_MOVES
        assert outcome.result == GameResult.DRAW
        assert len(outcome.moves) == 4

    @pytest.mark.asyncio
    async def test_real_11s_move_survives_movetime_15000(self) -> None:
        await self._play_with_slow_first_move(FixedTimeControl(movetime_ms=15_000), 11_000)

    @pytest.mark.asyncio
    async def test_real_6s_move_survives_depth_1(self) -> None:
        await self._play_with_slow_first_move(DepthTimeControl(depth=1), 6_000)


@pytest.fixture
def scripted_repo_root(tmp_path: Path) -> Path:
    """Create a temporary repo root registering a slow and a fast scripted engine."""
    engine_dir = tmp_path / "engines" / "scripted"
    engine_dir.mkdir(parents=True)

    def _entry(engine_id: str, sleep_ms: int) -> dict[str, object]:
        return {
            "id": engine_id,
            "name": engine_id,
            "dir": "engines/scripted",
            "build": None,
            "run": f"{sys.executable} {_SCRIPTED_ENGINE} --sleep-ms {sleep_ms}",
        }

    (tmp_path / "engines.json").write_text(
        json.dumps([_entry("slow-engine", 150), _entry("fast-engine", 0)])
    )
    _add_initial_position_book(tmp_path)
    return tmp_path


def _clock_series(moves: list[dict[str, object]], field: str) -> list[int]:
    """Read one clock field from every sidecar move, requiring it to be populated."""
    series: list[int] = []
    for move in moves:
        value = move[field]
        assert isinstance(value, int), f"{field} is not populated: {value!r}"
        series.append(value)
    return series


class TestClockEndToEnd:
    """``run_sprt`` through spawned workers, real engines and ``.eval.json`` sidecars."""

    @pytest.mark.asyncio
    async def test_slow_engine_flags_and_sidecars_record_falling_clocks(
        self,
        scripted_repo_root: Path,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """The slow engine loses on time in every game, so three wins decide the test.

        The outer timeout fails the test instead of hanging it if clocks stop
        being enforced: unflagged games are all draws, which never reach a
        decision.
        """
        output_dir = tmp_path / "games"
        config = RunConfig(
            base="slow-engine",
            test="fast-engine",
            time_control=IncrementTimeControl(wtime_ms=1000, btime_ms=1000),
            elo0=-200.0,
            elo1=200.0,
            concurrency=1,
            adjudication=_NO_ADJUDICATION,
            repo_root=scripted_repo_root,
            output_dir=output_dir,
            time_margin_ms=100,
        )

        await asyncio.wait_for(run_sprt(config), timeout=120)

        messages = _parse_json_lines(capsys.readouterr().out)
        assert [m for m in messages if m["type"] == "error"] == []
        game_results = [m for m in messages if m["type"] == "game_result"]
        assert len(game_results) >= 1
        assert {m["termination"] for m in game_results} == {"timeout"}
        assert [m["result"] for m in messages if m["type"] == "complete"] == ["H1"]

        sidecars = sorted(output_dir.glob("*.eval.json"))
        assert len(sidecars) == len(game_results)
        for sidecar in sidecars:
            game = cast(dict[str, object], json.loads(sidecar.read_text()))
            moves = cast(list[dict[str, object]], game["moves"])
            white_clocks = _clock_series(moves, "clock_white_ms")
            black_clocks = _clock_series(moves, "clock_black_ms")
            assert white_clocks == sorted(white_clocks, reverse=True)
            assert black_clocks == sorted(black_clocks, reverse=True)
            assert max(white_clocks) <= 1000
            assert max(black_clocks) <= 1000

            # The slow engine's clock drops by at least its sleep on each of its moves.
            is_slow_white = game["white_engine"] == "slow-engine"
            slow_clocks = white_clocks[::2] if is_slow_white else black_clocks[1::2]
            assert len(slow_clocks) >= 2
            for before, after in itertools.pairwise(slow_clocks):
                assert after == 0 or before - after >= 150


@pytest.fixture
def hung_repo_root(tmp_path: Path) -> Path:
    """Create a temporary repo root registering an engine whose searches last 60 s.

    Every ``go`` line the engine receives is appended to ``go.log``, so a test
    can tell when a game is underway.
    """
    engine_dir = tmp_path / "engines" / "scripted"
    engine_dir.mkdir(parents=True)
    go_log = tmp_path / "go.log"
    entry = {
        "id": "hung-engine",
        "name": "hung-engine",
        "dir": "engines/scripted",
        "build": None,
        "run": f"{sys.executable} {_SCRIPTED_ENGINE} --sleep-ms 60000 --go-log {go_log}",
    }
    (tmp_path / "engines.json").write_text(json.dumps([entry]))
    _add_initial_position_book(tmp_path)
    return tmp_path


def _session_members(sid: int) -> list[int]:
    """Return the pid of every process in the session ``sid``."""
    members: list[int] = []
    for pid in _process_table():
        with contextlib.suppress(OSError):
            if os.getsid(pid) == sid:
                members.append(pid)
    return members


def _session_is_empty(sid: int) -> bool:
    """Return True once no process is left in the session ``sid``.

    Each test starts the runner in a session of its own. Each worker leads a
    process group of its own, which its engines join, so the runner's group
    can empty while they run on, but they stay in its session. git, the
    hooks it runs and engine builds each lead a session of their own, which
    this doesn't see: a test whose build or hook could outlive the run has
    it write its pid, and checks that (see ``_assert_ended``).
    """
    return not _session_members(sid)


def _recorded(record: Path) -> list[int]:
    """The pids builds or hooks wrote to ``record``, one a line."""
    return [int(word) for word in record.read_text().split()] if record.exists() else []


def _assert_ended(record: Path, within_s: float) -> None:
    """Each process ``record`` names is gone within ``within_s``, reaped by whatever adopted it."""
    deadline = time.monotonic() + within_s
    for pid in _recorded(record):
        while _process_exists(pid):
            assert time.monotonic() < deadline, f"{pid}, a build's or hook's, outlived the run"
            time.sleep(0.05)


def _end_recorded(record: Path, marker: Path) -> None:
    """SIGKILL the process group of each process ``record`` names that's still running.

    git, its hooks and builds lead sessions of their own, which ending the
    runner's doesn't reach. Only a process whose command line names
    ``marker``, the test's own directory, is ended: a pid that has gone may
    since be someone else's.
    """
    for pid in _recorded(record):
        named = subprocess.run(
            ["ps", "-o", "args=", "-p", str(pid)], capture_output=True, text=True, check=False
        ).stdout
        if str(marker) in named:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(os.getpgid(pid), signal.SIGKILL)


def _kill_session(sid: int) -> None:
    """SIGKILL every process left in the session ``sid``, which the runner leads."""
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(sid, signal.SIGKILL)
    for pid in _session_members(sid):
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.kill(pid, signal.SIGKILL)


class TestSignalExit:
    """The runner exits within seconds of SIGTERM or SIGINT, even mid-game (#198)."""

    @pytest.mark.parametrize("start_method", ["spawn", "fork", "forkserver"])
    @pytest.mark.parametrize(
        ("sig", "exit_code"),
        [(signal.SIGTERM, 1), (signal.SIGINT, 130)],
        ids=["SIGTERM", "SIGINT"],
    )
    def test_runner_exits_promptly_mid_game(
        self, hung_repo_root: Path, sig: signal.Signals, exit_code: int, start_method: str
    ) -> None:
        """Two games are searching when the signal arrives.

        The runner must report ``interrupted`` last and exit with its usual
        code within 10 s, leaving no worker or engine processes behind. The
        queue timeout keeps its default. Every start method is covered: main()
        picks forkserver, but a caller can choose fork, and a forked worker
        starts with the coordinator's signal handling.
        """
        if start_method not in multiprocessing.get_all_start_methods():
            pytest.skip(f"{start_method} isn't available on this platform")
        go_log = hung_repo_root / "go.log"
        # Runs the module as ``python -m sprt_runner`` does, the way the
        # backend starts the runner, after choosing the start method.
        boot = (
            f"import multiprocessing; multiprocessing.set_start_method({start_method!r}); "
            "import runpy; runpy.run_module('sprt_runner', run_name='__main__', alter_sys=True)"
        )
        cmd = [
            sys.executable,
            "-c",
            boot,
            "run",
            "--base",
            "hung-engine",
            "--test",
            "hung-engine",
            "--tc",
            "movetime=100000",
            "--concurrency",
            "2",
        ]
        proc = subprocess.Popen(
            cmd,
            cwd=hung_repo_root,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            start_new_session=True,
        )
        try:
            deadline = time.monotonic() + 30
            while not (go_log.exists() and go_log.read_text().count("go ") >= 2):
                assert proc.poll() is None, "the runner exited before both games started"
                assert time.monotonic() < deadline, "both games didn't start within 30 s"
                time.sleep(0.05)

            proc.send_signal(sig)
            try:
                out, _ = proc.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                pytest.fail(f"the runner was still running 10 s after {sig.name}")

            assert proc.returncode == exit_code
            assert [m["type"] for m in _parse_json_lines(out)][-1] == "interrupted"
            deadline = time.monotonic() + 5
            while not _session_is_empty(proc.pid):
                assert time.monotonic() < deadline, "processes were left in the runner's session"
                time.sleep(0.05)
        finally:
            _kill_session(proc.pid)
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=10)


def _process_table() -> dict[int, tuple[int, str]]:
    """Map every pid to its parent pid and command line, as ``ps`` reports them."""
    out = subprocess.run(
        ["ps", "-ww", "-A", "-o", "pid=,ppid=,command="],
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    ).stdout
    table: dict[int, tuple[int, str]] = {}
    for line in out.splitlines():
        parts = line.split(None, 2)
        if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit():
            table[int(parts[0])] = (int(parts[1]), parts[2])
    return table


class TestWorkerStartMethod:
    """Run as the backend runs it, the runner starts workers from a forkserver."""

    def test_workers_are_children_of_the_forkserver(self, hung_repo_root: Path) -> None:
        """Each engine's worker was started by the forkserver, not by the runner itself.

        The runner is started as ``python -m sprt_runner`` with no start method
        chosen. Walking up from each engine process, the forkserver must come
        before the runner. A fork or spawn would make the runner the worker's
        parent. Each worker logs in the runner's format, though it doesn't
        inherit the runner's logging setup. The runner must still exit
        promptly on SIGTERM.
        """
        if "forkserver" not in multiprocessing.get_all_start_methods():
            pytest.skip("forkserver isn't available on this platform")
        go_log = hung_repo_root / "go.log"
        cmd = [
            sys.executable,
            "-m",
            "sprt_runner",
            "run",
            "--base",
            "hung-engine",
            "--test",
            "hung-engine",
            "--tc",
            "movetime=100000",
            "--concurrency",
            "2",
        ]
        stderr_path = hung_repo_root / "stderr.log"
        # Append mode, so the runner's and workers' writes never overwrite each other.
        with stderr_path.open("a") as stderr_file:
            proc = subprocess.Popen(
                cmd,
                cwd=hung_repo_root,
                stdout=subprocess.PIPE,
                stderr=stderr_file,
                text=True,
                start_new_session=True,
            )
        try:
            deadline = time.monotonic() + 30
            while not (go_log.exists() and go_log.read_text().count("go ") >= 2):
                assert proc.poll() is None, "the runner exited before both games started"
                assert time.monotonic() < deadline, "both games didn't start within 30 s"
                time.sleep(0.05)

            table = _process_table()
            engines = [pid for pid, (_, command) in table.items() if str(go_log) in command]
            assert len(engines) >= 2
            for engine in engines:
                ancestors: list[str] = []
                pid = table[engine][0]
                while pid in table and pid != proc.pid and pid > 1:
                    ancestors.append(table[pid][1])
                    pid = table[pid][0]
                assert pid == proc.pid, "the engine doesn't descend from the runner"
                assert any("multiprocessing.forkserver" in a for a in ancestors), ancestors

            proc.send_signal(signal.SIGTERM)
            try:
                out, _ = proc.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                pytest.fail("the runner was still running 10 s after SIGTERM")
            assert proc.returncode == 1
            assert [m["type"] for m in _parse_json_lines(out)][-1] == "interrupted"
            deadline = time.monotonic() + 5
            while not _session_is_empty(proc.pid):
                assert time.monotonic() < deadline, "processes were left in the runner's session"
                time.sleep(0.05)
            # Workers start the engines, so these lines come from the workers.
            started = re.compile(
                r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d{3} INFO shared\.uci_client: "
                r"Started engine process: .*scripted_uci_engine\.py",
                re.MULTILINE,
            )
            assert len(started.findall(stderr_path.read_text())) >= 2
        finally:
            _kill_session(proc.pid)
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=10)


@pytest.fixture
def registry_repo(tmp_path: Path, developer_git_environment: dict[str, str]) -> tuple[Path, str]:
    """Create a git repo holding the real ``engines.json`` and random-engine's tracked files.

    Nothing in it is built. Returns the repo root and its only commit. git
    lists those files with the developer's own config, which may be what
    lets it read their checkout.
    """
    tracked = subprocess.run(
        ["git", "-C", str(_REPO_ROOT), "ls-files", "engines.json", "engines/random-engine"],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
        env=developer_git_environment,
    ).stdout.split()
    assert "engines.json" in tracked
    for name in tracked:
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(_REPO_ROOT / name, tmp_path / name)
    git = ["git", "-C", str(tmp_path), "-c", "user.name=test", "-c", "user.email=test@invalid"]
    for args in (
        ["init", "-q"],
        ["add", "-A"],
        ["-c", "commit.gpgsign=false", "commit", "-qm", "x"],
    ):
        subprocess.run([*git, *args], capture_output=True, timeout=30, check=True)
    commit = subprocess.run(
        [*git, "rev-parse", "HEAD"], capture_output=True, text=True, timeout=30, check=True
    ).stdout.strip()
    _add_initial_position_book(tmp_path)
    return tmp_path, commit


class TestRepeatableBuilds:
    """The real registry entry builds random-engine twice in one directory (#188).

    Base and test are resolved one after the other. With the same engine on
    both sides they share a directory, so the second build runs over the venv
    the first one made, as every run after the first does in a working tree.
    """

    @pytest.mark.parametrize("pinned", [False, True], ids=["working-tree", "same-commit"])
    def test_the_same_engine_on_both_sides_plays_games(
        self, registry_repo: tuple[Path, str], pinned: bool
    ) -> None:
        """Both builds succeed and a game is played, without an ``error`` line."""
        if shutil.which("uv") is None:
            pytest.skip("the registry's build command needs uv on PATH")
        root, commit = registry_repo
        spec = f"random-engine:{commit}" if pinned else "random-engine"
        games_dir = root / "games"
        cmd = [
            *(sys.executable, "-m", "sprt_runner", "run", "--base", spec, "--test", spec),
            *("--tc", "movetime=10", "--output-dir", str(games_dir)),
        ]
        proc = subprocess.Popen(
            cmd,
            cwd=root,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            start_new_session=True,
        )
        try:
            deadline = time.monotonic() + 120
            while not any(games_dir.glob("*.eval.json")):
                if proc.poll() is not None:
                    out, _ = proc.communicate(timeout=10)
                    pytest.fail(f"the runner exited ({proc.returncode}) before a game:\n{out}")
                assert time.monotonic() < deadline, "no game finished within 120 s"
                time.sleep(0.1)

            proc.send_signal(signal.SIGTERM)
            try:
                out, _ = proc.communicate(timeout=30)
            except subprocess.TimeoutExpired:
                pytest.fail("the runner was still running 30 s after SIGTERM")
            types = [m["type"] for m in _parse_json_lines(out)]
            assert "game_result" in types
            assert "error" not in types
        finally:
            _kill_session(proc.pid)
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=10)


def _git(root: Path, *args: str) -> str:
    """Run git in ``root``, with a throwaway identity, and return its stdout."""
    return subprocess.run(
        [
            *("git", "-C", str(root), "-c", "user.name=test", "-c", "user.email=test@invalid"),
            *("-c", "commit.gpgsign=false", *args),
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    ).stdout


def _held(path: Path) -> bool:
    """Whether something holds ``path`` locked, as a run's removal holds a git directory."""
    fd = os.open(path, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(fd)
    return False


def _registered(root: Path) -> dict[Path, list[str]]:
    """The repository's worktrees, by resolved path, each with its porcelain lines."""
    worktrees: dict[Path, list[str]] = {}
    for block in _git(root, "worktree", "list", "--porcelain").strip().split("\n\n"):
        path, *rest = block.splitlines()
        worktrees[Path(path.removeprefix("worktree ")).resolve()] = rest
    return worktrees


@pytest.fixture
def worktree_repo(tmp_path: Path) -> tuple[Path, str]:
    """A git repository registering a scripted engine that needs no build.

    Returns its root and its only commit. ``build/`` is ignored, as an
    engine's build output would be.
    """
    root = tmp_path / "repo"
    (root / "engines" / "scripted").mkdir(parents=True)
    (root / "engines" / "scripted" / "notes.txt").write_text("committed\n")
    entry = {
        "id": "scripted",
        "name": "scripted",
        "dir": "engines/scripted",
        "build": None,
        "run": shlex.join([sys.executable, str(_SCRIPTED_ENGINE)]),
    }
    (root / "engines.json").write_text(json.dumps([entry]))
    (root / ".gitignore").write_text(".worktrees/\nbuild/\n")
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "the engine")
    _add_initial_position_book(root)
    return root, _git(root, "rev-parse", "HEAD").strip()


class TestWorktreesAlreadyThere:
    """The runner reuses a ``.worktrees/<commit>`` only if it's a clean checkout of that commit.

    Anything else there could be someone's work: the runner refuses to play
    it as the commit, and leaves it as it was.
    """

    _ONLY_IT_HOLDS = "it holds commits that no branch, tag or other worktree's HEAD holds"

    @staticmethod
    def _run(
        root: Path,
        spec: str,
        *,
        base: str = "scripted",
        log: Path | None = None,
        env: dict[str, str] | None = None,
    ) -> tuple[int, list[dict[str, object]]]:
        return _run_cli(
            root,
            60,
            *("--base", base, "--test", f"scripted:{spec}"),
            *("--tc", "movetime=10", "--max-games", "2"),
            log=log,
            env=env,
        )

    @staticmethod
    def _assert_refused(
        code: int, messages: list[dict[str, object]], commit: str, reason: str
    ) -> None:
        assert code == 1, messages
        assert [m for m in messages if m["type"] in ("game_result", "complete")] == []
        last = messages[-1]
        assert last["type"] == "error"
        assert f"the worktree directory for commit {commit} already exists" in str(last["message"])
        assert reason in str(last["message"])
        # The web UI shows the error line, so paths stay in the log.
        assert ".worktrees" not in str(last["message"])

    def test_uncommitted_work_is_neither_played_nor_removed(
        self, worktree_repo: tuple[Path, str], tmp_path: Path
    ) -> None:
        root, commit = worktree_repo
        tree = root / ".worktrees" / commit
        _git(root, "worktree", "add", "--detach", str(tree), commit)
        (tree / "engines" / "scripted" / "notes.txt").write_text("my unsaved work\n")
        log = tmp_path / "runner.log"

        code, messages = self._run(root, commit, log=log)

        self._assert_refused(code, messages, commit, "uncommitted changes")
        assert "notes.txt" not in str(messages[-1]["message"])
        assert "engines/scripted/notes.txt" in log.read_text()
        assert (tree / "engines" / "scripted" / "notes.txt").read_text() == "my unsaved work\n"
        assert tree.resolve() in _registered(root)

    def test_an_untracked_file_counts_as_a_change(self, worktree_repo: tuple[Path, str]) -> None:
        root, commit = worktree_repo
        tree = root / ".worktrees" / commit
        _git(root, "worktree", "add", "--detach", str(tree), commit)
        (tree / "draft.py").write_text("# not committed yet\n")

        code, messages = self._run(root, commit)

        self._assert_refused(code, messages, commit, "uncommitted changes")
        assert (tree / "draft.py").read_text() == "# not committed yet\n"

    def test_a_directory_git_does_not_know_is_left_alone(
        self, worktree_repo: tuple[Path, str]
    ) -> None:
        root, commit = worktree_repo
        tree = root / ".worktrees" / commit
        tree.mkdir(parents=True)
        (tree / "mine.txt").write_text("not a worktree\n")

        code, messages = self._run(root, commit)

        self._assert_refused(code, messages, commit, "isn't a worktree of this repository")
        assert (tree / "mine.txt").read_text() == "not a worktree\n"

    def test_a_worktree_with_a_branch_checked_out_is_left_alone(
        self, worktree_repo: tuple[Path, str]
    ) -> None:
        root, commit = worktree_repo
        tree = root / ".worktrees" / commit
        _git(root, "worktree", "add", "-q", "-b", "mine", str(tree), commit)

        code, messages = self._run(root, commit)

        self._assert_refused(code, messages, commit, "has branch mine checked out")
        assert "branch refs/heads/mine" in _registered(root)[tree.resolve()]

    def test_a_checkout_of_another_commit_is_left_alone(
        self, worktree_repo: tuple[Path, str]
    ) -> None:
        root, commit = worktree_repo
        (root / "engines" / "scripted" / "notes.txt").write_text("changed\n")
        _git(root, "commit", "-qam", "a later commit")
        later = _git(root, "rev-parse", "HEAD").strip()
        tree = root / ".worktrees" / commit
        _git(root, "worktree", "add", "--detach", str(tree), later)

        code, messages = self._run(root, commit)

        self._assert_refused(code, messages, commit, f"is at {later[:12]}")
        assert f"HEAD {later}" in _registered(root)[tree.resolve()]

    def test_a_worktree_someone_locked_is_left_alone(self, worktree_repo: tuple[Path, str]) -> None:
        root, commit = worktree_repo
        tree = root / ".worktrees" / commit
        _git(root, "worktree", "add", "--detach", str(tree), commit)
        _git(root, "worktree", "lock", "--reason", "mine", str(tree))

        code, messages = self._run(root, commit)

        self._assert_refused(code, messages, commit, "it's locked")
        assert "locked mine" in _registered(root)[tree.resolve()]

    def test_a_bisect_under_way_is_left_alone(self, worktree_repo: tuple[Path, str]) -> None:
        # Its HEAD is the commit and its status is clean: only git's own
        # state shows the bisect.
        root, commit = worktree_repo
        tree = root / ".worktrees" / commit
        _git(root, "worktree", "add", "--detach", str(tree), commit)
        _git(tree, "bisect", "start")

        code, messages = self._run(root, commit)

        self._assert_refused(code, messages, commit, "it has a bisect in progress")
        assert (tree / _git(tree, "rev-parse", "--git-path", "BISECT_LOG").strip()).exists()

    def test_a_bisect_that_has_moved_head_is_left_alone(
        self, worktree_repo: tuple[Path, str]
    ) -> None:
        # Bisecting checks out the commits it tests, so HEAD is elsewhere.
        root, first = worktree_repo
        for n in (2, 3):
            (root / "engines" / "scripted" / "notes.txt").write_text(f"version {n}\n")
            _git(root, "commit", "-qam", f"version {n}")
        tip = _git(root, "rev-parse", "HEAD").strip()
        tree = root / ".worktrees" / tip
        _git(root, "worktree", "add", "--detach", str(tree), tip)
        _git(tree, "bisect", "start")
        _git(tree, "bisect", "bad", tip)
        _git(tree, "bisect", "good", first)
        assert _git(tree, "rev-parse", "HEAD").strip() not in (first, tip)

        code, messages = self._run(root, tip)

        self._assert_refused(code, messages, tip, "it has a bisect in progress")
        assert (tree / _git(tree, "rev-parse", "--git-path", "BISECT_LOG").strip()).exists()

    @pytest.mark.parametrize(
        "branch_too", [False, True], ids=["merge", "and-a-branch-named-like-it"]
    )
    def test_a_merge_under_way_that_changes_nothing_is_left_alone(
        self, worktree_repo: tuple[Path, str], branch_too: bool
    ) -> None:
        # Merged with the ours strategy and not yet committed, it changes no
        # file: only MERGE_HEAD shows it. Given a branch called MERGE_HEAD as
        # well, git names neither, which counts as under way too.
        root, commit = worktree_repo
        _git(root, "switch", "-q", "-c", "side")
        (root / "engines" / "scripted" / "notes.txt").write_text("on the side\n")
        _git(root, "commit", "-qam", "on the side")
        _git(root, "switch", "-q", "-")
        tree = root / ".worktrees" / commit
        _git(root, "worktree", "add", "--detach", str(tree), commit)
        _git(tree, "merge", "-q", "-s", "ours", "--no-commit", "--no-ff", "side")
        assert _git(tree, "status", "--porcelain") == ""
        if branch_too:
            _git(root, "branch", "MERGE_HEAD")

        code, messages = self._run(root, commit)

        self._assert_refused(code, messages, commit, "it has a merge in progress")
        assert (tree / _git(tree, "rev-parse", "--git-path", "MERGE_HEAD").strip()).exists()

    def test_other_commits_a_branch_holds_are_no_reason_to_refuse(
        self, worktree_repo: tuple[Path, str]
    ) -> None:
        # Its HEAD was at a later commit of main for a while, then came back.
        root, commit = worktree_repo
        (root / "engines" / "scripted" / "notes.txt").write_text("later\n")
        _git(root, "commit", "-qam", "later")
        later = _git(root, "rev-parse", "HEAD").strip()
        tree = root / ".worktrees" / commit
        _git(root, "worktree", "add", "--detach", str(tree), commit)
        _git(tree, "checkout", "-q", "--detach", later)
        _git(tree, "checkout", "-q", "--detach", commit)

        code, messages = self._run(root, commit)

        assert code == 0, messages
        assert messages[-1]["type"] == "complete"
        assert not tree.exists()

    def test_an_edit_git_is_told_not_to_see_is_left_alone(
        self, worktree_repo: tuple[Path, str]
    ) -> None:
        root, commit = worktree_repo
        tree = root / ".worktrees" / commit
        _git(root, "worktree", "add", "--detach", str(tree), commit)
        _git(tree, "update-index", "--skip-worktree", "engines/scripted/notes.txt")
        (tree / "engines" / "scripted" / "notes.txt").write_text("my hidden work\n")

        code, messages = self._run(root, commit)

        self._assert_refused(code, messages, commit, "it has files git is told not to check")
        assert (tree / "engines" / "scripted" / "notes.txt").read_text() == "my hidden work\n"

    def test_a_commit_only_its_reflog_holds_is_left_alone(
        self, worktree_repo: tuple[Path, str]
    ) -> None:
        # Committed there, then back at the commit: removing the worktree
        # would delete the reflog, the commit's only reference.
        root, commit = worktree_repo
        tree = root / ".worktrees" / commit
        _git(root, "worktree", "add", "--detach", str(tree), commit)
        (tree / "engines" / "scripted" / "notes.txt").write_text("work in progress\n")
        _git(tree, "commit", "-qam", "my work")
        mine = _git(tree, "rev-parse", "HEAD").strip()
        _git(tree, "checkout", "-q", "--detach", commit)

        code, messages = self._run(root, commit)

        self._assert_refused(code, messages, commit, self._ONLY_IT_HOLDS)
        assert mine in _git(tree, "reflog", "--format=%H")

    def test_the_commit_only_its_head_holds_is_left_alone(
        self, worktree_repo: tuple[Path, str]
    ) -> None:
        # An earlier run kept it, then the commit's branch was deleted:
        # removing the worktree would lose the commit.
        root, _ = worktree_repo
        main = _git(root, "rev-parse", "--abbrev-ref", "HEAD").strip()
        _git(root, "switch", "-q", "-c", "feature")
        (root / "engines" / "scripted" / "notes.txt").write_text("the feature\n")
        _git(root, "commit", "-qam", "the feature")
        feature = _git(root, "rev-parse", "HEAD").strip()
        _git(root, "switch", "-q", main)
        tree = root / ".worktrees" / feature
        _git(root, "worktree", "add", "--detach", str(tree), feature)
        _git(root, "branch", "-q", "-D", "feature")

        code, messages = self._run(root, feature)

        self._assert_refused(code, messages, feature, self._ONLY_IT_HOLDS)
        assert f"HEAD {feature}" in _registered(root)[tree.resolve()]

    def test_a_commit_only_its_own_refs_hold_is_left_alone(
        self, worktree_repo: tuple[Path, str]
    ) -> None:
        # Refs under refs/worktree/ belong to the worktree, and go with it.
        root, commit = worktree_repo
        tree = root / ".worktrees" / commit
        _git(root, "worktree", "add", "--detach", str(tree), commit)
        (tree / "engines" / "scripted" / "notes.txt").write_text("work in progress\n")
        _git(tree, "commit", "-qam", "my work")
        mine = _git(tree, "rev-parse", "HEAD").strip()
        _git(tree, "update-ref", "refs/worktree/keep", mine)
        _git(tree, "checkout", "-q", "--detach", commit)

        code, messages = self._run(root, commit)

        self._assert_refused(code, messages, commit, self._ONLY_IT_HOLDS)
        assert _git(tree, "rev-parse", "refs/worktree/keep").strip() == mine

    @pytest.mark.parametrize("damage", ["damaged", "missing"])
    def test_a_worktree_whose_head_git_cannot_read_is_left_alone(
        self, worktree_repo: tuple[Path, str], damage: str
    ) -> None:
        # git can't run in it, nor remove it.
        root, commit = worktree_repo
        tree = root / ".worktrees" / commit
        _git(root, "worktree", "add", "--detach", str(tree), commit)
        (tree / "draft.py").write_text("# not committed yet\n")
        head = Path(_git(tree, "rev-parse", "--absolute-git-dir").strip()) / "HEAD"
        assert head.resolve().is_relative_to(root.resolve())
        if damage == "damaged":
            head.write_text("damaged\n")
        else:
            head.unlink()

        code, messages = self._run(root, commit)

        self._assert_refused(code, messages, commit, "git can't read its HEAD")
        assert (tree / "draft.py").read_text() == "# not committed yet\n"
        assert tree.resolve() in _registered(root)

    @pytest.mark.parametrize("damage", ["git-directory", "no-git-file-locked", "garbage-git-file"])
    def test_a_worktree_git_cannot_open_is_left_alone(
        self, worktree_repo: tuple[Path, str], damage: str
    ) -> None:
        # Run in it, git would find the repository it sits in instead, and
        # answer for that: the worktree would look clean whatever it holds.
        root, commit = worktree_repo
        tree = root / ".worktrees" / commit
        _git(root, "worktree", "add", "--detach", str(tree), commit)
        if damage == "no-git-file-locked":
            _git(root, "worktree", "lock", "--reason", "on a drive", str(tree))
        (tree / ".git").unlink()
        if damage == "git-directory":
            (tree / ".git").mkdir()
        if damage == "garbage-git-file":
            (tree / ".git").write_text("not a gitdir line\n")
        (tree / "engines" / "scripted" / "notes.txt").write_text("not the commit's code\n")

        code, messages = self._run(root, commit)

        self._assert_refused(code, messages, commit, "git can't open it")
        notes = tree / "engines" / "scripted" / "notes.txt"
        assert notes.read_text() == "not the commit's code\n"
        listed = _registered(root)[tree.resolve()]
        assert ("locked on a drive" in listed) == (damage == "no-git-file-locked")

    def test_a_worktree_moved_by_hand_is_left_alone(self, worktree_repo: tuple[Path, str]) -> None:
        # git still lists it where it was, so it isn't listed where it is:
        # deleting it would leave its reflog's commits to the next prune.
        root, commit = worktree_repo
        made_elsewhere = root / ".worktrees" / "mine"
        _git(root, "worktree", "add", "--detach", str(made_elsewhere), commit)
        (made_elsewhere / "draft.py").write_text("# not committed yet\n")
        tree = root / ".worktrees" / commit
        made_elsewhere.rename(tree)

        code, messages = self._run(root, commit)

        self._assert_refused(code, messages, commit, "git doesn't list it at this path")
        assert (tree / "draft.py").read_text() == "# not committed yet\n"

    def test_a_run_started_with_another_worktrees_git_variables_checks_this_one(
        self, worktree_repo: tuple[Path, str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # As a git hook in another worktree of the repository starts a run:
        # git would read that worktree's state for this one's, and pass it.
        root, commit = worktree_repo
        hook_tree = root.parent / "hook-tree"
        _git(root, "worktree", "add", "--detach", str(hook_tree), commit)
        hook_git_dir = _git(hook_tree, "rev-parse", "--absolute-git-dir").strip()
        tree = root / ".worktrees" / commit
        _git(root, "worktree", "add", "--detach", str(tree), commit)
        (tree / "draft.py").write_text("# not committed yet\n")
        monkeypatch.setenv("GIT_DIR", hook_git_dir)
        monkeypatch.setenv("GIT_WORK_TREE", str(hook_tree))

        code, messages = self._run(root, commit)

        self._assert_refused(code, messages, commit, "uncommitted changes")
        assert (tree / "draft.py").read_text() == "# not committed yet\n"

    def test_a_worktree_of_another_repository_is_left_alone(
        self, worktree_repo: tuple[Path, str], tmp_path: Path
    ) -> None:
        # A clone's worktree, put where this repository's was deleted by
        # hand: this repository still lists its own there, at the commit,
        # but the clone's is at another, which it would play as the commit.
        root, commit = worktree_repo
        tree = root / ".worktrees" / commit
        _git(root, "worktree", "add", "--detach", str(tree), commit)
        assert tree.resolve().is_relative_to(tmp_path.resolve())
        shutil.rmtree(tree)
        clone = tmp_path / "clone"
        _git(tmp_path, "clone", "-q", str(root), str(clone))
        (clone / "engines" / "scripted" / "notes.txt").write_text("the clone's\n")
        _git(clone, "commit", "-qam", "the clone's")
        theirs = _git(clone, "rev-parse", "HEAD").strip()
        _git(root, "fetch", "-q", str(clone), "HEAD:refs/heads/from-the-clone")
        _git(clone, "worktree", "add", "--detach", str(tree), theirs)

        code, messages = self._run(root, commit)

        self._assert_refused(code, messages, commit, "git can't open it")
        assert (tree / "engines" / "scripted" / "notes.txt").read_text() == "the clone's\n"

    def test_a_path_git_lists_twice_is_left_alone(self, worktree_repo: tuple[Path, str]) -> None:
        # A worktree at another commit, moved by hand onto one whose
        # directory was deleted, then repaired as git's docs say: git lists
        # both there, and the one listed first needn't be the one git uses.
        root, commit = worktree_repo
        (root / "engines" / "scripted" / "notes.txt").write_text("later\n")
        _git(root, "commit", "-qam", "later")
        later = _git(root, "rev-parse", "HEAD").strip()
        tree = root / ".worktrees" / commit
        _git(root, "worktree", "add", "--detach", str(tree), commit)
        assert tree.resolve().is_relative_to(root.resolve())
        shutil.rmtree(tree)
        moved = root / ".worktrees" / "x"
        _git(root, "worktree", "add", "--detach", str(moved), later)
        moved.rename(tree)
        _git(root, "worktree", "repair", str(tree))

        code, messages = self._run(root, commit)

        self._assert_refused(
            code, messages, commit, "git lists more than one worktree at this path"
        )
        assert (tree / "engines" / "scripted" / "notes.txt").read_text() == "later\n"

    def test_the_runner_drops_every_variable_git_keeps_local_to_a_repository(
        self, worktree_repo: tuple[Path, str]
    ) -> None:
        # git lists the variables a hook sets, which it may add to. It keeps
        # the two that carry `git -c` config itself, when it moves into
        # another repository, and so does the runner.
        root, _ = worktree_repo
        local = set(_git(root, "rev-parse", "--local-env-vars").split())
        config = {"GIT_CONFIG_COUNT", "GIT_CONFIG_PARAMETERS"}

        assert config <= local
        assert local - config <= set(REPOSITORY_VARIABLES)
        assert not config & set(REPOSITORY_VARIABLES)

    def test_a_commit_only_its_own_ref_holds_is_left_alone(
        self, worktree_repo: tuple[Path, str]
    ) -> None:
        # Made there without ever being checked out, so no reflog lists it.
        root, commit = worktree_repo
        tree = root / ".worktrees" / commit
        _git(root, "worktree", "add", "--detach", str(tree), commit)
        tree_object = _git(tree, "rev-parse", "HEAD^{tree}").strip()
        mine = _git(tree, "commit-tree", "-p", "HEAD", "-m", "mine", tree_object).strip()
        _git(tree, "update-ref", "refs/worktree/keep", mine)

        code, messages = self._run(root, commit)

        self._assert_refused(code, messages, commit, self._ONLY_IT_HOLDS)
        assert _git(tree, "rev-parse", "refs/worktree/keep").strip() == mine

    def test_a_commit_that_looks_like_an_option_is_refused(
        self, worktree_repo: tuple[Path, str]
    ) -> None:
        # git worktree add would have read it as its --lock option.
        root, _ = worktree_repo

        code, messages = self._run(root, "--lock")

        assert code == 1, messages
        assert messages[-1]["type"] == "error"
        assert "'--lock' doesn't name a commit in this repository" in str(messages[-1]["message"])
        assert not (root / ".worktrees").exists()

    def test_a_clean_checkout_of_the_commit_is_reused_then_removed(
        self, worktree_repo: tuple[Path, str]
    ) -> None:
        root, commit = worktree_repo
        tree = root / ".worktrees" / commit
        _git(root, "worktree", "add", "--detach", str(tree), commit)
        # Build output in the engine's directory, which the repository
        # ignores, doesn't count as a change.
        build = tree / "engines" / "scripted" / "build"
        build.mkdir()
        (build / "engine.bin").write_text("built\n")

        code, messages = self._run(root, commit)

        assert code == 0, messages
        assert messages[-1]["type"] == "complete"
        assert not tree.exists()
        assert tree.resolve() not in _registered(root)

    def test_a_branch_is_checked_out_detached_at_its_commit(
        self, worktree_repo: tuple[Path, str]
    ) -> None:
        # The branch is checked out in the repository's own worktree, which
        # git refuses to check out again unless the new one is detached.
        root, _ = worktree_repo
        branch = _git(root, "rev-parse", "--abbrev-ref", "HEAD").strip()

        code, messages = self._run(root, branch)

        assert code == 0, messages
        assert messages[-1]["type"] == "complete"
        assert list((root / ".worktrees").iterdir()) == []

    def test_a_name_whose_text_climbs_out_is_checked_out_inside_worktrees(
        self, worktree_repo: tuple[Path, str]
    ) -> None:
        # HEAD^{/<regex>} names the newest commit whose message matches, so
        # its text can hold .. components. Read as a path under .worktrees/,
        # "HEAD^{/../../../victim}" leads to "victim}" beside the repository.
        root, _ = worktree_repo
        (root / "engines" / "scripted" / "notes.txt").write_text("matched\n")
        _git(root, "commit", "-qam", "../../../victim")
        victim = root.parent / "victim}"
        victim.mkdir()
        (victim / "precious.txt").write_text("keep me\n")

        code, messages = self._run(root, "HEAD^{/../../../victim}")

        assert code == 0, messages
        assert messages[-1]["type"] == "complete"
        assert sorted(p.name for p in victim.iterdir()) == ["precious.txt"]
        assert (victim / "precious.txt").read_text() == "keep me\n"
        assert not (root / ".worktrees" / "HEAD^{").exists()

    def test_a_commit_only_the_runs_other_worktree_would_hold_is_left_alone(
        self, worktree_repo: tuple[Path, str]
    ) -> None:
        # The base's worktree, which the run makes first, holds the commit
        # only until the run removes it, along with this one.
        root, commit = worktree_repo
        tree = root / ".worktrees" / commit
        _git(root, "worktree", "add", "--detach", str(tree), commit)
        (tree / "engines" / "scripted" / "notes.txt").write_text("work in progress\n")
        _git(tree, "commit", "-qam", "my work")
        mine = _git(tree, "rev-parse", "HEAD").strip()
        _git(tree, "checkout", "-q", "--detach", commit)

        code, messages = self._run(root, commit, base=f"scripted:{mine}")

        self._assert_refused(code, messages, commit, self._ONLY_IT_HOLDS)
        assert mine in _git(tree, "reflog", "--format=%H")
        assert not (root / ".worktrees" / mine).exists()

    def test_ignored_files_outside_the_engines_directories_are_left_alone(
        self, worktree_repo: tuple[Path, str], tmp_path: Path
    ) -> None:
        # A repository ignores notes and secrets too, not only build output.
        root, _ = worktree_repo
        (root / ".gitignore").write_text(".worktrees/\nbuild/\nlocal_docs/\n.env\n")
        _git(root, "commit", "-qam", "ignore notes and secrets")
        commit = _git(root, "rev-parse", "HEAD").strip()
        tree = root / ".worktrees" / commit
        _git(root, "worktree", "add", "--detach", str(tree), commit)
        (tree / "engines" / "scripted" / "build").mkdir()
        (tree / "engines" / "scripted" / "build" / "engine.bin").write_text("built\n")
        (tree / "local_docs").mkdir()
        (tree / "local_docs" / "handover.md").write_text("my notes\n")
        (tree / ".env").write_text("SECRET=mine\n")
        log = tmp_path / "runner.log"

        code, messages = self._run(root, commit, log=log)

        self._assert_refused(
            code, messages, commit, "ignored files outside the engines' directories"
        )
        assert (tree / "local_docs" / "handover.md").read_text() == "my notes\n"
        assert (tree / ".env").read_text() == "SECRET=mine\n"
        assert "local_docs/" in log.read_text()

    def test_work_done_in_a_reused_worktree_during_the_run_is_kept(
        self, worktree_repo: tuple[Path, str], tmp_path: Path
    ) -> None:
        # The check comes at the start of the run, and the removal at its
        # end, maybe hours later. Here the engine edits a tracked file next
        # to it as it starts, as someone working there could. The runner
        # reads a run command's first word relative to the engine's directory.
        root, _ = worktree_repo
        script = root / "engines" / "scripted" / "edit-and-play.sh"
        engine = shlex.join([sys.executable, str(_SCRIPTED_ENGINE)])
        script.write_text(f'#!/bin/sh\necho edited >> "$(dirname "$0")/notes.txt"\nexec {engine}\n')
        script.chmod(0o755)
        _git(root, "add", str(script))
        commit = _recommit_entry(root, run="edit-and-play.sh")
        tree = root / ".worktrees" / commit
        _git(root, "worktree", "add", "--detach", str(tree), commit)
        log = tmp_path / "runner.log"

        code, messages = self._run(root, commit, log=log)

        assert code == 0, messages
        assert messages[-1]["type"] == "complete"
        assert "edited" in (tree / "engines" / "scripted" / "notes.txt").read_text()
        assert tree.resolve() in _registered(root)
        assert "uncommitted changes" in log.read_text()

    def test_signatures_shown_in_the_reflog_are_no_reason_to_refuse(
        self, worktree_repo: tuple[Path, str], tmp_path: Path
    ) -> None:
        # With log.showSignature, git reflog prints each signed commit's
        # check ahead of its name, whatever the format asks for.
        if shutil.which("ssh-keygen") is None:
            pytest.skip("signing a commit needs ssh-keygen")
        root, _ = worktree_repo
        key = tmp_path / "key"
        subprocess.run(
            ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)],
            capture_output=True,
            timeout=30,
            check=True,
        )
        (root / "engines" / "scripted" / "notes.txt").write_text("signed\n")
        signing = ("-c", "gpg.format=ssh", "-c", f"user.signingkey={key}.pub")
        _git(root, *signing, "commit", "-S", "-qam", "signed")
        signed = _git(root, "rev-parse", "HEAD").strip()
        tree = root / ".worktrees" / signed
        _git(root, "worktree", "add", "--detach", str(tree), signed)
        _git(root, "config", "log.showSignature", "true")
        assert _git(tree, "reflog", "--format=%H").split("\n")[0] != signed

        code, messages = self._run(root, signed)

        assert code == 0, messages
        assert messages[-1]["type"] == "complete"
        assert not tree.exists()

    @pytest.mark.parametrize("kinds", [("branch",), ("branch", "tag")], ids=["branch", "and-tag"])
    def test_refs_named_like_an_operation_under_way_are_no_reason_to_refuse(
        self, worktree_repo: tuple[Path, str], kinds: tuple[str, ...]
    ) -> None:
        # Short names expand to branches and tags, so a branch called
        # MERGE_HEAD would look like a merge under way in every worktree.
        # Given a branch and a tag of that name, git names neither.
        root, commit = worktree_repo
        for name in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD"):
            for kind in kinds:
                _git(root, kind, name)
        tree = root / ".worktrees" / commit
        _git(root, "worktree", "add", "--detach", str(tree), commit)

        code, messages = self._run(root, commit)

        assert code == 0, messages
        assert messages[-1]["type"] == "complete"
        assert not tree.exists()

    def _commit_only_its_reflog_holds(self, root: Path, commit: str) -> tuple[Path, str]:
        """Keep ``.worktrees/<commit>``, with a commit made there that only its reflog holds."""
        tree = root / ".worktrees" / commit
        _git(root, "worktree", "add", "--detach", str(tree), commit)
        (tree / "engines" / "scripted" / "notes.txt").write_text("work in progress\n")
        _git(tree, "commit", "-qam", "my work")
        mine = _git(tree, "rev-parse", "HEAD").strip()
        _git(tree, "checkout", "-q", "--detach", commit)
        return tree, mine

    def test_a_commit_another_runs_worktree_holds_is_no_holder(
        self, worktree_repo: tuple[Path, str]
    ) -> None:
        # As when another run is building that commit: it removes that
        # worktree at its end, and the commit would go with it.
        root, commit = worktree_repo
        tree, mine = self._commit_only_its_reflog_holds(root, commit)
        _git(root, "worktree", "add", "--detach", str(root / ".worktrees" / mine), mine)

        code, messages = self._run(root, commit)

        self._assert_refused(code, messages, commit, self._ONLY_IT_HOLDS)
        assert tree.exists()
        assert mine in _git(tree, "reflog", "--format=%H")

    def test_a_commit_only_a_worktree_git_would_prune_holds_is_no_holder(
        self, worktree_repo: tuple[Path, str], tmp_path: Path
    ) -> None:
        # Its directory was deleted by hand: the next git worktree prune, or
        # gc's own, deletes its git directory, and its HEAD with it.
        root, commit = worktree_repo
        tree, mine = self._commit_only_its_reflog_holds(root, commit)
        gone = tmp_path / "gone"
        _git(root, "worktree", "add", "--detach", str(gone), mine)
        shutil.rmtree(gone)

        code, messages = self._run(root, commit)

        self._assert_refused(code, messages, commit, self._ONLY_IT_HOLDS)
        assert tree.exists()

    def test_a_worktree_of_a_repository_that_moved_is_repaired_then_checked_again(
        self, worktree_repo: tuple[Path, str], tmp_path: Path
    ) -> None:
        # Both links name where the repository was. Deleted and pruned, as
        # git's remedies would have it, the worktree would take the commit
        # only its reflog holds with it; repaired, it's checked as any other.
        root, commit = worktree_repo
        _, mine = self._commit_only_its_reflog_holds(root, commit)
        moved = tmp_path / "moved"
        root.rename(moved)
        tree = moved / ".worktrees" / commit
        log = tmp_path / "runner.log"

        code, messages = self._run(moved, commit, log=log)

        self._assert_refused(code, messages, commit, "git doesn't list it at this path")
        repair = f"git -C {moved} worktree repair {tree}"
        assert repair in log.read_text()
        assert f"git keeps its git directory as worktrees/{commit}" in log.read_text()

        _git(moved, "worktree", "repair", str(tree))
        code, messages = self._run(moved, commit, log=log)

        self._assert_refused(code, messages, commit, self._ONLY_IT_HOLDS)
        assert f"{mine} is one" in log.read_text()

    def test_ignored_files_are_named_in_the_advice_to_remove_a_worktree_on_a_branch(
        self, worktree_repo: tuple[Path, str], tmp_path: Path
    ) -> None:
        # git worktree remove deletes them without a word.
        root, commit = worktree_repo
        (root / ".gitignore").write_text(".worktrees/\nbuild/\nlocal_docs/\n.env\n")
        _git(root, "commit", "-qam", "ignore notes and secrets")
        commit = _git(root, "rev-parse", "HEAD").strip()
        tree = root / ".worktrees" / commit
        _git(root, "worktree", "add", "-b", "mine", str(tree), commit)
        (tree / "local_docs").mkdir()
        (tree / "local_docs" / "handover.md").write_text("my notes\n")
        (tree / ".env").write_text("SECRET=mine\n")
        log = tmp_path / "runner.log"

        code, messages = self._run(root, commit, log=log)

        self._assert_refused(code, messages, commit, "it has branch mine checked out")
        assert (
            "Removing it also deletes the ignored files it holds outside the engines' "
            "directories (.env, local_docs/)"
        ) in log.read_text()

    def test_an_engine_registered_at_the_top_holds_no_notes(
        self, worktree_repo: tuple[Path, str]
    ) -> None:
        # The registry allows "." as an engine's directory, which would make
        # every ignored file build output.
        root, _ = worktree_repo
        (root / ".gitignore").write_text(".worktrees/\nbuild/\nlocal_docs/\n")
        _git(root, "add", ".gitignore")
        commit = _recommit_entry(root, dir=".")
        tree = root / ".worktrees" / commit
        _git(root, "worktree", "add", "--detach", str(tree), commit)
        (tree / "local_docs").mkdir()
        (tree / "local_docs" / "handover.md").write_text("my notes\n")

        code, messages = self._run(root, commit)

        self._assert_refused(code, messages, commit, "ignored files outside the engines'")
        assert (tree / "local_docs" / "handover.md").read_text() == "my notes\n"

    def test_files_the_operating_system_leaves_are_no_reason_to_refuse(
        self, worktree_repo: tuple[Path, str]
    ) -> None:
        # As macOS's Finder leaves .DS_Store wherever it shows a folder.
        root, _ = worktree_repo
        (root / ".gitignore").write_text(".worktrees/\nbuild/\n.DS_Store\n")
        _git(root, "commit", "-qam", "ignore Finder's files")
        commit = _git(root, "rev-parse", "HEAD").strip()
        tree = root / ".worktrees" / commit
        _git(root, "worktree", "add", "--detach", str(tree), commit)
        (tree / ".DS_Store").write_text("finder\n")
        (tree / "engines" / ".DS_Store").write_text("finder\n")

        code, messages = self._run(root, commit)

        assert code == 0, messages
        assert messages[-1]["type"] == "complete"
        assert not tree.exists()

    def test_git_without_a_null_separated_worktree_list_still_reuses_a_clean_checkout(
        self, worktree_repo: tuple[Path, str], tmp_path: Path
    ) -> None:
        # git before 2.36 exits 129 on worktree list -z, as this stand-in does.
        root, commit = worktree_repo
        tree = root / ".worktrees" / commit
        _git(root, "worktree", "add", "--detach", str(tree), commit)
        bin_dir = tmp_path / "old-git"
        bin_dir.mkdir()
        real = shutil.which("git")
        assert real is not None
        (bin_dir / "git").write_text(
            "#!/bin/sh\n"
            'case " $* " in *" worktree list "*" -z "*) '
            'echo "error: unknown switch \\`z\'" >&2; exit 129;; esac\n'
            f'exec {shlex.quote(real)} "$@"\n'
        )
        (bin_dir / "git").chmod(0o755)
        path = f"{bin_dir}{os.pathsep}{os.environ['PATH']}"

        code, messages = self._run(root, commit, env={"PATH": path})

        assert code == 0, messages
        assert messages[-1]["type"] == "complete"
        assert not tree.exists()

    def test_a_deleted_worktree_git_still_has_registered_keeps_its_commits(
        self, worktree_repo: tuple[Path, str], tmp_path: Path
    ) -> None:
        # git worktree add refuses it, and its advice, to prune it, would
        # delete the git directory, and the commit only its reflog holds.
        root, commit = worktree_repo
        tree, mine = self._commit_only_its_reflog_holds(root, commit)
        shutil.rmtree(tree)
        log = tmp_path / "runner.log"

        code, messages = self._run(root, commit, log=log)

        assert code == 1, messages
        last = str(messages[-1]["message"])
        assert f"the worktree directory for commit {commit} is gone" in last
        assert "prune" not in last
        assert f"git -C {root} reflog worktrees/{commit}/HEAD" in log.read_text()
        assert mine in _git(root, "rev-list", "--walk-reflogs", f"worktrees/{commit}/HEAD", "--")

    def test_a_failing_post_checkout_hook_is_no_worktree_that_has_gone(
        self, worktree_repo: tuple[Path, str], tmp_path: Path
    ) -> None:
        # git keeps the worktree it made when the hook fails, and exits 1.
        # The run stops on it, and removes the worktree, as one it made.
        root, commit = worktree_repo
        hooks = root / _git(root, "rev-parse", "--git-path", "hooks").strip()
        hooks.mkdir(parents=True, exist_ok=True)
        (hooks / "post-checkout").write_text("#!/bin/sh\necho the hook failed >&2\nexit 1\n")
        (hooks / "post-checkout").chmod(0o755)
        log = tmp_path / "runner.log"

        code, messages = self._run(root, commit, log=log)

        assert code == 1, messages
        last = str(messages[-1]["message"])
        assert f"git couldn't check out commit {commit}: the runner's log has its reason" in last
        assert "the hook failed" in log.read_text()
        assert not (root / ".worktrees" / commit).exists()
        assert list(_registered(root)) == [root.resolve()]

    def test_a_worktree_the_run_made_that_someone_locked_is_left(
        self, worktree_repo: tuple[Path, str], tmp_path: Path
    ) -> None:
        # Here the engine locks the worktree it runs from as it starts, and
        # writes a note there, as someone keeping it would.
        root, _ = worktree_repo
        script = root / "engines" / "scripted" / "lock-and-play.sh"
        engine = shlex.join([sys.executable, str(_SCRIPTED_ENGINE)])
        script.write_text(
            "#!/bin/sh\n"
            'top="$(git -C "$(dirname "$0")" rev-parse --show-toplevel)"\n'
            'git -C "$top" worktree lock --reason keep "$top" 2>/dev/null\n'
            'echo mine > "$top/notes.txt"\n'
            f"exec {engine}\n"
        )
        script.chmod(0o755)
        _git(root, "add", str(script))
        commit = _recommit_entry(root, run="lock-and-play.sh")
        tree = root / ".worktrees" / commit
        log = tmp_path / "runner.log"

        code, messages = self._run(root, commit, log=log)

        assert code == 0, messages
        assert messages[-1]["type"] == "complete"
        assert (tree / "notes.txt").read_text() == "mine\n"
        assert "locked" in _registered(root)[tree.resolve()][-1]
        assert "Failed to remove worktree" in log.read_text()

    def test_a_commit_a_run_worktree_in_another_checkout_holds_is_no_holder(
        self, worktree_repo: tuple[Path, str], tmp_path: Path
    ) -> None:
        # A linked checkout shares this one's registry, and a run there
        # removes its .worktrees/<sha> at its end just the same.
        root, commit = worktree_repo
        linked = tmp_path / "linked"
        _git(root, "worktree", "add", "--detach", str(linked), commit)
        _add_initial_position_book(linked)
        tree, mine = self._commit_only_its_reflog_holds(linked, commit)
        _git(root, "worktree", "add", "--detach", str(root / ".worktrees" / mine), mine)

        code, messages = self._run(linked, commit)

        self._assert_refused(code, messages, commit, self._ONLY_IT_HOLDS)
        assert tree.exists()
        assert mine in _git(tree, "reflog", "--format=%H")

    def test_a_commit_a_run_worktree_through_a_linked_worktrees_directory_holds_is_no_holder(
        self, worktree_repo: tuple[Path, str], tmp_path: Path
    ) -> None:
        # .worktrees can be a symbolic link, say to a bigger disk: git
        # records the directory it leads to, and a run removes its worktree
        # there at its end just the same.
        root, commit = worktree_repo
        bigger = tmp_path / "bigger"
        bigger.mkdir()
        (root / ".worktrees").symlink_to(bigger, target_is_directory=True)
        tree, mine = self._commit_only_its_reflog_holds(root, commit)
        _git(root, "worktree", "add", "--detach", str(root / ".worktrees" / mine), mine)
        assert (bigger / mine).resolve() in _registered(root)

        code, messages = self._run(root, commit)

        self._assert_refused(code, messages, commit, self._ONLY_IT_HOLDS)
        assert tree.exists()
        assert mine in _git(tree, "reflog", "--format=%H")

    def test_a_worktree_that_cannot_be_looked_at_is_neither_checked_out_over_nor_removed(
        self, worktree_repo: tuple[Path, str], tmp_path: Path
    ) -> None:
        # Someone's locked worktree, with changes, where the run can't look,
        # as on a drive that has dropped for a moment. Here no one can look
        # into .worktrees until a stand-in git opens it again, once git
        # worktree add has failed there, as the drive comes back.
        if os.geteuid() == 0:
            pytest.skip("root can look into any directory")
        root, commit = worktree_repo
        tree = root / ".worktrees" / commit
        _git(root, "worktree", "add", "--detach", str(tree), commit)
        _git(root, "worktree", "lock", "--reason", "mine", str(tree))
        (tree / "engines" / "scripted" / "notes.txt").write_text("my changes\n")
        (tree / "mine.txt").write_text("my notes\n")
        bin_dir = tmp_path / "comes-back"
        bin_dir.mkdir()
        real = shlex.quote(shutil.which("git") or "git")
        (bin_dir / "git").write_text(
            "#!/bin/sh\n"
            'case " $* " in\n'
            f'  *" worktree add "*) {real} "$@"; code=$?\n'
            f"    chmod 755 {shlex.quote(str(root / '.worktrees'))}; exit $code;;\n"
            "esac\n"
            f'exec {real} "$@"\n'
        )
        (bin_dir / "git").chmod(0o755)
        log = tmp_path / "runner.log"
        (root / ".worktrees").chmod(0)
        try:
            code, messages = self._run(
                root, commit, log=log, env={"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}
            )
        finally:
            (root / ".worktrees").chmod(0o755)

        assert code == 1, messages
        last = str(messages[-1]["message"])
        assert f"the worktree directory for commit {commit} can't be looked at" in last
        assert ".worktrees" not in last
        assert "Creating worktree" not in log.read_text()
        assert (tree / "mine.txt").read_text() == "my notes\n"
        assert (tree / "engines" / "scripted" / "notes.txt").read_text() == "my changes\n"
        assert "locked" in _registered(root)[tree.resolve()][-1]

    def test_the_advice_for_a_worktree_git_cannot_open_clears_its_path_alone(
        self, worktree_repo: tuple[Path, str], tmp_path: Path
    ) -> None:
        # Another worktree whose directory git can't find, as one on a drive
        # that isn't mounted, or one another view of the checkout repaired,
        # holds a commit only its reflog does: a prune would delete its git
        # directory, and the commit with it. The advice, followed, doesn't.
        root, commit = worktree_repo
        gone = tmp_path / "gone"
        _git(root, "worktree", "add", "--detach", str(gone), commit)
        (gone / "engines" / "scripted" / "notes.txt").write_text("elsewhere\n")
        _git(gone, "commit", "-qam", "elsewhere")
        theirs = _git(gone, "rev-parse", "HEAD").strip()
        _git(gone, "checkout", "-q", "--detach", commit)
        shutil.rmtree(gone)
        tree = root / ".worktrees" / commit
        _git(root, "worktree", "add", "--detach", str(tree), commit)
        (tree / ".git").unlink()
        log = tmp_path / "runner.log"

        code, messages = self._run(root, commit, log=log)

        self._assert_refused(code, messages, commit, "git can't open it")
        logged = log.read_text()
        assert f"Then delete it, and `git -C {root} worktree remove {tree}` deletes" in logged
        assert "Don't run `git worktree prune` to clear it" in logged
        shutil.rmtree(tree)
        _git(root, "worktree", "remove", str(tree))
        assert theirs in _git(root, "rev-list", "--walk-reflogs", "worktrees/gone/HEAD", "--")
        assert sorted(_registered(root)) == sorted([root.resolve(), gone.resolve()])

    @pytest.mark.parametrize(
        ("ref_format", "reason"),
        [("files", "git can't read its HEAD"), ("reftable", "git can't open it")],
    )
    def test_the_advice_for_a_worktree_whose_head_git_cannot_read_finds_what_it_holds(
        self, worktree_repo: tuple[Path, str], tmp_path: Path, ref_format: str, reason: str
    ) -> None:
        # Its HEAD's reflog holds one commit, and its own ref another, which
        # has no reflog, and which git worktree remove would delete with its
        # git directory. With its HEAD file damaged, git won't open that git
        # directory, nor, keeping its refs as files, read that reflog. A
        # reftable repository keeps no refs as files, and its worktrees'
        # HEAD files only name a branch that can't exist. The advice, followed
        # as printed, finds both commits all the same.
        root, commit = worktree_repo
        if ref_format == "reftable":
            migrated = subprocess.run(
                ["git", "-C", str(root), "refs", "migrate", "--ref-format=reftable"],
                capture_output=True,
                text=True,
                timeout=30,
            )
            if migrated.returncode != 0:
                pytest.skip(f"this git can't keep refs in a reftable: {migrated.stderr.strip()}")
        tree, mine = self._commit_only_its_reflog_holds(root, commit)
        tree_object = _git(root, "rev-parse", f"{commit}^{{tree}}").strip()
        kept = _git(
            root, "commit-tree", "-m", "only its own ref holds this", "-p", commit, tree_object
        ).strip()
        _git(tree, "update-ref", "refs/worktree/keep", kept)
        git_dir = root / ".git" / "worktrees" / commit
        assert git_dir.samefile(_git(tree, "rev-parse", "--absolute-git-dir").strip())
        (git_dir / "HEAD").write_text("damaged\n")
        log = tmp_path / "runner.log"

        code, messages = self._run(root, commit, log=log)

        self._assert_refused(code, messages, commit, reason)
        logged = log.read_text()
        restore = f"echo 'ref: refs/heads/.invalid' > {git_dir / 'HEAD'}"
        own_refs = f"git --git-dir={git_dir} for-each-ref {' '.join(_OWN_REFS)}"
        reflogs = f"git --git-dir={git_dir} rev-list --no-walk --reflog --single-worktree"
        for command in (restore, own_refs, reflogs):
            assert f"`{command}`" in logged
        (git_dir / "HEAD").write_text("ref: refs/heads/.invalid\n")
        listed = [
            subprocess.run(
                shlex.split(command), capture_output=True, text=True, timeout=30, check=True
            ).stdout
            for command in (own_refs, reflogs)
        ]
        assert kept in listed[0]
        assert mine in listed[1].split()

    @pytest.mark.parametrize("ref_format", ["files", "reftable"])
    def test_the_advice_for_a_git_directory_with_a_damaged_commondir_spares_its_head(
        self, worktree_repo: tuple[Path, str], tmp_path: Path, ref_format: str
    ) -> None:
        # git won't open a git directory whose commondir file doesn't name
        # the repository's, whatever its HEAD holds. Written over, that HEAD
        # would be lost, and git still couldn't open it. The advice, followed
        # as printed, mends the commondir file, and finds both commits.
        root, commit = worktree_repo
        if ref_format == "reftable":
            migrated = subprocess.run(
                ["git", "-C", str(root), "refs", "migrate", "--ref-format=reftable"],
                capture_output=True,
                text=True,
                timeout=30,
            )
            if migrated.returncode != 0:
                pytest.skip(f"this git can't keep refs in a reftable: {migrated.stderr.strip()}")
        tree, mine = self._commit_only_its_reflog_holds(root, commit)
        tree_object = _git(root, "rev-parse", f"{commit}^{{tree}}").strip()
        kept = _git(
            root, "commit-tree", "-m", "only its own ref holds this", "-p", commit, tree_object
        ).strip()
        _git(tree, "update-ref", "refs/worktree/keep", kept)
        git_dir = root / ".git" / "worktrees" / commit
        head = (git_dir / "HEAD").read_text()
        (git_dir / "commondir").write_text("garbage\n")
        log = tmp_path / "runner.log"

        code, messages = self._run(root, commit, log=log)

        self._assert_refused(code, messages, commit, "git can't open it")
        logged = log.read_text()
        assert f"`echo ../.. > {git_dir / 'commondir'}` mends it" in logged
        assert "refs/heads/.invalid' >" not in logged
        assert (git_dir / "HEAD").read_text() == head
        (git_dir / "commondir").write_text("../..\n")
        reflog = _git(root, "reflog", "--format=%H", f"worktrees/{commit}/HEAD")
        own = subprocess.run(
            ["git", f"--git-dir={git_dir}", "for-each-ref", *_OWN_REFS],
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        ).stdout
        assert mine in reflog.split()
        assert kept in own

    def test_notes_in_a_directory_named_like_the_files_macos_leaves_are_left_alone(
        self, worktree_repo: tuple[Path, str]
    ) -> None:
        # macOS leaves ._ files, never directories, and a common ignore
        # template's ._* takes in a directory as well.
        root, _ = worktree_repo
        (root / ".gitignore").write_text(".worktrees/\nbuild/\n._*\n")
        _git(root, "commit", "-qam", "ignore the files macOS leaves")
        commit = _git(root, "rev-parse", "HEAD").strip()
        tree = root / ".worktrees" / commit
        _git(root, "worktree", "add", "--detach", str(tree), commit)
        (tree / "._drafts").mkdir()
        (tree / "._drafts" / "plan.md").write_text("my plan\n")

        code, messages = self._run(root, commit)

        self._assert_refused(code, messages, commit, "ignored files outside the engines'")
        assert (tree / "._drafts" / "plan.md").read_text() == "my plan\n"

    def test_build_output_of_an_engine_the_run_does_not_play_is_build_output(
        self, worktree_repo: tuple[Path, str]
    ) -> None:
        # As in a worktree kept after a run that played two engines at its
        # commit, used by one that plays one of them.
        root, _ = worktree_repo
        entries = json.loads((root / "engines.json").read_text())
        other = {**entries[0], "id": "other", "name": "other", "dir": "engines/other"}
        (root / "engines" / "other").mkdir()
        (root / "engines" / "other" / "notes.txt").write_text("committed\n")
        (root / "engines.json").write_text(json.dumps([entries[0], other]))
        _git(root, "add", "engines.json", "engines/other")
        _git(root, "commit", "-qm", "another engine")
        commit = _git(root, "rev-parse", "HEAD").strip()
        tree = root / ".worktrees" / commit
        _git(root, "worktree", "add", "--detach", str(tree), commit)
        (tree / "engines" / "other" / "build").mkdir()
        (tree / "engines" / "other" / "build" / "engine").write_text("built\n")

        code, messages = self._run(root, commit)

        assert code == 0, messages
        assert messages[-1]["type"] == "complete"
        assert not tree.exists()

    def test_a_registration_nothing_can_be_looked_at_holds_no_run_up(
        self, worktree_repo: tuple[Path, str], tmp_path: Path
    ) -> None:
        # As one in a folder macOS protects, or on a network mount that has
        # dropped: git takes any error looking at it as its being gone.
        if os.geteuid() == 0:
            pytest.skip("root can look into any directory")
        root, commit = worktree_repo
        shut = tmp_path / "shut"
        _git(root, "worktree", "add", "--detach", str(shut / "wt"), commit)
        tree = root / ".worktrees" / commit
        _git(root, "worktree", "add", "--detach", str(tree), commit)
        shut.chmod(0)
        try:
            code, messages = self._run(root, commit)
        finally:
            shut.chmod(0o755)

        assert code == 0, messages
        assert messages[-1]["type"] == "complete"
        assert not tree.exists()

    def test_git_that_lists_no_locks_still_leaves_a_locked_worktree_alone(
        self, worktree_repo: tuple[Path, str], tmp_path: Path
    ) -> None:
        # git before 2.31 lists neither locks nor what it would prune, and,
        # before 2.36, can't list with -z, as this stand-in can't.
        root, commit = worktree_repo
        tree = root / ".worktrees" / commit
        _git(root, "worktree", "add", "--detach", str(tree), commit)
        _git(root, "worktree", "lock", "--reason", "mine", str(tree))
        bin_dir = tmp_path / "old-git"
        bin_dir.mkdir()
        real = shutil.which("git")
        assert real is not None
        (bin_dir / "git").write_text(
            "#!/bin/sh\n"
            'case " $* " in\n'
            '  *" worktree list "*" -z "*) echo "error: unknown switch \\`z\'" >&2; exit 129;;\n'
            f'  *" worktree list "*) out=$({shlex.quote(real)} "$@") || exit $?\n'
            "    printf '%s\\n\\n' \"$out\" | grep -v -e '^locked' -e '^prunable'; exit 0;;\n"
            "esac\n"
            f'exec {shlex.quote(real)} "$@"\n'
        )
        (bin_dir / "git").chmod(0o755)
        path = f"{bin_dir}{os.pathsep}{os.environ['PATH']}"
        assert (
            "locked"
            not in subprocess.run(
                [str(bin_dir / "git"), "-C", str(root), "worktree", "list", "--porcelain"],
                capture_output=True,
                text=True,
                check=True,
            ).stdout
        )

        code, messages = self._run(root, commit, env={"PATH": path})

        self._assert_refused(code, messages, commit, "it's locked")
        assert tree.exists()

    def test_a_registry_that_is_not_utf8_is_one_that_cannot_be_read(
        self, worktree_repo: tuple[Path, str], tmp_path: Path
    ) -> None:
        # So the run reads the repository's, as for one that isn't JSON, and
        # none of the codec's words reach the error line.
        root, _ = worktree_repo
        current = (root / "engines.json").read_bytes()
        (root / "engines.json").write_bytes('[{"id": "café"}]'.encode("latin-1"))
        _git(root, "commit", "-qam", "a registry in Latin-1")
        commit = _git(root, "rev-parse", "HEAD").strip()
        (root / "engines.json").write_bytes(current)
        log = tmp_path / "runner.log"

        code, messages = self._run(root, commit, log=log)

        assert code == 0, messages
        assert messages[-1]["type"] == "complete"
        assert "falling back" in log.read_text()


def _recommit_entry(root: Path, **changes: str) -> str:
    """Commit the scripted engine's registry entry with ``changes`` made, and return the commit."""
    entries = json.loads((root / "engines.json").read_text())
    entries[0].update(changes)
    (root / "engines.json").write_text(json.dumps(entries))
    _git(root, "commit", "-qam", f"the engine, with {', '.join(changes)} changed")
    return _git(root, "rev-parse", "HEAD").strip()


class TestNamingTheCommit:
    """The runner resolves both specs' commits first, and says why one doesn't resolve."""

    @staticmethod
    def _run(
        root: Path,
        base: str,
        test: str,
        *,
        log: Path | None = None,
        env: dict[str, str] | None = None,
    ) -> tuple[int, list[dict[str, object]]]:
        return _run_cli(
            root,
            60,
            *("--base", base, "--test", test),
            *("--tc", "movetime=10", "--max-games", "2"),
            log=log,
            env=env,
        )

    def test_a_name_that_does_not_resolve_stops_the_run_before_anything_is_built(
        self, worktree_repo: tuple[Path, str], tmp_path: Path
    ) -> None:
        # The base is resolved first, but neither is checked out until both are.
        root, _ = worktree_repo
        built = tmp_path / "built"
        commit = _recommit_entry(root, build=f"touch {shlex.quote(str(built))}")

        code, messages = self._run(root, f"scripted:{commit}", "scripted:no-such-name")

        assert code == 1, messages
        assert messages[-1]["type"] == "error"
        assert "'no-such-name' doesn't name a commit in this repository" in str(
            messages[-1]["message"]
        )
        assert not built.exists()
        assert not (root / ".worktrees").exists()

    def test_a_name_two_commits_share_is_refused_with_both_named_in_the_log(
        self, worktree_repo: tuple[Path, str], tmp_path: Path
    ) -> None:
        # The web UI's commit field suggests an abbreviated name. Made the
        # same way every time, these commits include two whose names share
        # their first four characters.
        root, _ = worktree_repo
        stream = "".join(
            f"commit refs/heads/many\ncommitter t <t@invalid> 0 +0000\ndata {len(m)}\n{m}\n"
            for m in (f"commit {n}\n" for n in range(1000))
        )
        subprocess.run(
            ["git", "-C", str(root), "fast-import", "--quiet"],
            input=stream,
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
        )
        names = _git(root, "rev-list", "many").split()
        shared = min(name[:4] for name in names if sum(n.startswith(name[:4]) for n in names) > 1)
        log = tmp_path / "runner.log"

        code, messages = self._run(root, "scripted", f"scripted:{shared}", log=log)

        assert code == 1, messages
        assert f"'{shared}' is the start of more than one commit's name in this repository" in str(
            messages[-1]["message"]
        )
        logged = log.read_text()
        assert all(name[:7] in logged for name in names if name.startswith(shared))

    def test_a_repository_git_will_not_open_is_reported_with_gits_reason_in_the_log(
        self, worktree_repo: tuple[Path, str], tmp_path: Path
    ) -> None:
        # git says why, and how to trust it, but only in the log.
        root, commit = worktree_repo
        log = tmp_path / "runner.log"

        code, messages = self._run(
            root,
            "scripted",
            f"scripted:{commit}",
            log=log,
            env={"GIT_TEST_ASSUME_DIFFERENT_OWNER": "1"},
        )

        assert code == 1, messages
        last = str(messages[-1]["message"])
        assert f"git couldn't look up '{commit}' in this repository" in last
        assert "safe.directory" not in last
        assert "safe.directory" in log.read_text()

    @pytest.mark.parametrize(
        "config",
        [
            {
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "safe.directory",
                "GIT_CONFIG_VALUE_0": "*",
            },
            {"GIT_CONFIG_PARAMETERS": "'safe.directory'='*'"},
        ],
        ids=["count", "parameters"],
    )
    def test_git_config_passed_in_the_environment_reaches_every_git_call(
        self, worktree_repo: tuple[Path, str], config: dict[str, str]
    ) -> None:
        # As in a container where someone else owns the checkout, and the
        # environment trusts it. git keeps such config when it moves into
        # another repository, and so does the runner.
        root, commit = worktree_repo
        tree = root / ".worktrees" / commit
        _git(root, "worktree", "add", "--detach", str(tree), commit)

        code, messages = self._run(
            root,
            f"scripted:{commit}",
            "scripted",
            env={"GIT_TEST_ASSUME_DIFFERENT_OWNER": "1", **config},
        )

        assert code == 0, messages
        assert messages[-1]["type"] == "complete"
        assert not tree.exists()

    def test_a_name_both_a_tag_and_a_branch_have_is_refused(
        self, worktree_repo: tuple[Path, str]
    ) -> None:
        # git takes the tag without a word, and the result would be credited
        # to the branch's commit.
        root, commit = worktree_repo
        (root / "engines" / "scripted" / "notes.txt").write_text("tagged\n")
        _git(root, "commit", "-qam", "tagged")
        _git(root, "tag", "v1")
        _git(root, "branch", "v1", commit)

        code, messages = self._run(root, "scripted", "scripted:v1")

        assert code == 1, messages
        assert [m for m in messages if m["type"] in ("game_result", "complete")] == []
        assert (
            "'v1' could mean refs/tags/v1 or refs/heads/v1, and git would take refs/tags/v1: give "
            "the full name of the one you mean"
        ) in str(messages[-1]["message"])
        assert not (root / ".worktrees").exists()

    def test_the_branch_checked_out_before_whose_name_a_tag_has_too_is_refused(
        self, worktree_repo: tuple[Path, str]
    ) -> None:
        # git expands @{-1} to the branch's name, then weighs the tag first.
        root, commit = worktree_repo
        _git(root, "branch", "v1", commit)
        (root / "engines" / "scripted" / "notes.txt").write_text("tagged\n")
        _git(root, "commit", "-qam", "tagged")
        _git(root, "tag", "v1")
        _git(root, "checkout", "-q", "v1")
        _git(root, "checkout", "-q", "--detach", commit)

        code, messages = self._run(root, "scripted", "scripted:@{-1}")

        assert code == 1, messages
        assert "'@{-1}' could mean more than one ref" in str(messages[-1]["message"])
        assert not (root / ".worktrees").exists()

    def test_a_tag_the_filesystem_finds_for_a_branchs_name_in_another_case_is_refused(
        self, worktree_repo: tuple[Path, str]
    ) -> None:
        # As on macOS's default filesystem, where git finds the file of a
        # loose tag Release for the name release.
        root, commit = worktree_repo
        _git(root, "branch", "release", commit)
        (root / "engines" / "scripted" / "notes.txt").write_text("tagged\n")
        _git(root, "commit", "-qam", "tagged")
        _git(root, "tag", "Release")
        tags = root / ".git" / "refs" / "tags"
        if not (tags / "release").exists():
            pytest.skip("this filesystem tells a name's cases apart")

        code, messages = self._run(root, "scripted", "scripted:release")

        assert code == 1, messages
        assert "'release' could mean more than one ref" in str(messages[-1]["message"])
        assert not (root / ".worktrees").exists()

    @pytest.mark.parametrize("suffix", ["@{0}", "@{1}", "@{u}"])
    def test_a_branchs_reflog_and_upstream_are_read_though_a_tag_has_its_name(
        self, worktree_repo: tuple[Path, str], suffix: str
    ) -> None:
        # A tag has no reflog unless it's made with --create-reflog, nor an
        # upstream: git reads the branch's, and says nothing.
        root, commit = worktree_repo
        _git(root, "tag", "v1")
        (root / "engines" / "scripted" / "notes.txt").write_text("on the branch\n")
        _git(root, "commit", "-qam", "on the branch")
        _git(root, "branch", "v1", commit)
        _git(root, "branch", "-f", "v1", "HEAD")
        _git(root, "update-ref", "refs/remotes/origin/v1", commit)
        _git(root, "config", "remote.origin.url", "https://example.invalid/repo.git")
        _git(root, "config", "remote.origin.fetch", "+refs/heads/*:refs/remotes/origin/*")
        _git(root, "branch", "-q", "--set-upstream-to=origin/v1", "v1")

        code, messages = self._run(root, "scripted", f"scripted:v1{suffix}")

        assert code == 0, messages
        assert messages[-1]["type"] == "complete"

    def test_a_tag_named_like_the_start_of_a_blobs_name_is_played(
        self, worktree_repo: tuple[Path, str], tmp_path: Path
    ) -> None:
        # git warns, since the name is also the start of an object's name, but
        # no commit's: the tag is the only commit it could mean.
        root, commit = worktree_repo
        blob = subprocess.run(
            ["git", "-C", str(root), "hash-object", "-w", "--stdin"],
            input="a blob\n",
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        name = blob[:4]
        _git(root, "tag", name, commit)
        warned = subprocess.run(
            [
                "git",
                "-C",
                str(root),
                "rev-parse",
                "--verify",
                "--end-of-options",
                f"{name}^{{commit}}",
            ],
            capture_output=True,
            text=True,
            env={**os.environ, "LC_ALL": "C"},
            check=True,
        ).stderr
        assert "is ambiguous" in warned

        code, messages = self._run(root, "scripted", f"scripted:{name}")

        assert code == 0, messages
        assert messages[-1]["type"] == "complete"

    def test_a_whole_sha_a_branch_has_as_its_name_is_played(
        self, worktree_repo: tuple[Path, str]
    ) -> None:
        # git takes the object for a whole SHA, and warns of the branch.
        root, commit = worktree_repo
        (root / "engines" / "scripted" / "notes.txt").write_text("elsewhere\n")
        _git(root, "commit", "-qam", "elsewhere")
        _git(root, "update-ref", f"refs/heads/{commit}", "HEAD")

        code, messages = self._run(root, "scripted", f"scripted:{commit}")

        assert code == 0, messages
        assert messages[-1]["type"] == "complete"

    def test_a_commit_git_cannot_read_is_not_blamed_on_its_name(
        self, worktree_repo: tuple[Path, str], tmp_path: Path
    ) -> None:
        # git exits 128 for a corrupt object, as for a reflog entry past its
        # end: only its words tell them apart.
        root, _ = worktree_repo
        _git(root, "checkout", "-q", "-b", "side")
        (root / "engines" / "scripted" / "notes.txt").write_text("side\n")
        _git(root, "commit", "-qam", "side")
        side = _git(root, "rev-parse", "HEAD").strip()
        _git(root, "checkout", "-q", "-")
        stored = root / ".git" / "objects" / side[:2] / side[2:]
        stored.chmod(0o644)
        stored.write_bytes(b"garbage")
        log = tmp_path / "runner.log"

        code, messages = self._run(root, "scripted", "scripted:side", log=log)

        assert code == 1, messages
        assert (
            "git couldn't look up 'side' in this repository: the runner's log has its reason"
        ) in str(messages[-1]["message"])
        assert "is corrupt" in log.read_text()

    def test_a_reflog_entry_past_its_end_names_no_commit(
        self, worktree_repo: tuple[Path, str], tmp_path: Path
    ) -> None:
        # git exits 128 for it, not 1, and says why only without --quiet.
        root, _ = worktree_repo
        log = tmp_path / "runner.log"

        code, messages = self._run(root, "scripted", "scripted:HEAD@{5}", log=log)

        assert code == 1, messages
        assert "'HEAD@{5}' doesn't name a commit in this repository" in str(messages[-1]["message"])
        logged = log.read_text()
        assert "git can't resolve 'HEAD@{5}' (exit 128): fatal: log for 'HEAD' only has" in logged

    def test_an_entry_of_an_emptied_reflog_names_no_commit(
        self, worktree_repo: tuple[Path, str], tmp_path: Path
    ) -> None:
        # As after git reflog expire: git exits 128 for it too, and says the
        # log is empty, not how many entries it has.
        root, _ = worktree_repo
        _git(root, "commit", "-q", "--allow-empty", "-m", "another")
        _git(root, "reflog", "expire", "--expire=now", "--all")
        log = tmp_path / "runner.log"

        code, messages = self._run(root, "scripted", "scripted:@{1}", log=log)

        assert code == 1, messages
        assert "'@{1}' doesn't name a commit in this repository" in str(messages[-1]["message"])
        assert "is empty" in log.read_text()

    @pytest.mark.parametrize("suffix", ["", "~1"])
    def test_a_tag_named_after_its_own_commits_short_sha_is_played(
        self, worktree_repo: tuple[Path, str], suffix: str
    ) -> None:
        # git warns of it, as a ref named like the start of an object's name,
        # but the only commit it could mean is the one the tag names.
        root, _ = worktree_repo
        _git(root, "commit", "-q", "--allow-empty", "-m", "tagged")
        tagged = _git(root, "rev-parse", "HEAD").strip()
        _git(root, "tag", tagged[:8])

        code, messages = self._run(root, "scripted", f"scripted:{tagged[:8]}{suffix}")

        assert code == 0, messages
        assert messages[-1]["type"] == "complete"

    @pytest.mark.parametrize("tag_has_a_reflog", [False, True], ids=["tag", "tag-with-reflog"])
    def test_a_hex_named_branchs_reflog_is_read_whatever_commit_shares_its_start(
        self, worktree_repo: tuple[Path, str], tag_has_a_reflog: bool
    ) -> None:
        # git warns, reading the name as an object's too, but an object has
        # no reflog. Nor has a tag of that name, unless it was made with
        # --create-reflog: then git reads the tag's, first, and the name is
        # refused.
        root, first = worktree_repo
        _git(root, "commit", "-q", "--allow-empty", "-m", "another")
        other = _git(root, "rev-parse", "HEAD").strip()
        name = other[:6]
        _git(root, "branch", name, first)
        _git(root, "update-ref", f"refs/heads/{name}", other)
        _git(root, "update-ref", f"refs/heads/{name}", first)
        _git(root, "tag", *(["--create-reflog"] if tag_has_a_reflog else []), name, other)

        code, messages = self._run(root, "scripted", f"scripted:{name}@{{0}}")

        if tag_has_a_reflog:
            assert code == 1, messages
            assert (
                f"'{name}@{{0}}' could mean refs/tags/{name} or refs/heads/{name}, and git would "
                f"take refs/tags/{name}"
            ) in str(messages[-1]["message"])
        else:
            assert code == 0, messages
            assert messages[-1]["type"] == "complete"

    def test_a_branch_named_like_a_commit_beside_a_blob_named_so_too_is_refused(
        self, worktree_repo: tuple[Path, str]
    ) -> None:
        # With both a commit and a blob named that way, git doesn't warn, and
        # takes the branch, though the commit could be meant.
        root, first = worktree_repo
        _git(root, "commit", "-q", "--allow-empty", "-m", "another")
        other = _git(root, "rev-parse", "HEAD").strip()
        name = other[:4]
        content = next(
            text
            for n in itertools.count()
            if hashlib.sha1(b"blob %d\0%s" % (len(text := f"{n}\n".encode()), text))
            .hexdigest()
            .startswith(name)
        )
        blob = (
            subprocess.run(
                ["git", "-C", str(root), "hash-object", "-w", "--stdin"],
                input=content,
                capture_output=True,
                timeout=30,
                check=True,
            )
            .stdout.decode()
            .strip()
        )
        assert blob.startswith(name)
        _git(root, "branch", name, first)

        code, messages = self._run(root, "scripted", f"scripted:{name}")

        assert code == 1, messages
        assert f"'{name}' could mean more than one ref, or a ref and a commit" in str(
            messages[-1]["message"]
        )

    def test_a_branch_named_like_a_remotes_is_refused_with_both_named(
        self, worktree_repo: tuple[Path, str]
    ) -> None:
        root, _ = worktree_repo
        _git(root, "update-ref", "refs/remotes/origin/main", "HEAD")
        _git(root, "branch", "origin/main")

        code, messages = self._run(root, "scripted", "scripted:origin/main")

        assert code == 1, messages
        assert (
            "'origin/main' could mean refs/heads/origin/main or refs/remotes/origin/main, and "
            "git would take refs/heads/origin/main: give the full name of the one you mean"
        ) in str(messages[-1]["message"])

    def test_a_branch_only_a_remote_has_is_named_in_the_hint(
        self, worktree_repo: tuple[Path, str]
    ) -> None:
        # As in a clone, where git worktree add would have made a local
        # branch from origin's.
        root, commit = worktree_repo
        _git(root, "update-ref", "refs/remotes/origin/feature-x", commit)

        code, messages = self._run(root, "scripted", "scripted:feature-x")

        assert code == 1, messages
        assert (
            "'feature-x' doesn't name a commit in this repository, but origin/feature-x does: "
            "name that instead"
        ) in str(messages[-1]["message"])

    @pytest.mark.parametrize("suffix", ["@{50}", "~50"])
    def test_a_name_whose_suffix_names_no_commit_gets_no_hint(
        self, worktree_repo: tuple[Path, str], suffix: str
    ) -> None:
        # As in any clone: origin's HEAD and its branch of the same name would
        # each be another commit.
        root, commit = worktree_repo
        branch = _git(root, "rev-parse", "--abbrev-ref", "HEAD").strip()
        _git(root, "update-ref", f"refs/remotes/origin/{branch}", commit)
        _git(root, "update-ref", "refs/remotes/origin/HEAD", commit)

        for name in (f"HEAD{suffix}", f"{branch}{suffix}"):
            code, messages = self._run(root, "scripted", f"scripted:{name}")

            assert code == 1, messages
            last = str(messages[-1]["message"])
            assert f"'{name}' doesn't name a commit in this repository" in last
            assert "origin" not in last

    def test_a_commit_named_by_a_search_of_its_message_is_played(
        self, worktree_repo: tuple[Path, str]
    ) -> None:
        # git reads everything after :/ as a pattern, so nothing can follow it.
        root, _ = worktree_repo

        code, messages = self._run(root, "scripted", "scripted::/the engine")

        assert code == 0, messages
        assert messages[-1]["type"] == "complete"
        assert list((root / ".worktrees").iterdir()) == []


def _cancel_once(root: Path, started: Path, *args: str, after_s: float = 0.5) -> tuple[int, float]:
    """Run the runner CLI in ``root``, and SIGTERM it ``after_s`` after ``started`` appears.

    Returns its exit code and how long it took to exit after the signal.
    Fails the test if it's still running 30 s later, or if it leaves a
    process behind in its session, which git's and builds' sessions aren't
    (see ``_session_is_empty``).
    """
    proc = subprocess.Popen(
        [sys.executable, "-m", "sprt_runner", "run", *args],
        cwd=root,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        deadline = time.monotonic() + 30
        while not started.exists():
            assert proc.poll() is None, f"the runner exited ({proc.returncode}) too soon"
            assert time.monotonic() < deadline, f"{started.name} didn't appear within 30 s"
            time.sleep(0.05)
        time.sleep(after_s)
        sent = time.monotonic()
        proc.send_signal(signal.SIGTERM)
        try:
            code = proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            pytest.fail("the runner was still running 30 s after SIGTERM")
        waited = time.monotonic() - sent
        deadline = time.monotonic() + 10
        while not _session_is_empty(proc.pid):
            assert time.monotonic() < deadline, "processes were left in the runner's session"
            time.sleep(0.05)
        return code, waited
    finally:
        _kill_session(proc.pid)
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=10)


class TestCancelledWhileCheckingOut:
    """A run cancelled while git or a build is at work waits for neither, and leaves nothing."""

    _ARGS = ("--tc", "movetime=10", "--max-games", "2")

    @pytest.mark.parametrize("ignores_sigterm", [False, True], ids=["ends", "ignores-sigterm"])
    def test_a_build_cancelled_part_way_leaves_nothing_behind(
        self, worktree_repo: tuple[Path, str], tmp_path: Path, ignores_sigterm: bool
    ) -> None:
        # Left running, a build goes on writing through paths it worked out
        # earlier, which brings back the directory the run's cleanup removed.
        # Once the grace period is up, one that ignores SIGTERM gets SIGKILL.
        # It leads a session of its own, which the check for processes left
        # in the runner's doesn't cover, so it says who it is.
        root, _ = worktree_repo
        started = tmp_path / "build-started"
        trap = "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n" if ignores_sigterm else ""
        script = (
            "import os, signal, time\n"
            f"{trap}"
            f"open({str(started)!r}, 'w').write(f'{{os.getpid()}}\\n')\n"
            "path = os.path.abspath('cache/deep')\n"
            "time.sleep(3)\n"
            "os.makedirs(path)\n"
        )
        commit = _recommit_entry(
            root, build=f"true && {shlex.quote(sys.executable)} -c {shlex.quote(script)}"
        )
        spec = f"scripted:{commit}"

        try:
            code, waited = _cancel_once(root, started, "--base", spec, "--test", spec, *self._ARGS)

            assert code != 0
            assert waited < (4 if ignores_sigterm else 2)
            _assert_ended(started, 5)
            time.sleep(4)
            assert not (root / ".worktrees" / commit).exists()
            assert list(_registered(root)) == [root.resolve()]
        finally:
            _end_recorded(started, tmp_path)

    @pytest.mark.parametrize("ignores_sigterm", [False, True], ids=["ends", "ignores-sigterm"])
    def test_a_hook_git_runs_is_ended_with_git(
        self, worktree_repo: tuple[Path, str], tmp_path: Path, ignores_sigterm: bool
    ) -> None:
        # git runs post-checkout once the checkout is done. A cancel neither
        # waits for it nor leaves it running, and once the grace period is
        # up, a hook that ignores SIGTERM gets SIGKILL. On shutdown the
        # backend SIGKILLs the runner 5 s after its SIGTERM, so the grace
        # period, and the cleanup after it, must end well before then.
        # git, with its hook, runs in a session of its own, which the check
        # for processes left in the runner's session doesn't cover, so the
        # hook says who it is.
        root, commit = worktree_repo
        started = tmp_path / "hook-started"
        hooks = root / _git(root, "rev-parse", "--git-path", "hooks").strip()
        hooks.mkdir(parents=True, exist_ok=True)
        trap = "trap '' TERM\n" if ignores_sigterm else ""
        hook = hooks / "post-checkout"
        hook.write_text(f"#!/bin/sh\n{trap}echo $$ > {shlex.quote(str(started))}\nsleep 60\n")
        hook.chmod(0o755)
        spec = f"scripted:{commit}"

        try:
            code, waited = _cancel_once(root, started, "--base", spec, "--test", spec, *self._ARGS)

            assert code != 0
            assert waited < (4 if ignores_sigterm else 2)
            _assert_ended(started, 5)
            assert list(_registered(root)) == [root.resolve()]
            assert not (root / ".worktrees" / commit).exists()
        finally:
            _end_recorded(started, tmp_path)

    def test_a_cancel_does_not_wait_for_what_left_the_builds_group(
        self, worktree_repo: tuple[Path, str], tmp_path: Path
    ) -> None:
        # A child that leaves the build's group, as with setsid, keeps the
        # build's output open as long as it runs. It sleeps 6 s, and ends of
        # its own accord; the build itself is ended. Each says who it is.
        root, _ = worktree_repo
        started = tmp_path / "build-started"
        left = tmp_path / "left"
        leaver = (
            "import os, time; "
            f"open({str(left)!r}, 'w').write(f'{{os.getpid()}}\\n'); "
            "os.setsid(); time.sleep(6)"
        )
        build = (
            f"echo $$ > {shlex.quote(str(started))}; "
            f"{shlex.quote(sys.executable)} -c {shlex.quote(leaver)} & sleep 4"
        )
        commit = _recommit_entry(root, build=build)
        spec = f"scripted:{commit}"

        try:
            code, waited = _cancel_once(root, started, "--base", spec, "--test", spec, *self._ARGS)

            assert code != 0
            assert waited < 3
            _assert_ended(started, 5)
            assert list(_registered(root)) == [root.resolve()]
            assert not (root / ".worktrees" / commit).exists()
        finally:
            _end_recorded(started, tmp_path)
            _end_recorded(left, tmp_path)

    @staticmethod
    def _heavy_build(root: Path) -> str:
        """Commit a build whose 40,000 files of output take git a while to remove."""
        script = (
            "import os\n"
            "os.makedirs('build', exist_ok=True)\n"
            "for n in range(40000):\n"
            "    open(f'build/{n}', 'w').close()\n"
        )
        return _recommit_entry(
            root, build=f"{shlex.quote(sys.executable)} -c {shlex.quote(script)}"
        )

    @staticmethod
    def _until(proc: subprocess.Popen[bytes], file: Path, marker: str) -> None:
        """Wait for ``marker`` in ``file``, failing if the runner exits first or 120 s pass."""
        deadline = time.monotonic() + 120
        while marker not in file.read_text():
            assert proc.poll() is None, f"the runner exited ({proc.returncode}) too soon"
            assert time.monotonic() < deadline, f"no {marker!r} within 120 s"
            time.sleep(0.01)

    @staticmethod
    def _removed_by_itself(root: Path, commit: str, within_s: float) -> None:
        """The worktree and git's registration of it are gone within ``within_s``."""
        deadline = time.monotonic() + within_s
        while (root / ".worktrees" / commit).exists() or list(_registered(root)) != [
            root.resolve()
        ]:
            assert time.monotonic() < deadline, "the worktree was left part-removed"
            time.sleep(0.1)

    @staticmethod
    def _slow_to_remove(
        tmp_path: Path, delay_s: float = 0, *, begun: bool = False, until: Path | None = None
    ) -> dict[str, str]:
        """The environment for a run whose git waits before it removes a worktree.

        It waits ``delay_s``, or, given ``until``, until that file is there,
        for up to 60 s: so the removal is still under way when the runner
        stops waiting for it, however fast git would be. ``begun``, it first
        deletes the worktree's .gitignore and the engine's notes.txt, as git
        would have begun to.
        """
        bin_dir = tmp_path / "slow-git"
        bin_dir.mkdir()
        real = shlex.quote(shutil.which("git") or "git")
        begin = (
            'for path; do :; done; rm -f -- "$path/.gitignore" "$path/engines/scripted/notes.txt"; '
            if begun
            else ""
        )
        wait = (
            f"n=0; while [ ! -e {shlex.quote(str(until))} ] && [ $n -lt 1200 ]; do "
            "sleep 0.05; n=$((n + 1)); done"
            if until is not None
            else f"sleep {delay_s}"
        )
        (bin_dir / "git").write_text(
            "#!/bin/sh\n"
            f'case " $* " in *" worktree remove "*) {begin}{wait};; esac\n'
            f'exec {real} "$@"\n'
        )
        (bin_dir / "git").chmod(0o755)
        return {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}

    def _stopped_twice(self, root: Path, spec: str, log: Path, env: dict[str, str]) -> int:
        """Run ``spec`` against itself, Ctrl-C it once it removes its worktree, then again.

        Returns its exit code.
        """
        with log.open("w") as stderr:
            proc = subprocess.Popen(
                [
                    *(sys.executable, "-m", "sprt_runner", "run"),
                    *("--base", spec, "--test", spec, *self._ARGS),
                ],
                cwd=root,
                stdout=subprocess.DEVNULL,
                stderr=stderr,
                start_new_session=True,
                env=env,
            )
        try:
            self._until(proc, log, "Removing worktree at")
            proc.send_signal(signal.SIGINT)
            self._until(proc, log, "Finishing the removal of this run's worktrees first")
            proc.send_signal(signal.SIGINT)
            try:
                return proc.wait(timeout=60)
            except subprocess.TimeoutExpired:
                pytest.fail("the runner was still running 60 s after the second SIGINT")
        finally:
            _kill_session(proc.pid)
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=10)

    @pytest.mark.parametrize("begun", [False, True], ids=["not-begun", "begun"])
    def test_a_run_at_the_commit_while_git_removes_its_worktree_is_told_to_wait(
        self, worktree_repo: tuple[Path, str], tmp_path: Path, begun: bool
    ) -> None:
        # A run stopped with two Ctrl-Cs, then the same run at once. Before
        # git begins deleting, what it has yet to remove reads as a clean
        # checkout, which git would delete under the new run; once it has
        # begun, what it deleted reads as someone's changes, and the advice
        # for those, once git has deleted the worktree's .git, acts on the
        # repository. git waits here until the second run has been looked
        # at, having deleted two files if it has begun.
        root, commit = worktree_repo
        spec = f"scripted:{commit}"
        tree = root / ".worktrees" / commit
        first = tmp_path / "first.log"
        go = tmp_path / "go"

        try:
            code = self._stopped_twice(
                root, spec, first, self._slow_to_remove(tmp_path, begun=begun, until=go)
            )

            assert code == 130
            deadline = time.monotonic() + 10
            while begun and (tree / "engines" / "scripted" / "notes.txt").exists():
                assert time.monotonic() < deadline, "the stand-in git didn't begin within 10 s"
                time.sleep(0.05)
            second = tmp_path / "second.log"
            again, messages = _run_cli(
                root, 60, *("--base", spec, "--test", spec, *self._ARGS), log=second
            )
            assert again == 1, messages
            assert [m for m in messages if m["type"] in ("game_result", "complete")] == []
            assert messages[-1] == {
                "type": "error",
                "message": (
                    f"Failed to resolve engines: git is still removing the worktree directory "
                    f"for commit {commit}, for another run: start this run again once it's done"
                ),
            }
            said = second.read_text()
            assert f"Not using {tree}: git is still removing it, for another run" in said
            assert "switch -c" not in said
            assert (
                f"git goes on removing {tree} by itself, and a run at that commit is refused "
                "until it's done"
            ) in first.read_text()
        finally:
            go.touch()
        self._removed_by_itself(root, commit, 30)
        third, messages = _run_cli(root, 60, *("--base", spec, "--test", spec, *self._ARGS))
        assert third == 0, messages

    @pytest.mark.parametrize("stopped", [False, True], ids=["waited-for", "stopped"])
    def test_a_removal_git_refuses_leaves_nothing_that_refuses_a_later_run(
        self, worktree_repo: tuple[Path, str], tmp_path: Path, stopped: bool
    ) -> None:
        # Someone locks the worktree as the run starts to remove it, and git
        # refuses. Whether the run still waits for git or not, nothing holds
        # the worktree's git directory once git is done, and the next run at
        # that commit is refused for the lock, as anyone's locked worktree
        # is, not as one git is removing. Until then, the git directory is
        # held, though the run has gone.
        root, commit = worktree_repo
        spec = f"scripted:{commit}"
        tree = root / ".worktrees" / commit
        git_dir = root / ".git" / "worktrees" / commit
        first = tmp_path / "first.log"
        go = tmp_path / "go"
        env = self._slow_to_remove(tmp_path, until=go)
        with first.open("w") as stderr:
            proc = subprocess.Popen(
                [
                    *(sys.executable, "-m", "sprt_runner", "run"),
                    *("--base", spec, "--test", spec, *self._ARGS),
                ],
                cwd=root,
                stdout=subprocess.DEVNULL,
                stderr=stderr,
                start_new_session=True,
                env=env,
            )
        try:
            self._until(proc, first, "Removing worktree at")
            _git(root, "worktree", "lock", "--reason", "someone's", str(tree))
            if stopped:
                proc.send_signal(signal.SIGINT)
                self._until(proc, first, "Finishing the removal of this run's worktrees first")
                proc.send_signal(signal.SIGINT)
                assert proc.wait(timeout=60) == 130
                assert _held(git_dir)
            go.touch()
            try:
                code = proc.wait(timeout=60)
            except subprocess.TimeoutExpired:
                pytest.fail("the runner was still running 60 s on")
        finally:
            go.touch()
            _kill_session(proc.pid)
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=10)

        assert code == (130 if stopped else 0)
        deadline = time.monotonic() + 30
        while _held(git_dir):
            assert time.monotonic() < deadline, "its git directory was still held 30 s on"
            time.sleep(0.05)
        assert stopped or "cannot remove a locked working tree" in first.read_text()
        again, messages = _run_cli(root, 60, *("--base", spec, "--test", spec, *self._ARGS))
        assert again == 1, messages
        assert f"the worktree directory for commit {commit} already exists, but it's locked" in (
            str(messages[-1]["message"])
        )
        assert tree.exists()

    def test_a_registration_whose_directory_is_gone_is_not_named_when_the_wait_stops(
        self, worktree_repo: tuple[Path, str], tmp_path: Path
    ) -> None:
        # The test commit's worktree was deleted by hand, and git still has
        # it registered, with a commit only its reflog holds: the run stops
        # on it, which it never made, and removes the base's worktree, which
        # it did. When the wait stops, the log names what the run's own
        # cleanup would have removed, not the path git refused, whose git
        # directory, as the log has said, holds commits to keep first.
        root, base = worktree_repo
        _git(root, "commit", "-q", "--allow-empty", "-m", "the test's commit")
        test = _git(root, "rev-parse", "HEAD").strip()
        gone = root / ".worktrees" / test
        _git(root, "worktree", "add", "--detach", str(gone), test)
        _git(gone, "commit", "-q", "--allow-empty", "-m", "only its reflog holds this")
        mine = _git(gone, "rev-parse", "HEAD").strip()
        _git(gone, "checkout", "-q", "--detach", test)
        shutil.rmtree(gone)
        made = root / ".worktrees" / base
        log = tmp_path / "runner.log"
        with log.open("w") as stderr:
            proc = subprocess.Popen(
                [
                    *(sys.executable, "-m", "sprt_runner", "run"),
                    *("--base", f"scripted:{base}", "--test", f"scripted:{test}", *self._ARGS),
                ],
                cwd=root,
                stdout=subprocess.DEVNULL,
                stderr=stderr,
                start_new_session=True,
                env=self._slow_to_remove(tmp_path, 5),
            )
        try:
            self._until(proc, log, "Removing worktree at")
            proc.send_signal(signal.SIGINT)
            self._until(proc, log, "Finishing the removal of this run's worktrees first")
            proc.send_signal(signal.SIGINT)
            try:
                code = proc.wait(timeout=60)
            except subprocess.TimeoutExpired:
                pytest.fail("the runner was still running 60 s after the second SIGINT")
        finally:
            _kill_session(proc.pid)
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=10)

        assert code == 130
        stop = next(line for line in log.read_text().splitlines() if "Stopped waiting" in line)
        assert stop.endswith(
            f"after another interrupt. git goes on removing {made} by itself, and a run at that "
            "commit is refused until it's done"
        )
        assert mine in _git(root, "rev-list", "--walk-reflogs", f"worktrees/{test}/HEAD", "--")
        deadline = time.monotonic() + 30
        while made.exists() or made.resolve() in _registered(root):
            assert time.monotonic() < deadline, "the worktree was left part-removed"
            time.sleep(0.1)

    def test_a_sigterm_after_an_interrupt_lets_git_finish_the_removal(
        self, worktree_repo: tuple[Path, str], tmp_path: Path
    ) -> None:
        # As when make dev is stopped with Ctrl-C: the terminal's SIGINT
        # reaches the runner, in the backend's process group, and the
        # backend's own SIGTERM follows a moment later. Only a second Ctrl-C
        # stops the wait for the removal.
        root, _ = worktree_repo
        commit = self._heavy_build(root)
        spec = f"scripted:{commit}"
        log = tmp_path / "runner.log"
        with log.open("w") as stderr:
            proc = subprocess.Popen(
                [
                    *(sys.executable, "-m", "sprt_runner", "run"),
                    *("--base", spec, "--test", spec, *self._ARGS),
                ],
                cwd=root,
                stdout=subprocess.DEVNULL,
                stderr=stderr,
                start_new_session=True,
            )
        try:
            self._until(proc, log, "Removing worktree at")
            time.sleep(0.1)
            proc.send_signal(signal.SIGINT)
            time.sleep(0.1)
            proc.send_signal(signal.SIGTERM)
            try:
                code = proc.wait(timeout=60)
            except subprocess.TimeoutExpired:
                pytest.fail("the runner was still running 60 s after SIGTERM")
        finally:
            _kill_session(proc.pid)
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=10)

        assert code == 130
        assert not (root / ".worktrees" / commit).exists()
        assert list(_registered(root)) == [root.resolve()]
        assert "Received SIGTERM — the run is already stopping" in log.read_text()

    def test_a_second_interrupt_stops_the_wait_and_git_finishes_the_removal_by_itself(
        self, worktree_repo: tuple[Path, str], tmp_path: Path
    ) -> None:
        # Ended part-way, git would leave a worktree that every later run
        # refuses. The runner stops at once all the same. Here git waits 5 s
        # before it starts, so the removal is still under way when it does.
        root, commit = worktree_repo
        spec = f"scripted:{commit}"
        tree = root / ".worktrees" / commit
        log = tmp_path / "runner.log"
        with log.open("w") as stderr:
            proc = subprocess.Popen(
                [
                    *(sys.executable, "-m", "sprt_runner", "run"),
                    *("--base", spec, "--test", spec, *self._ARGS),
                ],
                cwd=root,
                stdout=subprocess.DEVNULL,
                stderr=stderr,
                start_new_session=True,
                env=self._slow_to_remove(tmp_path, 5),
            )
        try:
            self._until(proc, log, "Removing worktree at")
            time.sleep(0.1)
            proc.send_signal(signal.SIGINT)
            self._until(proc, log, "Finishing the removal of this run's worktrees first")
            proc.send_signal(signal.SIGINT)
            sent = time.monotonic()
            try:
                code = proc.wait(timeout=60)
            except subprocess.TimeoutExpired:
                pytest.fail("the runner was still running 60 s after the second SIGINT")
            waited = time.monotonic() - sent
        finally:
            _kill_session(proc.pid)
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=10)

        assert code == 130
        assert waited < 2
        assert tree.exists()
        assert (
            "Stopped waiting for this run's worktrees to be removed, after another interrupt. git "
            f"goes on removing {tree} by itself"
        ) in log.read_text()
        self._removed_by_itself(root, commit, 30)

    def test_an_interrupt_while_a_worktree_is_removed_lets_git_finish(
        self, worktree_repo: tuple[Path, str], tmp_path: Path
    ) -> None:
        # Ctrl-C reaches the runner, but not git, which runs in a session of
        # its own. The run finishes removing the worktree it made, then stops,
        # rather than leave half of it, which every later run would refuse.
        # 40,000 files of build output take git a while to remove.
        root, _ = worktree_repo
        script = (
            "import os\n"
            "os.makedirs('build', exist_ok=True)\n"
            "for n in range(40000):\n"
            "    open(f'build/{n}', 'w').close()\n"
        )
        commit = _recommit_entry(
            root, build=f"{shlex.quote(sys.executable)} -c {shlex.quote(script)}"
        )
        spec = f"scripted:{commit}"
        log = tmp_path / "runner.log"
        with log.open("w") as stderr:
            proc = subprocess.Popen(
                [
                    *(sys.executable, "-m", "sprt_runner", "run"),
                    *("--base", spec, "--test", spec, *self._ARGS),
                ],
                cwd=root,
                stdout=subprocess.DEVNULL,
                stderr=stderr,
                start_new_session=True,
            )
        try:
            deadline = time.monotonic() + 120
            while "Removing worktree at" not in log.read_text():
                assert proc.poll() is None, f"the runner exited ({proc.returncode}) too soon"
                assert time.monotonic() < deadline, "the run didn't reach its cleanup in 120 s"
                time.sleep(0.01)
            time.sleep(0.1)
            proc.send_signal(signal.SIGINT)
            try:
                code = proc.wait(timeout=60)
            except subprocess.TimeoutExpired:
                pytest.fail("the runner was still running 60 s after SIGINT")
        finally:
            _kill_session(proc.pid)
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=10)

        assert code == 130
        assert not (root / ".worktrees" / commit).exists()
        assert list(_registered(root)) == [root.resolve()]

    def test_an_interrupt_during_the_cleanup_after_one_that_stopped_the_run_leaves_git_to_finish(
        self, worktree_repo: tuple[Path, str], tmp_path: Path
    ) -> None:
        # Ctrl-C to stop the run, then again as it removes its worktree: the
        # second stops the wait, and git, in a session of its own, finishes
        # the removal by itself. Here git waits 5 s before it starts, so the
        # removal is still under way when the wait stops.
        root, commit = worktree_repo
        spec = f"scripted:{commit}"
        tree = root / ".worktrees" / commit
        log = tmp_path / "runner.log"
        out = tmp_path / "runner.out"
        with log.open("w") as stderr, out.open("w") as stdout:
            proc = subprocess.Popen(
                [
                    *(sys.executable, "-m", "sprt_runner", "run"),
                    *("--base", spec, "--test", spec, "--tc", "movetime=10"),
                    *("--max-games", "1000"),
                ],
                cwd=root,
                stdout=stdout,
                stderr=stderr,
                start_new_session=True,
                env=self._slow_to_remove(tmp_path, 5),
            )
        try:
            for marker, file in (('"game_result"', out), ("Removing worktree at", log)):
                deadline = time.monotonic() + 120
                while marker not in file.read_text():
                    assert proc.poll() is None, f"the runner exited ({proc.returncode}) too soon"
                    assert time.monotonic() < deadline, f"no {marker} within 120 s"
                    time.sleep(0.01)
                if marker == "Removing worktree at":
                    time.sleep(0.1)
                proc.send_signal(signal.SIGINT)
            sent = time.monotonic()
            try:
                code = proc.wait(timeout=60)
            except subprocess.TimeoutExpired:
                pytest.fail("the runner was still running 60 s after the second SIGINT")
            waited = time.monotonic() - sent
        finally:
            _kill_session(proc.pid)
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=10)

        assert code == 130
        assert waited < 2
        assert tree.exists()
        assert _parse_json_lines(out.read_text())[-1]["type"] == "interrupted"
        assert (
            "Stopped waiting for this run's worktrees to be removed, after another interrupt. git "
            f"goes on removing {tree} by itself"
        ) in log.read_text()
        self._removed_by_itself(root, commit, 30)


def _run_on_a_terminal(
    root: Path, limit_s: float, *args: str
) -> tuple[int, list[dict[str, object]]]:
    """Run the runner CLI in ``root`` as a shell would: in the foreground of a terminal, a pty.

    It leads a session of its own, whose terminal the pty is. Its log goes
    there, and is read meanwhile; its messages come back as from ``_run_cli``.
    Fails the test if it's still running after ``limit_s``.
    """
    leader, follower = os.openpty()
    out_read, out_write = os.pipe()
    # login_tty() makes the pty the terminal of a new session, and this
    # process its foreground: what the runner then starts in a group of its
    # own is in the background.
    boot = (
        "import os, sys\n"
        "os.login_tty(int(sys.argv[1]))\n"
        "os.dup2(int(sys.argv[2]), 1)\n"
        "os.close(int(sys.argv[2]))\n"
        "os.execv(sys.executable, [sys.executable, '-m', 'sprt_runner', 'run', *sys.argv[3:]])\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", boot, str(follower), str(out_write), *args],
        cwd=root,
        stdin=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        pass_fds=(follower, out_write),
    )
    os.close(follower)
    os.close(out_write)

    def drain(fd: int, into: list[bytes]) -> None:
        with contextlib.suppress(OSError):
            while chunk := os.read(fd, 65536):
                into.append(chunk)

    shown: list[bytes] = []
    out: list[bytes] = []
    readers = [
        threading.Thread(target=drain, args=(leader, shown), daemon=True),
        threading.Thread(target=drain, args=(out_read, out), daemon=True),
    ]
    for reader in readers:
        reader.start()
    try:
        try:
            code = proc.wait(timeout=limit_s)
        except subprocess.TimeoutExpired:
            pytest.fail(f"the runner was still running after {limit_s} s")
        readers[1].join(timeout=10)
        return code, _parse_json_lines(b"".join(out).decode())
    finally:
        _kill_session(proc.pid)
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=10)
        # Each reader stops at the end of what it reads, once nothing holds
        # the other end open. One still reading keeps its descriptor: closed,
        # its number could go to a file opened later, which it would read.
        for reader, fd in zip(readers, (leader, out_read), strict=True):
            reader.join(timeout=10)
            if not reader.is_alive():
                os.close(fd)


class TestRunFromATerminal:
    """Run from a shell, the runner shares its terminal with nothing it starts in the background."""

    def test_a_build_that_asks_on_the_terminal_fails_rather_than_stopping(
        self, worktree_repo: tuple[Path, str], tmp_path: Path
    ) -> None:
        # Out of the terminal's foreground group, a build that reads from the
        # terminal would be stopped, and the run would hang. With no
        # terminal, it can't ask, and fails at once.
        # It leads a session of its own, which the check for processes left
        # in the runner's doesn't cover, so it says who it is.
        root, _ = worktree_repo
        started = tmp_path / "build-started"
        commit = _recommit_entry(
            root,
            build=(
                f"echo $$ > {shlex.quote(str(started))}; "
                "printf 'Password: ' >/dev/tty; read answer </dev/tty"
            ),
        )
        spec = f"scripted:{commit}"

        try:
            code, messages = _run_on_a_terminal(
                root, 30, "--base", spec, "--test", spec, "--tc", "movetime=10", "--max-games", "2"
            )

            assert code == 1, messages
            assert messages[-1]["type"] == "error"
            assert "Engine build failed" in str(messages[-1]["message"])
            _assert_ended(started, 5)
        finally:
            _end_recorded(started, tmp_path)


@pytest.fixture
def startup_repo_root(tmp_path: Path) -> Path:
    """Create a temporary repo root registering engines that start well, never or slowly.

    ``exiting-engine`` exits with code 2 before reading its input, and
    ``slow-starter`` sleeps 4 s before reading it.
    """
    engine_dir = tmp_path / "engines" / "scripted"
    engine_dir.mkdir(parents=True)

    def _entry(engine_id: str, *engine_args: str) -> dict[str, object]:
        return {
            "id": engine_id,
            "name": engine_id,
            "dir": "engines/scripted",
            "build": None,
            "run": " ".join([sys.executable, str(_SCRIPTED_ENGINE), *engine_args]),
        }

    entries = [
        _entry("base-engine"),
        _entry("exiting-engine", "--exit-at-start", "2"),
        _entry("slow-starter", "--startup-delay-ms", "4000"),
    ]
    (tmp_path / "engines.json").write_text(json.dumps(entries))
    _add_initial_position_book(tmp_path)
    return tmp_path


def _run_cli(
    root: Path,
    limit_s: float,
    *args: str,
    log: Path | None = None,
    env: dict[str, str] | None = None,
) -> tuple[int, list[dict[str, object]]]:
    """Run the runner CLI in ``root`` and return its exit code and messages.

    Its log, on stderr, goes to ``log`` if given. ``env`` adds to the
    environment it starts with.

    Fails the test if the runner is still running after ``limit_s``, or if
    it leaves a process behind in its session, which git's and builds'
    sessions aren't (see ``_session_is_empty``).
    """
    with contextlib.ExitStack() as files:
        stderr = subprocess.DEVNULL if log is None else files.enter_context(log.open("w"))
        proc = subprocess.Popen(
            [sys.executable, "-m", "sprt_runner", "run", *args],
            cwd=root,
            stdout=subprocess.PIPE,
            stderr=stderr,
            text=True,
            start_new_session=True,
            env=None if env is None else {**os.environ, **env},
        )
    try:
        try:
            out, _ = proc.communicate(timeout=limit_s)
        except subprocess.TimeoutExpired:
            pytest.fail(f"the runner was still running after {limit_s} s")
        deadline = time.monotonic() + 10
        while not _session_is_empty(proc.pid):
            assert time.monotonic() < deadline, "processes were left in the runner's session"
            time.sleep(0.05)
        return proc.returncode, _parse_json_lines(out)
    finally:
        _kill_session(proc.pid)
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=10)


class TestGamesThatCannotStart:
    """A run whose engine can't start stops with exit 1, naming the engine (#197).

    Every game fails, so at two workers the run stops after its first two
    games: each is reported, and then the fatal ``error`` comes last.
    """

    @staticmethod
    def _assert_stopped_naming(code: int, messages: list[dict[str, object]], engine: str) -> None:
        """Check the run stopped after two failed games, each failure naming ``engine``.

        ``engine`` is a regex for the start of the failure, from the engine's name onwards.
        """
        assert code == 1
        assert [m for m in messages if m["type"] == "game_result"] == []
        errors = [str(m["message"]) for m in messages if m["type"] == "error"]
        assert len(errors) == 3, errors
        for error in errors[:2]:
            assert re.match(rf"Game \S+ failed: {engine}", error), error
        fatal = rf"Aborting after 2 failed games in a row; the last: {engine}"
        assert re.match(fatal, errors[2]), errors[2]

    def test_an_engine_that_exits_at_startup(self, startup_repo_root: Path) -> None:
        code, messages = _run_cli(
            startup_repo_root,
            60,
            *("--base", "base-engine", "--test", "exiting-engine"),
            *("--tc", "movetime=100", "--concurrency", "2"),
        )

        engine = r"test engine exiting-engine \((White|Black)\) failed to start: "
        self._assert_stopped_naming(code, messages, engine)

    def test_an_engine_slower_than_the_limit(self, startup_repo_root: Path) -> None:
        """The slow starter takes 4 s to read ``uci``, against a 1.5 s limit."""
        code, messages = _run_cli(
            startup_repo_root,
            60,
            *("--base", "base-engine", "--test", "slow-starter"),
            *("--tc", "movetime=100", "--concurrency", "2", "--handshake-timeout-ms", "1500"),
        )

        engine = (
            r"test engine slow-starter \((White|Black)\) failed to start: "
            r"Engine did not respond within "
        )
        self._assert_stopped_naming(code, messages, engine)


class TestSlowStartWithinTheDefaultLimit:
    """#197's slowest engine, 11 s to answer ``uci``, now gets its game."""

    @pytest.mark.asyncio
    async def test_an_engine_slower_than_10_s_starts(self) -> None:
        """Before #197 the handshake used the client's 10 s default, so this game failed."""
        slow = shlex.join([sys.executable, str(_SCRIPTED_ENGINE), "--startup-delay-ms", "11000"])
        fast = shlex.join([sys.executable, str(_SCRIPTED_ENGINE)])
        task = WorkerTask(
            game_id="slow-start",
            white_cmd=slow,
            black_cmd=fast,
            game_config=GameConfig(
                time_control=DepthTimeControl(depth=1),
                adjudication=_NO_ADJUDICATION,
                max_moves=1,
            ),
            swap_colors=False,
            white_label="base engine slow",
            black_label="test engine fast",
        )

        result = await asyncio.wait_for(_play_single_game(task), timeout=60)

        assert result.error is None
        assert result.result == GameResult.DRAW
        assert result.termination == TerminationReason.MAX_MOVES.value


class TestGameLimitsThroughTheCLI:
    """``--max-games`` and ``--no-early-stop`` through the real CLI (#189).

    Both sides run the same deterministic scripted engine, so every game is
    the same draw, and at bounds of [0, 200] the fifth draw accepts H0.
    """

    @staticmethod
    def _run(root: Path, *limit_args: str) -> tuple[int, list[dict[str, object]]]:
        """Play fast-engine against itself at two workers, with the given limit flags."""
        return _run_cli(
            root,
            120,
            *("--base", "fast-engine", "--test", "fast-engine", "--tc", "depth=1"),
            *("--elo0", "0", "--elo1", "200", "--concurrency", "2", *limit_args),
        )

    def test_a_run_with_no_decision_by_the_limit_is_inconclusive(
        self, scripted_repo_root: Path
    ) -> None:
        code, messages = self._run(scripted_repo_root, "--max-games", "3")

        assert code == 0
        assert [m for m in messages if m["type"] == "error"] == []
        assert len([m for m in messages if m["type"] == "game_result"]) == 3
        complete = messages[-1]
        assert (complete["type"], complete["result"], complete["total_games"]) == (
            "complete",
            "inconclusive",
            3,
        )

    def test_a_fixed_length_match_plays_on_past_a_decision(self, scripted_repo_root: Path) -> None:
        """Six draws, one past the decision at the fifth, and ``complete`` tallies them."""
        code, messages = self._run(scripted_repo_root, "--max-games", "6", "--no-early-stop")

        assert code == 0
        assert [m for m in messages if m["type"] == "error"] == []
        fifth = [m for m in messages if m["type"] == "progress"][4]
        assert cast(float, fifth["llr"]) <= cast(float, fifth["lower_bound"])
        game_results = [m for m in messages if m["type"] == "game_result"]
        assert len(game_results) == 6
        complete = messages[-1]
        assert (complete["type"], complete["result"], complete["total_games"]) == (
            "complete",
            "fixed",
            6,
        )
        tally = (complete.get("wins"), complete.get("losses"), complete.get("draws"))
        assert (tally, complete.get("errors")) == ((0, 0, 6), 0)
        terminations = cast("dict[str, int]", complete.get("terminations", {}))
        assert sum(terminations.values()) == 6
        for game in game_results:
            assert game["result"] == "1/2-1/2"
        assert (complete.get("elo"), complete.get("elo_lower"), complete.get("elo_upper")) == (
            0.0,
            0.0,
            0.0,
        )


def _register_fast_engine(root: Path) -> None:
    """Register ``fast-engine``, the scripted engine with instant searches, in ``root``."""
    (root / "engines" / "scripted").mkdir(parents=True)
    entry = {
        "id": "fast-engine",
        "name": "fast-engine",
        "dir": "engines/scripted",
        "build": None,
        "run": f"{sys.executable} {_SCRIPTED_ENGINE}",
    }
    (root / "engines.json").write_text(json.dumps([entry]))


@pytest.fixture
def default_book_root(tmp_path: Path) -> Path:
    """Create a temporary repo root holding the real books and a fast scripted engine."""
    _register_fast_engine(tmp_path)
    books = Path(DEFAULT_BOOK).parent
    (tmp_path / books).symlink_to(_REPO_ROOT / books, target_is_directory=True)
    return tmp_path


class TestDefaultBookThroughTheCLI:
    """Without ``--book``, the CLI plays the book at the default path in its seed's order (#12).

    The run's first line records the seed.
    """

    @pytest.mark.parametrize("seed_args", [("--seed", "7"), ()], ids=["seeded", "unseeded"])
    def test_games_start_from_the_book_in_the_recorded_seeds_order(
        self, default_book_root: Path, seed_args: tuple[str, ...]
    ) -> None:
        """One worker plays four games, so they finish in the order they start.

        They come from the run's first two positions, each twice.
        """
        games_dir = default_book_root / "games"
        code, messages = _run_cli(
            default_book_root,
            120,
            *("--base", "fast-engine", "--test", "fast-engine", "--tc", "depth=1"),
            *("--max-games", "4", "--no-early-stop", "--output-dir", str(games_dir), *seed_args),
        )

        assert code == 0
        assert [m for m in messages if m["type"] == "error"] == []
        start = messages[0]
        assert start["type"] == "start"
        seed = cast(int, start["seed"])
        if seed_args:
            assert seed == 7
        order = shuffle_openings(load_openings(_REPO_ROOT / DEFAULT_BOOK), seed)
        game_ids = [m["game_id"] for m in messages if m["type"] == "game_result"]
        start_fens = [
            json.loads((games_dir / f"{game_id}.eval.json").read_text())["start_fen"]
            for game_id in game_ids
        ]
        assert start_fens == [order[0], order[0], order[1], order[1]]

    def test_runs_without_a_seed_each_pick_their_own(self, default_book_root: Path) -> None:
        """Each CLI run picks a fresh seed, so two runs don't play the same order.

        A seed source that only varied within one process would give every run
        the same one.
        """
        seeds: list[object] = []
        for _ in range(2):
            code, messages = _run_cli(
                default_book_root,
                120,
                *("--base", "fast-engine", "--test", "fast-engine", "--tc", "depth=1"),
                *("--max-games", "1"),
            )
            assert code == 0
            assert messages[0]["type"] == "start"
            seeds.append(messages[0]["seed"])
        assert seeds[0] != seeds[1]

    def test_a_run_with_no_book_at_the_default_path_stops(self, tmp_path: Path) -> None:
        """It doesn't fall back to the initial position, and no other book stands in.

        The default path is resolved from the working directory, as ``engines.json``
        is, so a run from a directory without ``books/`` can't load it.
        """
        _register_fast_engine(tmp_path)

        code, messages = _run_cli(
            tmp_path, 60, *("--base", "fast-engine", "--test", "fast-engine", "--tc", "depth=1")
        )

        assert code == 1
        message = f"Failed to load opening book: EPD file not found: {DEFAULT_BOOK}"
        assert messages == [{"type": "error", "message": message}]

    def test_the_start_line_reaches_a_reader_before_any_game_ends(
        self, hung_repo_root: Path
    ) -> None:
        """The seed is on the pipe at once, so a run killed before its first result has it.

        The engine takes 60 s over each search, so no game can end within the 20 s
        this waits. The line is flushed, and starting the first worker flushes
        stdout too, as multiprocessing does before every start, so either would do.
        """
        cmd = [
            *(sys.executable, "-m", "sprt_runner", "run", "--base", "hung-engine"),
            *("--test", "hung-engine", "--tc", "movetime=100000"),
        ]
        proc = subprocess.Popen(
            cmd,
            cwd=hung_repo_root,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            start_new_session=True,
        )
        try:
            assert proc.stdout is not None
            readable, _, _ = select.select([proc.stdout], [], [], 20)
            assert readable, "the runner printed nothing within 20 s"
            first = json.loads(proc.stdout.readline())
            assert first["type"] == "start"
            assert isinstance(first["seed"], int)
        finally:
            _kill_session(proc.pid)
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=10)
            if proc.stdout is not None:
                proc.stdout.close()


@pytest.fixture
def hang_first_repo_root(tmp_path: Path) -> Path:
    """Create a temporary repo root whose test engines hang in their first game (#209).

    ``base-engine`` plays every game. Of the ``hangs`` engines, the first to
    start hangs at its first ``go``, reading nothing more, and the rest play
    like the base. Of the ``hangs-then-fails`` engines, the first hangs the
    same way, and the rest exit with code 2. Either way, the rest first wait
    until the first has hung. Each records its hung engine in ``<id>.hung``.
    """
    engine_dir = tmp_path / "engines" / "scripted"
    engine_dir.mkdir(parents=True)

    def _entry(engine_id: str, *engine_args: str) -> dict[str, object]:
        return {
            "id": engine_id,
            "name": engine_id,
            "dir": "engines/scripted",
            "build": None,
            "run": " ".join([sys.executable, str(_SCRIPTED_ENGINE), *engine_args]),
        }

    entries = [
        _entry("base-engine"),
        _entry("hangs", "--hang-first", str(tmp_path / "hangs.hung")),
        _entry(
            "hangs-then-fails",
            *("--hang-first", str(tmp_path / "hangs-then-fails.hung"), "--exit-at-start", "2"),
        ),
    ]
    (tmp_path / "engines.json").write_text(json.dumps(entries))
    _add_initial_position_book(tmp_path)
    return tmp_path


def _hung_engine(record: Path) -> int | None:
    """Return the pid of the engine that ``record`` says has hung, or None before it has."""
    if not record.exists():
        return None
    lines = record.read_text().split()
    return int(lines[0]) if lines[1:] == ["hung"] else None


def _process_exists(pid: int) -> bool:
    """Return True while ``pid`` is running or hasn't been reaped."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


class TestEnginesThatStopReading:
    """No engine outlives its run, not even one that never reads its input again (#209).

    The first test engine hangs at its first ``go`` while the other worker
    plays on, until the run ends. A worker the coordinator terminates can't
    quit its engines, and the hung engine never notices the end of its input
    and ignores SIGTERM, so only a SIGKILL ends it.
    """

    @staticmethod
    def _start(
        root: Path,
        test: str,
        *args: str,
        start_method: str | None = None,
        stderr_path: Path | None = None,
    ) -> subprocess.Popen[str]:
        """Start the runner at two workers, ``base-engine`` against ``test``.

        It runs as ``python -m sprt_runner`` would, with SIGHUP at its default
        even if pytest ignores it, as under nohup. With a ``start_method``, the
        runner starts its workers that way, as a caller that chooses one would.
        Otherwise it picks its own, the forkserver. Its stderr goes to
        ``stderr_path`` if given.
        """
        boot = "import signal; signal.signal(signal.SIGHUP, signal.SIG_DFL); "
        if start_method is not None:
            boot += f"import multiprocessing; multiprocessing.set_start_method({start_method!r}); "
        boot += "import runpy; runpy.run_module('sprt_runner', run_name='__main__', alter_sys=True)"
        with contextlib.ExitStack() as stack:
            stderr: int | IO[str] = subprocess.DEVNULL
            if stderr_path is not None:
                # Append mode, so the runner's and workers' writes never overwrite each other.
                stderr = stack.enter_context(stderr_path.open("a"))
            return subprocess.Popen(
                [
                    *(sys.executable, "-c", boot, "run"),
                    *("--base", "base-engine", "--test", test, "--tc", "depth=1"),
                    *("--move-timeout-ms", "60000", "--concurrency", "2", *args),
                ],
                cwd=root,
                stdout=subprocess.PIPE,
                stderr=stderr,
                text=True,
                start_new_session=True,
            )

    @staticmethod
    def _finish(proc: subprocess.Popen[str], limit_s: float) -> list[dict[str, object]]:
        """Wait for the runner to exit by itself and return its messages.

        Workers inherit the runner's output, so one left running keeps it open
        after the runner has gone.
        """
        try:
            out, _ = proc.communicate(timeout=limit_s)
        except subprocess.TimeoutExpired:
            if proc.poll() is not None:
                pytest.fail(
                    f"the runner exited ({proc.returncode}), but something it started "
                    f"still held its output {limit_s} s later"
                )
            pytest.fail(f"the runner was still running after {limit_s} s")
        return _parse_json_lines(out)

    @staticmethod
    def _wait_until_hung(proc: subprocess.Popen[str], record: Path) -> int:
        """Wait for an engine to hang and return its pid, failing after 30 s."""
        deadline = time.monotonic() + 30
        while (hung := _hung_engine(record)) is None:
            assert proc.poll() is None, "the runner exited before an engine hung"
            assert time.monotonic() < deadline, "no engine hung within 30 s"
            time.sleep(0.05)
        return hung

    @staticmethod
    def _assert_nothing_left(hung: int, sid: int) -> None:
        """The hung engine and everything else in the runner's session go within 10 s."""
        deadline = time.monotonic() + 10
        while _process_exists(hung):
            assert time.monotonic() < deadline, "the hung engine is still running"
            time.sleep(0.05)
        while not _session_is_empty(sid):
            assert time.monotonic() < deadline, "processes were left in the runner's session"
            time.sleep(0.05)

    @pytest.mark.parametrize(
        "start_method", [None, "fork", "spawn"], ids=["default", "fork", "spawn"]
    )
    def test_sigterm(self, hang_first_repo_root: Path, start_method: str | None) -> None:
        """The runner gets SIGTERM once the engine has hung.

        It runs with the runner's own start method, the forkserver, and with
        each start method a caller can choose instead.
        """
        if start_method is not None and start_method not in multiprocessing.get_all_start_methods():
            pytest.skip(f"{start_method} isn't available on this platform")
        proc = self._start(hang_first_repo_root, "hangs", start_method=start_method)
        try:
            hung = self._wait_until_hung(proc, hang_first_repo_root / "hangs.hung")

            proc.send_signal(signal.SIGTERM)
            messages = self._finish(proc, 10)

            assert proc.returncode == 1
            assert messages[-1]["type"] == "interrupted"
            self._assert_nothing_left(hung, proc.pid)
        finally:
            _kill_session(proc.pid)
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=10)

    def test_a_decision(self, hang_first_repo_root: Path) -> None:
        """The other worker's games are identical draws, and the fifth accepts H0."""
        proc = self._start(hang_first_repo_root, "hangs", "--elo0", "0", "--elo1", "200")
        try:
            messages = self._finish(proc, 60)
            hung = _hung_engine(hang_first_repo_root / "hangs.hung")

            assert hung is not None, "no engine hung before the run ended"
            assert proc.returncode == 0
            assert (messages[-1]["type"], messages[-1].get("result")) == ("complete", "H0")
            self._assert_nothing_left(hung, proc.pid)
        finally:
            _kill_session(proc.pid)
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=10)

    def test_a_fatal_stop(self, hang_first_repo_root: Path) -> None:
        """The other worker's games fail, and two failures in a row stop the run."""
        proc = self._start(hang_first_repo_root, "hangs-then-fails")
        try:
            messages = self._finish(proc, 60)
            hung = _hung_engine(hang_first_repo_root / "hangs-then-fails.hung")

            assert hung is not None, "no engine hung before the run ended"
            assert proc.returncode == 1
            last = messages[-1]
            assert last["type"] == "error"
            assert str(last["message"]).startswith("Aborting after 2 failed games in a row")
            self._assert_nothing_left(hung, proc.pid)
        finally:
            _kill_session(proc.pid)
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=10)

    def test_a_hangup(self, hang_first_repo_root: Path) -> None:
        """SIGHUP reaches the runner's process group once the engine has hung.

        That's what a terminal sends to its foreground group when it hangs
        up. The workers aren't in that group, so the runner has to end them.
        The forkserver and its resource tracker are in it, and must survive
        the hangup: with the forkserver gone, every worker would look dead.
        """
        stderr_path = hang_first_repo_root / "stderr.log"
        proc = self._start(hang_first_repo_root, "hangs", stderr_path=stderr_path)
        try:
            hung = self._wait_until_hung(proc, hang_first_repo_root / "hangs.hung")

            os.killpg(proc.pid, signal.SIGHUP)
            messages = self._finish(proc, 10)

            assert proc.returncode == 1
            assert messages[-1]["type"] == "interrupted"
            assert [m for m in messages if m["type"] == "error"] == []
            self._assert_nothing_left(hung, proc.pid)
            assert "process died unexpectedly" not in stderr_path.read_text()
        finally:
            _kill_session(proc.pid)
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=10)

    def test_a_dead_worker(self, hang_first_repo_root: Path) -> None:
        """The hung engine's worker is SIGKILLed, and the run goes on.

        The coordinator finds the death and kills the dead worker's group, so
        the engine goes while the run is still playing. One death isn't a full
        round at two workers, so SIGTERM ends the run.
        """
        proc = self._start(hang_first_repo_root, "hangs")
        try:
            hung = self._wait_until_hung(proc, hang_first_repo_root / "hangs.hung")
            worker = _process_table()[hung][0]
            assert worker != proc.pid

            os.kill(worker, signal.SIGKILL)
            deadline = time.monotonic() + 10
            while _process_exists(hung):
                assert proc.poll() is None, "the runner exited after one worker died"
                assert time.monotonic() < deadline, "the hung engine is still running"
                time.sleep(0.05)
            assert proc.poll() is None, "the runner exited after one worker died"

            proc.send_signal(signal.SIGTERM)
            messages = self._finish(proc, 10)

            assert proc.returncode == 1
            assert messages[-1]["type"] == "interrupted"
            errors = [str(m["message"]) for m in messages if m["type"] == "error"]
            assert len(errors) == 1
            assert re.fullmatch(
                rf"Worker for game \S+ died unexpectedly \(pid={worker}\)", errors[0]
            )
            self._assert_nothing_left(hung, proc.pid)
        finally:
            _kill_session(proc.pid)
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=10)
