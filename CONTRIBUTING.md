# Contributing

Contributions are welcome in two forms: changes to the specification, and new reference implementations.

## Changing the specification

Open an issue before a pull request. Describe:

- **The failure.** What went wrong, or would go wrong, when a team followed the specification as written.
- **The evidence.** Run history, a measured result, or a concrete scenario. The specification changes on measured evidence, not preference (design principle 13).
- **The change.** Which section changes, and how.

Then open a pull request that follows the rules in [`AGENTS.md`](AGENTS.md): keep the text generic, keep counts and cross-references in step, update the revision line and add a CHANGELOG entry.

Fixes to typos and broken references can go straight to a pull request.

## Adding a reference implementation

Add a folder under `reference/` that follows the layout in [`reference/README.md`](reference/README.md), and add a row for it to that file's table. It must be safe to publish: no secrets, personal data, internal hostnames or private identifiers. The checklist is in [`AGENTS.md`](AGENTS.md).

## License

By contributing, you agree that your contribution is licensed under the [MIT License](LICENSE).
