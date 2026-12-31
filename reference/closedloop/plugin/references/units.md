# Units: artifacts and gates of the delivery loop

A unit is one pull request. It moves `planned → build → hygiene → review → triage → (rework → review |
polish) → merge → merged → reconciled`, only through `scripts/transition.py`, which runs the exit gates of the
step it leaves (`config/gates.json` `steps`). Every role writes only its own file below; gates read them.
With conditional stages on (`gates.json conditional.on`), a unit whose change adds or alters no test and no
comment goes `build → review` without hygiene, and a gate whose trigger is absent records `skipped` with the
reason; a skipped gate counts as passed at that commit wherever a gate must have passed (see
`references/orchestrator.md`, Cost controls).

Where a unit goes from `triage` is decided by `review.json` and `triage.json`, and enforced:

| Review verdict | Items triage marks `fix` | Next |
|---|---|---|
| `approve` | none | `merge` |
| `approve` | all `low` | `polish` → `merge` |
| `approve` | any `medium` or higher | `rework` → `review` |
| `changes_requested` | any | `rework` → `review` |
| `changes_requested` | none | `rework` or `merge` |

**Polish.** The implementer (`mode: polish`) applies only the low fixes, in one commit. Leaving `polish`
runs the `build` and `hygiene` gates and the `review` gates over a **delta review** of that commit
(`steps.polish`): the reviewer (`mode: delta`, sonnet unless the interdiff is large) reads only the interdiff from the full review's
commit to HEAD, checks each fix landed and the interdiff added no defect, and rechecks the criteria; it
does not run `/code-review:deep`. `polish → merge` needs the delta review to approve with no findings;
otherwise `polish → triage`, and low or medium fixes triaged from an approving delta review take one more polish. After
`POLISH_LIMIT` (2) polishes in one review cycle (since the unit last entered `review`, or `polish` from
`merge`), low fixes go to `rework`. A polish does not count against the rework limit.

**Re-review after rework.** A rework gets a **delta** review of its interdiff over the full review it answers
(`unit-run.py` picks it; `--mode full` forces a full one), as a polish does: the reviewer checks each fix triage
marked landed and the interdiff added no defect. An interdiff of more than 200 lines is read on opus. The full
review is repeated only past `params.json` `unit_loop.full_rereview`: 10 or more findings accepted or ruled fix, over
200 changed lines, at most once per unit. The run's record keeps the decision (`rereview`), and
`config/trials.json` (`review-rules`) says how it is judged. When a rework changed only
evidence (`verdict.json` cites a new run; no commit), HEAD is still the commit of the review it returns from,
and there is nothing new for `/code-review:deep` to read: `unit-run.py role --role reviewer` then defaults to
**acceptance** mode (sonnet). It archives that review and its triage as round n, and the reviewer writes round
n+1 from the brief, `verdict.json`, the prior review and the evidence files the verdict cites: it re-judges the
acceptance criteria and the findings that named them, carries every other finding forward, and keeps `commit`
= `prior_commit` = HEAD and the prior `patch_hash` and `cr_dir`. `review-coverage` accepts the round only as resting
on an archived review of that same commit and patch: a full one, or a delta that itself rests on one. A later polish
or rework of a unit re-checked over a delta gets a delta over that same full review. `--mode full` still forces a full review; `--mode
acceptance` is refused once HEAD has moved.

**Evidence out of date at merge.** When the review covers HEAD and only the ledger's words are stale (a run repeated at
the final commit), `unit-run.py role --role implementer --mode evidence --facts "<rows, and what shows them now>"` rewrites
`criteria[].evidence` and `assumptions[].text` and nothing else, or is restored, and records `evidence-refresh.json`. That opens
`merge → polish` (a unit already at polish, whose review of HEAD found a criterion unmet for its evidence alone, stays
there), where the reviewer defaults to acceptance mode; polish does not end until it has run. An approval with no
findings goes to `merge`, anything else to triage. A polish whose fixes ask only for other words in `verdict.json` makes
no commit: `unit-run.py` records the correction the same way, and the reviewer's acceptance re-check keeps any fix that
needs code, which stays owed.

**A push refused at the reviewed HEAD.** When the repo's pre-push hook refuses the release engineer's push
(no PR yet), write `units/<U>/push-refusal.json` `{commit: HEAD, output: the refusal}`: `merge → polish` opens,
and `unit-run.py role --role implementer --mode polish --gate-failure "<output>"` fixes exactly that, then the
delta review and `polish → merge` as for any polish. The quality gate runs the repo's own push checks, so this
should be rare.

