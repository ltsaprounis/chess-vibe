"""CLI entry point and SPRT test orchestrator.

Provides the CLI interface for running SPRT tests between engine pairs.
Outputs JSON-lines to stdout for consumption by the backend. Errors go
to stderr only.

Uses ``multiprocessing`` for game-level parallelism with ``asyncio``
inside each worker for UCI I/O. Workers report results via
``multiprocessing.Queue``; the coordinator aggregates single-threaded.

Message types:
    - ``start``: The run's first line, once its opening book has loaded. It
      records the seed for the order of the book's positions, which
      ``--seed`` replays.
    - ``game_result``: Result of a single game.
    - ``progress``: Running SPRT statistics.
    - ``error``: An error. Most concern one game or worker, and the run
      carries on. A fatal one is the run's last line, and the CLI then
      exits 1.
    - ``complete``: The run's result: an SPRT decision, ``H0`` or ``H1``, or
      at ``--max-games``, ``inconclusive`` without a decision or ``fixed``
      with ``--no-early-stop``. It carries the tallies, the games per
      termination, and an Elo estimate with its 95% interval.
    - ``interrupted``: The run's last line when SIGTERM, SIGHUP or SIGINT
      stops it once its games have begun, with the number of games played.
      A signal before then, as during an engine build, can end the run with
      no line at all.
"""

from __future__ import annotations

import argparse
import asyncio
import collections
import contextlib
import json
import logging
import multiprocessing
import multiprocessing.forkserver
import os
import queue
import secrets
import select
import shlex
import signal
import sys
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from types import FrameType
from typing import IO, NoReturn, cast

from shared.storage.models import Game, GameResult, Move
from shared.storage.pgn_export import export_game_to_pgn
from shared.time_control import (
    TimeControl,
    parse_time_control,
)
from shared.uci_client import UCIClient

from sprt_runner.adjudication import AdjudicationConfig, validate_syzygy_path
from sprt_runner.game import (
    DEFAULT_MOVE_TIMEOUT_MS,
    DEFAULT_TIME_MARGIN_MS,
    GameConfig,
    TerminationReason,
    play_game,
)
from sprt_runner.openings import (
    OpeningPair,
    load_openings,
    make_opening_pairs,
    shuffle_openings,
)
from sprt_runner.sprt import SPRTDecision, estimate_elo, sprt_test
from sprt_runner.worktree import (
    EngineSpec,
    RunWorktrees,
    parse_engine_spec,
    remove_worktrees,
    resolve_commits,
    resolve_engine_path,
)

logger = logging.getLogger(__name__)

# How long (seconds) one ``result_queue.get()`` in the SPRT loop waits before
# the coordinator checks for dead workers and waits again. It bounds how long
# a dead worker goes unnoticed, and how long the process lingers after
# SIGTERM or SIGINT, since ``asyncio.run`` waits for that blocked get (#198).
# Results are read as soon as they arrive, whatever this is set to.
_QUEUE_TIMEOUT_SECONDS: float = 0.5

# How long an engine has to answer ``uci``, and then again to answer
# ``isready``, as a game starts. Measured on an M4 Max through this CLI at 9
# workers, a stand-in for a numba lab engine (numpy, numba and 12 cached njit
# kernels, run from its own venv) took at most 3.1 s, in the first round
# after a build that left its caches cold, and 1.2 s once warm. Run through
# ``uv run --with`` on every launch, it took at most 5.7 s. 30 s leaves room
# for heavier imports and a busier machine. An engine that hangs at startup
# costs a worker the limit, or twice it if the engine answers ``uci`` and then
# hangs on ``isready``, plus up to 5 s while it's told to quit.
DEFAULT_HANDSHAKE_TIMEOUT_MS: int = 30_000

# The book the CLI plays from without ``--book``. It's resolved from the
# working directory, which is the repo root, as ``engines.json`` is.
# ``books/README.md`` says where it comes from (#12).
DEFAULT_BOOK: str = "books/2moves_v1.epd"


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@dataclass
class RunConfig:
    """Configuration for an SPRT test run.

    Attributes:
        base: Base engine specification (ENGINE[:COMMIT]).
        test: Test engine specification (ENGINE[:COMMIT]).
        time_control: Time control for games.
        elo0: Null hypothesis Elo difference.
        elo1: Alternative hypothesis Elo difference.
        alpha: Type-I error rate.
        beta: Type-II error rate.
        book_path: Path to the opening book file (EPD or PGN), or None to
            play every game from the initial position. The CLI passes
            :data:`DEFAULT_BOOK` when ``--book`` is omitted.
        concurrency: Number of concurrent game worker processes.
        adjudication: Adjudication configuration.
        repo_root: Root of the git repository.
        keep_worktrees: If True, preserve worktrees after test completes.
        output_dir: Directory to write game files into, or None to not save them.
        test_id: SPRT test ID stamped into each game record, or None.
        time_margin_ms: Grace on clock and movetime searches, in milliseconds.
            See :class:`~sprt_runner.game.GameConfig`.
        move_timeout_ms: Limit on depth and nodes searches, in milliseconds.
            See :class:`~sprt_runner.game.GameConfig`.
        handshake_timeout_ms: Limit on each of an engine's answers to ``uci``
            and ``isready`` when a game starts, in milliseconds.
        max_games: Number of scored games after which the run stops, or None
            for no limit. A failed game or a dead worker isn't scored, so
            another game takes its place.
        early_stop: Whether an SPRT decision ends the run. Without it, the
            run plays exactly ``max_games`` games, which must then be set:
            :func:`run_sprt` refuses to start otherwise.
        seed: Seed for the order of the book's positions, or None for the
            run to pick one at random. The run's ``start`` line records it.
    """

    base: str
    test: str
    time_control: TimeControl
    elo0: float
    elo1: float
    alpha: float = 0.05
    beta: float = 0.05
    book_path: Path | None = None
    concurrency: int = 1
    adjudication: AdjudicationConfig = field(default_factory=AdjudicationConfig)
    repo_root: Path = field(default_factory=lambda: Path.cwd())
    keep_worktrees: bool = False
    output_dir: Path | None = None
    test_id: str | None = None
    time_margin_ms: int = DEFAULT_TIME_MARGIN_MS
    move_timeout_ms: int = DEFAULT_MOVE_TIMEOUT_MS
    handshake_timeout_ms: int = DEFAULT_HANDSHAKE_TIMEOUT_MS
    max_games: int | None = None
    early_stop: bool = True
    seed: int | None = None


class RunAbortedError(Exception):
    """The run stopped on a fatal error, already reported as its last ``error`` line.

    The exception's message is that line's message. ``main()`` exits 1 on it,
    so a caller that checks the exit code doesn't mistake the stop for a
    finished test.
    """


