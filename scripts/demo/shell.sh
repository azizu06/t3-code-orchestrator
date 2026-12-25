# Sourced by demo.tape: run the real command, then fit its output to the recording.
agent-route() { command agent-route "$@" | python3 scripts/demo/show.py route; }
plan-failover() { command plan-failover "$@" | python3 scripts/demo/show.py failover; }
mate-status() { command mate-status "$@" | python3 scripts/demo/show.py status; }
