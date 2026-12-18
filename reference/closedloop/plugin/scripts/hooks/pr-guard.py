#!/usr/bin/env python3
"""PreToolUse guard: what a delivery session may write to a pull request, and when.

Refuses a shell command (`Bash`, `mcp__lc__bash`; also inside `&&`/`;`/`|` chains, after `cd`, inside
`bash -c` and `eval`) that would:

1. Arm auto-merge or request reviewers: `gh pr merge --auto`, `gh pr edit --add-reviewer`, GraphQL
   `enablePullRequestAutoMerge` or `requestReviews`. Always: the operator merges, and asks for reviews.
2. Open a delivery unit's PR (`gh pr create` from its worktree, or with `--head` naming its branch) unless the
   unit is at merge, every enabled build/hygiene/review gate last passed at HEAD, HEAD is what
   origin/<branch> holds (pushed through the pre-push guard), no reviewer is requested, and the body comes
   from `--body-file` holding every section `scripts/release.py body` writes (the acceptance ledger,
   deviations, review verdict, triage, gates, what later units owe), with a stacked unit's first line naming
   its base.
2a. Edit a delivery unit's PR (`gh pr edit` naming its number, URL or branch, or run from its worktree) unless
   the edit is exactly the release engineer's metadata path, `--title` and `--body-file` and nothing else,
   held to what (2) holds `gh pr create` to: the title's task/unit prefix and length, every section of the
   body (stacked: its first line naming the base), the unit at merge with its gates passed at a pushed HEAD.
   The ready label (`waiting-to-queue`) is not written here: the orchestrator's `scripts/watch.py label` writes
   it through gh inside the script, after `wait` reported ready, which no hook sees; a role session may not run
   watch.py (unit-run.py denies it and sets DELIVERY_ROLE, which watch.py refuses). So `gh pr edit
   --add-label` on a unit's PR stays refused here, like every other edit.
3. Reply on, or resolve, a review thread of a delivery unit's PR (`gh api .../pulls/N/comments/ID/replies`,
   `.../pulls/N/comments` with `in_reply_to`, GraphQL `addPullRequestReviewThreadReply` or
   `resolveReviewThread`) unless the thread is a finding the PR shepherd routed (units/<U>/pr-threads.json)
   that triage disposed of (triage.json or an archived triage-r<n>.json); the unit is at merge or later
   with HEAD pushed and every build/hygiene/review gate passed at HEAD; and, for a finding triaged `fix`,
   HEAD is past the commit the finding was raised at, and a reply cites a commit after it, up to HEAD. A new
   top-level review comment on a unit's PR is refused: the shepherd only answers routed threads. A GraphQL
   thread write whose thread no delivery unit has routed is refused too (fail closed: no PR number to tell
   whose it is).

Units are found as pre-push-guard.py finds them ($DELIVERY_TASKS_ROOT). Silent (exit 0) for everything else.
"""
import glob
import importlib.util
import json
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.dirname(HERE)


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


pp = _load("pre_push_guard", os.path.join(HERE, "pre-push-guard.py"))
release = _load("release", os.path.join(SCRIPTS, "release.py"))

RELEVANT = re.compile(r"\bgh\b")
SHA = re.compile(r"\b[0-9a-f]{7,40}\b")
REPLIES = re.compile(r"^/?repos/([^/]+)/([^/]+)/pulls/(\d+)/comments/(\d+)/replies/?$")
COMMENTS = re.compile(r"^/?repos/([^/]+)/([^/]+)/pulls/(\d+)/comments/?$")
FIELD_FLAGS = ("-f", "-F", "--field", "--raw-field")
API_VALUE_FLAGS = FIELD_FLAGS + ("-H", "--header", "-X", "--method", "-q", "--jq", "-t", "--template", "--input",
                                 "--hostname", "--cache", "-p", "--preview")
CREATE_VALUE_FLAGS = ("-t", "--title", "-b", "--body", "-F", "--body-file", "-B", "--base", "-H", "--head", "-a",
                      "--assignee", "-l", "--label", "-m", "--milestone", "-p", "--project", "-r", "--reviewer",
                      "-T", "--template", "-R", "--repo")
