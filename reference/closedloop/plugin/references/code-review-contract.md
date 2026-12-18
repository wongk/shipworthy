# code-review output contract

You're given CR_DIR, the artifact directory of one `code-review` plugin run
(path convention: `.closedloop-ai/code-review/cr-<5 digits>`).

## Read order
1. `$CR_DIR/review_result.json` — canonical envelope; the only file you normally need.
2. `$CR_DIR/verdict.json` — `{verdict: approve|needs_attention|decline,
   canonical_verdict: APPROVED|NEEDS_ATTENTION|CHANGES_REQUESTED, reason}`.
3. Fallbacks if the envelope is missing, in order:
   `findings_verified.json` → `findings_validated.json` (unverified; treat all as
   unconfirmed) → `hygiene.json`. If only `hygiene.json` exists with no
   `review_result.json`/`verdict.json`, the run intentionally stopped after
   deterministic hygiene checks (Gate A early exit) — report those findings and say
   no full review or verdict was produced. That is NOT a failure.

Ignore intermediate stage artifacts (`agent_*.json`, `findings.json`, `coverage.json`,
`spawn.json`, `partitions.json`, `signals.json`, `patches_*.txt`, `verifier_inputs/`) —
they are pre-normalization and pre-verification, and contain rejected/malformed
findings. Use them only to diagnose a missing envelope, or to read `verify_manifest.json` when
you need to distinguish a policy-skipped finding from a budget-deferred one.

## Envelope shape (review_result.json)
Run context: `schema_version`, `review_id`, `mode` (local|github), `intent`,
`pr_number`, `head_sha`, `diff_tip`, `review_branch`, `base_ref`, `diff_scope`.
Then `verdict`, `verdict_reason`, `stats{by_severity,by_category,by_reviewer,
verification}`, `telemetry{duration_ms,tokens,estimated_cost_usd,cache_hit_rate}`.

Findings are bucketed by verifier verdict into FIVE mutually exclusive arrays —
not one list. This is the thing to get right:

| Bucket                   | Treatment                                                     |
| ------------------------ | ------------------------------------------------------------- |
| `verified[]`             | The actionable findings. This is the answer.                   |
| `justified[]`            | Real, but the author documented a valid reason. Report separately, not as open issues. |
| `rejected[]`             | Verifier-disproved false positives. NEVER surface as issues.   |
| `pending_verification[]` | Verifier never ran. Report separately, labeled unconfirmed.    |
| `coverage_gaps[]`        | Review incompleteness (reviewer failed to run, budget exceeded, agent crashed) — not code defects. Surface as completeness caveats. |

Don't sum buckets into one "total findings" number without saying which you included.

## Finding fields
- `id` — `<reviewer_id>_f<index>` (e.g. `bha_p2_f3`). Stable per reviewer+input only.
- `severity` — BLOCKING | HIGH | MEDIUM. Primary ranking key.
- `priority` — 0=BLOCKING, 1=HIGH, 2=MEDIUM bug/DRY, 3=MEDIUM other. Lower = more urgent.
- `confidence` — 0.0–1.0, reviewer self-assessed.
- `category` — Correctness | Code Quality | Documentation | Hygiene | Repo Hygiene |
  ImpactAnalysis | TestQuality | Coverage | InjectionAttempt | CompanionChange | Security
- `issue` (≤80-char title), `explanation`, `recommendation`, `code_snippet`.
- `finding_scope` — `diff` | `system` | `pr_metadata`. **`file`/`line` are non-null ONLY
  when scope == `diff`.** Otherwise anchor on `system_marker`: `budget-exceeded`,
  `agent-failure`, `signal-extraction-failed`, `schema-version`, `coverage:<reviewer>`,
  `pr_description`, `commit:<sha>`.
- `reviewer` — `bug_hunter_a` | `bug_hunter_b` | `unified_auditor` | `impact` |
  `test_quality` | `hygiene` | `coverage-verifier` | `injection-detector` |
  `companion-validator` | `<named-critic-id>`.
- `evidence[]` — `{file, line, claim, snippet_hash}` the reviewer cited.
- `verifier_verdict`, `verifier_reasoning`, `evidence_checks[]`, `rejection_class`.
- `verifier_severity` — corrected severity on DOWNGRADE. **Use it instead of `severity`
  whenever it's present.**
