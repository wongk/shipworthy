"""Clearance of a unit's HEAD: every enabled build, hygiene and review gate last passed (or was waived, or skipped) at
HEAD. release.py preflight, the pre-push guard and the pr guard all judge it here.

A gate enabled (gates.json `enabled_at`) after the unit already passed its steps at HEAD is not owed at that HEAD
(ISS-6 U1, U2: gates enabled while they waited at merge blocked every PR write). A new commit runs every gate,
that one included.
"""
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


def waiver_for(state, gate, unit_id, head):
    """The waiver that settles `gate` for the unit `unit_id` (None: a stage gate) at `head`, or None. A waiver bound
    to a commit (a granted contest, a human merge) holds there only; a new commit runs the gate again. transition.py
    applies it before running a gate, and the watch before its ready gates."""
    for w in (state or {}).get("waivers") or []:
        if w.get("gate") == gate and w.get("unit") == unit_id:
            if w.get("commit") and w["commit"] != head:
                continue
            return w
    return None


def predates(unit, gate, head, enabled_at):
    """True when `gate` was enabled after the unit already passed its steps at `head`: it has no record of the gate,
    and some step gate passed there before the gate existed."""
    since = (enabled_at or {}).get(gate)
    if not since or (unit.get("gates") or {}).get(gate):
        return False
    return any((r.get("commit") or "") == head and r.get("result") in PASSING and (r.get("at") or "") < since
               for r in (unit.get("gates") or {}).values())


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
