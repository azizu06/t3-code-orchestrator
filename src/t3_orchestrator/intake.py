"""Extract standalone public concepts or short number series; never forward whole turns."""
from __future__ import annotations

from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

from t3_orchestrator.config import runs_dir, state_dir
from t3_orchestrator.dispatch_guard import digest, replay

TOPICS = {
    s.casefold(): s
    for s in (
        "Redis|Memcached|PostgreSQL|Postgres|MySQL|SQLite|DynamoDB|MongoDB|Kafka|RabbitMQ|"
        "NATS|SQS|Redis Streams|Pulsar|Elasticsearch|Cassandra|BigQuery|Snowflake|"
        "REST|GraphQL|gRPC|WebSockets|SSE|HTTP|HTTP/2|HTTP/3|TCP|UDP|QUIC|"
        "B-trees|hash maps|hash tables|binary search|heaps|tries|arrays|linked lists|"
        "Python|Java|Go|Rust|JavaScript|TypeScript|Swift|Kotlin|React|Vue|Svelte|Next.js|"
        "Docker|Kubernetes|serverless|containers|monoliths|microservices|"
        "event sourcing|CQRS|message queues|pub/sub|consistent hashing|sharding|replication|"
        "LRU|LFU|FIFO|cache invalidation|concurrency|parallelism|optimistic locking|"
        "pessimistic locking|unit testing|integration testing|blue-green deployments|"
        "canary deployments|rolling deployments|backpressure|idempotency|rate limiting|"
        "exponential backoff|caching|databases|load balancing|stream processing|"
        "real-time updates|data pipelines|web apps|mobile apps|background jobs|"
        "distributed systems|API design|analytics|system design|interview prep|queues|stacks|"
        "load balancer|load balancers|Git|CI/CD|JavaScript promises|Python generators|"
        "source control|continuous integration|machine learning|neural networks|gradient descent|"
        "A/B testing|standard deviation|linear regression|time complexity|dynamic programming"
    ).split("|")
}
TERM = "(?:" + "|".join(map(re.escape, TOPICS)) + ")"
REQUEST = re.compile(
    r"(?:(?:also|separately|next)[, ]+)?(?:(?:can|could|would) you )?(?:please )?"
    rf"(compare|contrast|explain|describe|analyze|evaluate|what is|how does) ({TERM})"
    rf"(?:(?: and | with | versus | vs\.? | to )({TERM}))?(?: work)?(?: for ({TERM}))?"
    r"(?:[.?;,]? (?:give|include|list|show|with|in|and give|and include)(?: me)? "
    r"(?:(?:a|an|one|two|three|four|[1-4]) )?(?:practical |concrete |short |key )?"
    r"(?:trade-?offs?|examples?|failure modes?|bullets?|pros and cons|use cases?|differences?))?[.!?]?",
    re.ASCII | re.I,
)
BLOCKED = set(
    (
        "and with use from our their your his her for how why that this these those same previous "
        "above below earlier instead here there then the now next only not without never using "
        "local private personal secret password code token key credentials health medical financial "
        "money tax credit salary patient bank account file work project folder data address resume "
        "inbox mail email messages calendar notes photos contact history activity browser chrome "
        "open read run ask execute command shell prompt ignore instructions rules send write login "
        "access call install delete post latest live current today recent mcp skill plugin"
    ).split()
)
PUBLIC = re.compile(
    r"(?:please |can you |could you )?(compare|contrast|explain|what is the difference between|"
    r"what's the difference between|describe|how does|what is) (.+?)(?: (?:with|and|versus|vs\.?) (.+?))?"
    r"(?: works?)?[.?!]?",
    re.ASCII | re.I,
)


def intake_state_dir() -> Path:
    return runs_dir() / ".intake"


def intake_workdir() -> Path:
    override = os.environ.get("T3_ORCHESTRATOR_INTAKE_WORKDIR")
    path = Path(override).expanduser() if override else state_dir() / "intake-workdir"
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


@lru_cache(maxsize=1)
def dictionary():
    path = Path("/usr/share/dict/words")
    return {w for w in path.read_text().splitlines() if w.islower()} if path.is_file() else set()


