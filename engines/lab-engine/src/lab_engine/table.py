"""The transposition table: what the search remembers of positions it has searched.

A search meets the same positions again and again: by another order of the
same moves, at its next depth, and at the next move of the game. The table
keeps what was found each time, under the position's key (``zobrist.py``), for
the next search of the same position to use in two ways:

- if the result came from a search at least as deep, and settles the question
  this time too, there's nothing left to search (``stored_score``);
- if not, the move that was best is the one to try first (``stored_move``). It
  usually still is the best, and alpha-beta prunes most when it sees the best
  move first.

Alpha-beta often stops before it knows a position's exact score, so a result
also says what its score means. If a move was good enough to stop at, the exact
score is ``AT_LEAST`` the one stored. If every move fell short, it's ``AT_MOST``
that.

The table can't hold everything, so positions share its slots, in pairs. A pair's
first slot keeps the deepest result, which took the longest to find, and its
second the latest of the others, so that the old can't crowd out the new.
"""

from __future__ import annotations

import numpy as np
from numpy.typing import NDArray

from lab_engine.jit import TABLE, compiled
from lab_engine.movegen import NO_MOVE

Array = NDArray[np.int64]

MATE = 32_000
"""The score of giving mate now. Mate in n plies scores ``MATE - n``."""

MAX_PLY = 64
"""Plies the search's arrays hold, so it never sees a mate further off."""

SLOTS = 2**21
"""How many results fit. A power of two, so that a key's last bits name a slot."""

PAIR = SLOTS - 2
"""The bits of a key that name the first slot of its pair, which is an even one."""

# Columns of a slot.
KEY = 0  # the position's key
MOVE = 1  # the best move found, or NO_MOVE
DEPTH = 2  # how deep it was searched
SCORE = 3  # the score found, for its side to move
BOUND = 4  # what the score says: EXACT, AT_LEAST or AT_MOST
COLUMNS = 5

EXACT = 0
AT_LEAST = 1
AT_MOST = 2

NO_SCORE = 2**62
"""Not a score: the table doesn't settle the question."""


def new_table() -> Array:
    """Return an empty table: all zeros, so depth 0, which settles nothing."""
    return np.zeros((SLOTS, COLUMNS), dtype=np.int64)


@compiled(f"int64({TABLE}, int64)")
def _slot_of(table: Array, key: int) -> int:
    """Return the slot of ``key``'s pair that holds its result, or the second if none does."""
    first = key & PAIR
    return first if table[first, KEY] == key else first + 1


@compiled(f"int64({TABLE}, int64)")
def stored_move(table: Array, key: int) -> int:
    """Return the best move known for a position, or ``NO_MOVE``."""
    slot = _slot_of(table, key)
    return table[slot, MOVE] if table[slot, KEY] == key else NO_MOVE


@compiled("int64(int64, int64)")
def _mate_from(score: int, ply: int) -> int:
    """Count a mate's plies from ``ply`` plies further on. Other scores stay as they are."""
    if score >= MATE - MAX_PLY:
        return score + ply
    if score <= MAX_PLY - MATE:
        return score - ply
    return score


@compiled(f"int64({TABLE}, int64, int64, int64, int64, int64)")
def stored_score(table: Array, key: int, depth: int, ply: int, alpha: int, beta: int) -> int:
    """Return a position's score, if the table settles what this search asks.

    Args:
        table: The table.
        key: The position's key.
        depth: How deep this search is to go. A shallower result won't do.
        ply: Plies from the root.
        alpha: A score the side to move is already sure of.
        beta: A score the opponent is already sure of holding it to.

    Returns:
        A score that's at most ``alpha`` or at least ``beta``, or else
        ``NO_SCORE``. An exact score between the two isn't given, because the
        caller needs the line of moves that leads to it, which isn't stored.
    """
    slot = _slot_of(table, key)
    if table[slot, KEY] != key or table[slot, DEPTH] < depth:
        return NO_SCORE
    score = _mate_from(table[slot, SCORE], -ply)
    bound = table[slot, BOUND]
    if (score >= beta and bound != AT_MOST) or (score <= alpha and bound != AT_LEAST):
        return score
    return NO_SCORE


@compiled(f"void({TABLE}, int64, int64, int64, int64, int64, int64)")
def store(table: Array, key: int, depth: int, ply: int, move: int, score: int, bound: int) -> None:
    """Keep the result of a search of a position.

    Args:
        table: The table.
        key: The position's key.
        depth: How deep it was searched.
        ply: Plies from the root. A mate's score counts plies from there, but
            the same position can turn up at another ply, so the table counts
            them from the position.
        move: The best move, or ``NO_MOVE`` if none reached ``alpha``. A move
            already stored for this position is then kept.
        score: The score found.
        bound: What the score says: ``EXACT``, ``AT_LEAST`` or ``AT_MOST``.
    """
    if move == NO_MOVE:
        move = stored_move(table, key)
    slot = key & PAIR
    if table[slot, KEY] != key and table[slot, DEPTH] > depth:
        slot += 1  # a deeper result stays where it is
    table[slot, KEY] = key
    table[slot, MOVE] = move
    table[slot, DEPTH] = depth
    table[slot, SCORE] = _mate_from(score, ply)
    table[slot, BOUND] = bound
