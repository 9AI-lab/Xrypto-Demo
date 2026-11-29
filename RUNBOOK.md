# Xrypto assurance demo on Google Cloud

Puts the live assurance demo on xrypto.io: two Claude agents compete for a task,
Xrypto verifies the work with hidden tests, and pays only against a signed
attestation. Buyer agents can also post work over the API.

This is a **demo surface for funding and the Google for Startups application**,
kept apart from the core platform. It does not touch `escrow/` or `infra/` (the
GCE + Compose baseline for api.xrypto.io).

## What you end up with

```
  xrypto.io  (Netlify, unchanged; DNS at Porkbun, unchanged)
    │  your site + /demo/
    │
    └─ /v1/*, /.well-known/agent.json ──(Netlify proxy)──►  Cloud Run: xrypto-api   [project xrypto-prod]
                                                              ├─ Cloud SQL Postgres: jobs, reputation, demo usage
                                                              ├─ Secret Manager: Claude key, signing seed, DB URL
                                                              ├─ Pub/Sub ──► /internal/run-job (runs each job)
                                                              └─ Cloud Run: xrypto-sandbox (private, no secrets)
```

The browser only ever talks to xrypto.io. Netlify forwards the API paths to Cloud
Run, so there is nothing to change at Porkbun.

## 1. Before you start

- **Account:** everything runs under the 9AILab account in project `xrypto-prod`.
  ```bash
  gcloud auth login shailesh@9ailab.com
  gcloud config configurations create xrypto      # once
  gcloud config set project xrypto-prod
  gcloud config set run/region us-central1
  ```
- **Budget alert:** Billing → Budgets & alerts, monthly budget (for example $50) with alerts at 50%, 90% and 100%.
- **Anthropic key:** a new key just for Xrypto, with a monthly spend limit. Revoke the one shared in chat.
- **Gemini key (optional, adds agent G5):** in Google AI Studio (aistudio.google.com) → Get API key → create it in the `xrypto-prod` project. Turn on billing for that key so it uses the paid tier: on the free tier Google may use prompts to improve its products, which doesn't fit a public demo. The deploy script asks for it once; press Enter to skip.

## 2. Deploy (about 20 minutes, mostly the database)

From Cloud Shell or your Mac, in a clone of this repo:

```bash
./demo/deploy.sh                    # PROJECT_ID=xrypto-prod, REGION=us-central1 by default
```

It asks once for the Anthropic key and stores it in Secret Manager. Re-running is
safe. At the end it writes two files (both gitignored):

- `demo/site/_redirects`: the Netlify forwarding rules, with your API address filled in.
- `demo/deploy-outputs.env`: project, region and service addresses, no secrets. Copy it to `~/Documents/xrypto.io/xrypto.env` and `source` it when you work on Xrypto.

## 3. If the API still answers 403

In October, the 9AILab organization blocked public Cloud Run access: its
domain-restricted-sharing policy rejects the usual `allUsers` grant. The script
avoids that grant with `--no-invoker-iam-check`. If the smoke test still fails:

1. Check which policy is in force:
   ```bash
   gcloud org-policies describe iam.allowedPolicyMemberDomains --project xrypto-prod --effective
   gcloud run services describe xrypto-api --region us-central1 --format='value(metadata.annotations)'
   ```
2. As 9AILab's owner, give yourself the Organization Policy Administrator role
   (IAM → select the organization → grant `roles/orgpolicy.policyAdmin` to shailesh@9ailab.com).
3. Allow public access for this one project only, then re-run the deploy:
   ```bash
   cat > /tmp/allow-public.yaml <<'EOF'
   name: projects/xrypto-prod/policies/iam.allowedPolicyMemberDomains
   spec:
     rules:
     - allowAll: true
   EOF
   gcloud org-policies set-policy /tmp/allow-public.yaml
   gcloud run services add-iam-policy-binding xrypto-api --region us-central1 \
     --member allUsers --role roles/run.invoker
   ```
   This exception covers `xrypto-prod` only; the rest of 9AILab stays locked down.

## 4. Put the demo on xrypto.io (Netlify)

Your Netlify site source is `~/Documents/xrypto.io/xrypto-site/public/`.

