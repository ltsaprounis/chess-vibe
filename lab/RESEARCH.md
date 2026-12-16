# Research

How the autoresearch loop proposes changes to `engines/lab-engine/`.
[The lab](README.md) tests each one, and keeps or rejects it.

- **The maintainer** starts each run, sets its budget and reads its report.
- **The session** that drives the run starts the researcher, checks what it
  hands back, runs the lab and writes the report. It proposes no changes.
- **The researcher**, the `lab-researcher` agent, proposes one change at a
  time. It never runs the lab or plays games, so it can't judge its own work,
  or try variants until one wins.

The first two sections below are for the researcher, and the session checks
its work against them. The rest is for the session.

## What it takes to pass

The lab plays a candidate against lab/main's engine in two SPRTs, at 10 s +
0.1 s a side and then at 40 s + 0.4 s, and keeps it only if it passes both.
How often it does, and how long that takes on average, by
[the calibration](CALIBRATION.md#throughput-and-hours-per-attempt):

| The change's true gain | Kept | Hours |
|---|---:|---:|
| none | 0.1% | 2.6 |
| +5 Elo | 8% | 6.4 |
| +10 Elo | 55% | 10.0 |
| +15 Elo | 95% | 7.8 |
| +20 Elo | 100% | 5.4 |

So look for changes worth 15 Elo or more. Several small ones, proposed one at
a time, would mostly be rejected.

One crash, illegal move or loss on time rejects a candidate, whatever its
score. Nine games play at once, so up to 18 engines share the machine: each
gets one thread, and should need no more than a few hundred megabytes.

## Rules for a candidate

### One idea, one commit

- Test one hypothesis, so that the result says something about it. Leave out
  refactoring, and any second idea.
- Make it one commit on lab/main's tip.
- Write its message before the lab tests it, for the log. The subject is a
  short title, without `feat:`. The body says, in plain text, why the change
  should help, what gain you expect and what you measured. Don't claim a
  result: the lab records that.
- Don't bring a rejected change back with only cosmetic edits. The lab refuses
  only code it has tested before, so any edit gets past it, and keeping this
  rule is up to you. A rejected idea can come back once something real has
  changed. Say what.

### Code the maintainer can read

The maintainer reads every change, so clear code comes before clever code.

- Keep functions small, with type hints, docstrings, and comments that say
  why. `ruff` and strict `pyright` pass.
- Test the new behaviour, and write the test first. Change an existing test
  only if your change is meant to alter what it checks, and say so in the
  message. The perft counts never change.
- Keep the engine's `README.md` true: what it does, and what it leaves out.
- Declare every compiled function through `lab_engine.jit.compiled`, so that
  nothing compiles after import. Keep data it reads in `src/lab_engine/data/`,
  and leave the thread limits in `lab_engine/__init__.py` alone. The engine's
  README says why.
- A test that starts a process ends it in its teardown. Keep the default
  `close_fds`, and never give it a session or process group of its own
  (`start_new_session`, `setsid`): the lab couldn't end it, and it could hold
  the lab's lock.

### What it may use

- Python's standard library, and numpy, numba and pytorch as `pyproject.toml`
  already pins them. Any other dependency, or another version of one, needs a
  measured case and the maintainer's approval: make the case in your report
  instead of adding it. Never `python-chess`.
- pytorch is for training code, which lives in
  `engines/lab-engine/training/`. It's in the `dev` group, which the tests
  install and the engine's build doesn't. Using it during a search means
  adding it to the engine's own dependencies, so that needs approval too.
  Its types have gaps, so strict `pyright` rejects even `loss.backward()`: end
  such a line with `# pyright: ignore[reportUnknownMemberType]`.
- Nothing from another engine. Don't run, call, embed or copy one, or use its
  numbers: no piece-square tables, tuned values, network weights or positions
  it scored. Well-known techniques, such as null-move pruning, are fine in
  code you write yourself.
- Nothing from the web, and no downloads. If an idea needs one, ask for it in
  your report.
- Write your own quiescence search, if you add one. `CALIBRATION.md` has one,
  made to check the lab: don't copy it.

### What it must not change

- How the engine spends its clock: `timeman.py`, and when a search stops or
  starts another depth. The lab's settings were calibrated with that as it is,
  and changing it means calibrating again, about 9 hours of games. The
  maintainer can allow it for a run.
- `requires-python`, or uv's settings. The lab refuses both.

## Running the loop

`.claude/CLAUDE.md` says what a run may commit and tag without asking. A run
never pushes.

### Before a run

1. **Get the budget** from the maintainer, in recorded attempts. The first
   run's is 5, and they read its report before any longer run.
2. **Ask them to pull `main`** in the primary checkout. In the Claude app, a
   session in a worktree takes its agents and hooks from there. So until the
   run is over, `.claude/` there has to stay as it is: no pull or change of
   branch that touches it. If `lab-researcher` still isn't offered, the session
   has to be restarted.
3. **Use one checkout for the whole run**, at the newest commit on `main`:
   `git fetch`, `git switch --detach origin/main`, then `make setup`. The
   ledger names the commit that judged each result. So until the run is over,
   change nothing there under `sprt-runner/`, `shared/` or `lab/`, or in
   `engines.json` or `uv.toml`. Not even a new file.
4. **Tell the maintainer what to expect.** The table above has the hours. An
   attempt that plays every game of both SPRTs takes about 20. An anchor run
   takes about 7 minutes against random-engine, and 23 more for each milestone.
   Stopping a command once its games have started records a failure, and that
   version can't be tested again. While one runs, the Mac needs:
   - mains power, and its lid open or a display attached;
   - a connection, with any VPN the uv index needs, since every SPRT and match
     builds its engines again;
   - nothing heavy beside it: no builds, test suites, busy sessions or SPRTs
     from the web UI;
   - the Claude app left open. Quitting it stops the command. So can Claude
     Code, if memory runs critically short while the session is idle, unless
     the app was started with `CLAUDE_CODE_DISABLE_BG_SHELL_PRESSURE_REAP=1`;
   - no macOS update.
5. **Start a diary**, with the budget in it, in a folder the maintainer names,
   outside the repository. Note each researcher call, with its agent ID, and
   each candidate, refusal and command in it as it happens, with the times. A
   session that loses its memory goes on from the diary, `lab log` and
   `lab report`, not from step 1: if `main` has moved, step 3 could change the
   harness under an attempt that's still running, and fail it.
6. **The very first time, start lab/main**, then play an anchor run (below).
   That freezes the engine as it is, so that later versions can be measured
   against it. `-I` keeps a `PYTHONPATH` from putting another `lab` first:

   ```bash
   lab/.venv/bin/python -I -m lab init --repo "$PWD"
   ```

   Any other time, read `lab report`. If it warns that `refs/lab/pending`
   holds a record, start an anchor run: it puts the record on lab/main first,
   even if it's then refused.

### Each attempt

Run the commands from the run's checkout, unless a step says otherwise. A git
command that changes the candidate names its folder, with
`git -C .worktrees/candidate`, or it would change the run's checkout instead.

1. **Write the log**, which tells the researcher what's been tested:

   ```bash
   mkdir -p local_docs && lab/.venv/bin/python -I -m lab log --repo "$PWD" > local_docs/lab-log.md
   ```

2. **Make the candidate's worktree** and its virtualenv, on a new branch at
   lab/main's tip with any short name:

   ```bash
   git worktree add -b lab/<name> .worktrees/candidate lab/main &&
     (cd .worktrees/candidate/engines/lab-engine && uv sync --python 3.13) &&
     git rev-parse HEAD && git for-each-ref  # for the diary, and step 4
   ```

3. **Start the researcher.** `cd` into `.worktrees/candidate/engines/lab-engine`
   first: it works in the folder you're in, and a hook,
   `.claude/hooks/src/researcher_guard.py`, refuses everything anywhere else.
   Start `lab-researcher` by name. Don't pass a model or an effort, since its
   definition pins both, and don't fork, which would skip the definition and
   the hook. Give it the full paths of this file and the log, and from the
   diary, what the log leaves out: the candidates refused so far, and anything
   the maintainer has approved.

   Once in each run, check the hook before that. Start `lab-researcher` just to
   try two things, reading the run's `README.md` and running `git branch`, and
   to quote what it gets. Then message it to run `git branch` again, since step
   4 needs the hook to hold then too. Unless all three come back as `Refused:`,
   stop the run.
4. **Check what it hands back.**
   - lab/main, `refs/lab/*` and the run's checkout are as they were: the same
     commits, and a clean `git status`. If not, stop the run, since the hook
     lets the researcher repair none of them. Other branches don't count:
     another session can move those.
   - Its worktree is clean too: `git -C .worktrees/candidate status`.
   - The whole diff keeps to the rules above. The lab doesn't check the
     dependencies in `pyproject.toml`, so check that they're lab/main's, unless
     the maintainer approved a change.
   - It's one commit on lab/main's tip. The researcher can't squash, so if
     there are more, do it yourself:
     `git -C .worktrees/candidate reset --soft lab/main`, then
     `git -C .worktrees/candidate commit -C <commit>`, which reuses that
     commit's message.
   - In the engine's folder, `uv run ruff check .`,
     `uv run ruff format --check .`, `uv run pyright` and `uv run pytest -q`
     pass. The lab runs only the unit tests and the deep perft.
   - Last, the engine's `build` from `engines.json` works there. A build that
     fails in the lab is recorded, and stops the run.
   - Nothing it started is still running.

   If something's wrong, send it back: `cd` into the engine's folder again,
   and message the same researcher, which still has its context. It amends the
   commit, and you check it again. If it has no change to propose, remove the
   worktree, as in step 7, and start another researcher from step 2, on a
   branch with a new name. Either way, that's one refusal.

   If it asks for a dependency or a download, put that to the maintainer, note
   their answer in the diary, and go on without it until they say yes.

   If a usage limit or an API error cuts the researcher off, that's no refusal.
   Once it clears, message it in the same way to carry on.
5. **Test it**, in the background. Step 4 left you in the engine's folder, so
   `cd` back to the run's checkout first. Write an apostrophe in the hypothesis
   as `'\''`:

   ```bash
   caffeinate -i lab/.venv/bin/python -I -m lab attempt --repo "$PWD" \
     --base lab/main --candidate lab/<name> --hypothesis '<its hypothesis>'
   ```

   Then end your turn. Claude Code wakes the session when the command exits,
   so don't poll it. Run nothing else meanwhile: the games need the cores, and
   the next candidate has to be built on the tip that this attempt leaves.
6. **Act on the outcome**, which is one line of JSON after the lab's own log,
   and note it in the diary:

   | Exit | `outcome` and `check` | What to do |
   |---:|---|---|
   | 0 | `accepted` | Go on, with an anchor run first if that makes five since the last one. |
   | 4 | `rejected` | Go on. |
   | 3 | `refused`: `scope`, `retry` or `correctness` | Send the candidate back, as in step 4, with the message and the log above it. But if that log shows uv failing to fetch a package, stop the run. |
   | 3 | `refused`: `base`, `one-commit`, `unknown-commit` or `repo` | Your own slip, and nothing was played. Fix it and run the command again. |
   | 2 | none: bad flags | The same. |
   | 1 or 127 | none, just an error from the shell: the wrong folder, or a quote it can't match | The same. The lab never started. |
   | 3 | `refused`: `busy` | If an earlier command of yours is still running or shutting down, wait for it to end and run this one again. If not, stop the run. |
   | 3 | `refused`: any other check | Stop the run. |
   | 5 | `failed` | Stop the run. |
   | Any other | none: the lab crashed or was killed | Stop the run. |

7. **Once it's recorded, or you've given up on it, remove the worktree** with
   `git worktree remove .worktrees/candidate`, and `--force` if it left
   uncommitted changes. Keep the branch: for a candidate that was refused,
   nothing else holds its commit.

### Anchor runs and milestones

Start one the same way as an attempt: after `lab init`, whenever five changes
have been accepted since the last one, and at the end of a run.

```bash
caffeinate -i lab/.venv/bin/python -I -m lab anchor --repo "$PWD"
```

- **Exit 0** froze a milestone. Tag the version it played, with the
  `milestone` and `version` from its entry:
  `git tag lab-v<milestone> <version>`.
- **Exit 4** froze nothing. Note it for the report, and go on.
- **`refused`: `retry`** means this version has had its anchor run. Each gets
  one. Go on.
- **Anything else** is as in the table above.

### When a run stops

- The budget is used up.
- Three attempts in a row are rejected.
- Three refusals in a row, by the lab or by your own checks. An amended
  commit's count, and so do your own slips.
- Something other than the candidate is wrong, as step 3, step 4 or the table
  says.

In the first three cases, play the last anchor run. In the last, skip it, and
don't fix the problem or run the repair commands in the lab's message: those
are for the maintainer. Write it up as an issue for them to file, unless it
was they who stopped the command. Always write the report.

### The report

- From `lab log`: each change, its verdict, Elo and hours, and the `git show`
  that shows it; and the last anchor run's Elo against random-engine and each
  milestone.
- From `lab report`: its warnings.
- From the diary: the refused candidates, and why; and anything the researcher
  asked for.
- From Claude Code's transcripts: the tokens used, and the models the session
  and the researcher ran on. The researcher's are in
  `~/.claude/projects/<project>/<session>/subagents/`. Count each `message.id`
  once, since every line of a message repeats its whole usage.

It's the description of a PR that adds the log to `main` as
`lab/EXPERIMENTS.md`, since the lab pushes nothing and the ledger exists only
on this machine. Write that file only once the run is over, and read it before
it's published: a failed run's result can quote an error that names a local
path. Committing it, pushing it and opening the PR each need the maintainer's
yes.
