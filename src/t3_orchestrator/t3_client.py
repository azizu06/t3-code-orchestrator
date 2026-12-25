"""T3 Code transport seam with live /mcp and deterministic fake adapters."""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import shutil
import subprocess
import time
from typing import Any, Protocol
import uuid

from t3_orchestrator.config import JS_DIR, config_dir, t3_home


class T3Error(RuntimeError):
    """Base error raised by a T3 transport adapter."""

    def __init__(self, code: str, message: str, exit_code: int = 1):
        super().__init__(message)
        self.code = code
        self.exit_code = exit_code


class T3UnreachableError(T3Error):
    """T3 server cannot be reached or returned an inconclusive transport error."""


class T3DeliveryUnconfirmedError(T3Error):
    """A send went out but its acknowledgement was lost; retry only with the same clientRequestId."""


class T3RefusedError(T3Error):
    """T3 explicitly refused the request (typed tool error or capability/gate refusal)."""


class T3Client(Protocol):
    def status(self) -> dict[str, Any]: ...
    def capabilities(self) -> dict[str, Any]: ...
    def list_projects(self) -> list[dict[str, Any]]: ...
    def ensure_project(self, root_path: str, title: str | None = None) -> dict[str, Any]: ...
    def list_threads(
        self, project_id: str | None = None, *, client_request_id: str | None = None
    ) -> list[dict[str, Any]]: ...
    def launch_thread(self, payload: dict[str, Any]) -> dict[str, Any]: ...
    def send_message(
        self,
        thread_id: str,
        message: str,
        *,
        client_request_id: str,
        mode: str = "auto",
    ) -> dict[str, Any]: ...
    def read_thread(
        self, thread_id: str, *, view: str = "activity", limit: int = 32, run_limit: int = 4
    ) -> dict[str, Any]: ...
    def wait_thread(
        self, thread_id: str, *, run_id: str | None = None, timeout_ms: int = 30000
    ) -> dict[str, Any]: ...
    def configure_thread(
        self, thread_id: str, model_selection: dict[str, Any] | None = None
    ) -> dict[str, Any]: ...
    def group_thread(
        self, thread_id: str, group: dict[str, Any] | None, *, action: str = "group"
    ) -> dict[str, Any]: ...
    def organize_thread(self, thread_id: str, action: str) -> dict[str, Any]: ...
    def interrupt_thread(self, thread_id: str, *, run_id: str | None = None) -> dict[str, Any]: ...
    def pending_requests(self, thread_id: str) -> dict[str, Any]: ...
    def respond_request(
        self, thread_id: str, request_id: str, answers: dict[str, Any]
    ) -> dict[str, Any]: ...