EDIT_VALUE_FLAGS = ("-t", "--title", "-b", "--body", "-F", "--body-file", "-B", "--base", "-m", "--milestone",
                    "-R", "--repo", "--add-assignee", "--remove-assignee", "--add-label", "--remove-label",
                    "--add-project", "--remove-project", "--add-reviewer", "--remove-reviewer")
# The metadata path sets exactly these; -R/--repo only says where the PR is.
EDIT_ALLOWED = ("-t", "--title", "-F", "--body-file", "-R", "--repo")
BODY_ELSEWHERE = ("-b", "--body", "-f", "--fill", "--fill-first", "--fill-verbose", "-T", "--template", "-w",
                  "--web", "-e", "--editor")


def git(cwd, *argv):
    p = subprocess.run(["git", "-C", cwd, *argv], capture_output=True, text=True)
    return p.stdout.strip() if p.returncode == 0 else None


def ancestor(cwd, a, b):
    return subprocess.run(["git", "-C", cwd, "merge-base", "--is-ancestor", a, b], capture_output=True).returncode == 0


# ---- the delivery units -----------------------------------------------------------------------------

def tasks():
    """[(task_dir, state)] under the tasks root; blocks when a state.json cannot be read."""
    out = []
    for path in sorted(glob.glob(os.path.join(pp.tasks_root(), "*", "state.json"))):
        try:
            with open(path) as fh:
                st = json.load(fh)
            st["units"]
        except (OSError, ValueError, KeyError, TypeError) as e:
            pp.block(f"pr-guard: cannot read {path} ({e}), so cannot tell whether this is a delivery PR. "
                     "Fix the task state with transition.py.")
        out.append((os.path.dirname(path), st))
    return out


def units(index):
    for task_dir, st in index:
        for u in st["units"]:
            yield task_dir, st, u


def pr_parts(pr):
    m = re.match(r"^https://github\.com/([^/]+)/([^/]+)/pull/(\d+)/?$", (pr or "").strip())
    if m:
        return m.group(1).lower(), m.group(2).lower(), int(m.group(3))
    m = re.fullmatch(r"#?(\d+)", (pr or "").strip())
    return (None, None, int(m.group(1))) if m else None


def by_pr(index, owner, repo, number):
    found = []
    for task_dir, st, u in units(index):
        parts = pr_parts(u.get("pr"))
        if not parts or parts[2] != number:
            continue
        placeholder = owner.startswith("{") or repo.startswith("{")
        if parts[0] is None or placeholder or (parts[0], parts[1]) == (owner.lower(), repo.lower()):
            found.append((task_dir, st, u))
    return found


def findings_of(task_dir, u):
    doc = release.load(os.path.join(task_dir, "units", u["id"], "pr-threads.json"), "pr-threads.json") \
        if os.path.exists(os.path.join(task_dir, "units", u["id"], "pr-threads.json")) else {}
    return doc.get("findings") or []


def by_thread(index, thread_id):
    for task_dir, st, u in units(index):
        try:
            fs = [f for f in findings_of(task_dir, u) if f.get("thread") == thread_id]
        except release.Refused as e:
            pp.block(f"pr-guard: {e}")
        if fs:
            return task_dir, st, u, fs
    return None


def by_place(index, cwd, head_branch):
    real = os.path.realpath(cwd)
    for task_dir, st, u in units(index):
        wt = os.path.realpath(u["worktree"]) if u.get("worktree") else None
        if head_branch and u.get("branch") == head_branch:
            return task_dir, st, u
        if not head_branch and wt and (real == wt or real.startswith(wt + os.sep)):
            return task_dir, st, u
    return None


# ---- the conditions ---------------------------------------------------------------------------------

def cleared(st, u, need_status=pp.CLEARED):
    """Why the unit's HEAD is not what may be shown on its PR: status, gates at HEAD, and pushed."""
    name = f"{st.get('task_id')}/{u['id']}"
    if u.get("status") not in need_status:
        return [f"{name} is at {u.get('status')}, not {'/'.join(need_status)}"]
    out = pp.missing(st.get("task_id"), u, pp.required_gates())
    wt = u.get("worktree")
    head = git(wt, "rev-parse", "HEAD") if wt else None
    pushed = git(wt, "rev-parse", "--verify", "-q", f"refs/remotes/origin/{u.get('branch')}") if wt else None
    if head is None:
        out.append(f"{name}: no worktree HEAD to check")
    elif pushed != head:
        out.append(f"{name}: HEAD {head[:12]} is not pushed (origin/{u.get('branch')} is "
                   f"{(pushed or 'missing')[:12]}): push the fix first, through the pre-push guard")
    return out


