# Architecture

Architecture principles, ownership boundaries, and high-level component design for the chess-vibe monorepo.

## Principles

1. **Engines are black boxes.** Every consumer talks UCI over subprocess stdin/stdout. No engine code is ever imported directly. An engine can be Python, C++, Rust — doesn't matter. Copilot builds infrastructure that speaks UCI to opaque engine binaries; the human builds the engine that answers UCI.
2. **Storage is accessed only through the repository ABC.** No component reads or writes `data/` directly. This makes the `FileStore` → `SQLiteStore` swap possible without touching callers.
3. **The SPRT runner is a standalone CLI.** The backend invokes it as a subprocess, not a library call. This keeps them independently testable and avoids coupling their async runtimes.
4. **The frontend knows only HTTP/WebSocket.** It never talks to engines or storage directly — all interactions go through the backend's REST/WS API.
5. **Language-agnostic engine registry.** `engines.json` declares how to build and launch each engine. Adding a new engine requires only a new entry — no code changes.

## Ownership Boundary

| Owner | Scope | Details |
|---|---|---|
| **Human** | `engines/my-engine/` | 100% hand-written. Board representation, move generation, search, evaluation, UCI adapter, and all tests. Fully standalone — zero dependencies on the infrastructure. **Never generate, modify, or refactor any file under this path.** |
| **Copilot** | Everything else | `shared/`, `engines/random-engine/`, `engines/lab-engine/`, `engines/external/`, `sprt-runner/`, `backend/`, `frontend/`, `scripts/`, `books/`, `data/`, and all project-level config. Builds all infrastructure that drives engines as UCI subprocesses. |

## High-Level Architecture

