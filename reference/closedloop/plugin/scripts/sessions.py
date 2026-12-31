"""Headless role sessions: the launch policy and plumbing every role driver shares.

unit-run.py runs a unit's roles in the unit's worktree. plan-run.py and arch-run.py run the planning roles in a
planning worktree (`Planning`): each passes its own role registry (`Roles`) and the record its sessions run for
(`Workspace`), and nothing here reads a driver's globals. Each driver adds only its own rules: allow lists, deny
additions, environment, timeout handling and the checks after a run.
"""
import contextlib
import dataclasses
import glob
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import budget  # noqa: E402
import runlog  # noqa: E402
import support  # noqa: E402
from support import read_json_or_exit as read_json, write_json  # noqa: E402

PLUGIN = os.path.dirname(HERE)
LAUNCHER = os.path.join(PLUGIN, "profile", "delivery-claude")
TRANSITION = os.path.join(HERE, "transition.py")
GATES = os.path.join(HERE, "gates")
REFERENCES = os.path.join(PLUGIN, "references")
SKELETONS = os.path.join(PLUGIN, "skeletons")
WORKTREES = os.path.expanduser("~/.cache/delivery/worktrees")
MCP_DIR = os.path.expanduser("~/.cache/delivery/mcp")
PLAN_LOCKS = os.path.expanduser("~/.cache/delivery/locks")
TRANSCRIPTS = os.path.expanduser("~/.claude/projects")
SECRET_ENV = ("CLOSEDLOOP_API_KEY", "GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN")
GH_TOKENS = ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN")
# Only the driver indexes a worktree or drops its index.
CBM_WRITES = ["mcp__cbm__delete_project", "mcp__cbm__index_repository"]
# A headless role that parks itself never exits: nothing wakes it, and the orchestrator waits on the process
# (ISS-8's implementer committed at 16:53 and sat until 17:34; ISS-5 U3's test engineer scheduled a
# 20-minute wakeup). Roles run their commands in the foreground.
PARKING = ["ScheduleWakeup", "Monitor", "CronCreate", "RemoteTrigger"]
# A role session past this is killed: it has stopped making progress or is waiting on itself.
ROLE_TIMEOUT = 75 * 60
WRAP_UP = 15 * 60  # how long before that its brief tells an implementer to commit and write down what is left
CLEAN_UP = 20  # seconds what a session at its limit was running gets to clean up in, once interrupted
SESSION_ENV = "DELIVERY_SESSION"  # marks everything one session starts


def sh(*cmd, cwd=None, env=None, check=True, inp=None):
    p = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, input=inp)
    if check and p.returncode != 0:
        sys.exit(f"{' '.join(cmd)}: {p.stderr.strip()[-1500:] or p.stdout.strip()[-1500:]}")
    return p.stdout.strip()


CRITIC_ROUNDS = 3  # budgets.critic_rounds when params.json does not set it


def critic_budget(params):
    """budgets.critic_rounds: the revision rounds a plan version or an architecture text gets before it escalates."""
    return (params().get("budgets") or {}).get("critic_rounds", CRITIC_ROUNDS)


def critic_rounds(critic_dir):
    """The critic rounds archived in critic_dir: findings.r<n>.json, one per revision."""
    return len(glob.glob(os.path.join(critic_dir, "findings.r*.json")))


def archived_round(critic_dir, doc):
    """The round already holding `doc` (a rerun of the same revise), or None."""
    n = critic_rounds(critic_dir)
    return n if n and read_json(os.path.join(critic_dir, f"findings.r{n}.json")) == doc else None


def keep_critic_round(critic_dir, n, reviewed, stem):
    """Archive critic_dir/findings.json as findings.r<n>.json, and the text it reviewed as <stem>.r<n>.md."""
    shutil.copy(os.path.join(critic_dir, "findings.json"), os.path.join(critic_dir, f"findings.r{n}.json"))
    shutil.copy(reviewed, os.path.join(critic_dir, f"{stem}.r{n}.md"))
    return n


def need(ok, msg):
    if not ok:
        sys.exit(msg)


def now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def sha256(path):
    with open(path, encoding="utf-8") as fh:
        return hashlib.sha256(fh.read().encode()).hexdigest()


