#!/usr/bin/env bash
# One-off: student 23f3001874@ds.study.iitm.ac.in emailed saying their bot
# (aayush_tds_databot) broke mid-eval (400 error on Q1, garbage "internal
# error" answer on Q2) and is back up now. Waits for the main collect.py run
# to finish (so we don't run two Telethon clients on the same account 3
# session concurrently), then resets just this student's two result files
# and does a scoped one-row resume against the EXISTING shared
# runs/full/inputs.json + runs/full/data (does NOT regenerate them -- that
# would clobber the full 595-student inputs/key files), then refreshes
# grade.json for everyone.
set -uo pipefail
cd "$(dirname "$0")"

LOG=retry_student.log
EMAIL="23f3001874@ds.study.iitm.ac.in"
SLUG="23f3001874_ds_study_iitm_ac_in"
PYTHON=.venv/bin/python3

log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*" | tee -a "$LOG"; }

log "retry watcher started (PID $$), waiting for main run to finish before retrying $EMAIL"

while pgrep -f "collect.py --students students.full.csv" > /dev/null; do
  sleep 60
done
log "main run finished -- proceeding with retry for $EMAIL"

rm -f "runs/full/data/${SLUG}/life_expectancy_covid_ratio.json" \
      "runs/full/data/${SLUG}/earthquake_magnitude_range_day.json"
log "reset both result files for $EMAIL"

echo "email,github_url,telegram_bot_username" > students.retry_one.csv
grep "^${EMAIL}," students.full.csv >> students.retry_one.csv
log "wrote one-row roster: $(tail -1 students.retry_one.csv)"

"$PYTHON" -u collect.py --students students.retry_one.csv --questions evals/questions.realdata.json \
  --inputs runs/full/inputs.json --data-dir runs/full/data --concurrency 1 2>&1 | tee -a "$LOG"

log "re-running grade.py on the FULL roster to refresh everyone's grade.json"
"$PYTHON" grade.py --students students.full.csv --questions evals/questions.realdata.json \
  --key runs/full/key.json --data-dir runs/full/data 2>&1 | tee -a "$LOG"

log "retry for $EMAIL done. Result:"
cat "runs/full/data/${SLUG}/life_expectancy_covid_ratio.json" | tee -a "$LOG"
echo | tee -a "$LOG"
cat "runs/full/data/${SLUG}/earthquake_magnitude_range_day.json" | tee -a "$LOG"
echo | tee -a "$LOG"
cat "runs/full/data/${SLUG}/grade.json" | tee -a "$LOG"
log "retry watcher exiting."
