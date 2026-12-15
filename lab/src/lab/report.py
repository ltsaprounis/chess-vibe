"""``lab report``: the ledger summed up, in plain text.

It sums up the ledger on lab/main: attempts by verdict and reason, the
acceptance rate, each attempt's SPRTs, the milestones and the Elo that froze
them, the latest anchor run's Elo against each opponent, and machine hours.
Machine hours are wall-clock hours from each command's start to its record,
since the lab runs one command at a time and each keeps the machine busy.

It ends with warnings about what could make those results mislead: lab/main
or ``refs/lab/recorded`` as a symbolic ref; lab/main holding more than the
engine and its ledger, a tip the lab didn't make, or one that isn't the
lab's last record; a ``refs/lab/rejected/<id>`` the ledger hasn't reached; a
record a command left in ``refs/lab/pending``, not yet on lab/main; an
engine in the checkout that has never been on lab/main; the harness, the book
or the config changing between two entries; and random-engine, or the uv
settings above its directory but the root's uv.toml, changing between two
anchor runs that scored games against it.

The layout is fixed, so the researcher agent can read it as reliably as a
person.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from itertools import pairwise

from lab.config import DEFAULT_CONFIG_PATH
from lab.elo import describe_elo
from lab.git import Repo
from lab.layout import (
    DOCS_SUFFIX,
    ENGINE_DIR,
    HARNESS_PATHS,
    LAB_MAIN_BRANCH,
    RANDOM_ENGINE_DIR,
    RANDOM_ENGINE_ID,
    RANDOM_ENGINE_UV_SETTINGS,
    RECORDED_REF,
    REJECTED_PREFIX,
    SOURCE_DIR,
    TESTS_DIR,
    fold,
    place_in,
)
from lab.ledger import (
    LEDGER_PATH,
    AnchorEntry,
    AttemptEntry,
    Ledger,
    MatchRecord,
    StageRecord,
)
from lab.pending import last_record, look_at_pending, moved_onto_pending, pending_warning
from lab.preflight import (
    lab_main_extras,
    lab_tip_problem,
    list_paths,
    read_ledger,
    recorded_problem,
    rejected_ahead_problem,
    require_lab_main,
    symbolic_lab_ref,
)

VERDICTS = ("accepted", "rejected", "failed")
SECONDS_PER_HOUR = 3600.0


def _breakdown(attempts: list[AttemptEntry], verdict: str) -> str:
    counts = Counter(reason for a in attempts if a.verdict == verdict for reason in a.reasons)
    if not counts:
        return ""
    return "  (" + ", ".join(f"{reason} {counts[reason]}" for reason in sorted(counts)) + ")"


def _counts(attempts: list[AttemptEntry]) -> list[str]:
    lines = [f"Attempts: {len(attempts)}"]
    for verdict in VERDICTS:
        count = sum(1 for a in attempts if a.verdict == verdict)
        lines.append(f"  {verdict:<8}  {count}{_breakdown(attempts, verdict)}")
    accepted = sum(1 for a in attempts if a.verdict == "accepted")
    if attempts:
        rate = f"{100 * accepted / len(attempts):.0f}% ({accepted} of {len(attempts)})"
    else:
        rate = "n/a"
    lines.append(f"Acceptance rate: {rate}")
    return lines


def _stage(stage: StageRecord) -> str:
    tally = f"W {stage.wins} L {stage.losses} D {stage.draws}"
    if stage.result is None:
        return f"  {stage.name:<7}  no result after {stage.games} games, {tally}"
    elo = describe_elo(
        stage.wins, stage.losses, stage.draws, stage.elo, stage.elo_lower, stage.elo_upper
    )
    return f"  {stage.name:<7}  {stage.result} after {stage.games} games, {tally}, Elo {elo}"


def _attempts(attempts: list[AttemptEntry]) -> list[str]:
    lines: list[str] = []
    for entry in attempts:
        reasons = f" ({', '.join(entry.reasons)})" if entry.reasons else ""
        lines.append(f"Attempt {entry.id}, {entry.verdict}{reasons}: {entry.hypothesis}")
        lines.extend(_stage(stage) for stage in entry.stages)
    return lines


def _milestones(anchors: list[AnchorEntry]) -> list[str]:
    frozen = [a for a in anchors if a.milestone is not None]
    if not frozen:
        return ["Milestones: none yet"]
    lines = ["Milestones:"]
    for entry in frozen:
        previous = entry.matches[-1]
        elo = describe_elo(
            previous.wins,
            previous.losses,
            previous.draws,
            previous.elo,
            previous.elo_lower,
            previous.elo_upper,
        )
        lines.append(
            f"  {entry.milestone}  {entry.version[:12]}  frozen by anchor run {entry.id}, "
            f"against {entry.previous}: {elo}"
        )
    return lines


def describe_match(match: MatchRecord) -> str:
    """An anchor match's tally and Elo, or that it has no result, and why it wasn't clean.

    Args:
        match: The match.

    Returns:
        Its result on one line, such as ``W 19 L 0 D 1, Elo +636.0 [+390.0, +inf]``.
    """
    tally = f"W {match.wins} L {match.losses} D {match.draws}"
    reasons = f"  ({', '.join(match.reasons)})" if match.reasons else ""
    if match.outcome == "fail":
        return f"no result after {match.games} games, {tally}{reasons}"
    elo = describe_elo(
        match.wins, match.losses, match.draws, match.elo, match.elo_lower, match.elo_upper
    )
    return f"{tally}, Elo {elo}{reasons}"


def _latest_anchor(anchors: list[AnchorEntry]) -> list[str]:
    if not anchors:
        return ["Latest anchor run: none yet"]
    entry = anchors[-1]
    if entry.milestone is not None:
        result = f"milestone {entry.milestone}"
    else:
        result = f"{entry.outcome} ({', '.join(entry.reasons)})"
    lines = [f"Latest anchor run, {entry.id}: {LAB_MAIN_BRANCH} at {entry.version[:12]}, {result}"]
    width = max((len(m.opponent) for m in entry.matches), default=0)
    lines.extend(f"  {m.opponent:<{width}}  {describe_match(m)}" for m in entry.matches)
    return lines


def _hours(attempts: list[AttemptEntry], anchors: list[AnchorEntry]) -> str:
    in_attempts = sum(a.duration_s for a in attempts) / SECONDS_PER_HOUR
    in_anchors = sum(a.duration_s for a in anchors) / SECONDS_PER_HOUR
    return (
        f"Machine hours: {in_attempts + in_anchors:.1f} "
        f"(attempts {in_attempts:.1f}, anchor runs {in_anchors:.1f})"
    )


def _warnings_section(warnings: Sequence[str]) -> list[str]:
    if not warnings:
        return ["Warnings: none"]
    return ["Warnings:", *(f"  - {warning}" for warning in warnings)]


def render_report(ledger: Ledger, tip: str, warnings: Sequence[str]) -> str:
    """Sum up a ledger.

    Args:
        ledger: The ledger.
        tip: The commit it was read from.
        warnings: What could make its results mislead, one sentence each.

    Returns:
        The report, ending with a newline.
    """
    attempts = [e for e in ledger.entries if isinstance(e, AttemptEntry)]
    anchors = [e for e in ledger.entries if isinstance(e, AnchorEntry)]
    count = len(ledger.entries)
    entries = f"{count} ledger entries" if count else "no ledger entries yet"
    sections = [
        [f"{LAB_MAIN_BRANCH} at {tip[:12]}: {entries}"],
        _counts(attempts),
        _attempts(attempts),
        _milestones(anchors),
        _latest_anchor(anchors),
        [_hours(attempts, anchors)],
        _warnings_section(warnings),
    ]
    return "\n\n".join("\n".join(lines) for lines in sections if lines) + "\n"


def _and(items: Sequence[str]) -> str:
    """Join for a sentence: "a", "a and b", "a, b and c"."""
    if len(items) == 1:
        return items[0]
    return ", ".join(items[:-1]) + f" and {items[-1]}"


def _unaccepted_engine(git: Repo, tip: str, ledger: Ledger) -> str | None:
    """A warning if the checkout's engine has never been on lab/main.

    A tree the lab tested and didn't accept still counts: main is then
    running engine code the lab rejected, or never finished testing. Such a
    tree can't be attempted again, so the warning says so instead of
    suggesting it.
    """
    head = git.head()
    engine = None if head is None else git.tree(head, ENGINE_DIR)
    if engine is None:
        return None
    if engine in git.trees_in_history(tip, ENGINE_DIR):
        return None
    unseen = (
        f"The checkout's {ENGINE_DIR}/ (tree {engine[:12]}) has never been on {LAB_MAIN_BRANCH}"
    )
    tested = ledger.attempt_for_tree(engine)
    if tested is not None:
        return (
            f"{unseen}: attempt {tested.id} tested the same code, with the verdict "
            f"{tested.verdict}, so it can't be attempted again as it is."
        )
    return (
        f"{unseen}, so the lab hasn't accepted it. To bring a change made there into the "
        "lab, make it a candidate for `lab attempt`."
    )


def _counts_inside(inside: str) -> bool:
    """Whether a path inside a harness directory, or random-engine's, counts as a change.

    ``inside`` is the path below that directory, or empty when git lists the
    directory, or a harness file, as one path. Each counts but the tests and
    docs that no command runs or reads: anything under the directory's
    top-level tests/, and the .md files not under its top-level src/. The
    comment above :data:`lab.layout.TESTS_DIR` says why. Only tests/ and .md
    spelt as they are leave a path out, while src/ spelt another way that a
    Mac takes for it (see :func:`lab.layout.fold`) is src/.
    """
    if inside.startswith(f"{TESTS_DIR}/"):
        return False
    return fold(inside.partition("/")[0]) == SOURCE_DIR or not inside.endswith(DOCS_SUFFIX)


def _counts_in(path: str, directory: str) -> bool:
    """Whether a path git listed counts as a change of ``directory``, a harness path or not.

    A path that spells the directory another way, which a Mac checks out
    into it (see :func:`lab.layout.place_in`), counts whatever it holds, its
    tests and docs too, since the lab can't tell what it's checked out over.
    Under the directory's own name, :func:`_counts_inside` decides.
    """
    place = place_in(path, directory)
    if place is None:
        return False
    return not place.exact or _counts_inside(place.inside)


def _counts_as_harness(path: str) -> bool:
    """Whether a path git listed counts as a harness change.

    Each path in the harness counts, however it spells a harness path (see
    :func:`_counts_in`), but lab/lab.toml, the default config, as each entry
    records the SHA-256 of the config file it ran with, and the tests and
    docs :func:`_counts_inside` leaves out of each harness directory.
    """
    if path == DEFAULT_CONFIG_PATH.as_posix():
        return False
    return any(_counts_in(path, harness) for harness in HARNESS_PATHS)


def _harness_changed(git: Repo, old: str, new: str) -> bool:
    """Whether two harness commits differ in a path that counts.

    A commit missing from the repository counts as a change: the report
    can't tell, so it says so. A git failure isn't taken for one, since the
    warning would be false if nothing that counts had changed.
    """
    if git.commit(old) is None or git.commit(new) is None:
        return True
    return any(_counts_as_harness(path) for path in git.changed_paths(old, new))


def _judging_changes(git: Repo, ledger: Ledger) -> list[str]:
    """A warning for each pair of entries the harness, the book or the config changed between.

    Two harness commits count as the same harness unless they differ in a
    path that counts (see :func:`_counts_as_harness`), so commits elsewhere
    on main don't count, and nor do commits that change only the harness's
    tests or docs. A harness commit missing from the repository counts as a
    change.
    """
    found: list[str] = []
    for before, after in pairwise(ledger.entries):
        changed: list[str] = []
        if before.harness != after.harness and _harness_changed(git, before.harness, after.harness):
            changed.append("the harness")
        if before.book_sha256 != after.book_sha256:
            changed.append("the book")
        if before.config_sha256 != after.config_sha256:
            changed.append("the config")
        if changed:
            what = _and(changed)
            found.append(
                f"{what[0].upper()}{what[1:]} changed between entry {before.id} and entry "
                f"{after.id}, so results on either side weren't judged the same way."
            )
    return found


def _counts_as_random_engine(path: str) -> bool:
    """Whether a path git listed counts as a change to random-engine.

    As for the harness, each path in its directory counts but the tests and
    docs :func:`_counts_inside` leaves out, and a path that spells its
    directory another way counts whatever it holds (see :func:`_counts_in`).
    So does a path at or under the uv settings above its directory, the
    root's uv.toml aside, however a Mac spells it, as uv can read them when
    it builds random-engine (see :data:`lab.layout.RANDOM_ENGINE_UV_SETTINGS`).
    """
    if _counts_in(path, RANDOM_ENGINE_DIR):
        return True
    return any(place_in(path, settings) is not None for settings in RANDOM_ENGINE_UV_SETTINGS)


def _random_engine_changed(git: Repo, old: str, new: str) -> bool:
    """Whether random-engine differs between two harness commits in a path that counts.

    :func:`_counts_as_random_engine` says which paths count. Unlike for the
    harness, a commit missing from the repository doesn't count: the report
    can't tell, and
    :func:`_random_engine_changes` says why the harness warning covers it. A
    git failure isn't taken for a change.
    """
    if git.commit(old) is None or git.commit(new) is None:
        return False
    return any(_counts_as_random_engine(path) for path in git.changed_paths(old, new))


def _random_engine_changes(git: Repo, ledger: Ledger) -> list[str]:
    """A warning for each pair of anchor runs in turn that random-engine changed between.

    Each anchor run plays random-engine first, built at its harness commit,
    but random-engine isn't part of the harness, and nor are the uv settings
    above its directory, the root's uv.toml aside, so the harness warning
    misses a change to them alone. The warning names the two anchor runs
    that scored games against it on either side of the change. Attempts don't play it, and an anchor
    run recorded without its matches, or whose match against it scored no
    games, as when random-engine didn't build, has nothing against it to
    compare.

    A harness commit missing from the repository gives no warning here. The
    two runs' harness commits differ, so the harness warning names two
    entries from the first run to the second, one of them at the missing
    commit, and says results on either side weren't judged the same way.
    """
    scored = [
        entry
        for entry in ledger.entries
        if isinstance(entry, AnchorEntry)
        and any(m.opponent == RANDOM_ENGINE_ID and m.games > 0 for m in entry.matches)
    ]
    return [
        f"{RANDOM_ENGINE_ID} changed between anchor run {before.id} and anchor run "
        f"{after.id}, so results against it on either side may not be comparable."
        for before, after in pairwise(scored)
        if before.harness != after.harness
        and _random_engine_changed(git, before.harness, after.harness)
    ]


def _rejected_ahead(git: Repo, tip: str, ledger: Ledger) -> str | None:
    """A warning for rejected refs the ledger hasn't reached, but a waiting attempt's own.

    An attempt writes its ``refs/lab/rejected/<id>`` with refs/lab/pending,
    so while it runs, or waits to be recorded, its ref is ahead of the ledger.
    """
    recorded = git.ref(RECORDED_REF)
    last = None if recorded is None else last_record(git, tip, recorded)
    waiting = None if last is None else look_at_pending(git, last)
    allowed = (
        [f"{REJECTED_PREFIX}{waiting.entry.id}"]
        if waiting is not None
        and waiting.problem is None
        and isinstance(waiting.entry, AttemptEntry)
        else []
    )
    problem = rejected_ahead_problem(git, ledger, allowed)
    if problem is None:
        return None
    return (
        f"{problem}: most likely {LAB_MAIN_BRANCH} and {RECORDED_REF} were both moved back past "
        "that attempt's record. lab attempt and lab anchor refuse it."
    )


def warnings(git: Repo, tip: str, ledger: Ledger) -> list[str]:
    """What could make the results on lab/main mislead, one sentence each.

    Args:
        git: The repository.
        tip: lab/main's tip.
        ledger: The ledger at ``tip``.

    Returns:
        The warnings, or none.
    """
    found: list[str] = []
    symbolic = symbolic_lab_ref(git)
    if symbolic is not None:
        found.append(f"{symbolic}. lab attempt and lab anchor refuse it.")
    extras = lab_main_extras(git, tip)
    if extras:
        found.append(
            f"{LAB_MAIN_BRANCH} holds files besides {ENGINE_DIR}/ and {LEDGER_PATH}: "
            f"{list_paths(extras)}. lab attempt and lab anchor refuse it."
        )
    ahead = _rejected_ahead(git, tip, ledger)
    if ahead is not None:
        found.append(ahead)
    moved = recorded_problem(git, tip)
    # Moved by hand onto refs/lab/pending's record, which the next command
    # finishes recording, as the pending warning below says.
    onto_pending = moved_onto_pending(git, tip)
    if moved is not None and not onto_pending:
        found.append(f"{moved}. lab attempt and lab anchor refuse it.")
    problem = None if moved is not None else lab_tip_problem(git, tip, ledger)
    if problem is not None:
        found.append(
            f"{LAB_MAIN_BRANCH}'s tip, {tip[:12]}, isn't a commit the lab made: {problem}. "
            "lab attempt and lab anchor refuse it."
        )
    pending = pending_warning(git, tip)
    if pending is not None:
        found.append(pending)
    unaccepted = _unaccepted_engine(git, tip, ledger)
    if unaccepted is not None:
        found.append(unaccepted)
    found.extend(_judging_changes(git, ledger))
    found.extend(_random_engine_changes(git, ledger))
    return found


def report_text(git: Repo) -> str:
    """Read the ledger on lab/main and sum it up, with its warnings.

    Raises:
        Refused: If lab/main doesn't exist, or its ledger can't be read.
    """
    tip = require_lab_main(git)
    ledger = read_ledger(git, tip)
    return render_report(ledger, tip, warnings(git, tip, ledger))
