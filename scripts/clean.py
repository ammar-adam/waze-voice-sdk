"""Isolate the vocal in extracted clips. Equivalent to: wvs.py clean"""

from __future__ import annotations

import sys

import _bootstrap  # noqa: F401

from waze_voice import cli

if __name__ == "__main__":
    sys.exit(cli.main(["clean", *sys.argv[1:]]))
