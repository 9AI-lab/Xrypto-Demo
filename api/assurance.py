"""Xrypto assurance service: route -> escrow -> hand off -> verify -> attest -> settle.

Version 2:
- Agents compete for the same skill; routing scores them on reputation,
  price and (if the buyer asks for it) quality tier.
- A failed attempt is refunded and the job can be re-routed to the next
  best agent, up to the buyer's max_attempts.
- The service never trusts an agent's self-report. It checks the signature
  on the delivery, then runs its own checks against the original input and
  acceptance criteria the buyer gave the service (and not the agent).
"""
from __future__ import annotations

import ast
from decimal import ROUND_HALF_UP, Decimal
import csv
import io
import json
import time
import uuid
from dataclasses import dataclass, field

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey, Ed25519PublicKey)

from agents import Agent, Delivery, pub_hex, sha256
from keys import derive_key
from sandbox import run_cases

FEE_BPS = 1000  # platform fee in basis points (10%)


def fee_cents(price_cents: int) -> int:
    """Fee on a price, rounded half-up to a whole cent (Decimal only for the rounding)."""
    return int((Decimal(price_cents) * FEE_BPS / 10000).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def usd(cents: int) -> str:
    return f"${cents // 100}.{cents % 100:02d}"
PRICE_WEIGHT = {"best_value": 0.05, "quality": 0.01}
TIER_BONUS = {"best_value": 0.0, "quality": 0.20}
from sandbox import BANNED_IMPORTS  # noqa: E402  (one list for the policy check and the sandbox guard)


@dataclass
class Task:
    title: str
    outcome: str                  # what the buyer wants, in plain words
    input_kind: str
    input: object
    budget_cents: int
    deadline_s: int
    acceptance: dict = field(default_factory=dict)   # held by Xrypto, never sent to the agent
    max_attempts: int = 1
    routing: str = "best_value"   # or "quality"
    buyer: str = "anonymous"
    pin_agent: str | None = None  # buyer asks for a specific agent; still verified, fallback still allowed


@dataclass
class Check:
    name: str
    passed: bool
    detail: str


class Attempt:
    def __init__(self, n: int):
        self.n = n
        self.agent_id: str | None = None
        self.routing: list[dict] = []
        self.checks: list[Check] = []
        self.escrow = {"held_cents": 0, "agent_payout_cents": 0, "platform_fee_cents": 0, "refunded_cents": 0}
        self.self_report: dict | None = None
        self.agent_steps: list[dict] = []
        self.attestation: dict | None = None
        self.outcome = ""
        self.deliverable_preview = ""

    def to_dict(self) -> dict:
        return {"n": self.n, "agent": self.agent_id, "routing": self.routing,
                "checks": [c.__dict__ for c in self.checks], "escrow": self.escrow,
                "self_report": self.self_report, "agent_steps": self.agent_steps,
                "attestation": self.attestation, "outcome": self.outcome,
                "deliverable_preview": self.deliverable_preview}


class Job:
    def __init__(self, task: Task, scenario: str = "", job_id: str | None = None, on_change=None):
        self.id = job_id or "job_" + uuid.uuid4().hex[:8]
        self.task = task
        self.scenario = scenario
        self.t0 = time.perf_counter()
        self.events: list[dict] = []
        self.attempts: list[Attempt] = []
        self.state = "posted"
        self.on_change = on_change  # called after every stage so pollers see progress

    def log(self, stage: str, detail: str):
        self.state = stage
        self.events.append({"s": round(time.perf_counter() - self.t0, 2), "stage": stage, "detail": detail})
        if self.on_change:
            self.on_change(self)

    @property
    def final(self) -> Attempt | None:
        return self.attempts[-1] if self.attempts else None

    def to_dict(self) -> dict:
        """Public view. Acceptance criteria are never included."""
        t = self.task
        return {"job_id": self.id, "scenario": self.scenario, "state": self.state,
                "task": {"title": t.title, "outcome": t.outcome, "input_kind": t.input_kind,
                         "budget_cents": t.budget_cents, "deadline_s": t.deadline_s,
                         "routing": t.routing, "max_attempts": t.max_attempts, "buyer": t.buyer,
                         "pin_agent": t.pin_agent,
                         "acceptance_criteria_held": sorted(t.acceptance)},
                "events": self.events, "attempts": [a.to_dict() for a in self.attempts]}


class Reputation:
    """Pass/fail record per agent, kept in the store so it survives restarts."""
    def __init__(self, store):
        self.store = store

    def get(self, agent_id: str) -> dict:
        return self.store.record(agent_id)

    def score(self, agent_id: str) -> float:
        r = self.get(agent_id)
        return round((r["pass"] + 1) / (r["pass"] + r["fail"] + 2), 3)  # Laplace prior

    def add(self, agent_id: str, passed: bool):
        self.store.add_result(agent_id, passed)


class AssuranceService:
    def __init__(self, agents: dict[str, Agent], store=None):
        from store import MemoryStore
        self.agents = agents
        self.cards = {a: ag.card() for a, ag in agents.items()}
        self.rep = Reputation(store or MemoryStore())
        self._key = derive_key("assurance")
        self.public_key = pub_hex(self._key)

    # ------------------------------------------------------------ routing
    def route(self, task: Task, attempt: Attempt, exclude: set[str]) -> Agent | None:
        words = set(task.outcome.lower().replace(",", " ").replace(".", " ").split())
        mode = task.routing if task.routing in PRICE_WEIGHT else "best_value"
        best = None
        for aid, c in self.cards.items():
            reasons = []
            if aid in exclude:
                reasons.append("already failed this job")
            elif task.pin_agent and task.pin_agent not in exclude and aid != task.pin_agent:
                reasons.append(f"buyer asked for {task.pin_agent}")
            if task.input_kind not in c["input_kinds"]:
                reasons.append(f"does not take {task.input_kind}")
            if not words & set(c["keywords"]):
                reasons.append("skill does not match the outcome")
            if c["price_cents"] > task.budget_cents:
                reasons.append(f"price {usd(c['price_cents'])} over budget")
            if c["sla_s"] > task.deadline_s:
                reasons.append(f"SLA {c['sla_s']}s over deadline")
            rep = self.rep.score(aid)
            # A ranking score, not money: price enters in dollars as a weight.
            score = round(rep - PRICE_WEIGHT[mode] * (c["price_cents"] / 100)
                          + (TIER_BONUS[mode] if c.get("tier") == "premium" else 0), 3)
            row = {"agent": aid, "skill": c["skill"], "price_cents": c["price_cents"], "tier": c.get("tier"),
                   "reputation": rep, "score": score if not reasons else None,
                   "eligible": not reasons, "why": "; ".join(reasons) or "eligible"}
            attempt.routing.append(row)
            if not reasons and (best is None or score > best[0]):
                best = (score, aid)
        if best:
            for row in attempt.routing:
                if row["agent"] == best[1]:
                    row["why"] = ("chosen: requested by the buyer" if task.pin_agent == best[1]
                                  else "chosen: highest score")
                elif row["eligible"]:
                    row["why"] = "eligible, lower score"
        return self.agents[best[1]] if best else None

    def score_formula(self, mode: str) -> str:
        mode = mode if mode in PRICE_WEIGHT else "best_value"
        f = f"reputation − {PRICE_WEIGHT[mode]} × price in dollars"
        if TIER_BONUS[mode]:
            f += f" + {TIER_BONUS[mode]} if premium tier"
        return f

    # ------------------------------------------------------------ handoff
    def envelope(self, job: Job) -> dict:
        body = {"job_id": job.id, "outcome": job.task.outcome, "input_kind": job.task.input_kind,
                "input": job.task.input, "deadline_s": job.task.deadline_s}
        raw = json.dumps(body, sort_keys=True, default=str).encode()
        return {**body, "issuer": "xrypto", "task_sha256": sha256(raw),
                "signature": self._key.sign(raw).hex()}

    # ------------------------------------------------------------ the loop
    def run(self, task: Task, scenario: str = "", tamper=None, job: Job | None = None) -> Job:
        job = job or Job(task, scenario)
        job.t0 = time.perf_counter()  # time the job from when it starts, not from when it was queued
        job.log("posted", f"{task.title} · budget {usd(task.budget_cents)} · routing: {task.routing} "
                          f"({self.score_formula(task.routing)}) · up to {task.max_attempts} attempt(s)")
        tried: set[str] = set()
        for n in range(1, max(1, task.max_attempts) + 1):
            att = Attempt(n)
            job.attempts.append(att)
            agent = self.route(task, att, tried)
            if agent is None:
                att.outcome = "declined"
                job.log("declined", "No eligible agent left. Nothing charged for this attempt."
                        if n > 1 else "No registered agent can do this. Nothing was charged.")
                if n > 1:
                    job.attempts.pop()  # keep the record to real attempts
                    job.state = "refunded"
                return job
            att.agent_id = agent.agent_id
            tried.add(agent.agent_id)
            job.log("matched", f"Attempt {n}: {agent.name} (reputation {self.rep.score(agent.agent_id)})")
            self._attempt(job, att, agent, tamper)
            if att.outcome in ("released", "disputed"):
                return job
            if n < task.max_attempts:
                job.log("rerouting", f"{agent.agent_id} failed verification; looking for the next best agent")
        return job

    def _attempt(self, job: Job, att: Attempt, agent: Agent, tamper):
        price = agent.price_cents
        fee = fee_cents(price)
        held = price + fee
        att.escrow["held_cents"] = held
        job.log("funded", f"{usd(held)} held in escrow (price {usd(price)} + {FEE_BPS // 100}% fee)")

        env = self.envelope(job)
        job.log("dispatched", f"Signed task envelope to {agent.agent_id} (task hash {env['task_sha256'][:12]}…); "
                              f"acceptance criteria withheld")
        delivery = agent.handle(env)
        att.self_report = delivery.self_report
        att.agent_steps = getattr(delivery, "steps", [])
        if tamper:
            tamper(delivery)
        att.deliverable_preview = delivery.deliverable.decode(errors="replace")[:2500]
        job.log("delivered", f"{agent.agent_id} reports: {delivery.self_report.get('claim') or delivery.self_report.get('status')}")

        job.log("verifying", "Independent checks running")
        att.checks = self.verify(job.task, agent, delivery)
        passed = all(c.passed for c in att.checks)
        integrity_ok = att.checks[0].passed
        att.attestation = self.attest(job, att, delivery, passed)

        if passed:
            att.escrow.update(agent_payout_cents=price, platform_fee_cents=fee)
            self.rep.add(agent.agent_id, True)
            att.outcome = "released"
            job.log("released", f"{usd(price)} paid to {agent.agent_id}; attestation {att.attestation['id']}")
        elif not integrity_ok:
            att.outcome = "disputed"
            job.log("disputed", "Deliverable does not match what the agent signed. Funds stay in escrow; "
                                "no reputation change.")
        else:
            att.escrow["refunded_cents"] = held
            self.rep.add(agent.agent_id, False)
            att.outcome = "refunded"
            job.log("refunded", f"{usd(held)} returned to buyer; failure recorded on {agent.agent_id}")

    # ------------------------------------------------------------ verification
    def verify(self, task: Task, agent: Agent, d: Delivery) -> list[Check]:
        checks = [self._check_signature(agent, d)]
        if not checks[0].passed:
            return checks
        kind = task.input_kind
        if kind == "text/invoice":
            checks += self._verify_extraction(task, d)
        elif kind == "spec/function":
            checks += self._verify_code(task, d)
        elif kind == "text/csv":
            checks += self._verify_dedupe(task, d)
        return checks

    def _check_signature(self, agent: Agent, d: Delivery) -> Check:
        pk = Ed25519PublicKey.from_public_bytes(bytes.fromhex(self.cards[agent.agent_id]["public_key"]))
        name = "Integrity: signed by the matched agent"
        try:
            pk.verify(bytes.fromhex(d.signature), d.signed_payload())
            return Check(name, True, f"Ed25519 signature valid over sha256 {sha256(d.deliverable)[:12]}…")
        except InvalidSignature:
            return Check(name, False, "Signature does not match the deliverable: it changed after the agent signed it")

    def _verify_extraction(self, task: Task, d: Delivery) -> list[Check]:
        src: str = task.input
        out = json.loads(d.deliverable)
        req = ["vendor", "invoice_number", "date", "currency", "line_items", "subtotal_cents", "tax_cents", "total_cents"]
        missing = [k for k in req if out.get(k) in (None, "", [])]
        checks = [Check("Schema: all required fields present", not missing,
                        "missing: " + ", ".join(missing) if missing else f"{len(req)} fields present")]
        if missing:
            return checks
        bad = [li["description"] for li in out["line_items"] if li["qty"] * li["unit_price_cents"] != li["amount_cents"]]
        s = sum(li["amount_cents"] for li in out["line_items"])
        arith = not bad and s == out["subtotal_cents"] and out["subtotal_cents"] + out["tax_cents"] == out["total_cents"]
        checks.append(Check("Arithmetic: lines × qty, subtotal + tax = total (exact cents)", arith,
                            f"line sum {usd(s)}, subtotal {usd(out['subtotal_cents'])}, total {usd(out['total_cents'])}"
                            + (f"; bad lines: {bad}" if bad else "")))
        ungrounded = [li["description"] for li in out["line_items"] if li["description"] not in src]
        for k in ("invoice_number", "date"):
            if str(out[k]) not in src:
                ungrounded.append(k)
        if usd(out["total_cents"])[1:] not in src:
            ungrounded.append(f"total {usd(out['total_cents'])}")
        checks.append(Check("Grounding: every value appears in the source document", not ungrounded,
                            "not in source: " + ", ".join(ungrounded) if ungrounded
                            else "all line items, IDs and the total found in the source"))
        exp = task.acceptance.get("expected_total_cents")
        if exp is not None:
            checks.append(Check("Buyer criterion: total matches the buyer's ledger",
                                out["total_cents"] == exp, f"expected {usd(exp)}, got {usd(out['total_cents'])}"))
        return checks

    def _verify_code(self, task: Task, d: Delivery) -> list[Check]:
        code = d.deliverable.decode(errors="replace")
        fn = task.input["function"]
        if not code.strip():
            return [Check("Policy: code was delivered", False,
                          "empty deliverable" + (f" ({d.self_report.get('error')})" if d.self_report.get("error") else ""))]
        try:
            tree = ast.parse(code)
        except SyntaxError as e:
            return [Check("Policy: code parses", False, str(e))]
        imports = {n.names[0].name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import)}
        imports |= {n.module.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
        banned = imports & BANNED_IMPORTS
        defined = any(isinstance(n, ast.FunctionDef) and n.name == fn for n in tree.body)
        checks = [Check("Policy: defines the function, no system or network imports", defined and not banned,
                        f"defines {fn}: {defined}; imports: {sorted(imports) or 'none'}"
                        + (f"; banned: {sorted(banned)}" if banned else ""))]
        if not checks[0].passed:
            return checks
        tests = task.acceptance["hidden_tests"]
        res = run_cases(code, fn, tests)
        if "error" in res:
            checks.append(Check("Acceptance: buyer's hidden tests (never shown to the agent)", False,
                                "could not run: " + res["error"][-300:]))
            return checks
        failed = [r for r in res["results"] if not r[3]]
        detail = f"{len(tests) - len(failed)}/{len(tests)} buyer tests pass in an isolated process"
        if failed:
            detail += "; failing: " + "; ".join(f"{i!r} → expected {e!r}, got {g!r}" for i, e, g, _ in failed[:4])
        checks.append(Check("Acceptance: buyer's hidden tests (never shown to the agent)", not failed, detail))
        return checks

    def _verify_dedupe(self, task: Task, d: Delivery) -> list[Check]:
        src = {r["id"]: r for r in csv.DictReader(io.StringIO(task.input))}
        out = json.loads(d.deliverable)
        kept = {r["id"]: r for r in csv.DictReader(io.StringIO(out["cleaned_csv"]))}
        removed: dict = out["removed"]
        lost = sorted(set(src) - (set(kept) | set(removed)))
        checks = [Check("Reconciliation: every input row kept or removed with a reason", not lost,
                        f"{len(src)} in = {len(kept)} kept + {len(removed)} removed"
                        + (f"; unaccounted rows: {lost}" if lost else ""))]
        key = lambda r: r["email"].strip().lower()
        keys = [key(r) for r in kept.values()]
        checks.append(Check("Uniqueness: no duplicate emails left", len(keys) == len(set(keys)),
                            f"{len(keys)} rows, {len(set(keys))} distinct emails"))
        bad_map = [rid for rid, to in removed.items() if to not in kept or key(src[rid]) != key(src[to])]
        checks.append(Check("Justification: each removed row duplicates a kept row", not bad_map,
                            "all removals map to a matching kept row" if not bad_map else f"bad: {bad_map}"))
        altered = [rid for rid, r in kept.items()
                   if rid not in src or any(r[f] != src[rid][f] for f in r if f != "email")]
        checks.append(Check("Fidelity: kept rows unchanged apart from email normalization", not altered,
                            "no fabricated or edited fields" if not altered else f"altered: {altered}"))
        return checks

    # ------------------------------------------------------------ attestation
    def attest(self, job: Job, att: Attempt, d: Delivery, passed: bool) -> dict:
        body = {
            "id": f"att_{job.id[4:]}_{att.n}",
            "job_id": job.id, "attempt": att.n, "agent_id": d.agent_id,
            "task_sha256": sha256(json.dumps(job.task.input, sort_keys=True, default=str).encode()),
            "deliverable_sha256": sha256(d.deliverable),
            "verdict": "PASS" if passed else "FAIL",
            "checks": [{"name": c.name, "passed": c.passed} for c in att.checks],
            "issuer": "xrypto-assurance", "issued_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        raw = json.dumps(body, sort_keys=True).encode()
        return {**body, "signature": self._key.sign(raw).hex(), "issuer_public_key": self.public_key}


def verify_attestation(att: dict) -> bool:
    """Checks the signature against the key the attestation names. On its own this does NOT
    prove Xrypto issued it: also compare issuer_public_key with Xrypto's published key
    (server.check_xrypto_attestation does both)."""
    body = {k: v for k, v in att.items() if k not in ("signature", "issuer_public_key")}
    try:
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(att["issuer_public_key"])).verify(
            bytes.fromhex(att["signature"]), json.dumps(body, sort_keys=True).encode())
        return True
    except (InvalidSignature, ValueError, KeyError):
        return False
