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
import sys

SCRIPTS = os.path.dirname(os.path.abspath(__file__))
PLUGIN = os.path.dirname(SCRIPTS)
PARAMS = os.path.join(PLUGIN, "config", "params.json")
GATES = os.path.join(PLUGIN, "config", "gates.json")
SHA_MIN = 7


def same_sha(a, b):
    """True when two commit ids name the same commit: one is a prefix of the other, case folded, at least SHA_MIN
    characters long."""
    a, b = (a or "").lower(), (b or "").lower()
    return min(len(a), len(b)) >= SHA_MIN and (a.startswith(b) or b.startswith(a))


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
