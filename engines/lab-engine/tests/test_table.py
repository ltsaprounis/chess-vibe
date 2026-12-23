"""Tests for lab_engine.table: what the search remembers of the positions it has searched."""

from __future__ import annotations

import pytest
from lab_engine.movegen import NO_MOVE
from lab_engine.table import (
    AT_LEAST,
    AT_MOST,
    EXACT,
    MATE,
    MAX_PLY,
    MOVE,
    NO_SCORE,
    SLOTS,
    new_table,
    store,
    stored_move,
    stored_score,
)

KEY = -(2**63) + 12_345
"""Some position's key. Keys use all 64 bits, so half of them are negative.

``KEY + SLOTS`` and ``KEY + 2 * SLOTS`` are other positions', which go in the
same pair of slots.
"""

BEST_MOVE, ANOTHER_MOVE = 1_001, 1_002


class TestStoredScore:
    """A stored result settles a search only if it's deep enough and outside the window."""

    @pytest.mark.parametrize(
        ("bound", "alpha", "beta", "expected"),
        [
            pytest.param(EXACT, 0, 50, 50, id="exact, at beta"),
            pytest.param(EXACT, 50, 90, 50, id="exact, at alpha"),
            # The search goes on, so that it has the whole line to report.
            pytest.param(EXACT, 0, 90, NO_SCORE, id="exact, inside the window"),
            pytest.param(AT_LEAST, 0, 50, 50, id="at least 50, and 50 is enough"),
            pytest.param(AT_LEAST, 60, 90, NO_SCORE, id="at least 50, but it might be above 60"),
            pytest.param(AT_MOST, 50, 90, 50, id="at most 50, and 50 is too little"),
            pytest.param(AT_MOST, 0, 40, NO_SCORE, id="at most 50, but it might be below 40"),
        ],
    )
    def test_settles_a_search_when_the_bound_does(
        self, bound: int, alpha: int, beta: int, expected: int
    ) -> None:
        table = new_table()
        store(table, KEY, 5, 2, BEST_MOVE, 50, bound)
        assert stored_score(table, KEY, 5, 2, alpha, beta) == expected

    def test_a_result_is_good_for_its_own_depth_and_shallower_searches(self) -> None:
        table = new_table()
        store(table, KEY, 5, 2, BEST_MOVE, 50, EXACT)
        assert stored_score(table, KEY, 4, 2, 0, 50) == 50
        assert stored_score(table, KEY, 5, 2, 0, 50) == 50
        assert stored_score(table, KEY, 6, 2, 0, 50) == NO_SCORE

    def test_a_position_never_stored_has_no_score(self) -> None:
        table = new_table()
        assert stored_score(table, KEY, 1, 0, 0, 0) == NO_SCORE
        # Nor once two others fill both the slots it would use.
        store(table, KEY + SLOTS, 6, 2, BEST_MOVE, 50, EXACT)
        store(table, KEY + 2 * SLOTS, 5, 2, BEST_MOVE, 50, EXACT)
        assert stored_score(table, KEY, 1, 0, 50, 50) == NO_SCORE

    @pytest.mark.parametrize("sign", [1, -1])
    def test_a_mate_is_counted_from_where_the_position_is_found(self, sign: int) -> None:
        # Mate three plies after a position found five plies from the root, then
        # the same position found one ply from the root.
        table = new_table()
        store(table, KEY, 5, 5, BEST_MOVE, sign * (MATE - 8), EXACT)
        assert stored_score(table, KEY, 5, 1, sign * (MATE - 4), sign * (MATE - 4)) == sign * (
            MATE - 4
        )

    def test_a_score_just_short_of_a_mate_is_left_alone(self) -> None:
        table = new_table()
        store(table, KEY, 5, 5, BEST_MOVE, MATE - MAX_PLY - 1, EXACT)
        assert stored_score(table, KEY, 5, 1, 0, 100) == MATE - MAX_PLY - 1


class TestStoredMove:
    """The best move found for a position is tried first the next time."""

    def test_gives_the_move_back_whatever_the_depth(self) -> None:
        table = new_table()
        store(table, KEY, 1, 2, BEST_MOVE, 50, AT_LEAST)
        assert stored_move(table, KEY) == BEST_MOVE

    def test_a_position_never_stored_has_no_move(self) -> None:
        table = new_table()
        assert stored_move(table, KEY) == NO_MOVE
        store(table, KEY + SLOTS, 2, 2, BEST_MOVE, 50, AT_LEAST)
        store(table, KEY + 2 * SLOTS, 1, 2, BEST_MOVE, 50, AT_LEAST)
        assert stored_move(table, KEY) == NO_MOVE

    def test_a_result_with_no_best_move_keeps_the_one_known(self) -> None:
        table = new_table()
        store(table, KEY, 3, 2, BEST_MOVE, 50, AT_LEAST)
        store(table, KEY, 4, 2, NO_MOVE, 20, AT_MOST)
        assert stored_move(table, KEY) == BEST_MOVE
        assert stored_score(table, KEY, 4, 2, 20, 30) == 20

    def test_a_newer_best_move_replaces_the_older(self) -> None:
        table = new_table()
        store(table, KEY, 3, 2, BEST_MOVE, 50, AT_LEAST)
        store(table, KEY, 4, 2, ANOTHER_MOVE, 60, AT_LEAST)
        assert stored_move(table, KEY) == ANOTHER_MOVE


class TestSharingSlots:
    """Positions that share a pair of slots: the deepest result stays, and the latest."""

    def test_the_deepest_and_the_latest_are_kept(self) -> None:
        table = new_table()
        deepest, middle, latest = (KEY + i * SLOTS for i in range(3))
        store(table, deepest, 9, 0, 1_001, 50, EXACT)
        store(table, middle, 3, 0, 1_002, 50, EXACT)
        store(table, latest, 2, 0, 1_003, 50, EXACT)
        assert [stored_move(table, key) for key in (deepest, middle, latest)] == [
            1_001,
            NO_MOVE,
            1_003,
        ]

    def test_a_deeper_result_takes_the_deepests_place(self) -> None:
        table = new_table()
        store(table, KEY, 3, 0, BEST_MOVE, 50, EXACT)
        store(table, KEY + SLOTS, 4, 0, ANOTHER_MOVE, 50, EXACT)
        assert stored_move(table, KEY) == NO_MOVE
        assert stored_move(table, KEY + SLOTS) == ANOTHER_MOVE

    def test_keys_that_differ_in_the_last_bit_share_a_pair(self) -> None:
        table = new_table()
        for key in (KEY, KEY ^ 1):
            store(table, key, 3, 0, BEST_MOVE, 50, EXACT)
        assert (table[:, MOVE] != NO_MOVE).sum() == 1

    @pytest.mark.parametrize("key", [0, -1, 2**63 - 1, -(2**63), SLOTS - 1, SLOTS])
    def test_every_key_has_its_slots_inside_the_table(self, key: int) -> None:
        # Compiled code doesn't check an index, so a slot past the end would
        # go unnoticed until it broke something else.
        table = new_table()
        store(table, key ^ SLOTS, 9, 0, BEST_MOVE, 50, EXACT)
        store(table, key, 3, 0, ANOTHER_MOVE, 50, EXACT)
        assert stored_move(table, key) == ANOTHER_MOVE
        assert (table[:, MOVE] == ANOTHER_MOVE).sum() == 1
