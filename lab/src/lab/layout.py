"""Names in the repository that the lab relies on."""

from __future__ import annotations

# The engine the lab improves, as engines.json registers it, and its directory.
# A candidate may change nothing outside that directory.
ENGINE_ID = "lab-engine"
ENGINE_DIR = "engines/lab-engine"

# The engine every anchor run plays first, the floor any version must clear,
# and its directory. Each run builds it at the run's harness commit, so no
# copy of it in the working tree reaches a build, and it isn't part of the
# harness. `lab report` compares its directory between consecutive anchor
# runs that scored games against it instead.
RANDOM_ENGINE_ID = "random-engine"
RANDOM_ENGINE_DIR = "engines/random-engine"

# uv's config, which says which Python every venv is built on.
UV_CONFIG = "uv.toml"

# The harness: what plays, scores and judges the games, from the working
# tree: the runner, the shared library, the lab itself, its config included,
# and the build settings every engine is built with, lab/main's versions
# included: the engine registry and uv's config. It must be clean while the
# lab runs, docs and tests included, and its commit is recorded.
HARNESS_DIRS = ("sprt-runner", "shared", "lab")
HARNESS_FILES = ("engines.json", UV_CONFIG)
HARNESS_PATHS = (*HARNESS_DIRS, *HARNESS_FILES)

# What `lab report` leaves out when it compares the harness commits of two
# entries, as no command runs or reads it: in each harness directory, and in
# random-engine's, the tests, under its top-level tests/, and the docs, the
# .md files outside its src/. Anything else counts, code that judges nothing
# included, as a list of what a command reads could miss something, and then
# two entries judged by different code would be compared without a warning,
# which costs more than a needless one. lab/lab.toml, the default
# config, doesn't count either: each entry records the SHA-256 of the config
# file it ran with.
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
