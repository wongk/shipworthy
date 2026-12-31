# Changelog

What changed in this implementation and why, newest first. Each entry names what prompted it: a missed pass bar, a failure on real work, or the operator's call. Build steps are the ones in the [README](README.md#status).

## December 31, 2026

- **A scope grant follows its files.** Triage may let a unit change more files than its plan listed, but the grant held for one commit, so any later commit needed another: 12 of 17 grants were repeats. It now holds until the unit widens to another file. On trial.

## December 30, 2026

- **Each session ends with its own list of what needs the operator.** Open questions lived only in chat, so sessions kept repeating them: in three days, five sessions wrote 597 messages, and 134 of them said nothing had changed. The list is now built from the records, each question is asked once, and a session stays silent when nothing changed. On trial.
- **The track floor and the cost and turn limits are enforced.** The track floor passed on the replay and on 116 live checks. The limits were raised first, from the record of 85 units.
- **An implementer is told its time limit.** 17 of 78 builds were killed at 75 minutes without warning, and one left its own test mutation in a production file. The brief now names when to wrap up, a killed session gets time to clean up, and the next one is told what was left. On trial.
- **A built unit over the size cap goes back to the planner to be cut.** The gate said to split the unit, and nothing accepted the split.
- **A protected-file approval names one file for one unit.** An approval recorded for a whole folder was accepted but covered nothing.
- **A waiting session sleeps until a job ends.** It used to wake every 25 minutes only to say that nothing had changed.
- **Published issues name each other by their real identifiers**, and an existing issue can join a set late.

## December 29, 2026

- **A ruling made after requirements is written into the ticket.** One unit was held to a speed limit the operator had already replaced. The change reaches later roles and the pull request without another round of critics and planning.
- **Any requirements document gets the full process.** The architecture, critique and close checks looked for one document type and skipped the others.
- **Ended jobs stay ended, and a correction to a verdict's text needs no commit.**

## December 28, 2026

- **The first trials were judged.** The [trials file](plugin/config/trials.json) has the numbers.
  - The new review rules stay: repeat full reviews cost less than half as much, and fixes after a pull request opens did not rise.
  - Opus at high effort did not pay for itself, so the implementer runs at medium effort, on trial.
  - Base drift was removed.
  - The requirements critic stays, and it now asks how a speed limit is judged.
  - Revision 5.1 as a whole was closed without a verdict: one small task and too many changes at once.
- **One test picker.** The plugin's own picker had found 53% of the failing tests in 98 past CI failures; the repository's found 80%. The plugin's is gone. On trial.
- **The test proof runs last, one at a time.** Proofs ran after every push, 28 for 15 pull requests, and several at once timed each other's tests out. A pull request now gets one proof when nothing else is left on it, and it counts until a rebase drops its commit. On trial.
- **Stacked pull requests survive their parent's merge.** A rebase after a squash merge was refused as an unexplained push.
- **Roles are told which rule files changed on main.** Triage had declined a comment by citing a rule that main had replaced 90 minutes earlier. A decline later ruled a fix can now be corrected in one reply.

## December 24 to 27, 2026

- **Every pull request carries a test proof**, as the repository now requires. The system runs the repository's own command and never applies the label that skips it.
- **A slow test does not fail a unit that never touched it.** Tests that pass alone, or with a longer time limit, are reported as flaky or slow. A test the unit itself changed is excused only for its time limit.
- **A gate that visits the base commit holds the worktree alone.** Two roles had started on the wrong commit, and one unit's next commit landed on the base.
- **A protected file the plan needs is put to the operator before the build**, not found afterward.
- **The rewritten issue text is published to the ticket.** A reviewer had read a requirement that the requirements step had already narrowed.
- **A waiver of the plan critic answers only the findings the operator was asked about.** One waiver had cleared every later version of a plan.
- **Outdated evidence can be corrected and re-checked** without a new build.
- **Files the plan or the test engineer added no longer count as the implementer's widenings.**

## December 23, 2026