**Fixes after the PR opens.** PR review threads and CI regressions are routed by the PR shepherd into findings
(see **The PR shepherd**), triaged at `merge`, and fixed by the implementer once the unit is at `polish`. Those commits were never reviewed by the loop, so no session may
push them: the pre-push hook refuses a push whose HEAD is past the commit the `build`, `hygiene` and
`review` gates last passed at (see **Pre-push**), and `merge → merged` is refused while HEAD is past the
reviewed commit. Instead the unit goes `merge → polish` (no gates on the way in), and leaving `polish`
runs the `build`, `hygiene` and review gates over a delta review of the new commits, after which it
returns to `merge` and the push is allowed. A polish entered from `merge` doesn't count against the
rework limit, and the implementer makes the fixes there: it does not run at `merge`. The reviewer
defaults to `delta` over the interdiff from the last reviewed commit. Roles may not run `gh`, so for a unit with a `pr`
`unit-run.py role` first fetches the PR's review threads (`gh api graphql` `reviewThreads`: `path`, `line`,
`isResolved`, comments with author login, body and `databaseId`) and its PR-level review bodies into
`units/<unit>/pr-threads.json` (gh is `$DELIVERY_GH`, default `gh`; more than one page of 100 threads,
comments or reviews, or a failed fetch, stops the run rather than hand over a partial list) and names it
as `pr_threads` in the task message in place of `prior_triage`; each thread answered with a fix is an item
the delta review checks. Leaving `merge` records `reviewed_patch` again, so `merge-verify` compares what
merged with what was reviewed.

