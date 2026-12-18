# ADR-0005: codebase-memory-mcp answers code-structure questions; closedloop-graph keeps ticket-to-code joins

**Status:** Approved, December 2026 · **Deviation:** 7 in the [README](../README.md#deviations) · **Supersedes:** none

## Decision

Which code-intelligence tools the roles use, as lemoncrow is retired.

## Facts that decide it

- The operator has decided to move off lemoncrow; it stays until switchover, then goes in one step.
- On product-repo, codebase-memory-mcp 0.12.1 found 40 of 40 sampled exported functions and 94% of text-found caller files (step 1 probe). A full index takes 133 s and 1.6 GB; a worktree index is a full re-index.
- closedloop-graph already answers which tickets touched a file, collisions with work in progress, and which tests a change reaches; codebase-memory-mcp's test narrowing supports C and C++ only.

## Options

### 1. codebase-memory-mcp for structure, closedloop-graph for ticket joins and test selection (recommended)

- **What it means:** local, pinned, no hosted dependency for code questions; ticket questions stay on the shared instance.
- **Costs:** two tools to keep current; worktree indexes cost 2 GB each and must be deleted with the worktree; queries need qualified names.

### 2. closedloop-graph for everything

- **What it means:** one tool, already shared.
- **Costs:** its code index follows `main` only, so a unit cannot query its own branch; latency and availability of a shared remote instance sit on every gate.

## Recommendation

Option 1. Each tool does what it is measured to do well.

## Consequences

The plugin pins the version and updates between tasks. `git-flow` deletes a worktree's index with the worktree. codebase-memory-mcp runs one daemon per machine and refuses a second cache root while it runs; a refused session silently gets no code tools. Every delivery session therefore shares one cache root, and role runs record their code-tool call count so a run without the index is caught (step 2 proof).
