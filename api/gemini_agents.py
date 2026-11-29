"""A Gemini coding agent (Google AI Studio key) competing on the code.function skill.

Same contract as the Claude agents: it gets the signed task envelope, can test
its code against the visible examples (never the buyer's hidden tests), submits,
and signs what it submits with its own key. Xrypto verifies it exactly the same way.

Talks to the Gemini API over REST with httpx, which the demo already depends on,
so no new package is needed. Needs GEMINI_API_KEY (from Google AI Studio).
XRYPTO_FAKE_LLM=1 swaps in canned code for offline plumbing tests.
"""
from __future__ import annotations

import os
import time

import httpx

from agents import Agent, Delivery
from claude_agents import SYSTEM, TOOLS, _fake, _summarize, _task_text
from sandbox import run_cases

API = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

# Gemini's function declarations take the same JSON schema the Claude tools use.
DECLARATIONS = [{"name": t["name"], "description": t["description"], "parameters": t["input_schema"]}
                for t in TOOLS]


class GeminiCodeAgent(Agent):
    def __init__(self, *args, model: str, max_turns: int = 4, tier: str = "standard",
                 transport: httpx.BaseTransport | None = None, **kw):
        super().__init__(*args, tier=tier, **kw)
        self.model = model
        self.max_turns = max_turns
        self._transport = transport  # tests inject a mock; production uses the network

    def card(self) -> dict:
        return {**super().card(), "model": self.model, "engine": "Gemini",
                "powered_by": "Gemini (Google AI Studio API)"}

    def handle(self, envelope: dict) -> Delivery:
        spec = envelope["input"]
        t0 = time.perf_counter()
        if os.environ.get("XRYPTO_FAKE_LLM") == "1":
            code, notes, steps, usage, err = _fake("B4", spec["function"]), "fake", [], {}, None
            model = "FAKE (offline plumbing test)"
        else:
            code, notes, steps, usage, err = self._run_gemini(envelope)
            model = self.model
        self_test = _summarize(run_cases(code, spec["function"], spec["examples"])) if code else "nothing submitted"
        report = {
            "status": "complete" if code and not err else "failed",
            "model": model,
            "claim": f"self-test on visible examples: {self_test.splitlines()[0]}",
            "notes": notes,
            "turns": len(steps),
            "tokens": usage,
            "seconds": round(time.perf_counter() - t0, 1),
        }
        if err:
            report["error"] = err
        d = Delivery(envelope["job_id"], self.agent_id, "text/x-python", (code or "").encode(), report)
        d.steps = steps
        return self._sign(d)

    def _call(self, client: httpx.Client, contents: list, force_submit: bool) -> dict:
        body = {
            "systemInstruction": {"parts": [{"text": SYSTEM.format(name=self.name)}]},
            "contents": contents,
            "tools": [{"functionDeclarations": DECLARATIONS}],
            "toolConfig": {"functionCallingConfig":
                           {"mode": "ANY", "allowedFunctionNames": ["submit_code"]} if force_submit
                           else {"mode": "AUTO"}},
            "generationConfig": {"maxOutputTokens": 8000},
        }
        r = client.post(API.format(model=self.model), json=body,
                        headers={"x-goog-api-key": os.environ.get("GEMINI_API_KEY", "")})
        if r.status_code != 200:
            # The key is sent in a header, never the URL, so error text can't leak it.
            raise RuntimeError(f"Gemini API {r.status_code}: {r.text[:200]}")
        return r.json()

    def _run_gemini(self, envelope: dict):
        spec = envelope["input"]
        contents = [{"role": "user", "parts": [{"text": _task_text(envelope)}]}]
        steps, usage = [], {"input": 0, "output": 0}
        with httpx.Client(timeout=90, transport=self._transport) as client:
            for turn in range(1, self.max_turns + 1):
                try:
                    resp = self._call(client, contents, force_submit=turn == self.max_turns)
                except Exception as e:  # API or network failure: deliver nothing, let assurance refund
                    steps.append({"turn": turn, "action": "error", "detail": f"{type(e).__name__}: {e}"[:300]})
                    return "", "", steps, usage, f"{type(e).__name__}: {e}"[:300]
                meta = resp.get("usageMetadata", {})
                usage["input"] += meta.get("promptTokenCount", 0)
                usage["output"] += meta.get("candidatesTokenCount", 0) + meta.get("thoughtsTokenCount", 0)
                cands = resp.get("candidates") or []
                content = (cands[0].get("content") if cands else None) or {"role": "model", "parts": []}
                # Send the model's turn back unchanged: Gemini needs its thought signatures returned.
                contents.append({"role": "model", "parts": content.get("parts", [])})
                replies = []
                for part in content.get("parts", []):
                    call = part.get("functionCall")
                    if not call:
                        continue
                    args = call.get("args") or {}
                    if call.get("name") == "submit_code":
                        steps.append({"turn": turn, "action": "submit_code", "detail": (args.get("notes") or "")[:300]})
                        return args.get("code", ""), args.get("notes", ""), steps, usage, None
                    if call.get("name") == "run_examples":
                        out = _summarize(run_cases(args.get("code", ""), spec["function"], spec["examples"]))
                        steps.append({"turn": turn, "action": "run_examples", "detail": out.splitlines()[0]})
                        fr = {"name": "run_examples", "response": {"result": out}}
                        if call.get("id"):
                            fr["id"] = call["id"]
                        replies.append({"functionResponse": fr})
                if replies:
                    contents.append({"role": "user", "parts": replies})
                else:
                    reason = cands[0].get("finishReason", "") if cands else "no candidates"
                    steps.append({"turn": turn, "action": "reply", "detail": f"answered without a tool call {reason}".strip()})
                    contents.append({"role": "user", "parts": [{"text": "Call submit_code with your final code now."}]})
        return "", "", steps, usage, "ran out of turns without submitting"
