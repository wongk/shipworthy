#!/usr/bin/env python3
"""PreToolUse guard: what a delivery session may write to a pull request, and when.

Refuses a shell command (`Bash`, `mcp__lc__bash`; also inside `&&`/`;`/`|` chains, after `cd`, inside
`bash -c` and `eval`) that would:

1. Arm auto-merge or request reviewers: `gh pr merge --auto`, `gh pr edit --add-reviewer`, GraphQL
   `enablePullRequestAutoMerge` or `requestReviews`. Always: the operator merges, and asks for reviews.
1a. Add the label that lets a PR merge untested (UNTESTED_LABEL), on any PR: it is a human's signed statement.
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
3a. Post a PR comment on a delivery unit's PR (`gh api .../issues/N/comments`) unless it answers a review or PR
   comment finding the shepherd routed, ends with that finding's marker, and passes (3)'s rules and (4)'s once.
3. Reply on, or resolve, a review thread of a delivery unit's PR (`gh api .../pulls/N/comments/ID/replies`,
   `.../pulls/N/comments` with `in_reply_to`, GraphQL `addPullRequestReviewThreadReply` or
   `resolveReviewThread`) unless the thread is a finding the PR shepherd routed (units/<U>/pr-threads.json)
   that triage disposed of (triage.json or an archived triage-r<n>.json); the unit is at merge or later
   with HEAD pushed and every build/hygiene/review gate passed at HEAD; and, for a finding triaged `fix`,
   HEAD is past the commit the finding was raised at (after a rebase, its rewritten copy on the branch), and a reply
   cites a commit after it, up to HEAD. A `fix` to
   the PR's description (triage's evidence `pr_summary.<field>: ...`) has no commit: an implementer summary run made
   it, the PR's body on GitHub holds the field as verdict.json has it, and a reply quotes an entry of it. A new
   top-level review comment on a unit's PR is refused: the shepherd only answers routed threads. A GraphQL
   thread write names its threads by literal id. For a thread no delivery unit has routed, GitHub is asked whose PR
   it is on: refused when a unit owns that PR, by number or by branch, or when GitHub cannot say (fail closed);
   otherwise it is not a delivery PR, and not guarded, as over REST (a repair PR, #16).

4. Repeat an external action a stopped session already took (spec: State model, interrupted work). Opening a unit's
   PR is refused when the unit records one, or when GitHub already holds an open or merged PR for its branch: the
   earlier session opened it and stopped before recording it. A reply must carry its event marker,
   `<!-- delivery-event:<task>/<unit>/<finding> -->`, and is refused when shepherd.json records a reply to that
   finding or the thread on GitHub already holds a comment with that marker. The one exception: a finding answered as
   anything but a fix that triage has since ruled `fix` takes one more reply (ISS-35 U1: a decline that cited a
   replaced rule could not be corrected). GitHub is asked with a short timeout;
   when it cannot answer, the action is refused (fail closed).

Units are found as pre-push-guard.py finds them ($DELIVERY_TASKS_ROOT). Silent (exit 0) for everything else.
"""
import glob
import json
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.dirname(HERE)
sys.path.insert(0, SCRIPTS)  # python3 -I leaves the plugin's scripts off sys.path
import clearance  # noqa: E402
import push_guard as pp  # noqa: E402
import release  # noqa: E402
import unit_records  # noqa: E402

UNTESTED_LABEL = release.pr_proof.UNTESTED_LABEL
RELEVANT = re.compile(r"\bgh\b")
GH_HOOK_TIMEOUT = 6  # the hook's own budget is 10 seconds
THREAD_ID = re.compile(r"[\w=+/-]+")
SHA = re.compile(r"\b[0-9a-f]{7,40}\b")
REPLIES = re.compile(r"^/?repos/([^/]+)/([^/]+)/pulls/(\d+)/comments/(\d+)/replies/?$")
COMMENTS = re.compile(r"^/?repos/([^/]+)/([^/]+)/pulls/(\d+)/comments/?$")
ISSUE_COMMENTS = re.compile(r"^/?repos/([^/]+)/([^/]+)/issues/(\d+)/comments/?$")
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
    doc = unit_records.load(os.path.join(task_dir, "units", u["id"], "pr-threads.json"), "pr-threads.json") \
        if os.path.exists(os.path.join(task_dir, "units", u["id"], "pr-threads.json")) else {}
    return doc.get("findings") or []


