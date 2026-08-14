#!/usr/bin/env bash
# Watches the live run for a FloodWait/stop on account 1 and fails over to
# account 2 automatically. collect.py itself never exits on a plain FloodWait
# -- it pauses in-process and self-resumes on the SAME account -- so getting
# onto a different account requires an external watcher to kill it and
# restart run_pipeline.sh with .env repointed. That's what this does.
#
# Scope: a single one-shot failover, account 1 -> account 2, per your
# instruction. It does not cascade further (e.g. 2 -> 3) since that wasn't
# asked for and account 3's own FloodWait doesn't clear until 2026-08-13
# 12:51 IST anyway.
set -uo pipefail
cd "$(dirname "$0")"

LOG=account_failover.log
STOP_REASON=runs/full/STOP_REASON.txt
PYTHON=.venv/bin/python3

log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*" | tee -a "$LOG"; }

log "failover watcher started (PID $$), watching for account-1 FloodWait/stop"

while true; do
  sleep 60

  if ! pgrep -f "collect.py --students students.full.csv" > /dev/null; then
    log "collect.py is no longer running (finished, or already stopped for a" \
        "non-FloodWait reason) -- nothing to fail over. Watcher exiting."
    exit 0
  fi

  if ! grep -q '^TELEGRAM_API_ID=35756318' .env; then
    log "account 1 is no longer the active account in .env (someone/something" \
        "already changed it) -- watcher exiting, nothing more for it to do."
    exit 0
  fi

  if [ -s "$STOP_REASON" ] && grep -qE '=== (PAUSED|STOPPED)' "$STOP_REASON"; then
    log "detected a pause/stop while account 1 is active:"
    log "$(head -3 "$STOP_REASON")"
    log "failing over to account 2 (Prasanna) now"

    pkill -f "run_pipeline.sh students.full.csv" 2>/dev/null
    pkill -f "collect.py --students students.full.csv" 2>/dev/null
    sleep 3
    pkill -9 -f "run_pipeline.sh students.full.csv" 2>/dev/null
    pkill -9 -f "collect.py --students students.full.csv" 2>/dev/null

    "$PYTHON" toggle_account.py 2 | tee -a "$LOG"

    nohup ./run_pipeline.sh students.full.csv evals/questions.realdata.json full 4 \
      > /dev/null 2>&1 &
    disown
    log "restarted run_pipeline.sh on account 2 (new PID group $!)"
    log "failover watcher's job is done -- exiting (no further cascading)."
    exit 0
  fi
done
