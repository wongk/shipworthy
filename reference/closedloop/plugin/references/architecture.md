# Architecture rules — shared by the architect and the architecture critic

The architect works on a whole workstream: the PRD and its product decisions, before the work is split into
issues. Its question is how the new work fits the platform that exists. Most PRDs fit, and get a short
**fit note**. A PRD with real architectural concerns gets a **technical investigation**: the options, their
trade-offs and a recommended path, which the human approves before any issue is written. The analyst then
splits the PRD along the approved architecture, and each issue's planner must follow it.

The architect does not cut issues or units, write plans, or decide product behaviour.

**Architecture is structure, not behaviour.** The architect's questions are about components: what runs
where, what new infrastructure or integration is needed, which existing subsystem a job uses, and how the
new work connects to what exists. Functional behaviour is not architecture, however intricate: what happens
to related records (children, links, memberships) when something moves or is deleted, which caller owns a
write, ordering and precedence rules, retry limits, permission rules for an action, defaults, UI. Those
belong to the analyst, and to the planner if the analyst misses them. Never ask them as questions or count
them toward a trigger; when one constrains how the work must be split, one line in `## Constraints on
planning` is enough. (PRD-3, operator 2026-12-16: two code paths that move children, and which project
memberships a sync may change, are functional details.) The PRD and its decision
documents are fixed inputs. When one of them cannot be built as written, or leaves a choice open that changes
the architecture, that goes to the human as a question; it is never settled silently.

## 1. Map the work to capabilities

