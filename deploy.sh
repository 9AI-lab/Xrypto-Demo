#!/usr/bin/env bash
# Deploy the Xrypto assurance demo to Google Cloud. Safe to re-run: each step skips what exists.
#
#   ./demo/deploy.sh                      (defaults: PROJECT_ID=xrypto-prod, REGION=us-central1)
#   PROJECT_ID=other-project ./demo/deploy.sh
#
# Creates in the project: Cloud SQL Postgres, Secret Manager secrets, a Pub/Sub job
# queue, and two Cloud Run services (xrypto-api, public; xrypto-sandbox, private).
# The website stays on Netlify: this script writes the Netlify forwarding rules
# (site/_redirects) that send xrypto.io/v1/* to the API.
#
# Separate from infra/ (the platform's GCE + Compose baseline); nothing here touches it.
set -euo pipefail

PROJECT_ID="${PROJECT_ID:-xrypto-prod}"
REGION="${REGION:-us-central1}"
EXPECTED_DOMAIN="${EXPECTED_DOMAIN:-9ailab.com}"
SQL_INSTANCE="xrypto-db"
TOPIC="xrypto-jobs"
cd "$(dirname "$0")"

step() { printf '\n\033[1m== %s\033[0m\n' "$*"; }
exists() { "$@" >/dev/null 2>&1; }

step "Checking the account and project"
ACCOUNT="$(gcloud config get-value account 2>/dev/null || true)"
if [[ "$ACCOUNT" != *"@${EXPECTED_DOMAIN}" ]]; then
  echo "Signed in to gcloud as '${ACCOUNT:-nobody}', not a @${EXPECTED_DOMAIN} account."
  echo "Xrypto infrastructure belongs to 9AILab. Run: gcloud auth login shailesh@${EXPECTED_DOMAIN}"
  read -rp "Continue anyway? [y/N] " ok; [[ "$ok" == "y" ]] || exit 1
fi
gcloud config set project "$PROJECT_ID" >/dev/null
PROJECT_NUMBER="$(gcloud projects describe "$PROJECT_ID" --format='value(projectNumber)')"
API_SA="xrypto-api@${PROJECT_ID}.iam.gserviceaccount.com"
SANDBOX_SA="xrypto-sandbox@${PROJECT_ID}.iam.gserviceaccount.com"
PUSH_SA="xrypto-push@${PROJECT_ID}.iam.gserviceaccount.com"
echo "Account ${ACCOUNT} · project ${PROJECT_ID} (${PROJECT_NUMBER}) · region ${REGION}"

step "Turning on the Google Cloud services the demo uses"
gcloud services enable run.googleapis.com cloudbuild.googleapis.com artifactregistry.googleapis.com \
  sqladmin.googleapis.com secretmanager.googleapis.com pubsub.googleapis.com iam.googleapis.com

step "Service accounts (one per service, least privilege)"
for sa in xrypto-api xrypto-sandbox xrypto-push; do
  exists gcloud iam service-accounts describe "${sa}@${PROJECT_ID}.iam.gserviceaccount.com" \
    || gcloud iam service-accounts create "$sa" --display-name "Xrypto ${sa#xrypto-}"
done

put_secret() {  # name value  (only creates; never overwrites an existing secret)
  if ! exists gcloud secrets describe "$1"; then
    printf '%s' "$2" | gcloud secrets create "$1" --data-file=- --replication-policy=automatic
  fi
  gcloud secrets add-iam-policy-binding "$1" --member "serviceAccount:${API_SA}" \
    --role roles/secretmanager.secretAccessor >/dev/null
}

step "Secrets"
if ! exists gcloud secrets describe anthropic-api-key; then
  read -rsp "Paste the Anthropic API key for Xrypto (input hidden): " ANTHROPIC_KEY; echo
  put_secret anthropic-api-key "$ANTHROPIC_KEY"; unset ANTHROPIC_KEY
else
  put_secret anthropic-api-key ""
