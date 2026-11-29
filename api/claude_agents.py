"""Real Claude coding agents that compete on the code.function skill.

Each agent gets the signed task envelope, writes code, can test it against
the examples it was shown (never the buyer's hidden acceptance tests), and
submits. It signs what it submits with its own key, like any other agent.

Needs ANTHROPIC_API_KEY. XRYPTO_FAKE_LLM=1 swaps in canned code so the
plumbing can be tested offline; a run in that mode is labeled as such and
is never a real result.
"""
from __future__ import annotations

import json
import os
import time

from agents import Agent, Delivery
from sandbox import run_cases

SYSTEM = """You are {name}, a specialist coding agent selling work on the Xrypto marketplace.

Implement the Python function described in the task.
- Use only the Python standard library. No file, network, OS or subprocess access.
- Use run_examples to test your code against the examples you were given.
- The buyer has acceptance tests you will never see. Handle every edge case the description implies, not just the examples.
- When you are confident, call submit_code with the complete final source (imports included).
You are paid only if the buyer's tests pass, so be careful rather than fast."""

TOOLS = [
    {
        "name": "run_examples",
        "description": "Run candidate source code against the task's visible examples in an isolated process. Returns each example's expected and actual result.",
        "input_schema": {
            "type": "object",
            "properties": {"code": {"type": "string", "description": "Complete Python source defining the function."}},
            "required": ["code"],
        },
    },
    {
        "name": "submit_code",
        "description": "Submit the final complete Python source as your deliverable. Ends your turn.",
        "input_schema": {
            "type": "object",
            "properties": {
                "code": {"type": "string", "description": "Complete final Python source."},
                "notes": {"type": "string", "description": "One or two sentences on edge cases you handled."},
            },
            "required": ["code"],
        },
    },
]


def _task_text(envelope: dict) -> str:
    spec = envelope["input"]
    ex = "\n".join(f"  {fn_call(spec['function'], i)} -> {o!r}" for i, o in spec["examples"])
    return (f"Task {envelope['job_id']} (deadline {envelope['deadline_s']}s)\n\n"
            f"Function name: {spec['function']}\n\nSpecification:\n{spec['description']}\n\n"
            f"Examples (\"raises ValueError\" means the call must raise ValueError):\n{ex}")


def fn_call(fn: str, arg) -> str:
    return f"{fn}({arg!r})"


def _summarize(res: dict) -> str:
    if "error" in res:
        return "error: " + res["error"][-300:]
    rs = res["results"]
    ok = sum(1 for r in rs if r[3])
    lines = [f"{ok}/{len(rs)} examples pass"]
    lines += [f"  {r[0]!r}: expected {r[1]!r}, got {r[2]!r}" for r in rs if not r[3]]
    return "\n".join(lines)


class ClaudeCodeAgent(Agent):
    def __init__(self, *args, model: str, max_turns: int = 4, tier: str = "standard", **kw):
        super().__init__(*args, tier=tier, **kw)
        self.model = model
        self.max_turns = max_turns

    def card(self) -> dict:
        return {**super().card(), "model": self.model, "engine": "Claude",
                "powered_by": "Claude (Anthropic API)"}

    def handle(self, envelope: dict) -> Delivery:
        spec = envelope["input"]
        t0 = time.perf_counter()
        if os.environ.get("XRYPTO_FAKE_LLM") == "1":
            code, notes, steps, usage, err = _fake(self.agent_id, spec["function"]), "fake", [], {}, None
            model = "FAKE (offline plumbing test)"
        else:
            code, notes, steps, usage, err = self._run_claude(envelope)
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
        d.steps = steps  # the agent's own work log, shown on the run page
        return self._sign(d)

    def _run_claude(self, envelope: dict):
        import anthropic
        client = anthropic.Anthropic()
        spec = envelope["input"]
        messages = [{"role": "user", "content": _task_text(envelope)}]
        steps, usage = [], {"input": 0, "output": 0}
        for turn in range(1, self.max_turns + 1):
            last = turn == self.max_turns
            try:
                resp = client.messages.create(
                    model=self.model, max_tokens=4000,
                    system=SYSTEM.format(name=self.name), tools=TOOLS, messages=messages,
                    tool_choice={"type": "tool", "name": "submit_code"} if last else {"type": "auto"},
                )
            except Exception as e:  # API or network failure: deliver nothing, let assurance refund
                steps.append({"turn": turn, "action": "error", "detail": f"{type(e).__name__}: {e}"[:300]})
                return "", "", steps, usage, f"{type(e).__name__}: {e}"[:300]
            usage["input"] += resp.usage.input_tokens
            usage["output"] += resp.usage.output_tokens
            messages.append({"role": "assistant", "content": resp.content})
            results = []
            for block in resp.content:
                if block.type != "tool_use":
                    continue
                if block.name == "submit_code":
                    steps.append({"turn": turn, "action": "submit_code",
                                  "detail": (block.input.get("notes") or "")[:300]})
                    return block.input.get("code", ""), block.input.get("notes", ""), steps, usage, None
                if block.name == "run_examples":
                    out = _summarize(run_cases(block.input.get("code", ""), spec["function"], spec["examples"]))
                    steps.append({"turn": turn, "action": "run_examples", "detail": out.splitlines()[0]})
                    results.append({"type": "tool_result", "tool_use_id": block.id, "content": out})
            if results:
                messages.append({"role": "user", "content": results})
            else:
                steps.append({"turn": turn, "action": "reply", "detail": "answered without a tool call"})
                messages.append({"role": "user", "content": "Call submit_code with your final code now."})
        return "", "", steps, usage, "ran out of turns without submitting"


def _fake(agent_id: str, fn: str) -> str:
    """Offline canned answers for plumbing tests only."""
    if fn == "normalize_phone":
        return ('import re\n\ndef normalize_phone(s):\n    d = re.sub(r"\\D", "", s)\n'
                '    if len(d) == 11 and d[0] == "1":\n        d = d[1:]\n'
                '    if len(d) != 10 or d[0] in "01":\n        raise ValueError(s)\n    return "+1" + d\n')
    if fn == "is_valid_iban" and agent_id == "B4":
        return 'def is_valid_iban(s):\n    s = s.replace(" ", "").upper()\n    return int("".join(str(int(c, 36)) for c in s[4:] + s[:4])) % 97 == 1\n'
    return f"def {fn}(s):\n    raise NotImplementedError\n"
