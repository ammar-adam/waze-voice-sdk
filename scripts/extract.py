"""Extract phrase clips from source media. Equivalent to: wvs.py extract"""

from __future__ import annotations

import sys

import _bootstrap  # noqa: F401

from waze_voice import cli

if __name__ == "__main__":
    sys.exit(cli.main(["extract", *sys.argv[1:]]))
