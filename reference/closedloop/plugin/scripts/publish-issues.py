#!/usr/bin/env python3
"""Publish a ready requirements output to ClosedLoop.

Usage: publish-issues.py --task-dir DIR --prd PRD-n [--project PRO-n] [--apply]

Refuses unless spec-valid, questions-clear and requirements-critique pass, and (with --apply) until the
set's scope screen has reached the operator in a digest (question-digest.py, kind scope). Without --apply it prints what it would do.
With --apply it creates NEW-n issues (status TRIAGE), appends a version to each updated issue
(refusing when the issue moved past the version the analyst read), links the PRD to every issue
by PRODUCES and each blocker to its issue by BLOCKS (a blocker outside the set, an ISS-n or a PRD-n whose work
must land first, is linked too), skipping links that exist. Every NEW-n in a published text is the issue's real
slug: new issues are created first, and one that named an issue created after it gets one more version, made from
the text ClosedLoop holds then, so a re-run finds nothing left to replace. Every write is
recorded in requirements/published.json as it happens, so a re-run resumes instead of repeating.

A session can stop between a write and its record. So each issue write first records its intent (published.json
`intents`, keyed on the event id `<task>:<key>:create|version`), and a re-run that finds one looks in ClosedLoop for
the effect before writing again: an issue titled exactly as the draft (search), or a version already appended (the
latest version is one past the version read). Found, it is adopted; absent, the write is made; anything it cannot
tell (two candidates, an unreadable answer, a version that moved further) refuses, for the human.
"""
import datetime
import argparse
import json
import os
import re
import subprocess
import sys

SCRIPTS = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SCRIPTS)
import closedloop  # noqa: E402
import tracker  # noqa: E402
import veto_screens  # noqa: E402


def body(path):
    """Issue text without its '# title' line: ClosedLoop holds the title separately."""
    with open(path, encoding="utf-8") as fh:
        return tracker.issue_body(fh.read())


def named(text, pub):
    """`text` with each draft key whose issue exists replaced by its slug."""
    return re.sub(r"\bNEW-\d+\b", lambda m: pub["issues"].get(m[0], {}).get("slug", m[0]), text)


def drafts_in(text, keys):
    """The set's draft keys `text` still names."""
    return sorted(set(re.findall(r"\bNEW-\d+\b", text)) & keys)


def name_drafts(cl, pub, record):
    """Every issue exists: give the ones created with a draft key in their text a version that names the slugs."""
    for key, p in pub["issues"].items():
        if not p.get("drafts"):
            continue
        text, version, _ = cl.content(p["slug"])
        new = named(text, pub)
        if new != text:
            print(f"append v{version + 1} to {p['slug']}: {', '.join(p['drafts'])} by slug")
            cl.call("create-document-version", documentId=p["slug"], content=new)
            version += 1
        p["version"] = version
        del p["drafts"]
        record()


def now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def created_issue(cl, title, known):
    """The slug of an issue titled exactly `title` that is not one of `known` (the sources the analyst read), None
    when there is none; exits when ClosedLoop's answer cannot tell."""
    r = cl.call("search", q=title[:200])
    docs = r.get("documents") if isinstance(r, dict) else None
    if not isinstance(docs, list):
        sys.exit(f"refused: ClosedLoop search returned no document list ({str(r)[:200]}): cannot tell whether a stopped "
                 f"run created {title!r}; look for it and record it in published.json by hand")
    found = [x["slug"] for x in docs if isinstance(x, dict) and x.get("title") == title and x.get("slug")
             and str(x.get("type", "")).upper() in ("ISSUE", "FEATURE") and x["slug"] not in known]
    if len(found) > 1:
        sys.exit(f"refused: {len(found)} issues are titled {title!r} ({', '.join(found)}): the human decides which "
                 "one a stopped run created")
    return found[0] if found else None


def recover_intents(cl, pub, read_version, record):
    """Settle every intent a stopped run left: adopt what reached ClosedLoop, drop what did not."""
    for key, it in list(pub.get("intents", {}).items()):
        if it["action"] == "create":
            slug = created_issue(cl, it["title"], set(read_version))
            if slug:
                pub["issues"][key] = {"slug": slug, "version": 1}
                if it.get("drafts"):
                    pub["issues"][key]["drafts"] = it["drafts"]
            print(f"recovered {it['event']}: " + (f"{slug} exists; adopted" if slug else "nothing was created"))
        else:
            latest = cl.call("get-document", documentId=key)["latestVersion"]
            if latest == it["from"] + 1:
                pub["issues"][key] = {"slug": key, "version": latest}
            elif latest != it["from"]:
                sys.exit(f"refused: {key} is at v{latest}; a stopped run meant to append v{it['from'] + 1}: the human "
                         "decides whether that version is this run's")
            print(f"recovered {it['event']}: " + ("the version was appended; adopted" if latest == it["from"] + 1
                                                  else "nothing was appended"))
        del pub["intents"][key]
        record()