# ---------------------------------------------------------------------------
# JSON-lines message formatters
# ---------------------------------------------------------------------------


def format_start_message(seed: int) -> str:
    """Format a run's first line as a JSON-lines message.

    Args:
        seed: The seed for the order of the book's positions. Passing it as
            ``--seed`` replays that order.

    Returns:
        Single-line JSON string.
    """
    return json.dumps({"type": "start", "seed": seed})


def format_game_result_message(
    game_id: str,
    result: GameResult,
    termination: str,
    move_count: int,
) -> str:
    """Format a game result as a JSON-lines message.

    Args:
        game_id: Unique game identifier.
        result: The game result.
        termination: How the game ended.
        move_count: Number of moves played.

    Returns:
        Single-line JSON string.
    """
    return json.dumps(
        {
            "type": "game_result",
            "game_id": game_id,
            "result": result.value,
            "termination": termination,
            "move_count": move_count,
        }
    )


def format_progress_message(
    wins: int,
    losses: int,
    draws: int,
    llr: float,
    lower_bound: float,
    upper_bound: float,
    games_total: int,
    errors: int = 0,
) -> str:
    """Format SPRT progress as a JSON-lines message.

    Args:
        wins: Wins for the test engine.
        losses: Losses for the test engine.
        draws: Drawn games.
        llr: Current log-likelihood ratio.
        lower_bound: Lower SPRT boundary.
        upper_bound: Upper SPRT boundary.
        games_total: Total games played.
        errors: Number of games that ended without a result: games whose
            worker died, and failed games, such as one whose engine couldn't
            start.

    Returns:
        Single-line JSON string.
    """
    return json.dumps(
        {
            "type": "progress",
            "wins": wins,
            "losses": losses,
            "draws": draws,
            "llr": llr,
            "lower_bound": lower_bound,
            "upper_bound": upper_bound,
            "games_total": games_total,
            "errors": errors,
        }
    )


def format_complete_message(
    result: str,
    total_games: int,
    llr: float,
    *,
    wins: int,
    losses: int,
    draws: int,
    errors: int,
    terminations: Mapping[str, int],
) -> str:
    """Format a run's result as a JSON-lines message.

    The message adds an Elo estimate from ``wins``, ``losses`` and ``draws``:
    ``elo``, with its 95% interval in ``elo_lower`` and ``elo_upper``. Each
    is null where it would be infinite, and all three are null with no games.

    Args:
        result: ``H0`` or ``H1`` for an SPRT decision. At the game limit,
            ``inconclusive`` if SPRT hadn't decided, or ``fixed`` if early
            stopping was off.
        total_games: Total games scored.
        llr: Final log-likelihood ratio.
        wins: Wins for the test engine.
        losses: Losses for the test engine.
        draws: Drawn games.
        errors: Games that ended without a result: failed games, and games
            whose worker died.
        terminations: Scored games per way of ending, named as in
            ``game_result`` messages.

    Returns:
        Single-line JSON string.
    """
    estimate = estimate_elo(wins=wins, losses=losses, draws=draws)
    return json.dumps(
        {
            "type": "complete",
            "result": result,
            "total_games": total_games,
            "llr": llr,
            "wins": wins,
            "losses": losses,
            "draws": draws,
            "errors": errors,
            "terminations": dict(terminations),
            "elo": estimate.elo,
            "elo_lower": estimate.lower,
            "elo_upper": estimate.upper,
        }
    )


def format_error_message(message: str) -> str:
    """Format an error as a JSON-lines message.

    Args:
        message: Error description.

    Returns:
        Single-line JSON string.
    """
    return json.dumps(
        {
            "type": "error",
            "message": message,
        }
    )


def _abort(message: str) -> NoReturn:
    """Report a fatal error as an ``error`` line and stop the run.

    Args:
        message: Why the run stopped.

    Raises:
        RunAbortedError: Always, carrying ``message``.
    """
    print(format_error_message(message), flush=True)
    raise RunAbortedError(message)


def format_interrupted_message(games_played: int) -> str:
    """Format an interruption notice as a JSON-lines message.

    Emitted when the SPRT run is interrupted by a signal (SIGINT/SIGTERM)
    before a statistical decision is reached.

    Args:
        games_played: Number of games completed before the interruption.

    Returns:
        Single-line JSON string.
    """
    return json.dumps(
        {
            "type": "interrupted",
            "games_played": games_played,
        }
    )


# ---------------------------------------------------------------------------
# Game persistence helpers
# ---------------------------------------------------------------------------


def _write_game(output_dir: Path, game: Game) -> None:
    """Write a game's eval JSON and PGN to *output_dir*.

    Args:
        output_dir: Directory to write files into.
        game: The game to persist.
    """
    output_dir.mkdir(parents=True, exist_ok=True)

    eval_path = output_dir / f"{game.id}.eval.json"
    eval_path.write_text(
        json.dumps(_game_to_dict(game), indent=2),
        encoding="utf-8",
    )

    pgn_path = output_dir / f"{game.id}.pgn"
    pgn_path.write_text(export_game_to_pgn(game), encoding="utf-8")


def _game_to_dict(game: Game) -> dict[str, object]:
    """Serialise a :class:`Game` to a JSON-compatible dict."""
    return {
        "id": game.id,
        "white_engine": game.white_engine,
        "black_engine": game.black_engine,
        "result": game.result.value,
        "opening_name": game.opening_name,
        "sprt_test_id": game.sprt_test_id,
        "start_fen": game.start_fen,
        "time_control": _tc_to_dict(game.time_control) if game.time_control else None,
        "created_at": game.created_at.isoformat(),
        "moves": [
            {
                "uci": m.uci,
                "san": m.san,
                "fen_after": m.fen_after,
                "score_cp": m.score_cp,
                "score_mate": m.score_mate,
                "depth": m.depth,
                "seldepth": m.seldepth,
                "pv": m.pv,
                "nodes": m.nodes,
                "time_ms": m.time_ms,
                "clock_white_ms": m.clock_white_ms,
                "clock_black_ms": m.clock_black_ms,
            }
            for m in game.moves
        ],
    }


def _tc_to_dict(tc: object) -> dict[str, object]:
    """Serialise a time control to a JSON-compatible dict."""
    from shared.time_control import (
        DepthTimeControl,
        FixedTimeControl,
        IncrementTimeControl,
        NodesTimeControl,
    )

    if isinstance(tc, FixedTimeControl):
        return {"type": "fixed_time", "movetime_ms": tc.movetime_ms}
    if isinstance(tc, IncrementTimeControl):
        return {
            "type": "increment",
            "wtime_ms": tc.wtime_ms,
            "btime_ms": tc.btime_ms,
            "winc_ms": tc.winc_ms,
            "binc_ms": tc.binc_ms,
            "moves_to_go": tc.moves_to_go,
        }
    if isinstance(tc, DepthTimeControl):
        return {"type": "depth", "depth": tc.depth}
    if isinstance(tc, NodesTimeControl):
        return {"type": "nodes", "nodes": tc.nodes}
    raise TypeError(f"Unknown time control type: {type(tc)}")


