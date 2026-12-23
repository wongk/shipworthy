# Implementation Plan: <title>

## Outline

**Goal:** <one or two sentences>

**Units:**
- U1 — <one line: what lands and why it is mergeable alone>
- U2 — <one line>

**Out of scope:** <one line>

**Records relied on:** <DOC-n, DOC-m | none>

**Decisions for veto:**
- D-1 — <one line>

**Assumptions for veto:** <every material A-n, one line each | none>

**Risks and rollback:** <one or two lines>

**Cut and concurrency:** <sequential | lanes: N | stacked>, because <one line>

## Summary

<what this delivers and why>

**Scope:**
- In-scope: <...>
- Out-of-scope: <...>

## Acceptance Criteria

| ID | Criterion | Source |
|----|-----------|--------|
| AC-001 | <testable criterion> | <ISS-n / PRD-n section> |

## Architecture Fit

<how this fits the existing architecture>

- Impacted files/modules: `<existing/repo/path.ts>`, `<new/path.ts>` (new)
- State/storage changes: <...>
- Integration points: <...>

## Decisions

### D-1: <decision in one line>

<what was decided; what settles it: the constraint, convention or record; why there is no real trade-off>

## Tasks

### U1: <unit title>

- **Scope:** `<repo-relative/glob/**>`, `<repo/relative/file.ts>`
- **Criteria:** AC-001, AC-002
- **Depends on:** none
- **Size:** ~<n> lines
- **Introduces:** <capability> — searched: <queries>; prior art: <path | none>; disposition: <reuse|extend|replace|new> | none
- **Callers checked:** <qualified symbol> — <n> inbound callers, all changed in U1 or earlier | nothing deleted, moved or reshaped
- **Tests first:** <bug reproduction: <bug> | contract: <integration point> | authorization: <rule> | complex: <logic>>; ... | none

- [ ] **T-1.1**: <task> in `<repo/relative/file.ts>`
- [ ] **T-1.2**: <task>

### U2: <unit title>

- **Scope:** `<...>`
- **Criteria:** AC-003
- **Depends on:** U1
- **Size:** ~<n> lines
- **Introduces:** none
- **Callers checked:** <...>

- [ ] **T-2.1**: <task>

## Overlaps

- <U2 ~ U3: stacked — reason | U1 ~ PR #n: reason | U1 ~ task <id>: reason> | none

## Implementation Notes

<notes for the implementer, or none>

## API & Data Impacts

<API and data changes, or none>

## Risks & Constraints

| Risk | Mitigation |
|------|------------|
| <risk> | <mitigation> |

## Test Plan

- [ ] Unit: <...>
- [ ] Integration: <...>
- [ ] E2E: <targeted specs only>

## Rollback

<per unit where it differs>

## Assumptions

- **A-1** (<material|low>): <a falsifiable claim the plan rests on and did not check> — <the task that proves it, or why it cannot be checked> | none

## Open Questions

- [ ] **Q-001**: <question, options, recommendation> | none

## Gaps

- [ ] **GAP-001**: <requirements issue> | none