def by_thread(index, thread_id):
    for task_dir, st, u in units(index):
        try:
            fs = [f for f in findings_of(task_dir, u) if f.get("thread") == thread_id]
        except unit_records.Refused as e:
            pp.block(f"pr-guard: {e}")
        if fs:
            return task_dir, st, u, fs
    return None


def by_place(index, cwd, head_branch):
    if head_branch and ":" in head_branch:
        head_branch = head_branch.split(":", 1)[1]  # `--head owner:branch` names the same branch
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
    out = pp.missing(st.get("task_id"), u, clearance.step_gates())
    wt = u.get("worktree")
    head = git(wt, "rev-parse", "HEAD") if wt else None
    pushed = git(wt, "rev-parse", "--verify", "-q", f"refs/remotes/origin/{u.get('branch')}") if wt else None
    if head is None:
        out.append(f"{name}: no worktree HEAD to check")
    elif pushed != head:
        out.append(f"{name}: HEAD {head[:12]} is not pushed (origin/{u.get('branch')} is "
                   f"{(pushed or 'missing')[:12]}): push the fix first, through the pre-push guard")
    return out


def on_branch(wt, base, at, head):
    """The commit on the unit's branch that stands for `at`, the commit a finding was raised at: `at` itself, or after
    a rebase its rewritten copy, the unit's own commit of the same subject (the nth such, when several share it).
    None when there is neither. A rebase keeps every commit of the unit (unit-run.py finish_rebase), so a commit past
    the copy is past `at` (ISS-36 U1: no fix pushed after a rebase could answer a thread raised before it)."""
    if not (wt and base and at and head) or ancestor(wt, at, head):
        return at or None
    fork, subject = git(wt, "merge-base", at, head), git(wt, "log", "-1", "--format=%s", at)
    if not fork or not subject or not ancestor(wt, base, head):
        return None

    def same(since, to):
        rows = (git(wt, "log", "--reverse", "--format=%H %s", f"{since}..{to}") or "").splitlines()
        return [r.split(" ", 1)[0] for r in rows if r.split(" ", 1)[1:] == [subject]]
    n, copies = len(same(fork, at)), same(base, head)
    return copies[n - 1] if 0 < n <= len(copies) else None


