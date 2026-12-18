#!/usr/bin/env bash
# Restore the persisted state (compressed SQLite DB + run summaries) from the dedicated state branch.
# Fails loudly on network/auth errors so the workflow never continues with (and then saves) empty state.
set -euo pipefail

: "${STATE_BRANCH:=state}"
: "${STATE_DIR:=state}"
REMOTE="${STATE_REMOTE:-https://x-access-token:${GITHUB_TOKEN}@github.com/${GITHUB_REPOSITORY}.git}"

mkdir -p "$STATE_DIR"

set +e
git ls-remote --exit-code --heads "$REMOTE" "$STATE_BRANCH" >/dev/null 2>&1
rc=$?
set -e

if [ "$rc" -eq 0 ]; then
  dest="$(cd "$STATE_DIR" && pwd)"
  tmp="$(mktemp -d)"
  git -C "$tmp" init -q
  git -C "$tmp" fetch -q --depth=1 "$REMOTE" "$STATE_BRANCH"
  git -C "$tmp" archive FETCH_HEAD | tar -x -C "$dest"
  rm -rf "$tmp"
  [ -f "$dest/deals.db.gz" ] || { echo "::error::State branch has no deals.db.gz"; exit 1; }
  echo "State restored from branch '$STATE_BRANCH':"
  ls -la "$STATE_DIR"
elif [ "$rc" -eq 2 ]; then
  echo "State branch '$STATE_BRANCH' does not exist yet - first run, starting with an empty database."
else
  echo "::error::Could not query the remote repository (git exit code $rc). Refusing to continue without state."
  exit 1
fi
