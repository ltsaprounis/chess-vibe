# Lab

The keep-or-reject half of the autoresearch loop: `lab init`, `lab attempt`,
`lab anchor`, `lab report` and `lab log`. The researcher agent proposes
changes to `engines/lab-engine/`; this CLI tests each one through the SPRT
runner and decides its fate, so the agent never judges its own results.
[RESEARCH.md](RESEARCH.md) has the rules for those changes, and how to run the
loop.

It drives the runner only as a CLI subprocess, with the runner's own
interpreter, `sprt-runner/.venv/bin/python -I -m sprt_runner run`, from the
repository root, and reads the runner's JSON lines. `-m` alone would put that
root first on the runner's import path, ahead of what the runner's venv
installs, and a `PYTHONPATH` holding `.` or an empty entry would put it back.
A module there named like one the runner imports could then run in its place:
a `sprt_runner.py` or `sprt_runner/__init__.py`, which the lab's harness
checks don't look for, or a `shared/__init__.py` that git ignores, which they
can't see. `-I` stops both: the runner's interpreter ignores `PYTHON*`
variables, `PYTHONPATH` included, and doesn't put the root on its path. Those
variables stay in the environment that the engines and builds it starts
inherit. The lab never imports the runner or any engine.

## Running it

`make setup` builds its venv with the other components. Then:

```bash
lab/.venv/bin/lab init --repo "$PWD"
lab/.venv/bin/lab attempt --repo "$PWD" --base <lab/main's tip> --candidate <commit> --hypothesis "..."
lab/.venv/bin/lab anchor --repo "$PWD"
lab/.venv/bin/lab report --repo "$PWD"
lab/.venv/bin/lab log --repo "$PWD"
```

`lab init` starts lab/main, once; the other commands need it. `--repo` is
required, and must be the repository's top-level directory: the lab
never falls back to the directory it runs from. `attempt` and `anchor` read
their settings from `lab/lab.toml` in that repository, or from `--config`.

Only one `attempt` or `anchor` runs at a time in a repository: a lock in its
git directory refuses a second (`busy`). Every runner the lab starts, and each
of step 4's commands, holds that lock too, until it exits, so one left running
by a lab killed alone keeps the next command out until it ends, rather than
sharing its cores with a second run. The lock belongs to the open file, which
each of them inherits, so it can't be fooled by a pid that the system has given
another process since. Don't start SPRT tests from the web UI while the lab
runs either: the lock can't see those, and they'd share the machine with the
lab's games, which play `concurrency` at once at the config's time controls.
The lab's engines would then think less in the time their clocks give them, and
more time losses than `max_time_losses` reject a candidate or flag an anchor
run, and each engine tree gets one of each.

The runner checks each `ENGINE:COMMIT` out in a new directory of its own under
`.worktrees/`, and removes it when the run ends. It never uses or touches
anything else there, so nothing left there, by hand or by an older runner, is
in its way. `.worktrees` itself, if it's there, has to be a directory in the
repository that you can write in, with no uv settings of its own. The runner
fails the run on one that isn't a directory or that you can't write in, and if
it's missing and you can't write in the repository's root to make it. Through
a symlink, even to a directory, its worktrees can be outside the repository,
where uv doesn't find the repository's `uv.toml`, and uv settings in
`.worktrees` (a `uv.toml`, or a `pyproject.toml` with a `[tool.uv]` table) come
before it: either way, the versions would be built on another Python. And a
`pyproject.toml` there that uv can't read fails every build. So before every
SPRT and match `attempt` and `anchor` check it: any other `.worktrees` refuses
the command (`worktree`) before its first run, and fails it, recorded, after
that.

A runner killed before it removed its worktrees leaves them there. Each is
named after the first 12 hex digits of its commit and 8 random characters,
such as `.worktrees/1a2b3c4d5e6f-k2j4h5g6`. `git worktree list` shows them,
and once no runner is running, `git worktree remove --force --force <path>`
removes each, a locked one too, and throws away anything in it. One left
empty, by a runner killed before git checked anything out there, isn't a
worktree git has: remove it with `rmdir`.

And don't change or commit anything under `sprt-runner/`, `shared/` or `lab/`,
their docs and tests included, or `engines.json` or `uv.toml`, in that checkout
while a command runs: the harness is checked again before every SPRT and
match. A change found before the first one fails the command and records
nothing. After that, it fails the run, which is recorded.

