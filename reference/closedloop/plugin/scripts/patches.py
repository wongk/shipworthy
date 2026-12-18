"""Is a rebased branch the same change it was? Used to carry a review over a clean rebase."""
import subprocess


def change_id(wt, base, commit):
    """A patch id of `base...commit` with no context lines: line numbers and the lines around each hunk do not
    count, so a rebase onto a moved main keeps it while any change to what the branch adds or removes does not."""
    diff = subprocess.run(["git", "-C", wt, "diff", "-U0", "--no-color", "--no-ext-diff", f"{base}...{commit}"],
                          capture_output=True, check=True).stdout
    out = subprocess.run(["git", "-C", wt, "patch-id", "--stable"], input=diff, capture_output=True,
                         check=True).stdout.split()
    return out[0].decode() if out else ""


def same_change(wt, old_base, old_commit, new_base, new_commit):
    try:
        a, b = change_id(wt, old_base, old_commit), change_id(wt, new_base, new_commit)
    except subprocess.CalledProcessError:
        return False
    return bool(a) and a == b