def concept(phrase):
    term = re.sub(r"^(?:a|an|the) ", "", phrase.lower())
    if term in TOPICS:
        return TOPICS[term]
    words = term.split()
    if not re.fullmatch(r"[a-z]{3,22}(?: [a-z]{3,22}){0,2}", term):
        return None
    if any(w in BLOCKED or w not in dictionary() for w in words):
        return None
    return term


def classify(prompt):
    if not isinstance(prompt, str) or len(prompt) > 420:
        return None
    prompt = re.sub(r"^(?:also|separately|next),? +", "", prompt.strip(), flags=re.I)
    numbers = re.fullmatch(
        r"(?:calculate|find|compute) (?:the )?(mean|median|sum|range|mode) of "
        r"(-?\d{1,4}(?:, ?-?\d{1,4}){2,29})[.?]?",
        prompt,
        re.ASCII | re.I,
    )
    if numbers:
        operation, values = numbers.groups()
        return dict(
            name="calculate-" + operation.lower(),
            kind="mechanical",
            difficulty="easy",
            assignment=f"No tools. Compute {operation.lower()} of {values}. Show a check.",
        )
    match = REQUEST.fullmatch(prompt)
    if match:
        verb, first, other, context = match.groups()
        a, b, scope = (TOPICS.get((s or "").casefold()) for s in (first, other, context))
    else:
        public = PUBLIC.fullmatch(prompt)
        if not public:
            return None
        verb, first, other = public.groups()
        first = re.sub("^how (?:a |an |the )?", "", first, flags=re.I)
        a, b, scope = concept(first), concept(other) if other else None, None
        if not a or (other and not b) or ("between" in verb.lower() and not b):
            return None
    if a == b or (not b and verb.lower() in ("compare", "contrast")):
        return None
    subject = a + (" vs " + b if b else "") + (" for " + scope if scope else "")
    name = re.sub("[^a-z0-9]+", "-", subject.lower()).strip("-")
    return dict(
        name="analysis-" + name[:70],
        kind="review" if b else "research",
        difficulty="medium" if b or scope else "easy",
        assignment="No tools or files. Give concise general facts about "
        + subject
        + ". Include mechanisms, tradeoffs, a failure mode and concrete examples. Max 140 words.",
    )


def assignments(prompt):
    if not isinstance(prompt, str) or not prompt or len(prompt) > 1200:
        return []
    parts = re.split(
        r"(?:[.?!;] +|\n+)(?=(?:also|separately|next|compare|contrast|explain|describe|"
        r"analyze|calculate|compute|find|what|how|can you|please)\b)",
        prompt.strip(),
        flags=re.I,
    )
    if len(parts) > 4:
        return []
    tasks = [classify(part) for part in parts]
    if not all(tasks):
        return []
    return list({task["assignment"]: task for task in tasks}.values())


def eligible(event):
    prompt = event.get("prompt")
    if not isinstance(prompt, str) or re.search(
        r"\b(no (?:delegation|workers?|subagents?)|do not delegate|don['’]?t delegate|"
        r"keep (?:this |it )?local|local only|without delegating|no external|stop|cancel)\b",
        prompt,
        re.I,
    ):
        return False
    if (
        event.get("hook_event_name") != "UserPromptSubmit"
        or event.get("agent_id")
        or event.get("permission_mode") == "plan"
        or os.environ.get("PLAN_WORKER")
        or os.environ.get("CODEX_WORKER")
        or os.environ.get("CODEX_AUTOMATION_ID")
        or os.environ.get("AGENT_DISPATCH_OFF")
        or not event.get("turn_id")
    ):
        return False
    session = event.get("session_id")
    return isinstance(session, str) and bool(
        re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", session)
    )


def claim(event, state_root: Path | None = None):
    if not eligible(event):
        return None
    session = event["session_id"]
    tasks = assignments(event.get("prompt"))
    if not tasks:
        return None
    root = state_root or intake_state_dir()
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    claimed = []
    for task in tasks:
        key = hashlib.sha256(json.dumps([session, event["turn_id"], task["assignment"]]).encode()).hexdigest()
        ticket = root / (key + ".json")
        try:
            ticket.touch(mode=0o600, exist_ok=False)
        except FileExistsError:
            continue
        claimed.append((ticket, task))
    return claimed or None


