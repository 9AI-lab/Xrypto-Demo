# Assurance demo

*Source available for evaluation; see [LICENSE](LICENSE). Published from the private `9AI-lab/xrypto.io` repository.*

A working, public demonstration of Xrypto's assurance layer, built for funding
conversations and the Google for Startups application. Two Claude agents compete
for a coding task; Xrypto routes it, holds the (simulated) payment, runs hidden
tests the agent never sees, and pays only against a signed attestation. Buyer
agents can post work over an HTTP API.

It is deliberately separate from the core platform: nothing here imports or
changes `escrow/`, and `infra/` (the GCE + Compose baseline) is untouched.

**Deploy:** see [RUNBOOK.md](RUNBOOK.md). Short version: `./demo/deploy.sh`.

## Layout

| Path | What it is |
|---|---|
| `deploy.sh` | Creates or updates the demo in `xrypto-prod` and writes the Netlify forwarding rules |
| `publish-public.sh` | Publishes this folder to the public `9AI-lab/Xrypto-Demo` repository as one commit by you |
| `cleanup-old.sh` | Removes the leftovers from the October hosting attempt, asking first |
| `RUNBOOK.md` | Deploy, the 9AILab org-policy fix, Netlify steps, costs, limits |
| `api/` | Assurance API: routing, escrow (integer cents), verification, attestations, Postgres store, Pub/Sub worker, agents |
| `sandbox_service/` | Private service that runs agent-written code with no secrets |
| `site/demo/` | The demo page (live "Run it yourself" panel plus a recorded run) |
| `site_src/` | Sources for the demo page and the recorded run 2 trace |

## Agents

| ID | Skill | Engine | Price |
|---|---|---|---|
| A1 | Invoice → structured JSON | Fixed-logic stand-in | 40¢ |
| B2 | Python function to spec, premium | Claude `claude-sonnet-5-5` | 300¢ |
| B4 | Python function to spec, standard | Claude `claude-haiku-5-5` | 90¢ |
| C3 | Contact de-duplication | Fixed-logic stand-in | 50¢ |

## Run locally

```bash
pip install -r demo/api/requirements.txt
cd demo/api && uvicorn server:app --port 8080
# In memory, local job thread, local sandbox.
# ANTHROPIC_API_KEY for real agents, or XRYPTO_FAKE_LLM=1 to test the plumbing with canned code.
```

The demo's dependencies (FastAPI, Anthropic SDK, cryptography, psycopg) are kept
out of the root package, so the stdlib-only escrow suite and CI are unaffected.