**A rebase.** When main conflicts with a unit's open PR, or the merge queue ejects it, `unit-run.py rebase`
(the unit at `merge`, or at `polish` when its gates need a newer base, once no finding, fix or evidence re-check is open at HEAD) rebases its branch onto the current `origin/<default>` (a stacked unit's parent branch) and
writes `units/<unit>/rebase.json`. A branch GitHub already rebased (it does so to the PRs above a merged one of its stack),
with the same commits and change (`patches.py` `moved_base`), is taken as it is, on the base GitHub gave it. A clean rebase is recorded at once; a conflicted one stops for `unit-run.py role
--role implementer --mode rebase`, the only session that may `git rebase --continue`, and is recorded when that
session ends. Recording is `transition.py rebased`: it reads the new base from git, refuses an unfinished rebase,
a dirty tree or a merge commit, sets `base` and `head`, and moves `merge → polish` (a unit at `polish` stays there). Before it, `unit-run.py`
refuses a rebase that lost one of the unit's commits, reruns the repo bootstrap when packages or the schema
changed, migrates the unit database and re-indexes; if one of those fails, the next `rebase` resumes there. The reviewed commit is no longer on the
branch, but a rebase alone never gets a full review: what a new base breaks is for the build gates (rerun at HEAD), CI
and the merge queue to find. When the rebase only moved the change (`scripts/patches.py` `only_rebased`: the same added
and removed lines, or exactly git's own merge of the reviewed change into the new base), `unit-run.py role --role
reviewer` carries the review over (`carried_from`, `carried_base`, a recomputed `patch_hash`) and runs no reviewer;
`review-coverage` re-checks it, and `polish → merge` follows. When it took more (a conflict resolved, a repair), the
reviewer runs a **delta** review of only that: `git diff <interdiff_from> HEAD`, from git's own merge, over the full
review of `prior_commit` on `prior_base`. Nobody edits `base`, the round or the widenings by hand.

**A review that requests changes at merge.** `merge → merged` is refused while `review.json` (the review of
HEAD) has verdict `changes_requested`. If the PR has already merged, add a follow-up unit
(`transition.py add-unit`) for its findings; then the operator may waive the `review-verdict` check
(asked in the digest; the orchestrator records their yes as `transition.py waive --gate review-verdict --unit
<unit> --by <who> --reason R`), and the unit leaves `merge` with
`gates.review-verdict` recorded `waived`.

**The unit database follows the branch.** Before starting any role session, `unit-run.py role` runs
`prisma migrate status` in the worktree's `repo.unit_database.prisma_dir`; on pending migrations it runs
`prisma migrate deploy` (as `unit-run.py database` does) and prints the migrations it applied. It refuses
to start when the status cannot be read, or when the unit has no `units/<unit>/database.json` (its env files
would still name the shared dev database, which it never migrates). The `quality` gate checks the same
status before it reruns a failed test that reads a database (see **Gates**).

**Cost of a rerun.** A rework or polish reruns a role only when its input changed: the test engineer
only when the code a proof guards, or the test itself, changed (proofs locate their mutation by content,
so moved code keeps them valid); triage of an approving review with no findings is written by
`unit-run.py role --role triage` itself, with no session.

**Gates are for one commit.** The test engineer may commit at hygiene, so leaving hygiene also reruns the build gates
that were recorded at an earlier commit. `transition.py recheck --unit U` does the same for a unit already at `merge`
whose HEAD is the reviewed commit, and runs any gate that has not passed there or has no record; it moves nothing.

## Opening the PR

The release engineer (`agents/release-engineer.md`, haiku) opens a unit's PR at `merge`, after the human
approves the merge step, and does nothing else:

1. `scripts/release.py preflight` refuses unless the unit is at `merge` with a clean tree, every enabled
   `build`, `hygiene` and `review` gate passed (or was waived or skipped) at HEAD, the branch has commits
   over `base`, and churn (as **Shared rules for gates** counts it) is within `budgets.pr_hard_lines`; it records the churn (`transition.py set-unit --field churn`).
2. `git push -u origin <branch>`, through the pre-push guard.
3. `scripts/release.py body` writes `units/<unit>/pr-body.md`: the brief's goal; the acceptance ledger from
   `verdict.json` (met / not applicable / not met, one row per criterion with its evidence); deviations and
   scope widenings; the review verdict and findings by severity; the triage (fixed, declined with the reason,
   duplicate, and the implementer's push-backs from `verdict.json` `disputes`); every gate result; what later
   units (those that depend on this one) and the verdict's follow-ups still owe. A stacked unit's first line
   is `Stacked on <parent PR> (<parent branch>, ...)`, so a reviewer reads the right diff.
4. `gh pr create --base <base> --head <branch> --title "<title>" --body-file <pr-body.md>`: the title is what
   `scripts/release.py title` prints (`<task> <unit>: ` and the unit's title, within `repo.pr.title_max`); the
   base is the default branch, or the parent's branch for a unit **stacked** on an unmerged `depends_on` unit,
   which is then registered with `gh stack link <parent PR> <PR>`.
5. `transition.py set-unit --field pr` records the URL. Its exit gates are `size-budget` and `git-flow`.

**The metadata path.** A failed PR metadata check (a check named in params `repo.pr.metadata_checks`, which
judges the PR's title and body, not its code) is not a finding. The shepherd routes it `metadata`, and the
orchestrator runs `unit-run.py role --role release-engineer --mode metadata` (the unit at `merge`, its PR open):
the release engineer regenerates the title (`release.py title`) and body (`release.py body`) and applies them with
`gh pr edit <n> --title <title> --body-file <pr-body.md>`, the only `gh pr edit` that mode's session is allowed;
it pushes nothing. The default mode, `open`, may not `gh pr edit` a PR it is opening. On a PR already open it
pushes and then applies the regenerated title and body the same way, in the same session: the body records the
head it describes (`Describes head <sha>`), and `unit-run.py` fails any release engineer run that ends with the
open PR's body describing a head other than the PR's (rerun `--mode metadata`).

**The test proof** (`scripts/pr_proof.py`, params `repo.pr.test_proof`): the repo's own command runs the targeted tests
of the pushed head and writes a block at the end of `## Test plan`; the metadata check fails without one of a commit
of the PR. The orchestrator runs it last, when the watch says it is all the PR lacks (`proof_due`); a stacked PR
needs one once it is retargeted into `main`. A proof the PR holds is kept in `test-proof.json`, and
`release.py body` puts it back when it regenerates the body, until a rebase drops the proof's commit.

It never arms auto-merge, requests reviewers, merges or enqueues, or touches ClosedLoop status (the
orchestrator moves issues to IN_REVIEW). The **PR guard** (`scripts/hooks/pr-guard.py`, a `PreToolUse` hook
on the same shell tools as the pre-push guard) enforces the PR side of this: it refuses `gh pr create` for a
unit unless the unit is at `merge`, its `build`/`hygiene`/`review` gates passed at HEAD, HEAD is what
`origin/<branch>` holds, the `--title` has the `<task> <unit>: ` prefix and fits `repo.pr.title_max`, the body
comes from `--body-file` with every section `release.py body` writes (and, stacked, the first line naming the
base), and no reviewer is requested. It checks `gh pr edit` on a unit's PR
(named by number, URL or branch, or run from its worktree) the same way: only `--title` and `--body-file`, both
given, the title's prefix and length, every body section, the unit at `merge` with its gates passed at a pushed
HEAD. It refuses arming auto-merge (`gh pr merge --auto`, `enablePullRequestAutoMerge`) or requesting reviews
anywhere.

## Polling

`scripts/poll.py --task-dir DIR [--unit U]` is one pass over every unit at `merge` with a `pr`; the orchestrator
reruns it on a timer in its own loop (step 5 decision 5.0). One GraphQL read per unit fetches the review
threads with their comments, PR-level reviews and comments, the head commit's check runs (with their workflow
run ids) and status contexts, `mergeable` and `mergeStateStatus`, merge-queue membership (`isInMergeQueue`,
`mergeQueueEntry`, and the timeline's `AddedToMergeQueueEvent`/`RemovedFromMergeQueueEvent` with `reason`), and
the merged state with `mergeCommit`. It prints one JSON line per **new** event, `{unit, kind, id, ...}`:

| `kind` | `id` | New when |
|---|---|---|
| `thread` | `<thread id>:<last new comment id>` | a thread has a comment after the last one reported (a reply on a reported thread is new); carries `thread`, `comment` (its first comment, the reply target), `path`, `line`, `new_comments` |
| `review` | review `databaseId` | a review not seen before has a body or requests changes |
| `comment` | comment `databaseId` | a PR-level comment not seen before |
| `ci_failure` | check run id (or status context id) | a check on the head commit failed with a conclusion not reported for that run; carries `name`, `run_id`, `conclusion`, `required`, `head`, and `metadata` (true for a check in params `repo.pr.metadata_checks`) |
| `ci_recovered` | the passing run's id | the latest run of a check reported failing passed |
| `conflict` | head SHA | `mergeable` is `CONFLICTING` or `mergeStateStatus` `DIRTY`, at a head not reported (cleared when `MERGEABLE`) |
| `queue_ejected` | removal event id (or `entry:<id>`) | the PR left the merge queue without merging: a removal event not seen before, or, before the timeline shows it, the queue entry gone |
| `merged` | merge commit SHA | the PR merged |

Exit 0 with events, 10 with none, 3 when any unit's PR cannot be read (gh fails, GraphQL errors, an
unexpected shape, or more than 100 threads, comments, reviews, checks or queue events: a partial list is
refused). A failed read prints no event and moves no cursor for any unit, so it is never "no events".

The cursor is `units/<unit>/poll-cursor.json` (written by poll.py only): per thread its last comment id; the
review and comment ids seen; each check run id with its conclusion, and the check names reported failing;
the merge-queue removal ids and the current entry; the head reported conflicting; the merge commit. Events are
printed before the cursor is written (a crash re-reports, never loses). Comments the shepherd posted
(`shepherd.json` `replies[].reply_id`: thread replies, and the PR comment that answers a review or PR comment)
advance the cursor without an event; the author cannot tell them apart, since the loop posts as the operator. On the first pass every thread,
review, comment and failing check is new; an old merge-queue removal is new only if it is still the last queue
event. Each pass also refreshes `pr-threads.json`'s `threads` and `reviews`, keeping its `findings`.

`scripts/watch.py start|wait|baseline|label --task-dir DIR --unit U` drives one unit's PR to ready to queue
through poll.py's read and cursor (see `references/orchestrator.md` §6): `wait` blocks in the script and returns
one verdict, logs noise to `units/<unit>/noise.jsonl`, and on `act` writes the new events to
`units/<unit>/events-<ts>.jsonl`, the shepherd's `--events`; `label` puts on `waiting-to-queue` once `wait`
reported ready. The watch then goes on until the PR is merged or closed, and takes the label off when the PR
stops being ready.

## The PR shepherd

The orchestrator hands each unit's events to the PR shepherd (`agents/pr-shepherd.md`, sonnet):
`unit-run.py role --role pr-shepherd --events <poll output>` (mode `route`). The shepherd never fixes code:
its session may write only `units/<unit>/`, may not `git add`, `commit` or `push`, and `unit-run.py` rejects
the run if the worktree's HEAD or status changed. It routes every event, in `shepherd.json`:

- **Review threads, reviews, comments** asking for a change become findings in `pr-threads.json` `findings`
  (`source: pr`; `thread` id, `comment` = the thread's first comment, `file`, `line`, the claim as `text`, a
  `severity`, and `at` = the PR head it was raised on). Triage disposes of them (`unit-run.py role --role
  triage` at merge passes `pr_findings` and runs as the next round, after archiving the full review's
  triage), and fixes take the unit's normal path: the implementer commits, `merge → polish` gates the commits
  (build, hygiene, a delta review that reads `pr_threads`), the unit returns to `merge`, and the release
  engineer pushes.
- **A failed PR metadata check** (`metadata: true` on the event) is routed `metadata`: to the release
  engineer's metadata path (see **Opening the PR**), never to triage. `shepherd.py check` refuses any other
  route for it, and that route for anything else.
- **CI failures** are classified as `regression`, `flake`, `pre_existing` or `infra`, each on evidence recorded
  by `scripts/shepherd.py evidence`: the failing test file rerun alone at the failing commit, and the same file
  run on base (a clean checkout at `origin/<base branch>`). A regression is also a finding (`source: ci`).
  The shepherd never reruns CI or pushes.
- **Conflicts, queue ejections, merges** are escalations for the orchestrator.
- **Noise** (an approval with no request, a bot's deploy notice, a recovered check) says why.

`scripts/shepherd.py check` holds the output to this: every event routed; every finding in `pr-threads.json`
with a real thread and its first comment; every CI verdict backed by both runs and consistent with them
(regression: fails at HEAD, passes on base; flake: passes on rerun; pre-existing: fails on base; infra: the
cause named); every reply answering its finding's first comment, `in_reply_to_id` verified, with the
disposition of a triage ruling on it, citing the fix SHA (or, for a description fix, `pr_summary.<field>`) or quoting that
ruling's reason (a later triage may reword a ruling already answered; a finding now ruled `fix` needs a `fix` reply); a reply to a review or PR comment, which has no
thread, a PR comment naming the review's or comment's id; and every reply with its `reply_id`.

In mode `close`, after the fix is pushed, the shepherd replies on each handled thread (to its first comment,
citing the fix commit's SHA, or quoting triage's decline reason) and then resolves it. A handled review or PR
comment gets one PR comment instead, naming what it answers. The **PR guard**
refuses a reply or resolution on a unit's PR unless the thread is a routed finding with a triage disposition,
the unit is at `merge` or later with HEAD pushed and its `build`/`hygiene`/`review` gates passed at HEAD, and,
for a `fix`, HEAD is past the finding's `at` (after a rebase, its rewritten copy on the branch) and the reply cites a
commit after that up to HEAD. For a fix to the
PR's description (evidence `pr_summary.<field>: ...`) it checks instead that an implementer summary run made it, that
the PR's body on GitHub holds the field, and that the reply quotes an entry of it. It refuses a
new top-level review comment on a unit's PR, and a GraphQL thread write on a thread no unit routed.

The shepherd's exit gate is the unit's at `merged`: `merge-verify` (what merged is what was reviewed).

## Where things live

`state.json` (transition only) holds, per unit: `worktree` (absolute path, outside the main checkout),
`branch`, `base` (the commit the branch was cut from), `head`, `pr`, `reviewed_patch`, `merge_commit`.

`<task_dir>/units/<unit>/`:

| File | Writer | Schema | Holds |
|---|---|---|---|
| `brief.json` | orchestrator | `brief` | the unit's contract: `files_in_scope` globs, `acceptance_criteria` as `"AC-n: <verbatim text>"`, `out_of_scope`, `constraints` |
| `verdict.json` | implementer | `verdict` | the acceptance ledger (`criteria`), `scope_widenings`, `test_edits`, deviations |
| `proofs.json` | test engineer | `proofs` | one counterfactual per test the unit added or changed |
| `review.json` | reviewer | `review` | the review of one commit: verdict, criteria check, findings; `mode` `full` (a `/code-review:deep` run), `delta` (a polish commit's, or PR fixes', interdiff over the full review of `prior_commit`) or `acceptance` (a commit unchanged since its full or delta review, back from a rework that changed only evidence: the criteria re-judged, the findings carried forward; `prior_commit` = `commit`) |
| `triage.json` | triage | `triage` | a disposition for every finding in `review.json` |
| `pr-threads.json` | `poll.py` and `unit-run.py role` (reviewer, delta, at `merge`): `threads`, `reviews`; PR shepherd: `findings` | `pr_threads` | the PR's `pr`, `head`, `fetched_at`, `threads` (`id`, `path`, `line`, `isResolved`, `comments` of `author`, `body`, `databaseId`), `reviews` with a body (`author`, `state`, `body`, `databaseId`), and `findings` (kept across refreshes) |
| `poll-cursor.json` | `poll.py` | none | what poll has reported (see **Polling**) |
| `shepherd.json` | PR shepherd | `shepherd` | every event routed (`finding`, `ci`, `metadata`, `orchestrator`, `noise`), CI verdicts, escalations, replies posted |
| `proof-hold.json` | `watch.py hold` | none | the unit's test proof waits for PR `until_pr` to merge, with `reason`; removed when that PR merges or closes, or by `--clear` |
| `noise.jsonl` | `watch.py` | none | each event watch.py did not act on, with `noise` (why) and `logged_at` |
| `events-<ts>.jsonl` | `watch.py` | none | the events of one `act` verdict, one JSON line each: the shepherd's `--events` |
| `watch.json` | `watch.py` | none | the PR watch: next look, required checks, items pending until `baseline`, failures acted on per commit, consecutive ready looks; the head labeled; removed at a terminal verdict |
| `rebase.json` | `unit-run.py rebase` | none | the unit's last rebase: `onto`, `old_base`, `old_head`, the `commits` that must survive, `conflicts`, `finished` |
| `ci-evidence.json` | `shepherd.py evidence` | none | each test-file run behind a CI verdict: `event`, `file`, `command`, `at` (head/base), `commit`, `result`, output tail |
| `evidence-refresh.json` | `unit-run.py role --mode evidence` | none | the ledger evidence was rewritten at `commit`, after review `round` |
| `tested.json` | the `quality` gate | none | the last judged test run: its `commit`, the `base`, and the files `left` failing; the next `quality` run starts from it |
| `test-proof.json` | `pr_proof.py` | none | the repo's test proof the PR's body held: its `commit` and `block` |
| `proof-decision.json` | `pr_proof.py` | none | the repo's question about a very large proof run at `commit`: its `question`, `digest` and `choices`; the human's `choice` and words (`said`); after `smaller` or `skip`, the `block` that says what was not tested |
| `pr-body.md` | `release.py body` | none | the body the release engineer opened the PR with |
| `database.json` | `unit-run.py worktree`/`database` | none | the unit database's `name` and the env files rewired to it |

Previous rounds are kept as `review-r<n>.json` and `triage-r<n>.json` by the role starting the next round;
for a delta or acceptance review, `unit-run.py` archives the review it rests on and its triage before the
reviewer starts, and the new review runs as round n+1. `units/<unit>/runs/<role>[-<mode>]-r<n>-<ts>.meta.json` records each role
run's role, mode, model and round.

**The accept/contest contract (Revision 5.1).** With `config/params.json` `unit_loop.accept_contest` on, a review
is answered before triage: `unit-run.py role --role implementer --mode respond` writes `units/<U>/responses.json`,
accepting or contesting each finding with a reason and evidence. `unit-run.py role --role triage` then names only
the contested findings, and runs no session when nothing is contested (it writes an empty `triage.json`). Triage
rules `fix`, `push_back`, `decline` or `duplicate`, never declining a `blocking` finding. A push-back on a
`blocking` finding goes back to the reviewer once (`--role reviewer --mode rebuttal`, `units/<U>/rebuttals.json`):
`withdrawn` settles it; `upheld` makes it the human's question, and their siding with the push-back is the waiver
`rebuttal:<finding>`. Every accepted finding and every `fix` is fixed in the rework; the next review confirms each
`blocking` one resolved (`resolutions`). Without `responses.json`, triage disposes of every finding as before.

**Before the human is told to queue.** The PR watch reports a unit ready, and labels its PR, only after the gates
in `config/gates.json` `ready` pass (each when enabled): `blocking-resolved` (no blocking finding open) and
`removed-callers` (the target branch gained no use of what the unit removes). The human presses merge; the merge exit
then confirms CI on the merge commit (`ci-green`), every criterion met (`acceptance-reconcile`) and
nothing blocking open (`blocking-resolved`).

## Shared rules for gates

- Invoked as `<gate> --task-dir DIR --unit U`; read `state.json` and the unit's files; never write.
- Exit 0 pass, 1 fail (print one line per problem, then a count), 3 uncomputable (missing input,
  crash, timeout, a tool that cannot answer). Use `scripts/gates/_common.py` (`run`, `finish`,
  `Uncomputable`). Never exit 0 when a check could not be made.
- A gate of a unit holds its worktree while it runs (`scripts/tree_hold.py`): `quality`, which checks out the base to
  compare failures, and `fail-proof`, which edits files, run alone; the others wait for them, up to 9 minutes, then
  exit 3. A worktree a killed gate left at the base is put back by the next gate, move or role. A role and a gated
  move are refused while a gate runs there, or when the worktree is not on the unit's branch.
- The diff is `git -C <worktree> diff <base>...HEAD`; churn is insertions + deletions of
  `git diff --numstat --diff-filter=d <base>...HEAD`, not counting `generated_paths` (`scripts/patches.py` `churn`). An uncommitted change in the worktree fails
  every build-side gate: evidence binds to commits.
- Paths and globs are repo-relative; globs use `fnmatch` with `**` crossing directories.
- Repository parameters come from `config/params.json`: `protected_paths`, `generated_paths`,
  `budgets.pr_target_lines`, `budgets.pr_hard_lines`, `budgets.widening_limit`, `components`, `repo.bootstrap`,
  `repo.root` (the main checkout).

## Gates

| Gate | Passes when |
|---|---|
| `bootstrap-assert` | the worktree's `node_modules/.pnpm` holds at least 90% of the main checkout's entries; `apps/app/.env.local` and `packages/database/.env` exist; `packages/database/generated` exists |
| `quality` | `git diff --check` is clean; Biome passes on every changed code file; `pnpm typecheck:affected` passes; the repo's own picks of tests closest to the change (`pnpm tests-for`: the changed tests, the guards, and what imports a changed file directly) pass at HEAD, against its own Docker database. The unit's first run, and one after its base moved, covers the whole branch; after that the commits since the last judged run, and the files that failed there (`tests_since.mjs`, `runs/gate-tests-<ts>.log`; the last judged run is `tested.json`). The picks further away run once, in the PR's test proof. The plugin picks no tests itself. A branch cut before `pnpm tests-for` is uncomputable until `unit-run.py rebase`. A failing file is rerun alone. A failure the base shares is reported as pre-existing, and one that passes on a rerun as flaky; one that only runs over its time limit, alone too, and passes with a longer limit is reported as slow (in a test file the unit changed, slow never applies, and flaky only when the time limit was all it failed on). None of these fails the gate; a failure that does prints `NOT EXCUSED` with the reason and every failing test. The whole output of any gate that does not pass is kept in `units/<U>/runs/gate-<name>-<time>.log`, which the REFUSED line names. Before a rerun of a file whose command had a database (the unit's own is used then, `repo.unit_database`), `pnpm exec prisma migrate status` in its `prisma_dir` must report the schema up to date: pending migrations, or a status it cannot read, is uncomputable (exit 3) naming `unit-run.py database`, so integration tests never run against a stale schema |
| `scope-check` | every changed file matches a `files_in_scope` glob, a `generated_paths` glob, or a `verdict.json` `scope_widenings` path with a reason; no changed file matches `protected_paths` unless it is a recorded widening. The implementer's own widenings the diff uses (outside `files_in_scope`, not a remedy with a `source`, not a test file a test-engineer session changed first, not an enforcement path the operator approved with a `machinery:<path>` waiver) are at most `budgets.widening_limit`, and none is in a component (`components`: `apps/*`, `packages/*`, ...) the brief's scope does not reach; either failure starts "return to the planner": the orchestrator re-plans the unit. A contest triage granted covers its widened files at later commits: these two are then only reported, until the implementer widens to another file |
| `tamper-check` | in files that existed at `base`: no removed line holds an assertion (`expect(`, `assert`, `.toBe`, `.toEqual`, `.toMatch`, `.toThrow`, `.toHaveBeenCalled`, `should`) unless the file is in `verdict.json` `test_edits` with a criterion **and** the file's assertions do not decrease (a row with `retire: true` may drop them, the file included, for tests of behavior the change removes: the pass lists each, and the reviewer confirms it); no added `.skip(`, `.only(`, `it.todo(`, `xit(`, `xdescribe(`; no snapshot (`__snapshots__/`, `.snap`), fixture or golden file changed unless listed in `test_edits`; no lint, type or test config changed (`biome.json*`, `tsconfig*.json`, `vitest.config.*`, `playwright.config.*`) unless a recorded widening. Lines this change added and later removed never count |
| `size-budget` | churn ≤ `budgets.pr_hard_lines` (the hard cap, 4,000); churn is reported against `budgets.pr_target_lines` (1,000 to 2,000), and generated lines are reported, not counted. Runs at build and again at merge. Over the cap without a PR it says "return to the planner": the planner cuts the unit |
| `removal-scope` | (the commit-level backstop of the `test-scope.py` hook, which refuses the same edits in a test-engineer session before they happen) for each test-engineer session (`units/<U>/test-engineer-runs.json`, written by `unit-run.py`): it changed only test files, removing from any other file only comment lines; every line it removed is one this change added (not in the file at `base`); tests it wrote in mode `first` keep their assertions at HEAD unless `verdict.json` `test_edits` lists the file; a renamed file is judged under its new name and may be listed under either, and a rename to a name that is not a test file's (`.test.`/`.spec.`) must be listed |
| `fail-proof` | the tree is clean; `proofs.json` matches its schema with no undeclared key (a proof carrying the retired `mutation.line` must be re-proved); every required test has a proof in `proofs.json`: of the test declarations (`it(`/`test(` names) the diff adds, every one `verdict.json`'s criteria evidence names and every test of critical behaviour (the test file, or a changed file beside it, matches `security_sensitive_paths`), plus a stable risk-based one-in-four sample of the rest (by a hash of file and name; at most 8 sampled, at least 1 test in all; `fail-proof --list` prints them); a proof that passed is not re-run while the proof, its test file and its mutated file are unchanged (`units/<U>/proof-cache.json`); each proof's `mutation.original` (one or more whole lines, `\n`-joined, matched exactly but for a trailing CR) occurs exactly once in `mutation.file` at HEAD (0 occurrences: the guarded code is gone, re-prove; more than 1: ambiguous, widen `original` to a unique span; there is no line-number tiebreak); for each proof, run from the worktree: the command reports exactly one test passed, then with that span replaced by `replacement` it reports that test failed, on an assertion (its output shows an assertion failure, not only a crash), then the file is restored byte for byte and the tree is clean again. A run that reports zero tests is a failure, not a pass. The command must be a `pnpm`/`npx` vitest invocation naming the test file. A Playwright proof (its command names `playwright` or an `e2e:` script; prefer `pnpm e2e:host`, `config/params.json` `commands.e2e_host`) is not re-run: it needs a record from `scripts/e2e-proof.py` (unmutated 1 passed, 0 failed; mutated at least one failure) whose spec and mutated-file blobs are still HEAD's, or, when the local lane cannot run it, `covered_by` a vitest proof with the identical mutation plus `not_run_because` (reported as never run here) |
| `acceptance-reconcile` | `verdict.json` has exactly one row per `brief.json` criterion and none extra; a `met` row's evidence names a test, a `file:line`, or an observed output, never a bare file path, and was produced at HEAD (`verdict.json` `commit` is HEAD, or the review of HEAD makes the same claim); a `not_applicable` row has a reason and the reviewer's ruling, and one the reviewer marks `drops_requirement` needs the waiver `drop-requirement:<AC-n>`. A criterion either side finds not met, or a `not_applicable` the reviewer rejects, is unmet: leaving `review` it needs a `blocking` finding that names it; anywhere else (polish, merge) it fails. `review.json` agrees otherwise (`criteria` claims match, or the review lists a finding against the row). Every `verdict.json` assumption has one ruling in `review.json`: `holds` with evidence, `false` with a finding of medium or higher that names it, or `unproven` with a finding that names it (a delta or acceptance review may carry it with evidence alone) |
| `review-coverage` | `review.json` exists and is valid; its `commit` is the unit's HEAD; its `patch_hash` equals the sha256 of the verbatim diff `<base>...HEAD` (`scripts/patches.py hash`: full index, binary, no renames, whitespace kept). A review written before Revision 5.1 carries a `patch_id`, never compared with a hash: it passes while its `base` is the unit's and its `commit` HEAD, and the next review records a hash. A carried review's change must be the reviewed one, only moved to the new base. A `full` review: its `cr_dir` exists and `scripts/validate-phase.py coverage <cr_dir>` reports no uncovered partition; `cr_dir/scope.json` `review_root` is the unit worktree and `review_root_sha` is HEAD. A `delta` review: `prior_commit` is an ancestor of HEAD (or, after a rebase, was reviewed on the recorded `prior_base`, which is not the unit's base), and an archived `review-r<n>.json` is a `full` review of exactly `prior_commit` that passes every full-review check at `prior_commit` (patch hash of `<base>...<prior_commit>`, coverage, scope), with the same `cr_dir` as the delta. A delta never rests on another delta. An `acceptance` review: `prior_commit` equals its `commit` (HEAD), and an archived full review of exactly that commit passes every full-review check, or an archived delta review of it every delta check, with the same `cr_dir` |
| `triage-complete` | `triage.json` `review_commit` equals `review.json` `commit`. With `responses.json` (the accept/contest contract): every finding has one response, a contest has a reason and evidence, and triage rules on exactly the contested findings; a `blocking` finding is never declined, and a `blocking` push-back has the reviewer's ruling in `rebuttals.json`: `withdrawn`, or `upheld` with the human's waiver `rebuttal:<finding>` bound to that review. Without it: `triage.json` covers every finding by id and `push_back` is not used. Either way every `push_back`, `decline` and `duplicate` has a reason and evidence; a `blocking` or `high` finding is never declined without evidence naming a path or test |
| `blocking-resolved` | in round n > 1, each `blocking` finding of the previous round sent to fix (triage `fix`, or the implementer's `accept`) has one `review.json` `resolutions` row `r<k>:<id>`: resolved with evidence, or not resolved with a `blocking` finding of this review naming it. In an `acceptance` re-check, every other finding sent to fix is still in `findings` or has a resolved row with evidence: no code changed. At `merge`, every `blocking` finding of the review of HEAD was pushed back and withdrawn, or upheld and settled by the waiver `rebuttal:<id>` |
| `git-flow` | after a fetch, the branch contains current `origin/<default>`, or, stacked on an unmerged `depends_on` unit, `origin/<parent branch>` (more than one unmerged dependency fails); a stacked PR is in a gh-stack stack (GraphQL `PullRequest.stack`) directly above the parent's PR; no merge commit between that base and HEAD; no other live unit shares the branch or the PR; the PR's head is the unit's branch and its base is the parent's branch while the dependency is unmerged, the default branch otherwise. A GitHub read that fails, the stack field included, is uncomputable |
| `ci-green` | `gh pr checks <pr>` shows every required check passed (none pending, failed or cancelled) at the unit's HEAD; once the PR merged, the same checks passed on the merge commit (with a merge queue, the merge group commit it tested), or none ran there and the PR head already contained the commit it merged onto |
| `merge-verify` | the unit's PR is merged; `merge_commit` is on the default branch; the merged change's verbatim hash equals `reviewed_patch`, or, when main moved under the merge, the merged diff makes exactly the reviewed edit (the same added and removed lines, byte for byte). A legacy `reviewed_patch` (a patch id) is compared only with the merged change's patch id |

Transition records `reviewed_patch` from `review.json` when a unit leaves `review`, `polish` or `merge` with its
gates passing.

## Pre-push

A `PreToolUse` hook on every shell tool, Claude Code's `Bash` and LemonCrow's `mcp__lc__bash`
(`hooks/hooks.json`), refuses `git push` and the gh-stack commands that push (`gh stack push`, `submit`, `sync`,
`link`) run in a unit worktree unless the unit is at
`merge` or later and its `build`, `hygiene` and `review` gates last passed at the current HEAD. For
`mcp__lc__bash`, `tool_input.command` is a string or an array of strings, each checked, run from
`tool_input.cwd` when given; `tool_input.input` (text sent to an interactive session) is checked from the
same directory. Pushing is the release engineer's act alone, and only after the human approves the merge step.
A second hook on the same tools, `scripts/hooks/pr-guard.py`, guards what reaches the PR itself (see
**Opening the PR** and **The PR shepherd**).
Because the gates bind to HEAD, a commit made at `merge` (a PR fix) is refused until those gates are
recorded passing at it, which the `review` gates do only over a review of that commit: no post-PR commit
reaches the PR, and so the operator's merge, from a session unreviewed.
