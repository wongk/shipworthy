#!/usr/bin/env python3
"""One context pack per unit (context_pack.py, which unit-run.py imports).

Usage:
  context-pack.py --task-dir DIR --unit U [--force]    write units/<U>/context-pack.{md,json}; print the .md path
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from context_pack import ensure, main  # noqa: E402,F401  ensure: for a caller that loads this file

if __name__ == "__main__":
    sys.exit(main())