fi
# Optional: a Gemini key from Google AI Studio adds G5, a Gemini agent that competes with the Claude agents.
if ! exists gcloud secrets describe gemini-api-key; then
  read -rsp "Paste a Gemini API key from Google AI Studio, or press Enter to skip (input hidden): " GEMINI_KEY; echo
  if [[ -n "$GEMINI_KEY" ]]; then put_secret gemini-api-key "$GEMINI_KEY"; fi
  unset GEMINI_KEY
else
  put_secret gemini-api-key ""
fi
# The key seed must never change: attestations already issued are verified with keys derived from it.
put_secret xrypto-key-seed "$(openssl rand -hex 32)"
# Invited buyer agents send this as X-Api-Key to post their own tasks. The public demo doesn't need it.
put_secret post-tasks-key "$(openssl rand -hex 16)"

step "Cloud SQL Postgres (first run takes about 10 minutes)"
if ! exists gcloud sql instances describe "$SQL_INSTANCE"; then
  gcloud sql instances create "$SQL_INSTANCE" --database-version=POSTGRES_16 --edition=enterprise \
    --tier=db-f1-micro --region="$REGION" --storage-size=10 --storage-auto-increase
fi
exists gcloud sql databases describe xrypto --instance "$SQL_INSTANCE" \
  || gcloud sql databases create xrypto --instance "$SQL_INSTANCE"
SQL_CONN="$(gcloud sql instances describe "$SQL_INSTANCE" --format='value(connectionName)')"
if ! exists gcloud secrets describe database-url; then
  DB_PASS="$(openssl rand -hex 20)"
  if exists gcloud sql users describe xrypto --instance "$SQL_INSTANCE"; then
    gcloud sql users set-password xrypto --instance "$SQL_INSTANCE" --password "$DB_PASS"
  else
    gcloud sql users create xrypto --instance "$SQL_INSTANCE" --password "$DB_PASS"
  fi
  put_secret database-url "postgresql://xrypto:${DB_PASS}@/xrypto?host=/cloudsql/${SQL_CONN}"
  unset DB_PASS
else
  put_secret database-url ""
fi
gcloud projects add-iam-policy-binding "$PROJECT_ID" --member "serviceAccount:${API_SA}" \
  --role roles/cloudsql.client --condition=None >/dev/null

step "Pub/Sub job queue"
exists gcloud pubsub topics describe "$TOPIC" || gcloud pubsub topics create "$TOPIC"
gcloud pubsub topics add-iam-policy-binding "$TOPIC" --member "serviceAccount:${API_SA}" \
  --role roles/pubsub.publisher >/dev/null

step "Sandbox service (runs agent-written code; no secrets, private)"
gcloud run deploy xrypto-sandbox --source sandbox_service --region "$REGION" \
  --service-account "$SANDBOX_SA" --no-allow-unauthenticated \
  --memory 512Mi --cpu 1 --concurrency 4 --timeout 30 --max-instances 3 --quiet
SANDBOX_URL="$(gcloud run services describe xrypto-sandbox --region "$REGION" --format='value(status.url)')"
gcloud run services add-iam-policy-binding xrypto-sandbox --region "$REGION" \
  --member "serviceAccount:${API_SA}" --role roles/run.invoker >/dev/null

API_SECRETS="ANTHROPIC_API_KEY=anthropic-api-key:latest,XRYPTO_KEY_SEED=xrypto-key-seed:latest,DATABASE_URL=database-url:latest,POST_TASKS_KEY=post-tasks-key:latest"
if exists gcloud secrets describe gemini-api-key; then
  API_SECRETS+=",GEMINI_API_KEY=gemini-api-key:latest"
else
  echo "No gemini-api-key secret: G5 (Gemini) stays off. Re-run after adding one to turn it on."
fi
GEMINI_MODEL="${GEMINI_MODEL:-gemini-3.8-flash}"