def scrubbed_env(keep=()):
    """This process's environment without the credentials no role may hold, but for the ones in `keep`."""
    return {k: v for k, v in os.environ.items() if k not in SECRET_ENV or k in keep}


# The code index

def npx_cbm(version):
    return ["npx", "-y", f"codebase-memory-mcp@{version}"]


def cbm(command, cache_dir, tool, args):
    """One codebase-memory-mcp CLI call against the index in `cache_dir`: its JSON reply, or its text."""
    out = sh(*command, "cli", "--quiet", tool, env=dict(os.environ, CBM_CACHE_DIR=cache_dir), inp=json.dumps(args))
    try:
        return json.loads(out)
    except ValueError:
        return out


def index_project(wt, call, what, strip=""):
    """The project `call` (a cbm(tool, args)) indexed `wt` as. Exits unless the index's root is `wt`: a role told
    to query it would otherwise read another checkout. `strip`: characters trimmed from the reported root."""
    project = call("index_repository", {"repo_path": wt})["project"]
    status = call("index_status", {"project": project})
    text = status if isinstance(status, str) else json.dumps(status)
    root = next((line.split("root_path: ", 1)[1].strip().strip(strip) for line in text.splitlines()
                 if "root_path: " in line), None)
    need(os.path.realpath(root or "") == os.path.realpath(wt),
         f"index root {root!r} is not the {what} {wt}: refusing to let roles query it")
    return project


def transcript(transcripts, worktree_path, session_id):
    return os.path.join(transcripts, re.sub(r"[^A-Za-z0-9]", "-", worktree_path), f"{session_id}.jsonl")


def cbm_usage(transcripts, worktree_path, session_id):
    """(codebase-memory-mcp calls, whether its tools were available) from a session's transcript, or (None, None)
    when there is no transcript. Available: a request offered an mcp__cbm__ tool, or ToolSearch returned one."""
    path = transcript(transcripts, worktree_path, session_id)
    if not session_id or not os.path.exists(path):
        return None, None
    n, available = 0, False
    with open(path) as fh:
        for line in fh:
            d = json.loads(line)
            if d.get("type") == "api-request-shape":
                tools = (d.get("shape") or {}).get("tools") or []
                available = available or any(str(t.get("name", "")).startswith("mcp__cbm__") for t in tools)
                continue
            content = (d.get("message") or {}).get("content")
            for b in content if isinstance(content, list) else []:
                if d.get("type") == "assistant" and b.get("type") == "tool_use" and \
                        b.get("name", "").startswith("mcp__cbm__"):
                    n += 1
                if b.get("type") == "tool_result" and isinstance(b.get("content"), list):
                    available = available or any(r.get("type") == "tool_reference" and
                                                 str(r.get("tool_name", "")).startswith("mcp__cbm__")
                                                 for r in b["content"] if isinstance(r, dict))
    return n, available or n > 0


def touched(transcripts, worktree_path, session_id, needles):
    """Tool inputs in a session's transcript that name any of `needles` (paths a blind phase must not read)."""
    path = transcript(transcripts, worktree_path, session_id)
    hits = []
    if not session_id or not os.path.exists(path):
        return hits
    with open(path) as fh:
        for line in fh:
            d = json.loads(line)
            content = (d.get("message") or {}).get("content")
            for b in content if d.get("type") == "assistant" and isinstance(content, list) else []:
                if b.get("type") == "tool_use":
                    s = json.dumps(b.get("input"))
                    hits += [n for n in needles if n in s]
    return sorted(set(hits))


# One headless session

def command(launcher, role, model, allow, deny, add_dirs, *, settings=None, resume=None, brief=None):
    """The launcher's argv for one headless session of `role`: a new one given `brief`, or `resume` (session id,
    message)."""
    cmd = [launcher, "-p", "--agent", f"delivery:{role}", "--model", model, "--output-format", "json",
           "--permission-mode", "default", "--allowedTools", *allow, "--disallowedTools", *deny]
    for d in add_dirs:
        cmd += ["--add-dir", d]
    if settings:
        cmd += ["--settings", settings]
    if resume:
        return cmd + ["--resume", resume[0], "--", resume[1]]
    return cmd + ["--", "Your task:\n" + json.dumps(brief, indent=2)]