def reply_problems(task_dir, st, u, fs, body=None, what="reply"):
    name = f"{st.get('task_id')}/{u['id']}"
    if not fs:
        return [f"{name}: this thread is not a finding the PR shepherd routed (units/{u['id']}/pr-threads.json): "
                f"it goes through triage before any {what}"]
    try:
        items = release.triage_items(os.path.join(task_dir, "units", u["id"]))
    except release.Refused as e:
        return [f"{name}: {e}"]
    out = [f"{name}: finding {f['id']} has no triage disposition: nothing is answered before triage"
           for f in fs if f["id"] not in items]
    if out:
        return out
    out = cleared(st, u)
    wt = u.get("worktree")
    head = git(wt, "rev-parse", "HEAD") if wt else None
    fixes = [f for f in fs if items[f["id"]]["disposition"] == "fix"]
    for f in fixes:
        at = f.get("at") or ""
        if not head or not at or head.startswith(at) or not ancestor(wt, at, head):
            out.append(f"{name}: finding {f['id']} is triaged fix, but HEAD is not past the commit it was raised at "
                       f"({at[:12]}): the fix is not pushed, so no {what} yet")
    if body is not None and fixes and not out:
        for f in fixes:
            ok = False
            for sha in SHA.findall(body):
                full = git(wt, "rev-parse", "--verify", "-q", f"{sha}^{{commit}}")
                if full and not full.startswith(f["at"]) and ancestor(wt, f["at"], full) and ancestor(wt, full, head):
                    ok = True
                    break
            if not ok:
                out.append(f"{name}: the reply on {f['id']} cites no commit after {f['at'][:12]} up to HEAD: "
                           "cite the pushed fix commit's SHA")
    if body is not None and not body.strip():
        out.append(f"{name}: an empty reply")
    return out


# ---- gh commands -------------------------------------------------------------------------------------

def gh_commands(cmd, cwd, depth=0):
    """(gh argv after `gh`, cwd) for each gh command in cmd; (None, cwd) when cmd cannot be parsed."""
    segs = pp.segments(cmd)
    if segs is None:
        yield None, cwd
        return
    for seg in segs:
        while seg and (pp.ASSIGNMENT.match(seg[0]) or os.path.basename(seg[0]) in pp.WRAPPERS):
            seg = seg[1:]
        if not seg:
            continue
        prog = os.path.basename(seg[0])
        if prog in ("cd", "pushd"):
            if len(seg) == 1:
                cwd = os.path.expanduser("~")
            elif seg[1] != "-":
                cwd = pp.resolve(cwd, seg[1])
        elif prog in pp.SHELLS and "-c" in seg and depth < 3:
            i = seg.index("-c")
            if i + 1 < len(seg):
                yield from gh_commands(seg[i + 1], cwd, depth + 1)
        elif prog == "eval" and depth < 3:
            yield from gh_commands(" ".join(seg[1:]), cwd, depth + 1)
        elif prog == "gh":
            yield seg[1:], cwd


def options(args, value_flags):
    """({flag: [values]}, positionals) of an argv; `--flag=value` and `-f value` forms."""
    opts, pos, i = {}, [], 0
    while i < len(args):
        t = args[i]
        if t.startswith("--") and "=" in t:
            k, v = t.split("=", 1)
            opts.setdefault(k, []).append(v)
        elif t in value_flags and i + 1 < len(args):
            opts.setdefault(t, []).append(args[i + 1])
            i += 1
        elif t.startswith("-"):
            opts.setdefault(t, []).append(None)
        else:
            pos.append(t)
        i += 1
    return opts, pos


def first(opts, *names):
    for n in names:
        if opts.get(n):
            return opts[n][-1]
    return None


