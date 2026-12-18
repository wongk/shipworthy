# Changelog

What changed in this implementation and why, newest first. Each entry names what prompted it: a missed pass bar, a failure on real work, or the operator's call. Build steps are the ones in the [README](README.md#status).

## December 18, 2026

- **Planning converges or escalates.** A plan took ten critic rounds to clear, and most rounds' blockers were in text the previous revision had added. A revision now checks its own new text against the code, the critic re-reviews only what changed and reports every blocker in one pass, and a plan still blocked after three rounds goes to the operator instead of being revised again.
- **Pull request summaries are written for reviewers.** The old summary restated the plan in detail and told a reviewer little. The implementer now writes why the change exists, its highlights and where to focus, in under 120 words. The loop's own record follows below it.
- **An approval keeps the ready label.** An approval that carried a comment was treated as feedback to act on, which removed the `waiting-to-queue` label from a ready pull request.
- **Switchover (build step 8).** The previous code-intelligence tool was removed from daily sessions; codebase-memory-mcp is the code index everywhere.
- **Build step 5 delivered.** Its fourth attempt, a five-unit task, merged all five pull requests and closed. It is not yet scored against the step's pass bar.

## December 17, 2026

- **Long work runs as registered jobs.** Background waits died, or were never attached, and finished work sat unnoticed for up to an hour, again and again. Every long run is now a job, one wait returns the moment any job ends, and a Stop hook refuses to end a turn while a job runs unwatched.
- **A review carries over an identical rebase.** Every rebase forced a full re-review. When the rebased change has the same patch identity as the reviewed one, the review now carries over.
- **Proving tests can fail costs less.** Proving every new test fails under mutation took hours on end-to-end specs. Proofs now cover the tests the acceptance criteria cite plus a stable sample of at most eight, passed proofs are cached, a Playwright proof is recorded once, and the host test runner is preferred over containers: minutes warm against an hour cold.
- **The build gate runs the repository's own push checks.** A push refused by the repository's hooks after review used to stall the unit. The refusal now surfaces at build, and one that still happens after review routes to a polish round.
- **Deployment is read, not asked.** Whether a merge has reached production is read from the production branch.
- **The tracker stays current without asking.** Moving the task's issue forward through its statuses no longer asks the operator. It never sets a status that means approval.
- **Briefs come from the recorded plan.** The implementer's brief is written by script from the plan: cited decisions, approved records, open critic findings and the base commit.
- **Roles get the operator's rulings.** Answers the operator gave on a unit reach its roles, and triage disposes of findings by them.
- **Less rework for small changes.** A rework of at most 200 lines gets a delta review. The plan is revised only for a blocking critic finding; lesser findings reach the implementers in their briefs. The first units' worktrees are cut while the plan's last gates run.
- **Role permissions match how commands are written.** Git rules also match `git -C <worktree>` and `cd <worktree> && git`, which roles used and the allow list refused. A role may delete a scratch file in its own worktree.
- **The status line shows this session's tasks only.**

## December 16, 2026

- **Architecture before plans (build step 5b).** An architect and an architecture critic work on a whole requirements document before it is split into issues. Architecture is structure, not behavior; functional rules belong to the analyst and planner. An investigation is a three-page document for the approver plus an evidence file for the critic and planners.
- **Late findings cannot reopen rework.** Triage marks a finding on code untouched since the last review, or a re-raised one, as late. A late medium finding cannot reopen rework, and a low or medium finding on a polish commit gets another polish.
- **A first critic budget.** After three critic rounds, open non-blocking findings go to the operator as planning notes.
- **One entry point.** `/deliver` starts any task. For a requirements document it runs architecture first, and the analyst splits issues along the approved architecture.
- **Ready pull requests are labeled** for the operator, and the watch keeps watching.

## December 15, 2026

- **Plan assumptions go to the operator.** In step 5's third attempt the operator found a race that review missed. Every assumption in a plan now appears in its outline for veto, and the critic rules on each.
- **Base runs never touch the main checkout.** A CI comparison run on the base branch used the operator's main checkout. Base runs now get their own checkout and database, and a trap test holds that.
- **Runs without the code index are discarded.** A critic ran without the index and its findings could not be trusted. Planner, analyst and critic must call the index, and a run that did not is thrown away.
- **The pull request body is re-applied on every push**, and a stale body fails the run.
- **The issue-level architect is renamed planner.**

## December 14, 2026

- **Step 5 re-planned after two misses.** The watch now runs to merge, rebasing has a role, and the code index is always loaded for roles.
- **The reviewer rules on every recorded assumption.** A replay of step 5's third attempt caught the race the live review had missed.
- **Gates recorded before a hygiene commit are rerun**, so a unit cannot move on with its build gates passing at an older commit.
- **Flaky related tests are named** instead of failing the unit.

## December 10 and 11, 2026

- **Multi-unit work (build step 5).** The event poller, PR shepherd, release engineer, overlap check, git-flow gate, question digest and re-plan after a merge.
- **A watch drives each pull request to ready.**
- **Fixes after a pull request opens are gated.** They go back through a polish round and a delta review.
- **The build gate passes a related-test failure the base branch shares.**
- **Step 5's first two attempts missed.** Pull request feedback and cost bars failed: reviews re-ran on unchanged patches, and roles reran for nothing.

## December 9, 2026

- **The delivery loop (build step 4).** Implementer, test engineer, reviewer and triage, a driver per unit, gates and the pre-push hook, each gate tested against a trap first. Each unit gets its own test database. Low findings get a polish round instead of rework. The proof, one Fix-track task end to end, passed.
- **Requirements (build step 3).** The analyst asked the operator 40 questions on one requirements document, which the operator rejected. It now decides by default, records user-facing assumptions for veto, and reviews a set of issues in one session.
- **Step 2 accepted.** Its coverage bar was dropped, because replaying merged work cannot measure scope once the new plan's design differs. Scope accuracy moved to step 4. The critic now blocks database behavior a plan asserts without proof.
- **Six decision records approved** for the deviations that came from a real trade-off.

## December 8, 2026

- **Foundation (build step 1).** The state transition script, schemas, the code-index probe, the baseline metrics and a separate session profile.
- **Planning roles (build step 2).** An architect and a plan critic, planning gates, and a harness that re-plans merged issues in isolation. The coverage bar missed twice, which stopped the build for a re-plan of the step.
