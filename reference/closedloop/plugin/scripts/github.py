"""GitHub reads shared by the driver scripts: one gh runner, PR references, and the pr-threads.json document.

The gh binary is $DELIVERY_GH, default `gh`. Every failure is a GhError: a read that fails, times out, prints
something other than JSON, or returns more than one page of a connection. Callers decide what a failure means;
none of them may read it as "nothing there".
"""
import json
import os
import re
import subprocess
import time

GH_TIMEOUT = 120
PAGE = 100
PR_URL = re.compile(r"^https://github\.com/([^/]+)/([^/]+)/pull/(\d+)/?$")

# The review threads and review bodies of a PR, as pr-threads.json holds them. Spliced into larger queries.
THREAD_FIELDS = """reviewThreads(first: %(page)d) {
        pageInfo { hasNextPage }
        nodes {
          id
          path
          line
          isResolved
          comments(first: %(page)d) {
            pageInfo { hasNextPage }
            nodes { author { login } body databaseId }
          }
        }
      }
      reviews(first: %(page)d) {
        pageInfo { hasNextPage }
        nodes { author { login } state body databaseId }
      }""" % {"page": PAGE}


class GhError(Exception):
    pass


def gh_bin():
    return os.environ.get("DELIVERY_GH", "gh")


def gh_run(argv, cwd=None):
    """(returncode, stdout, stderr) of one gh call; GhError when it cannot run."""
    try:
        p = subprocess.run([gh_bin(), *argv], cwd=cwd, capture_output=True, text=True, timeout=GH_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise GhError(f"gh {' '.join(argv[:2])}: {e}")
    return p.returncode, p.stdout, p.stderr


def gh_json(argv, cwd=None):
    code, out, err = gh_run(argv, cwd)
    if code != 0:
        raise GhError(f"gh {argv[0]} {argv[1]}: exit {code}: {(err or out).strip()[-800:]}")
    try:
        return json.loads(out)
    except ValueError as e:
        raise GhError(f"gh {argv[0]} {argv[1]} printed no JSON: {e}")


def graphql(query, cwd=None, **variables):
    """The `data` of a GraphQL query; GhError on a failed call or any GraphQL error."""
    argv = ["api", "graphql", "-f", f"query={query}"]
    for k, v in variables.items():
        argv += ["-F" if isinstance(v, int) else "-f", f"{k}={v}"]
    doc = gh_json(argv, cwd)
    if not isinstance(doc, dict) or doc.get("errors") or not isinstance(doc.get("data"), dict):
        raise GhError(f"gh api graphql: {json.dumps(doc)[:500]}")
    return doc["data"]


def pr_ref(pr, cwd=None):
    """(owner, repo, number) of a unit's `pr`: a PR URL, or anything `gh pr view` resolves to one."""
    m = PR_URL.match((pr or "").strip())
    if not m:
        url = gh_json(["pr", "view", str(pr), "--json", "url"], cwd).get("url") or ""
        m = PR_URL.match(url)
        if not m:
            raise GhError(f"pr {pr!r} is not a GitHub pull request URL")
    owner, repo, number = m.groups()
    return owner, repo, int(number)


def pr_number(pr):
    """The PR number in a unit's `pr` (URL or bare number), without asking GitHub; None when there is none."""
    m = PR_URL.match((pr or "").strip())
    if m:
        return int(m.group(3))
    m = re.fullmatch(r"#?(\d+)", (pr or "").strip())
    return int(m.group(1)) if m else None


def truncated(pull):
    """Names of the thread/review connections in a pullRequest node with more than one page."""
    threads, reviews = pull["reviewThreads"], pull["reviews"]
    conns = [("review threads", threads), ("reviews", reviews)]
    conns += [(f"comments on {t['path']}:{t['line']}", t["comments"]) for t in threads["nodes"]]
    return [what for what, conn in conns if conn["pageInfo"]["hasNextPage"]]


def threads_doc(pull, prior=None):
    """The pr-threads.json document of a pullRequest node holding url, headRefOid and THREAD_FIELDS.

    `threads` and `reviews` are GitHub's, refreshed on every read; `findings` are the PR shepherd's and are
    carried over from `prior` (the file as it was), so a refresh never drops a routed finding."""
    def author(node):
        return (node.get("author") or {}).get("login")

    try:
        return {"pr": pull["url"], "head": pull["headRefOid"],
                "fetched_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "threads": [{"id": t["id"], "path": t["path"], "line": t["line"], "isResolved": t["isResolved"],
                             "comments": [{"author": author(c), "body": c["body"], "databaseId": c["databaseId"]}
                                          for c in t["comments"]["nodes"]]}
                            for t in pull["reviewThreads"]["nodes"]],
                "reviews": [{"author": author(r), "state": r["state"], "body": r["body"], "databaseId": r["databaseId"]}
                            for r in pull["reviews"]["nodes"] if (r["body"] or "").strip()],
                "findings": list((prior or {}).get("findings") or [])}
    except (KeyError, TypeError) as e:
        raise GhError(f"unexpected pullRequest shape ({type(e).__name__}: {e}): {json.dumps(pull)[:500]}")


def read_json(path):
    try:
        with open(path) as fh:
            return json.load(fh)
    except FileNotFoundError:
        return None


def write_json(path, doc):
    """Write atomically: a reader never sees half a file, and a crash leaves the old one."""
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w") as fh:
        json.dump(doc, fh, indent=2)
        fh.write("\n")
    os.replace(tmp, path)