def run(cmd, cwd, env):
    """The finished session's process; raises subprocess.TimeoutExpired after ROLE_TIMEOUT, once what it was running
    had CLEAN_UP seconds to clean up. Either way, nothing it started is left running."""
    mark = f"{SESSION_ENV}={uuid.uuid4()}"
    env = support.test_env("role", dict(env, **dict([mark.split("=", 1)])))
    # A background shell starts its jobs with SIGINT ignored, and everything below would inherit that.
    p = subprocess.Popen(cmd, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                         preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL))
    late = None
    try:
        out, err = p.communicate(timeout=ROLE_TIMEOUT)
        return subprocess.CompletedProcess(cmd, p.returncode, out, err)
    except subprocess.TimeoutExpired as e:
        late = e
        interrupt_marked(mark, p.pid)
        raise
    finally:
        if p.poll() is None:
            p.kill()
        stop_marked(mark)
        if late:
            with contextlib.suppress(subprocess.TimeoutExpired):
                late.stdout, late.stderr = p.communicate(timeout=5)


def marked(mark):
    """The pids of the processes whose environment holds `mark`."""
    said = subprocess.run(["ps", "-Eww", "-axo", "pid=,command="], capture_output=True, text=True, errors="replace")
    return [int(line.split(None, 1)[0]) for line in said.stdout.splitlines() if mark in line]


def interrupt_marked(mark, session):
    """Interrupt what the session `session` (a pid) is running and wait up to CLEAN_UP seconds for it to end. SIGINT, not
    SIGTERM: Python runs a `finally` on the first only (ISS-37 U1's mutation script was killed before it restored
    the production file). The session is stopped first, so it does not go on to its next step."""
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.kill(session, signal.SIGSTOP)
    for pid in marked(mark):
        if pid != session:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.kill(pid, signal.SIGINT)
    end = time.time() + CLEAN_UP
    while time.time() < end and set(marked(mark)) - {session}:
        time.sleep(0.5)


def stop_marked(mark):
    """Kill the processes whose environment holds `mark`. A role's background commands outlive it, in groups of their
    own and with no parent left to find them by (ISS-35 U1's tests ran on after it was killed)."""
    for _ in range(3):  # one may start another between the look and the kill
        pids = marked(mark)
        if not pids:
            return
        for pid in pids:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.kill(pid, signal.SIGKILL)
        time.sleep(0.2)


def save(runs, stem, proc):
    """The session's output and its stderr beside its record: <stem>.json and <stem>.err."""
    with open(os.path.join(runs, stem + ".json"), "w") as fh:
        fh.write(proc.stdout)
    with open(os.path.join(runs, stem + ".err"), "w") as fh:
        fh.write(proc.stderr)


def result(proc, role, err):
    """The session's JSON result; exits naming `err` (its stderr file) when there is none."""
    try:
        return json.loads(proc.stdout)
    except ValueError:
        sys.exit(f"{role}: exit {proc.returncode}; see {err}")


def report(role, r, t0, *extra):
    print(" ".join([f"{role}: turns={r.get('num_turns')}", f"cost=${r.get('total_cost_usd') or 0:.2f}",
                    f"secs={int(time.time() - t0)}", f"models={list((r.get('modelUsage') or {}).keys())}", *extra,
                    f"result={str(r.get('result'))[:400]}"]))


# Planning-worktree sessions (plan-run.py, arch-run.py)

@dataclasses.dataclass(frozen=True)
class Roles:
    """A driver's role registry: each role's default model tier, and the roles whose run is invalid without a
    codebase-memory-mcp call (any other role's run needs only the index's tools to have been available)."""
    tiers: dict
    must_call_cbm: tuple = ()


@dataclasses.dataclass(frozen=True)
class Workspace:
    """What planning sessions run for: the directory holding their records (a task dir, a workstream dir) and the
    id naming its planning worktree and MCP file, <id lowercased>-plan."""
    dir: str
    id: str

    @property
    def key(self):
        return self.id.lower()