## lab/main, the ledger and the rejected refs

- **`lab/main`** is a local branch of accepted engine changes. It holds the
  engine and its ledger, and nothing else. `lab init` starts it as a commit
  with no parent that holds only `engines/lab-engine/`, from the checkout's
  `HEAD` or from `--from <commit>`. The engine keeps its tree hash, and the
  commit's message names the commit it came from. The lab never pushes
  anything.
- **The ledger** is `lab/ledger.jsonl` in lab/main's tree: one line of JSON per
  attempt and per anchor run, only ever appended to. Ids count up from 1
  across both kinds, so the first attempt after an anchor run is attempt 2.
  It's the lab's own file, not suite data, so it doesn't go through `data/`.
  Each line goes on in a commit of its own on lab/main, built with git plumbing
  without touching any checkout and never signed, and the branch moves only if
  it still points where it did when the command started.
- **`refs/lab/rejected/<id>`** keeps every candidate that reached the SPRT and
  wasn't accepted, so it stays reviewable.
- **`refs/lab/pending`** exists only while an attempt or anchor run is under
  way: from its first run until it records how it ended, it points at the
  commit that would record it as failed instead (see below).
- **`refs/lab/recorded`** points at the lab's last record, and moves with
  lab/main in every record. `lab init` creates it with lab/main.

Why only the engine: the runner, the shared library and the lab itself run
from the checkout, never from lab/main. The runner checks each lab/main
version out on its own, finds no `engines.json` or `uv.toml` there, and builds
it with the checkout's. So nothing on lab/main can fall out of step with the
checkout, and `attempt` and `anchor` refuse a lab/main that holds anything
else. The lab's own commits never do, so it was moved there by hand: alone,
it's refused `tip`, with the command that moves it back; with
`refs/lab/recorded` moved too, it's refused `layout`, with advice to move them
both back to the lab's last record. The engine's own `.gitignore` keeps build
and test output out of a candidate's commits, since lab/main has no root one.

The lab builds only on commits it made itself: `lab init`'s, and ledger
commits that add one line to the ledger, on the commit that line names (an
accepted candidate, another attempt's base, or an anchor run's version).
lab/main must also be at the lab's last record, `refs/lab/recorded`: moved
back to an older one, it would drop the ledger lines after it, and with them
the attempts that keep those engine trees from being tried again. The one
exception is lab/main moved by hand onto the record `refs/lab/pending` holds,
which the next command finishes recording, and says so. `attempt` and `anchor`
refuse any other tip (`tip`), and `report` warns. The refusal says what to do:

- lab/main moved by hand, onto anything: keep what's there on a branch of its
  own first if you want it, then move lab/main back, with the `git update-ref`
  it gives;
- `refs/lab/recorded` moved back alone, behind records shaped as the lab's
  own: once `git log -g --format='%h %gs / %s' refs/heads/lab/main` shows the
  lab moved lab/main to them, move the ref forward, with the `git update-ref`
  it gives;
- both moved by hand, onto a commit the lab didn't make (`tip`, or `layout` if
  it holds more than the engine): keep what's there on a branch of its own
  first if you want it, then move them both back to the lab's last record;
- `refs/lab/recorded` missing: find the lab's last record, and put the ref
  there.

`git log -g --format='%h %gs / %s' refs/heads/lab/main` lists where lab/main
has been, newest first, with each move's message and each commit's subject.
The lab's last record is the newest commit the lab moved lab/main to, whose
move's message starts with "lab", unless a command then finished a record
lab/main had been moved onto by hand, which is then the last.

A lab/main deleted or renamed is refused (`lab-main`) with the `git branch`
that puts it back at `refs/lab/recorded`, and `lab init` refuses to start a
new one while that ref is there, since a new lab/main would start an empty
ledger. lab/main and `refs/lab/recorded` can't be symbolic refs either, which
git reads through to what they point at. So an engine change committed
straight onto lab/main, or a ledger line dropped by a stale checkout, can't
slip in as a version the lab never tested.

The same goes for the uv settings every version is built with. `lab init` and
`lab attempt` refuse an engine that carries its own, since uv would read them
instead of the checkout's `uv.toml` and could build it on another Python:

