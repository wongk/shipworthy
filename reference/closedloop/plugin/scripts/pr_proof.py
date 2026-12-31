#!/usr/bin/env python3
"""The targeted test proof the repo requires in a PR's `## Test plan` (params `repo.pr.test_proof`).

One passing proof counts for the PR's life (the repo's #4), as long as its commit is still one of the PR's: a rebase
drops it. It is run last, once nothing else is left on the PR (watch.py `proof_due`), so that it covers the most. The
repo's own command writes it: this script never composes a proof, and nothing in the loop adds the label that lets a PR
through untested (a human's statement).

Usage (the orchestrator's session only; it holds the closedloop-graph tools, which a role does not):
  pr_proof.py status --task-dir DIR --unit U
      Exit 0: the unit's PR needs no proof, or its body holds one that counts; the block is then kept in
      units/<U>/test-proof.json, which `release.py body` puts back when it regenerates the body.
      Exit 10: a proof is needed, and why. Exit 1: cannot tell.
  pr_proof.py run --task-dir DIR --unit U [--graph FILE ...] [--choice all|smaller|skip --said "<the human's answer>"]
      Run the tests and write the proof into the PR (minutes to over an hour: run it as a job). One runs at a time on
      this computer; the others wait in line (run_slot.py, and the repo's own line), and no other queue is needed around
      it. The output is kept in units/<U>/runs/test-proof-<ts>.log. Exit 1 when a test failed or did not run. Nothing
      runs when the PR already holds a proof that counts.
      The repo's command picks the tests itself. Exit 10: it cannot for this branch (cut before `pnpm tests-for`, or
      that cannot answer) and no test ran; the output holds the exact closedloop-graph call for the pushed head, which
      keys of each reply page to save, and where. Save them and run again with one --graph per page.
      Exit 11: the selection is nearly a whole lane, and the repo wants a human to choose (its #2); no test ran. The
      question is kept in units/<U>/proof-decision.json, for that commit only. Ask the human, then run again with their
      --choice and --said, their own words. A rerun at that commit repeats the choice. `smaller` and `skip` give the PR a
      record of what was not tested and no proof: it merges only once the human has added the label themselves.

The command runs in the unit's worktree, or, for a branch cut before the command existed, in the unit's base checkout
(`unit-run.py base`) pointed at the worktree.
"""
import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import github  # noqa: E402
import sessions  # noqa: E402
import support  # noqa: E402
import repo_queue  # noqa: E402
import run_slot  # noqa: E402
from support import read_json_or_none, write_json  # noqa: E402
from unit_records import Refused  # noqa: E402

RECORD, DECISION = "test-proof.json", "proof-decision.json"
UNTESTED_LABEL = "untested-merge-approved"
UNDECIDED = "TEST_PROOF_NEEDS_DECISION"
OFFERED = re.compile(r"^.* --choice (all|smaller|skip) --decision ([0-9a-f]{16})$", re.M)
INCOMPLETE = 3  # the repo's exit for a record of what was not tested
START, END = "<!-- targeted-test-proof:start -->", "<!-- targeted-test-proof:end -->"
HEADLINE = re.compile(r"^\*\*Targeted test proof\*\* for commit `([0-9a-f]{40})`: .*?(\d+) failed, (\d+) not run, .*"
                      r"Fingerprint `([0-9a-f]{64})`\.\s*$", re.M)
FILES = re.compile(r"^<details><summary>Test files</summary><code>(.*)</code></details>\s*$", re.M)


def config():
    return (support.plugin_params()["repo"].get("pr") or {}).get("test_proof")


def unit_dir(task_dir, uid):
    return os.path.join(task_dir, "units", uid)


def the_unit(task_dir, uid):
    st = read_json_or_none(os.path.join(task_dir, "state.json")) or {}
    u = next((u for u in st.get("units") or [] if u["id"] == uid), None)
    if not u:
        raise Refused(f"no unit {uid} in {task_dir}/state.json")
    return u


def git(wt, *argv):
    p = subprocess.run(["git", "-C", wt, *argv], capture_output=True, text=True)
    if p.returncode != 0:
        raise Refused(f"git {argv[0]}: {p.stderr.strip()[-300:]}")
    return p.stdout.strip()


