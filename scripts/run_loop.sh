#!/usr/bin/env bash
# Always-on mode: run a deal-finder cycle every CYCLE_SECONDS inside one GitHub Actions job.
#
# GitHub's scheduler cannot trigger workflows more often than every 5 minutes, so the 2-minute cadence comes
# from this loop. The job stops itself after LOOP_SECONDS (GitHub kills jobs at 6 hours); the next queued
# scheduled run then starts straight away and continues from the saved state.
#
# Only PUBLIC repositories loop (standard runners are free there). Private repositories, dry runs and
# merchant-filtered runs execute a single cycle. When the loop runs its full time it sets the step output
# relaunch=true, and the workflow starts the next loop itself (GitHub's scheduler is often hours late).
set -uo pipefail

: "${STATE_DIR:=state}"
CYCLE="${CYCLE_SECONDS:-120}"
LOOP="${LOOP_SECONDS:-20700}"          # 5 h 45 min
SAVE_EVERY="${SAVE_EVERY_SECONDS:-600}" # push the state at least every 10 min (and right after any notification)
VIS="${DEALBOT_REPO_VISIBILITY:-unknown}"
SUMMARY_FILE="${GITHUB_STEP_SUMMARY:-}"

single() {
  python -m dealbot run --state-dir "$STATE_DIR" ${MERCHANTS:+--merchants "$MERCHANTS"}
}

if [ "$VIS" != "public" ] || [ -n "${MERCHANTS:-}" ] || [ -n "${DEALBOT_DRY_RUN:-}" ]; then
  [ "$VIS" != "public" ] && echo "::notice::Repository visibility is '$VIS': running a single cycle (the always-on loop needs a public repository to stay free)."
  single
  exit $?
fi

last_sent() {  # notifications sent by the most recent cycle
  python - "$STATE_DIR/runs.jsonl" <<'PY' 2>/dev/null || echo 0
import json, sys
lines = open(sys.argv[1], encoding="utf-8").read().splitlines()
print(json.loads(lines[-1]).get("sent", 0) if lines else 0)
PY
}

start=$SECONDS
last_save=$SECONDS
cycles=0
failures=0
table="| # | Started (UTC) | Duration | Sent | Result |"$'\n'"|---|---|---|---|---|"

while [ $((SECONDS - start)) -lt "$LOOP" ]; do
  t0=$SECONDS
  cycles=$((cycles + 1))
  echo "::group::cycle $cycles ($(date -u +%H:%M:%S) UTC)"
  GITHUB_STEP_SUMMARY="" python -m dealbot run --state-dir "$STATE_DIR"
  rc=$?
  echo "::endgroup::"
  sent=$(last_sent)
  table+=$'\n'"| $cycles | $(date -u -d "@$(( $(date +%s) - (SECONDS - t0) ))" +%H:%M:%S) | $((SECONDS - t0))s | $sent | $([ $rc -eq 0 ] && echo ok || echo "exit $rc") |"
  if [ $rc -ne 0 ]; then
    failures=$((failures + 1))
    echo "::warning::cycle $cycles failed (exit $rc), $failures in a row"
    if [ $failures -ge 3 ]; then
      echo "::error::3 failed cycles in a row - stopping the loop (the next scheduled run retries)"
      break
    fi
  else
    failures=0
  fi
  if [ "$sent" != "0" ] || [ $((SECONDS - last_save)) -ge "$SAVE_EVERY" ]; then
    if bash scripts/state_save.sh >/dev/null; then last_save=$SECONDS; else echo "::warning::state save failed"; fi
  fi
  wait_s=$((CYCLE - (SECONDS - t0)))
  [ $wait_s -gt 0 ] && [ $((SECONDS - start + wait_s)) -lt "$LOOP" ] && sleep "$wait_s"
done

if [ -n "$SUMMARY_FILE" ]; then
  {
    echo "## Always-on loop: $cycles cycles in $(( (SECONDS - start) / 60 )) min"
    echo
    [ -f "$STATE_DIR/last_run.md" ] && { echo "### Last cycle"; echo; cat "$STATE_DIR/last_run.md"; echo; }
    echo "### All cycles"
    echo
    echo "$table"
  } >> "$SUMMARY_FILE"
fi
[ $failures -ge 3 ] && exit 1
# completed the full loop time: ask the workflow to start the next loop straight away
[ $((SECONDS - start)) -ge $((LOOP - CYCLE)) ] && [ -n "${GITHUB_OUTPUT:-}" ] && echo "relaunch=true" >> "$GITHUB_OUTPUT"
exit 0
