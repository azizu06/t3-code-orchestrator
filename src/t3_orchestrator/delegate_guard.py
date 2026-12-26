"""Local routing guard for identifiable T3 delegate_task pre-tool events."""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time

from t3_orchestrator import hub_guard, plan_failover
from t3_orchestrator.config import config_dir, state_dir, t3_db_path
from t3_orchestrator.hub_guard import object_arg
from t3_orchestrator.provider_cli import quota_command
from t3_orchestrator.shell_scan import shell_commands

SERVER = r"t3(?:[-_]code(?:_direct)?)?"
DIRECT = re.compile(rf"mcp__{SERVER}__(delegate_task|tool_call)")
THREAD_SEND = re.compile(rf"(?:mcp__{SERVER}__|MCP:)?t3_thread_send")
TERMINAL = {"Bash", "Shell", "exec", "exec_command"}
PROVIDERS = {
    "claudeAgent": ("claudeAgent", "claude", "effort"),
    "codex": ("codex", "codex", "reasoningEffort"),
    "acpRegistry_devin": ("acpRegistry", "devin", "thought_level"),
    "antigravity": ("antigravity", "agy", "thought_level"),
    "cursor": ("cursor", "grok", "reasoning_effort"),
}
UNAMBIGUOUS_DRIVERS = {
    driver: provider for provider, (driver, _, _) in PROVIDERS.items() if driver != "acpRegistry"
}
EFFORT = {"low", "medium", "high", "xhigh", "max", "ultra", "ultrathink", "persistent"}
ROUTE = re.compile(r"ROUTE v1 harness=(claude|codex) [^\n]*? -> model=(\S+) effort=(\S+)")
PIN = re.compile(r"T3-PIN provider=([\w.-]+)(?: model=([\w./-]+))?(?: effort=([\w-]+))?")
DEFAULT_POLICY = {
    "floors": {"grok": 40, "claude": 20},
    "excluded_native_models": {"claudeAgent": ["fable"]},
    "min_runway_seconds": 900,
    "hub_budget": {"warn": 5, "block": 12},
    "max_sleep_seconds": 600,
}


def guard_config_dir() -> Path:
    return config_dir() / "delegate-guard"


def guard_state_dir() -> Path:
    return state_dir() / "t3-delegate-guard"


def load_policy() -> dict:
    path = config_dir() / "delegate-guard.json"
    if not path.is_file():
        return dict(DEFAULT_POLICY)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {**DEFAULT_POLICY, **data}
    except (OSError, ValueError):
        pass
    return dict(DEFAULT_POLICY)


@dataclass(frozen=True)
class Call:
    args: dict
    surface: str
    certain: bool


def wrapped(args, surface, certain):
    if (args.get("name") or args.get("tool_name")) != "delegate_task":
        return None
    parsed = object_arg(args.get("arguments"))
    return Call(parsed if parsed is not None else {}, surface, certain and parsed is not None)


def identify(event, scanner=shell_commands):
    tool = event.get("tool_name", event.get("toolName"))
    if not isinstance(tool, str):
        return None
    raw_args = event.get("tool_input", event.get("toolInput"))
    args = object_arg(raw_args)
    direct = DIRECT.fullmatch(tool)
    if direct:
        if direct[1] == "delegate_task":
            return Call(args or {}, "direct", args is not None)
        return wrapped(args or {}, "t3-wrapper", True)
    if tool == "mcp_call_tool" and args and re.fullmatch(SERVER, str(args.get("server_name", ""))):
        function = args.get("tool_name")
        parsed = object_arg(args.get("arguments"))
        if function == "delegate_task":
            return Call(parsed or {}, "devin-mcp", parsed is not None)
        if function == "tool_call":
            return wrapped(parsed or {}, "devin-wrapper", True)
    if tool in {"MCP:delegate_task", "mcp__cursor__delegate_task"}:
        return Call(args or {}, "cursor-unqualified", False)
    if tool in {"MCP:tool_call", "mcp__cursor__tool_call"}:
        return wrapped(args or {}, "cursor-unqualified", False)
    if tool in TERMINAL:
        return next(shell_calls(args, scanner), None)
    return None


