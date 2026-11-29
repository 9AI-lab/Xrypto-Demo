#!/usr/bin/env bash
# Publish demo/ to the public repository as one new commit authored by you.
#
#   ./demo/publish-public.sh
#
# Copies only files committed in the private repo (git archive), so local,
# gitignored files such as deploy-outputs.env and site/_redirects never leave
# your machine. The public repo keeps its own short history; it is not a
# mirror of the private one. Files that live only in the public repo under
# .github/ (workflows added on GitHub) are kept. Runs on the bash 3.2 that
# ships with macOS.
set -euo pipefail

PUBLIC_REPO="${PUBLIC_REPO:-https://github.com/9AI-lab/Xrypto-Demo.git}"
ROOT="$(git -C "$(dirname "$0")" rev-parse --show-toplevel)"
cd "$ROOT"

NAME="$(git config user.name || true)"; EMAIL="$(git config user.email || true)"
if [[ -z "$NAME" || -z "$EMAIL" ]]; then
  echo "Set your identity first: git config user.name \"Your Name\"; git config user.email you@example.com"; exit 1
fi
if ! git diff --quiet HEAD -- demo; then
  echo "demo/ has uncommitted changes. Commit them (or stash) so what you publish matches the repo."; exit 1
fi
SRC_SHA="$(git rev-parse --short HEAD)"
SRC_BRANCH="$(git rev-parse --abbrev-ref HEAD)"
[[ "$SRC_BRANCH" == "main" ]] || echo "Note: publishing from branch '$SRC_BRANCH', not main."

TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
git clone --quiet "$PUBLIC_REPO" "$TMP/pub"
mkdir -p "$TMP/src"
git archive HEAD demo | tar -x -C "$TMP/src"

cd "$TMP/pub"
# Start from empty, but keep .git and anything under .github/ (added on GitHub, not in demo/).
git ls-files | while IFS= read -r f; do case "$f" in .github/*) ;; *) rm -f "$f" ;; esac; done
cp -R "$TMP/src/demo/." .
git add -A
if git diff --cached --quiet; then
  echo "Public repo already matches demo/ at ${SRC_SHA}. Nothing to publish."; exit 0
fi
git -c user.name="$NAME" -c user.email="$EMAIL" commit --quiet -m "Publish demo from xrypto.io@${SRC_SHA}"
BR="$(git rev-parse --abbrev-ref HEAD)"; [[ "$BR" == "HEAD" ]] && BR=main
git push --quiet origin "HEAD:${BR}"
echo "Published demo/ (xrypto.io@${SRC_SHA}) to ${PUBLIC_REPO} as ${NAME} <${EMAIL}>."
