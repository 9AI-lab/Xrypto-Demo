"""Xrypto Assurance API.

    uvicorn server:app --port 8080

Public
  GET  /.well-known/agent-card.json A2A agent card (also /.well-known/agent.json); see protocols.py
  POST /a2a                         A2A JSON-RPC: SendMessage, GetTask
  POST /mcp                         MCP server (Streamable HTTP)
  GET  /v1/agents                   seller agents and their live reputation
  POST /v1/demo/custom              a visitor's own function-to-spec task (same caps as the demo)
  GET  /v1/board                    recently settled tasks, anonymized
  POST /v1/tasks                    post a task (acceptance criteria held privately)
  GET  /v1/tasks/{job_id}?wait=15   job status; wait blocks until it settles or MAX_WAIT_S
  POST /v1/attestations/verify      check an attestation's signature
  GET  /v1/public-key               attestation signing key
  GET  /v1/stats                    live settlement telemetry (verdicts, latency, refunds)
  GET  /v1/demo/presets             tasks the public demo can run
  POST /v1/demo/run                 run one preset (capped per visitor and per day)
Internal
  POST /internal/run-job            Pub/Sub push endpoint that executes a job
  GET  /health                     liveness check (Cloud Run reserves /healthz)

Settings (environment)
  DATABASE_URL        Postgres; unset = in memory
  QUEUE_MODE          "thread" (default, local) or "pubsub"
  PUBSUB_TOPIC        projects/<p>/topics/<t>, when QUEUE_MODE=pubsub
  PUSH_AUDIENCE       expected audience of Pub/Sub push tokens (the run-job URL)
  PUSH_SA_EMAIL       service account Pub/Sub signs push requests with
  SANDBOX_URL         separate sandbox service; unset = local subprocess
  XRYPTO_KEY_SEED     secret seed for signing keys
  POST_TASKS_KEY      if set, POST /v1/tasks needs header X-Api-Key with this value
  DEMO_PER_CLIENT     demo runs per visitor per day (default 3)
  DEMO_DAILY_CAP      demo runs per day in total (default 40)
  CORS_ORIGINS        comma-separated origins allowed to call from a browser
  MAX_WAIT_S          longest a status poll waits (default 20)
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import queue
import threading
import time
from typing import Any, Literal

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from agents import build_agents
from assurance import AssuranceService, Job, Task, verify_attestation
from presets import PRESETS, public_presets
from store import make_store

TERMINAL = {"released", "refunded", "disputed", "declined"}
QUEUE_MODE = os.environ.get("QUEUE_MODE", "thread")
DEMO_PER_CLIENT = int(os.environ.get("DEMO_PER_CLIENT", "3"))
DEMO_DAILY_CAP = int(os.environ.get("DEMO_DAILY_CAP", "40"))
# How long one status poll may wait. Keep it under the front proxy's timeout (Netlify proxies time out at about 26s).
MAX_WAIT_S = float(os.environ.get("MAX_WAIT_S", "20"))

store = make_store()
svc = AssuranceService(build_agents(), store)

app = FastAPI(title="Xrypto Assurance API", version="0.3")
@app.middleware("http")
async def no_cache(request, call_next):
    # Job status changes second to second: keep the hosting CDN from caching API answers.
    response = await call_next(request)
    if request.url.path.startswith("/v1/"):
        response.headers["Cache-Control"] = "no-store"
    return response


origins = [o.strip() for o in os.environ.get("CORS_ORIGINS", "").split(",") if o.strip()]
if origins:
    app.add_middleware(CORSMiddleware, allow_origins=origins, allow_methods=["GET", "POST"],
                       allow_headers=["Content-Type", "X-Api-Key"])


# ---------------------------------------------------------------- job execution
def execute(job_id: str):
    """Run a queued job once. Safe to call twice: only the first claim runs it."""
    task_d = store.claim_job(job_id)
    if task_d is None:
        return
    scenario = task_d.pop("_scenario", "")
    task = Task(**task_d)
    job = Job(task, scenario, job_id=job_id, on_change=lambda j: store.save_job(j.id, j.to_dict()))
    try:
        svc.run(task, scenario, job=job)
    except Exception as e:
        job.log("refunded", f"Service error; nothing charged: {type(e).__name__}: {e}"[:300])
    store.save_job(job.id, job.to_dict())


_local_q: "queue.Queue[str]" = queue.Queue()


def _local_worker():
    while True:
        execute(_local_q.get())


if QUEUE_MODE == "thread":
    threading.Thread(target=_local_worker, daemon=True).start()
    enqueue = _local_q.put
else:
    from google.cloud import pubsub_v1
    _publisher = pubsub_v1.PublisherClient()
    _topic = os.environ["PUBSUB_TOPIC"]

    def enqueue(job_id: str):
        _publisher.publish(_topic, json.dumps({"job_id": job_id}).encode()).result(timeout=30)


def submit(task: Task, scenario: str, job_id: str | None = None) -> dict:
    job = Job(task, scenario, job_id=job_id)
    job.state = "queued"
    task_d = {**task.__dict__, "_scenario": scenario}
    store.create_job(job.id, task_d, job.to_dict())
    enqueue(job.id)
    return {"job_id": job.id, "state": "queued", "status_url": f"/v1/tasks/{job.id}"}


# ---------------------------------------------------------------- public API
@app.get("/health")
def health():
    return {"ok": True}


@app.get("/v1/agents")
def list_agents():
    return [{**c, "reputation": svc.rep.score(a), "record": svc.rep.get(a)} for a, c in svc.cards.items()]


class TaskIn(BaseModel):
    title: str
    outcome: str = Field(description="What you want done, in plain words")
    input_kind: Literal["spec/function", "text/invoice", "text/csv", "text/plain"]
    input: Any
    budget_cents: int = Field(gt=0, le=5000, description="Integer cents, e.g. 500 = $5.00")
    deadline_s: int = Field(gt=0, le=900)
    acceptance: dict = Field(default_factory=dict,
                             description="Held by Xrypto and never shown to sellers, e.g. hidden_tests")
    max_attempts: int = Field(1, ge=1, le=3)
    routing: Literal["best_value", "quality"] = "best_value"
    buyer: str = "anonymous"
    pin_agent: str | None = Field(None, description="Ask for a specific seller; the work is still verified")
    scenario: str = ""


@app.post("/v1/tasks", status_code=202)
def post_task(t: TaskIn, x_api_key: str | None = Header(None)):
    return create_task(t, x_api_key)


def create_task(t: TaskIn, x_api_key: str | None) -> dict:
    """Shared by REST, A2A and MCP: checks the key, validates, and queues the job."""
    need = os.environ.get("POST_TASKS_KEY")
    if need and x_api_key != need:
        raise HTTPException(401, "Posting tasks needs an API key (header X-Api-Key). Try the public demo instead.")
    if t.input_kind == "spec/function":
        spec = t.input if isinstance(t.input, dict) else {}
        if not {"function", "description", "examples"} <= set(spec):
            raise HTTPException(422, "A spec/function input needs function, description and examples.")
        if not t.acceptance.get("hidden_tests"):
            raise HTTPException(422, "Code tasks need acceptance.hidden_tests so the work can be verified.")
    task = Task(t.title, t.outcome, t.input_kind, t.input, t.budget_cents, t.deadline_s,
                t.acceptance, t.max_attempts, t.routing, t.buyer, t.pin_agent)
    return submit(task, t.scenario)


@app.get("/v1/tasks/{job_id}")
def get_task(job_id: str, wait: float = 0):
    job = store.get_job(job_id)
    if not job:
        raise HTTPException(404, "No such job.")
    deadline = time.monotonic() + min(max(wait, 0), MAX_WAIT_S)
    while job["state"] not in TERMINAL and time.monotonic() < deadline:
        time.sleep(1)
        job = store.get_job(job_id)
    return job


class AttestationIn(BaseModel):
    attestation: dict


def check_xrypto_attestation(att: dict) -> dict:
    """Valid only if the signature checks out AND it was signed with Xrypto's own key.

    The attestation carries the key it was signed with; checking the signature against that
    key alone would accept a forgery signed with anyone's key. Shared by REST, A2A and MCP.
    """
    signature_ok = verify_attestation(att)
    issued_by_xrypto = att.get("issuer_public_key") == svc.public_key
    return {"valid": signature_ok and issued_by_xrypto, "signature_ok": signature_ok,
            "issued_by_xrypto": issued_by_xrypto}


@app.post("/v1/attestations/verify")
def check_attestation(a: AttestationIn):
    return check_xrypto_attestation(a.attestation)


@app.get("/v1/public-key")
def public_key():
    return {"ed25519": svc.public_key}


# ---------------------------------------------------------------- live telemetry
VERDICT_STAGES = ("released", "refunded", "disputed")


def _summarize(rows: list) -> dict:
    """Operational figures computed from real job records; nothing here is estimated."""
    verdicts = passes = fails = disputes = auto = 0
    refunded = paid_on_fail = paid = 0
    latencies = []
    for _, job in rows:
        for a in job.get("attempts", []):
            att = a.get("attestation")
            if not att:
                continue
            verdicts += 1
            if att["verdict"] == "PASS":
                passes += 1
            else:
                fails += 1
                paid_on_fail += a["escrow"].get("agent_payout_cents", 0)
            if a["outcome"] in ("released", "refunded"):
                auto += 1
            elif a["outcome"] == "disputed":
                disputes += 1
            refunded += a["escrow"].get("refunded_cents", 0)
            paid += a["escrow"].get("agent_payout_cents", 0)
        ev = job.get("events", [])
        for i, e in enumerate(ev):            # verifying -> verdict, per attempt
            if e["stage"] == "verifying":
                nxt = next((x for x in ev[i + 1:] if x["stage"] in VERDICT_STAGES), None)
                if nxt:
                    latencies.append(round((nxt["s"] - e["s"]) * 1000))
    latencies.sort()
    median = latencies[len(latencies) // 2] if latencies else None
    return {"verdicts": verdicts, "passed": passes, "failed": fails, "disputed": disputes,
            "auto_settled_pct": round(100 * auto / verdicts, 1) if verdicts else None,
            "median_verification_ms": median, "paid_to_agents_cents": paid,
            "paid_out_on_failed_work_cents": paid_on_fail, "refunded_to_buyers_cents": refunded}


_stats_cache: dict = {"at": 0.0, "data": None}


@app.get("/v1/stats")
def stats():
    """Live settlement telemetry for the site ticker. Cached for 30 seconds."""
    now = time.time()
    if _stats_cache["data"] and now - _stats_cache["at"] < 30:
        return _stats_cache["data"]
    midnight = now - (now % 86400)                         # UTC day
    all_rows = store.jobs_since(0)
    today = [r for r in all_rows if r[0] >= midnight]
    data = {"today": _summarize(today), "all_time": _summarize(all_rows),
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
            "definitions": {
                "verdicts": "attempts that received a signed PASS or FAIL attestation",
                "auto_settled_pct": "verdicts settled automatically (paid or refunded) rather than held in dispute",
                "median_verification_ms": "time from the start of independent checks to the verdict",
                "paid_out_on_failed_work_cents": "money released to agents on attempts that failed verification",
            }}
    _stats_cache.update(at=now, data=data)
    return data


# ---------------------------------------------------------------- public demo
@app.get("/v1/demo/presets")
def demo_presets():
    return {"presets": public_presets(), "per_visitor_per_day": DEMO_PER_CLIENT}


class DemoIn(BaseModel):
    preset: str


def _client_id(request: Request) -> str:
    # Netlify's proxy passes the visitor's address in X-Nf-Client-Connection-Ip; otherwise use X-Forwarded-For.
    ip = (request.headers.get("x-nf-client-connection-ip")
          or request.headers.get("x-forwarded-for", "").split(",")[0].strip()
          or (request.client.host if request.client else "unknown"))
    return hashlib.sha256(ip.encode()).hexdigest()[:16]  # store a hash, not the address


@app.post("/v1/demo/run", status_code=202)
def demo_run(d: DemoIn, request: Request):
    return start_demo(d.preset, _client_id(request))


def _check_caps(client: str):
    mine, total = store.bump_usage(client)
    if mine > DEMO_PER_CLIENT:
        raise HTTPException(429, f"You've used today's {DEMO_PER_CLIENT} demo runs. Come back tomorrow, "
                                 "or ask hello@9ailab.com for API access.")
    if total > DEMO_DAILY_CAP:
        raise HTTPException(429, "Today's demo runs are used up. They reset at midnight UTC.")


def start_demo(preset: str, client: str) -> dict:
    """Shared by REST, A2A and MCP: one capped public demo run."""
    p = PRESETS.get(preset)
    if not p:
        raise HTTPException(404, "Unknown preset.")
    _check_caps(client)
    task = Task(f"Implement {p['function']}()", "Implement this Python function to spec", "spec/function",
                {"function": p["function"], "description": p["description"], "examples": p["examples"]},
                500, 300, {"hidden_tests": p["hidden_tests"]}, 2, p["routing"], "xrypto.io visitor")
    return submit(task, f"Live demo: {p['label']}")


# ---------------------------------------------------------------- visitor tasks
import builtins as _builtins  # noqa: E402
import keyword as _keyword  # noqa: E402

RAISES = "raises ValueError"


class CustomIn(BaseModel):
    function: str = Field(pattern=r"^[a-z_][a-z0-9_]{1,39}$", description="Python function name")
    description: str = Field(min_length=30, max_length=1200, description="What the function must do")
    examples: list[list[Any]] = Field(min_length=3, max_length=10,
                                      description='[input, expected] pairs; expected may be "raises ValueError"')
    hidden: list[int] = Field(min_length=1, description="Indexes of examples held back as hidden tests")
    routing: Literal["best_value", "quality"] = "best_value"


def _scalar(v, what: str):
    if isinstance(v, str):
        if len(v) > 200:
            raise HTTPException(422, f"Each {what} must be at most 200 characters.")
    elif isinstance(v, bool) or v is None:
        pass
    elif isinstance(v, (int, float)):
        if abs(v) > 1e15:
            raise HTTPException(422, f"Each {what} must be a reasonable number.")
    else:
        raise HTTPException(422, f"Each {what} must be text, a number, true/false or null.")


def start_custom(c: CustomIn, client: str) -> dict:
    """A visitor's own function-to-spec task: validated, capped like the demo, verified the same way."""
    if _keyword.iskeyword(c.function) or hasattr(_builtins, c.function):
        raise HTTPException(422, "Pick a function name that isn't a Python keyword or built-in.")
    for ex in c.examples:
        if len(ex) != 2:
            raise HTTPException(422, "Each example needs an input and an expected result.")
        _scalar(ex[0], "input"); _scalar(ex[1], "expected result")
    hidden = sorted(set(c.hidden))
    if any(i < 0 or i >= len(c.examples) for i in hidden):
        raise HTTPException(422, "Hidden tests must point at your examples.")
    if len(hidden) >= len(c.examples):
        raise HTTPException(422, "Leave at least one example visible so the agents know the format.")
    _check_caps(client)
    visible = [ex for i, ex in enumerate(c.examples) if i not in hidden]
    task = Task(f"Implement {c.function}()", "Implement this Python function to spec", "spec/function",
                {"function": c.function, "description": c.description, "examples": visible},
                500, 300, {"hidden_tests": [list(ex) for ex in c.examples]}, 2, c.routing, "xrypto.io visitor (own task)")
    return submit(task, f"Visitor task: {c.function}")


