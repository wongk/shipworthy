# ADR-0003: Ship the delivery system as a personal plugin, with hooks in hooks.json filtered by agent type

**Status:** Approved, December 2026 · **Deviation:** 4 in the [README](../README.md#deviations) · **Supersedes:** none

## Decision

How the roles, hooks and scripts are packaged and switched on.

## Facts that decide it

- The team owns product-repo's `.claude/`, including a `test-engineer` agent and its own hooks.
- Plugin agents ignore `hooks`, `mcpServers` and `permissionMode` in their frontmatter; plugin hooks live in `hooks/hooks.json` and fire for every agent while the plugin is enabled.
- User-level agents in `~/.claude/agents/` keep frontmatter hooks and need no trust step, but are not versioned or switchable as a unit.
- Gen-2 runs beside gen-1 until switchover, so it must be enabled per session, not globally.

## Options

### 1. Personal plugin, enabled only by the gen-2 launcher (recommended)

- **What it means:** one versioned directory; `profile/delivery-claude` enables it and disables lemoncrow; hooks in `hooks.json` act only for the plugin's agent types and stay silent otherwise.
- **Costs:** per-agent hooks become global hooks that filter on `agent_type`; write scopes come from hooks alone.

### 2. Project agents in product-repo's `.claude/`

- **What it means:** frontmatter hooks per agent, shared with the team.
- **Costs:** edits team-owned configuration, collides with the team's `test-engineer`, and frontmatter hooks are skipped in headless sessions.

### 3. User-level agents in `~/.claude/agents/`

- **What it means:** frontmatter hooks work without a trust step.
- **Costs:** loads into every session on the machine, no version or single switch, harder to retire at switchover.

## Recommendation

Option 1: it is the only one that is versioned, switchable per session and leaves team files untouched.

## Consequences

Every hook script must stay silent for agents outside the plugin. Agents are addressed as `delivery:<role>`.
