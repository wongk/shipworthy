#!/usr/bin/env python3
"""budget-check: the spec's name for scripts/budget.py (see its docstring for usage)."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import budget  # noqa: E402

if __name__ == "__main__":
    sys.exit(budget.main())
