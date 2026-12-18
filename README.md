# Shipworthy

Shipworthy is a system for agentic software delivery, from requirements to verified production. Specialized AI agents do the work. Deterministic gates decide whether it may move on. Every piece of work is reviewed by an agent that did not write it, and a human approves what cannot be undone.

This repository holds two things:

- **The specification** ([`spec/definition.md`](spec/definition.md)): a repository-independent definition of the system. It covers the roles, the work hierarchy, the lifecycle and its gates, the state model, and the human touchpoints. It also lists every parameter a team binds when adopting it.
- **Reference implementations** ([`reference/`](reference/)): how particular teams bound those parameters and built the system for their own repository and way of working. They are written to be read, not installed. Each one is specific to its team.

## How to read this repository

1. Start with the specification's **Design principles** and **System overview**. They explain the rest.
2. Read **Lifecycle stages and gates**, **Roles** and **State model** for how work moves and who may touch what.
3. To adopt the system, work through the **Adaptation checklist** near the end of the specification.
4. Use a reference implementation to see one set of answers. Its README maps each section of the specification to the files that implement it.

## Status

The specification is at revision 5.1; [`spec/CHANGELOG.md`](spec/CHANGELOG.md) records each revision. It assumes Claude Code with subagents, skills and hooks, a git host with protected branches, and a CI system.

## Contributing

See [`CONTRIBUTING.md`](CONTRIBUTING.md). Changes to the specification start as an issue that describes the failure they fix.

## License

[MIT](LICENSE).
