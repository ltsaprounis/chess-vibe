"""A position's key: one number that stands for it, to look it up by. Compiled.

This is Zobrist hashing. Every piece on every square, every set of castling
rights, every en passant square and Black having the move has a random 64-bit
number of its own. A position's key is the exclusive or of the numbers that
apply to it, so it doesn't depend on how the position came about.

Two different positions can share a key, but with 64 random bits that's too
rare to plan for: one chance in 2**64 for each pair.
"""

from __future__ import annotations

import numpy as np
from numpy.typing import NDArray

from lab_engine.board import (
    A1,
    BOARD_SIZE,
    CASTLING,
    EMPTY,
    EN_PASSANT,
    H8,
    KING,
    NO_SQUARE,
    OFFBOARD,
    PAWN,
    SIDE,
    WHITE,
)
from lab_engine.jit import VECTOR, compiled

Array = NDArray[np.int64]

_RANDOM = np.random.default_rng(seed=1)
"""Seeded, so that the engine searches the same way each time it's started."""


def _random_numbers(*shape: int) -> Array:
    """Return an array of random 64-bit numbers."""
    limits = np.iinfo(np.int64)
    return _RANDOM.integers(limits.min, limits.max, size=shape, dtype=np.int64, endpoint=True)


PIECE_NUMBERS = _random_numbers(2 * KING + 1, BOARD_SIZE)
"""One number for each piece on each square, by piece + KING, so that Black's
king comes first and White's last."""

CASTLING_NUMBERS = _random_numbers(16)
EN_PASSANT_NUMBERS = _random_numbers(BOARD_SIZE)
BLACK_TO_MOVE_NUMBER = int(_random_numbers(1)[0])


@compiled(f"int64({VECTOR}, {VECTOR})")
def position_key(board: Array, state: Array) -> int:
    """Return the position's key.

    Positions that play the same from here on have the same key. So the move
    counters don't count, and an en passant square counts only if a pawn
    stands ready to take there.

    Args:
        board: The position's board.
        state: The position's state.
    """
    side: int = state[SIDE]
    rights: int = state[CASTLING]
    key: int = CASTLING_NUMBERS[rights]
    if side != WHITE:
        key ^= BLACK_TO_MOVE_NUMBER
    target: int = state[EN_PASSANT]
    if target != NO_SQUARE:
        pushed = target - 10 * side  # where the pawn that can be taken stands
        if board[pushed - 1] == PAWN * side or board[pushed + 1] == PAWN * side:
            key ^= EN_PASSANT_NUMBERS[target]
    for square in range(A1, H8 + 1):
        piece: int = board[square]
        if piece not in (EMPTY, OFFBOARD):
            key ^= PIECE_NUMBERS[piece + KING, square]
    return key
