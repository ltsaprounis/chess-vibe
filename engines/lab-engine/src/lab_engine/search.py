"""Search: iterative-deepening alpha-beta.

The search is negamax alpha-beta to a fixed depth, repeated at depths 1, 2,
3 and so on until a limit is reached. A transposition table (``table.py``)
remembers what it finds in each position, from depth to depth and from one
move of the game to the next. So a position searched before isn't searched
again if that can't change anything, and otherwise the move that was best
there is tried first. Then come captures, by most valuable victim and least
valuable attacker, then quiet moves. Among those, the ones that caused the
most cutoffs elsewhere in the search, the deeper the more, come first, which
is called the history heuristic (``order_quiet_moves``). At the end of each
line, ``quiescence`` plays out the captures before ``evaluate`` scores the
position, so that no line is judged in the middle of an exchange.

Before any move, a side that's already ahead tries passing, which is called
null-move pruning: if the opponent, moving twice in a row, still can't bring
the score down to what the side needs, the position is searched no further
(``may_pass`` says where it's tried).

A quiet move that comes late in the order is searched a ply less deep first,
which is called a late-move reduction. If it beats the best move so far all
the same, it's searched again to full depth (``late_move_reduction`` says
which moves are reduced).

It is plain on purpose, so that the autoresearch loop has room to improve it
and each gain can be traced to one change. It reduces no other moves, extends
none, and doesn't score draws by repetition or the fifty-move rule. The runner
still applies those rules to the game.

The compiled ``alpha_beta`` does the work. ``Searcher`` runs it in a
background thread, one depth at a time, and stops it when it is told to or
when a limit is reached:

- a node limit, which is checked at every node, ``quiescence``'s included;
- a depth limit, checked between depths;
- a soft time limit, checked between depths: no new depth starts after it;
- a hard time limit, which a timer turns into a stop.

``alpha_beta`` releases the GIL, so the UCI thread can read ``stop`` while it
runs. Depth 1 always completes, so there is always a move to play. For ``go
infinite`` the move waits for ``stop``, even if the search ends sooner, on a
forced mate or with no move to play.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

import numpy as np
from numpy.typing import NDArray

from lab_engine.board import A1, BOARD_SIZE, EMPTY, H8, KING, KNIGHT, PAWN, QUEEN, SIDE
from lab_engine.evaluate import PIECE_VALUES, evaluate
from lab_engine.jit import TABLE, VECTOR, compiled
from lab_engine.movegen import (
    CAPTURED,
    EN_PASSANT_CAPTURE,
    MAX_MOVES,
    NO_MOVE,
    UNDO_SIZE,
    generate_captures,
    generate_moves,
    in_check,
    make_move,
    make_null_move,
    move_from,
    move_kind,
    move_promotion,
    move_to,
    mover_in_check,
    unmake_move,
    unmake_null_move,
)
from lab_engine.position import Position
from lab_engine.table import (
    AT_LEAST,
    AT_MOST,
    EXACT,
    MATE,
    MAX_PLY,
    NO_SCORE,
    new_table,
    store,
    stored_move,
    stored_score,
)
from lab_engine.zobrist import position_key

logger = logging.getLogger(__name__)

Array = NDArray[np.int64]

MAX_DEPTH = MAX_PLY - 1
"""The deepest search allowed."""

INFINITY = MATE + 1
"""Beyond any score."""

NO_NODE_LIMIT = 2**62

# Fields of the control array, shared by the search and the threads that
# stop it.
STOP = 0  # set to 1 to ask the search to stop
ABORTED = 1  # set to 1 by the search when it abandons a depth
NODES = 2  # nodes searched so far
NODE_LIMIT = 3  # the search stops once it has searched this many
INTERRUPTIBLE = 4  # 0 while depth 1 runs, so there's always a move
CONTROL_SIZE = 5

KNOWN_BEST_FIRST = 1_000_000_000
"""Sort key of the move that was best the last time: tried first."""

CAPTURE_FIRST = 1_000_000
"""Sort key added for a capture or a promotion: tried before quiet moves."""

QUIET = 0
"""Sort key ``order_moves`` gives a quiet move, which ``order_quiet_moves`` then replaces."""

NULL_MOVE_MIN_DEPTH = 3
"""The least depth left at which the search tries passing (``may_pass``)."""

NULL_MOVE_REDUCTION = 3
"""How many plies less deep the reply to a pass is searched than the reply to a move."""

LATE_MOVE_MIN_DEPTH = 3
"""The least depth left at which a late move is searched less deep (``late_move_reduction``)."""

FIRST_LATE_MOVE = 4
"""The first move, counting the legal moves in the order they're tried, that counts as late."""


