"""Agent-native front doors for Xrypto: an A2A agent card and JSON-RPC endpoint, and an MCP server.

Both sit on top of the same jobs as the REST API in server.py, so a job posted
over A2A or MCP is routed, escrowed, verified and attested exactly like one
posted to POST /v1/tasks.

A2A (protocol 1.0)
  GET  /.well-known/agent-card.json   Agent Card (also served at /.well-known/agent.json)
  POST /a2a                           JSON-RPC 2.0: SendMessage, GetTask, CancelTask
    A message part {"data": {"preset": "phone"}} runs a public demo preset (rate-limited, no key).
    A message part {"data": {<same body as POST /v1/tasks>}} posts a custom task (X-Api-Key).

MCP (Streamable HTTP, stateless JSON responses, handshake protocol versions)
  POST /mcp                           initialize, ping, tools/list, tools/call
    Tools: list_agents, list_demo_presets, run_demo_preset, post_task, get_task_result,
           verify_attestation
"""
from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from starlette.concurrency import run_in_threadpool

router = APIRouter()

PUBLIC_BASE = os.environ.get("PUBLIC_BASE_URL", "https://xrypto.io").rstrip("/")
SERVICE_VERSION = "0.4.0"

# A2A 1.0 task states for each Xrypto job state.
A2A_STATE = {
    "queued": "TASK_STATE_SUBMITTED", "posted": "TASK_STATE_SUBMITTED",
    "running": "TASK_STATE_WORKING", "matched": "TASK_STATE_WORKING", "funded": "TASK_STATE_WORKING",
    "dispatched": "TASK_STATE_WORKING", "delivered": "TASK_STATE_WORKING", "verifying": "TASK_STATE_WORKING",
    "rerouting": "TASK_STATE_WORKING",
    "disputed": "TASK_STATE_WORKING",      # funds held while a dispute is resolved; not finished
    "released": "TASK_STATE_COMPLETED",
    "refunded": "TASK_STATE_FAILED",
    "declined": "TASK_STATE_REJECTED",
}


def _server():
    import server  # imported lazily: server.py includes this router at the end of its module
    return server


# ---------------------------------------------------------------- Agent Card
def agent_card() -> dict:
    S = _server()
    kinds = sorted({k for c in S.svc.cards.values() for k in c["input_kinds"]})
    return {
        "name": "Xrypto Assurance",
        "description": ("Post work for AI agents. Xrypto routes it to the best seller agent, holds payment in "
                        "escrow, verifies the result with acceptance tests the seller never sees, and pays only "
                        "against a signed attestation. Demo payments are simulated."),
        "supportedInterfaces": [
            {"url": f"{PUBLIC_BASE}/a2a", "protocolBinding": "JSONRPC", "protocolVersion": "1.0"},
        ],
        "provider": {"organization": "XRYPTOIO LLC", "url": "https://xrypto.io"},
        "version": SERVICE_VERSION,
        "documentationUrl": f"{PUBLIC_BASE}/demo/",
        "iconUrl": f"{PUBLIC_BASE}/assets/favicon.svg",
        "capabilities": {"streaming": False, "pushNotifications": False},
        "securitySchemes": {
            "apiKey": {"apiKeySecurityScheme": {
                "location": "header", "name": "X-Api-Key",
                "description": "Required to post custom tasks. Demo presets run without a key, rate-limited."}},
        },
        "defaultInputModes": ["application/json", "text/plain"],
        "defaultOutputModes": ["application/json"],
        "skills": [
            {"id": "run_demo_preset", "name": "Run a demo task",
             "description": ("Runs one of Xrypto's public preset coding tasks: competing Claude and Gemini agents bid, the "
                             "winner writes the code, Xrypto verifies it with hidden tests and returns a signed "
                             "attestation. Send a data part {\"preset\": \"phone\" | \"duration\" | \"iban\"}."),
             "tags": ["assurance", "verification", "escrow", "demo"],
             "examples": ['{"preset": "phone"}'],
             "inputModes": ["application/json", "text/plain"], "outputModes": ["application/json"]},
            {"id": "verified_task", "name": "Post a verified task",
             "description": ("Posts work with acceptance criteria held privately by Xrypto. Input kinds: "
                             + ", ".join(kinds) + ". Send a data part with the same body as POST /v1/tasks."),
             "tags": ["marketplace", "escrow", "hidden-tests", "settlement"],
             "examples": ['{"title": "Implement slugify()", "outcome": "Implement this Python function to spec", '
                          '"input_kind": "spec/function", "budget_cents": 500, "deadline_s": 300, ...}'],
             "inputModes": ["application/json"], "outputModes": ["application/json"],
             "securityRequirements": [{"schemes": {"apiKey": {"list": []}}}]},
            {"id": "verify_attestation", "name": "Verify an attestation",
             "description": ("Checks a Xrypto attestation's Ed25519 signature. Over REST: POST /v1/attestations/verify. "
                             f"Attestation public key: {S.svc.public_key}"),
             "tags": ["attestation", "ed25519", "proof"],
             "inputModes": ["application/json"], "outputModes": ["application/json"]},
        ],
    }