- **A requirements document closes on evidence.** Each issue closed on its own and nothing checked the whole. A document now closes only when every issue is finished and every numbered requirement is met by merged work or dropped by the operator. Every close states what it did not check: system verification, production health and production defects.
- **Changes to the system are on trial.** Improvements were being judged by impression. Every merged unit is now measured, each open change names its question, sample and deciding rule, and no comparison is made before the sample is full.

## December 22, 2026

- **The implementer runs on Opus at high effort and reviews its own diff.** First reviews found 4.2 defects per 1,000 lines, against 2.3 for the Opus and Fable builds of the skills the plugin replaced. On trial.
- **Fewer repeat full reviews.** Reviews were 69% of unit cost in step 5's fourth attempt. A full review is now repeated at most once per unit, for ten or more fixes over more than 200 lines; any other rework gets a delta review. On trial.
- **A rebase never gets a full review.** Seven full reviews after rebases had found nothing above medium. The review now carries over, or a delta reads only what the rebase changed. The build gates, CI and the merge queue catch what a new base breaks.
- **Planning sessions no longer wait for each other.** The lock covered the whole machine for a reason that had gone away; it is now per task.
- **Opus and Sonnet are pinned to 5.6.** A spike's timebox now asks for agent time and waiting time separately.
- **The plugin was reviewed in full for the first time.** The review led to fixes in gates, waivers, finding records and limits. It also closed ways around the push, pull request and state guards, which now read what a command does through shells, wrappers and keywords. Logic that had been copied between scripts now has one owner each.

## December 21, 2026

- **A requirements critic.** It numbers the requirements and scenarios from the sources before it sees the issues, then traces them, so an omission shows before planning.
- **Shadow gates.** A gate on trial runs and logs without blocking, and a report shows each gate's record. The track floor and base drift started this way.
- **A waiver is an answer, not a command.** The operator used to be asked to run commands in a terminal. They now answer a question and the orchestrator records it.
- **Roles may contest a judgment gate** with evidence; triage rules, and a grant holds only for that commit.
- **The test engineer runs in an operating system sandbox** instead of behind a list of allowed command shapes, which kept refusing legitimate commands.
- **Every fix owed reaches the implementer.** Accepted findings could be lost, and a second review then approved the commit without them. A review now refuses to run while a fix is owed.
- **A unit is not ready while main has gained a caller of something it removes.** This follows a merge that left main broken.
- **The first look at a new pull request fits inside one watch**, instead of the watch expiring first.

## December 19, 2026

- **Revision 5.1's unit rules enforced:** blocking findings must be resolved, removals stay in scope, protected machinery needs the operator, and the implementer accepts or contests each finding so that triage rules only on contests.
- **Small stalls removed.** The critic's round budget counts per plan version, a gate enabled midway waits for the next commit, and a pull request's summary can be rewritten without a build.

## December 18, 2026

- **The move to Revision 5.1 began:** record versions, leases, recovery from interrupted work, protected machinery, and usage per stage. Cost limits, conditional stages, holdouts and context packs were built and left off.
- **Step 5's fourth attempt and step 5b were scored, and both missed bars.** See the [README](README.md#status).
- **Planning converges or escalates.** A plan took ten critic rounds to clear, and most rounds' blockers were in text the previous revision had added. A revision now checks its own new text against the code, the critic re-reviews only what changed and reports every blocker in one pass, and a plan still blocked after three rounds goes to the operator instead of being revised again.
- **Pull request summaries are written for reviewers.** The old summary restated the plan in detail and told a reviewer little. The implementer now writes why the change exists, its highlights and where to focus, in under 120 words. The loop's own record follows below it.
- **An approval keeps the ready label.** An approval that carried a comment was treated as feedback to act on, which removed the `waiting-to-queue` label from a ready pull request.
- **Switchover (build step 8).** The previous code-intelligence tool was removed from daily sessions; codebase-memory-mcp is the code index everywhere.
- **Build step 5 delivered.** Its fourth attempt, a five-unit task, merged all five pull requests and closed.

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