def shell_calls(args, scanner=shell_commands):
    command = (args or {}).get("command") or (args or {}).get("cmd")
    if not isinstance(command, str) or "acp-mcp-call" not in command:
        return
    for executable, words, _ in scanner(command):
        if executable == "acp-mcp-call":
            invocation = words
        elif executable in {"$T3_ACP_MCP_NODE", "${T3_ACP_MCP_NODE}", "t3"} or re.fullmatch(
            r"T3 Code(?: \([A-Za-z]+\))?", executable
        ):
            if words and (
                words[0]
                in {
                    "$T3_ACP_MCP_ENTRYPOINT",
                    "${T3_ACP_MCP_ENTRYPOINT}",
                    "${T3_ACP_MCP_ENTRYPOINT:+$T3_ACP_MCP_ENTRYPOINT}",
                }
                or (words[0].endswith("/bin.mjs") and executable.startswith("T3 Code"))
            ):
                words = words[1:]
            if not words or words[0] != "acp-mcp-call":
                continue
            invocation = words[1:]
        else:
            continue
        if not invocation:
            continue
        parsed = object_arg(invocation[1]) if len(invocation) >= 2 else None
        literal = parsed is not None and all(
            re.fullmatch(r"(?:[0-9]*[<>]|&>)\S+", token) for token in invocation[2:]
        )
        if invocation[0] == "delegate_task":
            yield Call(parsed or {}, "t3-cli", literal)
        if invocation[0] == "tool_call":
            found = wrapped(parsed or {}, "t3-cli-wrapper", literal)
            if found:
                yield found


def option_map(value):
    if value is None or value == []:
        return {}
    if isinstance(value, list):
        if any(
            not isinstance(row, dict)
            or not isinstance(row.get("id"), str)
            or not row["id"]
            or "value" not in row
            for row in value
        ):
            return None
        pairs = {row["id"]: row["value"] for row in value}
        return pairs if len(pairs) == len(value) else None
    return object_arg(value)


def target_findings(args, policy=None):
    """Check contract fields and explicit pins without inferring approval from task text."""
    policy = load_policy() if policy is None else policy
    target = args.get("target")
    if target is None:
        target = {}
    elif (target := object_arg(target)) is None:
        return None, ["target must be an object"], []
    blocking, notes = [], []
    for field in ("providerInstanceId", "driverKind", "model"):
        if field in target and (not isinstance(target[field], str) or not target[field].strip()):
            blocking.append(f"target.{field} must be a nonempty string")
    options = option_map(target.get("options"))
    if options is None:
        return None, blocking + ["target.options must be an object or a list of option pairs"], notes
    if blocking:
        return None, blocking, notes
    provider, driver, model = (target.get(k) for k in ("providerInstanceId", "driverKind", "model"))
    if provider in PROVIDERS and driver and driver != PROVIDERS[provider][0]:
        blocking.append("providerInstanceId and driverKind name different T3 targets")
    known = (
        provider
        if provider in PROVIDERS
        else UNAMBIGUOUS_DRIVERS.get(driver)
        if not provider
        else None
    )
    effort_key = PROVIDERS[known][2] if known else None
    if known and model:
        if (known == "claudeAgent" and model.startswith(("gpt-", "gemini-", "grok-"))) or (
            known == "codex" and model.startswith(("claude-", "gemini-", "grok-"))
        ):
            blocking.append("the pinned model family does not belong to the pinned native provider")
        excluded = (policy.get("excluded_native_models") or {}).get(known, [])
        if any(sub.lower() in model.lower() for sub in excluded):
            blocking.append(f"native {known} model {model!r} is excluded by local plan policy")
        if effort_key in options and (
            not isinstance(options[effort_key], str) or options[effort_key] not in EFFORT
        ):
            notes.append("check the model's effort option with orchestrator_capabilities")
    if (
        options.get("fastMode") is True
        or options.get("speed") in ("fast", "ultrafast")
        or options.get("serviceTier") == "priority"
    ):
        notes.append("the target explicitly requests a fast or priority option; confirm the authorized usage tier")
    task = args.get("task")
    first = task.lstrip().split("\n", 1)[0].strip() if isinstance(task, str) else ""
    pin = PIN.fullmatch(first)
    if pin:
        pinned_provider, pinned_model, pinned_effort = pin.groups()
        if (
            (provider or known) != pinned_provider
            or (pinned_model and pinned_model != model)
            or (pinned_effort and effort_key and options.get(effort_key) != pinned_effort)
        ):
            blocking.append("T3-PIN disagrees with target; keep the pin or return to the requester")
        if pinned_effort and not effort_key:
            notes.append("check the custom provider's pinned effort in T3's catalog")
    elif first.startswith("T3-PIN "):
        notes.append("unrecognized T3-PIN line; retain the requested target and verify it manually")
    route = ROUTE.fullmatch(first)
    if route and known in {"claudeAgent", "codex"} and model:
        harness, routed_model, routed_effort = route.groups()
        model_matches = routed_model == model or (
            known == "claudeAgent"
            and routed_model in {"sonnet", "opus", "haiku"}
            and model.startswith(f"claude-{routed_model}-")
        )
        if (
            harness != PROVIDERS[known][1]
            or not model_matches
            or (effort_key in options and options[effort_key] != routed_effort)
        ):
            notes.append("the native ROUTE line differs from this T3 target; verify the tier and preserve explicit pins")
    if not known or not model:
        notes.append("target inherits or uses a custom instance; verify its actual model and plan with T3")
        return None, blocking, notes
    return (known, model), blocking, notes