# ---------------------------------------------------------------------------
# The compiled search
# ---------------------------------------------------------------------------


@compiled(f"void({VECTOR}, {VECTOR}, int64, int64)")
def sort_moves(moves: Array, keys: Array, start: int, stop: int) -> None:
    """Sort ``moves[start:stop]`` by ``keys``, highest first; equal keys keep their order.

    Insertion sort, which suits lists this short.
    """
    for i in range(start + 1, stop):
        move = moves[i]
        key = keys[i]
        j = i - 1
        while j >= start and keys[j] < key:
            moves[j + 1] = moves[j]
            keys[j + 1] = keys[j]
            j -= 1
        moves[j + 1] = move
        keys[j + 1] = key


@compiled(f"void({VECTOR}, {VECTOR}, {VECTOR}, int64, int64)")
def order_moves(board: Array, moves: Array, keys: Array, count: int, known_best: int) -> None:
    """Sort the first ``count`` moves, the most promising first.

    First the move that was best here the last time (``known_best``), then
    captures and promotions, the most valuable victim first and, among equal
    victims, the least valuable attacker first, then quiet moves in generated
    order.

    Args:
        board: The position's board, before any of the moves.
        moves: The moves, sorted in place.
        keys: Scratch space for the sort keys, as long as ``moves``.
        count: How many of ``moves`` to sort.
        known_best: The move to try first, or ``NO_MOVE``.
    """
    for i in range(count):
        move = moves[i]
        if move == known_best:
            keys[i] = KNOWN_BEST_FIRST
            continue
        key = QUIET
        victim = abs(board[move_to(move)])
        if move_kind(move) == EN_PASSANT_CAPTURE:
            victim = PAWN
        if victim != EMPTY:
            attacker = abs(board[move_from(move)])
            key += CAPTURE_FIRST + 10 * PIECE_VALUES[victim] - PIECE_VALUES[attacker]
        promotion = move_promotion(move)
        if promotion != 0:
            key += CAPTURE_FIRST + PIECE_VALUES[promotion]
        keys[i] = key
    sort_moves(moves, keys, 0, count)


def new_history() -> Array:
    """Return an empty history: no quiet move has caused a cutoff yet.

    It has a row for each piece (``history_row``) and a column for each
    square: how much moving that piece to that square has caused cutoffs.
    """
    return np.zeros((2 * KING + 1, BOARD_SIZE), dtype=np.int64)


@compiled(f"int64({VECTOR}, int64)")
def history_row(board: Array, move: int) -> int:
    """Return the history's row for ``move``: the row of the piece it moves.

    Pieces are signed, from -KING for Black's king to KING for White's, so
    adding KING numbers the rows from 0.

    Args:
        board: The board before the move.
        move: The move.
    """
    return board[move_from(move)] + KING


@compiled(f"boolean({VECTOR}, int64)")
def is_quiet(board: Array, move: int) -> bool:
    """Return whether ``move`` neither captures nor promotes, on the board before it."""
    return (
        board[move_to(move)] == EMPTY
        and move_kind(move) != EN_PASSANT_CAPTURE
        and move_promotion(move) == 0
    )


