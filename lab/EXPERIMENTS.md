# Lab experiments

Written by `lab log` from the ledger on lab/main at `4a2bc3ca5d79`. Don't edit it: `lab log` writes it afresh each time.

An attempt's title, hypothesis and commit message were written before its test, by whoever proposed the change, so a result they claim is only a claim. The verdicts and results come from the ledger, and `lab report` prints any warnings about it. Only what the lab recorded is here: no refusals, and no run still going.

| # | Experiment | Verdict | Fast SPRT (Elo) | Confirmation (Elo) | Hours |
|---|---|---|---|---|---|
| 1 | Anchor run | milestone 1 |  |  | 0.1 |
| 2 | Quiescence search: play out captures before scoring a position | accepted | +169.1 [+127.3, +216.1], 124 games | +239.9 [+188.6, +302.4], 122 games | 0.6 |
| 3 | Transposition table: remember positions already searched | accepted | +164.7 [+121.8, +212.8], 145 games | +262.2 [+209.1, +328.4], 116 games | 0.6 |
| 4 | Null-move pruning: pass first when already ahead | accepted | +108.4 [+72.7, +146.5], 225 games | +92.6 [+59.4, +127.6], 288 games | 1.3 |
| 5 | Late-move reductions: search late quiet moves a ply less deep | accepted | +170.6 [+126.2, +221.0], 156 games | +138.7 [+98.7, +182.6], 174 games | 0.8 |
| 6 | History heuristic: try quiet moves that caused cutoffs first | accepted | +78.9 [+48.5, +110.7], 282 games | +77.0 [+47.1, +108.1], 275 games | 1.3 |
| 7 | Anchor run | milestone 2 |  |  | 0.4 |

## 1. Anchor run: milestone 1

- **Result:** milestone 1: lab/main at ee607b3d03e5 is clearly stronger than random-engine: +969.7 \[+837.9, +inf]
- **Against random-engine:** W 397 L 0 D 3, Elo +969.7 [+837.9, +inf]
- **Run:** 2026-12-17 17:23 UTC, 0.1 hours, harness commit `8023c9121ead`

## 2. Quiescence search: play out captures before scoring a position: accepted

**Hypothesis:** Playing out captures and promotions at the end of each line, instead of counting the pieces in the middle of an exchange, removes a horizon error that swings the score by about 240 centipawns from one depth to the next, so the engine should choose better moves even though it searches about 0.4 plies less deep.

**Commit message:**

```text
The search stopped at a fixed depth and counted the pieces there, so
whoever moved last could take anything for free. At depth 1 it took a
protected pawn with its queen and scored that +803. Now each line ends
in quiescence(), which goes on with captures and promotions only, the
most valuable victim first, until neither side gains by another. The
side to move never has to capture: it can settle for the evaluation.
generate_captures() writes just those moves, which makes the whole
search 37% faster than picking them out of every move.

Why it should help: the error at the horizon was bigger than anything
else the evaluation has to say. Over 36 opening and middlegame
positions, the score moved by a median of about 240 centipawns from each
depth to the next, towards whoever moves last. Now it moves by 10.
Better leaves should also make later changes worth more, since null-move
pruning, reductions and a trained evaluation all rely on them.

Expected gain: 100 Elo or more. That's a judgement from the numbers
below, not a measurement.

Measured, before and after:
- Where the two engines chose different moves (129 of 239 positions, at
  the budget of 10 s + 0.1 s), the old search's preference between the
  two at depth 7 barely agreed with its own at depth 8 (correlation
  0.27). With quiescence it does (0.90).
- By a depth-8 search with quiescence, the moves chosen give away 13
  centipawns on average before and 5 after. That judge is the new search
  itself, and the old one prefers its own moves (16 against 20), so it's
  a sign of a gain, not its size.
- Mean depth over those positions: 6.89 and 6.45 at 10 s + 0.1 s, 7.63
  and 7.23 at 40 s + 0.4 s.
- Depth and nodes per second after a 10-second search:
    initial position   depth 7 at 6.3 M, then depth 8 at 3.8 M
    Kiwipete           depth 8 at 4.6 M, then depth 6 at 5.1 M
    Position 6         depth 7 at 6.2 M, then depth 7 at 5.4 M
    Position 3         depth 11 at 7.6 M, then depth 10 at 5.6 M
- Tactical test positions solved at 10 s + 0.1 s: 36 and 37 of 52.
- Depth 1 can't be interrupted, so its longest time matters: 0.1 ms and
  3 ms, over those 239 positions and ten full of captures.
- Time spent per move, time to readyok and perft speed: about the same.
- The score equals an unpruned minimax over legal captures, written
  separately, in all 143 positions small enough to compare.

Tried and left out. Searching every reply to a check in quiescence took
60% longer to reach depth 5 and changed 25 of the 239 moves, for no
clear gain (giving away 4 centipawns rather than 5, on positions taken
from its own lines). Delta pruning, with a margin of 200, took 6% less
time and changed one move. Skipping captures that lose material is still
to try.

No existing test changed what it checks. One list of positions in
test_movegen.py now has a name, so that two tests can share it.

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>
```

