#!/usr/bin/env python3
"""Validate a delivery artifact against its schema.

Usage: validate-artifacts.py <state|brief|verdict> <path.json>
Exit 0 valid (drift is reported, not failed); 1 invalid; 2 unreadable.
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from schemas import KINDS, validate  # noqa: E402


def main():
    if len(sys.argv) != 3 or sys.argv[1] not in KINDS:
        print(__doc__.strip(), file=sys.stderr)
        return 2
    kind, path = sys.argv[1], sys.argv[2]
    try:
        with open(path) as fh:
            doc = json.load(fh)
    except (OSError, ValueError) as e:
        print(f"UNREADABLE {path}: {e}")
        return 2
    errors, drift = validate(kind, doc)
    for d in drift:
        print(f"DRIFT {d}")
    for e in errors:
        print(f"ERROR {e}")
    print(f"{'VALID' if not errors else 'INVALID'} {kind} {path}")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