@compiled(f"void({VECTOR}, {VECTOR}, {VECTOR}, int64, {TABLE})")
def order_quiet_moves(board: Array, moves: Array, keys: Array, count: int, history: Array) -> None:
    """Sort the quiet moves, which ``order_moves`` leaves last, by their history.

    A quiet move that caused cutoffs elsewhere in the search will often cause
    one here too: it meets the same threat, or makes the same good move,
    from a position that differs only in some detail. So the quiet moves
    with the most history come first, where they find a cutoff sooner and
    aren't searched less deep as late moves. The rest keep their generated
    order.

    Args:
        board: The position's board, before any of the moves.
        moves: The moves, as ``order_moves`` sorted them.
        keys: Their sort keys, as ``order_moves`` left them.
        count: How many of ``moves`` there are.
        history: What the search has learned of quiet moves (``new_history``).
    """
    first_quiet = count
    while first_quiet > 0 and keys[first_quiet - 1] == QUIET:
        first_quiet -= 1
    for i in range(first_quiet, count):
        move = moves[i]
        keys[i] = history[history_row(board, move), move_to(move)]
    sort_moves(moves, keys, first_quiet, count)


@compiled(f"int64({VECTOR}, {VECTOR}, int64, int64, int64, {TABLE}, {TABLE}, {TABLE}, {VECTOR})")
def quiescence(
    board: Array,
    state: Array,
    ply: int,
    alpha: int,
    beta: int,
    moves: Array,
    keys: Array,
    undo: Array,
    control: Array,
) -> int:
    """Score a position at the end of a line, once its captures are played out.

    ``evaluate`` only counts what's on the board, so in the middle of an
    exchange it's wrong by a piece. This goes on with captures and promotions,
    and nothing else, until neither side gains by another.

    The side to move doesn't have to capture. It can stand on the evaluation,
    since some quiet move is nearly always at least as good as that. So its
    score is never below the evaluation, and only a capture that gains
    something raises it. A side in check can stand on the evaluation too,
    though it may have no such move: a mate is left for the main search to see.

    Args:
        board: The position's board; restored before returning.
        state: The position's state; restored before returning.
        ply: Plies from the root, which selects the rows used below.
        alpha: A score the side to move is already sure of.
        beta: A score the opponent is already sure of holding it to.
        moves: One row of ``MAX_MOVES`` moves per ply, up to ``MAX_PLY``.
        keys: Sort keys, shaped like ``moves``.
        undo: One undo record per ply.
        control: Stop requests, node counts and limits (see ``STOP``).

    Returns:
        The score, from the side to move's point of view. Meaningless once
        ``control[ABORTED]`` is set.
    """
    # Count this node, and stop here if told to, as alpha_beta does. Sharing
    # these lines through a function made the whole search 4% slower.
    control[NODES] += 1
    if control[INTERRUPTIBLE] != 0 and (
        control[STOP] != 0 or control[NODES] >= control[NODE_LIMIT]
    ):
        control[ABORTED] = 1
        return 0

    evaluation = evaluate(board, state[SIDE])
    if evaluation >= beta or ply == MAX_PLY:
        return evaluation
    alpha = max(alpha, evaluation)

    count = generate_captures(board, state, moves[ply])
    order_moves(board, moves[ply], keys[ply], count, NO_MOVE)
    for i in range(count):
        move = moves[ply, i]
        make_move(board, state, move, undo[ply])
        if mover_in_check(board, state):
            unmake_move(board, state, move, undo[ply])
            continue
        score = -quiescence(board, state, ply + 1, -beta, -alpha, moves, keys, undo, control)
        unmake_move(board, state, move, undo[ply])
        if control[ABORTED] != 0:
            return 0
        alpha = max(alpha, score)
        if alpha >= beta:
            break
    return alpha


@compiled(f"boolean({VECTOR}, int64)")
def has_pieces(board: Array, side: int) -> bool:
    """Return whether ``side`` has a knight, a bishop, a rook or a queen."""
    for square in range(A1, H8 + 1):
        piece_type = board[square] * side  # negative for the opponent's pieces
        if KNIGHT <= piece_type <= QUEEN:
            return True
    return False


