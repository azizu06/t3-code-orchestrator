"""Route one scoped assignment to a subscription CLI and track its verified receipt."""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import nullcontext
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import time
import uuid

from t3_orchestrator import dispatch_guard as guard
from t3_orchestrator import plan_worker
from t3_orchestrator.config import local_bin_dir, runs_dir, state_dir
from t3_orchestrator.provider_cli import provider_cli, quota_command
from t3_orchestrator.workers import QUOTA_NAMES, TASK, UUID, external_agents, number

HOST_ONLY = {"computer-use", "form-fill", "image-gen"}
HOSTS = {
    "image-generation": "Codex with image generation",
    "image-gen": "Codex with image generation",
    "chrome": "authorized Codex or Claude browser session",
    "computer-use": "authorized Codex or Claude session",
    "form-fill": "authorized Codex or Claude browser session",
    "live-x": "Grok with live search",
    "video-input": "Gemini with video input",
}
PLANS = tuple(QUOTA_NAMES)
READ_ONLY_PROVIDERS = {"codex", "claude"}
API_ENV = {
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_BASE_URL",
    "CLAUDE_CODE_OAUTH_TOKEN",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "GOOGLE_GENAI_API_KEY",
    "XAI_API_KEY",
    "GROK_CODE_XAI_API_KEY",
    "GROK_API_KEY",
}


def bin_dir() -> Path:
    return local_bin_dir()


def plan_state_dir() -> Path:
    return state_dir() / "plan-workers"


def subscription_env():
    excluded = API_ENV | {
        "OPENAI_API_KEY",
        "OPENAI_BASE_URL",
        "CODEX_API_KEY",
        "DEVIN_API_KEY",
        "COGNITION_API_KEY",
        "CLAUDECODE",
    }
    return {k: v for k, v in os.environ.items() if k not in excluded}


def parse_routes(output):
    candidates = []
    for line in output.splitlines():
        match = re.match(r"^\d+ (\w+) (\S+) effort=(\w+) ", line)
        if match and match[1] in PLANS:
            provider, model, effort = match.groups()
            candidates.append(dict(provider=provider, model=model, effort=effort))
    return candidates


def save(path: Path, data):
    path = Path(path)
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as handle:
        json.dump(data, handle)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
        temporary = Path(handle.name)
    temporary.replace(path)


def routes(kind, difficulty):
    env = subscription_env()
    env["PATH"] = quota_command()[1]["PATH"]
    result = subprocess.run(
        [str(bin_dir() / "agent-route"), "--pick", "--kind", kind, "--difficulty", difficulty],
        env=env,
        capture_output=True,
        text=True,
        timeout=40,
        check=True,
    )
    return parse_routes(result.stdout), result.stdout


def usage(raw):
    result = None
    try:
        result = json.loads(raw)
    except ValueError:
        for line in raw.splitlines():
            try:
                row = json.loads(line)
                if row.get("event") == "result":
                    result = row.get("result")
            except (ValueError, AttributeError):
                continue
    if not isinstance(result, dict):
        return {}
    metrics = result.get("usage") or {}
    if not isinstance(metrics, dict):
        return {}
    values = dict(
        tokens=number(metrics.get("total_tokens")),
        input_tokens=number(metrics.get("input_tokens")),
        cached_tokens=number(
            metrics.get("cache_read_tokens", metrics.get("cache_read_input_tokens"))
        ),
        output_tokens=number(metrics.get("output_tokens")),
    )
    cost = result.get("total_cost_usd")
    if type(cost) in (int, float) and 0 <= cost < 100000:
        values["estimated_usd"] = cost
    return values


def gemini_busy() -> bool:
    try:
        return plan_worker.live_agy()
    except (OSError, subprocess.SubprocessError):
        return True


