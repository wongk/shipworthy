#!/usr/bin/env python3
"""Validate a campaign phase file against its declared schema, and compute the 6f gate.

    validate-phase.py <kind> <path>             exit 0 valid, 1 invalid
    validate-phase.py gate <review> <resolve>   prints RERUN / SKIP + reason, exit 0 valid
    validate-phase.py coverage <cr_dir>         exit 0 every bug-hunter partition reported, 1 not

<kind> is one of: prune review rereview resolve outcome digest campaign

Why this exists. Campaign's contract says a phase failed when its JSON is "absent,
unparsable, or missing a required key". Across 24 real chunks that third clause never fired
once: prd-4/A4's review.json drifted its keys, the 6f gate could not be computed, and no
rereview.json was ever written. Nothing noticed. A rule that lives only in prose is not a gate.

Shape matters as much as presence. prd-4/B1 carried every required key and still broke the
gate, because it wrote prod_files_changed as absolute worktree paths while blocking_high[].file
is repo-relative -- so the gate's intersection term was guaranteed empty.

Extra top-level keys are reported as DRIFT, not failure. Real findings stay useful; drift
stays visible.
"""
import json
import sys

LIST, DICT, STR, BOOL, NUM = "list", "dict", "str", "bool", "num"
PATHS = "paths"        # list of repo-relative path strings
FINDINGS = "findings"  # list of objects each carrying a repo-relative "file"

REQUIRED = {
    "prune": {
        "reviewed": NUM, "cut": NUM, "kept": NUM, "rewritten": NUM,
        "kept_instead_of_asked": LIST, "files_touched": PATHS,
    },
    "review": {
        "cr_dir": STR, "verdict": STR, "verdict_reason": STR,
        "counts": DICT, "blocking_high": FINDINGS, "hygiene_exit": BOOL,
    },
    "resolve": {
        "fixed": LIST, "pushed_back": LIST, "declined": LIST, "still_open": LIST,
        "prod_files_changed": PATHS, "test_files_changed": PATHS,
        "commits": LIST, "verification": LIST,
    },
    "outcome": {
        "schema_version": NUM, "chunk_id": STR, "attempt": NUM, "status": STR,
        "branch": STR, "worktree": STR, "base_ref": STR, "criteria": DICT,
        "ledger": LIST, "deviations": LIST, "verification": LIST, "blockers": LIST,
        "mechanisms": LIST,
    },
    "digest": {
        "schema_version": NUM, "input_slug": STR, "plan_slug": STR,
        "unit_vocabulary": STR, "units": LIST,
    },
    "campaign": {
        "schema_version": NUM, "id": STR, "repo_root": STR, "inputs": LIST,
        "concurrency": DICT, "agents": DICT, "chunks": LIST, "status": STR,
    },
}

ENUMS = {
    "review": {"verdict": {"APPROVED", "NEEDS_ATTENTION", "CHANGES_REQUESTED"}},
    "outcome": {"status": {"complete", "partial", "split", "aborted"}},
}

COUNTS_KEYS = {"verified", "justified", "rejected", "pending_verification", "coverage_gaps"}

INTRODUCES = {"reuse", "extend", "replace", "new"}


def introduces_errors(i, unit):
    """A unit names each mechanism its plan creates and how it looked for one that exists."""
    rows = unit.get("introduces") if isinstance(unit, dict) else None
    if not isinstance(rows, list):
        return [f"units[{i}].introduces: missing (required; [] when nothing reusable is created)"]
    errs = []
    for j, r in enumerate(rows):
        at = f"units[{i}].introduces[{j}]"
        if not isinstance(r, dict):
            errs.append(f"{at}: expected object, got {type(r).__name__}")
            continue
        if not isinstance(r.get("capability"), str) or not r["capability"].strip():
            errs.append(f"{at}.capability: expected a non-empty string")
        disp = r.get("disposition")
        if disp not in INTRODUCES:
            errs.append(f"{at}.disposition: {disp!r} not one of {sorted(INTRODUCES)}")
        if disp == "new" and not (isinstance(r.get("searched"), list) and r["searched"]):
            errs.append(f"{at}.searched: 'new' needs the queries that found no prior art")
        if disp in ("reuse", "extend", "replace") \
                and not (isinstance(r.get("prior_art"), list) and r["prior_art"]):
            errs.append(f"{at}.prior_art: {disp!r} needs the existing mechanism named")
    return errs