@compiled(f"boolean({VECTOR}, {VECTOR}, int64, int64)")
def may_pass(board: Array, state: Array, depth: int, beta: int) -> bool:
    """Return whether the search should try passing here, to see if that's enough.

    A side that's ahead can nearly always find a move better than doing
    nothing. So if it passes and the opponent, moving twice in a row, still
    can't bring the score below ``beta``, the search can stop there. It's
    worth trying only where that's likely and the answer can be trusted:

    - with at least ``NULL_MOVE_MIN_DEPTH`` plies left. Passing nearer the
      end of a line too gained a little depth, but chose worse moves;
    - when the evaluation is already at ``beta`` or above it. This also rules
      out the root, whose ``beta`` is infinite, and a second pass in a row,
      since after a pass the evaluation is below the reply's ``beta``;
    - not in check, since a king left in check could be taken;
    - with a knight, a bishop, a rook or a queen. With only pawns and a king,
      zugzwang is common: every move makes things worse, and passing, which
      the rules don't allow, would be the best move.

    Args:
        board: The position's board.
        state: The position's state.
        depth: Plies left to search.
        beta: A score the opponent is already sure of holding the side to
            move to.
    """
    side = state[SIDE]
    return (
        depth >= NULL_MOVE_MIN_DEPTH
        and evaluate(board, side) >= beta
        and not in_check(board, state)
        and has_pieces(board, side)
    )


@compiled(f"int64({VECTOR}, {VECTOR}, {VECTOR}, int64, int64, int64, int64, boolean)")
def late_move_reduction(
    board: Array,
    state: Array,
    undo: Array,
    move: int,
    depth: int,
    ply: int,
    number: int,
    evading: bool,
) -> int:
    """Return how many plies less deep to search the reply to ``move``, just made.

    Moves are tried in order of promise, so a quiet move that comes after
    the first few rarely turns out better than one tried before it. Its reply
    is searched a ply less deep, which is enough to show that it's no better
    in most cases. If it turns out better all the same, the caller searches
    it again to full depth. A move isn't reduced where a shallower search is
    more likely to be wrong, or where being wrong costs the most:

    - at the root, where the moves are the ones the engine chooses between,
      so each is searched as deep as the others;
    - with fewer than ``LATE_MOVE_MIN_DEPTH`` plies left, where a ply less
      would leave too little search to show anything;
    - among the first moves tried, before ``FIRST_LATE_MOVE``, which are the
      most likely to be the best: the move that was best here before, and
      the ones the ordering puts next;
    - for a capture or a promotion, which changes the material;
    - for a move that gives check, or that answers one, since checks can
      force things a shallow search doesn't see.

    Args:
        board: The board, after the move.
        state: The state, after the move.
        undo: The move's undo record, which says what it captured.
        move: The move.
        depth: Plies that were left to search before the move.
        ply: Plies from the root to the position before the move.
        number: Which legal move this is, counting from 1 in the order tried.
        evading: Whether the side that moved was in check before the move.
    """
    if ply == 0 or depth < LATE_MOVE_MIN_DEPTH or number < FIRST_LATE_MOVE or evading:
        return 0
    if undo[CAPTURED] != EMPTY or move_kind(move) == EN_PASSANT_CAPTURE:
        return 0
    if move_promotion(move) != 0 or in_check(board, state):
        return 0
    return 1


