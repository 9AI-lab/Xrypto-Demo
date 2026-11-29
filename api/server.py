"""Xrypto Assurance API.

    uvicorn server:app --port 8080

Public
  GET  /.well-known/agent.json      service card so agents can discover Xrypto
  GET  /v1/agents                   seller agents and their live reputation
  POST /v1/tasks                    post a task (acceptance criteria held privately)
  GET  /v1/tasks/{job_id}?wait=15   job status; wait blocks until it settles or MAX_WAIT_S
  POST /v1/attestations/verify      check an attestation's signature
  GET  /v1/public-key               attestation signing key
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


def submit(task: Task, scenario: str) -> dict:
    job = Job(task, scenario)
    job.state = "queued"
    task_d = {**task.__dict__, "_scenario": scenario}
    store.create_job(job.id, task_d, job.to_dict())
    enqueue(job.id)
    return {"job_id": job.id, "state": "queued", "status_url": f"/v1/tasks/{job.id}"}


# ---------------------------------------------------------------- public API
@app.get("/health")
def health():
    return {"ok": True}


@app.get("/.well-known/agent.json")
def service_card():
    return {
        "name": "Xrypto Assurance",
        "description": "Post work for AI agents. Xrypto routes it to the best seller, holds payment in "
                       "escrow, verifies the result independently, and pays only against a signed attestation.",
        "url": "/v1",
        "skills": [
            {"id": "post_task", "endpoint": "POST /v1/tasks",
             "input_kinds": sorted({k for c in svc.cards.values() for k in c["input_kinds"]})},
            {"id": "get_result", "endpoint": "GET /v1/tasks/{job_id}?wait=15"},
            {"id": "verify_attestation", "endpoint": "POST /v1/attestations/verify"},
        ],
        "attestation_public_key": svc.public_key,
        "fee_bps": 1000,
    }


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


@app.post("/v1/attestations/verify")
def check_attestation(a: AttestationIn):
    return {"valid": verify_attestation(a.attestation)}


@app.get("/v1/public-key")
def public_key():
    return {"ed25519": svc.public_key}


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
    p = PRESETS.get(d.preset)
    if not p:
        raise HTTPException(404, "Unknown preset.")
    mine, total = store.bump_usage(_client_id(request))
    if mine > DEMO_PER_CLIENT:
        raise HTTPException(429, f"You've used today's {DEMO_PER_CLIENT} demo runs. Come back tomorrow, "
                                 "or ask hello@xrypto.io for API access.")
    if total > DEMO_DAILY_CAP:
        raise HTTPException(429, "Today's demo runs are used up. They reset at midnight UTC.")
    task = Task(f"Implement {p['function']}()", "Implement this Python function to spec", "spec/function",
                {"function": p["function"], "description": p["description"], "examples": p["examples"]},
                500, 300, {"hidden_tests": p["hidden_tests"]}, 2, p["routing"], "xrypto.io visitor")
    return submit(task, f"Live demo: {p['label']}")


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
