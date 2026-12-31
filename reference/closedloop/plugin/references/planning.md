# Planning rules — shared by the planner and the plan critic

The planner applies these; the critic checks them. Each rule says which.

## 1. Classify every decision

| Kind | When | Where it goes |
|---|---|---|
| Decision record | The choice came out of a real trade-off between at least two viable options, each with a cost. One record may settle several related decisions from the same analysis | Its own record (`skeletons/record.md`) |
| Plan decision (D-n) | A constraint, a convention or an approved record already settles it; or only one option is viable | Inline in `## Decisions`, and listed in the outline for veto |
| Requirement question | The requirements are silent or conflict | `## Open Questions` and the verdict's `questions[]` |

- A choice with one viable option is never a record. A record whose options include a strawman is a D-n.
- Every D-n appears in the outline's veto list, and every veto-list entry is a D-n.
- A plan may rest only on approved records. A draft record makes the plan wait; nothing else waits.
- Critic: flag an inline D-n that really involved a trade-off (it should be a record), a decision present in the plan text but missing from `## Decisions`, and any contradiction with an approved record.

## 2. Ground every claim about existing code

The commonest gen-1 wrong turn (46% of builds) was a unit built on a false belief about the code: deleting a file that still had callers, a signature a later unit assumed, SQL Postgres rejects. So:

- Every path the plan names under `## Architecture Fit` exists at the base commit, or is marked `(new)`.
- Every symbol a unit **deletes, moves, renames or changes the signature of** is traced with codebase-memory-mcp `trace_path` (inbound, qualified name; a bare name that is defined twice comes back `ambiguous`). Each remaining caller is either changed by the same unit or by a unit ordered before it, or the deletion moves to the unit that removes the last caller. Record the trace in the unit's `Callers checked` line.
- A caller is anything that breaks when the thing goes: production code, **tests, stories, e2e helpers, lint ledgers and allowlists, and any file that names the path or symbol in a string**. `trace_path` sees only calls, so also text-search the file path and the symbol name across the whole repository, and put every hit in the unit's scope.
- A task of the form "do X whenever Y is written" is only as complete as its list of writers. Find the writers from the data, not from the services you know: text-search every write to the table or column (`update`, `updateMany`, `upsert`, `create`, raw SQL) and list each lane, or state why a lane is exempt.
- A unit that relies on behaviour of the database, a library or the framework grounds it one of two ways: it names a place in the codebase that already does the same thing (the same statement shape, the same API call), or it states the behaviour as an assumption and makes proving it the unit's first task, with a test against the real dependency that fails fast. Common cases: SQL statement shapes (`UPDATE … FROM` with a `LATERAL` or a join that refers to the target, writes inside CTEs, `ON CONFLICT` targets, partial-index predicates), ORM query compilation, and framework lifecycle rules.
- Critic: a behaviour claim with neither grounding is **blocking**, kind `ungrounded_claim`, even when you believe it holds. You cannot run the database, so belief is not evidence.
- Critic: re-run the traces for every delete, move, rename or signature change. A remaining caller outside the unit and its predecessors is a **blocking** finding.

## 3. Cut the units (one unit = one pull request)

In priority order:

1. **Hard dependencies land within or before the unit.** No unit lands before a unit it needs. A cycle means the cut is wrong.
2. **Foundation once, first.** Schema, migrations, shared types and API contracts land in the earliest unit that needs them, and in exactly one unit. A PR that changes the database schema proves itself with nearly the whole API suite, however small the change (ISS-14 U13: 2,280 of its test files came from `schema.prisma`, 545 from the rest), so gather every schema change the task can foresee into that one unit. Give it a PR of its own only when two or more later units build on it, or when the behavior beside it would fill most of the churn budget and so draw rounds of fixes; otherwise keep them together, since a split costs a second PR and review and saves no testing.
3. **Independently mergeable.** Each name a unit touches either exists at the base commit or is created by the same unit or an earlier one. `main` stays green after every unit.
4. **Criteria stay whole.** All of an acceptance criterion's work lands in one unit.
5. **Reviewable size.** Target 1,000 to 2,000 lines of churn (insertions plus deletions, tests included; files deleted outright and generated code excluded). A unit never crosses the hard cap of 4,000 (`budgets.pr_hard_lines`). Estimate each unit from the work it describes, not from the number of tasks. Two small units where one depends only on the other are one unit.
6. **One file's rewrite belongs to one unit.**
7. **Tests first where they pay.** A unit's `Tests first` line names what the test engineer writes before the implementer builds: the reproduction of the bug a Fix unit fixes, contract tests at an integration point the unit adds or changes, the authorization rules it adds, and business logic you judge complex (branching rules, money or date arithmetic, a state machine). `none` when the unit has none of these.