@compiled(
    f"int64({VECTOR}, {VECTOR}, int64, int64, int64, int64, "
    f"{TABLE}, {TABLE}, {TABLE}, {TABLE}, {TABLE}, {TABLE}, {VECTOR})"
)
def alpha_beta(
    board: Array,
    state: Array,
    depth: int,
    ply: int,
    alpha: int,
    beta: int,
    moves: Array,
    keys: Array,
    undo: Array,
    pv: Array,
    table: Array,
    history: Array,
    control: Array,
) -> int:
    """Search the position ``depth`` plies deep, and return its score.

    Negamax alpha-beta: the score is from the side to move's point of view,
    and a score at or above ``beta`` stops the search of this position, which
    the opponent would avoid.

    Args:
        board: The position's board; restored before returning.
        state: The position's state; restored before returning.
        depth: Plies left to search. At 0, ``quiescence`` gives the score.
        ply: Plies from the root, which selects the rows used below.
        alpha: A score the side to move is already sure of.
        beta: A score the opponent is already sure of holding it to.
        moves: One row of ``MAX_MOVES`` moves per ply.
        keys: Sort keys, shaped like ``moves``.
        undo: One undo record per ply.
        pv: Row ``ply`` gets this position's principal variation: its length
            in column 0, then the moves.
        table: The transposition table (``table.py``): what earlier searches
            found, and where this one leaves what it finds.
        history: Which quiet moves have caused cutoffs (``new_history``):
            they're tried first among the quiet moves, and a quiet move that
            causes a cutoff here adds to it.
        control: Stop requests, node counts and limits (see ``STOP``).

    Returns:
        The score. Meaningless once ``control[ABORTED]`` is set.
    """
    pv[ply, 0] = 0
    if depth == 0:
        return quiescence(board, state, ply, alpha, beta, moves, keys, undo, control)
    control[NODES] += 1
    if control[INTERRUPTIBLE] != 0 and (
        control[STOP] != 0 or control[NODES] >= control[NODE_LIMIT]
    ):
        control[ABORTED] = 1
        return 0

    zobrist = position_key(board, state)
    score = stored_score(table, zobrist, depth, ply, alpha, beta)
    if score != NO_SCORE:
        return score

    if may_pass(board, state, depth, beta):
        # Pass, and search the reply less deeply than a move's. The window
        # asks only whether the score stays at beta or above.
        make_null_move(state, undo[ply])
        reply_depth = max(depth - 1 - NULL_MOVE_REDUCTION, 0)
        score = -alpha_beta(
            board,
            state,
            reply_depth,
            ply + 1,
            -beta,
            1 - beta,
            moves,
            keys,
            undo,
            pv,
            table,
            history,
            control,
        )
        unmake_null_move(state, undo[ply])
        if control[ABORTED] != 0:
            return 0
        if score >= beta:
            # Beta, not the score: a mate found after a pass, for one, isn't
            # a mate any real move is sure to give.
            store(table, zobrist, depth, ply, NO_MOVE, beta, AT_LEAST)
            return beta

    count = generate_moves(board, state, moves[ply])
    order_moves(board, moves[ply], keys[ply], count, stored_move(table, zobrist))
    order_quiet_moves(board, moves[ply], keys[ply], count, history)
    evading = in_check(board, state)
    best_move = NO_MOVE
    legal = 0
    for i in range(count):
        move = moves[ply, i]
        make_move(board, state, move, undo[ply])
        if mover_in_check(board, state):
            unmake_move(board, state, move, undo[ply])
            continue
        legal += 1
        # Searched to full depth, unless a shallower search shows first that
        # the move can't beat alpha. That search's window asks only that.
        score = alpha + 1
        reduction = late_move_reduction(board, state, undo[ply], move, depth, ply, legal, evading)
        if reduction > 0:
            score = -alpha_beta(
                board,
                state,
                depth - 1 - reduction,
                ply + 1,
                -alpha - 1,
                -alpha,
                moves,
                keys,
                undo,
                pv,
                table,
                history,
                control,
            )
        if score > alpha:
            score = -alpha_beta(
                board,
                state,
                depth - 1,
                ply + 1,
                -beta,
                -alpha,
                moves,
                keys,
                undo,
                pv,
                table,
                history,
                control,
            )
        unmake_move(board, state, move, undo[ply])
        if control[ABORTED] != 0:
            return 0
        if score > alpha:
            alpha = score
            best_move = move
            # This move, then the line below it.
            pv[ply, 1] = move
            length = pv[ply + 1, 0]
            for j in range(length):
                pv[ply, 2 + j] = pv[ply + 1, 1 + j]
            pv[ply, 0] = length + 1
            if alpha >= beta:
                if is_quiet(board, move):
                    # A cutoff that spares a deeper search is worth more.
                    history[history_row(board, move), move_to(move)] += depth * depth
                break
    if legal == 0:
        return -MATE + ply if in_check(board, state) else 0
    if alpha >= beta:
        bound = AT_LEAST  # the search stopped at this move, and another might be better
    elif best_move == NO_MOVE:
        bound = AT_MOST  # no move reached alpha
    else:
        bound = EXACT
    store(table, zobrist, depth, ply, best_move, alpha, bound)
    return alpha