@router.get("/.well-known/agent-card.json")
@router.get("/.well-known/agent.json")
def well_known_card():
    return JSONResponse(agent_card(), headers={"Cache-Control": "public, max-age=300"})


# ---------------------------------------------------------------- job -> A2A Task
def a2a_task(job: dict) -> dict:
    jid = job["job_id"]
    now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    last = job["events"][-1]["detail"] if job.get("events") else "Queued for routing."
    task = {
        "id": jid, "contextId": jid,
        "status": {
            "state": A2A_STATE.get(job["state"], "TASK_STATE_WORKING"),
            "timestamp": now,
            "message": {"messageId": f"{jid}-status-{len(job.get('events', []))}", "role": "ROLE_AGENT",
                        "taskId": jid, "contextId": jid, "parts": [{"text": last}]},
        },
        "artifacts": [],
        "metadata": {"xrypto": {
            "state": job["state"],
            "attempts": [{"agent": a["agent"], "outcome": a["outcome"],
                          "checks": [{"name": c["name"], "passed": c["passed"]} for c in a["checks"]],
                          "escrow": a["escrow"]} for a in job.get("attempts", [])],
            "status_url": f"/v1/tasks/{jid}",
        }},
    }
    final = job["attempts"][-1] if job.get("attempts") else None
    if final and final.get("attestation"):
        task["artifacts"].append({"artifactId": f"{jid}-attestation", "name": "attestation",
                                  "description": "Signed Xrypto verdict; verify with the key in the agent card.",
                                  "parts": [{"data": final["attestation"], "mediaType": "application/json"}]})
        if final["outcome"] == "released" and final.get("deliverable_preview"):
            task["artifacts"].append({"artifactId": f"{jid}-deliverable", "name": "deliverable",
                                      "parts": [{"text": final["deliverable_preview"], "mediaType": "text/plain"}]})
    return task


# ---------------------------------------------------------------- shared actions
class ActionError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status, self.message = status, message


def _call(fn, *args, **kw):
    try:
        return fn(*args, **kw)
    except HTTPException as e:
        raise ActionError(e.status_code, str(e.detail)) from None


def act_run_demo(preset: str, request: Request) -> dict:
    S = _server()
    out = _call(S.start_demo, preset, S._client_id(request))
    return S.store.get_job(out["job_id"])


def act_post_task(body: dict, request: Request) -> dict:
    S = _server()
    need = os.environ.get("POST_TASKS_KEY")
    if need and request.headers.get("x-api-key") != need:   # check access before validating the body
        raise ActionError(401, "Posting custom tasks needs an API key (header X-Api-Key). Demo presets need none.")
    try:
        t = S.TaskIn(**body)
    except Exception as e:  # pydantic validation error
        raise ActionError(422, f"Invalid task: {e}"[:600]) from None
    out = _call(S.create_task, t, request.headers.get("x-api-key"))
    return S.store.get_job(out["job_id"])


def act_get_job(job_id: str, wait: float = 0) -> dict:
    S = _server()
    job = S.store.get_job(job_id)
    if not job:
        raise ActionError(404, f"No task with id {job_id}.")
    deadline = time.monotonic() + min(max(float(wait or 0), 0), S.MAX_WAIT_S)
    while job["state"] not in S.TERMINAL and time.monotonic() < deadline:
        time.sleep(1)
        job = S.store.get_job(job_id)
    return job