def check_create(args, cwd, index):
    opts, _ = options(args, CREATE_VALUE_FLAGS)
    found = by_place(index, cwd, first(opts, "-H", "--head"))
    if not found:
        return []
    task_dir, st, u = found
    name = f"{st.get('task_id')}/{u['id']}"
    out = []
    if any(k in opts for k in ("-r", "--reviewer")):
        out.append(f"{name}: a delivery PR never requests reviewers")
    out += [f"{name}: {p}" for p in release.title_problems(first(opts, "-t", "--title"), st, u["id"])]
    body_file = first(opts, "-F", "--body-file")
    if any(k in opts for k in BODY_ELSEWHERE) or not body_file:
        out.append(f"{name}: the PR body comes from --body-file, written by scripts/release.py body")
    else:
        out += body_file_problems(name, st, u, body_file, cwd)
    out += cleared(st, u, need_status=("merge",))
    return out


def body_file_problems(name, st, u, body_file, cwd):
    path = body_file if os.path.isabs(body_file) else os.path.join(cwd, body_file)
    try:
        with open(path) as fh:
            text = fh.read()
    except OSError as e:
        return [f"{name}: cannot read the body file {path}: {e}"]
    parent = release.parent_of(st, u)
    return [f"{name}: {p}" for p in release.body_problems(text, parent.get("branch") if parent else None)]


def edited_units(index, ref, repo_opt, cwd):
    """The delivery units whose PR `gh pr edit [ref]` edits: ref is a number, a URL or a branch; none means the
    PR of the branch checked out in cwd."""
    if not ref:
        found = by_place(index, cwd, None)
        return [found] if found else []
    parts = pr_parts(ref)
    if not parts:
        found = by_place(index, cwd, ref)
        return [found] if found else []
    owner, repo, number = parts
    if owner is None and repo_opt and "/" in repo_opt:
        owner, repo = (x.lower() for x in repo_opt.rstrip("/").split("/")[-2:])
    out = []
    for task_dir, st, u in units(index):
        theirs = pr_parts(u.get("pr"))
        if theirs and theirs[2] == number and (None in (owner, theirs[0]) or (theirs[0], theirs[1]) == (owner, repo)):
            out.append((task_dir, st, u))
    return out


def check_edit(args, cwd, index):
    opts, pos = options(args, EDIT_VALUE_FLAGS)
    out = []
    for task_dir, st, u in edited_units(index, pos[0] if pos else None, first(opts, "-R", "--repo"), cwd):
        name = f"{st.get('task_id')}/{u['id']}"
        extra = sorted(k for k in opts if k not in EDIT_ALLOWED)
        if extra:
            out.append(f"{name}: a delivery PR is edited only to apply its regenerated title and body (--title, "
                       f"--body-file); not {', '.join(extra)}. The ready label goes on through scripts/watch.py label")
        title, body_file = first(opts, "-t", "--title"), first(opts, "-F", "--body-file")
        if title is None or not body_file:
            out.append(f"{name}: the metadata edit sets both --title (scripts/release.py title) and --body-file "
                       "(scripts/release.py body)")
        if title is not None:
            out += [f"{name}: {p}" for p in release.title_problems(title, st, u["id"])]
        if body_file:
            out += body_file_problems(name, st, u, body_file, cwd)
        out += cleared(st, u, need_status=("merge",))
    return out


def check_api(args, index):
    opts, pos = options(args, API_VALUE_FLAGS)
    fields = {}
    for flag in FIELD_FLAGS:
        for v in opts.get(flag) or []:
            if v and "=" in v:
                k, val = v.split("=", 1)
                fields[k] = val
    endpoint = pos[0] if pos else ""
    if endpoint.lstrip("/") == "graphql":
        return check_graphql(fields.get("query", ""), fields, index)
    m = REPLIES.match(endpoint)
    if m:
        owner, repo, number, comment = m.group(1), m.group(2), int(m.group(3)), int(m.group(4))
        return check_reply(index, owner, repo, number, comment, fields.get("body"))
    m = COMMENTS.match(endpoint)
    if m and fields:
        owner, repo, number = m.group(1), m.group(2), int(m.group(3))
        if "in_reply_to" in fields:
            try:
                comment = int(fields["in_reply_to"])
            except ValueError:
                return [f"in_reply_to {fields['in_reply_to']!r} is not a comment id"]
            return check_reply(index, owner, repo, number, comment, fields.get("body"))
        if by_pr(index, owner, repo, number):
            return [f"PR #{number} is a delivery unit's: no new review comments; the shepherd only answers "
                    "routed threads"]
    return []