# Isolation as in evals/replan-proof.py: the role reads the planning worktree, the workspace dir, and the plugin's
# rules and skeletons; no git, gh, network, interpreters, subagents or ClosedLoop. It writes only its own outputs.
PLANNING_ALLOW = ["Read", "Grep", "Glob", "mcp__cbm", "Bash(shasum *)", "Bash(ls *)", "Bash(wc *)"]
PLANNING_DENY = ["Bash(git *)", "Bash(gh *)", "Bash(curl *)", "Bash(wget *)", "Bash(python3 *)", "Bash(python *)",
                 "Bash(node *)", "Bash(npx *)", "Bash(uv *)", "WebFetch", "WebSearch", "Agent", "Task",
                 "mcp__closedloop", "mcp__closedloop-graph",
                 *CBM_WRITES, "mcp__cbm__manage_adr", "mcp__cbm__ingest_traces",
                 "Read(~/.claude/projects/**)", "Read(~/.claude/plugins/**)",
                 f"Read(/{os.path.join(PLUGIN, 'evals')}/**)",
                 *PARKING]


def rule(tool, path, tree=False):
    """A permission rule on an absolute path (`//abs/path`, or `//abs/path/**` for a tree)."""
    return f"{tool}(/{os.path.abspath(path)}{'/**' if tree else ''})"


def planning_path(d):
    return os.path.join(d, "planning.json")


def runs_dir(d):
    path = os.path.join(d, "runs")
    os.makedirs(path, exist_ok=True)
    return path


def last_session(d, role):
    """The session id of the role's latest run that has one, or None."""
    for meta in sorted(glob.glob(os.path.join(runs_dir(d), "*.meta.json")), reverse=True):
        if (read_json(meta) or {}).get("role") != role:
            continue
        try:
            with open(meta[:-len(".meta.json")] + ".json") as fh:
                sid = json.load(fh).get("session_id")
        except (OSError, ValueError, AttributeError):
            continue
        if sid:
            return sid
    return None


def outputs(d, *rels):
    missing = [r for r in rels if not os.path.exists(os.path.join(d, r))]
    need(not missing, f"the session wrote no {', '.join(missing)}; see the run's record in runs/")


def keep_answers(d, role, src):
    need(os.path.isfile(src), f"--answers {src}: no such file")
    dest_dir = os.path.join(d, "answers")
    os.makedirs(dest_dir, exist_ok=True)
    n = len(glob.glob(os.path.join(dest_dir, f"{role}-*.md"))) + 1
    dest = os.path.join(dest_dir, f"{role}-{n}.md")
    shutil.copy(src, dest)
    return os.path.abspath(dest)


def check_script(d, name, commands):
    """The one command a role runs to check its output: each gate in turn. Exit 1 when any fails; 3 when none fails
    but one could not be computed in this session (no credentials or network here; the orchestrator runs it again)."""
    briefs = os.path.join(d, "briefs")
    os.makedirs(briefs, exist_ok=True)
    path = os.path.abspath(os.path.join(briefs, f"check-{name}.sh"))
    lines = ["#!/bin/sh", "# Written by plan-run.py: the gates this role runs on its own output.", "rc=0", "unc=0",
             "gate() {", '  "$@"; c=$?', '  if [ $c -eq 3 ]; then unc=1; echo "UNCOMPUTABLE $(basename "$1"): fix it if the '
             'message names your output; otherwise the orchestrator reruns it"; elif [ $c -ne 0 ]; then rc=1; fi', "}"]
    for cmd in commands:
        lines.append(cmd if cmd.startswith("python3 ") else "gate " + cmd)
    lines += ['[ $rc -ne 0 ] && exit 1', '[ $unc -ne 0 ] && exit 3', "exit 0"]
    with open(path, "w") as fh:
        fh.write("\n".join(lines) + "\n")
    os.chmod(path, 0o755)
    return path


def gate_cmd(name, d):
    return f"{shlex.quote(os.path.join(GATES, name))} --task-dir {shlex.quote(os.path.abspath(d))}"