Critic: check each rule; rules 1, 3 and 5 (over 4,000) are blocking when broken; a bug fix or an authorization rule with no `Tests first` entry is should-fix.

## 4. One mechanism per job

For every reusable thing a unit creates (hook, store, service, query builder, table, endpoint, job), search for prior art **by capability**, not by the plan's own name: codebase-memory-mcp `search_graph` with `semantic_query` keywords, then a text search, then siblings of the feature. Record in the unit's `Introduces` line: the capability, what was searched, the prior art found and the disposition (`reuse`, `extend`, `replace` or `new`).

- `new` or `replace` while prior art exists is a decision with a trade-off: a record, with extend as the default option unless a concrete requirement rules it out.
- `replace` makes the old mechanism's callers part of the work (rule 2).
- Critic: search independently by capability. Prior art the planner missed is a should-fix finding; a second mechanism with no record is blocking.

## 5. Scope

Each unit's `Scope` lists repo-relative globs as narrow as the work: files and directories it changes, not the package around them. Scope is what the critic, the scope gate and parallel units rely on, so it must hold:

- every file a task names, and every caller from §2 the unit must change;
- for new code, a glob that matches only the new files: a new directory (`branch-owner-seed/**`) or a name pattern (`migrations/*_iss1234_*/**`). Never a glob over a directory that already holds unrelated files, such as `migrations/**`;
- shared contracts the change ripples into (API types, migrations and `schema.prisma`, feature-flag registries).

Do not widen to whole packages or editor trees to be safe: a glob whose files mostly stay untouched hides overlap with other units. The implementer can still widen scope with a logged reason, but each widening is a planning miss that gets counted.

## 5a. Overlap (`overlap-check`, at intake and when leaving plan)

Two units overlap when their scopes, or the symbols in their `Callers checked`, share a file, an exported symbol, a table, a migration folder, the lockfile (any `package.json` change implies it) or a generated file. Only a repo path counts: a bare basename is never an overlap.

- Two overlapping units of the plan are ordered by `Depends on` (either way), or both listed as stacked in `## Overlaps`. Otherwise they cannot run in parallel, and the gate fails.
- A unit that overlaps an open PR or an unfinished unit of another task is recorded in `## Overlaps` with the reason it is safe, or ordered after it.
- `## Overlaps` is optional; one line per pair: `- U2 ~ U3: stacked — <reason>`, `- U1 ~ PR #13: <reason>`, `- U1 ~ task <task id>: <reason>`.
- Two tasks delivering the same source issue are duplicate work, never built twice: the operator decides which owns it.

## 6. The outline

The first section, `## Outline`, at most 40 lines, written for a human who will not read the rest. It holds the goal, each unit in one line, what is out of scope, the records relied on, every D-n for veto, every material assumption for veto, risks and rollback, and the cut and concurrency. Plain sentences; no file lists.

## 7. Assumptions (`validate-plan`, `critic-clear`)

An assumption is a claim the plan rests on that the planner could not check: how a writer behaves under concurrency, what production data looks like, what a dependency does. What it could check, it checks; a checked fact is not an assumption.

- One line each in `## Assumptions`: `- **A-n** (material|low): <falsifiable claim> — <the task that proves it, or why it cannot be checked>`. `material` when, if false, stored data, users or a later unit would be affected.
- Every material assumption is in the outline's `**Assumptions for veto:**`, and only those (`validate-plan`).
- Critic: rule on each, `holds`, `false` or `unproven`, with evidence. `false` is a blocking `false_assumption` finding; a material `unproven` needs a finding or a task that proves it (`critic-clear`). ISS-12's plan recorded three material assumptions and nothing read them; one of its units shipped a race behind an assumption nobody checked.
