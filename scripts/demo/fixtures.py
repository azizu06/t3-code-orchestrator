#!/usr/bin/env python3
"""Build a throwaway HOME with invented data for the README demo.

The commands in the recording are the real ones. Only their two outside inputs are
stand-ins: a quota-axi that prints invented plan levels, and a T3 app bundle that
answers thread reads with invented threads.
"""
import json
from pathlib import Path
import shutil
import sqlite3
import sys

REPO = Path(__file__).resolve().parents[2]
ROLES = {
    "hub": "mcp:00000000-0000-4000-8000-000000000001",
    "backend": "mcp:launch:" + "1" * 64,
    "frontend": "mcp:launch:" + "2" * 64,
    "ops": "mcp:launch:" + "3" * 64,
}
SELECTIONS = {
    "hub": ("claudeAgent", "claude-opus-5-6", {"effort": "medium"}),
    "backend": ("claudeAgent", "claude-sonnet-5-6", {"effort": "medium"}),
    "frontend": ("codex", "gpt-6.2-sol", {"reasoningEffort": "medium", "serviceTier": "default"}),
    "ops": ("acpRegistry_devin", "claude-opus-5-6-medium", {"thought_level": "medium", "speed": "standard"}),
}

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

T3 = r'''#!/usr/bin/env python3
import json, sys
from pathlib import Path
request = json.load(sys.stdin)
threads = json.loads((Path(__file__).parent / "threads.json").read_text())
if request["operation"] == "catalog":
    print(json.dumps({"allowed": [True] * len(request["targets"])}))
elif request["operation"] == "read":
    print(json.dumps(threads[request["threadId"]]))
else:
    sys.exit("the demo stand-in only reads")
'''

SCHEMA = """
CREATE TABLE orchestration_v2_projection_threads(thread_id TEXT, title TEXT, project_id TEXT,
    provider_instance_id TEXT, active_provider_thread_id TEXT, payload_json TEXT, created_at TEXT,
    archived_at TEXT, deleted_at TEXT);
CREATE TABLE orchestration_v2_projection_provider_threads(thread_id TEXT, provider_thread_id TEXT,
    driver TEXT, status TEXT, payload_json TEXT);
CREATE TABLE orchestration_v2_projection_runs(thread_id TEXT, run_id TEXT, ordinal INTEGER, status TEXT,
    provider_instance_id TEXT, requested_at TEXT, payload_json TEXT);
CREATE TABLE orchestration_v2_projection_run_attempts(thread_id TEXT, run_id TEXT,
    attempt_ordinal INTEGER, status TEXT);
CREATE TABLE orchestration_v2_projection_runtime_requests(thread_id TEXT, status TEXT);
CREATE TABLE orchestration_v2_projection_subagents(thread_id TEXT, child_thread_id TEXT, subagent_id TEXT,
    provider_instance_id TEXT, status TEXT, completion_delivery_state TEXT, origin TEXT, started_at TEXT,
    completed_at TEXT, updated_at TEXT, payload_json TEXT);
CREATE TABLE orchestration_v2_projection_messages(thread_id TEXT, message_id TEXT, run_id TEXT, role TEXT,
    streaming INTEGER, created_at TEXT, payload_json TEXT);
CREATE TABLE scheduled_tasks(thread_id TEXT, project_id TEXT, title TEXT, thread_mode TEXT);
"""


def executable(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(0o755)


def main(home):
    home = Path(home)
    config = home / ".config/t3-orchestrator"
    shutil.copytree(REPO / "examples/config", config, dirs_exist_ok=True)
    executable(home / "bin/quota-axi", QUOTA)
    app = home / "T3Demo.app/Contents/MacOS"
    executable(app / "T3Demo", T3)

    hierarchy = json.loads((config / "hierarchy.json").read_text())
    database = home / ".t3/userdata/statev2.sqlite"
    database.parent.mkdir(parents=True, exist_ok=True)
    database.unlink(missing_ok=True)
    db = sqlite3.connect(database)
    db.executescript(SCHEMA)
    threads = {}
    for role, ident in ROLES.items():
        instance, model, options = SELECTIONS[role]
        selection = {"instanceId": instance, "model": model,
                     "options": [{"id": k, "value": v} for k, v in options.items()]}
        db.execute("INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?,?,?,?)",
                   (ident, role, "demo", instance, None,
                    json.dumps({"modelSelection": selection, "group": {"id": hierarchy["group"]["id"]}}),
                    "2026-01-01T00:00:00Z", None, None))
        db.execute("INSERT INTO orchestration_v2_projection_runs VALUES (?,?,?,?,?,?,?)",
                   (ident, "run-1", 1, "completed", instance, "2026-01-01T00:00:00Z", "{}"))
        threads[ident] = {
            "thread": {"status": "completed", "activeRunId": None, "latestRunId": "run-1",
                       "pendingRequestCount": 0, "pendingBackgroundTasks": []},
            "selection": selection,
            "latestRun": {"runId": "run-1", "status": "completed", "providerInstanceId": instance},
            "goalStatus": None,
            "error": "",
        }
    db.commit()
    db.close()
    (app / "threads.json").write_text(json.dumps(threads))


if __name__ == "__main__":
    main(sys.argv[1])