- `human_review_recommended` — true → escalate.
- `external_impact[]` + `grep_query_used` — only on `category: "ImpactAnalysis"`. Each
  entry `{file, line, impact_type, description, callsite_snippet, discovery, confidence}`
  is a callsite that breaks. Report as the change's blast radius.
- `other_locations[]` — `{file, line, issue}`, same defect elsewhere. Fold into the one
  finding; don't re-report.
- `justification` — `.text` verbatim author text; `.source` is
  `code_comment:<file>:<line>` | `pr_description` | `commit_message:<sha>`.
- `out_of_hunk_kept: true` — anchor is outside the changed hunk (stale sibling call
  site). Still valid; label it a companion-change.

Tolerate unknown additive fields. If `schema_version` > 1, proceed but note it.

## Verifier verdicts

Not every finding is verified. Bucket membership is authoritative — `verifier_verdict`
alone does NOT tell you whether a finding is trustworthy.

| Verdict             | Bucket               | Treatment                                     |
| ------------------- | -------------------- | --------------------------------------------- |
| `CONFIRMED`         | verified             | Real. Face value.                              |
| `DOWNGRADE`         | verified             | Real but overstated — use `verifier_severity`. |
| `TENTATIVE`         | verified             | Unresolved or policy-escalated. Flag for human judgment. |
| `RE_ASSERTED`       | verified             | Operator override re-asserted it; fresh verification bypassed. Trust it. |
| `JUSTIFIED-INVALID` | verified             | Author's reason was refuted — original concern stands. |
| `null`              | **verified**         | Tier-skipped: never eligible for verification by policy. Report at face value — do NOT label unconfirmed or re-check. |
| `REJECTED`          | rejected             | Disproved. Suppress.                           |
| `JUSTIFIED-VALID`   | justified            | Author's reason holds.                         |
| `null`              | pending_verification | Genuinely unverified — over the 50-verification cap, or the verifier crashed. Report as unconfirmed. |

**Why some findings carry a null verdict in `verified[]`** — verification is tier-selected:
`Hygiene` category and `injection-detector` source are never verified (deterministic
producers, nothing to falsify); BLOCKING/HIGH always are; MEDIUM only when
`confidence < 0.85`; `out_of_hunk_kept: true` always. Eligible findings are ranked by
severity × confidence and capped at 50 — overflow lands in `pending_verification[]`.

To tell a policy skip from a cap overflow, read `$CR_DIR/verify_manifest.json`:
`skipped_no_verification[]` (by design) vs `deferred_budget[]` (budget). This is the only
intermediate artifact worth reading.

## Verdict precedence (first match wins)
1. Any required coverage gap → CHANGES_REQUESTED
2. Any BLOCKING finding (verified or system-scoped) → CHANGES_REQUESTED
3. Any HIGH finding → NEEDS_ATTENTION
4. ≥2 BLOCKING/HIGH ImpactAnalysis findings (default; operator-tunable) → NEEDS_ATTENTION
5. Any TENTATIVE finding → NEEDS_ATTENTION
6. Otherwise → APPROVED

Quote `verdict_reason` rather than re-deriving. APPROVED with a non-empty `verified[]`
is normal — it means only MEDIUMs remain.

## GitHub mode (mode == "github")
Also written at REPO ROOT, not in CR_DIR:
- `.closedloop-ai/code-review-findings.json` — `{schema_version, pr_number, head_sha,
  findings[]}` where `findings[]` is the envelope's `verified[]` only.
- `.closedloop-ai/code-review-summary.md` — rendered human summary.
- `.closedloop-ai/code-review-threads.json` — outdated threads to resolve.

`review_result.json` remains the source of truth; these are the publishing payload.

## Reporting checklist
1. Read the envelope + verdict.json; handle the hygiene-only case above.
2. Lead with `canonical_verdict` and `verdict_reason`.
3. Report `verified[]` sorted by `priority` ascending, using `verifier_severity` when
   present. Group `diff`-scoped findings by file; keep `system`/`pr_metadata` separate.
4. Briefly and separately: `justified[]`, `pending_verification[]`, `coverage_gaps[]`.
5. Never surface `rejected[]` as issues.
6. Give per-bucket counts, not one blended total.

Derived from plugins/code-review/SCHEMA.md, commands/start.md, and the helper source — there was no live cr-* directory in the repo to validate against.