- **Result:** accepted: fast SPRT H1 after 124 games: W 61 L 5 D 58, LLR 2.96; confirmation SPRT H1 after 122 games: W 79 L 6 D 37, LLR 2.96
- **Changed:** README.md, src/lab\_engine/movegen.py, src/lab\_engine/search.py, tests/test\_movegen.py, tests/test\_search.py (`git show 5cebeb139667`)
- **Run:** 2026-12-17 18:55 UTC, 0.6 hours, harness commit `8023c9121ead`

## 3. Transposition table: remember positions already searched: accepted

**Hypothesis:** Keeping what the search finds in each position in a table, so that it can try the best move first the next time and skip searches whose answer it already has, reaches the same depth about four times sooner, so in play the engine should look a ply or more deeper and choose better moves.

**Commit message:**

```text
The search met the same positions again and again: by another order of
the same moves, at its next depth, and at the next move of the game.
Each time it searched them from nothing. Now a table keeps what it found
in each position: the best move, the score and the depth. The next time,
that move is tried first, and if the earlier search went at least as
deep and its score settles the question, there's nothing left to search.

Why it should help: nearly all the answers stay the same, and they come
sooner. In 234 positions from famous games between people, the search
reaches depth 7 in 3.9 times less time, with the same move and score in
230 of them. In play that buys a ply or more of extra depth.

Expected gain: about 100 Elo. That's a judgement from the numbers below,
not a measurement.

Measured, before and after. The depths and moves come from searches with
the limits of the first move at each time control, nine at a time:
- Mean depth at 10 s + 0.1 s, then at 40 s + 0.4 s:
    game positions                6.55 to 7.65, then 7.36 to 8.74
    those with 20 or more pieces  0.9 deeper, then 1.1 deeper
    random two-move openings      7.00 to 7.25, then 7.67 to 8.13
- The engines chose different moves in 39 and 37 of the game positions.
  A search nine plies past each move preferred the new engine's in 27
  and 24, and the old one's in 6 and 7, by 54 +- 27 and 22 +- 7
  centipawns on average. The judge is the new engine, but the old one,
  eight plies past each move, agrees on the first set: 26 to 8, by
  25 +- 19.
- Depth and nodes per second after a 10-second search:
    initial position   depth 8 at 3.7 M, then depth 9 at 3.8 M
    Kiwipete           depth 6 at 4.9 M, then depth 9 at 4.6 M
    Position 6         depth 7 at 5.3 M, then depth 9 at 5.0 M
    Position 3         depth 10 at 5.4 M, then depth 14 at 4.8 M
- About the same: the longest overrun of the hard limit (10 ms), depth
  1, which can't be interrupted (under 1 ms), and time to readyok
  (0.86 s and 0.87 s). Memory goes from 141 MB to 226 MB.
- In 27,000 searches, cut short at random points with the table full of
  other positions, all 126,731 lines reported were legal, and every mate
  was as far off as its score said.

It helps least near the start of a game, where most positions are new
and quiet moves are still tried in the order they're generated.

Design choices, each measured:
- Positions share slots in pairs, one for the deepest result and one for
  the latest. Over random walks of 90 plies, that searched 8.48 plies
  deep. Always keeping the latest gave 8.33, and the deepest 8.31.
- 2**21 slots. Half as many lose 0.05 plies at 40 s + 0.4 s, and twice
  as many gain nothing.
- The key is made from nothing at each position of the main search.
  Keeping it up to date in make_move() would save 3% of the time.
- The stored move replaces the last depth's best line. Falling back on
  that line where the table has no move takes 11% longer on the game
  positions, though 16% less on the two-move openings.

Tried and left out:
- Using the table in quiescence() too: 0.25 plies shallower, since every
  node there then pays for a key and a look in memory.
- Null-move pruning instead of the table, with a reduction of 3: 0.79
  plies deeper at 10 s + 0.1 s rather than 1.10, and where its moves
  differ from the old engine's, 19 are better and 14 worse. But it
  reaches depth 7 four times sooner in the two-move openings, where the
  table helps least.
- Killers and history instead of the table: depth 7 in 1.5 times less
  time.

Two existing process tests now wait for depth 8 rather than 7 before
they send stop or isready. They check that a long depth doesn't hold the
GIL, and depth 8 isn't long any more: an engine that did hold it passed.
The docstring of TestOrderMoves says which move now comes first. No
other existing test changed.

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>
```

