"""Primitives the delivery scripts share: commit ids, JSON files, the plugin's config files and a file lock.

JSON reads come in three contracts, and each caller names the one it means:
  read_json          None when the file is missing; a file that is not JSON raises ValueError
  read_json_or_none  None when the file is missing, unreadable or not JSON
  read_json_or_exit  None when the file is missing; exits naming the file when it is not JSON
write_json is atomic: a reader never sees half a file, and a crash leaves the old one.

Config: params() and gates() honor $DELIVERY_PARAMS and $DELIVERY_GATES_CONFIG (tests and dry runs point them at a
copy); plugin_params() and plugin_gates() read the plugin's own config/ files whatever the environment says.
"""
import fcntl
import json
import os
import re
import sys

SCRIPTS = os.path.dirname(os.path.abspath(__file__))
PLUGIN = os.path.dirname(SCRIPTS)
PARAMS = os.path.join(PLUGIN, "config", "params.json")
GATES = os.path.join(PLUGIN, "config", "gates.json")
SHA_MIN = 7
ISSUE_SLUG = re.compile(r"(ISS|FEA)-\d+$", re.I)


def same_sha(a, b):
    """True when two commit ids name the same commit: one is a prefix of the other, case folded, at least SHA_MIN
    characters long."""
    a, b = (a or "").lower(), (b or "").lower()
    return min(len(a), len(b)) >= SHA_MIN and (a.startswith(b) or b.startswith(a))


def document_of(state):
    """The document a task splits into issues: its first source, when that is not an issue. A PRD-n, a DOC-n or any
    other ClosedLoop document counts alike (operator, December 29, 2026: DOC-4 was to be copied into a PRD only because
    its slug skipped the document checks). None for an issue's own task, whose later sources are background."""
    first = str(next(iter((state or {}).get("source") or []), "")).upper()
    return first if first and not ISSUE_SLUG.match(first) else None


def delivers(state):
    """The sources a task delivers: its issues and the document it splits, not the documents it only cites."""
    sources = [str(s).upper() for s in (state or {}).get("source") or []]
    return {s for s in sources if ISSUE_SLUG.match(s) or s == document_of(state)}


def read_json(path):
    try:
        with open(path) as fh:
            return json.load(fh)
    except FileNotFoundError:
        return None


def read_json_or_none(path):
    try:
        with open(path) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def read_json_or_exit(path):
    try:
        return read_json(path)
    except ValueError as e:
        sys.exit(f"{path} is not JSON: {e}")


def write_json(path, doc):
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w") as fh:
        json.dump(doc, fh, indent=2)
        fh.write("\n")
    os.replace(tmp, path)


def params_path():
    return os.environ.get("DELIVERY_PARAMS", PARAMS)


def gates_path():
    return os.environ.get("DELIVERY_GATES_CONFIG", GATES)


def load(path):
    with open(path) as fh:
        return json.load(fh)


def params():
    return load(params_path())


def plugin_params():
    return load(PARAMS)


def gates():
    return load(gates_path())


def plugin_gates():
    return load(GATES)


def tasks_root():
    if os.environ.get("DELIVERY_TASKS_ROOT"):
        return os.environ["DELIVERY_TASKS_ROOT"]
    repo = plugin_params()["repo"]
    return os.path.join(os.path.expanduser(repo["root"]), os.path.dirname(repo["work_dir"].split("<")[0].rstrip("/") + "/x"))


def test_env(kind, env=None):
    """`env` (this process's by default) with the cores a local test run of `kind` may use (params `local_tests.cores`):
    the repo's lanes otherwise take every core each. A value already set wins."""
    env = dict(os.environ if env is None else env)
    cfg = plugin_params().get("local_tests") or {}
    if cfg.get("cores", {}).get(kind):
        env.setdefault(cfg["cores_env"], str(cfg["cores"][kind]))
    return env


class FileLock:
    """Exclusive flock on a lock file, for a read-modify-write. With `waiting`, a lock another process holds prints
    that line before blocking, so a long wait is not silent."""

    def __init__(self, path, waiting=None):
        self.path = path
        self.waiting = waiting

    def __enter__(self):
        self.fh = open(self.path, "w")
        if self.waiting is None:
            fcntl.flock(self.fh, fcntl.LOCK_EX)
            return self
        try:
            fcntl.flock(self.fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print(self.waiting, flush=True)
            fcntl.flock(self.fh, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        fcntl.flock(self.fh, fcntl.LOCK_UN)
        self.fh.close()
