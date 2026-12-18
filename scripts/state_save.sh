#!/usr/bin/env bash
# Persist the state to the dedicated state branch as a single orphan commit (force-pushed), so the
# repository does not grow with every run. The previous good DB is kept alongside as deals.db.gz.bak.
set -euo pipefail

: "${STATE_BRANCH:=state}"
: "${STATE_DIR:=state}"
REMOTE="${STATE_REMOTE:-https://x-access-token:${GITHUB_TOKEN}@github.com/${GITHUB_REPOSITORY}.git}"

cd "$STATE_DIR"
if [ ! -f deals.db.gz ]; then
  echo "::warning::No deals.db.gz produced - nothing to save."
  exit 0
fi

size=$(stat -c %s deals.db.gz)
echo "deals.db.gz: $((size / 1024)) KiB"
if [ "$size" -gt 80000000 ]; then
  echo "::warning::State DB is larger than 80 MB (GitHub's hard file limit is 100 MB). Lower storage.raw_history_days or disable large stores."
fi

cat > README.md <<'EOF'
# Deal Finder state

This branch is written automatically by the `Deal Finder` workflow after every run.
It holds the compressed SQLite database (price history, notification cooldowns, scan state)
and recent run summaries. Do not edit it by hand; deleting it resets all history.
EOF

rm -rf .git
git init -q -b "$STATE_BRANCH"
git config user.name "github-actions[bot]"
git config user.email "41898282+github-actions[bot]@users.noreply.github.com"
git add README.md deals.db.gz
for f in deals.db.gz.bak runs.jsonl last_run.md; do
  [ -f "$f" ] && git add "$f"
done
git commit -q -m "state: $(date -u +%Y-%m-%dT%H:%M:%SZ) (run ${GITHUB_RUN_ID:-local})"

for attempt in 1 2 3; do
  if git push -q -f "$REMOTE" "HEAD:refs/heads/${STATE_BRANCH}"; then
    echo "State saved to branch '$STATE_BRANCH'."
    rm -rf .git
    exit 0
  fi
  echo "push failed (attempt $attempt), retrying..."
  sleep $((attempt * 5))
done
rm -rf .git
echo "::error::Could not push state to branch '$STATE_BRANCH'."
exit 1