- **Result:** accepted: fast SPRT H1 after 145 games: W 76 L 12 D 57, LLR 2.96; confirmation SPRT H1 after 116 games: W 78 L 4 D 34, LLR 2.96
- **Changed:** README.md, src/lab\_engine/search.py, src/lab\_engine/table.py, src/lab\_engine/uci.py, src/lab\_engine/zobrist.py and 5 more (`git show 862f588661a8`)
- **Run:** 2026-12-17 21:18 UTC, 0.6 hours, harness commit `8023c9121ead`

## 4. Null-move pruning: pass first when already ahead: accepted

**Hypothesis:** Before trying the moves of a position, a side whose evaluation already reaches beta passes and searches the reply three plies less deep, and stops there if the score still holds; that reaches the same depth about 3.6 times sooner, about a ply deeper at the lab time controls, so the engine should choose better moves.

**Commit message:**

```text
The search tried every move in every position it reached, even where
the side to move was already doing better than the opponent would allow,
and one good move was all it needed. Now such a side first passes: it
hands the move to the opponent and searches the reply three plies less
deep than the reply to a move. If the opponent, moving twice in a row,
still can't bring the score below beta, some real move would almost
surely hold it too, and the position needs no more search. It never
passes in check, with fewer than three plies left, or with only pawns
and a king, where zugzwang can make passing better than any move.

Why it should help: positions like that are a large part of every
search, and a shallow search after a pass now settles most of them. Over
250 positions from opening theory and famous games between people, the
search reaches depth 8 in 3.6 times less time (geometric mean), with 3.5
times fewer nodes. In play that buys about a ply.

Expected gain: about 60 Elo. That's a judgement from the numbers below,
not a measurement.

Measured, before and after. The depths and moves come from searches with
the limits of the first move at each time control, nine at a time, over
256 positions from 40 opening lines, six famous games and five of the
perft positions:
- Mean depth at 10 s + 0.1 s, then at 40 s + 0.4 s:
    all positions                 7.03 to 7.93, then 7.98 to 9.08
    those with 20 or more pieces  6.91 to 7.76, then 7.86 to 8.90
- At 10 s + 0.1 s, the old engine's move is the one it chooses at
  40 s + 0.4 s in 212 of the 256 positions; the new engine's in 226.
- The engines chose different moves in 46 and 45 positions. The old
  engine, searching nine plies past each move, preferred the new
  engine's in 20 and 30, and its own in 15 and 10, by 3 +- 9 and 7 +- 9
  centipawns on average. That judge is barely deeper than the new
  engine at 40 s + 0.4 s, so this is weak evidence either way.
- Depth and nodes per second after a 10-second search:
    initial position   depth 9 at 3.8 M, then depth 9 at 3.5 M
    Kiwipete           depth 9 at 4.5 M, then depth 11 at 4.8 M
    Position 6         depth 9 at 5.0 M, then depth 11 at 4.8 M
    Position 3         depth 14 at 4.8 M, then depth 16 at 4.7 M
  From the start, depth 9 takes 2.6 s rather than 8.2 s.
- About the same: the longest overrun of the hard limit (13 ms), depth
  1, which can't be interrupted and never passes, and peak memory (217
  MB and 216 MB). Time to readyok goes from 0.85 s to 0.89 s.
- In 19,915 searches cut short at random points along random walks, with
  the table full of other positions, all 82,106 lines reported were
  legal. All 368 mates reported were real: a search without passing, one
  ply deeper than each needed, found the same mate in 367, and a nearer
  one in the last.

What it costs: a side that passes doesn't see a threat that only a move
of its own would meet, until the search goes deeper. That nearer mate
was missed so: the side being mated, 15 pawns down but at its very low
beta, passed, and the quiescence search after the pass can't see a quiet
mate. In Kasparov-Topalov, 1999, after 28...Qxd5, the old engine prefers
29.Ra7 from depth 8 and the new one only at depth 11, though the old one
doesn't see why it's good until depth 10.

Design choices, each measured:
- The reply to a pass three plies less deep than a move's, rather than
  two: 0.14 plies deeper at both time controls, with moves about as good
  by both measures above. Raising it with the depth, or to three only
  from depth 7, made no clear difference at these depths.
- Passing only with three or more plies left. Passing with two as well
  was 0.1 plies deeper, but its moves at 10 s + 0.1 s matched the old
  engine's at 40 s + 0.4 s less often: in 220 positions rather than 227.
- The result of a pass is kept in the table, like any other result. It
  saves 1% of the nodes.

No existing test changed. The table's test, which compares scores with a
search that remembers nothing, still passes, and passes do happen in its
four-ply searches. The two process tests that wait for depth 8 still
catch an engine that holds the GIL: depth 9 from the start takes about
2 s, and a build without nogil failed both.

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>
```

