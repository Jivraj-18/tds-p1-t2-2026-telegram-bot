#!/usr/bin/env bash
# End-to-end grading pipeline: generate -> collect -> grade -> summarize.
#
# Usage:
#   ./run_pipeline.sh <students.csv> <questions.json> <run-name> [concurrency]
#
# Example (3-student smoke test):
#   ./run_pipeline.sh students.smoketest.csv evals/questions.realdata.json smoketest 3
#
# Example (full class run):
#   ./run_pipeline.sh students.full.csv evals/questions.json full 5
#
# What it does:
#   1. generate.py   -- builds inputs.json (per-student vars, sent to bots) and
#                        key.json (private answer key). No network calls.
#   2. collect.py    -- opens a real Telegram conversation with each bot (as a
#                        Telegram USER account, not a bot-to-bot call) and asks
#                        every question in evals/questions.json, in order.
#                        Resumable: already-answered (student, question) pairs
#                        are skipped on rerun.
#   3. grade.py      -- offline exact-match grading against key.json. No
#                        network. Freely re-runnable any time.
#   4. Prints a compact per-student x per-question summary table.
#
# All artifacts land under runs/<run-name>/ so different rosters/question sets
# never collide or overwrite each other.

set -uo pipefail

# Use this repo's own venv (has telethon + python-dotenv installed) rather
# than whatever bare `python3` resolves to on the caller's PATH.
PYTHON="$(dirname "$0")/.venv/bin/python3"

STUDENTS="${1:?usage: ./run_pipeline.sh <students.csv> <questions.json> <run-name> [concurrency]}"
QUESTIONS="${2:?questions.json path required}"
RUN_NAME="${3:?run name required, e.g. smoketest or full}"
CONCURRENCY="${4:-5}"

RUN_DIR="runs/${RUN_NAME}"
mkdir -p "${RUN_DIR}/data"

INPUTS="${RUN_DIR}/inputs.json"
KEY="${RUN_DIR}/key.json"
DATA_DIR="${RUN_DIR}/data"
LOG="${RUN_DIR}/pipeline.log"

# Every run appends to its own persistent log (with timestamps), in addition
# to printing to the terminal -- so nothing is lost if the terminal closes,
# and there's always something concrete to paste/share if a step fails.
exec > >(stdbuf -oL -- bash -c 'while IFS= read -r line; do printf "[%s] %s\n" "$(date "+%Y-%m-%d %H:%M:%S")" "$line"; done' | tee -a "$LOG") 2>&1
LOGGER_PID=$!
# Wait for the async logger above to drain before the script actually exits,
# so terminal output stays in order even on early/error exits. Must close our
# own stdout/stderr FIRST -- they're the pipe's write end, so the logger can
# only see EOF and finish once we explicitly close them; a bare `wait` here
# deadlocks forever (this script hangs on exit, indefinitely, without it).
trap 'exec 1>&- 2>&-; wait "$LOGGER_PID"' EXIT

log_step() { echo; echo "=== $* ==="; }

log_step "run-name=${RUN_NAME} students=${STUDENTS} questions=${QUESTIONS} concurrency=${CONCURRENCY}"
log_step "log file: ${LOG}"

log_step "[1/3] generate.py -- building inputs + private key (no network)"
"$PYTHON" generate.py --students "${STUDENTS}" --questions "${QUESTIONS}" \
  --out "${INPUTS}" --key "${KEY}"
gen_status=$?
if [ "$gen_status" -ne 0 ]; then
  echo "FAILED at generate.py (exit ${gen_status}). Nothing was sent to Telegram. See above for the Python traceback."
  exit "$gen_status"
fi

log_step "[2/3] collect.py -- messaging real bots on Telegram (concurrency=${CONCURRENCY})"
echo "    This sends real messages. Resumable: rerun this script any time to pick up"
echo "    students/questions that timed out or weren't reached yet."
"$PYTHON" -u collect.py --students "${STUDENTS}" --questions "${QUESTIONS}" \
  --inputs "${INPUTS}" --data-dir "${DATA_DIR}" --concurrency "${CONCURRENCY}"
collect_status=$?
if [ "$collect_status" -ne 0 ]; then
  echo "collect.py exited non-zero (${collect_status}). This can be partial (some students/questions"
  echo "may have succeeded before the failure -- check ${DATA_DIR}/<slug>/*.json). Rerun this script"
  echo "to resume; already-answered (student, question) pairs are skipped automatically."
  echo "Continuing to grade.py anyway, to report whatever was collected so far."
fi

log_step "[3/3] grade.py -- offline exact-match grading (no network)"
"$PYTHON" grade.py --students "${STUDENTS}" --questions "${QUESTIONS}" \
  --key "${KEY}" --data-dir "${DATA_DIR}"
grade_status=$?
if [ "$grade_status" -ne 0 ]; then
  echo "FAILED at grade.py (exit ${grade_status})."
fi

log_step "Summary"
"$PYTHON" - "$STUDENTS" "$QUESTIONS" "$DATA_DIR" <<'PYEOF'
import csv, json, re, sys
from pathlib import Path

students_csv, questions_path, data_dir = sys.argv[1:4]

def slugify(email):
    return re.sub(r"[^a-zA-Z0-9]+", "_", email.strip().lower()).strip("_")

questions = json.load(open(questions_path))
qids = [q["id"] for q in questions]

header = ["email"] + qids
widths = [max(len(h), 24 if h == "email" else 12) for h in header]
print(" | ".join(h.ljust(w) for h, w in zip(header, widths)))
print("-+-".join("-" * w for w in widths))

for row in csv.DictReader(open(students_csv, newline="")):
    email = row["email"]
    grade_path = Path(data_dir) / slugify(email) / "grade.json"
    cells = [email]
    if not grade_path.exists():
        cells += ["(not run)"] * len(qids)
    else:
        rows = {r["question_id"]: r for r in json.loads(grade_path.read_text())}
        for qid in qids:
            r = rows.get(qid)
            if r is None:
                cells.append("?")
            elif r.get("correct") is True:
                cells.append("CORRECT")
            elif r.get("status") not in ("ok",):
                cells.append(r.get("status", "?"))
            else:
                cells.append("wrong")
    print(" | ".join(c.ljust(w) for c, w in zip(cells, widths)))
PYEOF

echo
echo "Raw per-student detail: ${DATA_DIR}/<slug>/{maternal_mortality_state,...}.json and grade.json"
echo "Full run log: ${LOG}"

if [ "$gen_status" -ne 0 ] || [ "$grade_status" -ne 0 ]; then
  exit 1
fi
if [ "$collect_status" -ne 0 ]; then
  echo "NOTE: exiting non-zero because collect.py had errors (see above), even though grading ran on partial data."
  exit "$collect_status"
fi
exit 0
