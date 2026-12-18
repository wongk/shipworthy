# Reference implementations

Each folder here is one team's implementation of the specification: the answers it chose for the adaptation parameters, the code it built, and what it learned building it. They are published to be read and compared, not installed. Every one is specific to its team's repository, tools and way of working.

## Implementations

| Folder | Team | Specification revision | Packaging |
| --- | --- | --- | --- |
| `closedloop/` (not yet published) | ClosedLoop | Stated at export | Claude Code plugin laid over the team repository |

## What each implementation contains

```
reference/<team>/
├── README.md     the bindings, the deviations, and the map from specification to files
├── <code>/       the implementation, as it ran
├── decisions/    decision records, one per binding or deviation that needed a reason
└── build-log/    each build step's pass bar and what happened
```

The README is the way in. It has three parts:

1. **Bindings.** A table of the parameters from the specification's Adaptation checklist, each with the value this team bound.
2. **Deviations.** Each place the implementation differs from the specification, with a link to its decision record.
3. **Map.** Each section of the specification, with the files that implement it. A reader asking "where are the gates?" or "how is single-writer state enforced?" should find the answer here without running anything.

The code folder is named for what it is, for example `plugin/` or `agents/`. It is published as it ran. The README states the specification revision it implements, and the date the code was exported.