- **Result:** accepted: fast SPRT H1 after 225 games: W 105 L 37 D 83, LLR 2.97; confirmation SPRT H1 after 288 games: W 137 L 62 D 89, LLR 2.96
- **Changed:** README.md, src/lab\_engine/movegen.py, src/lab\_engine/search.py, tests/test\_movegen.py, tests/test\_search.py (`git show ad799a37ec85`)
- **Run:** 2026-12-17 23:06 UTC, 1.3 hours, harness commit `8023c9121ead`

## 5. Late-move reductions: search late quiet moves a ply less deep: accepted

**Hypothesis:** Searching each quiet move tried after the first three a ply less deep first, away from the root and with three or more plies left, and again to full depth only when that shallower search shows it beating the best move so far, reaches the same depth about 4.6 times sooner and about two plies deeper at the lab time controls, so the engine should choose better moves.

**Commit message:**

```text
The search gave every move the same depth, though it tries them in order
of promise, and a quiet move that comes after the first few rarely beats
the ones before it. Now such a move, from the fourth on, is first
searched a ply less deep, with a window that asks only whether it beats
the best move so far. Nearly always it doesn't, and that's all the
search needs to know about it. If it does, it's searched again to full
depth. Captures, promotions, checks, moves out of check and moves with
fewer than three plies left are always searched in full, and so is every
move at the root, since those are the ones the engine chooses between.

Why it should help: most of the search goes into such moves, and the
shallower search settles nearly all of them. Over 282 positions from 44
opening lines, six famous games and five of the perft positions, the
search reaches depth 8 in 4.6 times less time (geometric mean, over the
262 positions where both engines got there at 40 s + 0.4 s). In play
that buys about two plies.

Expected gain: about 70 Elo. That's a judgement from the numbers below,
not a measurement.

Measured, before and after. The depths and moves come from searches with
the limits of a game's first move at each time control, nine at a time,
each with an empty table:
- Mean depth at 10 s + 0.1 s, then at 40 s + 0.4 s:
    all 282 positions             7.91 to 9.66, then 8.99 to 11.34
    those with 20 or more pieces  7.81 to 9.54, then 8.90 to 11.23
  At the next move, two plies down each engine's own line and with the
  table its first search left: 8.14 to 10.02 at 10 s + 0.1 s.
- Time to reach a depth, at 40 s + 0.4 s: depth 6 in 2.0 times less,
  depth 8 in 4.6 times less, depth 10 in 4.9 times less.
- The engines chose different moves in 78 positions at 10 s + 0.1 s and
  79 at 40 s + 0.4 s. The old engine, searching ten plies past each move,
  preferred the new engine's in 36 and 47, and its own in 26 and 18, by
  4.0 +- 1.5 and 1.1 +- 3.0 centipawns on average. The second mean is
  mostly one position: in Kasparov-Topalov, 1999, after 32...Kxb4, the
  new engine plays Kasparov's 33.c3+ and the old one 33.Bd7, and ten
  plies past c3+ is two short of 39.Qxh8, which shows why it's good. The
  judge is barely deeper than the new engine, so this is weak evidence,
  though it's the old engine's view.
- At 10 s + 0.1 s, the old engine's move is the one it chooses at
  40 s + 0.4 s in 231 of the 282 positions; the new engine's in 223. The
  new engine's two searches are further apart: 1.7 plies, not 1.1.
- Depth and nodes per second after a 10-second search:
    initial position   depth 9 at 3.75 M, then depth 13 at 3.62 M
    Kiwipete           depth 11 at 5.04 M, then depth 13 at 4.60 M
    Position 6         depth 11 at 4.97 M, then depth 13 at 4.81 M
    Position 3         depth 16 at 4.92 M, then depth 21 at 4.58 M
  From the start, depth 9 takes 0.45 s rather than 2.5 s.
- About the same: the longest overrun of the hard limit (12.5 ms, and
  12.7 ms before), depth 1, which can't be interrupted and reduces
  nothing, and time to readyok (median 0.83 s and 0.82 s).
- In 18,027 searches cut short at random points along random walks, with
  the table full of other positions, all 128,453 lines reported were
  legal, and each of the 702 mates claimed for the side to move was
  played out by its line, in as many plies as its score said.

What it costs: away from the root, a quiet move whose point only shows
deeper is seen a depth later. So `go mate n`, which searches 2n plies,
can miss a mate in n with such a move in it. The README and uci.py's
docstring now say so.

Design choices, each measured with the same positions and judge:
- Every move at the root in full. Reducing there too went 0.6 plies
  deeper at both time controls, with moves about as good (the judge
  preferred them in 39 positions and the old engine's in 23, by 2.9 +-
  1.9). But then the tests' mate in two, whose first move is a quiet one
  late in the order, shows at depth 5 rather than 4, and the scores stop
  matching those of a search without the table, which another test
  checks: the table's move, tried first, changes which moves are late.
- A ply less, however deep and however late. Two plies for the tenth
  move on, with six or more plies left, went 0.4 plies deeper at 10 s +
  0.1 s and 0.7 at 40 s + 0.4 s, with moves about as good (36 better, 24
  worse, by 2.7 +- 1.6). But quiet moves are tried in the order they're
  generated, square by square, so how late one comes says little about
  it yet.

Existing tests that changed:
- Two tests of the table count nodes, and the first search now costs
  less, so they search deeper. Kiwipete again at depth 6 rather than 5:
  21 times fewer nodes the second time, where depth 5 gives 10.0, just
  short of the 10 asked. The next move at depth 8 then 5 rather than 6
  then 4: 6.3 times fewer, where the old depths give 1.6, since the first
  search reduced late moves there and the second, at its root, doesn't.
  Both still fail with a table that remembers nothing.
- The two process tests that send stop and isready during a long depth
  now wait for depth 10 rather than 8. Depth 9 from the start now takes
  0.23 s, and a build without nogil passed both at depth 8. At depth 10,
  where the next depth takes 2.6 s, it fails both.
No other existing test changed what it checks.

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>
```

