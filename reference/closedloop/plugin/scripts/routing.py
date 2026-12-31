"""Where a unit at triage, polish or merge may go next: (statuses, why), decided from its review cycle records.

Pure policy over records already read and validated: review.json, triage.json, the findings the implementer
accepted (responses.json), and at merge the unit's HEAD and the failures recorded there. transition.py, the only
writer, reads them (refusing a unit it cannot route) and moves the unit.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from support import same_sha  # noqa: E402

# Polishes per review cycle before low fixes go to rework instead.
POLISH_LIMIT = 2


def accepted_findings(review, responses):
    """Ids of the review's findings the implementer accepted in `responses` (which answers this review); none when
    there is no responses.json (triage disposed of every finding itself, before Revision 5.1)."""
    if responses is None:
        return []
    ids = {f["id"] for f in review["findings"]}
    return [i["finding"] for i in responses["items"] if i["response"] == "accept" and i["finding"] in ids]


def triage_routes(review, triage, accepted, polishes):
    """(statuses a triaged unit may move to, why). accepted: accepted_findings. polishes: a function returning how
    many times triage has sent the unit to polish this review cycle, called only when the route depends on it."""
    severity = {f["id"]: f["severity"] for f in review["findings"]}

    def counted(i):
        # A late finding (on lines the last rework left alone, or a re-raise) cannot reopen rework on its own: a
        # medium one goes in a polish (ISS-5 U2, U5: each full re-review found new mediums in code earlier rounds
        # had already read, and every unit hit the rework limit).
        # lc-debt: `late` is triage's claim, not checked against the interdiff; upgrade: a gate diffing each late
        # finding's file:line against the previous review commit.
        s = severity.get(i["finding"], "unknown")
        return "low" if i.get("late") and s == "medium" else s
    fixes = [counted(i) for i in triage["items"] if i["disposition"] == "fix"]
    # Under the accept/contest contract, every finding the implementer accepted is fixed too: triage ruled only on
    # the contested ones.
    fixes += [severity.get(f, "unknown") for f in accepted]
    approve = review["verdict"] == "approve"
    if approve and not fixes:
        return ["merge"], "the review approves and triage marks nothing fix"
    if approve and fixes and review["mode"] == "delta" and all(s in ("low", "medium") for s in fixes) \
            and polishes() < POLISH_LIMIT:
        # A medium finding on a polish commit is nearly always the polish's own fix left half done (ISS-5 U5,
        # a PR thread): another polish finishes it; a full rework cycle re-reviews the whole branch for it.
        return ["polish"], f"the delta review approves and its {len(fixes)} fix item(s) are low or medium: polish"
    if approve and all(s == "low" for s in fixes):
        if review["mode"] == "delta" and polishes() >= POLISH_LIMIT:
            return ["rework"], f"these low fixes are findings on the last of {POLISH_LIMIT} polishes"
        return ["polish"], f"the review approves and all {len(fixes)} fix item(s) are low: polish, not rework"
    if not fixes:
        return ["rework", "merge"], "changes requested, and triage marks nothing fix"
    worst = [s for s in fixes if s != "low"]
    return ["rework"], (f"{len(worst)} fix item(s) are {'/'.join(sorted(set(worst)))}" if worst
                        else "the review requests changes")


def polish_routes(review, triage, refresh=None):
    """(statuses a polished unit may move to, why)."""
    if evidence_unchecked(review, refresh):
        return [], "the ledger's evidence was rewritten and not re-checked: run the reviewer (acceptance mode)"
    if review.get("carried_from") and review["verdict"] == "approve":
        # The same change it was before the rebase: its findings were triaged then. Checked first: a triage run on
        # the carried review (ISS-6 U2) must not make it read as the review polish started from.
        return ["merge"], f"the review of {review['carried_from'][:12]} carries over the rebase unchanged"
    recheck = review["mode"] == "acceptance" and triage["round"] < review["round"]  # its commit never moves
    if same_sha(review["commit"], triage["review_commit"]) and not recheck:
        return ["triage"], ("review.json is still the review polish started from: review the polish commit "
                            "(a delta review) before it merges")
    if review["verdict"] == "approve" and not review["findings"]:
        return ["merge"], "the review of the polish commit approves with no findings"
    return ["triage"], (f"the review of the polish commit is {review['verdict']} with {len(review['findings'])} "
                        "finding(s): triage them")


def evidence_unchecked(review, refresh):
    """True when the ledger's evidence was rewritten (unit-run.py role --mode evidence: evidence-refresh.json) at the
    commit `review` covers and no acceptance re-check has followed."""
    return bool(refresh) and same_sha(refresh.get("commit") or "", review["commit"]) and \
        review["round"] <= refresh.get("round", 0)


def merge_routes(review, head, triage, pr, refusal, local, refresh=None):
    """(statuses a unit at merge may move to, why). Commits made after the PR opened (PR review fixes) were
    never gated, so they go back through polish: build, hygiene and a delta review, then merge again.
    head: the worktree's HEAD, or None; triage: triage.json, or None when it cannot be read; pr: the unit's PR;
    refusal, local, refresh: push-refusal.json, local-failure.json and evidence-refresh.json ({} when absent)."""
    if not head:
        # No worktree to compare against: leaving merge still runs review-coverage, which fails closed.
        return ["merged"], "the unit has no worktree HEAD to compare with the review"
    if same_sha(review["commit"], head):
        # A PR thread triage marked fix (ISS-13 U2): the implementer fixes it only in polish, so polish opens
        # before the fix commit exists. Merged stays open: the PR can be merged by someone regardless.
        reviewed = {f["id"] for f in review["findings"]}
        pr_fixes = [i["finding"] for i in (triage or {}).get("items", [])
                    if i["disposition"] == "fix" and i["finding"] not in reviewed
                    and same_sha(triage["review_commit"], head)]
        if pr_fixes:
            return ["polish", "merged"], f"triage marks {len(pr_fixes)} PR finding(s) fix at the reviewed HEAD"
        # The push was refused at the reviewed HEAD (the repo's pre-push hook; ISS-5 U3): the fix is a polish.
        if not pr and same_sha(refusal.get("commit") or "", head) and (refusal.get("output") or "").strip():
            return ["polish", "merged"], "the push was refused at the reviewed HEAD (units/<U>/push-refusal.json)"
        # A failure the orchestrator reproduced at the reviewed HEAD (unit-run.py local-failure; ISS-10 U3: a
        # test lane the PR's CI never runs deadlocked).
        if same_sha(local.get("commit") or "", head) and local.get("exit") != 0 and (local.get("output") or "").strip():
            return ["polish", "merged"], "a recorded local failure at the reviewed HEAD (units/<U>/local-failure.json)"
        if evidence_unchecked(review, refresh):
            return ["polish", "merged"], "the ledger's evidence was rewritten at the reviewed HEAD: re-check it in polish"
        return ["merged"], "the review covers HEAD"
    return ["polish"], (f"HEAD {head[:12]} is past the reviewed commit {str(review['commit'])[:12]}: commits made "
                        "after the PR opened go through polish (build, hygiene, a delta review) before merging")