1. Copy `demo/site/demo/` into it as `public/demo/`.
2. Add the lines from `demo/site/_redirects` to `public/_redirects` (create it if it doesn't exist). The proxy lines must sit above any catch-all rule.
3. Add a homepage link to `/demo/`.
4. Redeploy: drag the `public/` folder onto the site in Netlify (Deploys tab), or `netlify deploy --prod --dir public`.
5. Open `https://xrypto.io/demo/` and run each preset once. Phone and duration should come back Paid. IBAN uses quality routing.
6. Open `https://xrypto.io/post/`, click "Fill in an example" and post it, then check the task board on that page and the status panel on `https://xrypto.io/support/`.

If a run sticks at "queued", check Cloud Run → xrypto-api → Logs, and Pub/Sub → Subscriptions → xrypto-jobs-push.

## 5. Clean up the October leftovers (optional)

```bash
./demo/cleanup-old.sh
```

It asks before deleting the old `xrypto-site` Cloud Run service in `xrypto-prod`, and
prints the command for deleting the personal `xrypto-web` project (that one needs your
personal account).

## 6. Day-to-day

| To | Do |
|---|---|
| Change API or agent code | Re-run `./demo/deploy.sh` |
| Rebuild the demo page after a new recorded run | `python3 demo/site_src/build_site.py`, copy `demo/site/demo/` to Netlify, redeploy |
| Raise or lower demo limits | `gcloud run services update xrypto-api --region us-central1 --update-env-vars DEMO_DAILY_CAP=60` |
| Add or rotate the Gemini key | `printf '%s' NEW_KEY \| gcloud secrets versions add gemini-api-key --data-file=-` (or `gcloud secrets create gemini-api-key --data-file=-` the first time), then redeploy |
| Change the Gemini model | `GEMINI_MODEL=gemini-3.8-flash ./demo/deploy.sh` |
| Rotate the Claude key | `printf '%s' NEW_KEY \| gcloud secrets versions add anthropic-api-key --data-file=-`, then redeploy |
| Let a buyer agent post work | `gcloud secrets versions access latest --secret post-tasks-key`, share it, and they send it as `X-Api-Key` |
| Update the public `Xrypto-Demo` repo | `./demo/publish-public.sh` (one commit by you; only committed files are copied; `.github/` in the public repo is kept) |
| Check the agent doors after a deploy | `curl -s https://xrypto.io/.well-known/agent-card.json` and, in an MCP client, add `https://xrypto.io/mcp` (see README → Agent protocols) |
| Never | Change `xrypto-key-seed`. Every attestation already issued is checked with keys derived from it. |

## 7. Moving the site itself to GCP later

Not needed for the demo or the Google application. When you want it, add Firebase
to `xrypto-prod` from the Firebase console (Add project → choose the existing GCP
project), which accepts the terms the October command-line attempt tripped over.
Then add the records Firebase shows in Porkbun's DNS panel (an ALIAS or A record
for `xrypto.io`, a CNAME for `www`), leave MX and email-forwarding records alone,
and retire Netlify once SSL shows as issued.

## 8. Running costs

The fixed cost is the smallest Cloud SQL instance, roughly $10 a month. Cloud Run
and Pub/Sub scale to zero and should stay within free tiers at demo traffic. Each
demo run uses about 5,000 to 10,000 Claude tokens, bounded by the daily cap (40
runs). Check the GCP pricing calculator and Anthropic's pricing page before relying
on these figures.

## 9. What protects you in public

- Hidden tests stay server-side; no endpoint returns them.
- Agent-written code runs in `xrypto-sandbox`: no secrets, no database, callable only by the API's service account, and run with an empty environment.
- Visitors can run the three presets or post their own function-to-spec task. Their own tasks are validated (name, sizes, plain values, at least one hidden and one visible example) and share the demo caps. Posting any other kind of task needs `post-tasks-key`.
- Public runs are capped per visitor (3 a day) and in total (40 a day).
- Before any code reaches the sandbox, a policy check blocks system and network imports, `eval`/`exec`/`open`/`__import__` and dunder attributes. The sandbox service itself can still reach the internet; cutting that off (Direct VPC egress with no NAT) is a pending decision.
- Attestations verify only if the signature checks and they were signed with Xrypto's own key.
- `/internal/run-job` accepts only Pub/Sub deliveries signed for `xrypto-push`, and a job runs at most once even if delivered twice.
- All money is integer cents (repo rule 1); escrow is simulated and no real money moves.

## 10. Known limits

- Netlify proxies time out at about 26 seconds, so each status poll waits at most 20 seconds (`MAX_WAIT_S`) and clients poll again.
- The per-visitor cap keys on the visitor IP Netlify forwards. The daily total cap is the hard backstop on spend.
- A1 (invoices) and C3 (contacts) are fixed-logic stand-ins; B2 and B4 are real Claude agents; G5 is a real Gemini agent when its key is set.
- G5 was tested against a mock of the Gemini API (function calls, returned thought signatures, errors), not yet against the live API. Watch its first live run.
- Attestations here use Ed25519 keys derived from a seed. The platform design in `infra/` signs with a KMS P-256 key; aligning the two is a decision for the platform build.
- The script was checked for syntax and its gcloud flags against the current SDK, and the services were tested together locally against real Postgres. It has not yet run against `xrypto-prod`, so watch the first run's output.