step "API service (public without an allUsers grant, which the 9AILab org blocks)"
# --no-invoker-iam-check makes the service reachable without granting allUsers the
# invoker role. The 9AILab org's domain-restricted-sharing policy rejects allUsers,
# which is what returned 403 in October. If this flag is also refused, see RUNBOOK.md §3.
gcloud run deploy xrypto-api --source api --region "$REGION" \
  --service-account "$API_SA" --no-invoker-iam-check \
  --add-cloudsql-instances "$SQL_CONN" \
  --set-secrets "$API_SECRETS" \
  --set-env-vars "QUEUE_MODE=pubsub,PUBSUB_TOPIC=projects/${PROJECT_ID}/topics/${TOPIC},SANDBOX_URL=${SANDBOX_URL},PUSH_SA_EMAIL=${PUSH_SA},DEMO_PER_CLIENT=3,DEMO_DAILY_CAP=40,MAX_WAIT_S=20,PUBLIC_BASE_URL=https://xrypto.io,GEMINI_MODEL=${GEMINI_MODEL}" \
  --memory 1Gi --cpu 1 --timeout 600 --max-instances 3 --quiet
API_URL="$(gcloud run services describe xrypto-api --region "$REGION" --format='value(status.url)')"
PUSH_URL="${API_URL}/internal/run-job"
gcloud run services update xrypto-api --region "$REGION" --update-env-vars "PUSH_AUDIENCE=${PUSH_URL}" --quiet

step "Pub/Sub push subscription (delivers each job to the API, signed by xrypto-push)"
gcloud iam service-accounts add-iam-policy-binding "$PUSH_SA" \
  --member "serviceAccount:service-${PROJECT_NUMBER}@gcp-sa-pubsub.iam.gserviceaccount.com" \
  --role roles/iam.serviceAccountTokenCreator >/dev/null
SUB_ARGS=(--push-endpoint="$PUSH_URL" --push-auth-service-account="$PUSH_SA"
          --push-auth-token-audience="$PUSH_URL" --ack-deadline=600 --min-retry-delay=10s --max-retry-delay=600s)
if exists gcloud pubsub subscriptions describe xrypto-jobs-push; then
  gcloud pubsub subscriptions update xrypto-jobs-push "${SUB_ARGS[@]}"
else
  gcloud pubsub subscriptions create xrypto-jobs-push --topic "$TOPIC" "${SUB_ARGS[@]}"
fi

step "Smoke test (straight to Cloud Run)"
if curl -fsS "${API_URL}/health"; then
  echo
  curl -fsS "${API_URL}/v1/demo/presets" | head -c 160; echo
else
  echo "The API did not answer publicly. The org policy may still be blocking it: see RUNBOOK.md §3."
fi

step "Netlify forwarding rules and your local details file"
cat > site/_redirects <<EOF
# Forward the Xrypto API to Cloud Run (status 200! = proxy, so the browser stays on xrypto.io).
/v1/*                         ${API_URL}/v1/:splat                         200!
/.well-known/agent.json       ${API_URL}/.well-known/agent.json            200!
/.well-known/agent-card.json  ${API_URL}/.well-known/agent-card.json       200!
/a2a                          ${API_URL}/a2a                               200!
/mcp                          ${API_URL}/mcp                               200!
EOF
cat > deploy-outputs.env <<EOF
# Xrypto demo deployment — identifiers only, no secrets. Safe to keep locally (gitignored).
export PROJECT_ID=${PROJECT_ID}
export REGION=${REGION}
export GCLOUD_ACCOUNT=${ACCOUNT}
export API_URL=${API_URL}
export SANDBOX_URL=${SANDBOX_URL}
export SQL_INSTANCE=${SQL_INSTANCE}
export SQL_CONNECTION=${SQL_CONN}
export PUBSUB_TOPIC=projects/${PROJECT_ID}/topics/${TOPIC}
export SITE_URL=https://xrypto.io
EOF

cat <<EOF

Done.
  API:       ${API_URL}
  Sandbox:   ${SANDBOX_URL}   (private)
  Wrote:     demo/site/_redirects and demo/deploy-outputs.env

Next (RUNBOOK.md §4): add demo/site/demo/ and the lines in demo/site/_redirects to the
Netlify site, redeploy it, then open https://xrypto.io/demo/ and run each preset once.
Buyer-agent API key:  gcloud secrets versions access latest --secret post-tasks-key
EOF