# ---------------------------------------------------------------------------
# SPRT orchestration
# ---------------------------------------------------------------------------


def _resolve_run_command(run_cmd: str, engine_dir: Path) -> str:
    """Resolve an engine run command to a full executable path.

    The run command from ``engines.json`` is relative to the engine
    directory. This function resolves the first token (the executable)
    to a full path while preserving any arguments.

    Args:
        run_cmd: Run command from the engine registry.
        engine_dir: Directory where the engine is located.

    Returns:
        The resolved command string with full path to executable.
    """
    parts = run_cmd.split()
    if not parts:
        return run_cmd

    # Resolve the executable relative to engine_dir
    executable = engine_dir / parts[0]
    resolved_parts = [shlex.quote(str(executable)), *parts[1:]]
    return " ".join(resolved_parts)


# ---------------------------------------------------------------------------
# Worker process for multiprocessing concurrency
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class WorkerTask:
    """A game task to be executed by a worker process.

    Attributes:
        game_id: Unique game identifier.
        white_cmd: Resolved command for the white engine.
        black_cmd: Resolved command for the black engine.
        game_config: Configuration for this game.
        swap_colors: Whether colours are swapped (test plays white).
        white_label: How errors name the white engine, such as
            ``base engine random-engine``.
        black_label: How errors name the black engine.
        handshake_timeout_ms: Limit on each of an engine's answers to ``uci``
            and ``isready``, in milliseconds.
    """

    game_id: str
    white_cmd: str
    black_cmd: str
    game_config: GameConfig
    swap_colors: bool
    white_label: str
    black_label: str
    handshake_timeout_ms: int = DEFAULT_HANDSHAKE_TIMEOUT_MS


@dataclass(frozen=True)
class WorkerResult:
    """Result from a worker process sent via multiprocessing.Queue.

    Attributes:
        game_id: Unique game identifier.
        result: The game result.
        termination: How the game ended.
        move_count: Number of moves played.
        swap_colors: Whether colours were swapped.
        error: Error message if the game failed, or None.
    """

    game_id: str
    result: GameResult | None
    termination: str | None
    move_count: int
    swap_colors: bool
    error: str | None = None
    moves: list[Move] = field(default_factory=list[Move])
    start_fen: str | None = None


def _describe(error: Exception) -> str:
    """Return an exception's message, or its type's name when it has none."""
    return str(error) or type(error).__name__


def _failed_game(task: WorkerTask, error: str) -> WorkerResult:
    """Return the result of a game that ended without one, saying why."""
    return WorkerResult(
        game_id=task.game_id,
        result=None,
        termination=None,
        move_count=0,
        swap_colors=task.swap_colors,
        error=error,
    )


async def _play_single_game(task: WorkerTask) -> WorkerResult:
    """Play a single game (async, runs inside a worker process).

    White's engine starts first, then Black's. Each must answer ``uci`` and
    then ``isready``, each within the task's ``handshake_timeout_ms``. An
    engine that can't start fails the game with an error naming it.

    Args:
        task: The game task to execute.

    Returns:
        WorkerResult with the game outcome, or with an error if the game failed.
    """
    white_engine = UCIClient(task.white_cmd)
    black_engine = UCIClient(task.black_cmd)
    handshake_timeout_s = task.handshake_timeout_ms / 1000

    try:
        for engine, label, colour in (
            (white_engine, task.white_label, "White"),
            (black_engine, task.black_label, "Black"),
        ):
            try:
                await engine.start()
                await engine.uci(timeout=handshake_timeout_s)
                await engine.isready(timeout=handshake_timeout_s)
            except Exception as e:
                return _failed_game(task, f"{label} ({colour}) failed to start: {_describe(e)}")

        outcome = await play_game(
            white=white_engine,
            black=black_engine,
            config=task.game_config,
        )

        return WorkerResult(
            game_id=task.game_id,
            result=outcome.result,
            termination=outcome.termination.value,
            move_count=len(outcome.moves),
            swap_colors=task.swap_colors,
            moves=outcome.moves,
            start_fen=outcome.start_fen,
        )
    except Exception as e:
        return _failed_game(task, _describe(e))
    finally:
        # quit() kills an engine it can't tell to quit, rather than raise
        # (#209). Should anything else make it raise, the game's result must
        # still be returned, and the other engine quit.
        for engine, label in ((white_engine, task.white_label), (black_engine, task.black_label)):
            try:
                await engine.quit()
            except Exception:
                logger.warning("Couldn't tell the %s to quit", label, exc_info=True)


def _configure_logging() -> None:
    """Send INFO and above to stderr with a timestamp, level and logger name.

    A no-op once the root logger has a handler, so a forked worker keeps the
    setup it inherited.
    """
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )


def worker_entry(
    task: WorkerTask,
    result_queue: multiprocessing.Queue[WorkerResult],
) -> None:
    """Entry point for a worker process.

    Runs an asyncio event loop to play a single game and puts the
    result onto the multiprocessing queue.

    Args:
        task: The game task to execute.
        result_queue: Queue to send results back to the coordinator.
    """
    # main() starts workers from a forkserver, whose children begin with
    # default signal handling. A worker forked from the coordinator (when a
    # caller chose fork, or for in-process callers on POSIX platforms other
    # than macOS up to Python 3.13) starts with the coordinator's handlers
    # instead. asyncio's SIGTERM handler would make it ignore ``terminate()``,
    # so each worker still playing at a decision or a shutdown would cost 5 s,
    # one after another, before SIGKILL. The coordinator's SIGINT handler
    # belongs to the coordinator's event loop; Python's own handler lets
    # ``asyncio.run`` below install this worker's. (asyncio already clears the
    # inherited wakeup fd at fork.) Under fork, a SIGTERM that lands before
    # these lines, a window of about a millisecond, is still lost; they come
    # first to keep it short.
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    signal.signal(signal.SIGINT, signal.default_int_handler)
    # Lead a process group of its own, which the engines this worker starts
    # join. The coordinator kills the group when it terminates the worker or
    # finds it dead, so an engine that has stopped reading its input can't
    # outlive the worker (#209). An engine's own child processes, as behind a
    # wrapper such as ``uv run``, can still outlive a game that ends
    # normally, since quit() kills only the process it started. Out of the
    # terminal's foreground group, the worker no longer gets Ctrl-C or a
    # hangup from the terminal; the coordinator ends it instead. It ignores
    # SIGTTOU, with which a terminal set to ``stty tostop`` would stop it the
    # first time it logs.
    os.setpgid(0, 0)
    signal.signal(signal.SIGTTOU, signal.SIG_IGN)
    # main() starts the forkserver ignoring SIGHUP; its workers needn't. Only
    # now that this worker has left the runner's group, which a terminal's
    # hangup reaches, can it stop ignoring it.
    signal.signal(signal.SIGHUP, signal.SIG_DFL)
    # Workers started by forkserver or spawn don't inherit the runner's
    # logging setup, so their warnings would lose their format and their INFO
    # lines would be dropped.
    _configure_logging()
    worker_result = asyncio.run(_play_single_game(task))
    result_queue.put(worker_result)