@app.post("/v1/demo/custom", status_code=202)
def demo_custom(c: CustomIn, request: Request):
    return start_custom(c, _client_id(request))


# ---------------------------------------------------------------- task board
CATEGORY = {"spec/function": "Function to spec", "text/invoice": "Invoice extraction",
            "text/csv": "Contact de-duplication", "text/plain": "Text task"}
_board_cache: dict = {"at": 0.0, "data": None}


def _board_item(created: float, job: dict) -> dict | None:
    done = [a for a in job.get("attempts", []) if a.get("attestation")]
    if not done:
        return None
    last = done[-1]
    scen = job.get("scenario", "")
    source = ("Demo preset" if scen.startswith("Live demo") else
              "Visitor's own task" if scen.startswith("Visitor task") else "Agent via API")
    ev = job.get("events", [])
    ms = None
    for i, e in enumerate(ev):
        if e["stage"] == "verifying":
            nxt = next((x for x in ev[i + 1:] if x["stage"] in VERDICT_STAGES), None)
            if nxt:
                ms = round((nxt["s"] - e["s"]) * 1000)
    card = svc.cards.get(last.get("agent"), {})
    return {
        "category": CATEGORY.get(job.get("task", {}).get("input_kind"), "Task"),
        "source": source,
        "verdict": last["attestation"]["verdict"],
        "outcome": last.get("outcome"),
        "agent": last.get("agent"),
        "engine": card.get("engine") or ("Fixed logic" if card else None),
        "attempts": len(done),
        "verification_ms": ms,
        "paid_cents": sum(a["escrow"].get("agent_payout_cents", 0) for a in done),
        "refunded_cents": sum(a["escrow"].get("refunded_cents", 0) for a in done),
        "settled_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(created + (ev[-1]["s"] if ev else 0))),
    }