def bad_path(p):
    """Repo-relative, POSIX, normalized. Anything else breaks a set-intersection gate."""
    if not isinstance(p, str) or not p:
        return "not a non-empty string"
    if p.startswith("/") or (len(p) > 1 and p[1] == ":"):
        return "absolute path (must be repo-relative)"
    if p.startswith("./") or ".." in p.split("/"):
        return "not normalized (./ or ..)"
    if "\\\\" in p:
        return "backslash separator (use POSIX /)"
    return None


def check_type(name, val, spec, errs):
    if spec == NUM:
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            errs.append(f"{name}: expected number, got {type(val).__name__}")
    elif spec == STR and not isinstance(val, str):
        errs.append(f"{name}: expected string, got {type(val).__name__}")
    elif spec == BOOL and not isinstance(val, bool):
        errs.append(f"{name}: expected boolean, got {type(val).__name__}")
    elif spec == DICT and not isinstance(val, dict):
        errs.append(f"{name}: expected object, got {type(val).__name__}")
    elif spec in (LIST, PATHS, FINDINGS) and not isinstance(val, list):
        errs.append(f"{name}: expected array, got {type(val).__name__}")
    elif spec == PATHS:
        for i, p in enumerate(val):
            why = bad_path(p)
            if why:
                errs.append(f"{name}[{i}]: {why} -- {p!r}")
    elif spec == FINDINGS:
        for i, f in enumerate(val):
            if not isinstance(f, dict):
                errs.append(f"{name}[{i}]: expected object, got {type(f).__name__}")
            elif "file" not in f:
                errs.append(f"{name}[{i}]: missing 'file'")
            else:
                why = bad_path(f["file"])
                if why:
                    errs.append(f"{name}[{i}].file: {why} -- {f['file']!r}")


def load(path):
    try:
        with open(path) as fh:
            doc = json.load(fh)
    except FileNotFoundError:
        return None, [f"absent: {path}"]
    except json.JSONDecodeError as e:
        return None, [f"unparsable: {e}"]
    if not isinstance(doc, dict):
        return None, [f"top level is {type(doc).__name__}, expected object"]
    return doc, []


def validate(kind, path):
    """Return (doc, errors, drift); doc is None when the file was unusable entirely."""
    doc, errs = load(path)
    if doc is None:
        return None, errs, []

    # rereview is either a full review, or an explicit reasoned decline.
    if kind == "rereview":
        if "skipped_because" in doc:
            reason = doc["skipped_because"]
            if not isinstance(reason, str) or not reason.strip():
                return doc, ["skipped_because: expected a non-empty reason string"], []
            return doc, [], sorted(set(doc) - {"skipped_because"})
        kind = "review"

    spec = REQUIRED.get(kind)
    if spec is None:
        return doc, [f"unknown kind {kind!r}"], []

    for key, want in spec.items():
        if key not in doc:
            errs.append(f"missing required key: {key}")
        else:
            check_type(key, doc[key], want, errs)

    for key, allowed in ENUMS.get(kind, {}).items():
        if key in doc and doc[key] not in allowed:
            errs.append(f"{key}: {doc[key]!r} not one of {sorted(allowed)}")

    if kind == "review" and isinstance(doc.get("counts"), dict):
        for k in sorted(COUNTS_KEYS - set(doc["counts"])):
            errs.append(f"counts.{k}: missing")

    if kind == "digest" and isinstance(doc.get("units"), list):
        for i, unit in enumerate(doc["units"]):
            errs.extend(introduces_errors(i, unit))

    # A split names what it left behind, or the orchestrator has nothing to carry forward.
    if kind == "outcome" and doc.get("status") == "split":
        deferred = doc.get("deferred")
        if not isinstance(deferred, list) or not deferred:
            errs.append("deferred: status split needs a non-empty list")
        else:
            for i, d in enumerate(deferred):
                if not isinstance(d, dict) or not isinstance(d.get("slug"), str) \
                        or not isinstance(d.get("unit"), str):
                    errs.append(f"deferred[{i}]: expected {{slug, unit}} strings")
        spec = dict(spec, deferred=LIST)

    return doc, errs, sorted(set(doc) - set(spec))