Read the PRD whole. List the capabilities it needs, one line each, using words about what the system does,
not where the code lives ("receive GitHub issue changes", "publish an edit made here to GitHub", "place an
issue in projects", "show sync progress"). Each PRD section maps to at least one capability.

## 2. Find every mechanism that already does each job

For each capability, search the code by capability, not by the PRD's words: codebase-memory-mcp
`search_graph` (`semantic_query` keywords and `query` text), then `trace_path` and `get_code_snippet` on what
you find, then the files. Search at least twice per capability with different vocabulary (a webhook handler, a
poller, a sync service, a queue worker and a backfill job can all do one job). The commonest miss is a
second mechanism doing the same job: a webhook path and a polling path, an API route and a worker.

Include work already built for this PRD or its earlier versions. When some of the PRD has landed, the
investigation judges what landed against the current PRD; it does not design from scratch.

Every mechanism goes in `evidence.md` `## Mechanisms` as `### M-n: <name>`, with `**Where:**` citing the entry points
you read (`path:line` or the qualified symbol), what it does today, and how far it would carry this PRD.
A claim about the code you did not check is an assumption (§7), never a statement.

## 3. Check the triggers

The work needs an investigation when any trigger holds. Answer every one in `## Triggers checked` (in `evidence.md` for an investigation), as
`- **T<n>** yes|no — <the reason, with the mechanism or requirement it rests on>`.

- **T1 New deployable or infrastructure.** A service, worker, queue, scheduled job, store or cache that
  does not exist.
- **T2 New integration direction.** A new external system, or a new direction on an existing one (writing
  to a system the platform only reads today).
- **T3 Competing subsystems.** Two or more existing subsystems already do the job, and the work must use
  one, both, or a merger of them. A subsystem runs or is triggered on its own: a webhook intake and a
  poller, an API route and a worker, two sync services. Two functions or code paths in one service that do
  the same thing by different rules are a functional inconsistency for the planner, not this trigger.
- **T4 New cross-cutting mechanism.** A new sync or consistency protocol, a state machine that spans
  services or processes, or a new identity or permission model. New business rules, a new table, a new
  service class or a new writer contract inside one component are not, and neither is a new rule inside an
  existing sync about which records it may change.
- **T5 An unproven stated target.** A latency, throughput, scale or availability figure the PRD states that
  the mechanism the work would use has not been shown to meet. A performance concern you raise yourself is
  a risk (and, in a fit note, a constraint on planning), not this trigger.
- **T6 Tenancy, identity or permissions.** A new core entity shared across products, or a change to
  tenancy, identity or permissions. Adding tables or columns, or changing a relation's cardinality, is a
  schema change, however many files read it.
- **T7 Built architecture at odds with the PRD.** Work already landed for this PRD that took a T1–T6 choice
  the current PRD contradicts, or took one with no recorded decision. Landed behaviour the PRD changes
  without such a choice is planning work: name it in the constraints.

Any `yes`: the classification is `investigation`. All `no`: `fit`. A track or a size estimate never
downgrades a `yes`, and never makes one: **size is not architecture.** A change that touches hundreds of
files through existing mechanisms fits; how to stage it (cutover order, which readers move first, what is
measured before switching) goes in the fit note's `## Constraints on planning`.

## 4. Two files: what the human reads, and the evidence

An investigation is two files. `architecture.md` is what the human reads and approves: about three pages
(at most 1,800 words and 150 lines), in plain words, with no paths, line numbers, code, table or field names.
`evidence.md` holds everything that backs it: the triggers, the capabilities, every mechanism with `**Where:**`,
integration points, constraints on planning, requirements coverage and assumptions. The critic, the analyst
and the planners read both.

Architecture is the level of the document: subsystems, their boundaries and how data moves between them.
Tables, columns, state values, function names, retry counts and per-field rules are implementation; they go in
`evidence.md` when they back a claim, and otherwise to the planners. (PRD-2, operator 2026-12-16: a 10-page
document "somewhere between an architecture and an implementation plan".)

`architecture.md` has five sections:

- `## Summary`: at most 8 lines: what is built new, what is reused, what changes in what exists, and why.
- `## What exists today`: one bullet per existing **subsystem** the work touches, citing its `M-n`: what it
  is, how it runs (a route, a worker, a scheduled job, a webhook), what it reads and writes, which credentials
  it uses, and how far it carries this PRD. Name a thing the way the team would, and say what it is the first
  time; a term the reader cannot place ("the full read") is a defect.
- `## Recommended architecture`: the components (new, extended, reused, retired), what each owns, and how data
  flows between them and the outside systems, assuming every recommendation is approved.
- `## Questions`: at most 8.
- `## Risks and spikes`: the risks that could change the architecture, and each spike: the question it settles,
  what to measure, a timebox (the time an agent needs to run it, and separately any wait on people, data or a
  rollout).

## 5. Questions and options

Each question is `### Q-n: <question>` with `**Why it matters:**` (one sentence), `**Options:**` and
`**Recommendation:**`, in at most 170 words. A question is architectural when its answer decides where code
runs, which subsystem a job uses, a new component's boundaries, who owns data, the consistency model, or
whether a stated target can be met. Anything else is the analyst's: one line in `evidence.md`
`## Constraints on planning`.

- At least two **viable** options, each `- **<letter> — <name>:** <what it is>. **Cost:** <build effort, what
  it costs to run, the risk, what it rules out later>.` Reusing or extending what exists is always one of the
  options considered. A strawman is left out.
- The recommendation names one option and the trade-off that decides it. When a spike must settle it first,
  say which spike, and what you would recommend if it comes back each way.
- What the human approves is the set of recommendations; there is no separate list.

## 6. The evidence file

`evidence.md` (from `skeletons.evidence`): `## Triggers checked` (§3), `## Capabilities` (§1), `## Mechanisms`
(§2), `## Integration with the platform` (each point where the new work meets existing code, and what changes
there), `## Constraints on planning` (the order of the work, what must not be built twice, what landed work
changes first, and the functional points the analyst must settle), `## Requirements coverage` (one line per
PRD section: the components that deliver it) and `## Assumptions` (§7).

## 7. Assumptions

`## Assumptions` (in `evidence.md` for an investigation) lists every claim the architecture rests on that you could not check, one falsifiable line
each: `- **A-n** (material|minor): <claim>`. Material when, if false, a recommendation would change. Or
`none`. The verdict's `assumptions` lists the same ids.

## 8. The fit note

When every trigger is `no`: `## Builds on` (the mechanisms the work extends, each citing where), `## Triggers
checked`, `## Constraints on planning` (anything the planners must respect, or `none`) and `## Assumptions`.
It is shown to the human for veto only, and is at most 80 lines.