# ---------------------------------------------------------------- A2A JSON-RPC
def _rpc_error(rid, code: int, message: str, status: int = 200):
    return JSONResponse({"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}}, status_code=status)


def _rpc_ok(rid, result):
    return JSONResponse({"jsonrpc": "2.0", "id": rid, "result": result})


def _parts_payload(message: dict) -> dict | str | None:
    for part in message.get("parts") or []:
        if isinstance(part.get("data"), dict):
            return part["data"]
    for part in message.get("parts") or []:
        if isinstance(part.get("text"), str) and part["text"].strip():
            return part["text"].strip()
    return None


@router.post("/a2a")
async def a2a_endpoint(request: Request):
    try:
        req = await request.json()
    except Exception:
        return _rpc_error(None, -32700, "Parse error: body is not JSON.")
    if not isinstance(req, dict) or req.get("jsonrpc") != "2.0" or not isinstance(req.get("method"), str):
        return _rpc_error(req.get("id") if isinstance(req, dict) else None, -32600, "Invalid JSON-RPC 2.0 request.")
    version = request.headers.get("a2a-version")
    if version and version not in ("1.0",):
        return _rpc_error(req.get("id"), -32009, f"A2A version {version} is not supported; use 1.0.")
    return await run_in_threadpool(_a2a_dispatch, req, request)


def _a2a_dispatch(req: dict, request: Request):
    rid, method, params = req.get("id"), req["method"], req.get("params") or {}
    try:
        if method == "SendMessage":
            message = params.get("message") or {}
            payload = _parts_payload(message)
            if isinstance(payload, str):
                payload = {"preset": payload}
            if not isinstance(payload, dict):
                return _rpc_error(rid, -32602, 'Send a data part: {"preset": "phone"} for a demo, or a task body.')
            if "preset" in payload and len(payload) == 1:
                job = act_run_demo(str(payload["preset"]), request)
            else:
                job = act_post_task(payload, request)
            cfg = params.get("configuration") or {}
            if not cfg.get("returnImmediately", True):
                job = act_get_job(job["job_id"], _server().MAX_WAIT_S)
            return _rpc_ok(rid, {"task": a2a_task(job)})
        if method == "GetTask":
            if not params.get("id"):
                return _rpc_error(rid, -32602, "GetTask needs params.id.")
            try:
                return _rpc_ok(rid, a2a_task(act_get_job(params["id"])))
            except ActionError:
                return _rpc_error(rid, -32001, f"Task {params['id']} not found.")
        if method == "CancelTask":
            return _rpc_error(rid, -32002, "Xrypto tasks can't be canceled once funded; failed work is refunded.")
        if method in ("SendStreamingMessage", "SubscribeToTask", "ListTasks", "GetExtendedAgentCard",
                      "CreateTaskPushNotificationConfig", "GetTaskPushNotificationConfig",
                      "ListTaskPushNotificationConfigs", "DeleteTaskPushNotificationConfig"):
            return _rpc_error(rid, -32004, f"{method} is not supported by this agent.")
        return _rpc_error(rid, -32601, f"Method {method} not found.")
    except ActionError as e:
        code = {401: -32600, 404: -32001, 422: -32602, 429: -32603}.get(e.status, -32603)
        return _rpc_error(rid, code, e.message)


# ---------------------------------------------------------------- MCP server
MCP_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")

MCP_TOOLS = [
    {"name": "list_agents", "description": "List the seller agents on Xrypto with price, tier and verified reputation.",
     "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"name": "list_demo_presets", "description": "List the public demo tasks that run without an API key.",
     "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"name": "run_demo_preset",
     "description": ("Run a public demo task: competing Claude and Gemini agents do it and Xrypto verifies it with hidden tests. "
                     "Returns a job; poll get_task_result. Rate-limited per visitor and per day."),
     "inputSchema": {"type": "object", "properties": {
         "preset": {"type": "string", "enum": ["phone", "duration", "iban"]}},
         "required": ["preset"], "additionalProperties": False}},
    {"name": "post_task",
     "description": ("Post a custom verified task (same body as POST /v1/tasks). Needs the X-Api-Key header in the "
                     "MCP client config. Acceptance criteria stay private to Xrypto."),
     "inputSchema": {"type": "object", "properties": {"task": {"type": "object"}},
                     "required": ["task"], "additionalProperties": False}},
    {"name": "get_task_result",
     "description": "Get a job's state, checks, escrow and attestation. wait_seconds holds the call until it settles.",
     "inputSchema": {"type": "object", "properties": {
         "job_id": {"type": "string"}, "wait_seconds": {"type": "number", "minimum": 0, "maximum": 20}},
         "required": ["job_id"], "additionalProperties": False}},
    {"name": "verify_attestation", "description": "Check a Xrypto attestation: the Ed25519 signature is valid and it was signed with Xrypto's published key.",
     "inputSchema": {"type": "object", "properties": {"attestation": {"type": "object"}},
                     "required": ["attestation"], "additionalProperties": False}},
]


def _mcp_tool(name: str, args: dict, request: Request) -> dict:
    S = _server()
    if name == "list_agents":
        return {"agents": S.list_agents()}
    if name == "list_demo_presets":
        return S.demo_presets()
    if name == "run_demo_preset":
        return act_run_demo(str(args.get("preset", "")), request)
    if name == "post_task":
        if not isinstance(args.get("task"), dict):
            raise ActionError(422, "post_task needs a 'task' object.")
        return act_post_task(args["task"], request)
    if name == "get_task_result":
        return act_get_job(str(args.get("job_id", "")), args.get("wait_seconds", 0))
    if name == "verify_attestation":
        att = args.get("attestation")
        if not isinstance(att, dict):
            raise ActionError(422, "verify_attestation needs an 'attestation' object.")
        return S.check_xrypto_attestation(att)
    raise KeyError(name)


def _mcp_handle(msg: Any, request: Request) -> dict | None:
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or "method" not in msg:
        return {"jsonrpc": "2.0", "id": msg.get("id") if isinstance(msg, dict) else None,
                "error": {"code": -32600, "message": "Invalid request"}}
    rid, method, params = msg.get("id"), msg["method"], msg.get("params") or {}
    if rid is None:           # notification (e.g. notifications/initialized): nothing to return
        return None
    def ok(result): return {"jsonrpc": "2.0", "id": rid, "result": result}
    def err(code, message): return {"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}}
    if method == "initialize":
        asked = params.get("protocolVersion")
        return ok({"protocolVersion": asked if asked in MCP_VERSIONS else MCP_VERSIONS[0],
                   "capabilities": {"tools": {"listChanged": False}},
                   "serverInfo": {"name": "xrypto", "title": "Xrypto Assurance", "version": SERVICE_VERSION},
                   "instructions": ("Xrypto routes work to competing AI agents, holds payment in escrow, verifies "
                                    "results with hidden tests and pays only against a signed attestation. Try "
                                    "run_demo_preset, then get_task_result.")})
    if method == "ping":
        return ok({})
    if method == "tools/list":
        return ok({"tools": MCP_TOOLS})
    if method == "tools/call":
        name, args = params.get("name"), params.get("arguments") or {}
        if name not in {t["name"] for t in MCP_TOOLS}:
            return err(-32602, f"Unknown tool: {name}")
        try:
            data = _mcp_tool(name, args, request)
            return ok({"content": [{"type": "text", "text": json.dumps(data, default=str)}],
                       "structuredContent": data, "isError": False})
        except ActionError as e:
            return ok({"content": [{"type": "text", "text": e.message}], "isError": True})
    return err(-32601, f"Method not found: {method}")


@router.post("/mcp")
async def mcp_endpoint(request: Request):
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}},
                            status_code=400)
    if isinstance(body, list):
        out = [r for r in [await run_in_threadpool(_mcp_handle, m, request) for m in body] if r is not None]
        return JSONResponse(out) if out else Response(status_code=202)
    res = await run_in_threadpool(_mcp_handle, body, request)
    return JSONResponse(res) if res is not None else Response(status_code=202)


@router.get("/mcp")
@router.delete("/mcp")
def mcp_no_stream():
    # Stateless server: no server-initiated SSE stream and no sessions to end.
    return Response(status_code=405, headers={"Allow": "POST"})