def _cleanup_workers(
    workers: list[multiprocessing.Process],
) -> list[multiprocessing.Process]:
    """Drop workers that have exited and return the ones that haven't.

    Dropping them releases their ``Process`` objects, and with them the file
    descriptors each one keeps open. ``join()`` is called only once a worker
    has exited, so it returns at once. Joining live workers with a timeout
    after every result cost about a second per worker per result (#187).

    Args:
        workers: Worker processes whose games have finished.

    Returns:
        A new list containing only the workers that haven't exited yet.
    """
    still_alive: list[multiprocessing.Process] = []
    for w in workers:
        if w.is_alive():
            still_alive.append(w)
        else:
            w.join()
    return still_alive


def _drain_results(
    result_queue: multiprocessing.Queue[WorkerResult],
) -> list[WorkerResult]:
    """Read every result already waiting on the queue, without waiting for more.

    A result whose bytes are still being written is read to its end. Call
    this only while nothing else is reading the queue: a reader blocked in
    ``get`` holds the queue's read lock, and this would then find nothing.

    Args:
        result_queue: Queue the workers put their results on.

    Returns:
        The results that were waiting, in queue order.
    """
    drained: list[WorkerResult] = []
    while True:
        try:
            drained.append(result_queue.get_nowait())
        except queue.Empty:
            return drained


def _kill_worker_group(worker: multiprocessing.Process) -> None:
    """SIGKILL what's left of a worker's process group: the engines it started.

    Each worker leads a process group, which its engines join (see
    :func:`worker_entry`). Call this once the worker has exited or been sent
    SIGKILL, when it can no longer start an engine. The group outlives the
    worker while an engine is left in it, and its ID isn't reused as a process
    ID until the group is gone.

    Args:
        worker: A worker that has exited or been sent SIGKILL. One that never
            started has no group.
    """
    if worker.pid is None:
        return
    # An empty group raises ProcessLookupError. On macOS, a group whose only
    # process is an unreaped zombie, as the worker can be for a moment, raises
    # PermissionError.
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(worker.pid, signal.SIGKILL)


def _terminate_all_workers(active_workers: list[multiprocessing.Process]) -> None:
    """Terminate all active workers using SIGTERM → join → SIGKILL, then their engines.

    Sends ``SIGTERM`` to each worker, waits briefly, and escalates to
    ``SIGKILL`` if the worker does not exit in time. Once it has exited, or
    been sent SIGKILL, its process group is killed, taking any engine still
    running with it. A KeyboardInterrupt meanwhile, as a further Ctrl-C can
    raise while the run is blocked here (see ``run_sprt``), sends each
    worker not yet ended, and its engines, SIGKILL before it goes on: left,
    they'd play out their games, which the runner would wait for as it
    exits.

    Args:
        active_workers: Workers to terminate.
    """
    for ended, w in enumerate(active_workers):
        try:
            w.terminate()
            w.join(timeout=5)
            if w.is_alive():
                logger.warning(
                    "Worker %d did not exit after SIGTERM, sending SIGKILL",
                    w.pid,
                )
                w.kill()
                w.join(timeout=2)
            _kill_worker_group(w)
        except BaseException:
            for rest in active_workers[ended:]:
                rest.kill()
                _kill_worker_group(rest)
            raise


def _stalled(stream: object) -> bool:
    """Whether ``stream`` has no room for a write now, as select sees it: a pipe no one reads.

    On macOS, a pipe with a little room left but less than a whole atomic
    write's counts too.
    """
    try:
        _, ready, _ = select.select([], [cast("IO[str]", stream).fileno()], [], 0)
    except (AttributeError, OSError, ValueError):
        return False
    return not ready


def _output_nowhere(stream: object) -> None:
    """Point the descriptor ``stream`` writes to at /dev/null, so that nothing written blocks."""
    try:
        fd = cast("IO[str]", stream).fileno()
        nowhere = os.open(os.devnull, os.O_WRONLY)
    except (AttributeError, OSError, ValueError):
        return
    try:
        os.dup2(nowhere, fd)
    except OSError:
        pass
    finally:
        os.close(nowhere)