def reply_problems(task_dir, st, u, fs, body=None, what="reply"):
    name = f"{st.get('task_id')}/{u['id']}"
    if not fs:
        return [f"{name}: this thread is not a finding the PR shepherd routed (units/{u['id']}/pr-threads.json): "
                f"it goes through triage before any {what}"]
    try:
        items = unit_records.triage_items(os.path.join(task_dir, "units", u["id"]))
    except unit_records.Refused as e:
        return [f"{name}: {e}"]
    out = [f"{name}: finding {f['id']} has no triage disposition: nothing is answered before triage"
           for f in fs if f["id"] not in items]
    if out:
        return out
    out = cleared(st, u)
    wt = u.get("worktree")
    head = git(wt, "rev-parse", "HEAD") if wt else None
    described = [f for f in fs if release.description_field(items[f["id"]])]
    fixes = [f for f in fs if items[f["id"]]["disposition"] == "fix" and f not in described]
    floor = {f["id"]: on_branch(wt, u.get("base"), f.get("at") or "", head) or f.get("at") or "" for f in fixes}
    for f in fixes:
        at = floor[f["id"]]
        if not head or not at or head.startswith(at) or not ancestor(wt, at, head):
            out.append(f"{name}: finding {f['id']} is triaged fix, but HEAD is not past the commit it was raised at "
                       f"({at[:12]}): the fix is not pushed, so no {what} yet")
    if body is not None and fixes and not out:
        for f in fixes:
            ok, at = False, floor[f["id"]]
            for sha in SHA.findall(body):
                full = git(wt, "rev-parse", "--verify", "-q", f"{sha}^{{commit}}")
                if full and not full.startswith(at) and ancestor(wt, at, full) and ancestor(wt, full, head):
                    ok = True
                    break
            if not ok:
                out.append(f"{name}: the reply on {f['id']} cites no commit after {at[:12]} up to HEAD: "
                           "cite the pushed fix commit's SHA")
    if described and not out:
        try:
            live = gh_hook_json(["pr", "view", str(u.get("pr")), "--json", "body"]).get("body")
            for f in described:
                out += [f"{name}: {p}" for p in release.description_problems(
                    os.path.join(task_dir, "units", u["id"]), items[f["id"]], live, body_text(body, None))]
        except (RuntimeError, AttributeError) as e:
            out.append(f"{name}: cannot read the PR's description ({e}): try again")
        except release.Refused as e:
            out.append(f"{name}: {e}")
    if body is not None and not body.strip():
        out.append(f"{name}: an empty reply")
    for f in fs if body else ():
        reason = (items[f["id"]].get("reason") or "").strip()
        if reason and re.search(r"\blate:\s*" + re.escape(reason), body_text(body, None), re.I):
            out.append(f"{name}: the reply on {f['id']} opens triage's reason with `late:`, the loop's own mark: "
                       "quote the reason without it")
    return out


# ---- gh commands -------------------------------------------------------------------------------------

def gh_commands(cmd, cwd):
    """(gh argv after `gh`, cwd) for each gh command in cmd, read by the pre-push guard's walker (keywords, wrappers,
    `bash -lc`, `eval`); (None, cwd) when cmd cannot be parsed."""
    for seg, here in pp.simple_commands(cmd, cwd):
        if seg is None:
            yield None, here
        elif os.path.basename(seg[0]) == "gh":
            yield seg[1:], here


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


# ---- once only ---------------------------------------------------------------------------------------

