"""Tests for how the lab tells where a path lands on a Mac's file system."""

from __future__ import annotations

import pytest
from lab.layout import Place, fold, in_harness, place_in

from tests.helpers import LONG_S, ZWNJ


class TestFold:
    @pytest.mark.parametrize("name", ["shared", "Shared", "SHARED", f"{LONG_S}hared"])
    def test_names_apfs_opens_as_one(self, name: str) -> None:
        # Where letter case doesn't matter, as on a Mac's APFS, each opens shared/.
        assert fold(name) == "shared"

    @pytest.mark.parametrize(
        ("name", "same"),
        [("\u00df", "ss"), ("\u1e9e", "ss"), ("\ufb05", "st"), ("\u212a", "k")],
    )
    def test_full_case_folding(self, name: str, same: str) -> None:
        # APFS opens a sharp s as ss, a ligature as its letters, and a Kelvin
        # sign as a k.
        assert fold(name) == fold(same)

    # Each one HFS+, the Mac's file system before APFS, skips in a name, as
    # git's own check for names that open .git lists them, and as a volume
    # formatted HFS+ on this Mac skips them.
    @pytest.mark.parametrize(
        "code",
        [
            0x200C,
            0x200D,
            0x200E,
            0x200F,
            0x202A,
            0x202B,
            0x202C,
            0x202D,
            0x202E,
            0x206A,
            0x206B,
            0x206C,
            0x206D,
            0x206E,
            0x206F,
            0xFEFF,
        ],
        ids=lambda code: f"U+{code:04X}",
    )
    def test_invisible_characters_hfs_plus_skips(self, code: int) -> None:
        assert fold(f"sha{chr(code)}red") == "shared"
        assert fold(f"{chr(code)}shared{chr(code)}") == "shared"

    def test_canonically_equivalent_names_are_one(self) -> None:
        # APFS compares names in Unicode's canonical decomposition: an E with an
        # acute accent, and an E followed by a combining one, are the same name.
        assert fold("\u00c9") == fold("E\u0301")

    @pytest.mark.parametrize("name", ["\uff53hared", "sha\u200bred", "share", "shared-v2"])
    def test_names_kept_apart(self, name: str) -> None:
        # A fullwidth s, or a zero width space, which HFS+ doesn't skip,
        # makes another name.
        assert fold(name) != "shared"


class TestPlaceIn:
    @pytest.mark.parametrize(
        ("path", "directory", "expected"),
        [
            ("shared/src/shared/lib.py", "shared", Place("src/shared/lib.py", exact=True)),
            ("shared", "shared", Place("", exact=True)),
            ("Shared/__init__.py", "shared", Place("__init__.py", exact=False)),
            (f"{LONG_S}hared/__init__.py", "shared", Place("__init__.py", exact=False)),
            ("Engines.json", "engines.json", Place("", exact=False)),
            (
                "engines/random-engine/src/engine.py",
                "engines/random-engine",
                Place("src/engine.py", exact=True),
            ),
            (
                "Engines/random-engine/src/engine.py",
                "engines/random-engine",
                Place("src/engine.py", exact=False),
            ),
            (
                "engines/Random-Engine/src/engine.py",
                "engines/random-engine",
                Place("src/engine.py", exact=False),
            ),
        ],
    )
    def test_a_path_in_the_directory_however_it_spells_it(
        self, path: str, directory: str, expected: Place
    ) -> None:
        assert place_in(path, directory) == expected

    @pytest.mark.parametrize(
        ("path", "directory"),
        [
            ("shared-v2/lib.py", "shared"),
            ("frontend/shared/lib.py", "shared"),
            ("engines/random-engine-v2/engine.py", "engines/random-engine"),
            ("engines/lab-engine/engine.py", "engines/random-engine"),
            ("engines", "engines/random-engine"),
        ],
    )
    def test_a_path_outside_the_directory(self, path: str, directory: str) -> None:
        assert place_in(path, directory) is None


class TestInHarness:
    @pytest.mark.parametrize(
        "path",
        [
            "sprt-runner/src/sprt_runner/sprt.py",
            "shared/README.md",
            "lab/lab.toml",
            "engines.json",
            "uv.toml",
            # Spelt another way, each is checked out into the harness on a Mac.
            "Sprt-Runner/src/sprt_runner/sprt.py",
            "Shared/__init__.py",
            f"{LONG_S}hared/__init__.py",
            "LAB/lab.toml",
            "Engines.json",
            f"engine{LONG_S}.json",
            "UV.toml",
            f"sha{ZWNJ}red/__init__.py",
        ],
    )
    def test_a_harness_path_however_it_is_spelt(self, path: str) -> None:
        assert in_harness(path)

    @pytest.mark.parametrize(
        "path",
        [
            "frontend/app.tsx",
            "engines/lab-engine/engine.py",
            "books/test.epd",
            "labs/notes.md",
            "engines.json.bak",
            "\uff53hared/lib.py",
        ],
    )
    def test_a_path_outside_the_harness(self, path: str) -> None:
        assert not in_harness(path)