def check_reply(index, owner, repo, number, comment, body):
    found = by_pr(index, owner, repo, number)
    if not found:
        return []
    out = []
    for task_dir, st, u in found:
        try:
            fs = [f for f in findings_of(task_dir, u) if f.get("comment") == comment]
        except release.Refused as e:
            return [f"pr-guard: {e}"]
        out += reply_problems(task_dir, st, u, fs, body=body if body is not None else "", what="reply")
    return out


def gql_arg(query, fields, name):
    m = re.search(rf'\b{name}\s*:\s*"([^"]+)"', query)
    if m:
        return m.group(1)
    m = re.search(rf"\b{name}\s*:\s*\$(\w+)", query)
    return fields.get(m.group(1)) if m else None


def check_graphql(query, fields, index):
    out = []
    if re.search(r"\benablePullRequestAutoMerge\b", query):
        out.append("arming auto-merge is the operator's call, never a delivery session's")
    if re.search(r"\brequestReviews(ByLogin)?\b", query):
        out.append("a delivery session never requests reviewers")
    for mutation, arg, body_arg in (("resolveReviewThread", "threadId", None),
                                    ("addPullRequestReviewThreadReply", "pullRequestReviewThreadId", "body")):
        if not re.search(rf"\b{mutation}\b", query):
            continue
        thread = gql_arg(query, fields, arg)
        if not thread:
            out.append(f"{mutation}: cannot tell which thread: refused")
            continue
        hit = by_thread(index, thread)
        if not hit:
            out.append(f"{mutation} on thread {thread}: no delivery unit routed it as a finding: refused")
            continue
        task_dir, st, u, fs = hit
        body = gql_arg(query, fields, body_arg) if body_arg else None
        if body_arg and body is None:
            body = ""
        out += reply_problems(task_dir, st, u, fs, body=body, what="resolution" if body is None else "reply")
    return out


def check(args, cwd, index_fn):
    while args[:1] and args[0] in ("-R", "--repo"):
        args = args[2:]
    words = [a for a in args if not a.startswith("-")]
    sub = words[:2]
    if sub == ["pr", "merge"] and any(a == "--auto" or a.startswith("--auto=") for a in args):
        return ["arming auto-merge is the operator's call, never a delivery session's"]
    if sub == ["pr", "edit"] and any(a.startswith("--add-reviewer") for a in args):
        return ["a delivery session never requests reviewers"]
    if sub == ["pr", "edit"]:
        i = args.index("edit")
        return check_edit(args[i + 1:], cwd, index_fn())
    if sub == ["pr", "create"]:
        i = args.index("create")
        return check_create(args[i + 1:], cwd, index_fn())
    if words[:1] == ["api"]:
        i = args.index("api")
        return check_api(args[i + 1:], index_fn())
    return []


def main():
    try:
        event = json.load(sys.stdin)
    except ValueError:
        pp.block("pr-guard: unreadable hook input")
    if event.get("tool_name", "Bash") not in pp.SHELL_TOOLS:
        sys.exit(0)
    tool_input = event.get("tool_input") or {}
    if not isinstance(tool_input, dict):
        pp.block("pr-guard: unreadable tool_input")
    cmds = [c for c in pp.commands(tool_input) if RELEVANT.search(c)]
    if not cmds:
        sys.exit(0)
    cwd = event.get("cwd") or os.getcwd()
    if isinstance(tool_input.get("cwd"), str) and tool_input["cwd"]:
        cwd = pp.resolve(cwd, tool_input["cwd"])
    cache = []

    def index():
        if not cache:
            cache.append(tasks())
        return cache[0]

    problems = []
    for c in cmds:
        for args, where in gh_commands(c, cwd):
            if args is None:
                if re.search(r"\bpr\s+(create|merge|edit)\b|replies|in_reply_to|resolveReviewThread|"
                             r"addPullRequestReviewThreadReply|enablePullRequestAutoMerge|requestReviews", c):
                    problems.append("pr-guard: cannot parse this command, and it writes to a pull request")
                continue
            try:
                problems += check(args, where, index)
            except (OSError, ValueError, KeyError) as e:
                problems.append(f"pr-guard: cannot check this command ({type(e).__name__}: {e})")
    if problems:
        pp.block("pr-guard: refused:\n  " + "\n  ".join(problems))
    sys.exit(0)


if __name__ == "__main__":
    main()