def block_of(body):
    """The proof block in a PR body, markers included, or None."""
    text = (body or "").replace("\r\n", "\n")
    start = text.find(START)
    end = text.find(END, start)
    return text[start:end + len(END)] if start >= 0 and end >= 0 else None


def problem(block):
    """Why `block` is no passing proof, or None. The repo's check also holds one of the newest commit to the changed
    files."""
    m, files = HEADLINE.search(block or ""), FILES.search(block or "")
    if not m or not files:
        return "the PR's description has no targeted test proof"
    _, failed, not_run, fingerprint = m.groups()
    if int(failed) or int(not_run):
        return f"the proof has {failed} failed and {not_run} not run test file(s)"
    if hashlib.sha256(files.group(1).encode()).hexdigest() != fingerprint:
        return "the proof's fingerprint does not match its list of test files"
    return None


def new_log(task_dir, uid, kind):
    """The path for the output of a proof run that starts now: units/<U>/runs/<kind>-<ts>.log."""
    runs = os.path.join(unit_dir(task_dir, uid), "runs")
    os.makedirs(runs, exist_ok=True)
    return os.path.join(runs, f"{kind}-{int(time.time())}.log")


def pr_commits(pr):
    """The commits GitHub lists for the PR (its first 250)."""
    owner, name, number = github.pr_ref(pr)
    code, out, err = github.gh_run(["api", "--paginate", f"repos/{owner}/{name}/pulls/{number}/commits?per_page=100",
                                    "--jq", ".[].sha"])
    if code != 0:
        raise github.GhError(f"cannot list the PR's commits: {(err or out).strip()[-300:]}")
    return out.split()


def owed(task_dir, uid):
    """Why the unit's open PR needs a proof run, or None; a proof its body holds that counts is recorded.
    GhError when GitHub cannot be read."""
    cfg, pr = config(), the_unit(task_dir, uid).get("pr")
    if not cfg or not pr:
        return None
    doc = github.gh_json(["pr", "view", str(pr), "--json", "body,headRefOid,baseRefName,state"])
    if doc.get("state") != "OPEN" or doc.get("baseRefName") not in cfg["bases"]:
        return None  # a stacked PR is asked for one once it is retargeted
    block, head = block_of(doc.get("body")), doc.get("headRefOid") or ""
    why = problem(block)
    if why:
        return why
    commit = HEADLINE.search(block).group(1)
    if commit != head and commit not in pr_commits(pr):
        return f"the proof is for {commit[:12]}, which is no longer a commit of the PR"
    write_json(os.path.join(unit_dir(task_dir, uid), RECORD), {"commit": commit, "block": block})
    return None


def recorded(task_dir, uid, head):
    """The recorded proof block of `head` itself, or None: what says the tests passed there."""
    rec = read_json_or_none(os.path.join(unit_dir(task_dir, uid), RECORD)) or {}
    return rec.get("block") if rec.get("commit") == head else None


def carried(task_dir, uid, wt, head):
    """The block a body written for `head` holds: the recorded proof while its commit is still on the branch, else the
    record of what the human chose not to test at `head`; None when there is neither."""
    rec = read_json_or_none(os.path.join(unit_dir(task_dir, uid), RECORD)) or {}
    if rec.get("commit") and (rec["commit"] == head or subprocess.run(
            ["git", "-C", wt, "merge-base", "--is-ancestor", rec["commit"], head], capture_output=True).returncode == 0):
        return rec["block"]
    return (decision(task_dir, uid, head) or {}).get("block")


def decision(task_dir, uid, head):
    """The repo's question about the size of the run at `head`, with the human's answer once there is one, or None."""
    rec = read_json_or_none(os.path.join(unit_dir(task_dir, uid), DECISION)) or {}
    return rec if rec.get("commit") == head else None


def awaits_label(task_dir, uid, head):
    """Whether the human chose to leave tests of `head` out, and the PR holds the record: only their label is left."""
    return bool((decision(task_dir, uid, head) or {}).get("block"))


