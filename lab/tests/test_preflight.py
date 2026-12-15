"""Unit tests for the preflight's harness check, apart from the commands that run it."""

from __future__ import annotations

from pathlib import Path

import pytest
from lab.preflight import harness_state, list_paths
from lab.refusal import Refused

from tests.fake_repo import FakeRepo
from tests.helpers import LONG_S, ZWNJ


def test_a_top_level_the_lab_cannot_list(tmp_path: Path) -> None:
    # It can't tell which names there are harness paths, so it can't vouch for
    # the harness.
    git = FakeRepo()
    git.head_commit = git.add_commit({"shared/lib.py": "x\n"})

    with pytest.raises(Refused) as refused:
        harness_state(git, tmp_path / "missing", "book.epd")

    assert refused.value.check == "harness"
    assert "missing" in refused.value.message


def test_paths_are_listed_as_they_are() -> None:
    assert list_paths(["shared/lib.py", f"{LONG_S}hared/a b.py"]) == (
        f"shared/lib.py, {LONG_S}hared/a b.py"
    )


def test_a_name_with_an_invisible_character_is_listed_as_printf_gives_it() -> None:
    # Printed as it is, sha<ZWNJ>red/ would read as shared/. printf's octal
    # escapes show it, and a shell gives git the name.
    assert list_paths([f"sha{ZWNJ}red/__init__.py"]) == (
        "\"$(printf 'sha\\342\\200\\214red/__init__.py')\""
    )


def test_what_printf_would_read_otherwise_is_escaped() -> None:
    # A quote would end the argument, % starts a conversion, and a backslash
    # an escape.
    assert list_paths([f"{ZWNJ}a'b%c\\d"]) == ("\"$(printf '\\342\\200\\214a\\047b%%c\\\\d')\"")
