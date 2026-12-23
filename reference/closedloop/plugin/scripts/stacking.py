"""Which branch a unit stands on: an open parent's, else the default branch.

Two parent rules, over the same notion of open (not merged, reconciled, abandoned or superseded):
  rebase_target  the unit's `stacked_on` unit while it is open: what a unit at merge rebases onto (unit-run.py
                 rebase) and what transition.py rebased checks.
  pr_parent      the first open `depends_on` unit: the PR's base, the body's Stacked-on line, the pr guard's body
                 check, and the base CI evidence runs against (unit-run.py base, shepherd.py). The git-flow gate
                 checks the PR base by the same rule.
Once a unit has started they name the same parent: transition.py starts a unit only when every dependency is
reconciled or is its stacked_on parent at merge or merged. A stacked parent abandoned or superseded after the
child started is closed under both, so the child's rebase and its PR's base both fall back to the default branch
(pr_parent used to keep naming the dead parent, whose branch never merges).
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from schemas import UNIT_CLOSED  # noqa: E402


def rebase_target(parent, default_branch):
    """The branch a unit rebases onto, given its stacked_on unit (or None)."""
    return parent["branch"] if parent and parent["status"] not in UNIT_CLOSED else default_branch


def stacked_target(st, unit, default_branch):
    """The branch the unit's change is judged against (base-drift, removed-callers): its stacked_on parent's branch
    while that parent is open and has one, else the default branch."""
    pid = unit.get("stacked_on")
    parent = next((u for u in st["units"] if u["id"] == pid), None) if pid else None
    return rebase_target(parent if parent and parent.get("branch") else None, default_branch)


def pr_parent(st, unit):
    """The open depends_on unit this one is stacked on, or None."""
    by_id = {u["id"]: u for u in st["units"]}
    open_ = [by_id[d] for d in unit.get("depends_on") or [] if d in by_id and by_id[d]["status"] not in UNIT_CLOSED]
    return open_[0] if open_ else None


def pr_base(st, unit, default_branch):
    """The branch the unit's PR targets: pr_parent's, else the default branch."""
    parent = pr_parent(st, unit)
    return parent["branch"] if parent else default_branch