class Planning:
    """Sessions in a workspace's planning worktree: a detached checkout of origin/<default> at
    <worktrees>/<key>-plan, indexed by codebase-memory-mcp, which the roles read and never write. A workspace runs one
    session (and index) at a time, under its own lock in `locks`; workspaces run side by side. Every setting is the
    caller's: `params` is called for the config each time it is read, and `cbm_root` None is params
    code_intelligence.cache_dir, `cbm` None the npx package at its version."""

    def __init__(self, roles, *, params, worktrees=WORKTREES, cbm_root=None, mcp_dir=MCP_DIR, locks=PLAN_LOCKS,
                 transcripts=TRANSCRIPTS, launcher=LAUNCHER, cbm=None):
        self.roles, self.params, self.worktrees, self.cbm_root = roles, params, worktrees, cbm_root
        self.mcp_dir, self.locks, self.transcripts, self.launcher, self.cbm_command = \
            mcp_dir, locks, transcripts, launcher, cbm

    def cache_dir(self):
        return self.cbm_root or os.path.expanduser(self.params()["code_intelligence"]["cache_dir"])

    def worktree_path(self, ws):
        return os.path.join(self.worktrees, f"{ws.key}-plan")

    def mcp_file(self, ws):
        return os.path.join(self.mcp_dir, f"{ws.key}-plan.json")

    def origin_tip(self):
        p = self.params()["repo"]
        repo = os.path.expanduser(p["root"])
        sh("git", "-C", repo, "fetch", "-q", "origin", p["default_branch"])
        return sh("git", "-C", repo, "rev-parse", f"origin/{p['default_branch']}")

    def worktree(self, ws, tip=None):
        """(path, HEAD) of the planning worktree: a detached checkout of origin/<default>, created at the current tip
        when missing, moved to `tip` when one is given, and otherwise left where it is."""
        repo = os.path.expanduser(self.params()["repo"]["root"])
        wt = self.worktree_path(ws)
        if os.path.isdir(wt):
            if tip:
                sh("git", "-C", wt, "checkout", "-q", "--detach", tip)
            return wt, sh("git", "-C", wt, "rev-parse", "HEAD")
        tip = tip or self.origin_tip()
        os.makedirs(self.worktrees, exist_ok=True)
        sh("git", "-C", repo, "worktree", "add", "-q", "--detach", wt, tip)
        return wt, tip

    def cbm(self, tool, args):
        command = self.cbm_command or npx_cbm(self.params()['code_intelligence']['version'])
        return cbm(command, self.cache_dir(), tool, args)

    def index(self, ws, wt, head):
        """planning.json, after (re)indexing the worktree when its HEAD moved."""
        rec = read_json(planning_path(ws.dir)) or {}
        if rec.get("worktree") == wt and rec.get("indexed_head") == head and rec.get("cbm_project"):
            return rec
        t = time.monotonic()
        project = index_project(wt, self.cbm, "planning worktree", strip='",')
        rec.update(worktree=wt, base=head, default_branch=self.params()["repo"]["default_branch"],
                   cbm_cache_dir=self.cache_dir(), cbm_project=project, indexed_head=head, indexed_at=now(),
                   index_secs=round(time.monotonic() - t, 1))
        write_json(planning_path(ws.dir), rec)
        print(f"indexed {wt} at {head[:12]} as {project} in {rec['index_secs']}s")
        return rec

    @contextlib.contextmanager
    def lock(self, ws):
        """One planning session (and index) at a time in this workspace: its sessions share a worktree and outputs.
        Other workspaces need no wait: every session uses the one cache root the machine's daemon serves."""
        os.makedirs(self.locks, exist_ok=True)
        path = os.path.join(self.locks, f"{ws.key}-plan.lock")
        with support.FileLock(path, waiting=f"waiting for {path}: another planning session of {ws.id} is running"):
            yield

    def prepare(self, ws, tip=None):
        wt, head = self.worktree(ws, tip)
        return self.index(ws, wt, head)

    def repo_denies(self, d):
        """Read denies for the live checkout, which is not what the roles plan against: every top-level entry but the
        one holding the workspace dir (`<repo>/.closedloop-ai/delivery/<task>`), which they must read."""
        repo = os.path.abspath(os.path.expanduser(self.params()["repo"]["root"]))
        if not os.path.isdir(repo):
            return []
        real, task = os.path.realpath(repo), os.path.realpath(d)
        if not task.startswith(real + os.sep):
            return [rule("Read", repo, tree=True)]
        keep = os.path.relpath(task, real).split(os.sep)[0]
        return [rule("Read", os.path.join(repo, e), tree=os.path.isdir(os.path.join(repo, e)))
                for e in sorted(os.listdir(repo)) if e != keep]

    def permissions(self, d, writes, check):
        """(allowed, disallowed): read-only but for `writes` [(path, is_tree)], plus the role's check script."""
        allow = list(PLANNING_ALLOW)
        for path, tree in writes:
            allow += [rule("Write", path, tree), rule("Edit", path, tree)]
        if check:
            allow.append(f"Bash({check})")
        return allow, PLANNING_DENY + [rule("Read", os.path.join(d, "runs"), tree=True)] + self.repo_denies(d)

    def launch(self, ws, rec, role, mode, *, writes, check, model=None, brief=None, resume=None, rnd=None, meta=None,
               deny=()):
        """Run one headless session of `role` in the planning worktree (call under lock(ws)); return its result."""
        budget.gate_launch(ws.dir, None, role)  # refuses the launch at a limit params limits.enforce lists
        p = self.params()
        tier = model or self.roles.tiers[role]
        runs = runs_dir(ws.dir)
        n = len(glob.glob(os.path.join(runs, "*.meta.json"))) + 1
        stem = f"{n:03d}-{role}-{mode}" + (f"-r{rnd}" if rnd else "")
        env = scrubbed_env()
        os.makedirs(self.mcp_dir, exist_ok=True)
        env.update(DELIVERY_MCP_SERVERS="cbm", DELIVERY_CBM_CACHE_DIR=self.cache_dir(), MCP_TIMEOUT="180000",
                   DELIVERY_MCP_FILE=self.mcp_file(ws))
        allow, denied = self.permissions(ws.dir, writes, check)
        cmd = command(self.launcher, role, p["models"][tier], allow, denied + list(deny),
                      [os.path.abspath(ws.dir), REFERENCES, SKELETONS], resume=resume, brief=brief)
        if brief is not None:
            write_json(os.path.join(runs, stem + ".brief.json"), brief)
        write_json(os.path.join(runs, stem + ".meta.json"), dict(
            {"role": role, "mode": mode, "tier": tier, "model": p["models"][tier], "round": rnd, "started_at": now(),
             "base": rec["base"], "cbm_project": rec["cbm_project"], "resumed_session": resume[0] if resume else None},
            **(meta or {})))
        print(f"{role} {mode} ({tier}) in {rec['worktree']} at {rec['base'][:12]}", flush=True)
        t0 = time.time()
        try:
            proc = run(cmd, rec["worktree"], env)
        except subprocess.TimeoutExpired:
            runlog.record_killed(os.path.join(runs, stem), self.transcripts, rec["worktree"], t0, time.time())
            sys.exit(f"{role}: killed after {ROLE_TIMEOUT // 60} minutes; rerun it")
        save(runs, stem, proc)
        r = result(proc, role, f"runs/{stem}.err")
        calls, available = cbm_usage(self.transcripts, rec["worktree"], r.get("session_id"))
        report(role, r, t0, f"cbm_calls={'unknown' if calls is None else calls}")
        if role in self.roles.must_call_cbm:
            need(calls != 0, f"{role}: INVALID: the session made no codebase-memory-mcp call, so its traces did not "
                             f"come from the code index; see runs/{stem}.json and rerun")
        else:
            need(available is not False, f"{role}: INVALID: the code index's tools were never available to the "
                                         f"session (they did not connect); see runs/{stem}.json and rerun")
        return r

    def teardown(self, ws, removed_index):
        """Remove the planning worktree, its index and MCP file; mark planning.json torn down. `removed_index`: the
        line printed for the index, formatted with project and cache."""
        rec = read_json(planning_path(ws.dir)) or {}
        wt = self.worktree_path(ws)
        if os.path.isdir(wt):
            sh("git", "-C", os.path.expanduser(self.params()["repo"]["root"]), "worktree", "remove", "--force", wt)
            print(f"removed {wt}")
        if rec.get("cbm_project"):
            self.cbm("delete_project", {"project": rec["cbm_project"]})
            print(removed_index.format(project=rec["cbm_project"], cache=self.cache_dir()))
        mcp = self.mcp_file(ws)
        if os.path.exists(mcp):
            os.remove(mcp)
        if rec:
            rec["torn_down_at"] = now()
            write_json(planning_path(ws.dir), rec)
