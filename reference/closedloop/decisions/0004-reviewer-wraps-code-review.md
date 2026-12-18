# ADR-0004: The reviewer role wraps /code-review:deep instead of reimplementing review

**Status:** Approved, December 2026 · **Deviation:** 5 in the [README](../README.md#deviations) · **Supersedes:** none

## Decision

What the reviewer role is in this adaptation.

## Facts that decide it

- `/code-review:deep` already carries review in production: bug hunters, a design critic, an impact analyzer, a security critic and verifiers, with its own model choices.
- The generic definition models the reviewer as one agent under the system's model policy.
- Across 328 gen-1 reviews, 70% approved on the first pass; the review is not the weak link the system exists to fix.

## Options

### 1. Wrap the plugin; the role adds the delivery contract around it (recommended)

- **What it means:** the role passes criteria, evidence and deviations as claims to falsify, runs the plugin, and maps its output into the findings skeleton; review-coverage and acceptance-reconcile gate it.
- **Costs:** the fleet's models and cost sit outside the plugin's model policy; the role needs full tools, with writes limited by hook to its output directory.

### 2. A reviewer agent written for the system

- **What it means:** one agent under the system's model policy and write scope.
- **Costs:** rebuilds a working multi-agent review, likely weaker for months, and duplicates a mechanism.

## Recommendation

Option 1. Reuse the working review and gate its output; revisit only if the wrapper cannot meet the coverage gate.

## Consequences

The model policy applies to the wrapper only. Changes to the code-review plugin's output format break the mapping and must fail the gate, not pass silently.
