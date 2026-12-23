# Architecture: <PRD title>

**PRD:** <PRD slug> v<version> | **Classification:** investigation | **Base commit:** <base_commit>

## Summary

<At most 8 lines: what is built new, what is reused, what changes in what exists, and why.>

## What exists today

- **<subsystem>** (M-n): <what it is, how it runs (a route, a worker, a cron, a webhook), what it reads and
  writes, which credentials it uses, and how far it carries this PRD. One or two lines.>

## Recommended architecture

<The components (new, extended, reused, retired), what each owns, and how data flows between them and the
outside systems. Components and boundaries, not tables, fields or functions.>

## Questions

### Q-1: <architectural question>

**Why it matters:** <one sentence>

**Options:**

- **A — <name>:** <what it is, one sentence>. **Cost:** <one sentence>.
- **B — <name>:** <...>. **Cost:** <...>.

**Recommendation:** <letter>, because <the trade-off that decides it>.

## Risks and spikes

- **S-1** <spike>: settles <Q-n>; <what to measure>; <agent time to run it, plus any wait on people, data or a rollout>
