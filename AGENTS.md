# AGENTS.md

Instructions for coding agents working in this repository.

## What this repository is

- `spec/definition.md` is the specification of Shipworthy, a system for agentic software delivery. It is the product of this repository.
- `spec/CHANGELOG.md` records every revision of the specification.
- `reference/<team>/` holds one team's implementation of the specification, published for reading. See `reference/README.md` for what each one contains.

There is no build and no test suite. Checking a change means reading it against the rules below.

## Editing the specification

- **Keep it generic.** The specification names no company, repository, tracker, CI system, cloud or language. Claude Code is the one tool it assumes. Anything a team decides at adoption is a placeholder written like `<stack>`.
- **A new placeholder is a new parameter.** Add it to the table in **Adaptation checklist**, and update the count in that section's first sentence.
- **Keep counts in step with lists.** Several sentences state how many items follow: the design principles, the parts in the system overview, the specialist roles, the parameters and the build steps. When you add or remove an item, update every sentence that counts it.
- **Cross-reference by section name**, for example "see Deterministic components". Section names are the only anchors. If you rename a section, update every reference to it.
- **Every revision changes two places**: the revision line at the end of **Purpose and how to use this document**, and a new entry at the top of `spec/CHANGELOG.md`.
  - Raise the major number when something the specification lists as "Fixed by this definition" changes: a principle, a role boundary, the work hierarchy, a contract, the state model or a gate rule.
  - Raise the minor number for anything else: clarifications, new defaults, new failure modes, wording.
- **Record why.** A CHANGELOG entry says what changed and what failure or evidence prompted it, in a few sentences.

## Writing style

Match the existing text.

- Sentence-case headings.
- Short, plain, declarative sentences. One idea per sentence.
- American spelling: behavior, generalize, catalog.
- No em dashes or en dashes. Use a colon, a comma, parentheses or a new sentence.
- Lists of rules lead with a bold phrase that states the rule, followed by the reason.
- Use tables for mappings: component to form, parameter to binding, role to scope.
- Dates are written like December 18, 2026.

## Reference implementations

- A reference implementation records what a team actually built and ran. Do not edit it to match a newer revision of the specification. Note the revision it implements in its README instead.
- `reference/closedloop/` is exported from a private working copy. Changes made here are overwritten by the next export. Fix the source and export again.
- A new reference implementation follows the layout in `reference/README.md`.

## This repository is public

Before committing, check that nothing below is in the change:

- Secrets, tokens, keys or connection strings.
- Personal data, or anyone's email address.
- Absolute home-directory paths, internal hostnames, or the names of private repositories.
- Internal ticket or document IDs, customer names, or unpublished metrics that identify a company's customers or campaigns.

If any appears, remove it or replace it with a placeholder. Never commit it and remove it later: git history is public too.