@app.get("/v1/board")
def board():
    """Recently settled tasks for the public board. No task text, buyer or visitor details. Cached 15s."""
    now = time.time()
    if _board_cache["data"] and now - _board_cache["at"] < 15:
        return _board_cache["data"]
    items = []
    for created, job in store.jobs_since(now - 30 * 86400, limit=200):
        it = _board_item(created, job)
        if it:
            items.append(it)
        if len(items) >= 12:
            break
    data = {"items": items, "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))}
    _board_cache.update(at=now, data=data)
    return data


# ---------------------------------------------------------------- Pub/Sub push
@app.post("/internal/run-job")
def run_job(request: Request, body: dict):
    if QUEUE_MODE == "pubsub":
        _verify_push(request)
    try:
        job_id = json.loads(base64.b64decode(body["message"]["data"]))["job_id"]
    except Exception:
        return {"ignored": "malformed message"}  # ack so it is not redelivered forever
    execute(job_id)
    return {"ok": True}


def _verify_push(request: Request):
    import google.auth.transport.requests
    import google.oauth2.id_token
    auth = request.headers.get("authorization", "")
    if not auth.startswith("Bearer "):
        raise HTTPException(401, "missing token")
    try:
        claims = google.oauth2.id_token.verify_oauth2_token(
            auth[7:], google.auth.transport.requests.Request(), audience=os.environ["PUSH_AUDIENCE"])
    except Exception:
        raise HTTPException(401, "invalid token")
    if claims.get("email") != os.environ.get("PUSH_SA_EMAIL"):
        raise HTTPException(403, "wrong sender")


# ---------------------------------------------------------------- agent protocols (A2A, MCP)
from protocols import router as protocols_router  # noqa: E402  (needs the names defined above)

app.include_router(protocols_router)