def gh_hook_json(argv, cwd=None):
    """One short gh read for the hook; RuntimeError when gh cannot answer in time."""
    try:
        p = subprocess.run([os.environ.get("DELIVERY_GH", "gh"), *argv], cwd=cwd, capture_output=True, text=True,
                           timeout=GH_HOOK_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise RuntimeError(str(e))
    if p.returncode != 0:
        raise RuntimeError((p.stderr or p.stdout).strip()[-300:])
    try:
        return json.loads(p.stdout)
    except ValueError as e:
        raise RuntimeError(f"not JSON: {e}")


def already_opened(name, u):
    """Why opening the unit's PR would open a second one."""
    if u.get("pr"):
        return [f"{name} already has its PR ({u['pr']}): an earlier session opened it; never open a second"]
    try:
        prs = gh_hook_json(["pr", "list", "--head", u["branch"], "--state", "all", "--json", "number,url,state"],
                           cwd=u.get("worktree") or None)
    except RuntimeError as e:
        return [f"{name}: cannot tell whether {u['branch']} already has a PR ({e}): try again"]
    return [f"{name}: {p.get('url') or '#' + str(p.get('number'))} is already {p.get('state', '').lower()} for "
            f"{u['branch']}: a stopped session opened it and did not record it; record it with "
            f"`transition.py set-unit <task_dir> --unit {u['id']} --field pr --value <url>` instead"
            for p in prs if str(p.get("state", "")).upper() in ("OPEN", "MERGED")]


def marker(st, u, f):
    return f"<!-- delivery-event:{st.get('task_id')}/{u['id']}/{f['id']} -->"


def body_text(body, cwd):
    """A reply body as gh sends it: `@file` reads the file."""
    if body and body.startswith("@") and len(body) > 1:
        path = body[1:] if os.path.isabs(body[1:]) else os.path.join(cwd or ".", body[1:])
        try:
            with open(path) as fh:
                return fh.read()
        except OSError:
            return body
    return body


def outdated_replies(task_dir, u, f, replies):
    """The ids of the finding's recorded replies when they no longer answer it: none is a fix, and triage's newest
    ruling is one. Empty otherwise."""
    mine = [r for r in replies if r.get("finding") == f["id"] and r.get("reply_id")]
    item = unit_records.triage_items(os.path.join(task_dir, "units", u["id"])).get(f["id"]) or {}
    # An unknown disposition may be the fix's own reply.
    old = all(r.get("disposition") in ("decline", "duplicate", "push_back") for r in mine)
    return {str(r["reply_id"]) for r in mine} if old and item.get("disposition") == "fix" else set()


def posted(nodes, mark, key, outdated):
    """The first of GitHub's comments that carries the marker, the outdated replies aside; None when there is none."""
    return next((c for c in nodes or [] if mark in (c.get("body") or "") and str(c.get(key)) not in outdated), None)


def recorded_replies(task_dir, u):
    path = os.path.join(task_dir, "units", u["id"], "shepherd.json")
    return (unit_records.load(path, "shepherd.json").get("replies") or []) if os.path.exists(path) else []


def answered_once(task_dir, st, u, fs, body):
    """Why this reply would answer a finding a second time."""
    name = f"{st.get('task_id')}/{u['id']}"
    out = [f"{name}: the reply on {f['id']} carries no event marker: end it with {marker(st, u, f)}"
           for f in fs if marker(st, u, f) not in (body or "")]
    if out:
        return out
    try:
        replies = recorded_replies(task_dir, u)
        outdated = {f["id"]: outdated_replies(task_dir, u, f, replies) for f in fs}
    except unit_records.Refused as e:
        return [f"{name}: {e}"]
    for f in fs:
        done = [r for r in replies if r.get("finding") == f["id"] and r.get("reply_id")]
        if done and not outdated[f["id"]]:
            out.append(f"{name}: {f['id']} is already answered (reply {done[0]['reply_id']} in shepherd.json)")
    for thread in sorted({f["thread"] for f in fs if f.get("thread")}):
        if out:
            break
        q = ("query($id: ID!) { node(id: $id) { ... on PullRequestReviewThread { comments(last: 100) { "
             "nodes { databaseId body } } } } }")
        try:
            data = gh_hook_json(["api", "graphql", "-f", f"query={q}", "-f", f"id={thread}"])
            nodes = data["data"]["node"]["comments"]["nodes"]
        except (RuntimeError, KeyError, TypeError) as e:
            out.append(f"{name}: cannot tell whether thread {thread} already holds this reply ({e}): try again")
            continue
        for f in fs:
            hit = posted(nodes, marker(st, u, f), "databaseId", outdated[f["id"]])
            if hit:
                out.append(f"{name}: {f['id']} is already answered on GitHub (comment {hit.get('databaseId')}): a "
                           "stopped session posted it; record that reply_id in shepherd.json instead of posting again")
    return out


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
    if not out:
        out += already_opened(name, u)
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


def read_input(path, cwd):
    """The text of a file gh sends (`--input FILE`, `-F k=@FILE`), resolved against the command's cwd; None when it
    cannot be read here (stdin, a missing file)."""
    if not path or path == "-":
        return None
    try:
        with open(path if os.path.isabs(path) else os.path.join(cwd or ".", path)) as fh:
            return fh.read()
    except OSError:
        return None


def check_api(args, index, cwd=None):
    opts, pos = options(args, API_VALUE_FLAGS)
    endpoint = pos[0] if pos else ""
    rest = next((m for m in (r.match(endpoint) for r in (REPLIES, ISSUE_COMMENTS, COMMENTS)) if m), None)
    guarded = endpoint.lstrip("/") == "graphql" or bool(
        rest and by_pr(index, rest.group(1), rest.group(2), int(rest.group(3))))
    fields, unread = {}, []
    for flag in FIELD_FLAGS:
        for v in opts.get(flag) or []:
            if v and "=" in v:
                k, val = v.split("=", 1)
                if flag in ("-F", "--field") and val.startswith("@") and len(val) > 1:
                    text = read_input(val[1:], cwd)
                    if text is None:
                        unread.append(val)
                    val = text if text is not None else val
                fields[k] = val
    for path in opts.get("--input") or []:
        # The request body from a file is the same write as its fields: a mutation, a reply, a PR comment.
        text = read_input(path, cwd)
        try:
            doc = json.loads(text) if text is not None else None
        except ValueError:
            doc = None
        if not isinstance(doc, dict):
            unread.append(f"--input {path}")
            continue
        for k, val in doc.items():
            fields.setdefault(k, val if isinstance(val, str) else json.dumps(val))
    if guarded and unread:
        return [f"pr-guard: cannot read {', '.join(unread)} here, so this write to {endpoint} cannot be checked: "
                "pass the body inline with -f"]
    if endpoint.lstrip("/") == "graphql":
        return check_graphql(fields.get("query", ""), fields, index)
    if (first(opts, "-X", "--method") or "").upper() == "GET":
        return []  # fields become query parameters (per_page, page): a listing, never a post
    m = REPLIES.match(endpoint)
    if m:
        owner, repo, number, comment = m.group(1), m.group(2), int(m.group(3)), int(m.group(4))
        return check_reply(index, owner, repo, number, comment, fields.get("body"))
    m = ISSUE_COMMENTS.match(endpoint)
    if m and fields:
        return check_pr_comment(index, m.group(1), m.group(2), int(m.group(3)), fields.get("body"))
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
        problems = reply_problems(task_dir, st, u, fs, body=body if body is not None else "", what="reply")
        if not problems and fs:
            problems = answered_once(task_dir, st, u, fs, body_text(body, None))
        out += problems
    return out


def check_pr_comment(index, owner, repo, number, body):
    """A PR (issue) comment on a delivery unit's PR answers a routed review or PR comment finding, with its marker,
    under a thread reply's rules; and GitHub must not already hold a comment with that marker."""
    found = by_pr(index, owner, repo, number)
    if not found:
        return []
    text = body_text(body, None) or ""
    out = []
    for task_dir, st, u in found:
        try:
            fs = [f for f in findings_of(task_dir, u) if f.get("kind") in ("review", "comment")
                  and marker(st, u, f) in text]
        except release.Refused as e:
            return [f"pr-guard: {e}"]
        if not fs:
            out.append(f"PR #{number} is a delivery unit's: a PR comment on it answers a routed review or PR comment "
                       "finding (pr-review-<id>, pr-comment-<id>) and ends with that finding's event marker")
            continue
        problems = reply_problems(task_dir, st, u, fs, body=text, what="reply")
        if not problems:
            problems = answered_once(task_dir, st, u, fs, text)
        if not problems:
            try:
                comments = gh_hook_json(["api", f"repos/{owner}/{repo}/issues/{number}/comments?per_page=100"])
                replies = recorded_replies(task_dir, u)
            except (RuntimeError, unit_records.Refused) as e:
                problems = [f"cannot tell whether PR #{number} already holds this answer ({e}): try again"]
            else:
                for f in fs:
                    hit = posted(comments, marker(st, u, f), "id", outdated_replies(task_dir, u, f, replies))
                    if hit:
                        problems.append(f"{st.get('task_id')}/{u['id']}: {f['id']} is already answered on GitHub "
                                        f"(comment {hit.get('id')}): record that reply_id in shepherd.json instead")
        out += problems
    return out


def gql_args(query, fields, name):
    """Every value the query gives the argument `name`; None for a variable the command does not set."""
    return [m.group(1) or fields.get(m.group(2))
            for m in re.finditer(rf'\b{name}\s*:\s*(?:"([^"]+)"|\$(\w+))', query)]


def unrouted_problems(index, mutation, threads):
    """Why a write to threads no unit has routed is refused: one is on a delivery unit's PR, or GitHub cannot say."""
    q = ("query($ids: [ID!]!) { nodes(ids: $ids) { id ... on PullRequestReviewThread { pullRequest { number headRefName "
         "repository { nameWithOwner } } } } }")
    argv = ["api", "graphql", "-f", f"query={q}"]
    for t in threads:
        argv += ["-f", f"ids[]={t}"]
    try:
        prs = {n["id"]: n["pullRequest"] for n in gh_hook_json(argv)["data"]["nodes"]}
        out = []
        for t in threads:
            number, branch = prs[t]["number"], prs[t]["headRefName"]
            owner, repo = prs[t]["repository"]["nameWithOwner"].split("/")
            if by_pr(index, owner, repo, number) or any(u.get("branch") == branch for _, _, u in units(index)):
                out.append(f"{mutation} on thread {t}: PR #{number} is a delivery unit's, and no delivery unit routed it "
                           "as a finding: refused")
        return out
    except (RuntimeError, KeyError, TypeError, ValueError, AttributeError) as e:
        return [f"{mutation} on thread {', '.join(threads)}: no delivery unit routed it as a finding, and GitHub cannot "
                f"say whose PR it is on ({type(e).__name__}: {e}): refused"]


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
        threads = gql_args(query, fields, arg)
        # A call, not an operation of the same name, whose parentheses open on a $variable.
        calls = len(re.findall(rf"\b{mutation}\s*\(\s*[^\s$]", query))
        if not threads or None in threads or len(threads) != calls:
            out.append(f"{mutation}: cannot tell which thread: refused")
            continue
        odd = [t for t in threads if not THREAD_ID.fullmatch(t)]
        if odd:
            out.append(f"{mutation} on thread {', '.join(odd)}: not a literal thread id, so it cannot be checked: write "
                       "the id itself in the command, not a shell variable")
            continue
        if body_arg and calls > 1:
            out.append(f"{mutation}: one reply per command, so that each can be checked")
            continue
        unrouted = []
        for thread in threads:
            hit = by_thread(index, thread)
            if not hit:
                unrouted.append(thread)
                continue
            task_dir, st, u, fs = hit
            body = ((gql_args(query, fields, body_arg) or [None])[0] or "") if body_arg else None
            problems = reply_problems(task_dir, st, u, fs, body=body, what="resolution" if body is None else "reply")
            if not problems and body is not None:
                problems = answered_once(task_dir, st, u, fs, body)
            out += problems
        if unrouted:
            out += unrouted_problems(index, mutation, unrouted)
    return out


def check(args, cwd, index_fn):
    while args[:1] and args[0] in ("-R", "--repo"):
        args = args[2:]
    words = [a for a in args if not a.startswith("-")]
    sub = words[:2]
    if sub == ["pr", "merge"] and any(a == "--auto" or a.startswith("--auto=") for a in args):
        return ["arming auto-merge is the operator's call, never a delivery session's"]
    if any(UNTESTED_LABEL in a for a in args) and (sub in (["pr", "edit"], ["pr", "create"], ["issue", "edit"])
                                                   or words[:1] == ["api"]):
        return [f"the {UNTESTED_LABEL} label is a human's statement that they accept untested code: only the operator "
                "adds it, themselves"]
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
        return check_api(args[i + 1:], index_fn(), cwd)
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
                if re.search(r"\bpr\s+(create|merge|edit)\b|replies|in_reply_to|issues/[0-9]+/comments|resolveReviewThread|"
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
