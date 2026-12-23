"""Tests for lab_engine.zobrist: the key that stands for a position."""

from __future__ import annotations

import numpy as np
import pytest
from lab_engine import board as b
from lab_engine.movegen import (
    EN_PASSANT_CAPTURE,
    MAX_MOVES,
    generate_moves,
    move_kind,
    move_to,
)
from lab_engine.position import START_FEN, Position
from lab_engine.zobrist import position_key

from tests.test_movegen import TRICKY_FENS


def _key(position: Position) -> int:
    """The position's key."""
    return position_key(position.board, position.state)


def _after(moves: str) -> Position:
    """The position after ``moves`` (UCI notation) from the start."""
    position = Position.start()
    for move in moves.split():
        position.push_uci(move)
    return position


def _what_matters(position: Position) -> tuple[bytes, int, int, int]:
    """All that decides what can be played from here on.

    That's the pieces, the side to move, the castling rights, and the square
    where a pawn can take en passant, if one can.
    """
    moves = np.zeros(MAX_MOVES, dtype=np.int64)
    count = generate_moves(position.board, position.state, moves)
    en_passant = b.NO_SQUARE
    for move in moves[:count]:
        if move_kind(int(move)) == EN_PASSANT_CAPTURE:
            en_passant = move_to(int(move))
    state = position.state
    return position.board.tobytes(), int(state[b.SIDE]), int(state[b.CASTLING]), en_passant


class TestPositionKey:
    """Positions that play the same share a key, and no others do."""

    @pytest.mark.parametrize(
        ("one_way", "another"),
        [
            pytest.param("g1f3 g8f6 b1c3", "b1c3 g8f6 g1f3", id="quiet moves"),
            # The second way ends with a pawn's double push, so its state has an
            # en passant square, but no pawn stands ready to take there.
            pytest.param("e2e4 e7e5 g1f3 b8c6", "g1f3 b8c6 e2e4 e7e5", id="a double push last"),
        ],
    )
    def test_another_order_of_moves_gives_the_same_key(self, one_way: str, another: str) -> None:
        assert _key(_after(one_way)) == _key(_after(another))

    @pytest.mark.parametrize(
        "other",
        [
            pytest.param(START_FEN.replace(" w ", " b "), id="side to move"),
            pytest.param(START_FEN.replace("KQkq", "KQk"), id="castling rights"),
            pytest.param(START_FEN.replace("RNBQKBNR w", "RBNQKBNR w"), id="where a piece stands"),
            pytest.param(START_FEN.replace("RNBQKBNR w", "RNBNKBNR w"), id="which piece it is"),
            pytest.param(START_FEN.replace("RNBQKBNR w", "RNBqKBNR w"), id="whose piece it is"),
        ],
    )
    def test_any_difference_that_matters_changes_the_key(self, other: str) -> None:
        assert _key(Position.from_fen(other)) != _key(Position.start())

    def test_being_able_to_take_en_passant_changes_the_key(self) -> None:
        fen = "rnbqkbnr/ppp1p1pp/8/3pPp2/8/8/PPPP1PPP/RNBQKBNR w KQkq {} 0 3"
        assert _key(Position.from_fen(fen.format("f6"))) != _key(Position.from_fen(fen.format("-")))

    def test_the_move_counters_do_not_count(self) -> None:
        later = START_FEN.replace("0 1", "7 30")
        assert _key(Position.from_fen(later)) == _key(Position.start())

    def test_one_key_for_each_position_two_moves_around_the_tricky_ones(self) -> None:
        keys: dict[tuple[bytes, int, int, int], int] = {}
        for fen in TRICKY_FENS:
            parent = Position.from_fen(fen)
            for move in parent.legal_moves():
                child = parent.copy()
                child.push(move)
                for reply in child.legal_moves():
                    grandchild = child.copy()
                    grandchild.push(reply)
                    key = _key(grandchild)
                    assert keys.setdefault(_what_matters(grandchild), key) == key
        assert len(keys) > 5_000
        assert len(set(keys.values())) == len(keys)
