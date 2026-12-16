"""The folders a run has, as the loop lays them out, for the tests to point the guard at."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

CANDIDATE_HEAD = "ref: refs/heads/lab/quiescence"


@dataclass(frozen=True)
class Layout:
    """A run's checkout, and the candidate worktree inside it.

    Attributes:
        run: The checkout the run works from.
        worktree: The candidate's worktree.
        engine: The engine's folder in it, where the researcher works.
    """

    run: Path
    worktree: Path
    engine: Path


def lay_out(folder: Path, head: str = CANDIDATE_HEAD) -> Layout:
    """Make a run's checkout in ``folder``, with a candidate worktree whose HEAD holds ``head``."""
    run = folder / "run"
    git_dir = run / ".git" / "worktrees" / "candidate"
    git_dir.mkdir(parents=True)
    (git_dir / "HEAD").write_text(f"{head}\n")
    worktree = run / ".worktrees" / "candidate"
    engine = worktree / "engines" / "lab-engine"
    (engine / "src" / "lab_engine").mkdir(parents=True)
    (engine / "src" / "lab_engine" / "search.py").touch()
    (worktree / ".git").write_text(f"gitdir: {git_dir}\n")
    return Layout(run, worktree, engine)