# ---------------------------------------------------------------------------
# Running a search
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SearchLimits:
    """When a search stops. Without any limit it runs until ``stop``, a forced
    mate, or ``MAX_DEPTH``.

    Attributes:
        depth: The deepest depth to search, 1 to ``MAX_DEPTH``.
        nodes: Stop after this many nodes, at least 1. Depth 1 always
            completes, so a tiny limit can be overrun.
        soft_ms: Start no new depth after this many milliseconds.
        hard_ms: Abandon the search after this many milliseconds, and play
            the last completed depth's move.
        infinite: Search until ``stop``, and hold the move until then too,
            as ``go infinite`` asks. It takes no other limit.
    """

    depth: int | None = None
    nodes: int | None = None
    soft_ms: int | None = None
    hard_ms: int | None = None
    infinite: bool = False

    def __post_init__(self) -> None:
        """Refuse limits the search can't honour."""
        if self.depth is not None and not 1 <= self.depth <= MAX_DEPTH:
            raise ValueError(f"depth must be 1 to {MAX_DEPTH}, got {self.depth}")
        if self.nodes is not None and self.nodes < 1:
            raise ValueError(f"nodes must be at least 1, got {self.nodes}")
        for name, value in (("soft_ms", self.soft_ms), ("hard_ms", self.hard_ms)):
            if value is not None and value < 0:
                raise ValueError(f"{name} must be at least 0, got {value}")
        limits = (self.depth, self.nodes, self.soft_ms, self.hard_ms)
        if self.infinite and any(limit is not None for limit in limits):
            raise ValueError("infinite must be the only limit")


@dataclass(frozen=True)
class Iteration:
    """The result of one completed depth.

    Attributes:
        depth: The depth searched.
        score: The score, from the side to move's point of view.
        nodes: Nodes searched so far, at every depth.
        time_ms: Milliseconds since the search started.
        pv: The principal variation, starting with the best move.
    """

    depth: int
    score: int
    nodes: int
    time_ms: int
    pv: tuple[int, ...]


def _elapsed_ms(started: float) -> int:
    """Return whole milliseconds since ``started``, a ``time.perf_counter()``."""
    return int((time.perf_counter() - started) * 1000)


def _ignore(_: Iteration) -> None:
    """Report nothing."""


