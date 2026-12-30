"""Module entrypoint for `python -m deadlock`."""

from __future__ import annotations

import sys

from deadlock.cli import main

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