async def run_sprt(config: RunConfig) -> None:
    """Run a complete SPRT test.

    Resolves engine paths, loads the opening book in an order
    ``config.seed`` fixes, plays games using
    ``multiprocessing`` for game-level parallelism (with ``asyncio``
    inside each worker for UCI I/O), and streams JSON-lines progress
    to stdout. Workers report via ``multiprocessing.Queue``; the
    coordinator aggregates single-threaded. The run ends at an SPRT
    decision, unless ``config.early_stop`` is off, or once
    ``config.max_games`` games are scored.

    Both specs' commits are resolved before either is checked out. The
    worktrees engine resolution makes, or reuses as clean checkouts of
    their commits, are removed however the run ends, unless
    ``config.keep_worktrees`` is True; a reused one only if it's still a
    clean checkout. A ``.worktrees/<sha>`` it refuses to reuse stops the
    run and is left as it was.

    On ``SIGTERM``, and on ``SIGHUP`` and ``SIGINT`` unless the run started
    out ignoring them, the current asyncio task is cancelled, which triggers
    graceful worker termination inside ``_run_sprt_inner``. The handlers
    stay until the run's worktrees are removed. The first signal cancels
    the run; the removals then get up to 30 s, and any later Ctrl-C stops
    the wait, though not git (see ``remove_worktrees``). Any later SIGTERM
    or SIGHUP is logged. A SIGINT that comes before the loop has taken the
    last one, as when the run is blocked writing to a pipe no one reads,
    raises KeyboardInterrupt where the run is, as ``asyncio.run`` would, if
    it's the run's own task that's blocked; and a Ctrl-C once a signal has
    stopped the run, or while one is waiting, points the run's output
    nowhere if no one reads it, so that nothing more blocks on it.

    Args:
        config: Run configuration.

    Raises:
        ValueError: If the game limits would never end the run:
            ``config.max_games`` below 1, or ``config.early_stop`` off with no
            ``config.max_games``. Also if ``config.seed`` is negative, since
            :mod:`random` gives a seed and its negative the same order. It's
            raised before anything starts.
        RunAbortedError: If the run stopped on a fatal error, such as a failed
            engine build, an unreadable or empty opening book, a broken result queue,
            or a full round of worker deaths or of failed games. It's raised
            after the error is printed and after the workers and worktrees
            are cleaned up.
        KeyboardInterrupt: If SIGINT cancelled the run, once it has cleaned
            up, as ``asyncio.run`` would raise it: Ctrl-C ends the run as it
            ends any program, and ``main()`` exits 130.
    """
    # main() refuses these with an error line. A caller that builds its own
    # config would otherwise get a run that never ends.
    if config.max_games is not None and config.max_games < 1:
        raise ValueError(f"max_games must be at least 1, got {config.max_games}")
    if not config.early_stop and config.max_games is None:
        raise ValueError("early_stop=False requires max_games")
    # random gives a seed and its negative the same order, so the start line
    # would record a seed that --seed refuses.
    if config.seed is not None and config.seed < 0:
        raise ValueError(f"seed must not be negative, got {config.seed}")
    # Parsed before any signal is taken over, so a spec that doesn't parse
    # leaves none behind.
    base_spec = parse_engine_spec(config.base)
    test_spec = parse_engine_spec(config.test)

    # SIGTERM cancels the task, which triggers the graceful shutdown path. So
    # does SIGHUP. A terminal that hangs up sends it to the runner's process
    # group, which no longer holds the workers, each of which leads a group of
    # its own, so without a handler the runner would die without its cleanup
    # and leave every worker to play out its game. So does SIGINT, which
    # asyncio.run would otherwise handle, cancelling the task once and raising
    # KeyboardInterrupt on the next: then a Ctrl-C during the cleanup, after
    # one that stopped the run, would end git part-way through a removal. A
    # run started out ignoring SIGHUP, as under nohup, or SIGINT, as a shell
    # starts a background job, goes on ignoring it.
    #
    # The first signal cancels the run, and so does any later SIGINT, which
    # stops the wait for the removals (see remove_worktrees). A later SIGTERM
    # or SIGHUP doesn't: stopping make dev with Ctrl-C sends the runner, in
    # the backend's process group, SIGINT, and the backend's own SIGTERM a
    # moment later, which mustn't count as another Ctrl-C.
    loop = asyncio.get_running_loop()
    current_task = asyncio.current_task()
    received: list[signal.Signals] = []

    def _on_signal(sig: signal.Signals) -> None:
        first = not received
        received.append(sig)
        if first:
            logger.info("Received %s — cancelling SPRT task", sig.name)
        elif sig is signal.SIGINT:
            again = "again" if received[0] is signal.SIGINT else "while the run is stopping"
            logger.info("Received %s %s — cancelling SPRT task again", sig.name, again)
        else:
            logger.info("Received %s — the run is already stopping", sig.name)
            return
        if current_task is not None:
            current_task.cancel()

    # SIGINT is taken with a handler of Python's own, not the loop's, which
    # only runs once the loop does: blocked writing to a pipe no one reads,
    # it never would. The handler hands the signal to the loop. If the loop
    # hasn't taken the last one yet, it raises KeyboardInterrupt where the
    # run is, as asyncio.run's own does on a second SIGINT, but only in the
    # run's own task: raised in another, such as the removals', it would end
    # that one instead, and the run would go on. A Ctrl-C once a signal has
    # stopped the run, or while one is waiting, with the run's output going
    # to a reader that has stopped reading, points that output nowhere, so
    # that nothing more blocks on it, the run's end included: its last lines
    # are lost to a reader that comes back.
    sigint_waiting = False

    def _take_sigint() -> None:
        nonlocal sigint_waiting
        sigint_waiting = False
        _on_signal(signal.SIGINT)

    def _on_sigint(signum: int, frame: FrameType | None) -> None:
        nonlocal sigint_waiting
        if (received or sigint_waiting) and _stalled(sys.stdout):
            _output_nowhere(sys.stdout)
        if sigint_waiting and asyncio.current_task(loop) is current_task:
            raise KeyboardInterrupt
        sigint_waiting = True
        loop.call_soon_threadsafe(_take_sigint)

    registered: list[signal.Signals] = []
    try:
        for sig in (signal.SIGTERM, signal.SIGHUP):
            if sig is signal.SIGTERM or signal.getsignal(sig) is not signal.SIG_IGN:
                loop.add_signal_handler(sig, _on_signal, sig)
                registered.append(sig)
    except NotImplementedError:
        pass  # Windows — add_signal_handler isn't supported
    sigint_taken = False
    previous_sigint = None
    if signal.getsignal(signal.SIGINT) is not signal.SIG_IGN:
        with contextlib.suppress(ValueError):  # Not in the main thread.
            previous_sigint = signal.signal(signal.SIGINT, _on_sigint)
            sigint_taken = True

    # The worktrees this run makes, or reuses, which it removes at the end.
    # Engine resolution adds each one, a new one before it's checked out, and
    # never one it refuses, which could be someone's work.
    worktrees = RunWorktrees()

    try:
        try:
            await _run_sprt_inner(config, base_spec, test_spec, worktrees)
        finally:
            try:
                if not config.keep_worktrees:
                    # A signal that stopped the run has spent its cancel: the
                    # removals' time limit starts as they do.
                    await remove_worktrees(
                        worktrees,
                        repo_root=config.repo_root,
                        stopping=bool(received),
                        interruptible=sigint_taken,
                    )
            finally:
                for sig in registered:
                    loop.remove_signal_handler(sig)
                if sigint_taken:
                    # One installed from outside Python reads as None.
                    restored = previous_sigint if previous_sigint is not None else signal.SIG_DFL
                    signal.signal(signal.SIGINT, restored)
    except asyncio.CancelledError:
        if signal.SIGINT in received:
            raise KeyboardInterrupt from None
        raise


