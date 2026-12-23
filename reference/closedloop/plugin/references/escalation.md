# Escalation policy

One policy governs when work stops for the human, and every role and skill defers to it (Revision 5.1, Human
touchpoints). A blocking question parks only the affected unit or task. It replaces Revision 4's five escalation
triggers; each of those is still a blocking question, under the row it became.

| Row (`trigger`) | Situation | Handling |
|---|---|---|
| `harm` | Possible data loss, a privacy or security impact, or scale beyond the production profile | Blocking question |
| `money` | What a customer is charged, refunded or entitled to | Blocking question |
| `business_semantics` | Business semantics the requirement leaves open, where the options differ in what users can do and the choice is costly to reverse | Blocking question |
| `contract` | A change to a public contract, conflicting sources of truth, or contradiction of the approved architecture or a decision record | Blocking question |
| `cheap_detail` | A user-visible detail that is cheap to change later, such as wording, a default or an ordering | Assumption, listed for veto in the scope summary or the pull request |
| `other` | Anything else | Decided by the role and written to the assumptions log |

Revision 4's triggers map onto it: `data_loss`, `privacy` and `security` are `harm`; `requirement_gap` is
`business_semantics`; `public_contract`, `conflict` and `approved_record` are `contract`. A trigger still written
with an old name is read as its row.

## In a verdict

A role returns `needs_decision` only where a row says "Blocking question". Each question in `verdict.json`
`questions` names its row in `trigger` and carries its options and a recommendation:

```json
{"id": "Q-1", "trigger": "money", "text": "...", "options": ["...", "..."], "recommendation": "..."}
```

Everything else is decided and recorded in `assumptions`. `unit-run.py` fails an implementer run whose verdict asks a
question that names no row, or a row that is decided rather than asked (`schemas.question_problems`).
The `spec-valid` gate does the same for an unanswered question in `readiness.json`; a Revision 4 trigger name is read
as its row.

## Always the human's, whatever the row

These reach the human through the digest as inbox items, not as role questions: lowering a track below its floor,
waiving a gate, or changing the system's own gates and definitions; a scope widening that touches protected paths or
crosses the track floor; a unit past its rework limit; a build deviation that contradicts the architecture or an
approved record; a blocking finding the reviewer upholds after a push-back (`rebuttal:<finding>`); a not-applicable
claim that drops a promised requirement (`drop-requirement:<AC-n>`); any proposal to accept a blocking security
finding.