def links_of(cl, slug):
    """{(linkType, source slug, target slug)} touching slug."""
    out, offset = set(), 0
    while True:
        r = cl.call("list-artifact-links", artifactId=slug, limit=100, offset=offset)
        for l in r["items"]:
            out.add((l["linkType"], l["source"]["slug"], l["target"]["slug"]))
        if not r.get("hasMore"):
            return out
        offset = r["nextOffset"]


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--task-dir", required=True)
    p.add_argument("--prd", "--document", dest="prd", required=True)
    p.add_argument("--project", help="project for new issues; default the PRD's project")
    p.add_argument("--apply", action="store_true")
    a = p.parse_args(argv)

    for gate in ("spec-valid", "questions-clear", "requirements-critique"):
        g = subprocess.run([os.path.join(SCRIPTS, "gates", gate), "--task-dir", a.task_dir],
                           capture_output=True, text=True)
        if g.returncode != 0:
            sys.exit(f"refused: {gate} does not pass\n{g.stdout}")
    if a.apply:
        with open(os.path.join(a.task_dir, "state.json")) as fh:
            st = json.load(fh)
        asked, item = veto_screens.scope_asked(a.task_dir, st)
        if not asked:
            sys.exit(f"refused: the scope screen ({item}) has not reached the operator: run question-digest.py for "
                     "this task and ask its digest (the scope is for veto; no answer is awaited)")
    out = os.path.join(a.task_dir, "requirements")
    with open(os.path.join(out, "readiness.json")) as fh:
        r = json.load(fh)
    pub_path = os.path.join(out, "published.json")
    pub = json.load(open(pub_path)) if os.path.exists(pub_path) else {"issues": {}, "links": []}

    def record():
        with open(pub_path + ".tmp", "w") as fh:
            json.dump(pub, fh, indent=2)
        os.replace(pub_path + ".tmp", pub_path)

    cl = closedloop.Client(write=a.apply)
    prd = cl.call("get-document", documentId=a.prd)
    project = a.project or prd.get("projectSlug") or prd.get("projectId")
    read_version = {s["slug"]: s["version"] for s in r["sources"]}
    act = "" if a.apply else "would "
    task = r.get("task_id") or os.path.basename(os.path.abspath(a.task_dir))
    pub.setdefault("intents", {})
    if pub["intents"]:
        if not a.apply:
            print(f"would recover {len(pub['intents'])} intent(s) a stopped run left: {', '.join(pub['intents'])}")
        else:
            recover_intents(cl, pub, read_version, record)

    def is_new(i):
        return i["key"].startswith("NEW-") or i["action"] == "create"

    new_keys = {i["key"] for i in r["issues"] if is_new(i)}
    for i in sorted(r["issues"], key=lambda i: not is_new(i)):  # new ones first: an updated text can name their slugs
        key, path = i["key"], os.path.join(out, i["file"])
        if key in pub["issues"]:
            continue
        # A NEW-n issue does not exist yet whatever the review marked it: "update" and "unchanged" are
        # relative to the authored draft, not to ClosedLoop.
        if is_new(i):
            print(f"{act}create issue {key}: {i['title']!r} in {project}")
            if a.apply:
                text = named(body(path), pub)
                drafts = drafts_in(text, new_keys)
                pub["intents"][key] = {"event": f"{task}:{key}:create", "action": "create", "title": i["title"],
                                       "drafts": drafts, "at": now()}
                record()
                d = cl.call("create-document", type="ISSUE", title=i["title"], content=text,
                            projectId=project)
                pub["issues"][key] = {"slug": d["slug"], "version": 1, **({"drafts": drafts} if drafts else {})}
                del pub["intents"][key]
                record()
        elif i["action"] == "unchanged":
            pub["issues"][key] = {"slug": key, "version": read_version.get(key)}
        else:
            latest = cl.call("get-document", documentId=key)["latestVersion"]
            if latest != read_version.get(key):
                sys.exit(f"refused: {key} is at v{latest}, the analyst read v{read_version.get(key)}; re-run the review")
            print(f"{act}append v{latest + 1} to {key}")
            if a.apply:
                pub["intents"][key] = {"event": f"{task}:{key}:version", "action": "version", "from": latest,
                                       "at": now()}
                record()
                cl.call("create-document-version", documentId=key, content=named(body(path), pub))
                pub["issues"][key] = {"slug": key, "version": latest + 1}
                del pub["intents"][key]
                record()

    if a.apply:
        name_drafts(cl, pub, record)

    def slug(key):
        return pub["issues"].get(key, {}).get("slug", key)

    existing, fetched = links_of(cl, a.prd), {a.prd}
    wanted = [("PRODUCES", a.prd, i["key"]) for i in r["issues"]]
    wanted += [("BLOCKS", b, i["key"]) for i in r["issues"] for b in i["blocked_by"]]
    deferred = 0
    for kind, src, dst in wanted:
        s, t = slug(src), slug(dst)
        if s.startswith("NEW-") or t.startswith("NEW-"):
            print(f"{act}link {kind} {src} -> {dst} once {src if s.startswith('NEW-') else dst} exists")
            deferred += 1
            continue
        if t not in fetched:
            existing |= links_of(cl, t)
            fetched.add(t)
        if (kind, s, t) in existing or [kind, s, t] in pub["links"]:
            continue
        print(f"{act}link {kind} {s} -> {t}")
        if a.apply:
            cl.call("create-artifact-link", sourceId=s, targetId=t, linkType=kind)
            pub["links"].append([kind, s, t])
            record()
    if a.apply:
        # Every issue exists and every link is made: the requirements task may close (gate issues-published).
        pub["complete"] = not deferred and all(i["key"] in pub["issues"] for i in r["issues"])
        record()
        print(f"published; see {pub_path}")


if __name__ == "__main__":
    main()
