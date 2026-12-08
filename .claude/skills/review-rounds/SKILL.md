---
name: review-rounds
description: How to run PR review rounds and fix rounds in chess-vibe so they converge. Use it whenever a session reviews a PR (a first pass, or a re-review after fix commits), writes review findings or suggested fixes, gives a merge verdict, or fixes review findings as the PR's author. That includes when the user only says "review this", "re-review", "is it good to merge", "address the comments", or runs /code-review.
---

# Review rounds that converge

Later review rounds mostly find three things:
- bugs in code written to fix earlier findings;
- the case next to the one a fix closed;
- regressions from the reviewer's own suggested fixes.

These practices keep each round smaller than the last.

## Before the first review

- **Agree the support matrix in the PR description:** the minimum git version, the platforms, whether runs may share a commit or a checkout, and whether the devcontainer and the host both run it. Findings outside the matrix are notes, not blockers.
- **For a risky PR, propose two independent first passes**, merged into one review. A PR is risky if it deletes, kills, locks, or decides what's safe to remove. A single pass misses a lot.

## Reviewing

- **Review side changes as hard as the headline.** For each call, flag or command the PR replaces, list what the old one did, then check each behaviour is kept or dropped on purpose.
- **Check versions.** Check each new git flag, subcommand or output format against git's release notes, and each Python API against the project's Python version.
- **Run the advice the code prints.** Build each state that prints advice, and follow the advice literally.
- **Follow the process tree** for anything that signals, waits or cleans up. That includes the backend's cancel and shutdown, Ctrl-C on `make dev`, and terminals with background process groups.

## Writing findings

- **State the rule that must hold, and the whole class of cases it covers, then the repro.** Authors fix what you name.
- **Suggest the rule, not just a mechanism.** If you propose a mechanism, prototype it and run the suite first, or say what it might break. Prefer fixes that defer to the tool, such as git's own warning or refusal, over new logic.
- **Mark each finding's origin:** the original change, fix code, or a gap in an earlier finding's fix.
- **Lead the review body with the severity trend**, not the count.
- **Post the findings on the PR** for the session that wrote it, and show the user the exact text first.

## Re-reviewing fix commits

- **Re-run every earlier repro,** then walk each finding's class one step past what the fix covered.
- **List the mechanisms the fix commit adds,** such as new process handling, fallbacks, parsers or advice, and review each at full depth.
- **Use a stopping rule.** When the important findings left are rare edge cases with small, well-understood fixes, recommend fixing just those and checking exactly those fixes, not another full pass. Say so in the merge verdict.

## Fixing findings, as the author

- **Fix the class.** Write a failing test for each case in it, then fix.
- **Keep fix commits small:** one finding or class per commit, and no new mechanisms. Fallbacks, polish and lower-priority items go to follow-ups.
- **Ask git instead of re-implementing it.** When a state can't be decided safely, refuse it rather than handling it.
- **Keep printed advice minimal**, and test it by running it.
- **Run `make test-integration` locally before pushing.** PR CI skips the integration tests.

## Reproducing safely

- Signal only processes you started, by pid or by a group or session you created. Never send to 0, 1 or -1, and never use `pkill` or `killall`.
- Clear `GIT_DIR`, `GIT_WORK_TREE`, `GIT_INDEX_FILE` and the other repository variables before running git.
- Delete only inside your own work directory.
- Don't mutation-test code that sends signals or deletes files.
- Give each concurrent pytest run its own `--basetemp`, and `-p no:cacheprovider`.