```
                    ┌──────────────┐
                    │   Frontend   │
                    │   (React)    │
                    └──────┬───────┘
                           │ HTTP / WebSocket
                           ▼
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
| **Backend → SPRT Runner** | `sprt_service.py` → `runner.py` | CLI subprocess (stdout) | Backend invokes the runner as `sprt-runner/.venv/bin/python -m sprt_runner run --base ENGINE[:COMMIT] --test ENGINE[:COMMIT] ...` via `asyncio.create_subprocess_exec`. Runner streams JSON-lines progress to stdout; backend reads and relays to WebSocket. |
| **SPRT Runner → Engines** | `game.py` → any engine | UCI over stdin/stdout subprocess via `shared/uci_client.py` | Same UCI protocol as backend. Runner manages two engine subprocesses per game. |
| **SPRT Runner → Storage** | `runner.py` → `--output-dir` | Flat files via `shared.storage` models + `pgn_export` | Game PGNs + eval JSON sidecars written into the `--output-dir` the caller passes; the runner never touches `data/` on its own. Test metadata is persisted by the backend through the repository ABC. |
| **Backend → Storage** | routes/services → `shared/storage/` | Python API (repository ABC) | Same domain models. Backend calls `get_game()`, `list_games()`, `save_game()`, etc. |
| **Engine Registry** | Backend + SPRT Runner → `engines.json` | JSON config file | Engine id, name, directory, build command, run command. Read at startup; adding a new engine requires only a new entry. |
| **Storage → Filesystem** | `file_store.py` → `data/` | Flat files (PGN + JSON sidecars) | Hidden behind the repository ABC. Callers never touch the filesystem directly. Swappable to SQLite later. |

## Monorepo Structure

```
chess-vibe/
├── shared/                   # Shared Python package (installed by sprt-runner & backend)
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
│   ├── lab-engine/               # Python engine the autoresearch loop improves (#190)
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
├── frontend/                     # React + TypeScript + Vite + Tailwind
│   └── src/
│       ├── components/           # Board, EvalBar, MoveList, SPRTDashboard
│       ├── hooks/                # useChessGame, useWebSocket
│       ├── pages/                # Play, SPRTTests, GameReplay
│       └── services/             # API client
├── engines.json                  # Engine registry (build & run commands)
├── books/                        # Vendored opening books; the runner's default (EPD)
├── data/                         # Persistent storage (PGN + JSON sidecars)
└── scripts/                      # Dev tooling (setup, lint, test)
```

## Key Design Decisions

- **UCI subprocess for everything** — Following the Stockfish/Fishtest/cutechess-cli convention. One code path, language agnosticism, process isolation (engine crash doesn't take down the server), and uniform behaviour between SPRT testing and play.
- **Custom SPRT over cutechess-cli** — Full control over orchestration, progress reporting, and integration with storage/frontend.
- **Hybrid concurrency for SPRT** — `multiprocessing` for game-level parallelism, `asyncio` inside each worker for non-blocking UCI I/O. Failure isolation and stable timing under load.
- **Engines don't outlive their game** — Each SPRT worker leads a process group of its own, which the engines it starts join. When the runner terminates a worker (at a decision, a fatal stop, SIGTERM, SIGHUP or Ctrl-C), or finds one dead, it SIGKILLs the worker's group once the worker has exited or been sent SIGKILL. An engine stuck in a loop never reads `quit` or the end of its input, and would otherwise keep a core busy through later runs, skewing their timing without an error. `UCIClient.quit()` likewise kills an engine it can't write `quit` to, or that it's cancelled while waiting for. That covers the processes the runner starts. An engine's own child processes, as behind a `uv run` or `sh` wrapper, can outlive a game that ends normally: `quit()` kills only the process it started, and a finished worker's group isn't killed. Workers are out of the terminal's foreground group, so Ctrl-C and a hangup reach only the runner, whose cleanup ends them; a run started under `nohup` ignores the hangup. When the runner picks the forkserver itself, it starts it, and the resource tracker with it, ignoring SIGHUP, so that both survive a hangup for that cleanup. Ctrl-\ kills the runner without that cleanup, so each worker first finishes its game, and Ctrl-Z stops only the runner.
- **Monotonic clock accounting** — The SPRT runner tracks each side's remaining time with `time.monotonic_ns()`, never wall-clock time. Every `go` sends the current `wtime`/`btime`, and the increment is added after each completed move. A move that takes longer than the remaining time plus `--time-margin-ms` loses on time. Overruns within the margin carry over, so a side's total time is capped at its start time, its increments and one margin per game. `movetime` moves use the same margin per move, and `depth`/`nodes` searches are limited by `--move-timeout-ms`. Every SPRT search passes an explicit timeout, so none falls back to `UCIClient.default_timeout`, and so does the handshake: an engine has `--handshake-timeout-ms` (30 s) to answer each of `uci` and `isready`.
- **Failed games aren't scored** — A game that ends without a result, such as one whose engine couldn't start, is left out of the SPRT score and counted in `errors`, like a game whose worker died. Scoring it as a loss for the side that failed would hand the other engine wins whenever an engine is broken or the machine is overloaded. `--concurrency` failed games in a row, with no scored game between them, stop the run, as `--concurrency` worker deaths in a row do. The fatal `error` says why, naming the engine when one couldn't start.
- **Game limits count scored games** — `--max-games N` ends a run once N games are scored, so a run that reaches it has exactly N, however many games failed or lost their worker on the way. Each of those frees its slot for another game and is counted in `errors`. With no SPRT decision by the Nth game, the result is `inconclusive`. `--no-early-stop` plays all N whatever the LLR, for a fixed-length match such as a version against frozen older ones, and the result is `fixed`. `complete` carries the win, loss and draw counts, `errors`, the games per termination, and an Elo estimate with its 95% interval, so callers needn't tally the stream.
- **Git worktrees for SPRT version testing** — The SPRT runner uses git worktrees to build and test engines at specific commits. For each `ENGINE:COMMIT` spec it resolves the commit (a SHA, a branch, a tag, or a remote-tracking branch such as `origin/<branch>`), checks it out at `.worktrees/<sha>`, named after the full SHA and detached at it, reads `engines.json` from it, and builds the engine there. A name that doesn't resolve stops the run before anything is checked out, and no spec's text can put a worktree anywhere but `.worktrees/`. A `.worktrees/<sha>` that's already there is reused only if it's a clean checkout of that commit. That means git has it registered as a worktree of this repository at that path, once, and its `.git` is a file, not a link, naming a git directory of this repository whose `gitdir` file links back to it. It's unlocked and detached at exactly that commit, with no rebase, am, merge, cherry-pick, revert or bisect under way, no files flagged `--skip-worktree` or `--assume-unchanged` (as a sparse checkout's are), and no uncommitted changes or untracked files (ignored build output doesn't count). And it holds no commit that nothing else does: neither the commit itself, nor any commit in its HEAD's reflog or its own refs, may be one that no branch, tag or other ref, nor another worktree's HEAD, holds. Its own HEAD and refs, such as those under `refs/worktree/`, don't count, since they'd go with it. Git runs in it only once its `.git` file is known to be there, and with `GIT_CEILING_DIRECTORIES` set: without the file, git would find the repository the worktree sits in, and answer for that instead. None of the runner's git calls passes on the variables that point git at another repository, such as the `GIT_DIR` a git hook sets: a run that a hook in another worktree starts would otherwise check that worktree instead. An operation under way is looked for before where HEAD is, since a bisect or rebase usually moves HEAD. Anything else could be someone's work: the run stops with an `error` line and leaves it as it was, and the runner's log says how its owner can clear it. `git worktree remove` isn't always safe for that. It refuses only while there are uncommitted changes or untracked files, so a commit only the worktree holds, or an edit hidden from status, would go with it. It follows a symbolic link to the worktree behind it, and it removes a clean worktree with a rebase under way. So the advice is to keep such commits on a branch first, to delete a link by hand, and to finish or abort an operation first, and hidden files are looked for before any advice to remove a worktree. For a worktree git can't open, `git worktree repair` mends its `.git` file without touching its work, and, given the worktree's path, reconnects one that was moved. Deleting it and running `git worktree prune` would delete its HEAD, reflog and refs. But a worktree moved here by hand from a place its git directory still names, and which is gone, is moved back instead: repair would point its `.git` at the registration of this path, and leave its own git directory, with any commit only it holds, to the next prune. A path git lists twice is refused, as after such a worktree was repaired, since the listing's first entry needn't be the one git uses there. So is another repository's worktree, since its HEAD could be any commit; the advice also covers this repository's own, taken over by a copy of it that ran `git worktree repair`. A worktree whose HEAD file is damaged or missing is mended by writing into that file the commit it's named after, or, with a reftable, by `git update-ref --no-deref HEAD`, which keeps its reflog. A run removes only the worktrees it made or reused. Two runs at one commit at the same time aren't supported: they'd share its worktree, and the first to finish would remove it. Supports both regression testing (same engine, two commits) and cross-engine comparison with a single CLI.
- **Evaluations stored at game time** — Both during play (WebSocket) and SPRT (game runner). Enables instant replay without re-computation.
- **Isolated venvs per component** — Each Python component and engine has its own venv to prevent dependency conflicts. Cross-component subprocess calls use the target component's interpreter explicitly.
- **Flat files first, SQLite later** — Start with `FileStore` (PGN + JSON sidecars). Structured filter dataclasses (`GameFilter`, `SPRTTestFilter`) ensure no filesystem assumptions leak to callers and map cleanly to SQL `WHERE` clauses.
- **Monorepo with submodules for external engines** — Single repo for project code, git submodules for third-party engines (e.g., Stockfish) with thin wrappers.
- **Openings owned by infrastructure, not engines** — The engine is a pure searcher. Opening book selection and book-pair generation are the responsibility of the SPRT runner and backend.
- **The CLI plays a shuffled book by default** — Without `--book`, the runner plays from `books/2moves_v1.epd`: 40,457 positions after two moves a side, vendored unmodified from the Stockfish project's books under CC0, as `books/README.md` records. It's a static, versioned input like `engines.json`, resolved from the working directory, not data behind the repository ABC. A deterministic engine replays the same game from the same position, which adds little information and breaks the independence SPRT assumes, and in file order every run would start on the same openings. So each run shuffles the book with a seed, from `--seed` or picked at random, which its first line, `start`, records. A position's two games, one with each colour, come together. A book with no positions is fatal rather than a fallback to the initial position, and a run that has used every position logs a warning as they start to repeat. `RunConfig(book_path=None)` still plays from the initial position, for callers of `run_sprt`.
