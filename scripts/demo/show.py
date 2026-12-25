#!/usr/bin/env python3
"""Fit real command output into the README recording.

Reads a command's output on stdin and prints a shorter, narrower view of it. Every
value comes from that output.
"""
import json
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


def failover(text):
    for line in text.splitlines():
        match = re.match(r"\[plan-failover\] (\S+) \S+?/(\S+) -> (\S+?)/(\S+)\. (\d+)% left", line)
        if match:
            role, old, provider, model, left = match.groups()
            print(f"{role:10}{old}, {left}% left")
            print(f"       -> {provider.removeprefix('acpRegistry_')}, {model}")
        elif ": " in line:
            role, rest = line.split(": ", 1)
            print(f"{role:10}{rest}")


def status(text):
    data = json.loads(text)
    print(f"{'role':10}{'model':23}latest")
    for role, row in data["roles"].items():
        print(f"{role:10}{row['model']:23}{row['latest']}")
    print(f"alerts: {', '.join(data['alerts']) or 'none'}")


if __name__ == "__main__":
    {"route": route, "failover": failover, "status": status}[sys.argv[1]](sys.stdin.read())
