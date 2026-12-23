"""Tests for lab_engine.search: iterative-deepening alpha-beta.

The searches here run in the searcher's own thread, as in the engine. That
needs no subprocess, so these are unit tests.
"""

from __future__ import annotations

import threading
import time

import numpy as np
import pytest
from lab_engine.board import KING, SIDE
from lab_engine.evaluate import evaluate
from lab_engine.movegen import (
    MAX_MOVES,
    NO_MOVE,
    UNDO_SIZE,
    generate_moves,
    make_move,
    move_to,
)
from lab_engine.position import START_FEN, Position, move_to_uci
from lab_engine.search import (
    ABORTED,
    CONTROL_SIZE,
    FIRST_LATE_MOVE,
    INFINITY,
    INTERRUPTIBLE,
    LATE_MOVE_MIN_DEPTH,
    MATE,
    MAX_DEPTH,
    MAX_PLY,
    NO_NODE_LIMIT,
    NODE_LIMIT,
    NODES,
    NULL_MOVE_MIN_DEPTH,
    Iteration,
    Searcher,
    SearchLimits,
    alpha_beta,
    history_row,
    late_move_reduction,
    may_pass,
    new_history,
    order_moves,
    order_quiet_moves,
    quiescence,
)
from lab_engine.table import DEPTH, KEY, new_table, stored_move
from lab_engine.zobrist import position_key
from numpy.typing import NDArray

from tests.fen_tools import mirror_fen
from tests.perft_table import PERFT_POSITIONS

KIWIPETE = PERFT_POSITIONS[1].fen

# Positions checked with python-chess before use.
MATE_IN_ONE = "6k1/5ppp/8/8/8/8/8/R5K1 w - - 0 1"  # Ra8#
MATE_IN_TWO = "k7/8/2K5/8/8/8/8/7R w - - 0 1"  # Kc7 or Kb6, then Rh8#
MATED_IN_ONE = "k7/2K5/8/8/8/8/8/7R b - - 0 1"  # Ka7 is forced, then Ra1#
HANGING_QUEEN = "4k3/8/8/3q4/4P3/8/8/4K3 w - - 0 1"
CHECKMATED = "rnb1kbnr/pppp1ppp/8/4p3/6Pq/5P2/PPPPP2P/RNBQKBNR w KQkq - 1 3"
STALEMATED = "7k/5Q2/6K1/8/8/8/8/8 b - - 0 1"
# Qf8 mates; Qc4 and Qf7, among others, stalemate.
MATE_OR_STALEMATE = "7k/8/6K1/8/8/8/8/5Q2 w - - 0 1"
# White can take a queen with a pawn or a knight, a rook or a pawn with the
# knight, or promote; everything else is quiet.
CAPTURES = "4k3/2P5/8/1r1q4/p3P3/2N5/8/4K3 w - - 0 1"

# Positions for the quiescence search.
PROTECTED_PAWN = "4k3/2p5/3p4/8/3Q4/8/8/4K3 w - - 0 1"  # Qxd6 loses the queen to cxd6
PINNED_KNIGHT = "4r1k1/8/8/8/3q4/8/4N3/4K3 w - - 0 1"  # Nxd4 would be illegal
ROOKS_AND_KNIGHT = "3rk3/8/8/3n4/8/8/3R4/3RK3 w - - 0 1"  # Rxd5 Rxd5 Rxd5 wins the knight
PROMOTION = "8/P3k3/8/8/8/8/8/4K3 w - - 0 1"
# The knight can take the pawn or the queen, and the pawn can take the queen.
QUEEN_AND_PAWN_HANG = "4k3/8/8/3q4/p3P3/2N5/8/4K3 w - - 0 1"

# For the transposition table: four plies deep, this scores 10 too low if a stored
# score that says "at most" is taken for the exact one.
BOUNDS_MATTER = "1r4k1/4P3/6p1/2pNb3/1pP5/5Rp1/3P4/3K1B2 b - - 1 53"

# Positions for null-move pruning.
QUEEN_UP = "4k3/8/8/8/8/8/3Q4/4K3 w - - 0 1"  # and Black has nothing to take
SKEWERED_QUEEN = "4r1k1/8/8/8/8/4K3/8/4Q3 w - - 0 1"  # the king must move, then the queen falls
TREBUCHET = "8/8/8/2Kp4/3Pk3/8/8/8 w - - 0 1"  # whoever is to move loses its pawn

FULL_TREE_TO_DEPTH_4 = 1 + 20 + 400 + 8_902 + 197_281
"""Nodes in the whole tree four plies deep from the start: minimax visits them all."""

WAIT_SECONDS = 10.0
"""The longest any test waits for a search; a search still running is a failure."""


def _search(fen: str, limits: SearchLimits) -> tuple[int, list[Iteration]]:
    """Search ``fen`` to completion; return the best move and every iteration."""
    iterations: list[Iteration] = []
    best = Searcher().search(Position.from_fen(fen), limits, iterations.append)
    return best, iterations


def _move(fen: str, text: str) -> int:
    """The legal move ``text`` (UCI notation) in ``fen``."""
    return next(m for m in Position.from_fen(fen).legal_moves() if move_to_uci(m) == text)


def _assert_legal(fen: str, line: tuple[int, ...]) -> None:
    """Assert that ``line`` is a sequence of legal moves from ``fen``."""
    position = Position.from_fen(fen)
    for move in line:
        assert move in position.legal_moves(), move_to_uci(move)
        position.push(move)


class _Recorder:
    """Collects a background search's reports and its result."""

    def __init__(self) -> None:
        self.iterations: list[Iteration] = []
        self.best: list[int] = []
        self.finished = threading.Event()

    def report(self, iteration: Iteration) -> None:
        assert not self.finished.is_set(), "reported after the search finished"
        self.iterations.append(iteration)

    def done(self, move: int) -> None:
        self.best.append(move)
        self.finished.set()


