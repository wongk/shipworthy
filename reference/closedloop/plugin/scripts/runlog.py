"""Read what a task or workstream already records: its role runs (cost, turns, tokens, time) and its findings.

Shared by usage-report.py, stage-ledger.py, budget-check.py and measure.py. Read-only but for record_killed.

A run is one headless role session. unit-run.py leaves units/<U>/runs/<role>-<mode>-r<n>-<ts>.{meta.json,json};
plan-run.py and arch-run.py leave runs/<nnn>-<role>-<mode>[-r<n>].{meta.json,json} in the task or workstream dir.
The .json is the session's `--output-format json` result (total_cost_usd, num_turns, duration_ms, usage). A session
killed at its time limit leaves none: its .meta.json carries `killed`, what its transcript says it used. For one killed
before that was recorded, `measure.py killed --apply` keeps the same under `killed` in the root's measurements.json.

A finding record carries an id, the stage that raised it, a severity and an outcome. Outcomes:
  fixed, declined, false_positive   the spec's three
  duplicate                         folded into another finding, which carries the outcome
  open                              raised in the latest round and not yet decided
  unrecorded                        no decision was recorded for it (a plan or architecture critic finding the
                                    next revision answered without saying how)
`basis` says where the outcome came from: `recorded` (a triage item or an explicit `outcome` field) or `derived`.
"""
import datetime
import glob
import json
import os
import re

import unit_records
from support import plugin_params, read_json_or_none as read_json, same_sha, write_json

# The stage a role's run belongs to, by (role, mode); a role with one stage maps from (role, None).
STAGE = {
    ("requirements-analyst", None): "requirements",
    ("requirements-critic", None): "requirements-critique",
    ("architect", None): "architecture",
    ("architecture-critic", None): "architecture-critique",
    ("planner", None): "plan",
    ("plan-critic", None): "plan-critique",
    ("implementer", "build"): "build",
    ("implementer", "rework"): "rework",
    ("implementer", "polish"): "polish",
    ("implementer", "rebase"): "merge",
    ("test-engineer", None): "hygiene",
    ("reviewer", None): "review",
    ("security-reviewer", None): "security-review",
    ("triage", None): "triage",
    ("pr-shepherd", None): "merge",
    ("release-engineer", None): "merge",
}
STAGE_ORDER = ["requirements", "requirements-critique", "architecture", "architecture-critique", "plan",
               "plan-critique", "build", "hygiene", "review", "security-review", "triage", "rework", "polish",
               "pr-review", "merge", "other"]
# A triage disposition, or an explicit outcome, as a finding outcome. `accept` is the implementer accepting a
# finding (Revision 5.1 triage); `push_back` is triage upholding the implementer's contest.
OUTCOME = {"fix": "fixed", "fixed": "fixed", "accept": "fixed", "accepted": "fixed",
           "decline": "declined", "declined": "declined",
           "push_back": "false_positive", "pushback": "false_positive", "push-back": "false_positive",
           "false_positive": "false_positive", "invalid": "false_positive",
           "duplicate": "duplicate"}
OUTCOMES = ("fixed", "declined", "false_positive", "duplicate", "open", "unrecorded")
RUN_NAME = re.compile(r"^(?:\d{3}-)?(?P<role>[a-z]+(?:-[a-z]+)*?)(?:-(?P<mode>[a-z]+))?(?:-r(?P<round>\d+))?(?:-\d+)?$")


def parse_time(s):
    if not s:
        return None
    try:
        return datetime.datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc)
    except ValueError:
        return None


def stage_of(role, mode):
    return STAGE.get((role, mode)) or STAGE.get((role, None)) or "other"


def tokens(result):
    u = (result or {}).get("usage") or {}
    return sum(int(u.get(k) or 0) for k in
               ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))


def past_kills(task_dir):
    """{run: its `killed` record} of the task's runs killed before kills were recorded in their own .meta.json."""
    path = os.path.join(os.path.dirname(os.path.abspath(task_dir)), "measurements.json")
    return (read_json(path) or {}).get("killed") or {}


def run_name(task_dir, meta_path):
    """How measurements.json names a run: <task>/units/<U>/runs/<stem>."""
    root = os.path.dirname(os.path.abspath(task_dir))
    return os.path.relpath(os.path.abspath(meta_path), root)[:-len(".meta.json")]


