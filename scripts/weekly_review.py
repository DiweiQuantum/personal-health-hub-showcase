#!/usr/bin/env python3
"""Wrapper for app.cli.weekly_review (see its docstring)."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from app.cli.weekly_review import main, run  # noqa: E402,F401

if __name__ == "__main__":
    sys.exit(main())
