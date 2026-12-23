#!/usr/bin/env python3
"""PreToolUse guard: no push from a unit worktree before the unit is cleared to merge (scripts/push_guard.py)."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # python3 -I leaves it off sys.path
from push_guard import main  # noqa: E402

if __name__ == "__main__":
    main()