def quota_findings(target, policy=None):
    """Use only a fresh, identifiable included-plan reading; timeout is advisory."""
    policy = load_policy() if policy is None else policy
    provider, model = target
    lane = PROVIDERS[provider][1]
    try:
        binary, env = quota_command()
        if not binary:
            raise RuntimeError("quota-axi unavailable")
        reply = subprocess.run(
            [binary, "--json", "--provider", lane, "--no-credential-refresh", "--max-age", "2m"],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=2,
            text=True,
            check=True,
        )
        value = plan_failover.quotas(
            plan_failover.parse_result(reply),
            time.time(),
            selection={"instanceId": provider, "model": model},
        )[lane]
    except (OSError, ValueError, TypeError, KeyError, RuntimeError, subprocess.SubprocessError):
        return [], ["quota evidence unavailable; refresh quota before this dispatch"]
    if value.signed_out:
        return [], ["the local quota reader reports signed out; verify the T3 instance's login"]
    if value.percent is None:
        return [], ["included quota is unknown or stale; verify it before dispatch"]
    if value.percent <= 0 or value.hard_exhaustion:
        return ["fresh quota evidence shows the pinned plan's included allowance is exhausted"], []
    floors = policy.get("floors") or {}
    if lane in floors and isinstance(floors[lane], (int, float)):
        floor = floors[lane]
        breached = value.percent < floor if lane == "claude" else value.percent <= floor
        if breached:
            return [f"the pinned {lane} plan is below its configured {floor}% floor"], []
    min_runway = policy.get("min_runway_seconds", 900)
    if value.runway is not None and value.runway < min_runway:
        return [], ["the plan is forecast to run out within 15 minutes; check the task's expected runway"]
    return [], []


def evaluate(call, caller, quota=quota_findings, advisory=False, policy=None):
    target, blocks, notes = target_findings(call.args, policy=policy)
    if isinstance(caller, str) and caller.startswith("thread:delegated-task:"):
        notes.append("caller is a Crew Mate; the parent owns redispatch unless nested delegation was explicitly authorized")
    elif not caller:
        notes.append("caller lineage is unavailable; verify the parent owns this dispatch")
    requested = (object_arg(call.args.get("target")) or {}).get("environmentId")
    if target and not blocks:
        if requested and requested != os.environ.get("T3CODE_ENVIRONMENT_ID"):
            notes.append("local quota cannot confirm the allowance in an explicitly targeted T3 environment")
        else:
            quota_blocks, quota_notes = quota(target)
            blocks.extend(quota_blocks)
            notes.extend(quota_notes)
    if advisory or not call.certain:
        notes = blocks + notes
        blocks = []
    return blocks, notes


def record(surface, decision):
    """Leave local coverage evidence without copying the task, target, or session identifier."""
    try:
        root = guard_state_dir()
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(root / "events.jsonl", os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        with os.fdopen(fd, "a") as stream:
            stream.write(json.dumps(dict(at=int(time.time()), surface=surface, decision=decision)) + "\n")
    except OSError:
        pass


def compound_quota_advice(_):
    return [], ["check quota separately for each delegate in the compound command"]


def codex_caller(session_id):
    """Resolve a Codex hook session to an advisory app-thread identity."""
    if not isinstance(session_id, str) or not session_id.strip():
        return None
    try:
        uri = t3_db_path().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=0.1)) as db:
            rows = db.execute(
                """
                SELECT t.thread_id
                FROM orchestration_v2_projection_threads AS t
                JOIN orchestration_v2_projection_provider_threads AS p
                  ON p.provider_thread_id = t.active_provider_thread_id
                  AND p.thread_id = t.thread_id
                WHERE t.archived_at IS NULL AND t.deleted_at IS NULL
                  AND p.driver = 'codex' AND p.status IN ('active', 'idle')
                  AND json_extract(p.payload_json, '$.nativeThreadRef.driver') = 'codex'
                  AND json_extract(p.payload_json, '$.nativeThreadRef.nativeId') = ?
                LIMIT 2
            """,
                (session_id,),
            ).fetchall()
    except (OSError, ValueError, sqlite3.Error):
        return None
    return rows[0][0] if len(rows) == 1 else None