def spent(meta, result):
    """{cost, turns, secs, tokens} of one run: its result, or for a session killed at its limit its `killed` record."""
    killed = (meta or {}).get("killed") or {}
    if killed and not result:
        return {k: killed.get(k) or 0 for k in ("cost", "turns", "secs", "tokens")}
    r = result or {}
    return {"cost": float(r.get("total_cost_usd") or 0), "turns": int(r.get("num_turns") or 0),
            "secs": round(float(r.get("duration_ms") or 0) / 1000, 1), "tokens": tokens(result)}


def transcript_usage(transcripts, worktree, role, start, end):
    """What a session of `role` in `worktree` used between two times (epoch seconds), read from its transcript, or None
    when there is none. On 282 finished implementer sessions the cost came within 3% of the reported one, and turns (tool calls plus
    one) within 1%. A model without a price in params `model_prices` is named in `unpriced` and costs nothing here."""
    prices, messages, tools = plugin_params().get("model_prices") or {}, {}, set()
    for path in glob.glob(os.path.join(transcripts, re.sub(r"[^A-Za-z0-9]", "-", worktree), "*.jsonl")):
        if os.path.getmtime(path) < start:
            continue
        agent = None
        with open(path, errors="replace") as fh:
            for line in fh:
                try:
                    d = json.loads(line)
                except ValueError:  # the line the kill cut short
                    continue
                agent = d.get("agentSetting") or agent
                if d.get("type") != "assistant" or agent != f"delivery:{role}":
                    continue
                at = datetime.datetime.fromisoformat(d["timestamp"].replace("Z", "+00:00")).timestamp()
                if not start - 1 <= at <= end:
                    continue
                m = d["message"]
                messages[m.get("id")] = m
                tools |= {b["id"] for b in m.get("content") or [] if isinstance(b, dict) and b.get("type") == "tool_use"}
    if not messages:
        return None
    cost, count, unpriced = 0.0, 0, set()
    for m in messages.values():
        u, price = m.get("usage") or {}, prices.get(m.get("model"))
        count += tokens({"usage": u})
        if not price:
            unpriced.add(str(m.get("model")))
            continue
        hour = (u.get("cache_creation") or {}).get("ephemeral_1h_input_tokens") or 0
        cost += ((u.get("input_tokens") or 0) * price["input"] + (u.get("output_tokens") or 0) * price["output"]
                 + (u.get("cache_read_input_tokens") or 0) * price["cache_read"] + hour * price["input"] * 2
                 + ((u.get("cache_creation_input_tokens") or 0) - hour) * price["input"] * 1.25) / 1e6
    return {"cost": round(cost, 4), "turns": len(tools) + 1, "tokens": count,
            **({"unpriced": sorted(unpriced)} if unpriced else {})}


def killed_record(transcripts, worktree, role, start, end):
    """The `killed` record of a session killed at `end`. Never raises for a transcript it cannot read: the kill is what
    must be recorded."""
    try:
        used = transcript_usage(transcripts, worktree, role, start, end)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        used = None
    return dict(used or {"cost": None, "turns": None, "tokens": None}, secs=round(end - start, 1))


def record_killed(stem, transcripts, worktree, start, end, **more):
    """Write into <stem>.meta.json that its session was killed at `end`, and what it used."""
    meta = read_json(stem + ".meta.json") or {}
    write_json(stem + ".meta.json",
               dict(meta, killed=dict(killed_record(transcripts, worktree, meta.get("role"), start, end), **more)))


