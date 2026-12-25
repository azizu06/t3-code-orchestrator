# Sourced by demo.tape: run real commands, narrowing agent-route output to fit.
agent-route() { command agent-route "$@" | python3 scripts/demo/show.py route; }
