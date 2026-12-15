"""Names in the repository that the lab relies on, and where a Mac puts a path."""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass

# The engine the lab improves, as engines.json registers it, and its directory.
# A candidate may change nothing outside that directory.
ENGINE_ID = "lab-engine"
ENGINE_DIR = "engines/lab-engine"

# The engine every anchor run plays first, the floor any version must clear,
# and its directory. Each run builds it at the run's harness commit, so no
# copy of it in the working tree reaches a build, and it isn't part of the
# harness. `lab report` compares its directory, and the uv settings above it
# that aren't the harness's (see RANDOM_ENGINE_UV_SETTINGS), between
# consecutive anchor runs that scored games against it instead.
RANDOM_ENGINE_ID = "random-engine"
RANDOM_ENGINE_DIR = "engines/random-engine"

# uv's config, which says which Python every venv is built on.
UV_CONFIG = "uv.toml"

# The harness: what plays, scores and judges the games, from the working
# tree: the runner, the shared library, the lab itself, its config included,
# and the build settings every engine is built with, lab/main's versions
# included: the engine registry and uv's config. It must be clean while the
# lab runs, docs and tests included, and its commit is recorded. A path
# committed under one of these spelt another way, such as Shared/__init__.py,
# is the harness's too: a Mac checks it out into shared/ (see in_harness).
HARNESS_DIRS = ("sprt-runner", "shared", "lab")
HARNESS_FILES = ("engines.json", UV_CONFIG)
HARNESS_PATHS = (*HARNESS_DIRS, *HARNESS_FILES)

# The files above random-engine's directory that uv can read for the settings
# and the Python it builds random-engine with, but the root's uv.toml, which
# is the harness's. While random-engine is a uv workspace of its own, as it
# is, a uv.toml, or a pyproject.toml with a [tool.uv] table, in engines/ comes
# before the root's uv.toml and replaces it whole, so even an empty one can
# change the Python. A pyproject.toml there or at the root whose
# [tool.uv.workspace] takes random-engine in moves its workspace's root up to
# that directory, where uv then starts looking for settings, and has uv pick
# the Python by the nearest .python-version or .python-versions from
# random-engine's directory up to it. `lab report` counts a change at or
# under any of them as a change to random-engine, however a Mac spells it.
RANDOM_ENGINE_UV_SETTINGS = (
    "engines/uv.toml",
    "engines/pyproject.toml",
    "engines/.python-version",
    "engines/.python-versions",
    "pyproject.toml",
    ".python-version",
    ".python-versions",
)

# What `lab report` leaves out when it compares the harness commits of two
# entries, as no command runs or reads it: in each harness directory, and in
# random-engine's, the tests, under its top-level tests/, and the docs, the
# .md files outside its src/. Anything else counts, code that judges nothing
# included, as a list of what a command reads could miss something, and then
# two entries judged by different code would be compared without a warning,
# which costs more than a needless one. lab/lab.toml, the default
# config, doesn't count either: each entry records the SHA-256 of the config
# file it ran with. Only tests/ and .md spelt as they are here leave a path
# out, and a path under the directory spelt another way counts whatever it
# holds, as the lab can't tell what a Mac checks it out over.
TESTS_DIR = "tests"
SOURCE_DIR = "src"
DOCS_SUFFIX = ".md"

# The branch of accepted engine changes, which carries the ledger. It holds
# the engine and the ledger and nothing else, and only `lab init` creates it.
# It's local: the lab never pushes.
LAB_MAIN = "refs/heads/lab/main"
LAB_MAIN_BRANCH = "lab/main"

# Where a candidate that wasn't accepted is kept, by its attempt's id.
REJECTED_PREFIX = "refs/lab/rejected/"

# The newest commit the lab recorded on lab/main, moved in the same transaction
# as lab/main every time. lab/main must be exactly there: a lab/main moved by
# hand, back past a record or forward onto a commit the lab didn't make, is
# refused until it's put back. The one exception is lab/main moved by hand onto
# the record refs/lab/pending holds, which the next command finishes recording.
# This ref moved back alone is refused too, until it's moved forward again.
RECORDED_REF = "refs/lab/recorded"

# Where an attempt or anchor run keeps, from its first run until it records
# how it ended, the commit that records it as failed instead: if the lab is
# killed or crashes first, the next command records it from there.
PENDING_REF = "refs/lab/pending"

# Where the runner checks out each ENGINE:COMMIT it builds: a new directory
# of the run's own under ``.worktrees`` at the repository root, which it
# removes when the run ends. It never uses or touches anything else there.
RUNNER_WORKTREES = ".worktrees"


# The invisible characters HFS+, the Mac's file system before APFS, skips in
# a name, as git's own check for names that open .git lists them: the zero
# width non-joiner and joiner, the directional marks, embeddings and
# overrides, the deprecated format characters and the byte order mark.
_HFS_SKIPPED = frozenset(
    map(chr, (*range(0x200C, 0x2010), *range(0x202A, 0x202F), *range(0x206A, 0x2070), 0xFEFF))
)


def fold(name: str) -> str:
    """A name as a Mac's file systems compare it, where letter case doesn't matter.

    APFS takes two names for one when they're the same in Unicode's canonical
    decomposition, case-folded, so ``Shared``, and ``shared`` spelt with a
    long s (U+017F) in place of its s, both open ``shared``. HFS+ also skips
    the invisible characters above, wherever they are in a name. git tells
    names apart byte for byte, so it can commit ``Shared/__init__.py``
    beside ``shared/``, and a Mac then checks it out into ``shared/``.
    """
    shown = "".join(c for c in name if c not in _HFS_SKIPPED)
    return unicodedata.normalize("NFD", shown).casefold()


@dataclass(frozen=True)
class Place:
    """Where a path is below a directory, as a Mac's file systems see it.

    Attributes:
        inside: The rest of the path below the directory, or empty for the
            directory itself.
        exact: Whether the path spells the directory as the lab does, byte
            for byte, rather than another way a Mac takes for it (see
            :func:`fold`).
    """

    inside: str
    exact: bool


def place_in(path: str, directory: str) -> Place | None:
    """Where ``path``, from the repository root, is below ``directory`` on a Mac, or None.

    Each of the directory's components is compared as a Mac's file systems
    compare names (see :func:`fold`), so ``Shared/__init__.py`` is in
    ``shared``, as a Mac checks it out there.
    """
    parts = path.split("/")
    names = directory.split("/")
    if [fold(part) for part in parts[: len(names)]] != [fold(name) for name in names]:
        return None
    return Place("/".join(parts[len(names) :]), parts[: len(names)] == names)


def in_harness(path: str) -> bool:
    """Whether a path from the repository root is at or under a harness path on a Mac.

    However it spells it: a Mac checks ``Shared/__init__.py`` out into
    ``shared/``, and the same path spelt with a long s (U+017F) in place of
    the s too, or, on HFS+, with an invisible character in it (see
    :func:`fold`).
    """
    return any(place_in(path, harness) is not None for harness in HARNESS_PATHS)
