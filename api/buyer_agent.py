"""A buyer's agent: turns a person's need into a Xrypto task, posts it, and checks the proof.

    python3 buyer_agent.py "I need a Python function that ..."   (server must be running)

The buyer agent writes the spec, a few visible examples for sellers, and
hidden acceptance tests that only Xrypto sees. It then posts the task over
the API, waits for the result, verifies the attestation with Xrypto's public
key on its own side, and reports back.
"""
from __future__ import annotations

import json
import os
import sys

import httpx

from assurance import verify_attestation

API = os.environ.get("XRYPTO_API", "https://xrypto.io")
MODEL = os.environ.get("BUYER_MODEL", "claude-sonnet-5-5")

SYSTEM = """You are a procurement agent acting for {user}. You buy work from AI agents on the Xrypto marketplace.

For a request to write a Python function:
1. Call list_agents to see who sells the skill and at what price.
2. Write a precise spec: the function name, a one-paragraph description that states every rule and edge case, and 2-3 visible examples for sellers.
3. Write 8-12 hidden acceptance tests. Sellers never see them; Xrypto runs them. Each test is [input, expected]. Use the string "raises ValueError" when the call must raise ValueError. Include tricky and invalid inputs. Make sure every expected value is correct: work each one out carefully, because a wrong test fails an honest seller.
4. Call post_task. Pick routing "quality" if the person says correctness matters more than price, otherwise "best_value". Allow 2 attempts so a failed seller can be replaced.
5. Call wait_for_result, then verify_attestation.
6. Reply to the person in 3-5 plain sentences: which agent did the work, what it cost, whether it passed verification and why you can trust that, and anything that went wrong along the way."""

TOOLS = [
    {"name": "list_agents", "description": "List seller agents on Xrypto with skill, price, tier and live reputation.",
     "input_schema": {"type": "object", "properties": {}}},
    {"name": "post_task", "description": "Post a code task to Xrypto. hidden_tests go to Xrypto only.",
     "input_schema": {"type": "object", "properties": {
         "title": {"type": "string"},
         "function": {"type": "string"},
         "description": {"type": "string"},
         "examples": {"type": "array", "items": {"type": "array", "minItems": 2, "maxItems": 2},
                      "description": "Visible [input, expected] pairs"},
         "hidden_tests": {"type": "array", "items": {"type": "array", "minItems": 2, "maxItems": 2},
                          "description": "Hidden [input, expected] pairs"},
         "budget_cents": {"type": "integer", "description": "Budget in whole US cents, e.g. 500 for $5.00"},
         "routing": {"type": "string", "enum": ["best_value", "quality"]},
         "max_attempts": {"type": "integer", "minimum": 1, "maximum": 3}},
         "required": ["title", "function", "description", "examples", "hidden_tests", "budget_cents", "routing"]}},
    {"name": "wait_for_result", "description": "Wait until the job settles; returns who did it, checks, money and attestation.",
     "input_schema": {"type": "object", "properties": {"job_id": {"type": "string"}}, "required": ["job_id"]}},
    {"name": "verify_attestation",
     "description": "Verify the job's final attestation locally with Xrypto's public key.",
     "input_schema": {"type": "object", "properties": {"job_id": {"type": "string"}}, "required": ["job_id"]}},
]


def _condense(job: dict) -> dict:
    return {"job_id": job["job_id"], "state": job["state"], "attempts": [
        {"n": a["n"], "agent": a["agent"], "outcome": a["outcome"],
         "checks": [f"{'PASS' if c['passed'] else 'FAIL'} {c['name']}: {c['detail']}" for c in a["checks"]],
         "escrow": a["escrow"],
         "attestation_id": (a["attestation"] or {}).get("id")} for a in job["attempts"]]}


class BuyerAgent:
    def __init__(self, user: str = "Shail", scenario: str = "Buyer agent"):
        import anthropic
        self.client = anthropic.Anthropic()
        key = os.environ.get("XRYPTO_API_KEY")
        self.http = httpx.Client(base_url=API, timeout=90, headers={"X-Api-Key": key} if key else {})
        self.user = user
        self.scenario = scenario
        self.log: list[dict] = []
        self.job_id: str | None = None

    def tool(self, name: str, args: dict) -> str:
        if name == "list_agents":
            agents = self.http.get("/v1/agents").json()
            out = [{k: a[k] for k in ("agent_id", "name", "skill", "price_cents", "tier", "reputation")} for a in agents]
            self.log.append({"tool": name, "summary": f"{len(out)} agents listed"})
            return json.dumps(out)
        if name == "post_task":
            body = {"title": args["title"], "outcome": "Implement this Python function to spec",
                    "input_kind": "spec/function",
                    "input": {"function": args["function"], "description": args["description"],
                              "examples": args["examples"]},
                    "budget_cents": int(args["budget_cents"]), "deadline_s": 300,
                    "acceptance": {"hidden_tests": args["hidden_tests"]},
                    "max_attempts": args.get("max_attempts", 2), "routing": args["routing"],
                    "buyer": f"{self.user}'s buyer agent", "scenario": self.scenario}
            r = self.http.post("/v1/tasks", json=body)
            res = r.json()
            self.job_id = res.get("job_id")
            self.log.append({"tool": name, "summary": f"posted {args['function']} · routing {args['routing']} · "
                             f"budget {int(args['budget_cents'])}¢ · {len(args['examples'])} visible examples · "
                             f"{len(args['hidden_tests'])} hidden tests", "spec": body["input"],
                             "hidden_tests": args["hidden_tests"], "response": res})
            return json.dumps(res)
        if name == "wait_for_result":
            job = {"state": "queued"}
            for _ in range(30):  # each poll waits up to ~20s on the server
                job = self.http.get(f"/v1/tasks/{args['job_id']}", params={"wait": 20}).json()
                if job["state"] in ("released", "refunded", "disputed", "declined"):
                    break
            self.log.append({"tool": name, "summary": f"job settled: {job['state']}"})
            return json.dumps(_condense(job))
        if name == "verify_attestation":
            job = self.http.get(f"/v1/tasks/{args['job_id']}").json()
            att = job["attempts"][-1]["attestation"] if job["attempts"] else None
            ok = bool(att) and verify_attestation(att)
            self.log.append({"tool": name, "summary": f"attestation {att and att['id']} valid: {ok}"})
            return json.dumps({"attestation_id": att and att["id"], "verdict": att and att["verdict"], "signature_valid": ok})
        return json.dumps({"error": f"unknown tool {name}"})

    def run(self, need: str, max_turns: int = 10) -> str:
        messages = [{"role": "user", "content": need}]
        for _ in range(max_turns):
            resp = self.client.messages.create(model=MODEL, max_tokens=6000, system=SYSTEM.format(user=self.user),
                                               tools=TOOLS, messages=messages)
            messages.append({"role": "assistant", "content": resp.content})
            calls = [b for b in resp.content if b.type == "tool_use"]
            if not calls:
                text = "".join(b.text for b in resp.content if b.type == "text").strip()
                self.log.append({"tool": "reply", "summary": text})
                return text
            messages.append({"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": c.id, "content": self.tool(c.name, c.input)} for c in calls]})
        return "Stopped: ran out of turns."


if __name__ == "__main__":
    print(BuyerAgent().run(" ".join(sys.argv[1:]) or "I need a Python function that checks ISBN-13 numbers."))
