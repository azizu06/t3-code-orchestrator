#!/usr/bin/env python3
"""Build a throwaway HOME with invented data for the README demo.

The commands in the recording are the real ones. Only their outside inputs are
stand-ins: an invented quota-axi script and an invented local task ledger.
"""
import json
from pathlib import Path
import shutil
import sys

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "src"))

from t3_orchestrator.ledger import TaskLedger  # noqa: E402
from t3_orchestrator.protocol import build_envelope  # noqa: E402

QUOTA = r'''#!/usr/bin/env python3
import json, time
now = time.time()
iso = lambda t: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))
providers = []
for name, scope, percent, priority, hours in (
    ("claude", "all_models", 6, 20, 3), ("devin", "included_quota", 88, 90, 60),
    ("codex", "all_models", 71, 70, 40), ("agy", "gemini", 64, 40, 20), ("grok", "all_products", 92, 30, 90),
):
    scopes = [scope] + (["all_models"] if name == "agy" else [])
    providers.append({
        "provider": name,
        "state": {"status": "fresh", "refreshedAt": iso(now)},
        "quotaSemantics": {"effectiveAvailability": [{
            "scope": each, "status": "known", "effectivePercentRemaining": percent,
            "selection": {"spendPriority": priority}, "limitingWindowIds": ["w"], "boundedBy": ["w"],
        } for each in scopes]},
        "windows": [{"id": "w", "percentRemaining": percent, "resetsAt": iso(now + hours * 3600)}],
    })
print(json.dumps({"generatedAt": iso(now), "providers": providers}))
'''


def executable(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(0o755)


def main(home):
    home = Path(home)
    config = home / ".config/t3-orchestrator"
    shutil.copytree(REPO / "examples/config", config, dirs_exist_ok=True)
    executable(home / "bin/quota-axi", QUOTA)

    ledger = TaskLedger(home / ".local/state/t3-orchestrator/mate-audit")
    ledger.create_task(
        task_id="checkout-bug",
        owner_role="crew-checkout",
        parent_role="backend",
        level="crew-mate",
        contract={
            "goal": "Fix retry backoff on checkout webhook",
            "done_when": [{"kind": "command", "value": "pytest tests/test_checkout.py"}],
            "allowed_scope": ["src/checkout.py", "tests/"],
            "effects": "local",
            "delivery": "pr",
            "retry_limit": 2,
        },
    )
    ledger.bind_thread("checkout-bug", thread_id="mcp:demo-t1", provider_instance="codex", model="gpt-6.2-sol")
    ledger.record_envelope(
        build_envelope(
            sender="backend", target="crew-checkout", sender_level=1, target_level=2,
            kind="TASK", task_id="checkout-bug", body="Fix retry backoff",
        )
    )
    ledger.record_envelope(
        build_envelope(
            sender="crew-checkout", target="backend", sender_level=2, target_level=1,
            kind="ACK", task_id="checkout-bug", body="Started",
        )
    )

    ledger.create_task(
        task_id="billing-export",
        owner_role="crew-billing",
        parent_role="ops",
        level="crew-mate",
        contract={
            "goal": "Approve S3 export bucket name",
            "done_when": [{"kind": "assertion", "value": "Bucket confirmed"}],
            "allowed_scope": ["infra/"],
            "effects": "external",
            "delivery": "report",
            "retry_limit": 1,
        },
    )
    ledger.record_envelope(
        build_envelope(
            sender="ops", target="crew-billing", sender_level=1, target_level=2,
            kind="TASK", task_id="billing-export", body="Check bucket name",
        )
    )
    ledger.record_envelope(
        build_envelope(
            sender="crew-billing", target="ops", sender_level=2, target_level=1,
            kind="ASK", task_id="billing-export", body="Use prod-archive-2026?",
        )
    )


if __name__ == "__main__":
    main(sys.argv[1])
