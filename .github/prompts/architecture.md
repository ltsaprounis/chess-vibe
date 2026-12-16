# Architecture

Architecture principles, ownership boundaries, and high-level component design for the chess-vibe monorepo.

## Principles

1. **Engines are black boxes.** Every consumer talks UCI over subprocess stdin/stdout. No engine code is ever imported directly. (The lab's correctness step also runs the lab engine's own test commands, as subprocesses in a worktree.) An engine can be Python, C++, Rust — doesn't matter. Copilot builds infrastructure that speaks UCI to opaque engine binaries; the human builds the engine that answers UCI.
2. **Storage is accessed only through the repository ABC.** No component reads or writes `data/` directly. (The lab's ledger isn't suite data: it's committed on the local `lab/main` branch.) This makes the `FileStore` → `SQLiteStore` swap possible without touching callers.
3. **The SPRT runner is a standalone CLI.** The backend and the lab invoke it as a subprocess, not a library call. This keeps them independently testable and avoids coupling their async runtimes.
4. **The frontend knows only HTTP/WebSocket.** It never talks to engines or storage directly — all interactions go through the backend's REST/WS API.
5. **Language-agnostic engine registry.** `engines.json` declares how to build and launch each engine. Adding a new engine requires only a new entry — no code changes.

## Ownership Boundary

| Owner | Scope | Details |
|---|---|---|
| **Human** | `engines/my-engine/` | 100% hand-written. Board representation, move generation, search, evaluation, UCI adapter, and all tests. Fully standalone — zero dependencies on the infrastructure. **Never generate, modify, or refactor any file under this path.** |
| **Copilot** | Everything else | `shared/`, `engines/random-engine/`, `engines/lab-engine/`, `engines/external/`, `sprt-runner/`, `backend/`, `frontend/`, `lab/`, `.claude/`, `scripts/`, `books/`, `data/`, and all project-level config. Builds all infrastructure that drives engines as UCI subprocesses. |

## High-Level Architecture

```
                    ┌──────────────┐  ┌──────────────────┐
                    │   Frontend   │  │       Lab        │
                    │   (React)    │  │      (CLI)       │
                    └──────┬───────┘  └────────┬─────────┘
                           │ HTTP / WebSocket  │ CLI subprocess
                           ▼                   ▼ JSON-lines
┌──────────────────┐  CLI subprocess  ┌──────────────────┐
│     Backend      │─────────────────►│   SPRT Runner    │
│    (FastAPI)     │   JSON-lines     │     (CLI)        │
├──────────────────┤                  ├──────────────────┤
│  engine_pool     │                  │  runner.py       │
│  game_manager    │                  │  game.py         │
│  sprt_service    │                  │  worktree.py     │
└────────┬─────────┘                  └────────┬─────────┘
         │ Python API               Python API │
         │                                     │
         ▼                                     ▼
┌──────────────────────────────────────────────────────────┐
│                         Shared                           │
│  uci_client · storage/ (repository ABC) · time_control   │
└──────┬──────────────────────────┬────────────────────────┘
       │                          │
       │ UCI subprocess           │ Flat files
       │ stdin/stdout             ▼
       │                   data/ (PGN + JSON)
       ▼
┌──────────────────┐
│     Engines      │
│    (UCI bins)    │
├──────────────────┤
│  my-engine       │
│  random-engine   │
│  lab-engine      │
│  stockfish       │
└──────────────────┘
```

## Component Boundaries

Every component communicates through a well-defined interface. No component reaches into another's internals.

| Boundary | From → To | Protocol / Mechanism | Data Exchanged |
|---|---|---|---|
| **Frontend ↔ Backend** | React → FastAPI | HTTP REST + WebSocket | REST: JSON (game data, SPRT status, engine list, opening books). WS `/ws/play`: JSON messages (player moves → engine moves + eval). WS `/ws/sprt/{id}`: JSON-lines progress updates. |
| **Backend → Engines** | `engine_pool.py` → any engine | UCI over stdin/stdout subprocess | `position`, `go`, `bestmove`, `info` lines. Engine launched via command from `engines.json`. Backend never imports engine code. |
| **Backend → SPRT Runner** | `sprt_service.py` → `runner.py` | CLI subprocess (stdout, stderr) | Backend invokes the runner as `sprt-runner/.venv/bin/python -I -m sprt_runner run --base ENGINE[:COMMIT] --test ENGINE[:COMMIT] ...` from the repository root via `asyncio.create_subprocess_exec`, `-I` isolating the runner's imports from that root and from `PYTHON*` variables (see Key Design Decisions). Runner streams JSON-lines progress to stdout; backend reads and relays to WebSocket. The runner's stderr is its log: the backend relays it to its own log, line by line at the runner's levels, showing it from WARNING unless a logging config says otherwise, and never to the API, so paths, commands and build output written there stay off the web UI. |
| **SPRT Runner → Engines** | `game.py` → any engine | UCI over stdin/stdout subprocess via `shared/uci_client.py` | Same UCI protocol as backend. Runner manages two engine subprocesses per game. |
| **SPRT Runner → Storage** | `runner.py` → `--output-dir` | Flat files via `shared.storage` models + `pgn_export` | Game PGNs + eval JSON sidecars written into the `--output-dir` the caller passes; the runner never touches `data/` on its own. Test metadata is persisted by the backend through the repository ABC. |
| **Backend → Storage** | routes/services → `shared/storage/` | Python API (repository ABC) | Same domain models. Backend calls `get_game()`, `list_games()`, `save_game()`, etc. |
| **Lab → SPRT Runner** | `lab/runs.py` → `runner.py` | CLI subprocess (stdout, stderr) | The lab runs `sprt-runner/.venv/bin/python -I -m sprt_runner run --base=lab-engine:<base> --test=lab-engine:<candidate> ... --max-games=N` from the repository root, with `-I` as the backend does (see Key Design Decisions), each value in the same argument as its flag so none can be read as a flag, with `--no-early-stop` for `lab anchor`'s fixed-length matches, and reads `start`, `progress`, `error`, `complete` and `interrupted`. The runner's stderr is its log, where its `error` lines point for a failed build's output and git's reasons: when a run doesn't count, the lab relays it to its own log from WARNING up, line by line at the runner's levels. The runner checks each `ENGINE:COMMIT` out in a new directory of its own under `.worktrees/` at the repository root, touches nothing else there, and removes its directories when the run ends. Before every run it starts, the lab checks `.worktrees`, and refuses the command, or after its first run fails it, if that's a symlink, isn't a directory, can't be written in, or holds uv settings: the runner would fail the run, or build the versions on another Python than the repository's `uv.toml` picks. It never imports the runner. The runner inherits the open file of the lab's lock, and so holds the lock until it exits. The processes it starts don't: its forkserver and resource tracker start with only their own descriptors, its workers fork from the forkserver, and everything else it starts, its builds, git and the workers' engines among them, starts with `close_fds`. |
| **Lab → Engines** | `lab/correctness.py` → `engines/lab-engine/` | Commands in a temporary worktree | Step 4 of `lab attempt` runs the configured commands, the engine's own tests and deep perft, as subprocesses in a detached worktree at the candidate. The lab never imports engine code. Each command inherits the open file of the lab's lock, as the runner does, and what it starts may too, so whatever is left in its process group when it exits is ended. If the lab dies during step 4, a watchdog it started for the step, in a session of its own, ends the process group of the command still running, so a killed lab's check holds the lock only for a grace period. |
| **Lab → Ledger and refs** | `lab/ledger.py`, `lab/git.py` → git | git plumbing | The ledger is the lab's own file, not suite data, so it doesn't go through `data/` or the repository ABC: `lab/ledger.jsonl`, committed on the local `lab/main` branch beside the history it describes. lab/main holds only the engine and the ledger: `lab init` starts it as a commit with no parent, and the runner builds its versions with the checkout's `engines.json` and `uv.toml`. Rejected candidates are kept under `refs/lab/rejected/<id>`, `refs/lab/pending` holds a command's record as failed from its first run until it records how it ended, and `refs/lab/recorded` marks the lab's last record, where lab/main must be. No checkout is touched, and nothing is pushed. |
| **Engine Registry** | Backend + SPRT Runner → `engines.json` | JSON config file | Engine id, name, directory, build command, run command. Read at startup; adding a new engine requires only a new entry. |
| **Storage → Filesystem** | `file_store.py` → `data/` | Flat files (PGN + JSON sidecars) | Hidden behind the repository ABC. Callers never touch the filesystem directly. Swappable to SQLite later. |

## Monorepo Structure

```
chess-vibe/
├── shared/                   # Shared Python package (installed by sprt-runner, backend & lab)
│   └── src/shared/
│       ├── uci_client.py         # Async UCI subprocess wrapper
│       ├── time_control.py       # Time control models
│       └── storage/
│           ├── models.py         # Domain models (Game, Move, SPRTTest, etc.)
│           ├── repository.py     # Abstract persistence interface (ABC)
│           ├── file_store.py     # PGN/JSON flat file implementation
│           └── pgn_export.py     # PGN export utility
├── engines/
│   ├── random-engine/            # Minimal UCI engine (random legal moves)
│   ├── lab-engine/               # Python engine the autoresearch loop improves
│   ├── my-engine/                # HUMAN-ONLY — never touch
│   └── external/                 # Git submodules (e.g., Stockfish)
├── sprt-runner/                  # Custom SPRT testing framework (CLI)
│   └── src/sprt_runner/
│       ├── runner.py             # Match orchestrator
│       ├── sprt.py               # LLR calculation, stopping conditions
│       ├── game.py               # Single game loop
│       ├── adjudication.py       # Win/draw/tablebase adjudication
│       ├── worktree.py           # Git worktree management
│       └── openings.py           # Opening book loader
├── backend/                      # FastAPI server
│   └── src/backend/
│       ├── main.py
│       ├── ws/                   # WebSocket handlers (play, SPRT streaming)
│       ├── routes/               # REST endpoints (games, SPRT, engines)
│       └── services/             # Business logic (engine_pool, game_manager, sprt_service)
├── lab/                          # Lab CLI: tests lab-engine candidates, keeps the ledger
│   ├── lab.toml                  # Time controls, bounds, workers, book, limits
│   ├── CALIBRATION.md            # The checks and measurements lab.toml's values come from
│   ├── RESEARCH.md               # The autoresearch loop: rules for a change, and how to run it
│   └── src/lab/
│       ├── cli.py                # typer app: init, attempt, anchor, report, log
│       ├── init.py               # Starts lab/main with only the engine
│       ├── attempt.py            # Steps 1–6 of an attempt, and its record
│       ├── anchor.py             # Fixed-length matches against the milestones
│       ├── report.py             # The ledger summed up
│       ├── log.py                # The ledger written up in Markdown, entry by entry
│       ├── verdict.py            # The keep-or-reject rules
│       ├── correctness.py        # Step 4: the candidate's own checks, in a worktree
│       ├── runs.py               # The runner as a CLI subprocess, and its JSON-lines
│       ├── ledger.py             # Append-only JSONL entries
│       └── git.py                # Refs and ledger commits, without touching a checkout
├── frontend/                     # React + TypeScript + Vite + Tailwind
│   └── src/
│       ├── components/           # Board, EvalBar, MoveList, SPRTDashboard
│       ├── hooks/                # useChessGame, useWebSocket
│       ├── pages/                # Play, SPRTTests, GameReplay
│       └── services/             # API client
├── .claude/
│   ├── agents/                   # Claude Code sub-agents: one per component, a reviewer, the researcher
│   └── hooks/                    # Hooks that limit them: what the researcher can touch
├── engines.json                  # Engine registry (build & run commands)
├── books/                        # Vendored opening books; the runner's default (EPD)
├── data/                         # Persistent storage (PGN + JSON sidecars)
└── scripts/                      # Dev tooling (setup, lint, test)
```

## Key Design Decisions

- **UCI subprocess for everything** — Following the Stockfish/Fishtest/cutechess-cli convention. One code path, language agnosticism, process isolation (engine crash doesn't take down the server), and uniform behaviour between SPRT testing and play.
- **The lab judges candidates; the researcher agent only proposes them** — The researcher is a Claude Code sub-agent, `lab-researcher`, that commits one change at a time on a local `lab/<name>` branch. The session that drives a run starts it, checks its commit and runs the lab, as `lab/RESEARCH.md` sets out. A hook, `.claude/hooks/src/researcher_guard.py`, holds the researcher to the engine's folder in its own worktree, and refuses it the lab, the runner and every git command that pushes or moves another ref, so it can't test a change itself and keep trying until one wins. The hook reads each tool call, not what a program does once it runs, so the session also checks the refs and both checkouts after each call. The keep-or-reject rules are ordinary tested code in `lab/`, which drives the runner only as a CLI subprocess. Its ledger is append-only JSONL committed on the local `lab/main` branch, beside the history it describes. It's the lab's own file, not suite data, so it doesn't go through `data/` or the repository ABC. A candidate is recorded once it reaches the SPRT, and an anchor run once its first match starts, whatever happens next, even if the lab is killed: before its first run, a command writes the commit that records it as failed under `refs/lab/pending`, and the next command records that if the first never got to record anything itself. One `attempt` or `anchor` runs at a time in a repository, under a lock on `lab.lock` in its git directory. Every runner the lab starts, and each of step 4's commands, inherits the lock's open file, so one left running by a lab killed alone keeps the next command out until it ends, and no pid has to be trusted to tell whether it still runs. Step 4's watchdog ends a check that a killed lab leaves running. Each engine tree gets one attempt and one anchor run, so a result can't be retried into a pass. The lab builds only on commits it made itself, and refuses a candidate that brings uv settings of its own, which would change the Python it's built on. The lab's own code and config, `engines.json` and `uv.toml` are part of the harness that must be clean. lab/main holds the engine and its ledger and nothing else, started by `lab init` as a commit with no parent: the harness always comes from the checkout, so a copy of the suite on lab/main would only be something to keep in sync. Engine code moves to `main` through a PR, and from `main` as a candidate. A candidate that isn't accepted is kept under `refs/lab/rejected/<id>`. The lab moves refs in one `update-ref` transaction and never touches a checkout, and `lab anchor` freezes a milestone only when lab/main's tip is clearly stronger than the newest one. The config's values come from the checks and measurements in `lab/CALIBRATION.md`, made on the machine it names: tests of the SPRT's verdict where the answer is known, and the load, throughput, draws and time losses the settings depend on.
- **Custom SPRT over cutechess-cli** — Full control over orchestration, progress reporting, and integration with storage/frontend.
- **Hybrid concurrency for SPRT** — `multiprocessing` for game-level parallelism, `asyncio` inside each worker for non-blocking UCI I/O. Failure isolation and stable timing under load.
- **Engines don't outlive their game** — Each SPRT worker leads a process group of its own, which the engines it starts join. When the runner terminates a worker (at a decision, a fatal stop, SIGTERM, SIGHUP or Ctrl-C), or finds one dead, it SIGKILLs the worker's group once the worker has exited or been sent SIGKILL. An engine stuck in a loop never reads `quit` or the end of its input, and would otherwise keep a core busy through later runs, skewing their timing without an error. `UCIClient.quit()` likewise kills an engine it can't write `quit` to, or that it's cancelled while waiting for. That covers the processes the runner starts. An engine's own child processes, as behind a `uv run` or `sh` wrapper, can outlive a game that ends normally: `quit()` kills only the process it started, and a finished worker's group isn't killed. Workers are out of the terminal's foreground group, so Ctrl-C and a hangup reach only the runner, whose cleanup ends them; a run started under `nohup` ignores the hangup. When the runner picks the forkserver itself, it starts it, and the resource tracker with it, ignoring SIGHUP, so that both survive a hangup for that cleanup. Ctrl-\ kills the runner without that cleanup, so each worker first finishes its game, and Ctrl-Z stops only the runner.
- **Monotonic clock accounting** — The SPRT runner tracks each side's remaining time with `time.monotonic_ns()`, never wall-clock time. Every `go` sends the current `wtime`/`btime`, and the increment is added after each completed move. A move that takes longer than the remaining time plus `--time-margin-ms` loses on time. Overruns within the margin carry over, so a side's total time is capped at its start time, its increments and one margin per game. `movetime` moves use the same margin per move, and `depth`/`nodes` searches are limited by `--move-timeout-ms`. Every SPRT search passes an explicit timeout, so none falls back to `UCIClient.default_timeout`, and so does the handshake: an engine has `--handshake-timeout-ms` (30 s) to answer each of `uci` and `isready`.
- **Failed games aren't scored** — A game that ends without a result, such as one whose engine couldn't start, is left out of the SPRT score and counted in `errors`, like a game whose worker died. Scoring it as a loss for the side that failed would hand the other engine wins whenever an engine is broken or the machine is overloaded. `--concurrency` failed games in a row, with no scored game between them, stop the run, as `--concurrency` worker deaths in a row do. The fatal `error` says why, naming the engine when one couldn't start.
- **Game limits count scored games** — `--max-games N` ends a run once N games are scored, so a run that reaches it has exactly N, however many games failed or lost their worker on the way. Each of those frees its slot for another game and is counted in `errors`. With no SPRT decision by the Nth game, the result is `inconclusive`. `--no-early-stop` plays all N whatever the LLR, for a fixed-length match such as a version against frozen older ones, and the result is `fixed`. `complete` carries the win, loss and draw counts, `errors`, the games per termination, and an Elo estimate with its 95% interval, so callers needn't tally the stream.
- **Git worktrees for SPRT version testing** — The SPRT runner uses git worktrees to build and test engines at specific commits. git first resolves each `ENGINE:COMMIT` spec's commit to a full SHA, so no spec's text reaches the filesystem. A name git calls ambiguous, such as a tag and a branch both called `v1`, is refused. Each run then checks the commit out in a worktree of its own, a new directory under `.worktrees/` named after the SHA, reads `engines.json` there for build/run commands, builds the engine, and returns the binary path. Base and test at one commit share their run's worktree, and two runs at one commit get one each, so they can run at once. A run never reuses or touches a worktree it didn't make, and however it ends, it removes exactly the ones it made, unless `--keep-worktrees` is given; a checkout git reports as failed is removed at once either way. A run killed before it has removed them, as by SIGKILL, or stopped while it removes them, can leave its own behind. No later run uses it, and the runner's log names it, with `git worktree remove --force --force <path>` to remove it. A build in a worktree the run removes runs in a process group of its own, which a small process of the run's holds until the build is over, so the group's ID stays the run's to signal even once the build's shell has exited; the build reads no input. If the run stops during the build, it sends the group SIGTERM, which Ninja passes on to its jobs, each in a group of its own, then SIGCONT, so that a process stopped at a terminal prompt takes the SIGTERM. It waits up to three seconds for everything holding the build's output, Ninja included, to exit, then SIGKILLs whatever's left in the group and waits for the output to end before removing the worktree. Each further SIGTERM or SIGHUP moves the stop on a step: within the three seconds, it sends SIGKILL at once; after them, the run stops waiting for the output. A second Ctrl-C does both, since asyncio then cancels everything, the reading of the build's output included. A process outside the group that outlasts SIGTERM, such as a Ninja job that ignores it, or anything in a session of its own, isn't reached and can still write there. Any other build, in the working tree or in a worktree `--keep-worktrees` keeps, stays in the runner's group, as before: a stop doesn't signal it, and once the runner has exited, it dies at its next line of output. SIGKILLed mid-write, it could leave a file that the next build there takes as built. git and the builds run without the variables that point git at another repository, which a git hook sets. Apart from the commit names given, the `error` lines for engine resolution hold no paths, shell commands or git's own words; those go to the runner's log. Supports both regression testing (same engine, two commits) and cross-engine comparison with a single CLI.
- **Evaluations stored at game time** — Both during play (WebSocket) and SPRT (game runner). Enables instant replay without re-computation.
- **Isolated venvs per component** — Each Python component and engine has its own venv to prevent dependency conflicts. Cross-component subprocess calls use the target component's interpreter explicitly. The backend and the lab start the runner from the repository root with `-I`. `-m` alone would put that root first on the runner's import path, ahead of what its venv installs, and a `PYTHONPATH` holding `.` or an empty entry would put it back, so a module there named like one the runner imports could run in its place. That covers a `sprt_runner.py` or `sprt_runner/__init__.py`, which the lab's harness checks don't look for, and a `shared/__init__.py` that git ignores, which they can't see. `-I` is `-E -P -s`: the runner's interpreter ignores `PYTHON*` variables, `PYTHONPATH` included, and doesn't put the root on its path. Those variables stay in the environment that the engines and builds it starts inherit.
- **Flat files first, SQLite later** — Start with `FileStore` (PGN + JSON sidecars). Structured filter dataclasses (`GameFilter`, `SPRTTestFilter`) ensure no filesystem assumptions leak to callers and map cleanly to SQL `WHERE` clauses.
- **Monorepo with submodules for external engines** — Single repo for project code, git submodules for third-party engines (e.g., Stockfish) with thin wrappers.
- **Openings owned by infrastructure, not engines** — The engine is a pure searcher. Opening book selection and book-pair generation are the responsibility of the SPRT runner and backend.
- **The CLI plays a shuffled book by default** — Without `--book`, the runner plays from `books/2moves_v1.epd`: 40,457 positions after two moves a side, vendored unmodified from the Stockfish project's books under CC0, as `books/README.md` records. It's a static, versioned input like `engines.json`, resolved from the working directory, not data behind the repository ABC. A deterministic engine replays the same game from the same position, which adds little information and breaks the independence SPRT assumes, and in file order every run would start on the same openings. So each run shuffles the book with a seed, from `--seed` or picked at random, which its first line, `start`, records. A position's two games, one with each colour, come together. A book with no positions is fatal rather than a fallback to the initial position, and a run that has used every position logs a warning as they start to repeat. `RunConfig(book_path=None)` still plays from the initial position, for callers of `run_sprt`.
