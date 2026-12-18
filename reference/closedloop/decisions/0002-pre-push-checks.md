# ADR-0002: Scope, tamper and acceptance checks run as a pre-push session hook, not in CI, for now

**Status:** Approved, December 2026 · **Deviation:** 2 in the [README](../README.md#deviations) · **Supersedes:** none

## Decision

Where the checks that need briefs and acceptance criteria run, given those live outside the repository.

## Facts that decide it

- Briefs and criteria live in ClosedLoop and the gitignored work folder (ADR-0001), so CI cannot read them.
- Making CI read them needs a ClosedLoop token in GitHub and a workflow change in team-owned `.github/`, which also falls under the ruleset and CODEOWNERS.
- A session hook runs in an environment the agent controls; it is weaker than CI but blocks the push before anything reaches GitHub.
- The plugin must not install git hooks in the team's clone.

## Options

### 1. PreToolUse hook on `git push` and gh-stack's push, refusing until the checks pass at HEAD (recommended)

- **What it means:** the checks run locally on every push from a delivery session.
- **Costs:** a human or a non-delivery session can push past them; the guarantee holds only inside the system.

### 2. CI fetches the artifacts from ClosedLoop

- **What it means:** a workflow step pulls the brief and criteria and re-runs the checks on every pull request.
- **Costs:** a token in GitHub, a team-reviewed workflow change, and a failure mode where ClosedLoop downtime blocks merges.

### 3. Copy briefs and criteria into the pull request

- **What it means:** the artifacts travel in the branch so CI can read them.
- **Costs:** agent artifacts in team pull requests, the cost ADR-0001 avoids.

## Recommendation

Option 1 now; revisit option 2 after build step 6 shows the gates hold, with the team's agreement.

## Consequences

The pre-push hook is built in step 4. Option 2 later supersedes this record.
