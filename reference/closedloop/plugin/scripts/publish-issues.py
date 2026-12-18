#!/usr/bin/env python3
"""Publish a ready requirements output to ClosedLoop.

Usage: publish-issues.py --task-dir DIR --prd PRD-n [--project PRO-n] [--apply]

Refuses unless spec-valid and questions-clear pass. Without --apply it prints what it would do.
With --apply it creates NEW-n issues (status TRIAGE), appends a version to each updated issue
(refusing when the issue moved past the version the analyst read), links the PRD to every issue
by PRODUCES and each blocker to its issue by BLOCKS (a blocker outside the set, an ISS-n or a PRD-n whose work
must land first, is linked too), skipping links that exist. Every write is
recorded in requirements/published.json as it happens, so a re-run resumes instead of repeating.
"""
import argparse
import json
import os
import subprocess
import sys

SCRIPTS = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SCRIPTS)
import closedloop  # noqa: E402


def body(path):
    """Issue text without its '# title' line: ClosedLoop holds the title separately."""
    with open(path, encoding="utf-8") as fh:
        lines = fh.read().splitlines()
    while lines and not lines[0].strip():
        lines.pop(0)
    if lines and lines[0].startswith("# "):
        lines.pop(0)
    return "\n".join(lines).strip() + "\n"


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


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--task-dir", required=True)
    p.add_argument("--prd", required=True)
    p.add_argument("--project", help="project for new issues; default the PRD's project")
    p.add_argument("--apply", action="store_true")
    a = p.parse_args()

    for gate in ("spec-valid", "questions-clear"):
        g = subprocess.run([os.path.join(SCRIPTS, "gates", gate), "--task-dir", a.task_dir],
                           capture_output=True, text=True)
        if g.returncode != 0:
            sys.exit(f"refused: {gate} does not pass\n{g.stdout}")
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

    for i in r["issues"]:
        key, path = i["key"], os.path.join(out, i["file"])
        if key in pub["issues"]:
            continue
        # A NEW-n issue does not exist yet whatever the review marked it: "update" and "unchanged" are
        # relative to the authored draft, not to ClosedLoop.
        if key.startswith("NEW-") or i["action"] == "create":
            print(f"{act}create issue {key}: {i['title']!r} in {project}")
            if a.apply:
                d = cl.call("create-document", type="ISSUE", title=i["title"], content=body(path),
                            projectId=project)
                pub["issues"][key] = {"slug": d["slug"], "version": 1}
                record()
        elif i["action"] == "unchanged":
            pub["issues"][key] = {"slug": key, "version": read_version.get(key)}
        else:
            latest = cl.call("get-document", documentId=key)["latestVersion"]
            if latest != read_version.get(key):
                sys.exit(f"refused: {key} is at v{latest}, the analyst read v{read_version.get(key)}; re-run the review")
            print(f"{act}append v{latest + 1} to {key}")
            if a.apply:
                cl.call("create-document-version", documentId=key, content=body(path))
                pub["issues"][key] = {"slug": key, "version": latest + 1}
                record()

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
