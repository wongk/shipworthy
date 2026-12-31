"""Tests for the pr-guard PreToolUse hook: PR replies, thread resolution, opening the PR, auto-merge.
Run: python3 -m unittest discover -s tests"""
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOOK = os.path.join(ROOT, "scripts", "hooks", "pr-guard.py")
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import release  # noqa: E402

GIT_ENV = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t",
               GIT_COMMITTER_EMAIL="t@t", GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
GATES = {"build": ["a"], "hygiene": ["b"], "review": ["c"], "merge": ["m"]}
PR = "https://github.com/acme/app/pull/7"
REPLY = "gh api repos/acme/app/pulls/7/comments/11/replies -f body={body}"
MARK11 = "<!-- delivery-event:T1/U1/pr-thread-11 -->"
MARK12 = "<!-- delivery-event:T1/U1/pr-thread-12 -->"
# A stand-in for gh: answers `pr list` and the GraphQL thread read from a JSON file the test writes.
FAKE_GH = """#!/usr/bin/env python3
import json, os, sys
st = json.load(open(os.environ["FAKE_GH_STATE"]))
if st.get("fail"):
    sys.exit("gh: " + st["fail"])
if sys.argv[1:3] == ["pr", "list"]:
    print(json.dumps(st.get("prs", [])))
elif sys.argv[1:3] == ["pr", "view"]:
    print(json.dumps({"body": st.get("body", "")}))
elif len(sys.argv) > 2 and sys.argv[1] == "api" and "/issues/" in sys.argv[2]:
    print(json.dumps(st.get("issue_comments", [])))
elif sys.argv[1:3] == ["api", "graphql"] and any(a.startswith("ids[]=") for a in sys.argv):
    on = st.get("on", {})
    print(json.dumps({"data": {"nodes": [
        on[t] and {"id": t, "pullRequest": {"number": on[t][1], "headRefName": on[t][2],
                                            "repository": {"nameWithOwner": on[t][0]}}}
        for t in (a.split("=", 1)[1] for a in sys.argv if a.startswith("ids[]="))]}}))
elif sys.argv[1:3] == ["api", "graphql"]:
    tid = [a.split("=", 1)[1] for a in sys.argv if a.startswith("id=")][0]
    print(json.dumps({"data": {"node": {"comments": {"nodes": st.get("threads", {}).get(tid, [])}}}}))
else:
    sys.exit("fake gh: unexpected " + " ".join(sys.argv[1:]))
"""
RESOLVE = "gh api graphql -f query='mutation { resolveReviewThread(input: {threadId: \"PRRT_1\"}) { thread { isResolved } } }'"


def git(cwd, *argv):
    return subprocess.run(["git", "-C", cwd, *argv], check=True, capture_output=True, text=True,
                          env=GIT_ENV).stdout.strip()


