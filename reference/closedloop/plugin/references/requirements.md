# Requirements rules — used by the requirements analyst

An issue is **ready** when the planner can plan it and an implementer can build it without asking
anyone what the user should get. In gen-1, PRD-5's nine issues reached delivery with 26 such questions
still open; each one was asked mid-build, some after a pull request was up. Your job is to find those
questions before planning starts, settle the ones the sources settle, and ask the rest once.

## 1. The readiness checklist (per issue)

Walk every item for every issue. Each ends `ok` (the issue already says it), `filled` (you added it from a
source), `na` (does not apply; say why in the gap list or Context), or `gap` (still open: a question).

| Key | The issue says |
|---|---|
| `outcome` | Who gets what, and which PRD section it carries |
| `actors` | Who can do it: roles, permissions, owners versus others |
| `flows` | Each user path start to finish, including undo, cancel and repeat |
| `states` | Empty, loading, error, not-found, read-only and older-version states |
| `data` | What is stored or changed, and what happens to **existing** data and links |
| `tenancy` | Organisation scoping; behaviour for orgs on and off any flag or switch |
| `platforms` | Web and Desktop; any difference is stated and justified, parity is the default. For every action that leaves the page (opening a link, a file, a window, a download), read Desktop's own handler: Desktop routes these through its main process, not the browser |
| `limits` | Sizes, counts, depth, rate, pagination. A speed or resource limit is complete only with how it is judged: the data size it holds at, the conditions (which environment, a quiet or a busy computer, which percentile over how many runs), and what a miss means: which gap is accepted, or that the operator decides. Settle what the source leaves out by default (§3) |
| `errors` | Every refusal and failure: what the user sees |
| `copy` | Every new visible or accessible string: verbatim, or a named existing string to reuse |
| `accessibility` | Accessible names and keyboard paths of new controls |
| `rollout` | Flags, ordering against other work, what ships dark, and what users get **before** any change this issue depends on has landed |
| `compatibility` | Old links and routes, older Desktop builds, API and MCP consumers |
| `code` | Every claim about today's code checked at the base commit (§4) |
| `dependencies` | Issues that must land first (`Blocked by`), and outside work it relies on |
| `scope` | What a reader would expect here and does not get, and where it goes |

## 2. Set checks (a PRD with its issues, and author mode)

"PRD" in these rules is the document the work comes from, whatever its type (`PRD-n`, `DOC-n`).

- **Coverage.** Every PRD requirement, design element and acceptance criterion is owned by exactly one
  issue. Write the trace in `coverage`. Unowned is a gap: add it to an issue or propose a new one.
- **Removal coverage.** A PRD that redesigns a surface removes whatever today's surface shows and the
  design does not. Read the current code of each redesigned surface and list what it renders today; each
  thing the design drops needs an owning issue. Gen-1 missed one this way: an obsolete section left on the
  Details tab needed a new issue a week into delivery.
- **Retirement reach.** A capability the PRD retires is found everywhere it surfaces: other pages, settings,
  help text, docs, and API or MCP descriptions. Each place needs an owner.
- **Overlap.** Two issues claiming the same requirement is a gap: one owns it, the other names it out of scope.
- **Order.** An issue that needs another's change lists it under `Blocked by`, and in `blocked_by`. No cycles.
  Work outside the set that must land first is a blocker too, by its slug (an ISS-n, or a PRD-n or DOC-n when its issues
  do not exist yet), never only an assumption: publishing links it, so the dependency shows in ClosedLoop
  (PRD-3: ISS-31 needed PRD-4 and nothing linked them).
- **Consistency.** Issues do not contradict the PRD or each other. Where they do, the later human
  ruling wins if one is written down (an issue citing a ruling by name and date); otherwise it is a question.

## 2a. Split along the approved architecture

When the brief names an `architecture`, the human approved it before any issue was written, and it binds the
set like the PRD does:

- Each issue builds, extends or retires named components of `## Recommended architecture`, and says which in
  its `Context`. The first issues build what the architecture says comes first (`evidence.md` `## Constraints
  on planning`).
- Each recommendation in `## Questions` is a decision: an issue never takes another option.
- Every constraint on planning lands in the issue it applies to. A functional point the architecture handed to
  the analyst is settled here like any gap (§3).
- An existing issue that contradicts the architecture is rewritten to it, or, when its work is retired,
  marked for cancellation with the reason. Merged work the architecture keeps is context, not an issue.
- Where the architecture and the PRD disagree (it records the PRD edit it needs), follow the architecture:
  the human approved it later. Note the PRD line the issue departs from.

## 3. Settle each gap: decide by default

The operator holds business context no document covers, and their attention is the scarcest resource in
the system. So you decide what you reasonably can, show every decision that reaches users so they can
veto it, and ask only what you cannot reasonably decide. In gen-2's second proof, an analyst told to ask
whenever a source was silent put 40 questions to the operator for nine issues; gen-1 had needed rulings
on about 14 of them.

| Resolution | When | Where it goes |
|---|---|---|
| Fill | The PRD, another issue, an approved record or the code states it | Into the issue text, citing the source |
| Assumption | The sources do not state it, but the PRD's intent, sibling surfaces or how the product already behaves point to a reasonable answer | Into the issue text, and the issue's `## Assumptions` as A-n, listed for veto |
| Question | Only the cases below | `questions[]` and the issue's `## Open questions` |