- **Result:** accepted: fast SPRT H1 after 156 games: W 88 L 17 D 51, LLR 2.95; confirmation SPRT H1 after 174 games: W 87 L 21 D 66, LLR 2.96
- **Changed:** README.md, src/lab\_engine/search.py, src/lab\_engine/uci.py, tests/test\_engine\_process.py, tests/test\_search.py (`git show 38bee47cfa06`)
- **Run:** 2026-12-18 01:43 UTC, 0.8 hours, harness commit `8023c9121ead`

## 6. History heuristic: try quiet moves that caused cutoffs first: accepted

**Hypothesis:** Trying first, among each position's quiet moves, those that caused the most cutoffs elsewhere in the same search (each counted by the square of the depth left), instead of in generated order, reaches the same depth 1.5 to 1.7 times sooner, about two thirds of a ply deeper at the lab's time controls, and makes late-move reductions fall on worse moves, so the engine should choose better moves.

**Commit message:**

```text
The search tried quiet moves in the order they were generated, square by
square, so which came first, and which came late enough to be searched a
ply less deep, said nothing about them. Now each time a quiet move causes
a cutoff, the search adds the square of the depth left to a history kept
for that piece on that square, and in every position it tries the quiet
moves with the most history first. A move that met a threat or made a
good move in one position often does so in the next, which differs only
in some detail. The history starts again with each search.

Why it should help: quiet moves cause many cutoffs, and the search found
them late. Searching 189 positions ten plies deep, the old engine had 23%
of its cutoffs from a quiet move, only a tenth of them the table's move.
The move that cut came on average as the 6.25th legal move tried, and in
48% of cases the fourth or later. Every move tried before it costs a
search, and late-move reductions fell on whatever came fourth. Now the
search reaches the same depth 1.5 to 1.7 times sooner, which in play is
about two thirds of a ply deeper.

Expected gain: about 40 Elo. That's a judgement from the numbers below,
not a measurement.

Measured, before and after, over 189 positions: 175 from 44 opening
lines, the six perft positions and eight endgames. The searches ran nine
at a time, each with an empty table:
- Time to reach a depth, geometric mean over the 188 positions where
  both engines got there (in the other, both see mate at depth 2): depth
  8 in 1.48 times less, depth 10 in 1.54 times less, depth 12 in 1.74
  times less, with 1.93 times fewer nodes. 17 of the 188 took longer to
  reach depth 12, at most 1.33 times as long.
- Mean depth with the limits of a game's first move: 9.74 to 10.31 at
  10 s + 0.1 s, then 11.38 to 12.16 at 40 s + 0.4 s. At the next move,
  two plies down each engine's own line and with the table its first
  search left: 10.16 to 10.70 at 10 s + 0.1 s.
- The engines chose different moves in 43 positions at 10 s + 0.1 s and
  54 at 40 s + 0.4 s. The old engine, searching twelve plies past each
  move, preferred the new engine's in 20 and 26, and its own in 15 and
  18, by 3.7 +- 1.2 and 3.2 +- 1.3 centipawns on average. The judge
  goes deeper than either engine did, and it's the old engine's view.
- At 10 s + 0.1 s, the old engine's move is the one it chooses at
  40 s + 0.4 s in 139 of the 189 positions; the new engine's in 142.
- Depth and nodes per second after a 10-second search, one engine alone:
    initial position   depth 13 at 3.74 M, then depth 14 at 3.40 M
    Kiwipete           depth 13 at 4.69 M, then depth 13 at 4.05 M
    Position 6         depth 13 at 4.84 M, then depth 13 at 4.39 M
    Position 3         depth 21 at 4.69 M, then depth 22 at 4.00 M
  A second run of both was about 4% slower for each, with the same
  ratios to within 2%.
  From the start, depth 13 takes 2.2 s rather than 9.2 s.
- About the same: time to readyok (median 0.81 s over 11 starts each),
  the longest overrun of the hard limit (10.3 ms, and 14.2 ms before,
  over 567 searches), and depth 1, which can't be interrupted (0.34 ms
  at most, before and after).
- In 14,245 searches cut short at random points along random walks,
  with the table full of other positions, all 67,817 lines reported were
  legal, and each of the 219 mates claimed for the side to move was
  played out by its line, in as many plies as its score said.

What it costs: sorting the quiet moves takes about a tenth of the nodes
per second. Where captures settle nearly everything, the history has
little to give: in Kiwipete only 10 of the 12,829 cutoffs of the old
engine's six-ply search come from quiet moves, and depth 12 now takes
11% longer.

Design choices, each measured with the same positions:
- History rather than killer moves, two a ply, tried after the captures.
  As first drafts of each, killers reached depth 12 in 1.77 times less
  time and history in 1.83. Both together reached depth 10 in 1.67 times
  less, history alone in 1.63 and killers alone in 1.57: they find much
  the same moves, so this has history only.
- A history for each piece and the square it goes to, rather than for
  each side and both squares: the same time to depth (0.99), in a table
  of 13 by 120 rather than 240 by 120.
- A new history for each search. Keeping it from one search to the next
  reached 10.74 plies at the next move, and starting again 10.76.
- Only the move that cut gains. Also counting against the quiet moves
  tried before it made no difference (1.00).
- A plain sum. Holding it within a bound gave the same nodes, to within
  1%.
- The quiet moves sorted in a second pass, after order_moves. Sorting
  them in its one pass was 4% quicker to the same depth, with the same
  nodes, but then the quiescence search, which has no quiet moves, would
  need the history too, and the history a bound to stay below the keys
  of captures.

Existing tests that changed:
- test_uci's test that the engine remembers its searches until
  ucinewgame now asks for 5 times fewer nodes the second time, not 10.
  Four plies from the start, the first search now takes 1,743 nodes
  rather than 3,363, and the second, which the table settles, 214 as
  before: 8.1 times fewer rather than 15.7. A table that remembers
  nothing still fails it.
- The two process tests that send stop and isready during a long depth
  now wait for depth 13 rather than 10. From the start, depth 11 now
  comes 0.3 s after depth 10, and a build without nogil passed both at
  depth 10. At depth 13, where the next depth takes 6.2 s, it fails
  both.
- The three tests that call alpha_beta themselves give it an empty
  history. What they check is unchanged.
No other existing test changed what it checks. The test of late-move
reductions that expects a6, a5 and b6 to be searched in full after Na3
passes as it was: tried first elsewhere, they're the moves that gained
history. The test that forgetting makes the next search start from
nothing fails if the history is kept from one search to the next.

order_moves's insertion sort moved into sort_moves, which
order_quiet_moves shares. It sorts as before.

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>
```

- **Result:** accepted: fast SPRT H1 after 282 games: W 113 L 50 D 119, LLR 2.95; confirmation SPRT H1 after 275 games: W 105 L 45 D 125, LLR 2.97
- **Changed:** README.md, src/lab\_engine/search.py, tests/test\_engine\_process.py, tests/test\_search.py, tests/test\_uci.py (`git show 1ed898d6e132`)
- **Run:** 2026-12-18 03:40 UTC, 1.3 hours, harness commit `8023c9121ead`

## 7. Anchor run: milestone 2

- **Result:** milestone 2: lab/main at 63ef157d7570 is clearly stronger than milestone 1: +507.0 \[+455.7, +576.9]
- **Against random-engine:** W 400 L 0 D 0, Elo +inf [+inf, +inf]
- **Against milestone 1:** W 363 L 4 D 33, Elo +507.0 [+455.7, +576.9]
- **Run:** 2026-12-18 05:00 UTC, 0.4 hours, harness commit `8023c9121ead`