class TestBestMove:
    """The search finds the best move at its depth."""

    def test_mates_in_one(self) -> None:
        best, iterations = _search(MATE_IN_ONE, SearchLimits(depth=2))
        assert move_to_uci(best) == "a1a8"
        assert iterations[-1].score == MATE - 1

    def test_mates_in_two(self) -> None:
        best, iterations = _search(MATE_IN_TWO, SearchLimits(depth=4))
        assert move_to_uci(best) in {"c6c7", "c6b6"}
        assert iterations[-1].score == MATE - 3

    def test_sees_that_it_is_mated(self) -> None:
        best, iterations = _search(MATED_IN_ONE, SearchLimits(depth=3))
        assert move_to_uci(best) == "a8a7"
        assert iterations[-1].score == -(MATE - 2)

    def test_mates_rather_than_stalemates(self) -> None:
        best, iterations = _search(MATE_OR_STALEMATE, SearchLimits(depth=2))
        assert move_to_uci(best) == "f1f8"
        assert iterations[-1].score == MATE - 1

    def test_takes_a_hanging_queen(self) -> None:
        best, _ = _search(HANGING_QUEEN, SearchLimits(depth=2))
        assert move_to_uci(best) == "e4d5"

    def test_scores_from_the_side_to_moves_point_of_view(self) -> None:
        _, iterations = _search("3qk3/8/8/8/8/8/8/4K3 b - - 0 1", SearchLimits(depth=2))
        assert iterations[-1].score > 500
        _, iterations = _search("3qk3/8/8/8/8/8/8/4K3 w - - 0 1", SearchLimits(depth=2))
        assert iterations[-1].score < -500

    @pytest.mark.parametrize("fen", [START_FEN, KIWIPETE, PERFT_POSITIONS[5].fen])
    def test_a_mirrored_position_gets_the_same_score(self, fen: str) -> None:
        _, iterations = _search(fen, SearchLimits(depth=3))
        _, mirrored = _search(mirror_fen(fen), SearchLimits(depth=3))
        assert [i.score for i in mirrored] == [i.score for i in iterations]

    @pytest.mark.parametrize("fen", [CHECKMATED, STALEMATED])
    def test_finds_no_move_when_there_is_none(self, fen: str) -> None:
        best, iterations = _search(fen, SearchLimits(depth=3))
        assert best == NO_MOVE
        assert iterations == []

    def test_leaves_the_position_unchanged(self) -> None:
        position = Position.from_fen(KIWIPETE)
        Searcher().search(position, SearchLimits(depth=3))
        assert position.fen() == Position.from_fen(KIWIPETE).fen()


class TestIterations:
    """Each completed depth is reported, deepest last."""

    def test_reports_each_depth_in_turn(self) -> None:
        _, iterations = _search(START_FEN, SearchLimits(depth=4))
        assert [i.depth for i in iterations] == [1, 2, 3, 4]

    def test_each_line_is_legal_and_starts_with_the_best_move(self) -> None:
        best, iterations = _search(KIWIPETE, SearchLimits(depth=4))
        for iteration in iterations:
            assert len(iteration.pv) == iteration.depth
            _assert_legal(KIWIPETE, iteration.pv)
        assert iterations[-1].pv[0] == best

    def test_nodes_and_time_accumulate(self) -> None:
        _, iterations = _search(KIWIPETE, SearchLimits(depth=4))
        nodes = [i.nodes for i in iterations]
        times = [i.time_ms for i in iterations]
        assert nodes == sorted(nodes)
        assert len(set(nodes)) == len(nodes)
        assert times == sorted(times)
        assert times[0] >= 0

    def test_alpha_beta_prunes(self) -> None:
        _, iterations = _search(START_FEN, SearchLimits(depth=4))
        assert iterations[-1].nodes < FULL_TREE_TO_DEPTH_4 // 10

    @pytest.mark.parametrize(
        ("fen", "found_at"),
        [
            # Giving mate in one shows at depth 2, when the mated side's move
            # generation finds no move; being mated after one reply, at depth 3.
            (MATE_IN_ONE, 2),
            (MATED_IN_ONE, 3),
        ],
    )
    def test_a_forced_mate_for_either_side_ends_the_search(self, fen: str, found_at: int) -> None:
        # The node limit only stops a search that ignores the mate.
        _, iterations = _search(fen, SearchLimits(depth=40, nodes=3_000_000))
        assert iterations[-1].depth == found_at
        assert abs(iterations[-1].score) >= MATE - found_at


