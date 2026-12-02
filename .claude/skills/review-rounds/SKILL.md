---
name: review-rounds
description: How to run PR review rounds and fix rounds in chess-vibe so they converge, instead of every round finding another fifteen problems. Use it whenever a session reviews a PR (a first pass, or a re-review after fix commits), writes review findings or suggested fixes, gives a merge verdict, or fixes review findings as the PR's author. That includes when the user only says "review this", "re-review", "is it good to merge", "address the comments", or runs /code-review.
---

# Review rounds that converge

Max-effort reviews here always find something. That's expected for code that handles git internals, signals and killed processes. But round after round shouldn't keep finding problems of the same weight. This skill sets out why review rounds on four stacked PRs didn't converge, and what reviewers and authors do differently because of it.

## What happened

The lab CLI had three review rounds, and the runner's worktree-reuse fix had three more. Every round hit the 15-finding cap.

- **Later findings were almost all in fix code.**
  - On the lab CLI, all 15 second-round findings traced to the first round's fixes: gaps the fixes left, bugs in them, and one new mechanism that brought six findings by itself.
  - On the runner fix, the second round found 4 problems the first commit already had. The third round found none of those: 8 of its findings were in new fix code, 5 were gaps in fixes, and 2 came from the reviewer's own suggestions.
- **Severity fell while the count didn't.** Important findings went from 10 to 7 to 5 on one PR, and from 6 to 5 to 3 on the other. The triggers went from "a cancelled build" to "two checkouts running at once". The cap hid this.
- **One pass misses about a third.** Two independent max-effort reviews of the same head found 13 findings, then 7 more.
- **Reviewer suggestions shipped regressions:**
  - "Give the build its own process group" froze builds at terminal prompts.
  - "Collapse the advice for damaged worktrees" pointed users at the wrong git directory.
  - "Count only the engines the run plays" refused kept worktrees that the previous head reused.
  - A suggested wording for the agent doc was imprecise.

## Why rounds don't converge

1. **Fix commits are as big as the change, and they add mechanisms.** The runner PR's diff grew from 151 KB to 324 KB over two fix rounds. Each new mechanism brings edge cases of its own, and the next max-effort pass finds them. Examples are a pending record, processes in sessions of their own, taking over SIGINT, a fallback parser and an advice builder.
2. **Fixes close the scenario, not the class.** Each round walked one step further along the same line:
   - A commit "held" by the run's own worktree, then by other runs' or prunable worktrees, then by worktrees in another checkout.
   - A name that's both a branch and a tag, then case variants on APFS, `@{-1}`, and root refs.
   - A cancel waiting on git, then on hooks and pipes, then on a SIGINT and SIGTERM pair.

   A finding that describes one repro invites a fix for that one repro.
3. **Re-implementing the tool's own rules has no end.** Hand-rolled ref disambiguation, lock detection from porcelain output, and rules for which ignored files are build output each grew edge cases. Asking git itself closes the whole class: its warning that a name is ambiguous, or its own refusal.
4. **Suggested fixes go unreviewed.** A mechanism a reviewer proposes is code nobody checks until the next round.
5. **Real misses cluster in two places:**
   - Side changes made alongside the headline. Switching from `git worktree add <name>` to `git rev-parse` silently changed which ref a name means, and dropped git's guess of a remote branch.
   - Version assumptions. `git worktree list -z` needs git 2.36.
6. **There are more states than we test.** Worktree states, refs, signals, sessions, terminals, filesystems, git versions, and the devcontainer next to the host all multiply. The reviews ran on macOS with one git version, and PR CI skips the integration tests.
7. **The cap spreads the work out.** Items below the cap get fixed in the same commit, which adds more new code for the next round to review.

## Before the first review

- **Agree the support matrix**, and write it in the PR description. That covers the minimum git version, the platforms, whether two runs may share a commit or a repository's checkouts, and whether the devcontainer and the host both run it. Findings outside the matrix are notes, not blockers, and fixes don't need fallbacks for them.
- **For a risky PR, propose two independent first passes**, merged into one review. Risky means anything that deletes, kills, locks, or decides what's safe to remove. Two passes up front cost less than a third and fourth round later.

## Reviewing a change

- **Review the side changes as hard as the headline.** For each call, flag or command the PR replaces, write down what the old one did: implicit guesses, preferences, error text. Then check each behaviour is kept or dropped on purpose.
- **Check versions.** Check each new git flag, subcommand or output format against git's release notes, and each Python API against the project's Python version.
- **Run the advice the code prints.** Log text that tells a user what to run is code. Build each state that prints it in a scratch repository, and follow the advice literally. In the runner PR, every round found advice that lost data when followed.
- **Follow the process tree** for anything that signals, waits or cleans up. Check what the backend sends (`cancel_test`, `shutdown`), what Ctrl-C on `make dev` sends, and what the terminal does to a background process group.

## Writing findings

- **State the invariant and the class, then the repro.** For example, "a commit counts as held only by a ref, or by a HEAD that outlives every run", followed by the members of that class you know of. The author fixes what you name.
- **Suggest the invariant to satisfy.** If you also propose a mechanism, prototype it in a scratch clone and run the suite first, or say what it might break. Prefer fixes that hand the decision to the tool over new logic.
- **Mark each finding's origin:** the original change, fix code, or a gap left by an earlier finding's fix. That lets readers see whether the PR is converging.
- **Lead the review body with the severity trend**, not the count.
- **Post the findings on the PR** for the session that wrote it to fix, and show the user the exact text before posting.

## Re-reviewing fix commits

- **Re-run every earlier repro**, then walk each finding's class one step further than the fix did.
- **List the mechanisms the fix commit adds**, such as new process or signal handling, fallbacks, parsers and advice. Review each at full depth, since that's where the next round's findings come from.
- **Use a stopping rule.** Sometimes the important findings left are rare edge cases with small, well-understood fixes. Then recommend fixing just those, followed by a check of exactly those fixes rather than another full pass, and say so in the merge verdict. A full pass at maximum recall over new fix code will always find something.

## Fixing review findings, as the author

- **Fix the class.** Write a failing test for each member of the class, the reviewer's and your own, then fix.
- **Keep fix commits small and boring:** one finding, or one class, per commit, and no new mechanisms. Fallbacks, polish and items below the cap go to follow-ups. Every mechanism added in a fix round brought two to four findings in the next round.
- **Ask git instead of re-implementing it.** When a state can't be decided safely, refuse it rather than handling it.
- **Keep advice minimal.** For example: it's at this path, and don't delete it or prune until you've checked this. Test what the code prints by running it.
- **Run `make test-integration` locally before pushing.** PR CI skips the integration tests, and many of these paths are only covered there.

## Reproducing safely

Reviews here reproduce findings with real git, real signals and real deletion. Earlier runs killed processes they hadn't started, and deleted `/tmp`. Whoever runs a reproduction, a subagent included:
- signals only processes it started, by pid or by a group or session it created. It never sends to 0, 1 or -1, and never uses `pkill` or `killall`;
- clears `GIT_DIR`, `GIT_WORK_TREE`, `GIT_INDEX_FILE` and the other repository variables before running git;
- deletes only inside its own work directory;
- doesn't mutation-test code that sends signals or deletes files;
- gives each pytest run its own `--basetemp` and `-p no:cacheprovider` when several run at once.