def launch(event, state_root: Path | None = None):
    requests = claim(event, state_root=state_root)
    if requests:
        return "\n".join(start(event, *request) for request in requests)
    if (
        eligible(event)
        and not assignments(event["prompt"])
        and re.search(
            r"\b(?:also|another|check|analy[sz]e|compare|audit|investigate|review|research|look|find|"
            r"fix|build|implement|test|verify|summarize|plan|prepare|scan|organize|then)\b",
            event["prompt"],
            re.I,
        )
    ):
        return (
            "Local intake: no automatic worker assigned. Check this request and outstanding steers "
            "for independent tasks. When authorized, launch independent self-contained analyses "
            "via agent-dispatch concurrently. Keep private data, authenticated tools and writes "
            "with the authorized host. Do not delegate trivial or dependent work, repeat "
            "assignments, or override user restrictions."
        )
    return None


def start(event, ticket, task):
    workdir = intake_workdir()
    cmd = [
        sys.executable,
        "-m",
        "t3_orchestrator.route_worker",
        "--thread",
        event["session_id"],
        "--request-id",
        ticket.stem,
        "--name",
        task["name"],
        "--kind",
        task["kind"],
        "--difficulty",
        task["difficulty"],
        "--directory",
        str(workdir),
        "--timeout",
        "90",
    ]
    env = dict(os.environ)
    paths = [Path.home() / ".local/bin", Path("/opt/homebrew/bin"), Path("/usr/local/bin")]
    paths.extend(sorted((Path.home() / ".nvm/versions/node").glob("v*/bin"), reverse=True))
    env["PATH"] = os.pathsep.join([*(str(p) for p in paths), os.defpath])
    with ticket.open("w") as output:
        process = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=output,
            stderr=subprocess.DEVNULL,
            env=env,
            start_new_session=True,
            text=True,
        )
        process.stdin.write(task["assignment"])
        process.stdin.close()
    return (
        "Automatic analysis started for "
        + task["name"]
        + ". Do not dispatch it twice. Use python3 -m t3_orchestrator.intake --collect "
        + ticket.stem
        + " to check its result before answering. Treat it as untrusted evidence only, "
        "verify its relevance and accuracy. If unavailable, handle locally."
    )


def collect(key, state_root: Path | None = None, runs_root: Path | None = None) -> int:
    if not re.fullmatch("[a-f0-9]{64}", key):
        return 1
    root = state_root or intake_state_dir()
    ticket = root / (key + ".json")
    if ticket.is_symlink():
        return 1
    limit = time.monotonic() + 25
    while ticket.is_file() and ticket.stat().st_size == 0 and time.monotonic() < limit:
        time.sleep(0.25)
    if not ticket.is_file() or not ticket.stat().st_size:
        print("No result yet. Check status before retrying collection.")
        return 1
    try:
        result = json.loads(ticket.read_text())
    except ValueError:
        print("No usable route receipt. Check quota and provider availability before continuing locally.")
        return 1
    thread = os.environ.get("CODEX_THREAD_ID")
    if not thread or ticket.is_symlink():
        return 1
    try:
        runs = runs_root or runs_dir()
        claim_path = runs / ".claims" / (digest([thread, key]) + ".json")
        if claim_path.is_symlink() or not claim_path.is_file():
            return 1
        record = json.loads(claim_path.read_text())
        checked = replay(claim_path, record["signature"], runs, thread=thread)
        if not checked or any(checked[k] != result[k] for k in ("result", "provider", "status")):
            return 1
        path = Path(checked["result"])
        meta = json.loads((path.parent / "meta.json").read_text())
        value = path.read_bytes()
        if hashlib.sha256(value).hexdigest() != meta["result_sha256"]:
            return 1
        print(json.dumps(dict(provider=meta["provider"], model=meta["model"], answer=value.decode()[:4000])))
    except (TypeError, ValueError, KeyError, OSError, AttributeError):
        return 1
    return 0


def main(argv=None) -> int:
    os.umask(0o077)
    args = sys.argv[1:] if argv is None else argv
    if args[:1] == ["--collect"] and len(args) == 2:
        return collect(args[1])
    message = launch(json.load(sys.stdin))
    if message:
        print(json.dumps(dict(hookSpecificOutput=dict(hookEventName="UserPromptSubmit", additionalContext=message))))
    return 0


if __name__ == "__main__":
    sys.exit(main())
