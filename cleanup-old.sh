#!/usr/bin/env bash
# Remove the leftovers from the October hosting attempt. Asks before every deletion.
#
#   ./demo/cleanup-old.sh
#
# 1. Cloud Run service "xrypto-site" in xrypto-prod (the old static-site container).
# 2. The personal project "xrypto-web" — printed only, because it belongs to your
#    personal Google account, not 9AILab, and deleting a project is a big step.
set -euo pipefail
PROJECT_ID="${PROJECT_ID:-xrypto-prod}"

echo "Looking for the old xrypto-site service in ${PROJECT_ID}..."
# A read loop instead of mapfile, so this runs on the bash 3.2 that ships with macOS.
found=()
while IFS= read -r line; do
  [[ -n "$line" ]] && found+=("$line")
done < <(gcloud run services list --project "$PROJECT_ID" \
  --filter="metadata.name=xrypto-site" --format="value(region)" 2>/dev/null || true)
if [[ ${#found[@]} -eq 0 ]]; then
  echo "  Not found. Nothing to delete."
else
  for region in "${found[@]}"; do
    read -rp "  Delete Cloud Run service xrypto-site in ${region}? [y/N] " ok
    if [[ "$ok" == "y" ]]; then
      gcloud run services delete xrypto-site --project "$PROJECT_ID" --region "$region" --quiet
      echo "  Deleted."
    else
      echo "  Kept."
    fi
  done
fi

cat <<'EOF'

The personal project "xrypto-web" is not under 9AILab. To delete it, sign in with your
personal account and run (Google keeps it recoverable for 30 days):

  gcloud auth login <your personal gmail>
  gcloud projects delete xrypto-web

Then switch back:  gcloud auth login shailesh@9ailab.com
EOF
