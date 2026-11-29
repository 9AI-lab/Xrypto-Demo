"""Three specialist agents for the Xrypto assurance demo.

Each agent publishes a capability card (A2A-style), owns an Ed25519 key,
and signs what it delivers. Each has an honest mode and a faulty mode so
the assurance layer can be pressure-tested.

A1 and C3 are deterministic stand-ins. B2 and B4 are real Claude agents
(see claude_agents.py) and G5 is a real Gemini agent (gemini_agents.py), all
competing for the same skill at different prices. G5 is listed only when a
Gemini API key is configured, so routing never picks an agent that can't run.
The assurance layer does not care how an agent produced its output: it
verifies the work, not the worker's claims.
"""
from __future__ import annotations

import os

import csv
from decimal import Decimal
import hashlib
import io
import json
import re
from dataclasses import dataclass, field

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from keys import derive_key


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def pub_hex(key: Ed25519PrivateKey) -> str:
    return key.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    ).hex()


@dataclass
class Delivery:
    """What an agent hands back: the deliverable, its own claims, and a signature."""
    job_id: str
    agent_id: str
    content_type: str
    deliverable: bytes
    self_report: dict
    signature: str = ""

    def signed_payload(self) -> bytes:
        return json.dumps(
            {"job_id": self.job_id, "agent_id": self.agent_id,
             "sha256": sha256(self.deliverable)},
            sort_keys=True,
        ).encode()


@dataclass
class Agent:
    agent_id: str
    name: str
    skill: str
    input_kinds: list[str]
    keywords: list[str]
    price_cents: int  # money is integer minor units (repo rule 1)
    sla_s: int
    tier: str = "standard"
    mode: str = "honest"
    _key: Ed25519PrivateKey = field(default=None, repr=False)

    def __post_init__(self):
        if self._key is None:
            self._key = derive_key(f"agent:{self.agent_id}")

    def card(self) -> dict:
        return {
            "agent_id": self.agent_id, "name": self.name, "skill": self.skill,
            "input_kinds": self.input_kinds, "keywords": self.keywords,
            "price_cents": self.price_cents, "sla_s": self.sla_s, "tier": self.tier,
            "public_key": pub_hex(self._key),
        }

    def handle(self, envelope: dict) -> Delivery:
        raise NotImplementedError

    def _sign(self, d: Delivery) -> Delivery:
        d.signature = self._key.sign(d.signed_payload()).hex()
        return d


# ---------------------------------------------------------------- A1
def _cents(s: str) -> int:
    """'14.50' -> 1450, exactly (no float on the way)."""
    return int((Decimal(s) * 100).to_integral_value())


class A1Extractor(Agent):
    """Invoice text -> structured JSON."""

    LINE = re.compile(
        r"^(?P<desc>[A-Za-z][\w \-]*?)\s{2,}(?P<qty>\d+)\s+(?P<unit>\d+\.\d{2})\s+(?P<amt>\d+\.\d{2})\s*$"
    )

    def handle(self, envelope: dict) -> Delivery:
        text = envelope["input"]

        def grab(pattern: str) -> str | None:
            m = re.search(pattern, text, re.M)
            return m.group(1).strip() if m else None

        items = []
        for line in text.splitlines():
            m = self.LINE.match(line.strip())
            if m:
                items.append({
                    "description": m["desc"].strip(), "qty": int(m["qty"]),
                    "unit_price_cents": _cents(m["unit"]), "amount_cents": _cents(m["amt"]),
                })
        out = {
            "vendor": text.strip().splitlines()[0].strip(),
            "invoice_number": grab(r"Invoice No:\s*(\S+)"),
            "date": grab(r"Date:\s*(\S+)"),
            "currency": grab(r"Total due\s+([A-Z]{3})"),
            "line_items": items,
            "subtotal_cents": _cents(grab(r"^Subtotal\s+([\d.]+)") or "0"),
            "tax_cents": _cents(grab(r"^Tax[^\d]*\d+%\)\s+([\d.]+)") or "0"),
            "total_cents": _cents(grab(r"^Total due\s+[A-Z]{3}\s+([\d.]+)") or "0"),
        }
        if self.mode == "hallucinate":
            # Invents a plausible line and fixes up the totals so the
            # arithmetic still balances. Only grounding can catch this.
            out["line_items"].append(
                {"description": "Expedited freight", "qty": 1, "unit_price_cents": 4500, "amount_cents": 4500})
            out["subtotal_cents"] += 4500
            out["total_cents"] = out["subtotal_cents"] + out["tax_cents"]
        return self._sign(Delivery(
            envelope["job_id"], self.agent_id, "application/json",
            json.dumps(out, indent=2).encode(),
            {"status": "complete", "fields_extracted": 8 + len(out["line_items"])},
        ))


# ---------------------------------------------------------------- C3
class C3Cleaner(Agent):
    """Contact CSV -> de-duplicated CSV plus a map of what was removed."""

    def handle(self, envelope: dict) -> Delivery:
        rows = list(csv.DictReader(io.StringIO(envelope["input"])))
        kept, removed, seen = [], {}, {}
        for r in rows:
            key = r["email"].strip().lower()
            if key in seen:
                removed[r["id"]] = seen[key]
            else:
                seen[key] = r["id"]
                kept.append({**r, "email": key})
        if self.mode == "drop":
            kept = [r for r in kept if r["id"] != "6"]  # silently loses a row
        buf = io.StringIO()
        w = csv.DictWriter(buf, fieldnames=list(rows[0].keys()), lineterminator="\n")
        w.writeheader()
        w.writerows(kept)
        out = {"cleaned_csv": buf.getvalue(), "removed": removed}
        return self._sign(Delivery(
            envelope["job_id"], self.agent_id, "application/json",
            json.dumps(out, indent=2).encode(),
            {"status": "complete", "rows_in": len(rows), "rows_out": len(kept)},
        ))


def build_agents() -> dict[str, Agent]:
    from claude_agents import ClaudeCodeAgent
    agents: dict[str, Agent] = {
        "A1": A1Extractor("A1", "A1 · Invoice Extractor", "document.extract",
                          ["text/invoice"], ["extract", "invoice", "structured", "json"],
                          40, 30),
        "B2": ClaudeCodeAgent("B2", "B2 · CodeSmith Pro", "code.function",
                              ["spec/function"], ["implement", "function", "code", "python"],
                              300, 180, tier="premium", model="claude-sonnet-5-5", max_turns=6),
        "B4": ClaudeCodeAgent("B4", "B4 · CodeSmith Lite", "code.function",
                              ["spec/function"], ["implement", "function", "code", "python"],
                              90, 180, tier="standard", model="claude-haiku-5-5", max_turns=3),
        "C3": C3Cleaner("C3", "C3 · Dedupe Cleaner", "data.dedupe",
                        ["text/csv"], ["dedupe", "duplicate", "clean", "contacts"],
                        50, 60),
    }
    if os.environ.get("GEMINI_API_KEY") or os.environ.get("XRYPTO_FAKE_LLM") == "1":
        from gemini_agents import GeminiCodeAgent
        agents["G5"] = GeminiCodeAgent("G5", "G5 · Gemini Coder", "code.function",
                                       ["spec/function"], ["implement", "function", "code", "python"],
                                       80, 180, tier="standard",
                                       model=os.environ.get("GEMINI_MODEL", "gemini-3.8-flash"), max_turns=4)
    return agents
