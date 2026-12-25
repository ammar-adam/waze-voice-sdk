"""Build an uploadable Waze voice pack. Equivalent to: wvs.py export"""

from __future__ import annotations

import sys

import _bootstrap  # noqa: F401

from waze_voice import cli

if __name__ == "__main__":
    sys.exit(cli.main(["export", *sys.argv[1:]]))