def hook(event, scanner=shell_commands, *, codex_session_fallback=True, cfg_dir: Path | None = None):
    try:
        cfg = cfg_dir or guard_config_dir()
        if (cfg / "disabled").exists():
            return None
        name = event.get("tool_name", event.get("toolName"))
        if isinstance(name, str) and name in TERMINAL:
            raw = event.get("tool_input", event.get("toolInput"))
            calls = tuple(shell_calls(object_arg(raw), scanner))
        else:
            call = identify(event, scanner)
            calls = (call,) if call else ()
        if not calls:
            return None
        blocks, notes = [], []
        advisory = (cfg / "advisory").exists()
        caller = os.environ.get("T3CODE_THREAD_ID")
        if not caller and codex_session_fallback:
            caller = codex_caller(event.get("session_id"))
        for call in calls:
            quota = quota_findings if len(calls) == 1 else compound_quota_advice
            denied, advised = evaluate(call, caller, quota=quota, advisory=advisory)
            blocks.extend(denied)
            notes.extend(advised)
    except (OSError, ValueError, TypeError, AttributeError):
        return None
    record(calls[0].surface, "deny" if blocks else "advisory" if notes else "pass")
    blocks, notes = list(dict.fromkeys(blocks)), list(dict.fromkeys(notes))
    prefix = "[T3 delegation routing] "
    output = {"hookEventName": "PreToolUse"}
    if blocks:
        output.update(permissionDecision="deny", permissionDecisionReason=prefix + "; ".join(blocks))
    if notes:
        output["additionalContext"] = prefix + "; ".join(notes)
    return {"hookSpecificOutput": output} if blocks or notes else None


def hub_hook(event, *, codex_session_fallback=False, cfg_dir: Path | None = None):
    """Apply the Hub dispatch and wait rules; unreadable state never blocks a call."""
    try:
        cfg = cfg_dir or guard_config_dir()
        name = event.get("tool_name", event.get("toolName"))
        if (cfg / "disabled").exists() or not isinstance(name, str):
            return None
        caller = os.environ.get("T3CODE_THREAD_ID")
        if not caller and codex_session_fallback:
            caller = codex_caller(event.get("session_id"))
        args = object_arg(event.get("tool_input", event.get("toolInput"))) or {}
        nested = bool(event.get("agent_id"))
        phase = event.get("hook_event_name", "PreToolUse")
        tool, tool_args = hub_guard.unwrap(name, args)
        if THREAD_SEND.fullmatch(tool):
            blocks, notes = hub_guard.check_send(tool_args, caller, phase, event.get("tool_response"), nested=nested)
        elif phase == "PreToolUse":
            blocks, notes = hub_guard.check(name, args, caller, load_policy(), guard_state_dir(), nested=nested)
        else:
            return None
    except (OSError, ValueError, TypeError, KeyError, AttributeError, sqlite3.Error):
        return None
    if not blocks and not notes:
        return None
    if (cfg / "advisory").exists():
        blocks, notes = [], blocks + notes
    record("hub-guard", "deny" if blocks else "advisory")
    output = {"hookEventName": phase}
    if blocks:
        output.update(permissionDecision="deny", permissionDecisionReason="[T3 hub guard] " + "; ".join(blocks))
    else:
        output["additionalContext"] = "[T3 hub guard] " + "; ".join(notes)
    return {"hookSpecificOutput": output}


def hub_override(reason) -> int:
    try:
        state = hub_guard.grant_override(
            reason, load_policy(), guard_state_dir(), os.environ.get("T3CODE_THREAD_ID")
        )
    except (OSError, ValueError, KeyError, sqlite3.Error) as error:
        print(f"override refused: {error}", file=sys.stderr)
        return 1
    print(f"override logged; {state['extra']} extra hands-on calls until the next user message")
    return 0


def main() -> int:
    if sys.argv[1:2] == ["--hub-override"]:
        return hub_override(" ".join(sys.argv[2:]))
    try:
        event = json.load(sys.stdin)
        if not isinstance(event, dict):
            return 0
        codex_mode = "--codex" in sys.argv[1:]
        if "--hub-guard" in sys.argv[1:]:
            result = hub_hook(event, codex_session_fallback=codex_mode)
        else:
            result = hook(event, shell_commands, codex_session_fallback=codex_mode)
        if result:
            print(json.dumps(result))
    except (OSError, ValueError, TypeError, AttributeError):
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