class PrGuard(unittest.TestCase):
    """A unit U1 at merge on branch feature: commit `raised` (where PR feedback was given), then `fix`, pushed."""

    @classmethod
    def setUpClass(cls):
        cls.template = tempfile.mkdtemp()
        origin, wt = os.path.join(cls.template, "origin.git"), os.path.join(cls.template, "wt")
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", origin], check=True, env=GIT_ENV)
        subprocess.run(["git", "clone", "-q", origin, wt], check=True, env=GIT_ENV, capture_output=True)
        git(wt, "checkout", "-q", "-b", "feature")
        git(wt, "commit", "-q", "--allow-empty", "-m", "raised")
        cls.raised = git(wt, "rev-parse", "HEAD")
        git(wt, "push", "-q", "origin", "feature")
        git(wt, "commit", "-q", "--allow-empty", "-m", "fix")
        cls.fix = git(wt, "rev-parse", "HEAD")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.template, ignore_errors=True)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = self.tmp.name
        shutil.copytree(self.template, root, dirs_exist_ok=True, symlinks=True)
        self.wt = os.path.join(root, "wt")
        git(self.wt, "remote", "set-url", "origin", os.path.join(root, "origin.git"))
        git(self.wt, "push", "-q", "origin", "feature")
        self.elsewhere = os.path.join(root, "elsewhere")
        os.makedirs(self.elsewhere)
        self.tasks = os.path.join(root, "tasks")
        self.task = os.path.join(self.tasks, "T1")
        self.dir = os.path.join(self.task, "units", "U1")
        os.makedirs(self.dir)
        self.config = os.path.join(root, "gates.json")
        with open(self.config, "w") as fh:
            json.dump({"steps": GATES, "enabled": {g: 4 for g in ("a", "b", "c", "m")}}, fh)
        self.set_unit()
        self.put("pr-threads.json", {"findings": [
            {"id": "pr-thread-11", "kind": "thread", "source": "pr", "severity": "medium", "file": "src/a.ts",
             "line": 3, "text": "handles null wrong", "thread": "PRRT_1", "comment": 11, "event": "PRRT_1:11",
             "at": self.raised},
            {"id": "pr-thread-12", "kind": "thread", "source": "pr", "severity": "low", "file": "src/b.ts",
             "line": 1, "text": "rename it", "thread": "PRRT_2", "comment": 12, "event": "PRRT_2:12",
             "at": self.raised}]})
        self.triage(fix="fix", rename="decline")
        self.gh = os.path.join(root, "gh")
        with open(self.gh, "w") as fh:
            fh.write(FAKE_GH)
        os.chmod(self.gh, 0o755)
        self.gh_state = os.path.join(root, "gh.json")
        self.github()

    def github(self, **st):
        with open(self.gh_state, "w") as fh:
            json.dump(st, fh)

    def tearDown(self):
        self.tmp.cleanup()

    def put(self, name, doc):
        with open(os.path.join(self.dir, name), "w") as fh:
            json.dump(doc, fh)

    def triage(self, fix="fix", rename="decline"):
        items = []
        if fix:
            items.append({"finding": "pr-thread-11", "disposition": fix, "reason": "real bug", "evidence": "a.ts:3"})
        if rename:
            items.append({"finding": "pr-thread-12", "disposition": rename, "reason": "no rule behind it",
                          "evidence": "style"})
        self.put("triage.json", {"task_id": "T1", "unit_id": "U1", "round": 2, "review_commit": self.raised,
                                 "items": items})

    def set_unit(self, status="merge", gate_commit=None, depends_on=(), extra=(), pr=PR):
        gates = {g: {"result": "pass", "commit": gate_commit or self.fix, "at": "2026-12-10T00:00:00Z", "detail": ""}
                 for g in ("a", "b", "c")}
        units = [{"id": "U1", "title": "feature", "status": status, "worktree": self.wt, "branch": "feature",
                  "pr": pr, "depends_on": list(depends_on), "gates": gates}] + list(extra)
        with open(os.path.join(self.task, "state.json"), "w") as fh:
            json.dump({"task_id": "T1", "units": units}, fh)

    def hook(self, command, cwd=None, tool="Bash"):
        stdin = json.dumps({"tool_name": tool, "tool_input": {"command": command}, "cwd": cwd or self.elsewhere})
        env = dict(GIT_ENV, DELIVERY_TASKS_ROOT=self.tasks, DELIVERY_GATES_CONFIG=self.config, DELIVERY_GH=self.gh,
                   FAKE_GH_STATE=self.gh_state)
        p = subprocess.run(["python3", "-I", HOOK], input=stdin, capture_output=True, text=True, env=env)
        return p.returncode, p.stderr

    def assertBlocked(self, command, contains=None, cwd=None):
        code, err = self.hook(command, cwd)
        self.assertEqual(code, 2, f"{command!r} was allowed")
        if contains:
            self.assertIn(contains, err)

    def assertAllowed(self, command, cwd=None):
        code, err = self.hook(command, cwd)
        self.assertEqual((code, err), (0, ""), command)

    def reply(self, body, mark=MARK11):
        return REPLY.format(body=shlex.quote(f"{body}\n\n{mark}" if mark else body))

    # ---- replies and resolution --------------------------------------------------------------------

    def test_reply_and_resolve_after_the_fix_is_pushed(self):
        self.assertAllowed(self.reply(f"Fixed in {self.fix[:9]}."))
        self.assertAllowed(RESOLVE)
        self.assertAllowed("gh api graphql -f query='mutation($threadId: ID!) { resolveReviewThread(input: "
                           "{threadId: $threadId}) { thread { isResolved } } }' -f threadId=PRRT_1")

    def test_reply_before_the_fix_is_pushed(self):
        git(self.wt, "update-ref", "refs/remotes/origin/feature", self.raised)
        self.assertBlocked(self.reply(f"Fixed in {self.fix[:9]}."), "is not pushed")
        self.assertBlocked(RESOLVE, "is not pushed")

    def test_reply_before_the_fix_is_made(self):
        git(self.wt, "reset", "-q", "--hard", self.raised)
        git(self.wt, "update-ref", "refs/remotes/origin/feature", self.raised)
        self.set_unit(gate_commit=self.raised)
        self.assertBlocked(self.reply("Fixed."), "HEAD is not past the commit it was raised at")
        self.assertBlocked(RESOLVE, "HEAD is not past the commit it was raised at")

    def test_reply_while_the_fix_is_still_in_the_loop(self):
        self.set_unit(status="polish")
        self.assertBlocked(self.reply(f"Fixed in {self.fix[:9]}."), "is at polish")
        self.set_unit(gate_commit=self.raised)
        self.assertBlocked(RESOLVE, f"gate a passed at {self.raised[:12]}, not at HEAD")

    def test_a_thread_raised_before_a_rebase_is_answered_by_a_fix_after_its_rewritten_commit(self):
        # ISS-36 U1: the rebase rewrote the raised-at commit, so no fix could ever be past it.
        def commit(msg):
            git(self.wt, "commit", "-q", "--allow-empty", "-m", msg)
            return git(self.wt, "rev-parse", "HEAD")

        def at(sha, base):
            with open(os.path.join(self.dir, "pr-threads.json")) as fh:
                doc = json.load(fh)
            doc["findings"][0]["at"] = sha
            self.put("pr-threads.json", doc)
            head = git(self.wt, "rev-parse", "HEAD")
            git(self.wt, "update-ref", "refs/remotes/origin/feature", head)
            self.set_unit(gate_commit=head)
            with open(os.path.join(self.task, "state.json")) as fh:
                st = json.load(fh)
            st["units"][0]["base"] = base
            with open(os.path.join(self.task, "state.json"), "w") as fh:
                json.dump(st, fh)
        old_base = self.raised
        git(self.wt, "checkout", "-q", "-B", "feature", old_base)
        commit("polish"), commit("unit work")
        raised = commit("polish")
        git(self.wt, "checkout", "-q", "--detach", old_base)
        base = commit("main moved")
        git(self.wt, "checkout", "-q", "-B", "feature")
        first, _, copy = commit("polish"), commit("unit work"), commit("polish")
        at(raised, base)
        self.assertBlocked(RESOLVE, "HEAD is not past the commit it was raised at")
        fix = commit("the fix")
        at(raised, base)
        self.assertAllowed(self.reply(f"Fixed in {fix[:9]}."))
        self.assertAllowed(RESOLVE)
        for sha in (first, copy, base):
            self.assertBlocked(self.reply(f"Fixed in {sha[:9]}."), f"cites no commit after {copy[:12]}")
        git(self.wt, "checkout", "-q", "-B", "feature", base)
        commit("something else")
        at(raised, base)
        self.assertBlocked(RESOLVE, "HEAD is not past the commit it was raised at")

    def test_a_fix_reply_cites_the_fix_commit(self):
        self.assertBlocked(self.reply("Fixed, thanks."), "cites no commit")
        self.assertBlocked(self.reply(f"Fixed in {self.raised[:9]}."), "cites no commit")

    def test_a_description_fix_is_answered_by_what_the_description_says(self):
        # ISS-18 U1: a fix ruled into pr_summary has no commit, and its thread could never be answered.
        git(self.wt, "reset", "-q", "--hard", self.raised)
        git(self.wt, "update-ref", "refs/remotes/origin/feature", self.raised)
        self.set_unit(gate_commit=self.raised)
        self.put("triage.json", {"task_id": "T1", "unit_id": "U1", "round": 2, "review_commit": self.raised, "items": [
            {"finding": "pr-thread-11", "disposition": "fix", "reason": "r",
             "evidence": "pr_summary.review_focus: say the event no longer fires on a list failure"}]})
        new = "The event fires only when the summary read fails."
        self.put("verdict.json", {"pr_summary": {"why": "w", "highlights": ["h"], "review_focus": ["Old item.", new]}})
        live = "## Summary\r\n\r\n- Old item.\r\n- The event fires only when\r\nthe summary read fails.\r\n"
        good = self.reply(f"The PR description now says: {new}")
        self.github(body=live)
        self.assertBlocked(good, "no implementer summary run has made it")
        os.makedirs(os.path.join(self.dir, "runs"))
        self.put("runs/implementer-summary-r1-1.meta.json", {"description_fixes": ["pr-thread-9"]})
        self.assertBlocked(RESOLVE, "no implementer summary run has made it")
        self.put("runs/implementer-summary-r1-2.meta.json", {"description_fixes": ["pr-thread-11"]})
        self.assertAllowed(good)
        self.assertAllowed(RESOLVE)
        self.assertBlocked(self.reply("Updated the description."), "quotes nothing the description now says")
        self.github(body="## Summary\n\n- Old item.")
        self.assertBlocked(good, "does not hold verdict.json's pr_summary.review_focus")
        self.assertBlocked(RESOLVE, "does not hold verdict.json's pr_summary.review_focus")
        self.github(fail="HTTP 502")
        self.assertBlocked(good, "cannot read the PR's description")
        self.github(body=live)
        self.set_unit(status="polish", gate_commit=self.raised)
        self.assertBlocked(good, "is at polish")

    def test_nothing_is_answered_before_triage(self):
        self.triage(fix=None)
        self.assertBlocked(self.reply(f"Fixed in {self.fix[:9]}."), "has no triage disposition")
        self.assertBlocked(RESOLVE, "has no triage disposition")

    def test_a_decline_needs_no_fix_commit(self):
        decline = f"gh api repos/acme/app/pulls/7/comments/12/replies -f body='Declined: no rule behind it {MARK12}'"
        self.assertAllowed(decline)
        self.assertBlocked(decline.replace("Declined: no", "late: no"), "quote the reason without it")
        git(self.wt, "update-ref", "refs/remotes/origin/feature", self.raised)
        self.assertBlocked(decline, "is not pushed")

    def test_unrouted_threads_and_new_comments_on_a_unit_pr(self):
        self.assertBlocked("gh api repos/acme/app/pulls/7/comments/99/replies -f body=hi", "not a finding")
        self.assertBlocked("gh api graphql -f query='mutation { resolveReviewThread(input: {threadId: \"PRRT_9\"}) "
                           "{ thread { id } } }'", "no delivery unit routed it")
        self.assertBlocked("gh api repos/acme/app/pulls/7/comments -f body=hi -f path=a.ts -F line=1",
                           "no new review comments")
        self.assertAllowed("gh api repos/acme/app/pulls/7/comments")
        self.assertAllowed("gh api repos/acme/app/pulls/8/comments/99/replies -f body=hi")

    def test_a_thread_on_a_pr_no_unit_owns_is_not_guarded(self):
        # #16: a repair PR's thread could be answered over REST but not resolved.
        def resolve(*ids):
            return "gh api graphql -f query='mutation { %s }'" % " ".join(
                f'r{i}: resolveReviewThread(input: {{threadId: "{t}"}}) {{ thread {{ id }} }}' for i, t in enumerate(ids))
        named = ("gh api graphql -f query='mutation resolveReviewThread($t: ID!) { resolveReviewThread(input: "
                 "{threadId: $t}) { thread { id } } }' -f t=")
        self.github(on={"PRRT_9": ["acme/app", 8, "repair"], "PRRT_8": ["acme/app", 7, "x"],
                        "PRRT_7": ["acme/app", 9, "feature"], "PRRT_6": None})
        self.assertAllowed(resolve("PRRT_9"))
        self.assertAllowed(named + "PRRT_9")
        self.assertAllowed("gh api graphql -f query='mutation { addPullRequestReviewThreadReply(input: "
                           "{pullRequestReviewThreadId: \"PRRT_9\", body: \"x\"}) { comment { id } } }'")
        self.assertBlocked(resolve("PRRT_8"), "PR #7 is a delivery unit's")
        self.assertBlocked(resolve("PRRT_7"), "PR #9 is a delivery unit's")  # its branch; the PR not yet recorded
        self.assertBlocked(resolve("PRRT_9", "PRRT_8"), "on thread PRRT_8")
        self.assertBlocked(resolve("PRRT_6"), "GitHub cannot say")
        self.assertBlocked(named + '"$ID"', "not a literal thread id")
        self.assertBlocked("gh api graphql -f query='mutation($i: X!) { resolveReviewThread(input: {threadId: "
                           "\"PRRT_9\"}) { thread { id } } b: resolveReviewThread(input: $i) { thread { id } } }'",
                           "cannot tell which thread")
        self.set_unit(status="polish")
        self.assertBlocked(resolve("PRRT_9", "PRRT_1"), "is at polish")
        self.github(fail="HTTP 502")
        self.assertBlocked(resolve("PRRT_9"), "GitHub cannot say")

    def test_a_paginated_listing_of_a_unit_prs_comments_is_a_read(self):
        self.assertAllowed("gh api -X GET repos/acme/app/issues/7/comments -F per_page=100")
        self.assertAllowed("gh api --method=get repos/acme/app/pulls/7/comments -F per_page=100 -F page=2")
        self.assertBlocked("gh api -X POST repos/acme/app/pulls/7/comments -f body=hi -f path=a.ts -F line=1",
                           "no new review comments")

    def test_reply_forms_are_caught(self):
        self.set_unit(status="polish")
        body = f"Fixed in {self.fix[:9]}"
        for cmd in (f"gh api -X POST repos/acme/app/pulls/7/comments -f body='{body}' -F in_reply_to=11",
                    f"cd {self.wt} && gh api repos/{{owner}}/{{repo}}/pulls/7/comments/11/replies -f body='{body}'",
                    f"bash -c \"gh api repos/acme/app/pulls/7/comments/11/replies -f body=x\"",
                    "gh api graphql -f query='mutation { addPullRequestReviewThreadReply(input: "
                    "{pullRequestReviewThreadId: \"PRRT_1\", body: \"x\"}) { comment { id } } }'"):
            self.assertBlocked(cmd, "is at polish")

    def test_a_body_sent_from_a_file_is_checked_like_an_inline_one(self):
        self.set_unit(status="polish")
        with open(os.path.join(self.wt, "reply.md"), "w") as fh:
            fh.write(f"Fixed in {self.fix[:9]}")
        with open(os.path.join(self.wt, "reply.json"), "w") as fh:
            json.dump({"body": "x", "in_reply_to": 11}, fh)
        with open(os.path.join(self.wt, "q.graphql"), "w") as fh:
            fh.write("mutation { enablePullRequestAutoMerge(input: {pullRequestId: \"X\"}) { clientMutationId } }")
        self.assertBlocked(f"cd {self.wt} && gh api repos/acme/app/pulls/7/comments/11/replies -F body=@reply.md",
                           "is at polish")
        self.assertBlocked(f"cd {self.wt} && gh api repos/acme/app/pulls/7/comments --input reply.json",
                           "is at polish")
        self.assertBlocked(f"cd {self.wt} && gh api graphql -F query=@q.graphql", "auto-merge")
        self.assertBlocked("gh api repos/acme/app/issues/7/comments --input -", "cannot be checked")
        self.assertBlocked("gh api repos/acme/app/issues/7/comments -F body=@/nonexistent.md", "cannot be checked")
        self.assertAllowed("gh api repos/acme/other/issues/7/comments -f body=@literal")
        self.assertAllowed("gh api repos/acme/other/issues/7/comments --input -")

    def test_a_reply_is_posted_once(self):
        fixed = f"Fixed in {self.fix[:9]}."
        self.assertBlocked(self.reply(fixed, mark=None), "carries no event marker")
        self.github(threads={"PRRT_1": [{"databaseId": 11, "body": "handles null wrong"},
                                        {"databaseId": 55, "body": f"Fixed in abc.\n\n{MARK11}"}]})
        self.assertBlocked(self.reply(fixed), "already answered on GitHub (comment 55)")
        self.github(fail="HTTP 502")
        self.assertBlocked(self.reply(fixed), "cannot tell whether thread PRRT_1 already holds this reply")
        self.github()
        self.assertAllowed(self.reply(fixed))
        self.put("shepherd.json", {"replies": [{"finding": "pr-thread-11", "reply_id": 55}]})
        self.assertBlocked(self.reply(fixed), "already answered (reply 55 in shepherd.json)")
        self.assertAllowed(RESOLVE)

    def test_a_decline_that_triage_has_since_ruled_a_fix_is_corrected_once(self):
        # ISS-35 U1: the decline cited a rule main had replaced, and the guard refused the corrected answer.
        fixed = f"Fixed in {self.fix[:9]}; this replaces the earlier answer."
        decline = {"finding": "pr-thread-11", "reply_id": 55, "disposition": "decline"}
        on_github = [{"databaseId": 55, "body": f"No: the rule bans it.\n\n{MARK11}"}]
        self.put("shepherd.json", {"replies": [decline]})
        self.github(threads={"PRRT_1": on_github})
        self.assertAllowed(self.reply(fixed))
        # The correction is on GitHub and not yet recorded, then recorded: no third reply.
        self.github(threads={"PRRT_1": on_github + [{"databaseId": 56, "body": f"{fixed}\n\n{MARK11}"}]})
        self.assertBlocked(self.reply(fixed), "already answered on GitHub (comment 56)")
        self.put("shepherd.json", {"replies": [decline, dict(decline, reply_id=56, disposition="fix")]})
        self.assertBlocked(self.reply(fixed), "is already answered")
        # A decline that still stands is not answered twice.
        with open(os.path.join(self.dir, "triage.json")) as fh:
            tri = json.load(fh)
        next(i for i in tri["items"] if i["finding"] == "pr-thread-11")["disposition"] = "decline"
        self.put("triage.json", tri)
        self.put("shepherd.json", {"replies": [decline]})
        self.github(threads={"PRRT_1": on_github})
        self.assertBlocked(self.reply("No."), "already answered (reply 55 in shepherd.json)")

    def test_a_review_body_is_answered_once_by_a_marked_pr_comment(self):
        # ISS-6 U2: the shepherd's answer to a human review body had no permitted way out.
        with open(os.path.join(self.dir, "pr-threads.json")) as fh:
            doc = json.load(fh)
        doc["findings"].append({"id": "pr-review-31", "kind": "review", "source": "pr", "severity": "low",
                                "file": None, "line": None, "text": "say it makes no API change", "thread": None,
                                "comment": None, "event": "31", "at": self.raised})
        self.put("pr-threads.json", doc)
        with open(os.path.join(self.dir, "triage.json")) as fh:
            tri = json.load(fh)
        tri["items"].append({"finding": "pr-review-31", "disposition": "decline", "reason": "the body says it now",
                             "evidence": "pr-body.md"})
        self.put("triage.json", tri)
        mark = "<!-- delivery-event:T1/U1/pr-review-31 -->"
        post = "gh api repos/acme/app/issues/7/comments -f body={}".format
        body = f"In reply to review 31: the body says it now.\n\n{mark}"
        self.assertBlocked(post(shlex.quote("a new top-level comment")), "ends with that finding's event marker")
        self.github(issue_comments=[{"id": 90, "body": f"earlier\n\n{mark}"}])
        self.assertBlocked(post(shlex.quote(body)), "already answered on GitHub (comment 90)")
        self.github()
        self.assertAllowed(post(shlex.quote(body)))
        # Ruled a fix since: the recorded decline does not stand in the way of the corrected answer.
        self.github(issue_comments=[{"id": 90, "body": f"earlier\n\n{mark}"}])
        self.put("shepherd.json", {"replies": [{"finding": "pr-review-31", "reply_id": 90, "disposition": "decline"}]})
        tri["items"][-1]["disposition"] = "fix"
        self.put("triage.json", tri)
        self.assertAllowed(post(shlex.quote(f"In reply to review 31: fixed in {self.fix[:9]}.\n\n{mark}")))
        tri["items"][-1]["disposition"] = "decline"
        self.put("triage.json", tri)
        self.set_unit(status="polish")
        self.assertBlocked(post(shlex.quote(body)), "is at polish")
        self.assertAllowed("gh api repos/acme/other/issues/7/comments -f body=x")

    # ---- auto-merge and reviewers -----------------------------------------------------------------

    def test_the_untested_label_is_the_operators_on_any_pr(self):
        for cmd in ("gh pr edit 999 --add-label untested-merge-approved", "gh issue edit 999 --add-label=x,untested-merge-approved",
                    "gh pr create --label untested-merge-approved --fill",
                    "gh api repos/acme/app/issues/999/labels -f 'labels[]=untested-merge-approved'"):
            self.assertBlocked(cmd, "human's statement")
        self.assertAllowed("gh pr list --label untested-merge-approved")

    def test_auto_merge_is_never_armed(self):
        self.assertBlocked("gh pr merge 7 --auto --squash", "auto-merge")
        self.assertBlocked("gh pr merge --squash --auto=true 7", "auto-merge")
        self.assertBlocked("gh api graphql -f query='mutation { enablePullRequestAutoMerge(input: {pullRequestId: "
                           "\"X\"}) { clientMutationId } }'", "auto-merge")
        self.assertBlocked("gh pr edit 7 --add-reviewer bob", "reviewers")
        self.assertAllowed("gh pr view 7 --json autoMergeRequest")
        self.assertAllowed("gh pr checks 7")

    def test_a_wrapped_gh_write_is_read_like_a_bare_one(self):
        # cr-41347: the guard's own walker skipped shell keywords, `-lc` clusters and wrapper options.
        for cmd in ("! gh pr merge 7 --auto", "if true; then gh pr merge 7 --auto; fi",
                    "bash -lc 'gh pr merge 7 --auto'", "sudo -u me gh pr merge 7 --auto",
                    "for x in 1; do gh pr edit 7 --add-reviewer bob; done", "eval 'bash -ec \"gh pr merge 7 --auto\"'"):
            self.assertBlocked(cmd)
        self.assertBlocked(f"env -C {self.wt} gh pr create --fill", "--body-file")

    # ---- opening the PR ---------------------------------------------------------------------------

    def body_file(self, text=None):
        path = os.path.join(self.dir, "pr-body.md")
        with open(path, "w") as fh:
            fh.write(text if text is not None else "\n\n".join(s + "\n\nx" for s in release.REQUIRED))
        return path

    def test_title_carries_the_task_and_unit_and_fits_the_repo_limit(self):
        # ISS-11 PR #20: the repo's PR Metadata Gates failed a 66-character title with no ticket prefix.
        body = self.body_file()
        self.assertBlocked(f"gh pr create --base main --head feature --title 'U1: feature' --body-file {body}",
                           "must start with 'T1 U1: '", cwd=self.wt)
        long = "T1 U1: " + "x" * 60
        self.assertBlocked(f"gh pr create --base main --head feature --title '{long}' --body-file {body}",
                           "over the repo's 63", cwd=self.wt)

    def create(self, extra=""):
        return f"gh pr create --base main --head feature --title 'T1 U1: feature' --body-file {self.body_file()} {extra}"

    def test_open_the_pr_once_gates_passed_at_a_pushed_head(self):
        self.set_unit(pr=None)
        self.assertAllowed(self.create(), cwd=self.wt)

    def test_a_pr_is_opened_once(self):
        self.assertBlocked(self.create(), "already has its PR", cwd=self.wt)
        self.set_unit(pr=None)
        self.github(prs=[{"number": 7, "url": PR, "state": "OPEN"}])
        self.assertBlocked(self.create(), "a stopped session opened it and did not record it", cwd=self.wt)
        self.github(prs=[{"number": 6, "url": "https://github.com/acme/app/pull/6", "state": "CLOSED"}])
        self.assertAllowed(self.create(), cwd=self.wt)
        self.github(fail="HTTP 502")
        self.assertBlocked(self.create(), "cannot tell whether feature already has a PR", cwd=self.wt)

    def test_open_the_pr_with_a_gate_not_passed_at_head(self):
        self.set_unit(gate_commit=self.raised)
        self.assertBlocked(self.create(), f"gate a passed at {self.raised[:12]}, not at HEAD", cwd=self.wt)
        self.set_unit(status="triage")
        self.assertBlocked(self.create(), "is at triage, not merge", cwd=self.wt)
        self.set_unit(status="merged")
        self.assertBlocked(self.create(), "is at merged, not merge", cwd=self.wt)

    def test_open_the_pr_before_the_push(self):
        git(self.wt, "update-ref", "refs/remotes/origin/feature", self.raised)
        self.assertBlocked(self.create(), "is not pushed", cwd=self.wt)

    def test_open_the_pr_with_a_body_missing_the_ledger_verdict_or_deviations(self):
        for missing in ("## Acceptance ledger", "## Review", "## Deviations"):
            text = "\n\n".join(s for s in release.REQUIRED if s != missing)
            cmd = f"gh pr create --base main --head feature --title t --body-file {self.body_file(text)}"
            self.assertBlocked(cmd, f"no {missing!r} section", cwd=self.wt)
        self.assertBlocked("gh pr create --base main --title t --body 'it works'", "--body-file", cwd=self.wt)
        self.assertBlocked("gh pr create --fill", "--body-file", cwd=self.wt)
        self.assertBlocked("gh pr create --head acme:feature --fill", "--body-file")

    def test_open_the_pr_requesting_reviewers(self):
        self.assertBlocked(self.create("--reviewer bob"), "never requests reviewers", cwd=self.wt)

    def test_open_a_stacked_pr_without_naming_its_base(self):
        dep = {"id": "U0", "title": "dep", "status": "merge", "worktree": None, "branch": "dep", "pr": "6",
               "depends_on": [], "gates": {}}
        self.set_unit(depends_on=["U0"], extra=[dep], pr=None)
        self.assertBlocked(self.create(), "first line must name its base (dep)", cwd=self.wt)
        text = "Stacked on 6 (`dep`, unit U0): review only this diff.\n\n" + "\n\n".join(release.REQUIRED)
        cmd = f"gh pr create --base dep --head feature --title 'T1 U1: t' --body-file {self.body_file(text)}"
        self.assertAllowed(cmd, cwd=self.wt)

    # ---- the metadata path: editing the open PR's title and body ------------------------------------

    def edit(self, ref="7", title="T1 U1: feature", body=None, extra=""):
        body = body if body is not None else self.body_file()
        return f"gh pr edit {ref} --title {shlex.quote(title)} --body-file {body} {extra}".replace("  ", " ")

    def test_edit_the_pr_metadata_once_gates_passed_at_a_pushed_head(self):
        # ISS-11 PR #20: the orchestrator fixed a PR Metadata Gates failure by hand with `gh pr edit`.
        self.assertAllowed(self.edit())
        self.assertAllowed(self.edit(ref=PR))
        self.assertAllowed(self.edit(ref="feature"))
        self.assertAllowed(self.edit(ref=""), cwd=self.wt)
        self.assertAllowed(self.edit(ref="-R acme/app 7"))

    def test_edit_holds_the_title_and_body_to_what_create_does(self):
        self.assertBlocked(self.edit(title="U1: feature"), "must start with 'T1 U1: '")
        self.assertBlocked(self.edit(title="T1 U1: " + "x" * 60), "over the repo's 63")
        text = "\n\n".join(s for s in release.REQUIRED if s != "## Acceptance ledger")
        self.assertBlocked(self.edit(body=self.body_file(text)), "no '## Acceptance ledger' section")
        self.assertBlocked("gh pr edit 7 --title 'T1 U1: feature' --body 'fixed'", "not --body")
        self.assertBlocked("gh pr edit 7 --title 'T1 U1: feature'", "sets both --title")
        self.assertBlocked(f"gh pr edit 7 --body-file {self.body_file()}", "sets both --title")

    def test_edit_sets_nothing_but_the_title_and_body(self):
        self.assertBlocked(self.edit(extra="--add-label x"), "not --add-label")
        self.assertBlocked(self.edit(extra="--base other"), "not --base")
        self.assertBlocked(self.edit(extra="--add-reviewer bob"), "never requests reviewers")

    def test_edit_only_at_merge_with_the_head_pushed_and_gated(self):
        self.set_unit(status="polish")
        self.assertBlocked(self.edit(), "is at polish, not merge")
        self.set_unit(gate_commit=self.raised)
        self.assertBlocked(self.edit(), f"gate a passed at {self.raised[:12]}, not at HEAD")
        self.set_unit()
        git(self.wt, "update-ref", "refs/remotes/origin/feature", self.raised)
        self.assertBlocked(self.edit(), "is not pushed")

    def test_the_ready_label_goes_on_only_through_the_orchestrators_watch(self):
        # watch.py writes the label through gh inside the script, which no hook sees; the command itself passes.
        watch = os.path.join(ROOT, "scripts", "watch.py")
        self.assertAllowed(f"python3 {watch} label --task-dir {self.task} --unit U1")
        self.assertAllowed(f"python3 {watch} label --task-dir {self.task} --unit U1 --remove", cwd=self.wt)
        self.assertBlocked("gh pr edit 7 --add-label waiting-to-queue", "scripts/watch.py label")
        self.assertBlocked("gh pr edit 7 --remove-label waiting-to-queue", "not --remove-label")
        self.assertBlocked("gh pr merge 7 --auto", "auto-merge")

    def test_edit_of_a_pr_that_is_not_a_units_is_not_guarded(self):
        self.assertAllowed("gh pr edit 99 --add-label x --body y")
        self.assertAllowed("gh pr edit https://github.com/other/repo/pull/7 --add-label x")
        self.assertAllowed("gh pr edit --add-label x", cwd=self.elsewhere)

    def test_a_pr_that_is_not_a_units_is_not_guarded(self):
        self.assertAllowed("gh pr create --title t --body x", cwd=self.elsewhere)

    def test_registered_on_every_shell_tool(self):
        with open(os.path.join(ROOT, "hooks", "hooks.json")) as fh:
            entries = json.load(fh)["hooks"]["PreToolUse"]
        for tool in ("Bash", "mcp__lc__bash"):
            cmds = [h["command"] for e in entries if tool in e["matcher"].split("|") for h in e["hooks"]]
            self.assertTrue(any("scripts/hooks/pr-guard.py" in c for c in cmds), (tool, cmds))

    def test_lc_bash_is_guarded(self):
        self.set_unit(status="polish")
        code, err = self.hook(["git status", self.reply(f"Fixed in {self.fix[:9]}")], tool="mcp__lc__bash")
        self.assertEqual(code, 2, err)


if __name__ == "__main__":
    unittest.main()