def runs(root):
    """Every role run under a task or workstream dir, oldest first: dicts with unit, role, mode, round, stage,
    started_at, cost, turns, secs (agent time from duration_ms), tokens, model, stem, ok."""
    out, past = [], past_kills(root)
    # Before the planner rename (build step 5, attempt 4) a task's issue-level planner ran as `architect`.
    is_task = os.path.exists(os.path.join(root, "state.json"))
    metas = glob.glob(os.path.join(root, "runs", "*.meta.json")) + \
        glob.glob(os.path.join(root, "units", "*", "runs", "*.meta.json"))
    for meta_path in metas:
        meta = read_json(meta_path) or {}
        if past and "killed" not in meta:
            meta["killed"] = past.get(run_name(root, meta_path))
        stem = meta_path[:-len(".meta.json")]
        unit = None
        parts = os.path.relpath(meta_path, root).split(os.sep)
        if parts[0] == "units":
            unit = parts[1]
        result = read_json(stem + ".json")
        role, mode = meta.get("role"), meta.get("mode")
        if not role:
            m = RUN_NAME.match(os.path.basename(stem))
            role, mode = (m.group("role"), m.group("mode")) if m else ("unknown", None)
        if is_task and role == "architect":
            role = "planner"
        out.append({
            "unit": unit, "role": role, "mode": mode, "round": meta.get("round"), "stage": stage_of(role, mode),
            "started_at": meta.get("started_at"), "model": meta.get("model"), "stem": os.path.basename(stem),
            **spent(meta, result),
            "ok": bool(result) and not result.get("is_error"),
            "short_circuit": bool(meta.get("short_circuit")),
        })
    out.sort(key=lambda r: (r["started_at"] or "", r["stem"]))
    return out


def record(root):
    """The task's state.json or the workstream's workstream.json (None when neither exists)."""
    return read_json(os.path.join(root, "state.json")) or read_json(os.path.join(root, "workstream.json"))


def wall_seconds(root, now=None):
    """{(unit or None, step): wall-clock seconds} spent in each task stage and unit step, from the state history:
    the delay each stage adds. A stage still current counts up to `now` (default: the time of the last event)."""
    st = record(root) or {}
    hist = [h for h in st.get("history") or [] if h.get("to") and not str(h["to"]).startswith("track:")]
    out = {}
    last_event = parse_time(hist[-1]["at"]) if hist else None
    end = now or last_event
    entered = {}
    for h in hist:
        key_unit = h.get("unit")
        t = parse_time(h.get("at"))
        if t is None:
            continue
        prev = entered.get(key_unit)
        if prev:
            step, since = prev
            out[(key_unit, step)] = out.get((key_unit, step), 0) + max(0.0, (t - since).total_seconds())
        entered[key_unit] = (h["to"], t)
    for key_unit, (step, since) in entered.items():
        if end and step not in ("closed", "reconciled", "abandoned", "superseded"):
            out[(key_unit, step)] = out.get((key_unit, step), 0) + max(0.0, (end - since).total_seconds())
    return out


def _round_of(path, doc):
    m = re.search(r"-r(\d+)", os.path.basename(path))
    return doc.get("round") or (int(m.group(1)) if m else None)


def _triages(unit_dir):
    """Every triage and responses document of a unit, the current one first, then the archives (newest round
    first). Under accept/contest the implementer's accepts are in responses.json, and triage rules only on
    contests."""
    paths = []
    for kind in ("triage", "responses"):
        paths += [unit_records.current(unit_dir, kind)] + unit_records.archives(unit_dir, kind)[::-1]
    out = []
    for p in paths:
        doc = read_json(p)
        if doc:
            out.append((p, doc))
    return out


def _outcome(item):
    """(outcome, basis) of one triage item: an explicit `outcome` wins over the disposition."""
    for key in ("outcome", "disposition", "ruling", "decision", "response"):
        val = str(item.get(key) or "").strip().lower().replace(" ", "_")
        if val in OUTCOME:
            return OUTCOME[val], "recorded"
    return None, None


