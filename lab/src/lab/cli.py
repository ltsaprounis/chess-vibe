"""The ``lab`` command line: ``lab init``, ``attempt``, ``anchor``, ``report`` and ``log``.

Built with typer, with its rich formatting and pretty tracebacks turned off,
so every line is plain and stable for the session that runs the loop.

``lab init``, ``lab attempt`` and ``lab anchor`` print exactly one line on
stdout: a JSON object with the outcome, the check that refused if one did, a
message, and the ledger entry recorded (or the one that couldn't be; none for
``lab init``). Progress goes to stderr. The exit code says what happened (see
:mod:`lab.outcome`): 0 lab/main created, accepted or a new milestone, 2 bad
flags, 3 refused, 4 rejected or flagged, 5 failed, and 1 only for a crash of
the lab itself. ``lab report`` and ``lab log`` print their text, or a
refusal's JSON line with exit code 3.

SIGTERM, SIGINT and SIGHUP stop ``lab attempt`` and ``lab anchor`` cleanly:
the runner is stopped, and an attempt that had reached the SPRT, or an anchor
run that had started a match, is recorded as failed. A signal the command
started ignoring stays ignored, as SIGHUP does under nohup and SIGINT does
for a script's background job. If the lab dies instead, the next command
records it (see :mod:`lab.pending`). Any runner or check the lab left
running holds the lab's lock until it exits, so until then the next command
is refused (see :mod:`lab.lock`). ``lab init`` holds those signals from its
dry runs until lab/main is written: one before the write stops it, and one
during the write lets the write finish first.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import signal
import sys
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, NoReturn

import typer

from lab.anchor import run_anchor
from lab.attempt import AttemptRequest, run_attempt
from lab.config import (
    DEFAULT_CONFIG_PATH,
    ConfigError,
    CorrectnessSettings,
    parse_config,
    read_config,
)
from lab.correctness import CorrectnessResult, check_correctness
from lab.git import Git, GitError, Repo
from lab.init import run_init
from lab.lock import HeldLock, exclusive
from lab.log import log_text
from lab.outcome import Outcome
from lab.refusal import Refused
from lab.report import report_text
from lab.runs import RunnerDriver
from lab.services import Lab

logger = logging.getLogger(__name__)

app = typer.Typer(
    name="lab",
    help=(
        "Test lab-engine candidates through the SPRT runner, and keep the ledger. "
        "Exit codes: 0 lab/main created, accepted or a new milestone, 2 bad flags, 3 refused, "
        "4 rejected or flagged, 5 failed, 1 a crash of the lab itself."
    ),
    add_completion=False,
    no_args_is_help=True,
    rich_markup_mode=None,
    pretty_exceptions_enable=False,
)

Command = Callable[[Lab, asyncio.Event], Awaitable[Outcome]]


@dataclass(frozen=True)
class Session:
    """What a command runs with, and where its lock lives.

    Attributes:
        lab: The repository, config, runner and clock, set up with the lock
            held, since the runner and step 4's commands hold it too.
        lock_dir: The repository's git directory, shared by its worktrees.
    """

    lab: Callable[[HeldLock], Lab]
    lock_dir: Path


def open_repo(path: Path) -> Repo:
    """Git in the repository at ``path``, which must be its top-level directory.

    It's compared as a directory, not as a spelling: on a case-insensitive
    filesystem, git spells the top-level directory in its case on disk,
    which ``--repo`` needn't match. The lab goes on with git's spelling.

    Raises:
        Refused: If it isn't.
    """
    resolved = path.resolve()
    if not resolved.is_dir():
        raise Refused("repo", f"--repo {path} isn't a directory")
    try:
        top = Git(resolved).toplevel()
    except GitError as e:
        raise Refused("repo", f"--repo {path} isn't in a git repository: {e}") from e
    try:
        same = top.samefile(resolved)
    except OSError as e:
        raise Refused(
            "repo",
            f"--repo {path}: git names the top-level directory {top}, which can't be read: {e}",
        ) from e
    if not same:
        raise Refused(
            "repo", f"--repo must be the repository's top-level directory, {top}, not {path}"
        )
    return Git(top)


def open_session(repo_path: Path, config_path: Path | None) -> Session:
    """Set up a command for the repository at ``repo_path``.

    Raises:
        Refused: If the repository or the config isn't usable.
    """
    git = open_repo(repo_path)
    assert isinstance(git, Git)
    repo = git.repo
    path = config_path or repo / DEFAULT_CONFIG_PATH
    try:
        data = read_config(path)
        config = parse_config(data, path)
    except ConfigError as e:
        raise Refused("config", str(e)) from e
    config_sha256 = hashlib.sha256(data).hexdigest()

    def lab(held: HeldLock) -> Lab:
        async def check(
            candidate: str, settings: CorrectnessSettings, stop: asyncio.Event
        ) -> CorrectnessResult:
            return await check_correctness(git, candidate, settings, stop, lock=held)

        return Lab(
            repo=repo,
            git=git,
            config=config,
            runner=RunnerDriver(repo, lock=held),
            check=check,
            config_sha256=config_sha256,
        )

    return Session(lab, git.common_dir())


async def with_signals(work: Callable[[asyncio.Event], Awaitable[Outcome]]) -> Outcome:
    """Run ``work`` with SIGTERM, SIGINT and SIGHUP setting its stop request.

    A signal ignored at the start stays ignored, as SIGHUP is under nohup and
    SIGINT is for a script's background job, and the runner inherits that.
    """
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    handled = [
        sig
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
        if signal.getsignal(sig) != signal.SIG_IGN
    ]

    def on_signal(sig: signal.Signals) -> None:
        logger.warning("Received %s: stopping", sig.name)
        stop.set()

    for sig in handled:
        loop.add_signal_handler(sig, on_signal, sig)
    try:
        return await work(stop)
    finally:
        for sig in handled:
            loop.remove_signal_handler(sig)


def _run(repo: Path, config: Path | None, command: Command) -> Outcome:
    try:
        session = open_session(repo, config)
        with exclusive(session.lock_dir) as held:
            lab = session.lab(held)
            return asyncio.run(with_signals(lambda stop: command(lab, stop)))
    except Refused as e:
        return Outcome("refused", e.message, e.check)


def _finish(outcome: Outcome) -> NoReturn:
    typer.echo(outcome.to_json())
    raise typer.Exit(outcome.exit_code)


def _print(repo: Path, write: Callable[[Repo], str]) -> None:
    """Print what ``write`` makes of the repository, or the JSON line of its refusal."""
    try:
        text = write(open_repo(repo))
    except Refused as e:
        _finish(Outcome("refused", e.message, e.check))
    typer.echo(text, nl=False)


def _hypothesis(value: str) -> str:
    if not value.strip():
        raise typer.BadParameter("must say what the change is meant to do")
    # Python decodes bytes in argv that aren't UTF-8 as lone surrogates, which
    # the ledger's JSON can't hold.
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise typer.BadParameter("isn't valid UTF-8 text") from None
    return value.strip()


RepoOption = Annotated[
    Path,
    typer.Option("--repo", help="The repository's top-level directory.", show_default=False),
]
ConfigOption = Annotated[
    Path | None,
    typer.Option("--config", help="The config file. Default: <repo>/lab/lab.toml."),
]


@app.command()
def init(
    repo: RepoOption,
    source: Annotated[
        str,
        typer.Option("--from", help="The commit whose engines/lab-engine/ lab/main starts from."),
    ] = "HEAD",
) -> None:
    """Start lab/main as a commit with no parent that holds only engines/lab-engine/.

    The engine comes from --from, the checkout's HEAD by default. lab/main
    then holds the engine and its ledger, and nothing else: the lab builds
    every version with the checkout's engines.json. It refuses if lab/main
    exists, touches no checkout, and pushes nothing.
    """
    try:
        outcome = run_init(open_repo(repo), source)
    except Refused as e:
        outcome = Outcome("refused", e.message, e.check)
    _finish(outcome)


@app.command()
def attempt(
    repo: RepoOption,
    base: Annotated[
        str, typer.Option("--base", help="lab/main's tip, which the candidate builds on.")
    ],
    candidate: Annotated[
        str,
        typer.Option(
            "--candidate", help="One commit on --base that changes only engines/lab-engine/."
        ),
    ],
    hypothesis: Annotated[
        str,
        typer.Option("--hypothesis", help="What the change is meant to do.", callback=_hypothesis),
    ],
    config: ConfigOption = None,
) -> None:
    """Test a candidate: scope, no retries, harness, correctness, fast SPRT, confirmation SPRT.

    Accepted, it advances lab/main. Otherwise it's kept under
    refs/lab/rejected/<id>. Either way, once it reaches the SPRT, the attempt
    is recorded in the ledger on lab/main.
    """
    request = AttemptRequest(hypothesis=hypothesis, base=base, candidate=candidate)
    _finish(_run(repo, config, lambda lab, stop: run_attempt(lab, request, stop)))


@app.command()
def anchor(repo: RepoOption, config: ConfigOption = None) -> None:
    """Play lab/main's tip against random-engine and every milestone, in fixed-length matches.

    If every game was clean and it's clearly stronger than the newest
    milestone, it becomes the next one; otherwise it's flagged. Either way the
    run is recorded in the ledger on lab/main.
    """
    _finish(_run(repo, config, run_anchor))


@app.command()
def report(repo: RepoOption) -> None:
    """Sum up the ledger: attempts, acceptance rate, Elo against the milestones, machine hours."""
    _print(repo, report_text)


@app.command()
def log(repo: RepoOption) -> None:
    """Write up every entry in the ledger in Markdown: what was tried, why, and how it ended."""
    _print(repo, log_text)


def main() -> None:
    """Run the command line, with progress logged to stderr."""
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("lab: %(message)s"))
    root = logging.getLogger("lab")
    root.addHandler(handler)
    root.setLevel(logging.INFO)
    app()
