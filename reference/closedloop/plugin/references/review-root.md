# Proving which tree the review read (ISS-25)

A chunk's review runs in the chunk's worktree, but the reviewer and verifier fleet are spawned
Tasks, and a Task's working directory is the **session's** — the main checkout. A fleet that
reads the main checkout reviews the wrong commit and returns an ordinary-looking verdict.

## What the plugin guarantees (code-review ≥3.10, #191)

- `resolve-scope` always populates `review_root` — for a branch review, the toplevel of the
  checkout it ran in, which is the chunk worktree — and `review_root_sha`, the commit that
  checkout held. It fails rather than write an empty root.
- Every stage that dispatches agents re-proves the root: it exists, is a worktree root, is still
  on `review_root_sha`, and no file in the diff has changed since. When it cannot, the run aborts.
- `head_sha` is PR-scope only. A branch review — every chunk — leaves it **empty**, so it proves
  nothing here.

The plugin owns `scope.json`. Never write to it; a hand-set root is exactly what the re-proof
exists to distrust.

## Code intelligence stays on

The plugin turns code intelligence off (`CODE_INTEL_ALLOWED=false`) only when it creates a
per-run PR-head worktree, recorded as a non-empty `worktree_path`. That happens only for a
local PR review whose checkout is not already the PR head — never for a chunk.

Because the chunk worktree is not the session's primary checkout, the plugin sets
`CODE_INTEL_REQUIRE_ROOT_ARG=true`: reviewers use only code-intelligence tools they can point at
`review_root` through a root, repo, or project argument. A tool that can only answer for the
session's checkout sits out that run, because its answer describes a different commit.

## Assert — prove which tree was read

Before reporting any verdict, read `<cr_dir>/scope.json` and check all of:

- `review_root` resolves (`realpath`) to the chunk's worktree
- `review_root_sha` equals `git -C <worktree> rev-parse HEAD`
- `base_ref` is the chunk's `base_ref`, not the repo default
- `worktree_path` is empty — otherwise code intelligence was off for this review

Any one failing is a **phase failure** — write `{"phase_failed": "review_root_unproven"}` and
stop the chunk. A verdict over an unknown tree is not a weaker pass; it is not a result. An empty
`review_root` means the installed plugin predates #191: update it rather than work around it.