async def _run_sprt_inner(
    config: RunConfig, base_spec: EngineSpec, test_spec: EngineSpec, worktrees: RunWorktrees
) -> None:
    """Execute the core SPRT loop.

    Extracted from ``run_sprt`` so the outer function can wrap it in a
    ``try``/``finally`` block for worktree cleanup.

    Args:
        config: Run configuration.
        base_spec: Parsed base engine specification.
        test_spec: Parsed test engine specification.
        worktrees: The run's own worktrees, which engine resolution adds to.

    Raises:
        RunAbortedError: If the run stopped on a fatal error.
    """
    try:
        # Both commits are resolved before either is checked out, so a name
        # that doesn't resolve stops the run before anything is built.
        base_spec, test_spec = await resolve_commits(
            (base_spec, test_spec), repo_root=config.repo_root
        )
        base_run, base_dir = await resolve_engine_path(
            base_spec, repo_root=config.repo_root, worktrees=worktrees
        )
        test_run, test_dir = await resolve_engine_path(
            test_spec, repo_root=config.repo_root, worktrees=worktrees
        )
    except Exception as e:
        _abort(f"Failed to resolve engines: {e}")

    # Load the opening book, in this run's order. Played in file order, every
    # run would start on the same openings (#12).
    seed = config.seed if config.seed is not None else secrets.randbelow(2**32)
    opening_pairs: list[OpeningPair] = []
    if config.book_path is not None:
        try:
            fens = load_openings(config.book_path)
            opening_pairs = make_opening_pairs(shuffle_openings(fens, seed))
        except Exception as e:
            _abort(f"Failed to load opening book: {e}")
    print(format_start_message(seed), flush=True)

    # SPRT tracking
    wins = 0
    losses = 0
    draws = 0
    errors = 0
    games_played = 0
    pair_index = 0
    # Scored games per way of ending. Every reason is listed, so a caller can
    # read any of them from ``complete`` without a default.
    terminations = {reason.value: 0 for reason in TerminationReason}

    base_label = f"base engine {config.base}"
    test_label = f"test engine {config.test}"

    # Game persistence — save games when output_dir is provided
    output_dir = config.output_dir
    if output_dir is not None:
        output_dir.mkdir(parents=True, exist_ok=True)

    # Result queue for IPC from worker processes
    result_queue: multiprocessing.Queue[WorkerResult] = multiprocessing.Queue()

    # A game holds a slot from launch until its result is read. Its process
    # then moves to ``finished`` until it has exited and can be reaped. It may
    # still be shutting down when its result arrives, so freeing slots only on
    # process exit, or waiting for the exit, stalls the run (#187).
    running: dict[str, multiprocessing.Process] = {}
    finished: list[multiprocessing.Process] = []
    # Results read while checking for dead workers, handled before waiting again.
    pending: collections.deque[WorkerResult] = collections.deque()
    # Deaths since the last delivered result. A full round of them is fatal.
    consecutive_deaths = 0
    # Failed games since the last scored one. A full round of them is fatal too.
    consecutive_failures = 0

    try:
        while True:
            # Launch workers up to the concurrency limit. Under a game limit,
            # each game in flight may yet be scored, so it counts toward the
            # limit until it fails or its worker dies.
            while len(running) < config.concurrency and (
                config.max_games is None or games_played + len(running) < config.max_games
            ):
                # Select opening
                start_fen: str | None = None
                swap_colors = False
                if opening_pairs:
                    # A deterministic engine replays its game from a position
                    # it has played before, so repeats add little information.
                    if pair_index and pair_index % len(opening_pairs) == 0:
                        logger.warning(
                            "Every position in the opening book has been used; positions now repeat"
                        )
                    pair = opening_pairs[pair_index % len(opening_pairs)]
                    start_fen = pair.fen
                    swap_colors = pair.swap_colors
                    pair_index += 1
                else:
                    swap_colors = pair_index % 2 == 1
                    pair_index += 1

                # Determine colour assignment
                if swap_colors:
                    white_run, white_dir, white_label = test_run, test_dir, test_label
                    black_run, black_dir, black_label = base_run, base_dir, base_label
                else:
                    white_run, white_dir, white_label = base_run, base_dir, base_label
                    black_run, black_dir, black_label = test_run, test_dir, test_label

                white_cmd = _resolve_run_command(white_run, white_dir)
                black_cmd = _resolve_run_command(black_run, black_dir)

                game_id = str(uuid.uuid4())
                game_config = GameConfig(
                    time_control=config.time_control,
                    adjudication=config.adjudication,
                    start_fen=start_fen,
                    time_margin_ms=config.time_margin_ms,
                    move_timeout_ms=config.move_timeout_ms,
                )

                task = WorkerTask(
                    game_id=game_id,
                    white_cmd=white_cmd,
                    black_cmd=black_cmd,
                    game_config=game_config,
                    swap_colors=swap_colors,
                    white_label=white_label,
                    black_label=black_label,
                    handshake_timeout_ms=config.handshake_timeout_ms,
                )

                worker = multiprocessing.Process(
                    target=worker_entry,
                    args=(task, result_queue),
                )
                worker.start()
                running[game_id] = worker

            worker_result: WorkerResult | None
            if pending:
                worker_result = pending.popleft()
            else:
                # Offload the blocking queue.get() to a thread so the asyncio
                # event loop stays responsive (allows cancellation). The short
                # timeout bounds how long that thread outlives a cancellation.
                loop = asyncio.get_running_loop()
                try:
                    worker_result = await loop.run_in_executor(
                        None, lambda: result_queue.get(timeout=_QUEUE_TIMEOUT_SECONDS)
                    )
                except queue.Empty:
                    worker_result = None
                except Exception:
                    logger.exception("Unexpected error while reading from result queue")
                    _abort("Fatal error reading result queue; aborting")

            if worker_result is not None:
                delivered_by = running.pop(worker_result.game_id, None)
                if delivered_by is not None:
                    finished.append(delivered_by)
                # A failed game's result resets this too, since its worker
                # ran. Failed games have their own count.
                consecutive_deaths = 0
            finished = _cleanup_workers(finished)

            # A worker that exits without delivering a result has died. A
            # worker flushes its result into the pipe before it can exit (the
            # queue's feeder thread is joined at exit, as long as
            # ``worker_entry`` never calls ``cancel_join_thread`` or
            # ``os._exit``), so read what is waiting before declaring any of
            # them dead. No ``get`` is outstanding here, so nothing else holds
            # the queue's read lock.
            exited = [gid for gid, w in running.items() if not w.is_alive()]
            if exited:
                try:
                    drained = _drain_results(result_queue)
                except Exception:
                    logger.exception("Unexpected error while reading from result queue")
                    _abort("Fatal error reading result queue; aborting")
                if drained:
                    consecutive_deaths = 0
                pending.extend(drained)
                delivered = {r.game_id for r in pending}
                dead = [gid for gid in exited if gid not in delivered]
                for dead_game_id in dead:
                    dead_worker = running.pop(dead_game_id)
                    print(
                        format_error_message(
                            f"Worker for game {dead_game_id} died unexpectedly "
                            f"(pid={dead_worker.pid})"
                        ),
                        flush=True,
                    )
                    errors += 1
                    consecutive_deaths += 1
                    dead_worker.join()
                    _kill_worker_group(dead_worker)
                if dead and consecutive_deaths >= config.concurrency:
                    deaths = "death" if consecutive_deaths == 1 else "deaths"
                    _abort(
                        f"Aborting after {consecutive_deaths} worker {deaths} "
                        "in a row with no result"
                    )

            if worker_result is None:
                continue

            # Handle result. A failed game, such as one whose engine couldn't
            # start, is left out of the score, since it wasn't played. Scoring
            # it as a loss for the side that failed would hand the other side
            # wins whenever an engine is broken or the machine is overloaded.
            # It's counted in ``errors`` instead, so it can't go unseen (#197).
            if worker_result.error is not None:
                errors += 1
                consecutive_failures += 1
                print(
                    format_error_message(
                        f"Game {worker_result.game_id} failed: {worker_result.error}"
                    ),
                    flush=True,
                )
                if consecutive_failures >= config.concurrency:
                    games = "game" if consecutive_failures == 1 else "games"
                    _abort(
                        f"Aborting after {consecutive_failures} failed {games} in a row; "
                        f"the last: {worker_result.error}"
                    )
                continue

            if worker_result.result is None:
                continue

            games_played += 1
            consecutive_failures = 0
            termination = worker_result.termination or "unknown"
            terminations[termination] = terminations.get(termination, 0) + 1

            # Determine result from test engine's perspective
            if worker_result.swap_colors:
                # Test was white
                if worker_result.result == GameResult.WHITE_WIN:
                    wins += 1
                elif worker_result.result == GameResult.BLACK_WIN:
                    losses += 1
                else:
                    draws += 1
            else:
                # Test was black
                if worker_result.result == GameResult.BLACK_WIN:
                    wins += 1
                elif worker_result.result == GameResult.WHITE_WIN:
                    losses += 1
                else:
                    draws += 1

            # Output game result
            print(
                format_game_result_message(
                    game_id=worker_result.game_id,
                    result=worker_result.result,
                    termination=termination,
                    move_count=worker_result.move_count,
                ),
                flush=True,
            )

            # Persist game if storage is configured
            if output_dir is not None:
                # Determine engine names for white/black based on colour swap
                if worker_result.swap_colors:
                    white_engine = config.test
                    black_engine = config.base
                else:
                    white_engine = config.base
                    black_engine = config.test

                game = Game(
                    id=worker_result.game_id,
                    white_engine=white_engine,
                    black_engine=black_engine,
                    result=worker_result.result,
                    moves=worker_result.moves,
                    created_at=datetime.now(UTC),
                    sprt_test_id=config.test_id,
                    start_fen=worker_result.start_fen,
                    time_control=config.time_control,
                )
                try:
                    _write_game(output_dir, game)
                except Exception:
                    logger.exception("Failed to persist game %s", worker_result.game_id)

            # SPRT check
            sprt_result = sprt_test(
                wins=wins,
                losses=losses,
                draws=draws,
                elo0=config.elo0,
                elo1=config.elo1,
                alpha=config.alpha,
                beta=config.beta,
            )

            # Output progress
            print(
                format_progress_message(
                    wins=wins,
                    losses=losses,
                    draws=draws,
                    llr=sprt_result.llr,
                    lower_bound=sprt_result.lower_bound,
                    upper_bound=sprt_result.upper_bound,
                    games_total=games_played,
                    errors=errors,
                ),
                flush=True,
            )

            # Check stopping condition. A decision on the last game allowed
            # is still a decision.
            if config.early_stop and sprt_result.decision != SPRTDecision.CONTINUE:
                result_str = sprt_result.decision.value
            elif config.max_games is not None and games_played >= config.max_games:
                result_str = "inconclusive" if config.early_stop else "fixed"
            else:
                continue
            print(
                format_complete_message(
                    result=result_str,
                    total_games=games_played,
                    llr=sprt_result.llr,
                    wins=wins,
                    losses=losses,
                    draws=draws,
                    errors=errors,
                    terminations=terminations,
                ),
                flush=True,
            )
            # Terminate remaining workers before breaking
            _terminate_all_workers([*running.values(), *finished])
            running.clear()
            finished.clear()
            break

    except (KeyboardInterrupt, asyncio.CancelledError):
        logger.info("SPRT run interrupted — shutting down gracefully")
        # Report partial progress so the caller knows how far the test got
        if games_played > 0:
            partial_sprt = sprt_test(
                wins=wins,
                losses=losses,
                draws=draws,
                elo0=config.elo0,
                elo1=config.elo1,
                alpha=config.alpha,
                beta=config.beta,
            )
            print(
                format_progress_message(
                    wins=wins,
                    losses=losses,
                    draws=draws,
                    llr=partial_sprt.llr,
                    lower_bound=partial_sprt.lower_bound,
                    upper_bound=partial_sprt.upper_bound,
                    games_total=games_played,
                    errors=errors,
                ),
                flush=True,
            )
        print(format_interrupted_message(games_played), flush=True)
        raise

    finally:
        # Terminate any workers still alive (no-op if already cleared at
        # normal SPRT convergence).
        _terminate_all_workers([*running.values(), *finished])


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser.

    Returns:
        Configured argument parser.
    """
    parser = argparse.ArgumentParser(
        prog="sprt_runner",
        description="Run SPRT tests between chess engines",
    )
    sub = parser.add_subparsers(dest="command")
    run_parser = sub.add_parser("run", help="Run an SPRT test")

    run_parser.add_argument("--base", required=True, help="Base engine (ENGINE[:COMMIT])")
    run_parser.add_argument("--test", required=True, help="Test engine (ENGINE[:COMMIT])")
    run_parser.add_argument(
        "--tc", required=True, help="Time control (e.g. movetime=1000, depth=10)"
    )
    run_parser.add_argument("--elo0", type=float, default=0.0, help="H0 Elo bound")
    run_parser.add_argument("--elo1", type=float, default=5.0, help="H1 Elo bound")
    run_parser.add_argument(
        "--book",
        type=str,
        default=DEFAULT_BOOK,
        help=f"Path to opening book (EPD/PGN); default: {DEFAULT_BOOK}",
    )
    run_parser.add_argument(
        "--concurrency", type=int, default=1, help="Number of concurrent game worker processes"
    )
    run_parser.add_argument("--alpha", type=float, default=0.05, help="Type-I error rate")
    run_parser.add_argument("--beta", type=float, default=0.05, help="Type-II error rate")
    run_parser.add_argument(
        "--adjudicate-win", type=int, default=1000, help="Win adjudication threshold (cp)"
    )
    run_parser.add_argument(
        "--adjudicate-draw", type=int, default=10, help="Draw adjudication threshold (cp)"
    )
    run_parser.add_argument(
        "--syzygy-path", type=str, default=None, help="Path to Syzygy tablebase directory"
    )
    run_parser.add_argument(
        "--keep-worktrees",
        action="store_true",
        default=False,
        help="Preserve git worktrees after test completes (for debugging)",
    )
    run_parser.add_argument(
        "--output-dir",
        type=str,
        default=None,
        help="Directory to write game files (.eval.json + .pgn) into",
    )
    run_parser.add_argument(
        "--test-id",
        type=str,
        default=None,
        help="SPRT test ID stamped into each game record for filtering",
    )
    run_parser.add_argument(
        "--time-margin-ms",
        type=int,
        default=DEFAULT_TIME_MARGIN_MS,
        help="Grace added to the limit of clock and movetime searches (ms)",
    )
    run_parser.add_argument(
        "--move-timeout-ms",
        type=int,
        default=DEFAULT_MOVE_TIMEOUT_MS,
        help="Limit on depth and nodes searches (ms)",
    )
    run_parser.add_argument(
        "--handshake-timeout-ms",
        type=int,
        default=DEFAULT_HANDSHAKE_TIMEOUT_MS,
        help="Limit on each of an engine's answers to uci and isready as a game starts (ms)",
    )
    run_parser.add_argument(
        "--max-games",
        type=int,
        default=None,
        help="Stop after this many scored games; with no SPRT decision by then, "
        "the result is inconclusive",
    )
    run_parser.add_argument(
        "--no-early-stop",
        action="store_true",
        default=False,
        help="Play exactly --max-games games whatever the LLR; the result is fixed",
    )
    run_parser.add_argument(
        "--seed",
        type=int,
        default=None,
        help="Seed for the order of the book's positions; random if omitted. "
        "The run's first line, start, records it",
    )

    return parser


def _start_forkserver_ignoring_sighup() -> None:
    """Start the forkserver, and the resource tracker it starts, ignoring SIGHUP.

    Both stay in the runner's process group, which a terminal that hangs up
    sends SIGHUP to, and neither handles it. With the forkserver gone, every
    worker would look dead to the coordinator, so a hangup the runner handles
    (#209) could be reported as worker deaths, or end the run as a fatal
    error, rather than as an interrupted run. A signal ignored at exec stays
    ignored, so the two keep ignoring it. The runner's own disposition is put
    back afterwards.
    """
    previous = signal.signal(signal.SIGHUP, signal.SIG_IGN)
    try:
        multiprocessing.forkserver.ensure_running()
    finally:
        signal.signal(signal.SIGHUP, previous if previous is not None else signal.SIG_DFL)


def main() -> None:
    """CLI entry point for ``python -m sprt_runner``."""
    # Configure logging to stderr only
    _configure_logging()

    parser = build_parser()
    args = parser.parse_args()

    if args.command != "run":
        parser.print_help()
        sys.exit(1)

    try:
        tc = parse_time_control(args.tc)
    except ValueError as e:
        print(format_error_message(str(e)), flush=True)
        sys.exit(1)

    if args.time_margin_ms < 0:
        message = f"--time-margin-ms must not be negative, got {args.time_margin_ms}"
        print(format_error_message(message), flush=True)
        sys.exit(1)

    if args.move_timeout_ms <= 0:
        message = f"--move-timeout-ms must be positive, got {args.move_timeout_ms}"
        print(format_error_message(message), flush=True)
        sys.exit(1)

    if args.handshake_timeout_ms <= 0:
        message = f"--handshake-timeout-ms must be positive, got {args.handshake_timeout_ms}"
        print(format_error_message(message), flush=True)
        sys.exit(1)

    # With no worker slot the coordinator would launch nothing and wait forever.
    if args.concurrency < 1:
        message = f"--concurrency must be at least 1, got {args.concurrency}"
        print(format_error_message(message), flush=True)
        sys.exit(1)

    if args.max_games is not None and args.max_games < 1:
        message = f"--max-games must be at least 1, got {args.max_games}"
        print(format_error_message(message), flush=True)
        sys.exit(1)

    # A run that never stops early would never stop without a game limit.
    if args.no_early_stop and args.max_games is None:
        print(format_error_message("--no-early-stop requires --max-games"), flush=True)
        sys.exit(1)

    # random gives a seed and its negative the same order, so -1 would replay 1.
    if args.seed is not None and args.seed < 0:
        message = f"--seed must not be negative, got {args.seed}"
        print(format_error_message(message), flush=True)
        sys.exit(1)

    # Unlike --book/--output-dir, an explicitly-supplied path is validated
    # up front: silently running for hours without the adjudication the user
    # asked for is worse than refusing to start.
    syzygy_path: Path | None = None
    if args.syzygy_path is not None:
        try:
            syzygy_path = validate_syzygy_path(args.syzygy_path)
        except ValueError as e:
            print(format_error_message(str(e)), flush=True)
            sys.exit(1)

    adjudication = AdjudicationConfig(
        win_threshold_cp=args.adjudicate_win,
        draw_threshold_cp=args.adjudicate_draw,
        syzygy_path=syzygy_path,
    )

    run_config = RunConfig(
        base=args.base,
        test=args.test,
        time_control=tc,
        elo0=args.elo0,
        elo1=args.elo1,
        alpha=args.alpha,
        beta=args.beta,
        book_path=Path(args.book),
        concurrency=args.concurrency,
        adjudication=adjudication,
        keep_worktrees=args.keep_worktrees,
        output_dir=Path(args.output_dir) if args.output_dir else None,
        test_id=args.test_id,
        time_margin_ms=args.time_margin_ms,
        move_timeout_ms=args.move_timeout_ms,
        handshake_timeout_ms=args.handshake_timeout_ms,
        max_games=args.max_games,
        early_stop=not args.no_early_stop,
        seed=args.seed,
    )

    # Start workers from a forkserver with the workers' module preloaded,
    # unless the caller already chose a start method. A forkserver child starts
    # with default signal handling, unlike a fork of this multi-threaded
    # process. With the preload it also starts about as fast as a fork, which
    # matters when games are short. In 10 ms-per-move runs spawn, macOS's
    # default, played about 30% fewer games a minute.
    # typeshed types this as str, but allow_none=True returns None when no
    # start method has been chosen yet.
    chosen = cast("str | None", multiprocessing.get_start_method(allow_none=True))
    if chosen is None and "forkserver" in multiprocessing.get_all_start_methods():
        multiprocessing.set_start_method("forkserver")
        multiprocessing.set_forkserver_preload([worker_entry.__module__])
        _start_forkserver_ignoring_sighup()

    try:
        asyncio.run(run_sprt(run_config))
    except RunAbortedError:
        # The run has already printed why it stopped, as its last line.
        sys.exit(1)
    except KeyboardInterrupt:
        # run_sprt raises it once SIGINT has cancelled it and it has cleaned up.
        sys.exit(130)
    except asyncio.CancelledError:
        # SIGTERM handler cancels the task; asyncio.run() propagates CancelledError.
        sys.exit(1)
