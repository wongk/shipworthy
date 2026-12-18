# ADR-0006: Build the planning roles before the delivery loop

**Status:** Approved, December 2026 · **Deviation:** 10 in the [README](../README.md#deviations) · **Supersedes:** none

## Decision

The order in which the delivery system is built.

## Facts that decide it

- The generic definition builds the delivery loop first and the planning roles after.
- Gen-1 skills already run the delivery loop in production (build, prune, review, resolve, watch-pr); planning is done by hand by the operator.
- 46% of gen-1 builds declared a deviation that invalidated a later unit, which is a planning defect.

## Options

### 1. Planning roles first, after the foundation (recommended)

- **What it means:** architect, plan critic and the record flow in step 2; the delivery loop in step 4, reusing gen-1 behaviour.
- **Costs:** plans from the new roles are executed by gen-1 skills until step 4, so their benefit is measured through the old loop at first.

### 2. Delivery loop first, as the generic definition orders it

- **What it means:** rebuild what already works before adding what is missing.
- **Costs:** weeks before the main gap closes; the operator keeps planning by hand meanwhile.

## Recommendation

Option 1: it attacks the measured weak point first and leaves the working part alone longest.

## Consequences

The step 2 proof re-plans merged issues instead of running new plans end to end. It showed the planning roles avoid or flag the original plans' invalidating deviations (21 of 22 across two attempts), while scope accuracy can only be measured live, so that bar moved to step 4.
