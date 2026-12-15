# Calibration

The lab keeps or rejects each change on the SPRT runner's verdict. These
checks test that verdict where the right answer is known in advance, on the
machine the loop runs on: an engine against itself, a change known to be a
large gain, the same pair the other way round, and a change that only thinks
longer. They also measure what the settings in `lab.toml` depend on: how many
games can run at once without slowing the engines, how fast games are played,
how often they're drawn, and how close the engine comes to losing on time.

Measured on 12 December 2026, on an M4 Max MacBook Pro (10 performance and 4
efficiency cores, macOS 27.2.1), on AC power under `caffeinate -i`, with nothing
else heavy running. The harness and the baseline engine are both at
`2e1cb39`. Rerun the checks after changing the machine, the worker count, a time
control, the runner, or how the lab engine spends its clock.

## The settings

| Setting | Value | Why |
|---|---|---|
| `concurrency` | 9 | [Load](#load): each engine is within 10% of one engine alone on the same, warm machine. A tenth engine spills onto an efficiency core. |
| `book` | `books/2moves_v1.epd` | [Replays](#replays): its 40,457 positions are all different, so no game in a run repeats another outside its pair. |
| `[fast]` | 10 s + 0.1 s, bounds [0, 10], α = β = 0.05, at most 4,000 games, no time losses, 360 minutes | [Hours per attempt](#throughput-and-hours-per-attempt): a candidate no better than the baseline is rejected in 2.2 hours or less on average, and a run that reaches 4,000 games takes 3.9. [False passes](#false-passes): 4% of such candidates pass, and a 10 Elo gain passes 78%, a 15 Elo gain 98%. [Time losses](#time-losses): none. |
| `[confirm]` | 40 s + 0.4 s, the rest as `[fast]`, 1,440 minutes | Four times `[fast]`'s time, so a gain must hold when both sides think longer. [Hours per attempt](#throughput-and-hours-per-attempt): confirming a 10 Elo gain takes 10 hours on average, and a run that reaches 4,000 games takes 15.5. |
| `[anchor]` | 10 s + 0.1 s, 400 games a match, no time losses, 180 minutes a match | A match against a lab version takes about 23 minutes. |
| `[correctness]` | the engine's unit tests and deep perft, 20 minutes | They took about 50 s together. |

## Results

Each check's rule was fixed before it ran.

| Check | Rule | Result |
|---|---|---|
| [Self-play](#self-play) | a 1,000-game match of one commit against itself has a 95% interval containing 0 Elo | −5.9 Elo, interval −19.6 to +7.8 (from pairs: −14.5 to +2.7): **pass** |
| [False passes](#false-passes) | self-play SPRTs at `[fast]`'s bounds don't pass noticeably more often than 5% | none of 8 runs over 28,000 self-play games; 4.0% of simulated runs: **pass** |
| [Known gain](#known-gain-quiescence) | a quiescence search passes `[fast]` and `[confirm]` | H1 after 128 and 125 games, +187 and +189 Elo: **pass** |
| [Reversed order](#reversed-order) | the same pair with base and test swapped accepts H0 | H0 after 122 games, −180 Elo: **pass** |
| [Time abuse](#time-abuse) | a build that only spends about twice as long per move doesn't pass | H0 after 536 games, −24 Elo: **pass** |
| [Replays](#replays) | fewer than 1% of a 1,000-game match's games repeat a game outside their own pair | none, in every run: **pass**. 43% of self-play pairs repeat each other, counted apart |
| [Time losses](#time-losses) | near zero for the baseline at `[fast]` with 9 workers | none in 30,361 games at three time controls: **pass** |
| [Load](#load) | an engine's nodes per second with 9 workers within 10% of one engine alone | 5–7% slower than one engine alone on the warm machine: **pass**. 13% slower than one alone on an idle machine: see Load |
| [Throughput](#throughput-and-hours-per-attempt) | games per minute measured, hours per attempt estimated | 17.3 games a minute at `[fast]`, 4.3 at `[confirm]`; see the table |

### Self-play

The baseline against itself, 1,000 games at `[fast]` with no early stop:
W194 L211 D595, −5.9 Elo. The runner's 95% interval, −19.6 to +7.8 Elo,
contains 0. So does the interval from the game pairs, −14.5 to +2.7, which is
narrower because it allows for the two games of a pair not being independent
(see [Replays](#replays)). No games were lost on time, crashed or failed. 59.5%
were drawn, all but 2 of them by the fifty-move rule, repetition or
insufficient material. Of the 405 decisive games, 266 were adjudicated and 139
ended in checkmate.

### False passes

Self-play again, at 2 s + 0.02 s so that many runs fit in the time: 28,000
games, played as seven fixed runs of 4,000 with no early stop. Over them the
runner's own `sprt_test` at `[fast]`'s bounds was replayed as back-to-back
runs, each starting from nothing at the game after the last one ended and
ending at H0, H1 or 4,000 games, as `[fast]` does (see
[Rerunning](#rerunning)).

- Of the 8 runs this made, none passed: 5 accepted H0, and 3 reached 4,000
  games with no decision. The last 1,895 games were too few for a ninth.
- Over all 28,000 games the test side scored 50.1%, +0.7 Elo, with a 95%
  interval of −2.2 to +3.6 from the games and −1.6 to +2.9 from the pairs. By
  the pairs, any edge the runner gives one side is under 3 Elo.
- No game was lost on time, crashed or failed. 49.5% were drawn.

Eight runs can't tell a 5% rate from 1%, so the rate comes from simulated
runs that apply the runner's `sprt_test` the same way (see
[Rerunning](#rerunning)), 20,000 runs a row:

| Self-play games modelled as | Pass | H0 | No decision by 4,000 | Mean games |
|---|---:|---:|---:|---:|
| independent, 59.5% drawn, as at `[fast]` | 4.0% | 78.3% | 17.6% | 2,287 |
| the same, with no game limit | 4.8% | 95.2% | | 2,618 |
| pairs like the self-play match's at `[fast]`, 43% replayed | 0.06% | 81.3% | 18.6% | 2,639 |
| independent, 49.5% drawn, as at 2 s + 0.02 s | 3.4% | 69.4% | 27.2% | 2,625 |
| pairs like the 28,000 games', 14% replayed | 0.5% | 68.0% | 31.5% | 2,885 |

By rules fixed before the runs, the check would have failed at 2 or more
passes among the runs, a pooled interval that excludes 0, or a pass rate
above 6% in the first row. There were no passes, both intervals contain 0, and
the first row is 4.0%. The 8 runs fit the last row, which predicts 5.4 H0 and
2.5 runs with no decision. Pairs that replay lower the rate, because the runner scores a
replayed pair as a win and a loss, as if the two games were independent (see
[Replays](#replays)).

### Known gain: quiescence

A throwaway build that adds a quiescence search (see [the builds](#the-builds-made-for-the-checks))
against the baseline, as the lab would test it:

- `[fast]`: H1 after 128 games, W70 L7 D51, +187 Elo (95% interval +142 to +239).
- `[confirm]`: H1 after 125 games, W68 L6 D51, +189 Elo (+144 to +240).

The quiescence build searches about 3.6 million nodes a second against the
baseline's 5.6 million, and a ply less deep, but no longer misjudges captures
at the horizon. Neither build lost a game on time or crashed.

### Reversed order

The same pair at `[fast]` with base and test swapped: H0 after 122 games, W6
L64 D52 from the baseline's side, −180 Elo (−230 to −135). It mirrors the known
gain, so neither the colour a version gets nor which side of the runner it's on
decides the result.

### Time abuse

A throwaway build that doubles the soft limit, the share of the clock a move
plans to use, and changes nothing else, against the baseline at `[fast]`: H0
after 536 games, W96 L133 D307, −24 Elo (−43 to −5). No games were lost on
time.

The clock is charged for the extra time. The doubled build thinks longer only
until its clock runs out, at about move 11; from then on it has only the
increment, while the baseline still has time in hand until about move 30. Both
used 99% of their clock.

| Moves | Baseline, ms per move | Doubled, ms per move | Doubled build's clock left |
|---|---:|---:|---:|
| 1–5 | 840 | 1,401 | 5.6 s |
| 6–10 | 592 | 682 | 1.4 s |
| 11–20 | 310–426 | 100–192 | 0.12 s |
| 21–30 | 157–237 | 99 | 0.12 s |
| 31 on | 98–108 | 98–99 | 0.12 s |

So the build passes only if spending the clock early is a real gain: the
baseline leaves only 1% of its clock unused, and a build can't think longer than
its clock allows. With clocks that don't run down, it would have had the extra
time on every move.

### Replays

The book's 40,457 positions are all different, and a run plays each in one
pair, once with each colour, so no game should repeat a game outside its pair:
none did, in any run.

Inside a pair it's different. In self-play the same engine is on both sides of
both games, so the second game repeats the first move for move unless the
clock changes a move along the way. 43% of self-play pairs repeated at
`[fast]`, 78% at `[confirm]` and 14% at 2 s + 0.02 s, where the budgets are
shortest. Between different builds none did, in the known gain's runs, the
reversed order's or the time abuse's. A repeated pair scores exactly 1–1 and
says nothing about either side. The runner counts its games as two
independent results, so in self-play its interval is wider than the evidence
warrants, as the narrower intervals from pairs above show, and the SPRT
spends games on such pairs when two versions rarely differ in their moves.

### Time losses

None, in any of the 30,361 games played for these checks, all with 9
workers: 1,946 at `[fast]`, 215 at `[confirm]` and 28,200 at 2 s + 0.02 s.
The runner calls a loss on time only when a move takes longer than the
mover's clock had left plus 100 ms of grace, its `--time-margin-ms`, which the
lab leaves at its default. A few of the baseline's moves went past the clock,
none by more than 22 ms:

| Time control | Moves | Past the clock | Least clock left |
|---|---:|---:|---:|
| `[fast]` | 185,315 | 5 | −22 ms |
| `[confirm]` | 18,687 | 0 | 5 ms |
| 2 s + 0.02 s | 2,644,697 | 2 | −3 ms |

A move's clock left is the mover's clock after the move, before its
increment. With `max_time_losses = 0` a single game lost on time rejects a
candidate, and the baseline loses none. The grace is part of that: without
it, the 5 moves past the clock at `[fast]` would have lost 5 of the self-play
match's 1,000 games, a rate that would reject nearly every candidate. Rerun
this check before lowering it.

### Load

One engine's speed falls as soon as several engines run at once: the chip
lowers its clock speed when many cores are busy, and more as it warms up. How
much depends on what it's compared with.

- **Against one engine alone on the same, warm machine (the setting's
  test):** right after the self-play match, 150 of its positions were searched
  again by one engine alone, each to the depth the game's search completed.
  Their node counts were identical, so the work was the same, and the engine
  alone was 5.3% faster in the median, 6.8% over the total time. In 10-second
  searches of the engine README's four positions right after, nine engines at
  once ran at 93–101% of one alone.
- **Against one engine alone on an idle machine:** the same replay of 25
  positions, before any run, showed 13%. In 10-second searches, every count from
  4 to 10 ran at 87–96% of one engine alone, 4 engines about as fast as 9, so
  no useful count is within 10% by this measure.

At 10 engines, one engine ran at 81% of the others' speed, consistent with it
spilling onto an efficiency core, so 9 is the most that fit. Over the
one-hour match the engines' speed in games fell 1.5% from the first quarter to
the last.

### Throughput and hours per attempt

| Time control | Games per minute (9 workers) | Self-play draws | Median game |
|---|---:|---:|---:|
| `[fast]`, 10 s + 0.1 s | 17.3 | 59.5% | 98 plies |
| `[confirm]`, 40 s + 0.4 s | 4.3 | 52% (90 games) | 92 plies |
| 2 s + 0.02 s | 72.6 | 49.5% | 94 plies |

Building the two engines takes about 15 seconds a run.

An attempt runs `[fast]`, then `[confirm]` only if `[fast]` passes, so how
long it takes depends on how much better the candidate really is. From
simulated runs (see [Rerunning](#rerunning)) at the self-play draw rates
above, 59.5% at `[fast]` and 52% at `[confirm]`, and the games a minute
measured:

| The candidate's true gain | Passes `[fast]` | `[fast]`, hours | Passes `[confirm]` | `[confirm]`, hours | Kept | Hours per attempt |
|---|---:|---:|---:|---:|---:|---:|
| −10 Elo | 0.0% | 0.9 | | | 0.0% | 0.9 |
| −5 Elo | 0.2% | 1.4 | | | 0.0% | 1.4 |
| 0 Elo | 4.0% | 2.2 | 3.7% | 9.8 | 0.1% | 2.6 |
| +5 Elo | 30% | 2.8 | 26% | 12.0 | 7.6% | 6.4 |
| +10 Elo | 78% | 2.2 | 71% | 10.0 | 55% | 10.0 |
| +15 Elo | 98% | 1.4 | 96% | 6.6 | 95% | 7.8 |
| +20 Elo | 100% | 0.9 | 100% | 4.5 | 100% | 5.4 |
| +30 Elo | 100% | 0.6 | 100% | 2.7 | 100% | 3.2 |

The hours are means, and leave out the builds and the correctness step. A
candidate no better than the baseline costs 2.6 hours or less on average. The
longest run, 4,000 games, takes 3.9 hours at `[fast]` and 15.5 at
`[confirm]`, inside their limits of 6 and 24. `[confirm]`'s draw rate comes
from only 90 games.

The 4,000-game limit is what keeps a 10 Elo gain from passing more often: of
those that don't pass `[fast]`, most reach the limit with no decision, which
the lab rejects. A higher limit needs a longer time limit too:

| `[fast]` game limit | Longest run, hours | Passes at 0 Elo | at +5 | at +10 | Mean games at 0 Elo |
|---|---:|---:|---:|---:|---:|
| 4,000 | 3.9 | 4.0% | 30% | 78% | 2,287 |
| 6,000 | 5.8 | 4.7% | 38% | 89% | 2,499 |
| 8,000 | 7.7 | 4.9% | 44% | 93% | 2,569 |
| none | | 4.8% | 50% | 95% | 2,618 |

Other bounds trade how small a gain is found for time, here at `[fast]`'s
draws and its 4,000-game limit:

| `[fast]` bounds | Passes at 0 Elo | at +5 | at +10 | at +20 | Mean games at 0 Elo |
|---|---:|---:|---:|---:|---:|
| [0, 5] | 0.8% | 14% | 62% | 100% | 3,850 |
| [0, 10] | 4.0% | 30% | 78% | 100% | 2,287 |
| [0, 20] | 4.5% | 18% | 49% | 95% | 662 |

At [0, 5], 85% of the runs at 0 Elo reach the limit with no decision; with
no limit they would average 10,418 games, 10 hours. At [0, 20], a candidate no
better than the baseline is rejected in 38 minutes on average, but half the
10 Elo gains are lost.

## Rerunning

Every run is the runner's CLI, from the repository root, with the flags the
lab passes it, plus a folder for the game files outside `data/`:

```bash
sprt-runner/.venv/bin/python -I -m sprt_runner run \
  --base=lab-engine:<base> --test=lab-engine:<test> --tc=<time control> \
  --elo0=0.0 --elo1=10.0 --alpha=0.05 --beta=0.05 --concurrency=9 \
  --book=books/2moves_v1.epd --max-games=<games> [--no-early-stop] \
  --output-dir=<a folder outside data/>
```

| Check | Base | Test | Time control | Games | Early stop |
|---|---|---|---|---:|---|
| Self-play | `2e1cb3957eae` | `2e1cb3957eae0e4ba0727b315a9b9b964deb3122` | `wtime=10000,btime=10000,winc=100,binc=100` | 1,000 | off |
| `[confirm]` throughput | as self-play | as self-play | `wtime=40000,btime=40000,winc=400,binc=400` | 90 | off |
| Known gain | `2e1cb3957eae` | the quiescence build | `[fast]`'s, then `[confirm]`'s | 4,000 | on |
| Reversed order | the quiescence build | `2e1cb3957eae` | `[fast]`'s | 4,000 | on |
| Time abuse | `2e1cb3957eae` | the doubled-time build | `[fast]`'s | 4,000 | on |
| False passes | as self-play | as self-play | `wtime=2000,btime=2000,winc=20,binc=20` | 4,000, seven times | off |

Self-play names the same commit two ways, by 12 and by 40 hex digits, so that
the game files say which side is which.

How each number comes from a run:

- **The result, W/L/D, Elo and its interval, and time losses:** the run's
  `complete` line; `terminations.timeout` counts the games lost on time.
- **Pairs:** a run's `.eval.json` files grouped by `start_fen`. A pair's score
  is the test engine's points in its two games. The interval from pairs is the
  mean score ± 1.96 standard errors, the standard error coming from the
  variance of the pair scores.
- **Replays:** a pair whose two games have the same moves.
- **Clock use:** each move's `clock_white_ms` and `clock_black_ms` in the
  `.eval.json` files. A move's time is the mover's clock before it, less its
  clock after it, plus the increment.
- **Load:** positions where a game's search took at least 150 ms, each set up
  again (`position fen <start_fen> moves <the moves before it>`) and searched
  by one engine alone with `go depth <the move's depth>`. The node counts must
  match the move's `nodes`; the speeds compare the `time` of that depth's
  `info` line with the move's `time_ms`.
- **Engines at once:** N engine processes, each given the same one of the
  engine README's four positions and sent `go movetime 10000` at the same
  moment. An engine's speed is the `nps` of the last depth it completed, and
  the median engine's is compared with one engine's alone in the same pass,
  for N from 1 to 10.
- **False passes over fixed-length runs:** the test engine's result in each
  game, in the order the runner scored them, from the run's `progress` lines.
  The runner's own `sprt_test` is applied after every game, as the runner does;
  at H0, H1 or 4,000 games that run ends, and the next starts from nothing at
  the next game.
- **Simulated runs:** games drawn at random, with the runner's `sprt_test`
  applied after each one, as the runner does, 20,000 runs a row. With the
  runner's interpreter, `sprt-runner/.venv/bin/python`:

  ```python
  import random

  from sprt_runner.sprt import SPRTDecision, elo_to_score, sprt_test


  def run(true_elo: float, draws: float, cap: int, rng: random.Random) -> tuple[str, int]:
      """One SPRT run at [fast]'s bounds over independent games: its decision and length."""
      score = elo_to_score(true_elo)
      p_win, p_loss = score - draws / 2, 1 - score - draws / 2
      wins = losses = drawn = 0
      for games in range(1, cap + 1):
          u = rng.random()
          if u < p_win:
              wins += 1
          elif u < p_win + p_loss:
              losses += 1
          else:
              drawn += 1
          result = sprt_test(wins, losses, drawn, 0.0, 10.0, alpha=0.05, beta=0.05)
          if result.decision is not SPRTDecision.CONTINUE:
              return result.decision.value, games
      return "inconclusive", cap
  ```

  The rows of pairs draw each pair's score for the test side instead, 0, ½,
  1, 1½ or 2 points, from the counts the runs measured, made symmetric so that
  neither side is favoured: 6.5, 53.5, 380, 53.5 and 6.5 from the self-play
  match's 500 pairs, and 418.5, 2,621, 7,921, 2,621 and 418.5 from the 28,000
  games' 14,000. A 1-point pair is a win and a loss as often as the runs' were
  (36% and 46%), and two draws otherwise. The pair's two games are scored in a
  random order.

## The builds made for the checks

Two local commits on top of `2e1cb39`, each changing only
`engines/lab-engine/`. To make them again, apply each diff to `2e1cb39` and
commit it: the runner builds commits, not a working tree. A rebuild has the
same tree as the commit the checks ran, which `git rev-parse <commit>^{tree}`
shows: `881e0a103d8d` for the quiescence search and `7d81687f6966` for the
doubled time.

The quiescence build passes the engine's unit tests and deep perft. The
doubled-time build passes the deep perft and fails only the three unit tests
that pin the time budget's values.

<details>
<summary>Quiescence search</summary>

```diff
diff --git a/engines/lab-engine/src/lab_engine/search.py b/engines/lab-engine/src/lab_engine/search.py
index 4f8acd5..0d09efc 100644
--- a/engines/lab-engine/src/lab_engine/search.py
+++ b/engines/lab-engine/src/lab_engine/search.py
@@ -7,7 +7,7 @@ valuable attacker, then quiet moves. A leaf is scored by ``evaluate``.
 
 It is plain on purpose, so that the autoresearch loop has room to improve it
 and each gain can be traced to one change. It has no transposition table, no
-quiescence search, no null-move pruning and no reductions, and it doesn't
+null-move pruning and no reductions, and it doesn't
 score draws by repetition or the fifty-move rule. The runner still applies
 those rules to the game.
 
@@ -141,6 +141,63 @@ def order_moves(board: Array, moves: Array, keys: Array, count: int, pv_move: in
         keys[j + 1] = key
 
 
+@compiled(
+    f"int64({VECTOR}, {VECTOR}, int64, int64, int64, {TABLE}, {TABLE}, {TABLE}, {TABLE}, {VECTOR})"
+)
+def quiescence(
+    board: Array,
+    state: Array,
+    ply: int,
+    alpha: int,
+    beta: int,
+    moves: Array,
+    keys: Array,
+    undo: Array,
+    pv: Array,
+    control: Array,
+) -> int:
+    """Search captures and promotions until the position is quiet; return its score.
+
+    The side to move may stand pat on the static score, so the score is at
+    least that. Checks aren't extended and mates aren't detected here.
+    """
+    control[NODES] += 1
+    pv[ply, 0] = 0
+    if control[INTERRUPTIBLE] != 0 and (
+        control[STOP] != 0 or control[NODES] >= control[NODE_LIMIT]
+    ):
+        control[ABORTED] = 1
+        return 0
+    stand_pat = evaluate(board, state[SIDE])
+    if stand_pat >= beta:
+        return stand_pat
+    if stand_pat > alpha:
+        alpha = stand_pat
+    if ply >= MAX_PLY:
+        return alpha
+    count = generate_moves(board, state, moves[ply])
+    order_moves(board, moves[ply], keys[ply], count, NO_MOVE)
+    for i in range(count):
+        if keys[ply, i] < CAPTURE_FIRST:
+            break  # the rest are quiet moves
+        move = moves[ply, i]
+        make_move(board, state, move, undo[ply])
+        if mover_in_check(board, state):
+            unmake_move(board, state, move, undo[ply])
+            continue
+        score = -quiescence(
+            board, state, ply + 1, -beta, -alpha, moves, keys, undo, pv, control
+        )
+        unmake_move(board, state, move, undo[ply])
+        if control[ABORTED] != 0:
+            return 0
+        if score > alpha:
+            alpha = score
+            if alpha >= beta:
+                break
+    return alpha
+
+
 @compiled(
     f"int64({VECTOR}, {VECTOR}, int64, int64, int64, int64, "
     f"{TABLE}, {TABLE}, {TABLE}, {TABLE}, {VECTOR}, {VECTOR})"
@@ -184,6 +241,8 @@ def alpha_beta(
     Returns:
         The score. Meaningless once ``control[ABORTED]`` is set.
     """
+    if depth == 0:
+        return quiescence(board, state, ply, alpha, beta, moves, keys, undo, pv, control)
     control[NODES] += 1
     pv[ply, 0] = 0
     if control[INTERRUPTIBLE] != 0 and (
@@ -191,8 +250,6 @@ def alpha_beta(
     ):
         control[ABORTED] = 1
         return 0
-    if depth == 0:
-        return evaluate(board, state[SIDE])
 
     count = generate_moves(board, state, moves[ply])
     order_moves(board, moves[ply], keys[ply], count, previous_pv[ply])
```

</details>

<details>
<summary>Doubled time per move</summary>

```diff
diff --git a/engines/lab-engine/src/lab_engine/timeman.py b/engines/lab-engine/src/lab_engine/timeman.py
index 1617f85..f85a3c6 100644
--- a/engines/lab-engine/src/lab_engine/timeman.py
+++ b/engines/lab-engine/src/lab_engine/timeman.py
@@ -64,5 +64,5 @@ def clock_budget(remaining_ms: int, increment_ms: int, moves_to_go: int | None)
     """
     available = max(remaining_ms - MOVE_OVERHEAD_MS, 0)
     moves = moves_to_go if moves_to_go is not None and moves_to_go >= 1 else DEFAULT_MOVES_TO_GO
-    soft = min(available, remaining_ms // moves + increment_ms * 3 // 4)
+    soft = min(available, 2 * (remaining_ms // moves + increment_ms * 3 // 4))
     return TimeBudget(soft_ms=soft, hard_ms=min(available, 3 * soft))
```

</details>