- a `uv.toml`, `.python-version` or `.python-versions` in
  `engines/lab-engine/`, in any letter case, as uv opens `Uv.toml` as
  `uv.toml` where case doesn't matter, as on macOS, or spelt any other way a
  Mac takes for the name (see `lab attempt`'s step 3);
- a `pyproject.toml` there spelt another way, or one that's a symlink,
  since uv reads the file it points at;
- a `[tool.uv]` table in its `pyproject.toml`;
- a `.gitattributes` there that sets `working-tree-encoding`, `filter` or
  `ident`, which change a file as git checks it out, so uv could read other
  settings than the lab reads.

They also refuse a `pyproject.toml` or `.gitattributes` the lab can't read, or
a `pyproject.toml` that isn't TOML, since the lab then can't tell how uv would
build the engine.

lab/main mustn't be checked out anywhere, since the lab moves it without
updating a checkout. Build each candidate on a branch of its own instead, in a
worktree, which then holds only the engine and the ledger:
`git worktree add -b lab/<name> .worktrees/candidate lab/main`. Inside the
repository's ignored `.worktrees/`, uv finds the repository's `uv.toml`, so
the engine's tests run there on the same Python as the lab's checks.

Engine code crosses between the two branches only on purpose:

- **From lab/main to `main`:** a milestone, between runs, once the
  maintainer has reviewed that run's report. On a branch off `main`, run
  `git restore --source=lab-v<N> --staged --worktree -- engines/lab-engine`
  with the milestone's tag, commit, and open a PR. A milestone is a version an
  anchor run measured and froze, and the report lists what the run's changes
  leave the maintainer to decide, such as a test one of them loosened. Copy it
  exactly: with any other change, `main`'s engine is one lab/main has never
  had, and `lab report` warns about it, as the next point says. `restore`
  copies the tree, so the branches don't need shared history. It makes
  `main`'s engine directory exactly that version's, so it also deletes files
  the version doesn't have.
- **From `main` to lab/main:** a change made to the engine on `main` goes onto
  lab/main like any other, as a candidate that passes `lab attempt`. `lab
  report` warns while the checkout's engine has never been on lab/main. Once
  lab/main has moved on, the candidate's engine differs from `main`'s, so the
  warning stays until a lab/main version is brought back to `main`.

## `lab attempt`

The candidate is one commit whose only parent is `--base`, lab/main's tip. Each
step stops the attempt if it fails:

1. **Scope:** the candidate changes only files under `engines/lab-engine/`
   (renames count as a deletion and an addition, so nothing moves in from
   elsewhere, and a submodule counts whatever git is told to ignore), and
   changes something. It carries no uv settings of its own, its
   `pyproject.toml` is readable, and it keeps its base's `requires-python`,
   so it's built on the same Python.
2. **No retries:** the tree of `engines/lab-engine/` at the candidate isn't in
   the ledger. The same engine code gets one attempt, whatever its verdict.
3. **Harness:** `sprt-runner/`, `shared/`, `lab/` (the lab's own code and
   config), `engines.json` and `uv.toml` have no uncommitted or untracked
   files, and no files flagged `--skip-worktree` or `--assume-unchanged`,
   whose changes `git status` wouldn't show. Nor does `src/` in
   `sprt-runner/`, `shared/` or `lab/` hold anything git ignores that Python
   could import: a `.py`, an extension module (`.so`) or a `.pyc` outside
   `__pycache__`, such as an in-place build leaves, a package in a folder git
   doesn't look inside, such as another repository's, or a cache in
   `__pycache__` that Python runs without checking its source, as
   `python -m compileall --invalidation-mode unchecked-hash` writes it. The
   check goes by how the lab's own Python version names these, and `make
   setup` gives the runner the same one. Python checks its usual caches
   against their source's size and time, to the second, so one that another
   version of the file left matching both, or a forged one, isn't caught. The
   harness's commit and the book's SHA-256 are recorded, and all of this is
   checked again before each SPRT. A path
   committed under one of them spelt another way, such as
   `Shared/__init__.py`, is part of the harness too: a Mac's file system
   treats two names as one when they differ only in letter case, or only as
   `ſhared`, with a long s, differs from `shared` under Unicode's case
   folding, or, on HFS+, only by an invisible character such as a zero
   width non-joiner, so it checks that file out into `shared/`. It counts on
   Linux too, where it's a directory of its own, since the same commit can
   be checked out on a Mac. A refusal can then name the plain path rather
   than the committed one: APFS checks out a path committed with a long s,
   and HFS+ one with an invisible character, under the plain name, where
   git lists it as untracked, such as `shared/__init__.py`, and any such
   path checked out over a tracked file shows as a change to that file.
   `git -c core.quotePath=true ls-files` lists the committed path, with
   each byte outside ASCII as an octal escape, which `printf` turns back
   into the name; the lab's own messages show a name with an invisible
   character the same way. To take it out of the harness, stop tracking
   it, as with
   `git --literal-pathspecs rm -r --cached -- "$(printf '\305\277hared')"`,
   and commit that with nothing else staged. What `git status` then lists
   under the plain name is its copy, unless you've changed those files too.
4. **Correctness:** the `[correctness]` commands pass in `engines/lab-engine/`
   of a temporary worktree at the candidate: the engine's unit tests and its
   deep perft. A copy of the repository's `uv.toml` at the worktree's root
   makes uv run them on the same Python as the runner's builds.
5. **Fast SPRT** at `[fast]`'s time control and bounds, with `--max-games`.
6. **Confirmation SPRT** at `[confirm]`'s longer time control, only after a
   pass at step 5.

A stage passes only on H1 with clean games. Any game ending in `engine_crash`
(a crash or an illegal move, by either engine), any game without a result
(`errors`), or more time losses than `max_time_losses` rejects the candidate,
even after H1. So do H0 and a run that reaches `max_games` undecided. A run that
doesn't count (the runner exits other than 0, ends without a `complete` line,
or runs past `timeout_minutes`) fails the attempt instead. The runner logs why
to its stderr, a failed build's output and git's reasons included, and its
`error` line often says only that its log has the reason, so the lab relays
that log to its own stderr, from WARNING up, once such a run ends.

What's recorded:

- **A refusal**, by a check before step 1 or by steps 1 to 4, records
  nothing: nothing about the candidate's strength was measured. When step 4
  can't run at all, for a reason that isn't the candidate's (`uv` missing,
  or a full disk, say), the refusal's check is `environment`, not
  `correctness`.
- **Once the candidate reaches the SPRT**, the attempt is recorded whatever
  happens next, including a harness failure or a signal, so the same engine
  code can't be tested again in the hope of a pass.
  - Accepted: lab/main moves to the candidate, with the ledger line on top.
  - Rejected or failed: the ledger line goes on top of the base, and the
    candidate is kept as `refs/lab/rejected/<id>`.

  The refs move in one transaction: all or none.
- **Even if the lab dies.** Right before the fast SPRT, the attempt writes the
  commit that records it as failed, for the reason `unrecorded`, and points
  `refs/lab/pending` at it, with `refs/lab/rejected/<id>` in the same
  transaction. Its own record deletes `refs/lab/pending`. If the lab is killed
  first (SIGKILL, SIGQUIT from `Ctrl-\`, or the system running out of memory),
  or crashes, the ref is still there, and the next `attempt` or `anchor`
  records it before anything else, by moving lab/main to that commit, and its
  message starts by saying so. A result the lab can't write (exit 5 with
  `check` set to `record`) is left that way too: its JSON line holds the
  entry, and `refs/lab/pending` records it as failed. If lab/main was moved
  meanwhile, the next command first refuses (`tip`) and says how to move it
  back: a commit made on it isn't the lab's, and an engine change in one can
  come back as a candidate. If the lab can't write `refs/lab/pending` in the
  first place, the attempt plays nothing and is refused (`pending`). Right
  before it writes it, the attempt checks again that git can lock the refs its
  record moves, as it does before step 4: a git killed in between can leave
  `packed-refs.lock`, which would fail the record after the games, so the
  attempt is refused (`ref-lock`) instead. A signal while it's written takes
  it back: the attempt plays nothing, and records nothing. If git can't take
  it back, the attempt counts, as the pending record would have it: it's
  recorded as failed (`interrupted`), with git's error. Killed alone, the lab
  leaves its runner to stop by itself, which it does, cleaning up, the next
  time it writes a line, usually within a game. Until then the runner holds
  the lab's lock, so the next command is refused (`busy`). The message names
  the lab's pid and the runner's as `lab.lock` records them, and that record
  can be out of date: a lab killed just as it started a runner or a check
  hasn't named it yet, and a killed lab's pids stay there until the next
  command to take the lock replaces them. So the message also gives the `lsof`
  command that lists what holds the lock. Once that's only the runner, whose
  command line (`ps -o command= -p <pid>`) has `sprt_runner run`,
  `kill <its pid>` stops it sooner: it cleans up on SIGTERM, stopping an
  engine build first. Don't do that while the lab still runs, since the run
  would fail, and be recorded. A lab killed during step 4 leaves its check
  running for a moment, in a process group of its own, and holding the lock in
  the same way: the next command is refused (`busy`), with the check's pid in
  its message once the lab has named it. A watchdog the lab started for
  step 4, in a session of its own, ends the check's process group as the lab
  goes: SIGTERM, then SIGKILL 10 s later, if anything is left. An attempt
  killed during step 4 hasn't been recorded, so it can be made again. A
  process a check starts that leaves its process group, as a daemon does,
  isn't ended. If it kept the lock's descriptor, it holds the lock until it
  exits, named nowhere, and the `lsof` command lists it; if it didn't, it runs
  on without the lock.

## `lab anchor`

Plays lab/main's tip against random-engine (built at the harness commit) and
then against every milestone in the ledger, oldest first, in fixed-length
matches of `[anchor] games` (the runner's `--max-games --no-early-stop`). The
tip is the runner's test engine, so every result and Elo is the tip's.

If every game was clean and the tip's 95% Elo interval against the newest
milestone (or random-engine, before there's one) lies above 0, the tip is
frozen as the next milestone, automatically. Otherwise it's flagged.

Each engine tree gets one anchor run, as each gets one attempt: once a run has
started its first match, it's recorded however it ends (a failed match, a
signal or a harness change included), and anchoring the same engine code again
is refused, so a flagged version can't be anchored again in the hope that it
freezes. Like an attempt, it writes `refs/lab/pending` before its first match,
so a run the lab dies during is recorded, as failed, by the next command.
Right before, it checks again that git can lock the refs its record moves
(`ref-lock`). And like an attempt, it refuses (`rejected-ref`) while a
`refs/lab/rejected/<id>` is ahead of the ledger, since it would take that
attempt's id.

## `lab report`

Prints the ledger summed up: attempts by verdict and reason, the acceptance
rate, each attempt's SPRTs, the milestones with the Elo that froze them, the
latest anchor run's Elo against each opponent, and machine hours (wall-clock
hours from each command's start to its record). A command the lab died
during counts only up to its first run, when it wrote its record as failed.

It ends with warnings, or `Warnings: none`:

- lab/main or `refs/lab/recorded` is a symbolic ref;
- lab/main holds more than the engine and its ledger;
- a `refs/lab/rejected/<id>` the ledger hasn't reached, but a running
  attempt's own, as when lab/main and `refs/lab/recorded` were both moved back
  past that attempt's record;
- lab/main's tip isn't a commit the lab made, or isn't the lab's last record
  (`refs/lab/recorded`), or that ref is missing, or was moved back behind
  records shaped as the lab's own;
- `refs/lab/pending` holds a command's record as failed: it's still running,
  or it stopped before it recorded how it ended and the next `attempt` or
  `anchor` will record it, once lab/main is back at the lab's last record if
  it was moved, or it can't be recorded, which the warning explains;
- the checkout's `engines/lab-engine/` has never been on lab/main, so the lab
  hasn't accepted it, even if it tested it;
- the harness, the book or the config changed between two entries, so results
  on either side weren't judged the same way. Everything in the harness counts
  as the harness, even code that judges nothing, such as a docstring, except
  the tests, under the top-level `tests/` of `sprt-runner/`, `shared/` and
  `lab/`, and the docs, the `.md` files outside their `src/`, which no command
  runs or reads, and `lab/lab.toml`, since each entry records the SHA-256 of
  the config file it ran with, that one or the one `--config` names. So a new
  harness commit that changes only those, or nothing in the harness, doesn't
  count, as long as the repository still has both commits. A path committed
  under a harness path spelt another way, such as `Shared/__init__.py`, which
  a Mac checks out into `shared/` (see `lab attempt`'s step 3), counts
  whatever it holds, its tests and docs too. Only `tests/` and `.md` spelt as
  they are here leave a path out, while `src/` spelt another way is `src/`;
- random-engine changed between two anchor runs that scored games against it,
  so results against it on either side may not be comparable. Each anchor run
  builds it at its harness commit, but neither `engines/random-engine/` nor
  the uv settings above it, the root `uv.toml` aside, are part of the
  harness, so the warning above misses a change to them alone. This one
  names the two anchor runs that scored games against it on either side of
  the change. Attempts don't play it, and a run recorded without its
  matches, or whose match against it scored no games, as when random-engine
  didn't build, has nothing against it to compare. As for the harness, its
  tests, under `engines/random-engine/tests/`, and its docs, the `.md` files
  outside its `src/`, don't count, and a path under its directory spelt
  another way counts whatever it holds. Nor does a harness commit missing
  from the repository, which the warning above counts as a harness change.
  The uv settings this warning counts are `uv.toml`, `pyproject.toml`,
  `.python-version` and `.python-versions` in `engines/`, and the last three
  at the root, each spelt any way a Mac takes for it (see `lab attempt`'s
  step 3). While random-engine is a uv workspace of its own, as it is, a
  `uv.toml`, or a `pyproject.toml` with a `[tool.uv]` table, in `engines/`
  comes before the root `uv.toml` and replaces it whole, so even an empty
  one can build random-engine on another Python. A `pyproject.toml` there or
  at the root whose `[tool.uv.workspace]` takes random-engine in moves its
  workspace's root up to that directory, where uv then starts looking for
  settings, and has uv pick the Python by the nearest `.python-version` or
  `.python-versions` from `engines/random-engine/` up to it. The lab doesn't
  read them, so any change to one counts, even one that leaves the build as
  it was.

## `lab log`

Prints the ledger written up in Markdown, for people to read: a table with a
row for each attempt and anchor run, oldest first, then a section for each.
An attempt's section has:

- its hypothesis, and its commit message, which should say why it was tried;
- its result, as the lab recorded it;
- the files it changed, and the `git show` that shows the change.

The commit message was written before the test: the ledger names the commit
tested, and a commit's hash covers its message. The results come from the
ledger, so one claimed in a commit message is only its author's word.

To keep it in a file:

```bash
mkdir -p local_docs && lab/.venv/bin/lab log --repo "$PWD" > local_docs/lab-log.md
```

git ignores `local_docs/`. Don't write the file under `sprt-runner/`,
`shared/` or `lab/`: an uncommitted file there refuses the next `attempt` or
`anchor` (`harness`), and can fail one that's running.

It leaves out whatever the ledger doesn't have, such as a refusal or a run
still going, and the totals and warnings, which `lab report` prints. Hours
count as they do there. The ledger itself,
`git show lab/main:lab/ledger.jsonl`, also has each SPRT's settings and seed.
A failed run's result can quote an error that names a path on this machine,
so read the log before you publish it.

## Output and exit codes

`init`, `attempt` and `anchor` log progress to stderr and print exactly one
line on stdout, a JSON object:

```json
{"outcome": "rejected", "check": null, "message": "attempt 7 rejected: ...", "entry": {"kind": "attempt", "id": 7, "...": "..."}}
```

`entry` is the ledger entry recorded, or null; `init` records none. `report`
and `log` print their text, or a refusal's JSON line.

| Exit | Outcome | Recorded |
|---:|---|---|
| 0 | `created` (by `init`), `accepted`, or `milestone` | yes, apart from `created` |
| 1 | the lab itself crashed: a traceback, not an outcome | no; but an attempt or anchor run that had started its first run is left in `refs/lab/pending`, which the next command records as failed (`unrecorded`) |
| 2 | bad flags | no |
| 3 | `refused`: `check` says which check | nothing of this command's |
| 4 | `rejected`, or `flagged` | yes |
| 5 | `failed`: the harness failed, or a signal stopped the command | an attempt that reached the SPRT, or an anchor run that started a match, yes (with `check` set to `record`, by the next command, from `refs/lab/pending`), and so is one a signal stopped as it wrote `refs/lab/pending`, when git couldn't take that back, with no stages or matches; nothing else of this command's. `init` stopped by a signal before it wrote lab/main wrote nothing |

Once the checks on the repository, its config, the lock and lab/main itself
pass, `attempt` or `anchor` first records what an earlier command left in
`refs/lab/pending`, whatever its own outcome after that, and its message then
starts by saying so.

The checks a refusal can name: `repo`, `config`, `busy` (another lab command
holds the lock, or a runner or a step-4 check one started does), `identity`
(git can't commit), `lab-main` (missing, without the engine, or a symbolic ref;
a lab/main deleted or renamed while `refs/lab/recorded` is there gets the
`git branch` that puts it back; for `init`, already there, left from an earlier
lab/main in `refs/lab/recorded`, or not written), `source` (`init`'s commit has
no engine, or one with uv settings of its own, or a `pyproject.toml` or
`.gitattributes` the lab can't read), `layout` (lab/main and
`refs/lab/recorded` both moved onto a commit that holds more than the engine
and its ledger), `tip` (lab/main's tip isn't a commit the lab made, or isn't
its last record, or `refs/lab/recorded` is missing, symbolic, or moved back),
`checked-out`, `unknown-commit`, `base` (not lab/main's tip), `one-commit`,
`ledger` (unreadable), `rejected-ref` (a `refs/lab/rejected/<id>` the ledger
hasn't reached, most likely because lab/main and `refs/lab/recorded` were both
moved back past its attempt, or a ref in the way of the next one; or, for
`init`, rejected refs are left from an earlier lab/main), `pending`
(`refs/lab/pending` holds a record that doesn't build on the lab's last record,
isn't one the lab writes, or is a symbolic ref; or a ref or a killed git's lock
file is in its way, or it can't be written or recorded), `ref-lock` (git can't
lock the refs the lab records with, as when a killed git command left a lock
file), `runner` (its venv isn't built), `worktree` (`.worktrees` is a symlink,
isn't a directory, is one you can't write in, holds uv settings or a
`pyproject.toml` uv can't read, or is missing from a root you can't write in;
or the lab couldn't look at it), `scope`, `retry` (the engine tree has had its
attempt, or its anchor run), `harness`, `book`, `correctness` and `environment`
(step 4 couldn't run). A `failed` outcome with `check` set to `record` means
the result couldn't be written; its `entry` holds what would have been
recorded, and `refs/lab/pending` records it as failed for the next command.

SIGTERM, SIGINT and SIGHUP stop `attempt` and `anchor` cleanly: the runner is
stopped, and an attempt that had reached the SPRT, or an anchor run that had
started a match, is recorded as failed (`interrupted`). A signal the command
started ignoring stays ignored, as SIGHUP does under `nohup` and SIGINT does
for a script's background job. However a run ends, the lab stops the runner,
unless the lab itself is killed (see `lab attempt`). Each git command runs in
a session of its own, so a second Ctrl-C can't kill one half-way through
writing the record. `lab init` holds these signals from its dry runs until
lab/main is written: one during the dry runs stops it before it writes
anything (`failed`, exit 5), and one during the write lets the write finish.

The lab, the runner it starts and step 4's checks all run without `GIT_DIR`
and the other variables that would point git at another repository, as a git
hook would set them, and without those that change how git reads the paths
it's given, such as `GIT_LITERAL_PATHSPECS`.

## Config

`lab/lab.toml` holds every setting: `concurrency`, `book`, `[correctness]`
(`commands`, `timeout_minutes`), `[fast]` and `[confirm]` (`tc`, `elo0`,
`elo1`, `alpha`, `beta`, `max_games`, `max_time_losses`, `timeout_minutes`), and
`[anchor]` (`tc`, `games`, `max_time_losses`, `timeout_minutes`). Every key is
required, unknown keys are refused, and values are checked as the runner
checks its flags. Every ledger entry records the settings that decide its
verdict (time controls, bounds, game and time-loss limits, and for an attempt
the correctness commands) and the config file's SHA-256.

The values come from the checks in [CALIBRATION.md](CALIBRATION.md), which
names the machine they were measured on. Rerun them after changing the
machine, the worker count, a time control, the runner, or how the lab engine
spends its clock.

## Tests

```bash
uv run pytest -m "not integration"   # unit tests: fakes for git, the runner and the clock
uv run pytest -m integration         # real git in throwaway repos, and the real runner
uv run pyright                       # strict
```

The end-to-end tests build a repository under pytest's `tmp_path` with a
scripted UCI engine, and drive this checkout's runner through a shim, so they
need `make setup` to have built `sprt-runner/.venv`. Every test runs from an
empty directory outside any repository, so nothing can fall back to the
repository the tests live in.