class TestLimits:
    """Node, depth and time limits each end the search."""

    def test_a_node_limit_ends_an_otherwise_endless_search(self) -> None:
        searcher = Searcher()
        for _ in range(2):  # the count starts again for each search
            iterations: list[Iteration] = []
            best = searcher.search(Position.start(), SearchLimits(nodes=5_000), iterations.append)
            assert best in Position.start().legal_moves()
            assert all(i.nodes <= 5_000 for i in iterations)
            assert len(iterations) >= 2

    def test_depth_one_always_completes(self) -> None:
        best, iterations = _search(KIWIPETE, SearchLimits(nodes=1))
        assert [i.depth for i in iterations] == [1]
        assert best in Position.from_fen(KIWIPETE).legal_moves()

    def test_a_depth_cut_short_is_not_reported(self) -> None:
        # Black is a queen up, so every completed depth scores well above 0,
        # the score an abandoned depth returns.
        _, iterations = _search("3qk3/8/8/8/8/8/8/4K3 b - - 0 1", SearchLimits(nodes=20_000))
        assert [i.depth for i in iterations] == list(range(1, len(iterations) + 1))
        assert all(i.score > 500 for i in iterations)

    @pytest.mark.parametrize("soft_ms", [5, 10, 20, 40, 80])
    def test_no_depth_starts_after_the_soft_limit(self, soft_ms: int) -> None:
        # Together the limits cover 5 to 160 ms, so some depth ends inside
        # [soft_ms, 2 * soft_ms) for one of them, wherever the depths end.
        _, iterations = _search(KIWIPETE, SearchLimits(soft_ms=soft_ms, nodes=20_000_000))
        assert all(i.time_ms < soft_ms for i in iterations[:-1])
        assert iterations[-1].time_ms >= soft_ms

    def test_the_soft_limit_stops_between_depths(self) -> None:
        # The node limit only stops a search that ignores the soft limit.
        _, iterations = _search(KIWIPETE, SearchLimits(soft_ms=0, nodes=3_000_000))
        assert [i.depth for i in iterations] == [1]

    def test_the_hard_limit_cuts_a_depth_short(self) -> None:
        start = time.perf_counter()
        best, iterations = _search(KIWIPETE, SearchLimits(hard_ms=100, nodes=50_000_000))
        elapsed = time.perf_counter() - start
        assert 0.1 <= elapsed < 1.0
        assert iterations
        assert best == iterations[-1].pv[0]

    def test_a_search_that_ends_early_does_not_wait_for_its_hard_limit(self) -> None:
        start = time.perf_counter()
        _search(KIWIPETE, SearchLimits(depth=1, hard_ms=5_000))
        assert time.perf_counter() - start < 1.0

    def test_nodes_count_every_position_searched_since_go(self) -> None:
        # Black's only move is Ka7. Depth 1 searches the root and that one
        # move. Depth 2 searches them again and, with no bound to cut on,
        # every reply; the count goes on from depth 1's.
        after_ka7 = Position.from_fen(MATED_IN_ONE)
        after_ka7.push_uci("a8a7")
        replies = len(after_ka7.legal_moves())
        _, iterations = _search(MATED_IN_ONE, SearchLimits(depth=2))
        assert [i.nodes for i in iterations] == [2, 2 + 2 + replies]

    def test_the_node_limit_counts_every_depth(self) -> None:
        _, to_depth_3 = _search(START_FEN, SearchLimits(depth=3))
        budget = to_depth_3[-1].nodes + 1
        _, iterations = _search(START_FEN, SearchLimits(nodes=budget))
        assert [i.depth for i in iterations] == [1, 2, 3]
        assert [i.nodes for i in iterations] == [i.nodes for i in to_depth_3]

    @pytest.mark.parametrize(
        "limits",
        [
            {"depth": 0},
            {"depth": MAX_DEPTH + 1},
            {"nodes": 0},
            {"soft_ms": -1},
            {"hard_ms": -1},
        ],
    )
    def test_limits_out_of_range_are_refused(self, limits: dict[str, int]) -> None:
        # The search's arrays hold MAX_DEPTH plies, so a deeper search would
        # write past them.
        with pytest.raises(ValueError, match="must be"):
            SearchLimits(
                depth=limits.get("depth"),
                nodes=limits.get("nodes"),
                soft_ms=limits.get("soft_ms"),
                hard_ms=limits.get("hard_ms"),
            )

    @pytest.mark.parametrize(
        "other", [{"depth": 3}, {"nodes": 10}, {"soft_ms": 0}, {"hard_ms": 100}]
    )
    def test_infinite_takes_no_other_limit(self, other: dict[str, int]) -> None:
        with pytest.raises(ValueError, match="must be"):
            SearchLimits(infinite=True, **other)

    def test_the_deepest_depth_and_zero_times_are_accepted(self) -> None:
        limits = SearchLimits(depth=MAX_DEPTH, nodes=1, soft_ms=0, hard_ms=0)
        assert limits.depth == MAX_DEPTH


