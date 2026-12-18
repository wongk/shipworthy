# ADR-0001: Specs, plans and decision records live in ClosedLoop; machine state stays in a gitignored work folder

**Status:** Approved, December 2026 · **Deviation:** 1 in the [README](../README.md#deviations) · **Supersedes:** none

## Decision

Where each delivery artifact is canonical for the product-repo adaptation.

## Facts that decide it

- Requirements and plans already live in ClosedLoop as PRD, ISS and PLN documents linked by PRODUCES and BLOCKS. The person approving records reviews there, not in the repository.
- The repository and its `.claude/` belong to the team. The delivery system is a personal plugin and must not add files the team has to review or carry.
- Briefs, verdicts and gate evidence are rewritten many times per unit and are only useful to scripts.
- CI reads the repository only; it cannot read ClosedLoop without a token and a workflow change.

## Options

### 1. ClosedLoop for what people read; a gitignored work folder for machine state (recommended)

- **What it means:** PRD and ISS hold requirements, PLN holds the plan with the outline first, DOC-* tagged `adr` holds records. Briefs, verdicts, evidence and `state.json` live in `.closedloop-ai/delivery/<task>/`, written by scripts.
- **Costs:** CI cannot re-run scope, tamper or acceptance checks from the repository (settled separately, in the record on where those checks run). Gates need a ClosedLoop API key to verify plans and records.

### 2. The repository for everything

- **What it means:** `docs/specs`, `docs/decisions` and the work folder are committed to product-repo.
- **Costs:** every task adds documents to team pull requests; reviewers read agent artifacts; plans split between ClosedLoop and the repository; changes to team-owned paths.

## Recommendation

Option 1. It keeps review where it already happens and leaves the team repository untouched; its one cost, CI's blindness, has a contained answer.

## Consequences

Gate scripts read ClosedLoop through a read-only client. The work folder is closed by the task's Close stage. A move to option 2 would supersede this record and the record on where the checks run, together.
