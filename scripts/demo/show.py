#!/usr/bin/env python3
"""Fit real agent-route output into the README terminal recording.

Reads agent-route output on stdin and prints a narrower view of the same values.
"""
import re
import sys


def route(text):
    for line in text.splitlines():
        match = re.match(r"(\d) (\S+) (\S+) .*left=(\d+)%", line)
        if match:
            rank, name, model, left = match.groups()
            print(f"{rank}  {name:8}{model:21}{left:>3}% left")
        elif line.startswith("tier="):
            print(line)


if __name__ == "__main__":
    if sys.argv[1] != "route":
        sys.exit(f"unknown view: {sys.argv[1]}")
    route(sys.stdin.read())