def runner(task_dir, u):
    """(directory the repo's command runs in, extra environment)."""
    cfg, wt = config(), u["worktree"]
    if os.path.isfile(os.path.join(wt, cfg["script"])):
        return wt, {}
    base = (read_json_or_none(os.path.join(unit_dir(task_dir, u["id"]), "base.json")) or {}).get("worktree")
    if not base or not os.path.isfile(os.path.join(base, cfg["script"])):
        raise Refused(f"the branch predates {cfg['script']}: run unit-run.py base --task-dir {task_dir} --unit "
                      f"{u['id']} first, then this again")
    return base, {cfg["worktree_env"]: os.path.abspath(wt)}


def prepared(task_dir, uid):
    """(unit, head, command, directory, environment): the worktree is clean at the PR's pushed head."""
    cfg, u = config(), the_unit(task_dir, uid)
    if not cfg:
        raise Refused("params repo.pr.test_proof is not set: this repo asks for no proof")
    wt = u.get("worktree")
    if not u.get("pr") or not wt or not os.path.isdir(wt):
        raise Refused(f"unit {uid} needs an open PR and its worktree on disk")
    head = git(wt, "rev-parse", "HEAD")
    if git(wt, "status", "--porcelain"):
        raise Refused("the worktree has uncommitted or untracked files: a proof is for a commit")
    live = github.gh_json(["pr", "view", str(u["pr"]), "--json", "headRefOid"]).get("headRefOid")
    if live != head:
        raise Refused(f"the worktree is at {head[:12]} and the PR at {str(live)[:12]}: push first")
    git(wt, "fetch", "-q", "origin", cfg["bases"][0])
    cwd, extra = runner(task_dir, u)
    return u, head, cfg["command"], cwd, support.test_env("proof", dict(sessions.scrubbed_env(keep=sessions.GH_TOKENS), **extra))


def cmd_status(a):
    why = owed(a.task_dir, a.unit)
    print(f"PROOF NEEDED: {why}" if why else "no proof run is needed")
    return 10 if why else 0


def asks_for_graph(output, head):
    """Whether the repo's command answered with the closedloop-graph call for `head` instead of running tests: it prints
    the call's arguments on a line of their own (exit 0 before its #1, exit 1 since)."""
    for line in output.splitlines():
        if line.startswith("{"):
            try:
                change = json.loads(line).get("change")
            except ValueError:
                continue
            if isinstance(change, dict) and change.get("head") == head:
                return True
    return False


def cmd_run(a):
    graphs = [os.path.abspath(g) for g in a.graph]
    missing = [g for g in graphs if not os.path.isfile(g)]
    if missing:
        raise Refused(f"no such page: {', '.join(missing)}")
    if bool(a.choice) != bool((a.said or "").strip()):
        raise Refused("--choice is the human's, and --said their own words: give both or neither")
    if the_unit(a.task_dir, a.unit).get("pr") and not owed(a.task_dir, a.unit):
        print("no proof run is needed")
        return 0
    if a.choice:
        answer(a)
    if a.choice == "skip":  # no test runs, so it need not wait for one
        return run_proof(a, graphs)
    with run_slot.slot(f"test proof {os.path.basename(os.path.abspath(a.task_dir))} {a.unit}"):
        with repo_queue.held(runner(a.task_dir, the_unit(a.task_dir, a.unit))[0]):
            return run_proof(a, graphs)


def answer(a):
    """Record the human's choice with the question it answers."""
    head = git(the_unit(a.task_dir, a.unit)["worktree"], "rev-parse", "HEAD")
    asked = decision(a.task_dir, a.unit, head)
    if not asked:
        raise Refused(f"the repo asked for no choice at {head[:12]}: run without --choice first")
    if a.choice not in asked["choices"]:
        raise Refused(f"the choices are {', '.join(asked['choices'])}")
    asked = {k: v for k, v in asked.items() if k != "block"}
    write_json(os.path.join(unit_dir(a.task_dir, a.unit), DECISION),
               dict(asked, choice=a.choice, said=a.said.strip(), at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())))