def ready(route, kind) -> bool:
    provider = route["provider"]
    local = bin_dir()
    if kind in HOST_ONLY or not provider_cli(provider, local):
        return False
    if provider == "devin":
        return route["effort"] in ("low", "medium", "high") and route["model"] == "swe-2-1-" + route["effort"]
    if provider in ("grok", "agy") and not os.access(local / "plan-worker", os.X_OK):
        return False
    if provider == "agy":
        pstate = plan_state_dir()
        if (pstate / "agy.stopped").exists() or gemini_busy():
            return False
        try:
            with (pstate / ".agy.lock").open("r") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except FileNotFoundError:
            return True
        except OSError:
            return False
    return True


def reserve(args, candidates, runs_root: Path | None = None):
    root = runs_root or runs_dir()
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (root / ".dispatch.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        now = time.time()
        history = external_agents(root, now)
        active = Counter(r["provider"] for r in history if r["status"] in ("running", "starting"))
        recent = Counter(
            r["provider"]
            for r in history
            if r["parent_thread_id"] == args.thread
            and r["status"] == "completed"
            and 0 <= now - r["started_at"] < 180
        )
        available = [
            r
            for r in candidates
            if not (getattr(args, "files", False) and r["provider"] == "claude")
            and not (getattr(args, "read_only", False) and r["provider"] not in READ_ONLY_PROVIDERS)
            and args.provider in ("auto", r["provider"])
            and not (r["provider"] == "agy" and active["agy"])
            and ready(r, args.kind)
        ]
        if not available:
            return None
        route = min(available, key=lambda r: (active[r["provider"]], recent[r["provider"]]))
        ident = "external-" + uuid.uuid4().hex
        run = root / ident
        run.mkdir(mode=0o700)
        meta = dict(
            id=ident,
            name=args.name,
            parent_thread_id=args.thread,
            **route,
            kind=args.kind,
            difficulty=args.difficulty,
            pid=os.getpid(),
            started_at=time.time(),
            status="starting",
            requested=args.provider,
            ranking=[r["provider"] for r in candidates],
            active=dict(active),
            recent=dict(recent),
        )
        receipt = run / "meta.json"
        save(receipt, meta)
        return meta, receipt


def native_result(folder, name, directory, task, route):
    """Read one finished subscription worker receipt through a pinned directory."""
    root = os.open(folder, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
    try:

        def read(filename):
            fd = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=root)
            with os.fdopen(fd, "rb") as stream:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    raise ValueError("not a worker file")
                return stream.read()

        actual = json.loads(read("meta.json"))
        expected = dict(
            name=name,
            dir=str(Path(directory).resolve()),
            plan=route["provider"],
            model=route["model"],
            effort=route["effort"],
            state="finished",
            task_sha256=hashlib.sha256(task.encode()).hexdigest(),
        )
        if (
            any(actual.get(k) != v for k, v in expected.items())
            or type(actual.get("exit_code")) is not int
            or actual["exit_code"] != 0
            or actual.get("error") is not None
        ):
            raise ValueError("worker receipt mismatch")
        content = read("result.md")
        if not content.strip() or hashlib.sha256(content).hexdigest() != actual.get("result_sha256"):
            raise ValueError("worker result mismatch")
        try:
            log = read("stdout.log")
        except FileNotFoundError:
            log = b""
        return content, usage(log.decode(errors="replace"))
    finally:
        os.close(root)


def dispatch(args, reservation, task):
    meta, receipt = reservation
    run, ident, provider = receipt.parent, meta["id"], meta["provider"]
    output = run / "result.md"
    env = subscription_env()
    env["PLAN_WORKER"] = env["T3_ORCHESTRATOR_SAFE_BROWSER"] = "1"
    task = (
        "Perform only this bounded authorized assignment. Do not start other agents, "
        "send messages, submit forms, spend money, access signed-in browsers, or access credentials. "
        "Respect workspace and approval boundaries. Report actual verification.\n\n" + task
    )
    code = 1
    local = bin_dir()
    try:
        meta["status"] = "running"
        save(receipt, meta)
        executable = provider_cli(provider, local)
        if not executable:
            raise FileNotFoundError(provider)
        if provider == "devin":
            with tempfile.TemporaryDirectory(dir=run) as prompts:
                prompt = Path(prompts) / "task.md"
                prompt.write_text(task)
                command = [
                    executable,
                    "--model",
                    meta["model"],
                    "--permission-mode",
                    "normal",
                    "--respect-workspace-trust",
                    "true",
                    "--prompt-file",
                    str(prompt),
                    "--print",
                ]
                completed = subprocess.run(
                    command,
                    cwd=args.directory,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    text=True,
                    capture_output=True,
                    timeout=args.timeout,
                )
            code = completed.returncode
            if not code:
                output.write_text(completed.stdout)
            elif "trust" in completed.stderr.lower():
                meta["reason"] = "workspace trust required"
        elif provider == "codex":
            command = [
                executable,
                "exec",
                "--ephemeral",
                "--no-subagents",
                "--sandbox",
                "read-only",
                "--model",
                meta["model"],
                "-c",
                f'model_reasoning_effort="{meta["effort"]}"',
                "--skip-git-repo-check",
                "-o",
                str(output),
                "-",
            ]
            completed = subprocess.run(
                command,
                cwd=args.directory,
                env=env,
                input=task,
                text=True,
                capture_output=True,
                timeout=args.timeout,
            )
            code = completed.returncode
        elif provider in ("agy", "grok"):
            worker_name = "hub-run" + ident[-20:] + "-task"
            command = [
                str(local / "plan-worker"),
                "--plan",
                provider,
                "--name",
                worker_name,
                "--kind",
                args.kind,
                "--difficulty",
                args.difficulty,
                "--dir",
                args.directory,
                "--timeout",
                str(args.timeout),
            ]
            completed = subprocess.run(
                command,
                env=env,
                input=task,
                text=True,
                capture_output=True,
                timeout=args.timeout + 90,
            )
            code = completed.returncode
            matches = list(plan_state_dir().glob("????????-" + worker_name))
            if not code and len(matches) == 1:
                content, stats = native_result(matches[0], worker_name, args.directory, task, meta)
                meta.update(stats)
                with output.open("xb") as stream:
                    stream.write(content)
            else:
                code = code or 1
            if (
                not matches
                and code == 1
                and provider == "agy"
                and not completed.stdout.strip()
                and completed.stderr.strip()
                == "plan-worker: no plan took the job. agy: another Gemini worker is running"
            ):
                meta["not_started"] = True
            if code and not output.exists():
                diagnostic = next(
                    (
                        line[:500]
                        for line in completed.stderr.splitlines()
                        if line.startswith("plan-worker:")
                    ),
                    "",
                )
                (run / "result.md").write_text(
                    (
                        diagnostic
                        or "Provider did not accept or complete the task. Check the current plan-worker routing and subscription status."
                    )
                    + "\n"
                )
        elif provider == "claude":
            command = [
                executable,
                "--print",
                "--output-format",
                "json",
                "--model",
                meta["model"],
                "--effort",
                meta["effort"],
                "--permission-mode",
                "plan",
                "--no-session-persistence",
                "--strict-mcp-config",
                "--tools",
                "",
            ]
            completed = subprocess.run(
                command,
                cwd=args.directory,
                env=env,
                input=task,
                text=True,
                capture_output=True,
                timeout=args.timeout,
            )
            code = completed.returncode
            try:
                result = json.loads(completed.stdout)
                meta.update(usage(completed.stdout))
                model_usage = result.get("modelUsage", {})
                if isinstance(model_usage, dict) and len(model_usage) == 1:
                    meta["model"] = next(iter(model_usage))
                code = code or int(bool(result.get("is_error")))
                output.write_text(str(result.get("result") or ""))
            except ValueError:
                code = code or 1
                (run / "result.md").write_text("Claude did not return a readable result.\n")
        if not code:
            value = output.read_bytes() if not output.is_symlink() and output.is_file() else b""
            answer = value.decode().strip()
            if not answer:
                code, meta["reason"] = 1, "empty result"
            elif args.expect is not None and answer != args.expect:
                code, meta["reason"] = 1, "result mismatch"
            else:
                meta["result_sha256"] = hashlib.sha256(value).hexdigest()
                if args.expect is not None:
                    meta["verified"] = True
    except (subprocess.TimeoutExpired, OSError, ValueError, AttributeError, TypeError) as error:
        code, meta["reason"] = 1, type(error).__name__
    finally:
        if code and not os.path.lexists(output):
            output.write_text(meta.get("reason", "Provider CLI failed") + "\n")
        meta.update(status="completed" if code == 0 else "interrupted", ended_at=time.time(), exit_code=code)
        save(receipt, meta)
    return code


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kind", required=True)
    parser.add_argument("--difficulty", choices=("easy", "medium", "hard", "top"), required=True)
    parser.add_argument("--rank", action="store_true")
    parser.add_argument(
        "--requires",
        action="append",
        default=[],
        help="Required tool, e.g. chrome, mcp:mail, image-generation",
    )
    parser.add_argument("--provider", choices=("auto", *PLANS), default="auto")
    parser.add_argument("--thread", default=os.environ.get("CODEX_THREAD_ID"))
    parser.add_argument("--expect", help="Exact non-sensitive test answer; mismatch fails the run")
    parser.add_argument("--name")
    parser.add_argument("--directory", default=os.getcwd())
    parser.add_argument("--timeout", type=int, default=180)
    parser.add_argument("--resource", help="Exclusive resource shared by all local batches")
    parser.add_argument("--files", action="store_true", help="Require a CLI with file access")
    parser.add_argument(
        "--read-only",
        action="store_true",
        help="Restrict dispatch to providers whose CLI enforces read-only execution",
    )
    parser.add_argument(
        "--request-id",
        help="Stable per-task key. Reuse returns verified result or holds ambiguous work.",
    )
    args = parser.parse_args(argv)
    args.thread = guard.parent(args.thread)
    if args.resource is not None and (not args.request_id or not TASK.fullmatch(args.resource)):
        parser.error("resource requires a request id and a resource slug")
    if args.request_id is not None and not TASK.fullmatch(args.request_id):
        parser.error("invalid request id")
    needed = set(args.requires) - {"text"}
    if args.kind in HOST_ONLY:
        needed.add(args.kind)
    if needed:
        for requirement in sorted(needed):
            print("host required:", HOSTS.get(requirement, "session with the verified connector or plugin"))
        return 0 if args.rank else 3
    if not args.rank:
        if (
            not args.thread
            or not UUID.fullmatch(args.thread)
            or not args.name
            or not TASK.fullmatch(args.name)
            or not Path(args.directory).is_dir()
            or not 1 <= args.timeout <= 3600
        ):
            parser.error("a valid parent thread, task name, existing working directory and bounded timeout are required")
        if os.environ.get("PLAN_WORKER") == "1":
            parser.error("nested delegation is disabled")
        task = sys.stdin.read()
        if not task.strip():
            parser.error("provide the scoped task on stdin")
    if args.rank:
        try:
            candidates, raw = routes(args.kind, args.difficulty)
        except (OSError, subprocess.SubprocessError):
            return 2
        print(raw.strip())
        print(
            "Local CLI candidates:",
            ", ".join(r["provider"] for r in candidates if ready(r, args.kind)) or "none",
        )
        if re.search(r"(?m)^\d+ devin_claude ", raw):
            print("devin_claude requires T3 delegate_task and shares the Devin plan.")
        return 0
    runs_root = runs_dir()
    signature = guard.signature_for(
        args.thread,
        args.directory,
        args.kind,
        args.difficulty,
        args.provider,
        args.expect,
        args.files,
        args.resource,
        task,
        read_only=args.read_only,
    )
    key = guard.digest([args.thread, args.request_id or signature])
    claims = runs_root / ".claims"
    live = guard.digest(["live", args.thread, str(Path(args.directory).resolve()), task.strip()])
    lease = guard.claim(claims, guard.digest(["resource", args.resource])) if args.resource else nullcontext()
    with guard.claim(claims, live) as active, guard.claim(claims, key) as path, lease as resource:
        if args.resource and resource is None:
            print("Resource in use. No dispatch.", file=sys.stderr)
            return 4
        if active is None or path is None:
            print("Identical assignment in flight. No dispatch.", file=sys.stderr)
            return 4
        if args.request_id and path.exists():
            try:
                cached = guard.replay(
                    path,
                    signature,
                    runs_root,
                    name=args.name,
                    thread=args.thread,
                    expect=args.expect,
                )
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                cached = None
            if cached:
                if resource and resource.exists() and resource.read_text().strip() == json.dumps(key):
                    resource.unlink()
                print(json.dumps(cached))
                return 0
            print("Request changed, interrupted or unverified. Reconcile before retry.", file=sys.stderr)
            return 4
        if resource and resource.exists() and guard.completed_owner(resource, runs_root):
            resource.unlink()
        if resource and resource.exists():
            print("Unresolved resource claim. Reconcile first.", file=sys.stderr)
            return 4
        try:
            candidates, raw = routes(args.kind, args.difficulty)
        except (OSError, subprocess.SubprocessError):
            print("Router unavailable; no provider dispatched.", file=sys.stderr)
            return 2
        if resource:
            save(resource, key)
        code = run_claimed(args, candidates, raw, task, signature, path, runs_root)
        if resource and (code == 0 or not path.exists()):
            resource.unlink()
        return code


def run_claimed(args, candidates, raw, task, signature, path, runs_root: Path | None = None):
    runs_root = runs_root or runs_dir()
    reservation = reserve(args, candidates, runs_root=runs_root)
    if not reservation:
        if args.provider in PLANS:
            ident = "external-" + uuid.uuid4().hex
            run = runs_root / ident
            run.mkdir(parents=True, mode=0o700)
            now = time.time()
            save(
                run / "meta.json",
                dict(
                    id=ident,
                    name=args.name,
                    parent_thread_id=args.thread,
                    provider=args.provider,
                    model=None,
                    effort=None,
                    status="blocked",
                    started_at=now,
                    ended_at=now,
                ),
            )
            (run / "result.md").write_text(
                "The subscription router found no eligible requested provider. No model call was made.\n"
            )
        print(raw.strip())
        print("No eligible requested provider; nothing dispatched.", file=sys.stderr)
        return 3
    meta, receipt = reservation
    meta["signature"] = signature
    if args.request_id:
        save(path, dict(signature=signature, state="reserved", id=meta["id"]))
    code = dispatch(args, reservation, task)
    if meta.get("not_started") and args.provider == "auto":
        try:
            ranked, _ = routes(args.kind, args.difficulty)
            second = reserve(args, [r for r in ranked if r["provider"] != meta["provider"]], runs_root=runs_root)
        except (OSError, subprocess.SubprocessError):
            second = None
        if second:
            previous = meta["id"]
            meta, receipt = second
            meta.update(signature=signature, replaces=previous)
            if args.request_id:
                save(path, dict(signature=signature, state="reserved", id=meta["id"]))
            code = dispatch(args, second, task)
    if args.request_id:
        if meta.get("not_started"):
            path.unlink()
        else:
            save(
                path,
                dict(
                    signature=signature,
                    state=meta["status"],
                    id=meta["id"],
                    resource_key=guard.digest(["resource", args.resource]) if args.resource else None,
                    result_sha256=meta.get("result_sha256"),
                ),
            )
    print(
        json.dumps(
            dict(
                provider=meta["provider"],
                status=meta["status"],
                result=str(receipt.parent / "result.md"),
            )
        )
    )
    return code


if __name__ == "__main__":
    os.umask(0o077)
    sys.exit(main())