class Searcher:
    """Runs one search at a time, in a background thread.

    The arrays the compiled search works in are allocated once and reused. The
    transposition table keeps what it holds from one search to the next, until
    ``forget``. The history starts again with each search.
    """

    def __init__(self) -> None:
        """Allocate the search's arrays."""
        rows = MAX_PLY + 1
        self._moves = np.zeros((rows, MAX_MOVES), dtype=np.int64)
        self._keys = np.zeros((rows, MAX_MOVES), dtype=np.int64)
        self._undo = np.zeros((rows, UNDO_SIZE), dtype=np.int64)
        self._pv = np.zeros((rows, MAX_PLY + 2), dtype=np.int64)
        self._table = new_table()
        self._history = new_history()
        self._control = np.zeros(CONTROL_SIZE, dtype=np.int64)
        self._thread: threading.Thread | None = None
        self._timer: threading.Timer | None = None
        self._stop_requested = threading.Event()

    @property
    def is_searching(self) -> bool:
        """Whether a search is running."""
        return self._thread is not None and self._thread.is_alive()

    def start(
        self,
        position: Position,
        limits: SearchLimits,
        report: Callable[[Iteration], None],
        done: Callable[[int], None],
    ) -> None:
        """Start searching ``position`` in a background thread.

        Args:
            position: The position to search. The search changes and restores
                it, so it must not be changed until the search is done.
            limits: When to stop.
            report: Called, in the search thread, after each completed depth.
            done: Called, in the search thread, with the best move once the
                search stops: ``NO_MOVE`` if there's no legal move.

        Raises:
            RuntimeError: If a search is already running.
        """
        if self.is_searching:
            raise RuntimeError("a search is already running")
        started = time.perf_counter()
        # Cleared here, before the thread exists, so a stop sent straight
        # after start can't be lost.
        self._control[STOP] = 0
        self._stop_requested.clear()
        self._timer = None
        if limits.hard_ms is not None:
            self._timer = threading.Timer(limits.hard_ms / 1000, self.stop)
            self._timer.daemon = True
            self._timer.start()
        self._thread = threading.Thread(
            target=self._run,
            args=(position, limits, report, done, started),
            name="search",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        """Ask the running search to stop. Safe from any thread."""
        self._control[STOP] = 1
        self._stop_requested.set()

    def forget(self) -> None:
        """Empty the transposition table, so the next search starts from nothing.

        No search may be running.
        """
        self._table = new_table()

    def wait(self, timeout: float | None = None) -> bool:
        """Wait for the running search, if any, to finish.

        Args:
            timeout: Seconds to wait at most; ``None`` waits as long as it takes.

        Returns:
            Whether no search is running any more.
        """
        thread = self._thread
        if thread is None:
            return True
        thread.join(timeout)
        return not thread.is_alive()

    def search(
        self,
        position: Position,
        limits: SearchLimits,
        report: Callable[[Iteration], None] | None = None,
    ) -> int:
        """Search ``position`` and return the best move, or ``NO_MOVE``.

        Runs in the background thread like ``start``, and waits for it. With
        ``infinite``, it doesn't return until another thread calls ``stop``.
        """
        best: list[int] = []
        self.start(position, limits, report or _ignore, best.append)
        self.wait()
        return best[0]

    def _run(
        self,
        position: Position,
        limits: SearchLimits,
        report: Callable[[Iteration], None],
        done: Callable[[int], None],
        started: float,
    ) -> None:
        """The search thread: search, then hand over the best move."""
        try:
            best_move = self._search(position, limits, report, started)
        except Exception:
            # A search that fails can't answer. Exiting makes the runner
            # score the game as the crash it is, not as a loss on time.
            logger.exception("The search failed; exiting")
            os._exit(1)
        finally:
            timer = self._timer
            if timer is not None:
                timer.cancel()
                timer.join()  # so a stop it was already making can't land later
        if limits.infinite:
            self._stop_requested.wait()
        done(best_move)

    def _search(
        self,
        position: Position,
        limits: SearchLimits,
        report: Callable[[Iteration], None],
        started: float,
    ) -> int:
        """Search depth after depth until a limit; return the best move."""
        control = self._control
        control[ABORTED] = 0
        control[NODES] = 0
        control[NODE_LIMIT] = NO_NODE_LIMIT if limits.nodes is None else limits.nodes
        control[INTERRUPTIBLE] = 0
        # Only the table carries over from the last search. Keeping the
        # history too made no difference to the depth the next move reached.
        self._history[:] = 0
        best_move = NO_MOVE
        for depth in range(1, (limits.depth or MAX_DEPTH) + 1):
            score = alpha_beta(
                position.board,
                position.state,
                depth,
                0,
                -INFINITY,
                INFINITY,
                self._moves,
                self._keys,
                self._undo,
                self._pv,
                self._table,
                self._history,
                control,
            )
            if control[ABORTED] != 0:
                break  # cut short: keep the last completed depth's move
            control[INTERRUPTIBLE] = 1
            length = int(self._pv[0, 0])
            if length == 0:
                break  # no legal move: checkmate or stalemate
            line = tuple(int(move) for move in self._pv[0, 1 : length + 1])
            best_move = line[0]
            elapsed = _elapsed_ms(started)
            report(Iteration(depth, int(score), int(control[NODES]), elapsed, line))
            if abs(score) >= MATE - MAX_PLY:
                break  # a forced mate, for either side: no depth changes it
            if control[STOP] != 0 or control[NODES] >= control[NODE_LIMIT]:
                break
            if limits.soft_ms is not None and elapsed >= limits.soft_ms:
                break
        return best_move