def ask(a, head, output, log):
    """Keep the repo's question and print it for the human, without the commands an agent could run in their place."""
    offered = OFFERED.findall(output)
    if not offered:
        raise Refused(f"the repo's command wants a human's choice and names none (whole output in {log})")
    os.rename(log, log.replace("test-proof-", "proof-decision-"))  # not a run: measure.py counts those
    question = OFFERED.sub("", output[output.index(UNDECIDED):]).strip()
    write_json(os.path.join(unit_dir(a.task_dir, a.unit), DECISION),
               {"commit": head, "digest": offered[0][1], "choices": [c for c, _ in offered], "question": question})
    graphs = "".join(f" --graph {g}" for g in a.graph)
    print(f"{question}\n\nDECISION NEEDED: no test ran, and nobody waits for this one meanwhile. Ask the human, with "
          f"the numbers above. Then, as a job:\n  python3 {os.path.abspath(__file__)} run --task-dir {a.task_dir} --unit "
          f"{a.unit}{graphs} --choice {'|'.join(c for c, _ in offered)} --said \"<their answer>\"")
    return 11


def run_proof(a, graphs):
    """The proof run itself, once the computer's test slot is held: what it runs on is read only then."""
    u, head, command, cwd, env = prepared(a.task_dir, a.unit)
    argv = command + [x for g in graphs for x in ("--graph", g)] + ["--pr", str(github.pr_ref(u["pr"])[2])]
    chosen = decision(a.task_dir, a.unit, head) or {}
    if chosen.get("choice"):
        argv += ["--choice", chosen["choice"], "--decision", chosen["digest"]]
    log = new_log(a.task_dir, a.unit, "test-proof")
    with open(log, "w") as fh:
        code = subprocess.run(argv, cwd=cwd, env=env, stdout=fh, stderr=subprocess.STDOUT).returncode
    with open(log, errors="replace") as fh:
        output = fh.read().rstrip()
    if not graphs and asks_for_graph(output, head):
        pages = os.path.join(os.path.abspath(unit_dir(a.task_dir, a.unit)), "test-proof", head[:12])
        os.makedirs(pages, exist_ok=True)
        print(f"{output}\n\nGRAPH NEEDED: no test ran. Save the pages as {pages}/page-0.json, page-1.json, ... and in "
              f"place of step 5 run, as a job:\n  python3 {os.path.abspath(__file__)} run --task-dir {a.task_dir} "
              f"--unit {a.unit} --graph <each page>")
        return 10
    if code == 2 and UNDECIDED in output:
        return ask(a, head, output, log)
    if code == INCOMPLETE and chosen.get("choice") in ("smaller", "skip"):
        body = github.gh_json(["pr", "view", str(u["pr"]), "--json", "body"]).get("body")
        if not block_of(body):
            raise Refused(f"the PR's description has no record of what was not tested (output in {log})")
        write_json(os.path.join(unit_dir(a.task_dir, a.unit), DECISION), dict(chosen, block=block_of(body)))
        print(f"UNTESTED {head[:12]}: the human chose `{chosen['choice']}`, and the PR's description says what was not "
              f"tested. It merges only once they add the label `{UNTESTED_LABEL}` to the PR themselves, after its newest "
              "commit: tell them so, with the link. Never add it for them")
        return 0
    if code != 0:
        print("\n".join(output.splitlines()[-40:]))
        raise Refused(f"no proof for {head[:12]} (exit {code}; whole output in {log})")
    why = owed(a.task_dir, a.unit)
    if not why and not recorded(a.task_dir, a.unit, head):
        why = f"the PR's proof is not for {head[:12]}"
    if why:
        raise Refused(f"the command passed, but {why} (output in {log})")
    print(f"PROVEN {head[:12]}: the proof is in the PR's description")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=("status", "run"))
    ap.add_argument("--task-dir", required=True)
    ap.add_argument("--unit", required=True)
    ap.add_argument("--graph", action="append", default=[])
    ap.add_argument("--choice", choices=("all", "smaller", "skip"))
    ap.add_argument("--said")
    a = ap.parse_args(argv)
    if os.environ.get("DELIVERY_ROLE"):
        print("REFUSED the test proof is the orchestrator's: a role session does not run it")
        return 1
    try:
        return {"status": cmd_status, "run": cmd_run}[a.cmd](a)
    except (Refused, github.GhError) as e:
        print(f"REFUSED {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