def coverage(cr_dir):
    """Did a bug hunter report on every partition the review planned?

    Above its unified threshold the review splits the diff into partitions and caps how many
    bug hunters it spawns. A partition past the cap gets no agent and the run still finishes,
    so the files nobody hunted read as reviewed. ISS-20 C3 and C6 shipped that way.
    """
    import os
    path = os.path.join(cr_dir, "partitions.json")
    doc, errs = load(path)
    if doc is None:
        if errs and errs[0].startswith("absent"):
            print("COMPLETE: no partitions.json (fast path or hygiene exit)")
            return 0
        report("partitions.json", errs, [])
        return 1
    parts = doc.get("partitions")
    if not isinstance(parts, list):
        print("INCOMPLETE: partitions.json has no partitions list", file=sys.stderr)
        return 1
    missing = [p for p in parts
               if not os.path.exists(os.path.join(cr_dir, f"agent_bha_p{p.get('id')}.json"))]
    loc, limit = doc.get("total_changed_loc"), doc.get("unified_threshold_loc")
    if doc.get("partition_mode") == "partitioned":
        print(f"NOTE: partitioned review, {loc} changed lines over the {limit}-line unified "
              "threshold: no single bug hunter saw the whole diff")
    if missing:
        for p in missing:
            files = [f.get("file") for f in p.get("files", [])]
            print(f"INCOMPLETE: partition {p.get('id')} has no bug hunter -- {len(files)} files, "
                  f"{p.get('total_loc')} lines: {', '.join(map(str, files))}")
        return 1
    print(f"COMPLETE: {len(parts)} partition(s), each with a bug hunter")
    return 0


def report(label, errs, drift):
    for e in errs:
        print(f"  FAIL  {label}: {e}", file=sys.stderr)
    for d in drift:
        print(f"  DRIFT {label}: undeclared top-level key {d!r}", file=sys.stderr)


def main(argv):
    if len(argv) < 3:
        print(__doc__.strip(), file=sys.stderr)
        return 2

    mode = argv[1]

    if mode == "coverage":
        return coverage(argv[2])

    if mode != "gate":
        _, errs, drift = validate(mode, argv[2])
        report(argv[2].split("/")[-1], errs, drift)
        if errs:
            print(f"INVALID {argv[2]}", file=sys.stderr)
            return 1
        extra = f"  ({len(drift)} undeclared key(s))" if drift else ""
        print(f"VALID {argv[2]}{extra}")
        return 0

    if len(argv) < 4:
        print("gate needs <review.json> <resolve.json>", file=sys.stderr)
        return 2

    rv, rv_err, rv_drift = validate("review", argv[2])
    rs, rs_err, rs_drift = validate("resolve", argv[3])
    report("review", rv_err, rv_drift)
    report("resolve", rs_err, rs_drift)
    if rv_err or rs_err:
        # Refusing to guess is the point: A4 skipped its gate in silence.
        print("GATE UNCOMPUTABLE -- phase failure, do not proceed to 6f", file=sys.stderr)
        return 1

    prod = list(rs["prod_files_changed"])
    overlap = sorted(set(prod) & {f["file"] for f in rv["blocking_high"]})

    if len(prod) > 2:
        print(f"RERUN: {len(prod)} prod files changed (> 2)")
    elif overlap:
        print(f"RERUN: resolve touched a blocking/high file -- {', '.join(overlap)}")
    else:
        print(f"SKIP: {len(prod)} prod file(s) changed, none overlapping blocking_high")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