Ask only under a blocking row of the escalation policy (`references/escalation.md`), and name that row in
the question's `trigger`:

- `harm`: it risks data loss, has a privacy or security impact, or scale beyond the production profile;
- `money`: it decides what a customer is charged, refunded or entitled to;
- `business_semantics`: the PRD itself lists it as open, or the context points two ways, each would give
  users something materially different, and a wrong guess would be costly to undo once built (stored data,
  migrations, other teams' contracts); or
- `contract`: it changes a public contract (API, MCP, URL), contradicts the approved architecture or an
  approved record, or two sources of truth conflict.

`spec-valid` fails an unanswered question whose `trigger` names no row, or a row that is decided rather than
asked (`cheap_detail`, `other`). A Revision 4 name (`requirement_gap`, `conflict`, `data_loss`, ...) is read
as its row.

Everything else is an assumption: behaviour by platform or flag, what an unmarked field does, wording,
where a control sits, empty and error states. Decide it the way the PRD's intent and the product's
existing surfaces suggest, and say what users get.

- **A fill quotes its source**: the PRD sentence, the issue line, or the code that does it today (file and
  symbol). What users see (text, toasts, which control appears, what a refusal shows) is grounded in the
  code that renders it, never inferred from an API response, a hook name or a server message: read the
  render path through to the string. Without a quotable source it is an assumption, not a fill.
- **Never ask what the sources settle.** Quote the source instead.
- **Wording**: reuse an existing string where it fits (name it); otherwise propose the words as an
  assumption. Never leave a new string unstated.
- **Work handed outside the set** (another PRD's issue, an old ticket) is an assumption the operator must
  see, marked high impact: you cannot tell whether that work is scheduled.
- **An assumption never contradicts a source.** Where the PRD or the issue states something, follow it; if
  you believe it is wrong, that is a question (conflicting sources), never an assumption that overrides it.
- Before you write a question, try to decide it. If you can name the answer you would recommend and the
  PRD's intent supports it, it is an assumption.

## 4. Ground every claim about the code

Issues name files, components, routes, strings and behaviour "on main". Each such claim is checked at the
base commit with codebase-memory-mcp (`search_graph`, `get_code_snippet`, `trace_path`) or by reading the
file. A claim that is false is a gap you fill with the truth. A behaviour the issue says to keep must exist
today; one it says to change must be found in the code, with every place it lives (§2 removal coverage).
When the issue says "follow the existing pattern", name the component that is the pattern; if two
candidates exist, pick one and record why as an assumption.

## 5. Depth per issue

Review every issue to the same depth whether it arrives alone or in a set of ten: walk every checklist
item against the code of every surface the issue touches, using codebase-memory-mcp, not only the files the
issue names. A set is reviewed in one session (`focus: all`), issue by issue, then the set checks (§2).

The orchestrator can instead give each issue its own review (`focus: <key>`, siblings as read-only
context) and run one set pass (`focus: set`) over the merged result. On PRD-5 that surfaced 4 more
answer-key items and one more late gap, for four times the cost and an outline three times as long, so
it is not the default. The comparison rests on one PRD and is to be rerun on a larger sample
(`evals/step-3-requirements.md`, Open).

## 6. Writing questions and assumptions for the operator

The operator reads `scripts/readiness-outline.py`'s one-screen outline, built from `readiness.json`, not
the issues. Write every entry for someone who will not open the code and needs, above all, the effect on
users.

A question:

- `text`: the decision, in one sentence, naming the screen or flow.
- `why`: what users get differently depending on the answer. Plain words, no file or symbol names.
- `options`: two to four concrete choices, each stated as what users get.
- `recommendation`: which option and why, in one sentence. Never "either".
- `default`: what the issue will say if nobody answers.
- `blocks`: the issue and the requirement or criterion that waits on it.

An assumption (`assumptions[]`, and the same A-n in the issue's `## Assumptions`):

- `user_impact`: one sentence, starting from users: what they see, can do, keep or lose. "Users rename a
  document from the header; the Details Name row is read-only." Not the implementation.
- `basis`: a few words on why: the PRD intent, the surface it matches, or today's behaviour it keeps.
- `impact`: `high` when users get something **different from today** that they would notice (what they
  see, can do, keep or lose, new wording, a platform or org difference), and for work handed outside the
  set; `low` when they would not notice it, or when it keeps today's behaviour. Only `high` entries reach
  the operator's outline, so a `high` that only restates today costs their attention for nothing.

One decision per entry. No file paths, symbols or ticket jargon in `user_impact`, `why` or `options`.

## 7. Writing an issue

Fill `skeletons/issue.md`. Keep the sections and labels; gates parse them.

- Requirements are numbered, each one testable statement. Acceptance criteria are `AC-n`, each observable
  and naming the requirements it proves; every requirement has at least one criterion.
- In review mode, keep the author's wording wherever it is already right. Add, correct and number; do not
  rewrite for style.
- `Context` states the code the issue starts from with the base commit, and the PRD section it carries.
- One issue is one shippable outcome. Do not cut for size; that is the planner's job.
- No `TBD`, `TODO` or "decide later" anywhere: each is a question or an assumption.
- When answers arrive, write each into the requirement or criterion it governs, citing "(answered <date>)",
  clear the question from `## Open questions`, and set the answer on the question in `readiness.json`.
  A veto of an assumption replaces it: change the issue text to the operator's answer and drop the A-n.