def unit_findings(root, uid):
    """Finding records for one unit: every review round's findings (stage review) and the PR's review threads
    and review bodies routed as findings (stage pr-review), each with the outcome its triage recorded."""
    d = os.path.join(root, "units", uid)
    triages = _triages(d)
    by_commit = {}
    for _, doc in triages:
        by_commit.setdefault(doc.get("review_commit"), []).append(doc)

    def outcome_for(fid, commit):
        """The outcome the triage or responses of the review that raised it recorded (same review commit). Review
        finding ids restart every round, so another round's F-1 is not this one; a PR thread (commit None), whose
        id is unique, takes any document naming it."""
        docs = [doc for _, doc in triages] if commit is None else \
            [doc for c, ds in by_commit.items() if same_sha(c, commit) for doc in ds]
        for doc in docs:
            for it in doc.get("items") or []:
                if str(it.get("finding")) == str(fid):
                    oc, basis = _outcome(it)
                    if oc:
                        return oc, basis
        return None, None

    seen, out = set(), []
    reviews = [unit_records.current(d, "review")] + unit_records.archives(d, "review")
    docs = []
    for p in reviews:
        doc = read_json(p)
        if not doc:
            continue
        key = (doc.get("commit"), doc.get("mode"), json.dumps(doc.get("findings") or [], sort_keys=True))
        if key in seen:
            continue
        seen.add(key)
        docs.append(doc)
    latest_round = max([doc.get("round") or 0 for doc in docs] or [0])
    for doc in sorted(docs, key=lambda x: (x.get("round") or 0)):
        rnd = doc.get("round")
        for f in doc.get("findings") or []:
            oc, basis = outcome_for(f.get("id"), doc.get("commit"))
            if oc is None:
                oc, basis = ("open" if rnd == latest_round else "unrecorded"), "derived"
            out.append({"id": f"{uid}:r{rnd}:{f.get('id')}", "unit": uid, "stage": "review", "round": rnd,
                        "severity": f.get("severity"), "outcome": oc, "basis": basis,
                        "source": f.get("source"), "text": (f.get("text") or "")[:160]})
    threads = read_json(os.path.join(d, "pr-threads.json")) or {}
    for f in threads.get("findings") or []:
        oc, basis = outcome_for(f.get("id"), None)
        if oc is None:
            # A thread id may be triaged bare (the comment id) rather than as pr-thread-<id>.
            oc, basis = outcome_for(str(f.get("comment") or ""), None)
        if oc is None:
            oc, basis = "open", "derived"
        out.append({"id": f"{uid}:pr:{f.get('id')}", "unit": uid, "stage": "pr-review", "round": None,
                    "severity": f.get("severity"), "outcome": oc, "basis": basis, "source": f.get("source") or "pr",
                    "text": (f.get("text") or "")[:160]})
    return out


def critic_findings(root, stage):
    """Finding records of a plan or architecture critic (critic/findings.r<n>.json, findings.json the latest).
    The author's next revision answers them without recording how, so outcomes are derived: a finding the
    author disputed (the verdict's `disputes`) is declined; a blocking or should_fix finding followed by a
    revision is fixed when no finding of the next round repeats its kind at the same place; a note is unrecorded;
    anything in the last round is open when blocking, else unrecorded."""
    d = os.path.join(root, "critic")
    rounds = {}
    for p in glob.glob(os.path.join(d, "findings.r*.json")):
        doc = read_json(p)
        m = re.search(r"\.r(\d+)\.json$", p)
        if doc and m:
            rounds[int(m.group(1))] = doc
    if not rounds:
        doc = read_json(os.path.join(d, "findings.json"))
        if doc:
            rounds[1] = doc
    disputed = {str(x.get("finding") or x.get("id") or x) if isinstance(x, dict) else str(x)
                for x in ((record(root) or {}).get("disputes") or (read_json(os.path.join(root, "verdict.json")) or {})
                          .get("disputes") or [])}
    last = max(rounds) if rounds else 0
    out = []
    for n in sorted(rounds):
        nxt = rounds.get(n + 1) or {}
        later = {(f.get("kind"), f.get("where")) for f in nxt.get("findings") or []}
        for f in rounds[n].get("findings") or []:
            grade = f.get("grade")
            if n == last:
                oc = "declined" if f.get("id") in disputed else ("open" if grade == "blocking" else "unrecorded")
            elif grade == "note":
                oc = "unrecorded"
            elif (f.get("kind"), f.get("where")) in later:
                oc = "unrecorded"  # raised again: the next round's record carries it
            else:
                oc = "fixed"
            out.append({"id": f"{stage}:r{n}:{f.get('id')}", "unit": None, "stage": stage, "round": n,
                        "severity": grade, "outcome": oc, "basis": "derived", "source": f.get("kind"),
                        "text": (f.get("text") or "")[:160]})
    return out


def findings(root):
    """Every finding record of a task or workstream dir."""
    st = record(root) or {}
    out = []
    if os.path.exists(os.path.join(root, "workstream.json")):
        out += critic_findings(root, "architecture-critique")
    else:
        out += critic_findings(root, "plan-critique")
    for u in st.get("units") or []:
        out += unit_findings(root, u["id"])
    return out