class TestStopping:
    """``stop`` ends a running search, from any thread."""

    def test_stop_ends_an_unlimited_search(self) -> None:
        searcher = Searcher()
        recorder = _Recorder()
        searcher.start(Position.start(), SearchLimits(), recorder.report, recorder.done)
        time.sleep(0.2)
        assert searcher.is_searching
        searcher.stop()
        assert searcher.wait(WAIT_SECONDS)
        assert recorder.best[0] in Position.start().legal_moves()
        assert recorder.iterations
        assert recorder.best == [recorder.iterations[-1].pv[0]]

    def test_a_stop_right_after_start_is_not_lost(self) -> None:
        searcher = Searcher()
        recorder = _Recorder()
        searcher.start(Position.start(), SearchLimits(), recorder.report, recorder.done)
        searcher.stop()
        assert searcher.wait(WAIT_SECONDS)
        assert recorder.best[0] in Position.start().legal_moves()

    def test_a_stop_before_the_search_thread_runs_is_not_lost(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Hold the search thread back until stop() has been called, which is
        # what a GUI sending go and stop together can do.
        gate = threading.Event()
        real_thread = threading.Thread

        class GatedThread(real_thread):
            def run(self) -> None:
                gate.wait(WAIT_SECONDS)
                super().run()

        monkeypatch.setattr(threading, "Thread", GatedThread)
        searcher = Searcher()
        recorder = _Recorder()
        searcher.start(Position.start(), SearchLimits(), recorder.report, recorder.done)
        searcher.stop()
        gate.set()
        assert searcher.wait(WAIT_SECONDS)
        assert recorder.best[0] in Position.start().legal_moves()

    def test_a_late_stop_does_not_cut_the_next_search_short(self) -> None:
        searcher = Searcher()
        searcher.search(Position.start(), SearchLimits(depth=1))
        searcher.stop()
        iterations: list[Iteration] = []
        searcher.search(Position.start(), SearchLimits(depth=3), iterations.append)
        assert [i.depth for i in iterations] == [1, 2, 3]

    @pytest.mark.parametrize("fen", [MATE_IN_ONE, CHECKMATED])
    def test_infinite_holds_its_move_until_stop(self, fen: str) -> None:
        # UCI's go infinite: don't stop before stop, even with a mate found or
        # no move to play.
        searcher = Searcher()
        recorder = _Recorder()
        limits = SearchLimits(infinite=True)
        searcher.start(Position.from_fen(fen), limits, recorder.report, recorder.done)
        assert not searcher.wait(0.5)
        assert recorder.best == []
        searcher.stop()
        assert searcher.wait(WAIT_SECONDS)
        expected = NO_MOVE if fen == CHECKMATED else _move(fen, "a1a8")
        assert recorder.best == [expected]

    def test_infinite_holds_again_on_a_searcher_that_was_stopped(self) -> None:
        searcher = Searcher()
        for _ in range(2):
            recorder = _Recorder()
            searcher.start(
                Position.from_fen(MATE_IN_ONE),
                SearchLimits(infinite=True),
                recorder.report,
                recorder.done,
            )
            assert not searcher.wait(0.5)
            searcher.stop()
            assert searcher.wait(WAIT_SECONDS)
            assert recorder.best == [_move(MATE_IN_ONE, "a1a8")]

    def test_no_limits_without_infinite_ends_at_a_mate(self) -> None:
        # Only go infinite holds its move. A go whose limits the engine didn't
        # understand still answers once a forced mate is found.
        searcher = Searcher()
        recorder = _Recorder()
        searcher.start(
            Position.from_fen(MATE_IN_ONE), SearchLimits(), recorder.report, recorder.done
        )
        assert searcher.wait(2.0)
        assert recorder.best == [_move(MATE_IN_ONE, "a1a8")]

    def test_a_time_limit_alone_does_not_wait_for_stop(self) -> None:
        searcher = Searcher()
        recorder = _Recorder()
        searcher.start(
            Position.from_fen(MATE_IN_ONE),
            SearchLimits(hard_ms=5_000),
            recorder.report,
            recorder.done,
        )
        assert searcher.wait(2.0)
        assert recorder.best == [_move(MATE_IN_ONE, "a1a8")]

    def test_a_search_cut_short_does_not_shorten_the_next(self) -> None:
        searcher = Searcher()
        recorder = _Recorder()
        searcher.start(Position.from_fen(KIWIPETE), SearchLimits(), recorder.report, recorder.done)
        time.sleep(0.2)
        searcher.stop()
        assert searcher.wait(WAIT_SECONDS)
        iterations: list[Iteration] = []
        searcher.search(Position.start(), SearchLimits(depth=3), iterations.append)
        assert [i.depth for i in iterations] == [1, 2, 3]

    def test_only_one_search_runs_at_a_time(self) -> None:
        searcher = Searcher()
        recorder = _Recorder()
        searcher.start(Position.start(), SearchLimits(), recorder.report, recorder.done)
        with pytest.raises(RuntimeError, match="already"):
            searcher.start(Position.start(), SearchLimits(), recorder.report, recorder.done)
        searcher.stop()
        assert searcher.wait(WAIT_SECONDS)
        assert not searcher.is_searching

    def test_done_comes_once_after_every_report(self) -> None:
        searcher = Searcher()
        recorder = _Recorder()
        searcher.start(Position.start(), SearchLimits(depth=3), recorder.report, recorder.done)
        assert searcher.wait(WAIT_SECONDS)
        assert recorder.finished.is_set()
        assert len(recorder.best) == 1
        assert [i.depth for i in recorder.iterations] == [1, 2, 3]

    def test_wait_without_a_search_returns_at_once(self) -> None:
        assert Searcher().wait(0.0)

    # The faked exit ends the search thread with SystemExit, which pytest reports.
    @pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
    @pytest.mark.parametrize("error", [ValueError, IndexError, ZeroDivisionError])
    def test_a_failed_search_ends_the_process(
        self, monkeypatch: pytest.MonkeyPatch, error: type[Exception]
    ) -> None:
        exits: list[int] = []

        def fail(*_: object) -> int:
            raise error("boom")

        def fake_exit(code: int) -> None:
            exits.append(code)
            raise SystemExit(code)

        monkeypatch.setattr(Searcher, "_search", fail)
        monkeypatch.setattr("os._exit", fake_exit)
        searcher = Searcher()
        recorder = _Recorder()
        searcher.start(Position.start(), SearchLimits(), recorder.report, recorder.done)
        assert searcher.wait(WAIT_SECONDS)
        assert exits == [1]
        assert recorder.best == []


class TestQuiescence:
    """At the end of a line, captures are played out before the position is scored."""

    def _run(
        self,
        position: Position,
        ply: int = 0,
        beta: int = INFINITY,
        node_limit: int = NO_NODE_LIMIT,
    ) -> tuple[int, NDArray[np.int64]]:
        """Return ``quiescence``'s score for ``position``, and its control array."""
        # A spare row, so that a search past the last ply would fail a test
        # rather than write outside the arrays.
        rows = MAX_PLY + 2
        control = np.zeros(CONTROL_SIZE, dtype=np.int64)
        control[INTERRUPTIBLE] = 1
        control[NODE_LIMIT] = node_limit
        score = quiescence(
            position.board,
            position.state,
            ply,
            -INFINITY,
            beta,
            np.zeros((rows, MAX_MOVES), dtype=np.int64),
            np.zeros((rows, MAX_MOVES), dtype=np.int64),
            np.zeros((rows, UNDO_SIZE), dtype=np.int64),
            control,
        )
        return score, control

    def _evaluation(self, position: Position) -> int:
        """Score ``position`` as it stands, for its side to move."""
        return evaluate(position.board, int(position.state[SIDE]))

    def test_at_depth_one_a_queen_leaves_a_protected_pawn_alone(self) -> None:
        best, iterations = _search(PROTECTED_PAWN, SearchLimits(depth=1))
        assert move_to_uci(best) != "d4d6"
        assert iterations[-1].score > 500  # still a queen for two pawns

    @pytest.mark.parametrize(
        "fen",
        [
            pytest.param(START_FEN, id="nothing to capture"),
            pytest.param(PROTECTED_PAWN, id="only a losing capture"),
            pytest.param(PINNED_KNIGHT, id="only an illegal capture"),
        ],
    )
    def test_without_a_good_capture_the_evaluation_stands(self, fen: str) -> None:
        position = Position.from_fen(fen)
        score, _ = self._run(position)
        assert score == self._evaluation(position)

    @pytest.mark.parametrize(
        ("fen", "gain"),
        [
            pytest.param(HANGING_QUEEN, 900, id="a free queen"),
            pytest.param(ROOKS_AND_KNIGHT, 300, id="a knight, after an exchange of rooks"),
            pytest.param(PROMOTION, 800, id="a pawn becomes a queen"),
        ],
    )
    def test_what_captures_and_promotions_win_counts(self, fen: str, gain: int) -> None:
        position = Position.from_fen(fen)
        score, _ = self._run(position)
        assert abs(score - self._evaluation(position) - gain) <= 100

    def test_a_position_already_good_enough_is_not_searched(self) -> None:
        position = Position.from_fen(HANGING_QUEEN)
        evaluation = self._evaluation(position)
        score, control = self._run(position, beta=evaluation)
        assert score == evaluation
        assert control[NODES] == 1

    def test_the_most_valuable_capture_is_tried_first(self) -> None:
        position = Position.from_fen(QUEEN_AND_PAWN_HANG)
        _, control = self._run(position, beta=self._evaluation(position) + 500)
        assert control[NODES] == 2  # this position, and the one after exd5

    def test_the_last_ply_the_arrays_hold_is_scored_as_it_stands(self) -> None:
        position = Position.from_fen(HANGING_QUEEN)
        score, control = self._run(position, ply=MAX_PLY)
        assert score == self._evaluation(position)
        assert control[NODES] == 1
        _, control = self._run(position, ply=MAX_PLY - 1)
        assert control[NODES] == 2

    def test_a_node_limit_ends_it_and_restores_the_position(self) -> None:
        position = Position.from_fen(KIWIPETE)
        _, control = self._run(position, node_limit=10)
        assert control[ABORTED] == 1
        assert control[NODES] == 10
        assert position.fen() == Position.from_fen(KIWIPETE).fen()


class _PlainSearch:
    """``alpha_beta`` written again in Python, as simply as it goes, with no table."""

    def __init__(self) -> None:
        rows = MAX_PLY + 1
        self._moves = np.zeros((rows, MAX_MOVES), dtype=np.int64)
        self._keys = np.zeros((rows, MAX_MOVES), dtype=np.int64)
        self._undo = np.zeros((rows, UNDO_SIZE), dtype=np.int64)
        self._control = np.zeros(CONTROL_SIZE, dtype=np.int64)

    def score(self, position: Position, depth: int) -> int:
        """Score ``position``, searched ``depth`` plies deep."""
        return self._score(position, depth, 0, -INFINITY, INFINITY)

    def _score(self, position: Position, depth: int, ply: int, alpha: int, beta: int) -> int:
        if depth == 0:
            return quiescence(
                position.board,
                position.state,
                ply,
                alpha,
                beta,
                self._moves,
                self._keys,
                self._undo,
                self._control,
            )
        legal = position.legal_moves()
        if not legal:
            return -MATE + ply if position.in_check() else 0
        for move in legal:
            child = position.copy()
            child.push(move)
            alpha = max(alpha, -self._score(child, depth - 1, ply + 1, -beta, -alpha))
            if alpha >= beta:
                break
        return alpha


class TestRemembering:
    """The search remembers the positions it has searched, until it's told to forget."""

    @pytest.mark.parametrize(
        ("fen", "depth"),
        [
            *(pytest.param(p.fen, 3, id=p.name) for p in PERFT_POSITIONS),
            # Few pieces, so that different moves often reach the same position.
            pytest.param(PERFT_POSITIONS[2].fen, 4, id="position3, deeper"),
            pytest.param(MATE_IN_TWO, 4, id="mate in two"),
            pytest.param(MATED_IN_ONE, 4, id="mated in one"),
            pytest.param(BOUNDS_MATTER, 4, id="bounds matter"),
        ],
    )
    def test_scores_are_those_of_a_search_that_remembers_nothing(
        self, fen: str, depth: int
    ) -> None:
        # Up to depth 4. Deeper than that, a position can turn up again nearer
        # the end of a line, where its earlier result sees further.
        _, iterations = _search(fen, SearchLimits(depth=depth))
        plain = _PlainSearch()
        position = Position.from_fen(fen)
        assert [i.score for i in iterations] == [plain.score(position, i.depth) for i in iterations]

    def test_searching_a_position_again_takes_far_fewer_nodes(self) -> None:
        searcher = Searcher()
        first, again = (self._last(searcher, KIWIPETE, 6) for _ in range(2))
        assert again.nodes < first.nodes / 10
        assert (again.score, again.pv) == (first.score, first.pv)

    def test_the_next_move_starts_from_what_the_last_one_found(self) -> None:
        # A search eight plies deep has looked six plies past its second move,
        # a ply more than a search five plies deep there needs: there, the
        # first search reduced late moves, and the second, at its root, doesn't.
        searcher = Searcher()
        line = self._last(searcher, KIWIPETE, 8).pv
        position = Position.from_fen(KIWIPETE)
        for move in line[:2]:
            position.push(move)
        kept = self._last(searcher, position.fen(), 5)
        fresh = self._last(Searcher(), position.fen(), 5)
        assert kept.nodes < fresh.nodes / 5

    def test_forgetting_makes_the_next_search_start_from_nothing(self) -> None:
        searcher = Searcher()
        first = self._last(searcher, KIWIPETE, 4)
        searcher.forget()
        assert self._last(searcher, KIWIPETE, 4).nodes == first.nodes

    def test_a_remembered_mate_is_counted_from_where_the_game_has_got_to(self) -> None:
        searcher = Searcher()
        assert self._last(searcher, MATE_IN_TWO, 4).score == MATE - 3
        position = Position.from_fen(MATE_IN_TWO)
        position.push_uci("c6c7")
        assert self._last(searcher, position.fen(), 4).score == -(MATE - 2)
        position.push_uci("a8a7")
        assert self._last(searcher, position.fen(), 4).score == MATE - 1

    def test_a_position_whose_search_is_cut_short_is_not_remembered(self) -> None:
        # Nothing true is known about it, nor about the others on the way to
        # where the search was cut short.
        rows = MAX_PLY + 1
        position = Position.from_fen(KIWIPETE)
        table = new_table()
        control = np.zeros(CONTROL_SIZE, dtype=np.int64)
        control[INTERRUPTIBLE] = 1
        control[NODE_LIMIT] = 1_000
        alpha_beta(
            position.board,
            position.state,
            4,
            0,
            -INFINITY,
            INFINITY,
            np.zeros((rows, MAX_MOVES), dtype=np.int64),
            np.zeros((rows, MAX_MOVES), dtype=np.int64),
            np.zeros((rows, UNDO_SIZE), dtype=np.int64),
            np.zeros((rows, rows + 1), dtype=np.int64),
            table,
            new_history(),
            control,
        )
        assert control[ABORTED] == 1
        assert stored_move(table, position_key(position.board, position.state)) == NO_MOVE
        assert table.any(), "the positions whose search was finished should be there"

    def _last(self, searcher: Searcher, fen: str, depth: int) -> Iteration:
        """Search ``fen`` to ``depth`` with ``searcher``; return the last iteration.

        Its ``nodes`` count the shallower depths too.
        """
        iterations: list[Iteration] = []
        searcher.search(Position.from_fen(fen), SearchLimits(depth=depth), iterations.append)
        return iterations[-1]


class TestNullMove:
    """A side that's ahead passes first: if it's still ahead after the reply, that's enough."""

    def _run(self, fen: str, depth: int, beta: int) -> tuple[int, int]:
        """Ask ``alpha_beta`` whether ``fen`` scores ``beta`` or more: its score and nodes."""
        rows = MAX_PLY + 1
        position = Position.from_fen(fen)
        control = np.zeros(CONTROL_SIZE, dtype=np.int64)
        control[INTERRUPTIBLE] = 1
        control[NODE_LIMIT] = NO_NODE_LIMIT
        score = alpha_beta(
            position.board,
            position.state,
            depth,
            0,
            beta - 1,
            beta,
            np.zeros((rows, MAX_MOVES), dtype=np.int64),
            np.zeros((rows, MAX_MOVES), dtype=np.int64),
            np.zeros((rows, UNDO_SIZE), dtype=np.int64),
            np.zeros((rows, rows + 1), dtype=np.int64),
            new_table(),
            new_history(),
            control,
        )
        return int(score), int(control[NODES])

    def _evaluation(self, fen: str) -> int:
        """Score ``fen`` as it stands, for its side to move."""
        position = Position.from_fen(fen)
        return evaluate(position.board, int(position.state[SIDE]))

    def test_a_side_still_ahead_after_passing_searches_no_further(self) -> None:
        beta = self._evaluation(QUEEN_UP) - 100
        score, nodes = self._run(QUEEN_UP, NULL_MOVE_MIN_DEPTH, beta)
        assert score == beta
        assert nodes == 2  # this position, and the one after the pass, where Black can take nothing

    def test_a_side_does_not_pass_near_the_end_of_a_line(self) -> None:
        beta = self._evaluation(QUEEN_UP) - 100
        _, nodes = self._run(QUEEN_UP, NULL_MOVE_MIN_DEPTH - 1, beta)
        assert nodes > 2  # it searched White's moves instead

    def test_a_side_in_check_does_not_pass(self) -> None:
        # Every move loses the queen for the rook. Passing would leave the king
        # to be taken, which the search after the pass doesn't count as a loss.
        beta = self._evaluation(SKEWERED_QUEEN) - 100
        score, _ = self._run(SKEWERED_QUEEN, NULL_MOVE_MIN_DEPTH, beta)
        assert score < beta

    @pytest.mark.parametrize(
        "fen",
        [
            pytest.param(TREBUCHET, id="white to move"),
            pytest.param(mirror_fen(TREBUCHET), id="black to move"),
            # The opponent's pieces don't count: the knight can't help White.
            pytest.param("8/8/8/2Kp4/3Pk3/8/8/n7 w - - 0 1", id="against a knight"),
        ],
    )
    def test_a_side_with_only_pawns_does_not_pass(self, fen: str) -> None:
        # Zugzwang: every move gives up the pawn, so passing would be the best move.
        beta = self._evaluation(fen)
        score, _ = self._run(fen, NULL_MOVE_MIN_DEPTH, beta)
        assert score < beta

    def test_a_side_below_beta_does_not_pass(self) -> None:
        position = Position.from_fen(QUEEN_UP)
        evaluation = self._evaluation(QUEEN_UP)
        assert may_pass(position.board, position.state, NULL_MOVE_MIN_DEPTH, evaluation)
        assert not may_pass(position.board, position.state, NULL_MOVE_MIN_DEPTH, evaluation + 1)


class TestLateMoveReductions:
    """Quiet moves late in the order are searched less deep, unless that could hide something."""

    def _reduction(
        self,
        fen: str,
        text: str,
        depth: int = LATE_MOVE_MIN_DEPTH,
        ply: int = 1,
        number: int = FIRST_LATE_MOVE,
    ) -> int:
        """``late_move_reduction`` for the move ``text`` in ``fen``, made as the search makes it."""
        position = Position.from_fen(fen)
        evading = position.in_check()
        move = _move(fen, text)
        undo = np.zeros(UNDO_SIZE, dtype=np.int64)
        make_move(position.board, position.state, move, undo)
        return late_move_reduction(
            position.board, position.state, undo, move, depth, ply, number, evading
        )

    def test_a_late_quiet_move_is_searched_a_ply_less_deep(self) -> None:
        assert self._reduction(CAPTURES, "e1f1") == 1

    def test_the_first_moves_tried_are_searched_to_full_depth(self) -> None:
        assert self._reduction(CAPTURES, "e1f1", number=FIRST_LATE_MOVE - 1) == 0

    def test_nothing_is_reduced_near_the_end_of_a_line(self) -> None:
        assert self._reduction(CAPTURES, "e1f1", depth=LATE_MOVE_MIN_DEPTH - 1) == 0

    def test_every_move_at_the_root_is_searched_to_full_depth(self) -> None:
        assert self._reduction(CAPTURES, "e1f1", ply=0) == 0

    @pytest.mark.parametrize(
        ("fen", "text"),
        [
            pytest.param(CAPTURES, "c3a4", id="a capture"),
            pytest.param("4k3/8/8/3pP3/8/8/8/4K3 w - d6 0 1", "e5d6", id="en passant"),
            pytest.param(CAPTURES, "c7c8n", id="a promotion"),
            pytest.param(MATE_IN_ONE, "a1a8", id="a check"),
            pytest.param(SKEWERED_QUEEN, "e3d3", id="a move out of check"),
        ],
    )
    def test_captures_promotions_and_checks_are_searched_to_full_depth(
        self, fen: str, text: str
    ) -> None:
        assert self._reduction(fen, text) == 0

    def test_the_search_goes_a_ply_less_deep_after_a_late_move_that_is_no_better(self) -> None:
        # Four plies from the start, with nothing known. The table says how
        # deep each position was searched. At the root, h3 comes late but is
        # searched in full. After Na3, Black's first moves tried are a6, a5
        # and b6, in the order they're generated; h6 comes much later, and
        # isn't better.
        table = self._search(START_FEN, 4)
        assert self._depth_searched(table, START_FEN, "h2h3") == 3
        assert self._depth_searched(table, START_FEN, "b1a3 a7a6") == 2
        assert self._depth_searched(table, START_FEN, "b1a3 h7h6") == 1

    def _search(self, fen: str, depth: int) -> NDArray[np.int64]:
        """Run ``alpha_beta`` on ``fen`` with an empty table; return the table."""
        rows = MAX_PLY + 1
        position = Position.from_fen(fen)
        table = new_table()
        control = np.zeros(CONTROL_SIZE, dtype=np.int64)
        control[INTERRUPTIBLE] = 1
        control[NODE_LIMIT] = NO_NODE_LIMIT
        alpha_beta(
            position.board,
            position.state,
            depth,
            0,
            -INFINITY,
            INFINITY,
            np.zeros((rows, MAX_MOVES), dtype=np.int64),
            np.zeros((rows, MAX_MOVES), dtype=np.int64),
            np.zeros((rows, UNDO_SIZE), dtype=np.int64),
            np.zeros((rows, rows + 1), dtype=np.int64),
            table,
            new_history(),
            control,
        )
        return table

    def _depth_searched(self, table: NDArray[np.int64], fen: str, moves: str) -> int:
        """How deep the table says the position after ``moves`` was searched."""
        position = Position.from_fen(fen)
        for move in moves.split():
            position.push_uci(move)
        key = position_key(position.board, position.state)
        (slot,) = np.flatnonzero(table[:, KEY] == key)
        return int(table[slot, DEPTH])


class TestOrderMoves:
    """The move known to be best is tried first, then captures and promotions, then the rest."""

    def _ordered(self, fen: str, pv_move: str | None = None) -> list[str]:
        position = Position.from_fen(fen)
        moves = np.zeros(MAX_MOVES, dtype=np.int64)
        keys = np.zeros(MAX_MOVES, dtype=np.int64)
        count = generate_moves(position.board, position.state, moves)
        by_name = {move_to_uci(int(m)): int(m) for m in moves[:count]}
        first = NO_MOVE if pv_move is None else by_name[pv_move]
        order_moves(position.board, moves, keys, count, first)
        return [move_to_uci(int(m)) for m in moves[:count]]

    def test_most_valuable_victim_then_least_valuable_attacker_then_promotions(self) -> None:
        ordered = self._ordered(CAPTURES)
        assert ordered[:8] == [
            "e4d5",  # pawn takes queen
            "c3d5",  # knight takes queen
            "c3b5",  # knight takes rook
            "c7c8q",  # a queen is worth more than the next capture
            "c3a4",  # knight takes pawn
            "c7c8r",
            "c7c8b",
            "c7c8n",
        ]

    def test_quiet_moves_keep_their_generated_order(self) -> None:
        position = Position.from_fen(CAPTURES)
        moves = np.zeros(MAX_MOVES, dtype=np.int64)
        count = generate_moves(position.board, position.state, moves)
        generated = [move_to_uci(int(m)) for m in moves[:count]]
        ordered = self._ordered(CAPTURES)
        quiet = [m for m in generated if m not in ordered[:8]]
        assert ordered[8:] == quiet

    def test_the_previous_depths_move_comes_first(self) -> None:
        ordered = self._ordered(CAPTURES, pv_move="e1f1")
        assert ordered[0] == "e1f1"
        assert ordered[1:4] == ["e4d5", "c3d5", "c3b5"]

    def test_en_passant_counts_as_taking_a_pawn(self) -> None:
        ordered = self._ordered("4k3/8/8/3pP3/8/8/8/4K3 w - d6 0 1")
        assert ordered[0] == "e5d6"


class TestHistory:
    """Quiet moves that caused cutoffs earlier in the search are tried before other quiet moves."""

    CAPTURES_AND_PROMOTIONS = ("e4d5", "c3d5", "c3b5", "c7c8q", "c3a4", "c7c8r", "c7c8b", "c7c8n")
    """``CAPTURES``' moves that aren't quiet, as ``order_moves`` puts them."""

    def _ordered(
        self, fen: str, history_of: dict[str, int], pv_move: str | None = None
    ) -> list[str]:
        """Order ``fen``'s moves as the search does, with the history given for some moves."""
        position = Position.from_fen(fen)
        moves = np.zeros(MAX_MOVES, dtype=np.int64)
        keys = np.zeros(MAX_MOVES, dtype=np.int64)
        count = generate_moves(position.board, position.state, moves)
        by_name = {move_to_uci(int(m)): int(m) for m in moves[:count]}
        history = new_history()
        for text, value in history_of.items():
            move = by_name[text]
            history[history_row(position.board, move), move_to(move)] = value
        first = NO_MOVE if pv_move is None else by_name[pv_move]
        order_moves(position.board, moves, keys, count, first)
        order_quiet_moves(position.board, moves, keys, count, history)
        return [move_to_uci(int(m)) for m in moves[:count]]

    def _generated(self, fen: str) -> list[str]:
        """``fen``'s moves in the order they're generated."""
        position = Position.from_fen(fen)
        moves = np.zeros(MAX_MOVES, dtype=np.int64)
        count = generate_moves(position.board, position.state, moves)
        return [move_to_uci(int(m)) for m in moves[:count]]

    def test_quiet_moves_that_caused_more_cutoffs_come_first(self) -> None:
        ordered = self._ordered(CAPTURES, {"c3e2": 50, "e1f1": 100})
        assert tuple(ordered[:8]) == self.CAPTURES_AND_PROMOTIONS
        assert ordered[8:10] == ["e1f1", "c3e2"]
        rest = [m for m in self._generated(CAPTURES) if m not in ordered[:10]]
        assert ordered[10:] == rest

    def test_the_known_best_move_still_comes_first(self) -> None:
        ordered = self._ordered(CAPTURES, {"e1f1": 100}, pv_move="e1d1")
        assert ordered[0] == "e1d1"
        assert tuple(ordered[1:9]) == self.CAPTURES_AND_PROMOTIONS
        assert ordered[9] == "e1f1"

    def test_each_piece_has_its_own_history_of_a_square(self) -> None:
        # The knight's history of going to e2 says nothing about the king's.
        ordered = self._ordered(CAPTURES, {"c3e2": 50})
        assert ordered[8] == "c3e2"
        rest = [m for m in self._generated(CAPTURES) if m not in ordered[:9]]
        assert ordered[9:] == rest

    def test_a_quiet_move_that_causes_a_cutoff_gains_the_square_of_the_depth(self) -> None:
        # Two plies deep, Ra8 mates, which reaches beta; the rook moves tried
        # before it don't. Black's replies one ply down gain history too.
        history = new_history()
        score, _ = self._search(MATE_IN_ONE, 2, 500, history)
        assert score >= 500
        position = Position.from_fen(MATE_IN_ONE)
        mate = _move(MATE_IN_ONE, "a1a8")
        assert history[history_row(position.board, mate), move_to(mate)] == 2 * 2
        white_rows = history[KING + 1 :]
        assert np.count_nonzero(white_rows) == 1

    def test_a_capture_that_causes_a_cutoff_gains_nothing(self) -> None:
        history = new_history()
        score, _ = self._search(HANGING_QUEEN, 1, 0, history)
        assert score >= 0  # exd5, tried first
        assert not history.any()

    def test_the_search_tries_first_the_quiet_moves_with_the_most_history(self) -> None:
        # Ra8 mates, but it's the twelfth quiet move generated: every rook move
        # along the first rank and up the a-file comes before it.
        _, nodes_in_generated_order = self._search(MATE_IN_ONE, 2, 500, new_history())
        history = new_history()
        position = Position.from_fen(MATE_IN_ONE)
        mate = _move(MATE_IN_ONE, "a1a8")
        history[history_row(position.board, mate), move_to(mate)] = 1
        _, nodes_mate_first = self._search(MATE_IN_ONE, 2, 500, history)
        assert nodes_mate_first == 2  # the root, and the mated position after Ra8
        assert nodes_in_generated_order > nodes_mate_first

    def _search(
        self, fen: str, depth: int, beta: int, history: NDArray[np.int64]
    ) -> tuple[int, int]:
        """Ask ``alpha_beta`` whether ``fen`` scores ``beta`` or more: its score and nodes."""
        rows = MAX_PLY + 1
        position = Position.from_fen(fen)
        control = np.zeros(CONTROL_SIZE, dtype=np.int64)
        control[INTERRUPTIBLE] = 1
        control[NODE_LIMIT] = NO_NODE_LIMIT
        score = alpha_beta(
            position.board,
            position.state,
            depth,
            0,
            beta - 1,
            beta,
            np.zeros((rows, MAX_MOVES), dtype=np.int64),
            np.zeros((rows, MAX_MOVES), dtype=np.int64),
            np.zeros((rows, UNDO_SIZE), dtype=np.int64),
            np.zeros((rows, rows + 1), dtype=np.int64),
            new_table(),
            history,
            control,
        )
        return int(score), int(control[NODES])
