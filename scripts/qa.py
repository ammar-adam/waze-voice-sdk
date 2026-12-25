"""Audition the pack as a navigation route. Equivalent to: wvs.py qa"""

from __future__ import annotations

import sys

import _bootstrap  # noqa: F401

from waze_voice import cli

if __name__ == "__main__":
    sys.exit(cli.main(["qa", *sys.argv[1:]]))
