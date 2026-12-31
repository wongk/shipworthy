"""Clearance of a unit's HEAD: every enabled build, hygiene and review gate last passed (or was waived, or skipped) at
HEAD. release.py preflight, the pre-push guard and the pr guard all judge it here.

A gate enabled (gates.json `enabled_at`) after the unit already passed its steps at HEAD is not owed at that HEAD
(ISS-6 U1, U2: gates enabled while they waited at merge blocked every PR write). A new commit runs every gate,
that one included.
"""
import subprocess

import support

STEPS = ("build", "hygiene", "review")
PASSING = ("pass", "waived", "skipped")  # skipped: a conditional gate whose trigger was absent at that commit


def step_gates():
    """The enforced gates of the build, hygiene and review steps, in step order, each once: enabled and not shadow
    (a shadow gate is logged, never recorded on the unit, so it is never owed)."""
    cfg = support.gates()
    shadow = cfg.get("shadow") or []
    names = []
    for step in STEPS:
        names += [g for g in cfg["steps"].get(step, []) if g in cfg["enabled"] and g not in shadow and g not in names]
    return names


def waiver_for(state, gate, unit_id, head, holds=lambda w: True):
    """The waiver that settles `gate` for the unit `unit_id` (None: a stage gate) at `head`, or None. A waiver bound
    to a commit (a granted contest, a human merge) holds there only; a new commit runs the gate again (scope-check then
    reads its own grants: the widened files triage ruled on stay granted). transition.py
    applies it before running a gate, and the watch before its ready gates. holds: a further test of each waiver."""
    for w in (state or {}).get("waivers") or []:
        if w.get("gate") == gate and w.get("unit") == unit_id:
            if (w.get("commit") and w["commit"] != head) or not holds(w):
                continue
            return w
    return None


def approved_machinery(state, unit_id):
    """The enforcement paths the human approved for the unit (waivers `machinery:<path>`)."""
    return {w["gate"].split(":", 1)[1] for w in (state or {}).get("waivers") or []
            if w.get("unit") == unit_id and str(w.get("gate", "")).startswith("machinery:")}


def _entry(wt, commit, path):
    """`path` at `commit` as git lists it (mode and blob), "" when it is absent, None when git cannot say."""
    p = subprocess.run(["git", "-C", wt, "--literal-pathspecs", "ls-tree", "-z", commit or "-", "--", path],
                       capture_output=True, text=True)
    return p.stdout if p.returncode == 0 else None


def carried_machinery(state, unit_id, built=True):
    """{path: (unit, commit)} for the enforcement paths the human approved for the unit this one was cut out of
    (`split_from`), when the change is the one built there: the file at HEAD is the file at that commit, and nobody
    else changed it since (the operator's ruling of December 30, 2026: an approval follows an unchanged file; any other
    edit is asked again). built=False: before the build, the paths that can still be taken over so."""
    units = {u["id"]: u for u in (state or {}).get("units") or []}
    unit = units.get(unit_id) or {}
    cut, wt = unit.get("split_from"), unit.get("worktree")
    if not cut or not wt or not unit.get("base"):
        return {}
    source = units.get(cut["unit"]) or {}
    out = {}
    for path in approved_machinery(state, cut["unit"]):
        then, before = _entry(wt, cut["commit"], path), _entry(wt, cut["base"], path)
        if None in (then, before) or then == before:
            continue  # not readable, or never changed there: there is no approved change to carry
        starts = [before, then]
        if source.get("base") == cut["base"] and source.get("head"):
            starts.append(_entry(wt, source["head"], path))  # the part of the change the source unit kept
        if _entry(wt, unit["base"], path) in [s for s in starts if s is not None] \
                and (not built or _entry(wt, "HEAD", path) == then):
            out[path] = (cut["unit"], cut["commit"])
    return out


def cleared_machinery(state, unit_id):
    """The enforcement paths the unit's change at HEAD may touch: approved for it, or carried over unchanged."""
    return approved_machinery(state, unit_id) | set(carried_machinery(state, unit_id))


def predates(unit, gate, head, enabled_at):
    """True when `gate` was enabled after the unit already passed its steps at `head`: it has no record of the gate,
    and some step gate passed there before the gate existed."""
    since = (enabled_at or {}).get(gate)
    if not since or (unit.get("gates") or {}).get(gate):
        return False
    return any((r.get("commit") or "") == head and r.get("result") in PASSING and (r.get("at") or "") < since
               for r in (unit.get("gates") or {}).values())


def owed(unit, head):
    """The step gates that keep the unit from being clear at `head`: no record, not passed, or passed elsewhere."""
    return [g for g in step_gates() if problems(unit, head, [g])[0]]


def problems(unit, head, gates=None, enabled_at=None):
    """(problems, deferred) for the unit at `head`: a line per gate in `gates` (default step_gates()) that did not
    last pass there, and the gates not owed until the next commit (predates)."""
    if gates is None:
        gates = step_gates()
    if enabled_at is None:
        enabled_at = support.gates().get("enabled_at") or {}
    out, deferred = [], []
    for g in gates:
        rec = (unit.get("gates") or {}).get(g)
        if not rec and predates(unit, g, head, enabled_at):
            deferred.append(g)
        elif not rec:
            out.append(f"gate {g} has no recorded result")
        elif rec.get("result") not in PASSING:
            out.append(f"gate {g} last recorded {rec.get('result')}")
        elif (rec.get("commit") or "") != head:
            out.append(f"gate {g} passed at {str(rec.get('commit'))[:12]}, not at HEAD {head[:12]}")
    return out, deferred
