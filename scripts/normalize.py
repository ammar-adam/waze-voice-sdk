"""Loudness-normalize clips into audio/master. Equivalent to: wvs.py normalize"""

from __future__ import annotations

import sys

import _bootstrap  # noqa: F401

from waze_voice import cli

if __name__ == "__main__":
    sys.exit(cli.main(["normalize", *sys.argv[1:]]))