class McpT3Client:
    """Adapter that talks to a live T3 Code server over Streamable HTTP /mcp via js/t3-mcp.mjs."""

    def __init__(
        self,
        *,
        token_file: Path | str | None = None,
        node_bin: str | None = None,
        timeout: int = 60,
        script_path: Path | None = None,
    ):
        self.token_file = Path(token_file) if token_file else None
        self.node_bin = node_bin or shutil.which("node") or "node"
        self.timeout = timeout
        self.script = script_path or (JS_DIR / "t3-mcp.mjs")

    def _run(self, verb: str, args: list[str], *, stdin_text: str | None = None) -> dict[str, Any]:
        cmd = [self.node_bin, str(self.script), verb, *args]
        if self.token_file is not None:
            cmd.extend(["--token-file", str(self.token_file)])
        env = dict(os.environ)
        env.setdefault("T3CODE_HOME", str(t3_home()))
        env.setdefault("T3_ORCHESTRATOR_CONFIG_DIR", str(config_dir()))
        try:
            proc = subprocess.run(
                cmd,
                input=stdin_text,
                capture_output=True,
                text=True,
                timeout=self.timeout,
                env=env,
            )
        except FileNotFoundError as exc:
            raise T3UnreachableError("node_missing", f"node executable not found: {exc}", 1) from exc
        except subprocess.TimeoutExpired as exc:
            raise T3UnreachableError("timeout", f"t3-mcp {verb} timed out", 1) from exc

        payload: dict[str, Any] = {}
        stdout = (proc.stdout or "").strip()
        if stdout:
            try:
                payload = json.loads(stdout.splitlines()[-1])
            except json.JSONDecodeError:
                payload = {}

        if proc.returncode == 0 and payload.get("ok") is True:
            return payload

        err = payload.get("error") if isinstance(payload.get("error"), dict) else {}
        code = str(err.get("code") or "transport")
        msg = str(err.get("message") or proc.stderr.strip() or f"t3-mcp {verb} exited {proc.returncode}")
        if proc.returncode == 7 or code == "delivery_unconfirmed":
            raise T3DeliveryUnconfirmedError(code, msg, 7)
        if proc.returncode in (2, 3, 4):
            raise T3RefusedError(code, msg, proc.returncode)
        raise T3UnreachableError(code, msg, proc.returncode or 1)

    def login(
        self,
        *,
        url: str | None = None,
        t3_bin: str | None = None,
        base_dir: str | None = None,
        label: str = "t3-orchestrator",
    ) -> dict[str, Any]:
        args = ["--access", "full-access", "--label", label]
        if url:
            args.extend(["--url", url])
        if t3_bin:
            args.extend(["--t3", t3_bin])
        if base_dir:
            args.extend(["--base-dir", base_dir])
        return self._run("login", args)

    def status(self) -> dict[str, Any]:
        return self._run("status", [])

    def capabilities(self) -> dict[str, Any]:
        return self._run("capabilities", [])

    def list_projects(self) -> list[dict[str, Any]]:
        return list(self._run("projects", []).get("projects", []))

    def ensure_project(self, root_path: str, title: str | None = None) -> dict[str, Any]:
        args = ["--root", root_path]
        if title:
            args.extend(["--title", title])
        return self._run("project-ensure", args)

    def list_threads(
        self, project_id: str | None = None, *, client_request_id: str | None = None
    ) -> list[dict[str, Any]]:
        args: list[str] = []
        if project_id:
            args.extend(["--project", project_id])
        if client_request_id:
            args.extend(["--client-request-id", client_request_id])
        return list(self._run("threads", args).get("threads", []))

    def launch_thread(self, payload: dict[str, Any], *, bootstrap: bool = False) -> dict[str, Any]:
        args = ["--payload", json.dumps(payload)]
        if bootstrap or not payload.get("message"):
            args.append("--bootstrap")
        return self._run("launch", args)

    def send_message(
        self,
        thread_id: str,
        message: str,
        *,
        client_request_id: str,
        mode: str = "auto",
    ) -> dict[str, Any]:
        return self._run(
            "send",
            ["--thread", thread_id, "--client-request-id", client_request_id, "--mode", mode],
            stdin_text=message,
        )

    def read_thread(
        self, thread_id: str, *, view: str = "activity", limit: int = 32, run_limit: int = 4
    ) -> dict[str, Any]:
        return self._run(
            "read",
            [
                "--thread",
                thread_id,
                "--view",
                view,
                "--limit",
                str(limit),
                "--run-limit",
                str(run_limit),
            ],
        )

    def wait_thread(
        self, thread_id: str, *, run_id: str | None = None, timeout_ms: int = 30000
    ) -> dict[str, Any]:
        args = ["--thread", thread_id, "--timeout-ms", str(timeout_ms)]
        if run_id:
            args.extend(["--run", run_id])
        return self._run("wait", args)

    def configure_thread(
        self, thread_id: str, model_selection: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        args = ["--thread", thread_id]
        if model_selection is not None:
            args.extend(["--model-selection", json.dumps(model_selection)])
        return self._run("configure", args)

    def group_thread(
        self, thread_id: str, group: dict[str, Any] | None, *, action: str = "group"
    ) -> dict[str, Any]:
        args = ["--thread", thread_id, "--action", action]
        if group is not None:
            args.extend(["--group", json.dumps(group)])
        return self._run("group", args)

    def organize_thread(self, thread_id: str, action: str) -> dict[str, Any]:
        return self._run("organize", ["--thread", thread_id, "--action", action])

    def interrupt_thread(self, thread_id: str, *, run_id: str | None = None) -> dict[str, Any]:
        args = ["--thread", thread_id]
        if run_id:
            args.extend(["--run", run_id])
        return self._run("interrupt", args)

    def pending_requests(self, thread_id: str) -> dict[str, Any]:
        return self._run("requests", ["--thread", thread_id])

    def respond_request(
        self, thread_id: str, request_id: str, answers: dict[str, Any]
    ) -> dict[str, Any]:
        return self._run(
            "respond",
            ["--thread", thread_id, "--request", request_id, "--answers", json.dumps(answers)],
        )


@dataclass
class FakeThread:
    thread_id: str
    project_id: str
    title: str
    model_selection: dict[str, Any]
    runtime_mode: str = "full-access"
    worktree_path: str | None = None
    branch: str | None = None
    group: dict[str, Any] | None = None
    delegated_from: dict[str, Any] | None = None
    launch_request_id: str | None = None
    archived: bool = False
    status: str = "idle"
    active_run_id: str | None = None
    latest_run_id: str | None = None
    runs: list[dict[str, Any]] = field(default_factory=list)
    messages: list[dict[str, Any]] = field(default_factory=list)
    items: list[dict[str, Any]] = field(default_factory=list)
    pending_questions: dict[str, dict[str, Any]] = field(default_factory=dict)
    pending_approvals: list[dict[str, Any]] = field(default_factory=list)
    refuse_configure: bool = False


class FakeT3Client:
    """In-memory deterministic fake T3 server for end-to-end tests."""

    def __init__(self, *, environment_id: str = "env-fake-0001", server_version: str = "0.1.17"):
        self.environment_id = environment_id
        self.server_version = server_version
        self.reachable = True
        self.projects: dict[str, dict[str, Any]] = {}
        self.threads: dict[str, FakeThread] = {}
        self.sent_requests: dict[str, dict[str, Any]] = {}
        self.send_log: list[dict[str, Any]] = []
        self.launch_log: list[dict[str, Any]] = []
        self.configure_log: list[dict[str, Any]] = []
        self.fail_after_next_send = False
        self.fail_after_next_launch = False
        self.providers: list[dict[str, Any]] = [
            {
                "providerInstanceId": "claudeAgent",
                "driverKind": "claudeAgent",
                "constraints": [],
                "models": [
                    {
                        "id": "claude-opus-5-6",
                        "options": [
                            {
                                "id": "effort",
                                "type": "select",
                                "values": [{"id": "low"}, {"id": "medium"}, {"id": "high"}],
                            }
                        ],
                    }
                ],
            },
            {
                "providerInstanceId": "codex",
                "driverKind": "codex",
                "constraints": [],
                "models": [
                    {
                        "id": "gpt-6.2-sol",
                        "options": [
                            {
                                "id": "reasoningEffort",
                                "type": "select",
                                "values": [{"id": "low"}, {"id": "medium"}, {"id": "high"}],
                            }
                        ],
                    }
                ],
            },
            {
                "providerInstanceId": "antigravity",
                "driverKind": "antigravity",
                "constraints": [],
                "models": [
                    {
                        "id": "gemini-4-neon",
                        "options": [
                            {
                                "id": "thought_level",
                                "type": "select",
                                "values": [{"id": "low"}, {"id": "medium"}, {"id": "high"}],
                            }
                        ],
                    }
                ],
            },
        ]
        self._run_seq = 0
        self._msg_seq = 0

    def _require_reachable(self) -> None:
        if not self.reachable:
            raise T3UnreachableError("transport", "fake T3 server is unreachable", 1)

    def _get(self, thread_id: str) -> FakeThread:
        self._require_reachable()
        thread = self.threads.get(thread_id)
        if thread is None:
            raise T3RefusedError("thread_not_found", f"unknown thread {thread_id}", 3)
        return thread

    def status(self) -> dict[str, Any]:
        self._require_reachable()
        return {
            "ok": True,
            "origin": "http://127.0.0.1:3773",
            "access": "full-access",
            "environmentId": self.environment_id,
            "serverVersion": self.server_version,
            "toolCount": 67,
        }

    def capabilities(self) -> dict[str, Any]:
        self._require_reachable()
        return {"ok": True, "providers": self.providers}

    def list_projects(self) -> list[dict[str, Any]]:
        self._require_reachable()
        return list(self.projects.values())

    def ensure_project(self, root_path: str, title: str | None = None) -> dict[str, Any]:
        self._require_reachable()
        for proj in self.projects.values():
            if proj["workspaceRoot"] == root_path:
                return {"ok": True, "projectId": proj["id"], "created": False}
        pid = f"mcp:{uuid.uuid4()}"
        self.projects[pid] = {
            "id": pid,
            "title": title or Path(root_path).name,
            "workspaceRoot": root_path,
        }
        return {"ok": True, "projectId": pid, "created": True}

    def list_threads(
        self, project_id: str | None = None, *, client_request_id: str | None = None
    ) -> list[dict[str, Any]]:
        self._require_reachable()
        out = []
        for t in self.threads.values():
            if project_id and t.project_id != project_id:
                continue
            if client_request_id and t.launch_request_id != client_request_id:
                continue
            out.append(self._serialize_thread(t))
        return out

    def _serialize_thread(self, t: FakeThread) -> dict[str, Any]:
        return {
            "threadId": t.thread_id,
            "projectId": t.project_id,
            "title": t.title,
            "providerInstanceId": t.model_selection["instanceId"],
            "model": t.model_selection["model"],
            "modelSelection": dict(t.model_selection),
            "runtimeMode": t.runtime_mode,
            "worktreePath": t.worktree_path,
            "branch": t.branch,
            "group": t.group,
            "archived": t.archived,
            "status": t.status,
            "activeRunId": t.active_run_id,
            "latestRunId": t.latest_run_id,
            "pendingRequestCount": len(t.pending_questions) + len(t.pending_approvals),
        }

    def launch_thread(self, payload: dict[str, Any]) -> dict[str, Any]:
        self._require_reachable()
        cid = payload.get("clientRequestId")
        if cid and cid in self.sent_requests:
            return dict(self.sent_requests[cid])
        tid = f"mcp:launch:{uuid.uuid4().hex}"
        ws = payload.get("workspaceStrategy") or {}
        wt_path = ws.get("worktreePath")
        branch = ws.get("branch")
        if ws.get("type") == "worktree" and not wt_path:
            wt_path = f"/tmp/fake-worktrees/{tid[-8:]}"
        sel = payload.get("modelSelection") or {
            "instanceId": "codex",
            "model": "gpt-6.2-sol",
            "options": [{"id": "reasoningEffort", "value": "medium"}],
        }
        thread = FakeThread(
            thread_id=tid,
            project_id=payload.get("projectId", "mcp:proj-default"),
            title=payload.get("title", "untitled"),
            model_selection=dict(sel),
            runtime_mode=payload.get("runtimeMode", "full-access"),
            worktree_path=wt_path,
            branch=branch,
            delegated_from=payload.get("delegatedFrom"),
            launch_request_id=cid,
        )
        self.threads[tid] = thread
        run_id = None
        if payload.get("message"):
            sent = self._append_send(thread, payload["message"], cid or f"launch-{tid}")
            run_id = sent["runId"]
        result = {
            "ok": True,
            "threadId": tid,
            "projectId": thread.project_id,
            "modelSelection": dict(sel),
            "worktreePath": thread.worktree_path,
            "branch": thread.branch,
            "runId": run_id,
        }
        if cid:
            self.sent_requests[cid] = result
        self.launch_log.append(dict(payload, threadId=tid))
        if self.fail_after_next_launch:
            self.fail_after_next_launch = False
            raise T3DeliveryUnconfirmedError(
                "launch_unconfirmed", "simulated crash after server launched thread", 7
            )
        return result

    def _append_send(self, thread: FakeThread, message: str, cid: str) -> dict[str, Any]:
        self._msg_seq += 1
        self._run_seq += 1
        msg_id = f"msg-{self._msg_seq}"
        run_id = f"run-{self._run_seq}"
        now = time.time()
        thread.messages.append(
            {"messageId": msg_id, "role": "user", "text": message, "at": now}
        )
        thread.items.append(
            {"id": msg_id, "type": "user_message", "runId": run_id, "text": message}
        )
        thread.runs.append(
            {"runId": run_id, "status": "running", "startedAt": now, "completedAt": None, "error": None}
        )
        thread.status = "running"
        thread.active_run_id = run_id
        thread.latest_run_id = run_id
        return {
            "ok": True,
            "threadId": thread.thread_id,
            "messageId": msg_id,
            "runId": run_id,
            "delivery": "started",
        }

    def send_message(
        self,
        thread_id: str,
        message: str,
        *,
        client_request_id: str,
        mode: str = "auto",
    ) -> dict[str, Any]:
        thread = self._get(thread_id)
        if client_request_id in self.sent_requests:
            return dict(self.sent_requests[client_request_id])
        result = self._append_send(thread, message, client_request_id)
        self.sent_requests[client_request_id] = result
        self.send_log.append(
            {
                "threadId": thread_id,
                "message": message,
                "clientRequestId": client_request_id,
                "mode": mode,
                "messageId": result["messageId"],
                "runId": result["runId"],
            }
        )
        if self.fail_after_next_send:
            self.fail_after_next_send = False
            raise T3DeliveryUnconfirmedError(
                "delivery_unconfirmed", "simulated crash after server committed send", 7
            )
        return dict(result)

    def read_thread(
        self, thread_id: str, *, view: str = "activity", limit: int = 32, run_limit: int = 4
    ) -> dict[str, Any]:
        thread = self._get(thread_id)
        items = list(thread.items) + [
            {"id": a["id"], "type": "approval_request", "status": "waiting", "text": a.get("text", "")}
            for a in thread.pending_approvals
        ]
        return {
            "ok": True,
            "thread": self._serialize_thread(thread),
            "recentRuns": list(reversed(thread.runs[-run_limit:])),
            "items": items[-limit:],
        }

    def wait_thread(
        self, thread_id: str, *, run_id: str | None = None, timeout_ms: int = 30000
    ) -> dict[str, Any]:
        thread = self._get(thread_id)
        target_id = run_id or thread.latest_run_id
        run = next((r for r in thread.runs if r["runId"] == target_id), None)
        status = run["status"] if run else thread.status
        terminal = status in ("idle", "completed", "failed", "cancelled", "interrupted", "rolled_back")
        return {
            "ok": True,
            "threadId": thread_id,
            "runId": target_id,
            "status": status,
            "timedOut": not terminal,
        }

    def configure_thread(
        self, thread_id: str, model_selection: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        thread = self._get(thread_id)
        if model_selection is not None:
            if thread.refuse_configure:
                raise T3RefusedError("configure_refused", "simulated T3 switch refusal", 3)
            thread.model_selection = dict(model_selection)
            self.configure_log.append({"threadId": thread_id, "modelSelection": dict(model_selection)})
        return {
            "ok": True,
            "threadId": thread_id,
            "modelSelection": dict(thread.model_selection),
            "runtimeMode": thread.runtime_mode,
        }

    def group_thread(
        self, thread_id: str, group: dict[str, Any] | None, *, action: str = "group"
    ) -> dict[str, Any]:
        thread = self._get(thread_id)
        thread.group = dict(group) if action == "group" and group else None
        return {"ok": True, "threadId": thread_id, "group": thread.group}

    def organize_thread(self, thread_id: str, action: str) -> dict[str, Any]:
        thread = self._get(thread_id)
        if action == "archive":
            thread.archived = True
            if thread.active_run_id:
                self.interrupt_thread(thread_id)
        elif action == "unarchive":
            thread.archived = False
        return {"ok": True, "threadId": thread_id, "action": action, "archived": thread.archived}

    def interrupt_thread(self, thread_id: str, *, run_id: str | None = None) -> dict[str, Any]:
        thread = self._get(thread_id)
        target = run_id or thread.active_run_id
        if target:
            for r in thread.runs:
                if r["runId"] == target and r["status"] == "running":
                    r["status"] = "interrupted"
                    r["completedAt"] = time.time()
            if thread.active_run_id == target:
                thread.active_run_id = None
                thread.status = "interrupted"
        return {"ok": True, "threadId": thread_id, "runId": target}

    def pending_requests(self, thread_id: str) -> dict[str, Any]:
        thread = self._get(thread_id)
        return {
            "ok": True,
            "threadId": thread_id,
            "questions": [
                {"requestId": rid, **q} for rid, q in thread.pending_questions.items()
            ],
            "approvals": [a["id"] for a in thread.pending_approvals],
            "approvalCount": len(thread.pending_approvals),
        }

    def respond_request(
        self, thread_id: str, request_id: str, answers: dict[str, Any]
    ) -> dict[str, Any]:
        thread = self._get(thread_id)
        if request_id not in thread.pending_questions:
            raise T3RefusedError("request_not_found", f"unknown pending request {request_id}", 3)
        q = thread.pending_questions.pop(request_id)
        q["answers"] = dict(answers)
        thread.items.append({"type": "question_answered", "requestId": request_id, "answers": answers})
        if not thread.pending_questions and not thread.pending_approvals and thread.status == "waiting":
            thread.status = "running"
        return {"ok": True, "threadId": thread_id, "requestId": request_id, "answered": True}

    # --- Test simulation helpers ---

    def simulate_run_result(
        self,
        thread_id: str,
        status: str,
        *,
        error: str | None = None,
        started_at: float | None = None,
        completed_at: float | None = None,
    ) -> None:
        thread = self.threads[thread_id]
        now = time.time()
        if not thread.runs:
            self._run_seq += 1
            rid = f"run-{self._run_seq}"
            thread.runs.append(
                {
                    "runId": rid,
                    "status": status,
                    "startedAt": started_at or now,
                    "completedAt": completed_at,
                    "error": error,
                }
            )
            thread.latest_run_id = rid
        else:
            run = thread.runs[-1]
            run["status"] = status
            if started_at is not None:
                run["startedAt"] = started_at
            run["completedAt"] = completed_at if completed_at is not None else (
                now if status != "running" else None
            )
            run["error"] = error
        thread.status = status
        thread.active_run_id = thread.latest_run_id if status == "running" else None
        if error:
            thread.items.append({"type": "error", "runId": thread.latest_run_id, "text": error})

    def simulate_question(self, thread_id: str, request_id: str, question: str) -> None:
        thread = self.threads[thread_id]
        thread.pending_questions[request_id] = {"question": question}
        thread.status = "waiting"

    def simulate_approval(self, thread_id: str, item_id: str, text: str) -> None:
        thread = self.threads[thread_id]
        thread.pending_approvals.append({"id": item_id, "text": text})
        thread.status = "waiting"
