"""Standalone Windows GUI entrypoint for PyInstaller (`DeadlockCoach.exe`)."""

from __future__ import annotations

import sys

from deadlock.desktop_app import main

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
