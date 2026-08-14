#!/usr/bin/env python3
"""Sends eval questions (evals/questions.json) to student Telegram bots and
records each student's answer, one file per (student, question), under
data/<slug>/<question_id>.json.

Processes ONE QUESTION AT A TIME across the whole class ("question-major"),
not one student's whole question set at a time - for large classes this can
take days, and question-major means no student sees question 2's content
before every student has had their turn at question 1, bounding leakage
across the class.

Within a question, students are processed concurrently (bounded by
--concurrency, throttled by --stagger-seconds between conversation starts)
so wall-clock time isn't students x timeout - safer under Telegram's
anti-spam heuristics because new first-contacts trickle in rather than
bursting.

Every attempt records one JSON file per (student, question) with a `status`:
    ok        - got replies (grading decides correctness)
    timeout   - message sent, no reply within timeout_seconds (student's bot)
    bad_bot   - username unresolvable / not a bot (student's problem)
    forbidden - peer's privacy settings block us (403 FORBIDDEN); not
                retryable, not our account's problem
    error     - our-side/unexpected failure (network, etc.), captured with a
                reason and RE-ATTEMPTED on the next run
timeout_seconds is the budget for the whole (possibly multi-turn) exchange.

Resumable at any scale: a terminal outcome (ok/timeout/bad_bot/forbidden) is
skipped on re-run; only `error` files are retried. The run never stops for an
ordinary per-student failure. Error handling follows the categories
documented at https://core.telegram.org/api/errors:

  420 FLOOD (FloodWaitError, FloodPremiumWaitError, ...): "Please wait %d
    seconds before repeating the action" -- X is server-computed per
    request, there is no documented formula or safe rate to target
    prospectively. Any such error, of any duration (we've seen up to
    ~22.5h), pauses the WHOLE run (not just the one request that triggered
    it, since in practice the wait has been near-identical across many
    different peers -- consistent with an account-level restriction, not a
    per-peer one) until that many seconds have elapsed on the same account/
    session, then resumes automatically and retries. The documented remedy
    is "wait, then repeat" on the SAME account -- not switching accounts.
  PeerFloodError (a separate, no-fixed-wait error): bounded exponential
    backoff via run_wave_resilient before giving up.
  401 UNAUTHORIZED / AUTH_KEY_DUPLICATED (UnauthorizedError, AuthKeyError:
    session revoked/expired, account deactivated, or the session used by
    two processes at once): our session itself is dead, no wait fixes it --
    hard-stops immediately with guidance to run login.py again.
  403 FORBIDDEN (ForbiddenError, e.g. UserPrivacyRestrictedError): recorded
    as the terminal "forbidden" status for that one student, not retried.

After any stop, you just re-run - already-collected results are preserved
and skipped.

Usage:
    python collect.py --students students.csv
"""
import argparse
import asyncio
import csv
import json
import os
import re
import sys
import time
from pathlib import Path
from string import Template

from dotenv import load_dotenv
load_dotenv()

from telethon import TelegramClient
from telethon.errors import (AuthKeyError, FloodError, ForbiddenError,
                              InputUserDeactivatedError, PeerFloodError,
                              UnauthorizedError, UsernameInvalidError,
                              UsernameNotOccupiedError)
from telethon.sessions import StringSession
# Per https://core.telegram.org/api/errors:
#   401 UNAUTHORIZED -> UnauthorizedError (SessionRevoked/Expired,
#       AuthKeyUnregistered/Invalid, UserDeactivated, ...): our session is
#       dead. No wait fixes this -- needs a fresh login.py run.
#   406 (AUTH_KEY_DUPLICATED) -> AuthKeyError: two processes used the same
#       session concurrently and the server invalidated it. Also needs a
#       fresh login.py run. (We've actually hit near-misses of this before,
#       from duplicate collect.py processes during restarts.)
#   403 FORBIDDEN -> ForbiddenError (UserPrivacyRestricted, ...): a specific
#       peer's privacy settings, not retryable, not our account's problem.
#   420 FLOOD -> FloodError (FloodWaitError, FloodPremiumWaitError, ...):
#       handled by the pause-and-resume gate below.
#   PeerFloodError is its own thing (403 BadRequest family, not FloodError) -
#       handled separately by run_wave_resilient, unchanged.

# Rate-limit backoff knobs (seconds). PeerFlood (no server-given wait) still
# uses bounded exponential backoff before giving up; see run_wave_resilient.
BACKOFF_BASE = 30
PEERFLOOD_RETRIES = 5
PEERFLOOD_MAX_WAIT = 3600
# Small safety margin added on top of whatever wait Telegram actually asks
# for, so we don't resume at the exact instant the window reopens.
FLOOD_RESUME_BUFFER = 15

TERMINAL = {"ok", "timeout", "bad_bot", "forbidden"}  # recorded outcomes not retried on re-run

# Shared across all concurrent tasks in this process: the epoch timestamp
# before which nobody should send a new request. Set by whichever task hits
# a FloodWaitError first; every task (including ones already in flight)
# checks/waits on this before each attempt, so a flood on peer A also pauses
# peer B's next attempt -- matching the observed reality that these waits
# are account-level, not per-peer.
_flood_pause_until = 0.0


async def _wait_out_global_pause(email, qid, data_dir):
    remaining = _flood_pause_until - time.time()
    if remaining > 0:
        print(f"[{email}] {qid}: waiting out account-level FloodWait, "
              f"{remaining:.0f}s remaining before retrying...")
        _write_status(data_dir)  # so STATUS.txt shows PAUSED immediately, not just at next completion
        await asyncio.sleep(remaining)
        _write_status(data_dir)  # clears the PAUSED line once this wait is over
        _clear_stop_reason(data_dir)
        _banner(f"RESUMED (FloodWait cleared): [{email}] {qid}")


# Simple numeric progress tracker, written to <data_dir's parent>/STATUS.txt
# after every completed (student, question) attempt -- so progress can be
# checked with `cat`/`watch`, no need to ask the assistant.
_progress = {"q_index": 0, "q_total": 0, "q_id": "", "done": 0, "total": 0,
             "attempted": 0, "to_attempt": 0}


def _status_path(data_dir):
    return Path(data_dir).parent / "STATUS.txt"


def _stop_reason_path(data_dir):
    return Path(data_dir).parent / "STOP_REASON.txt"


def _write_stop_reason(data_dir, kind, reason, resumes_at=None, action=None):
    """The one canonical file to check (or hand to an agent) when something
    needed attention. Exists only while something is paused/stopped; cleared
    automatically once a pause resolves or a fresh run starts cleanly."""
    lines = [
        f"=== {kind} at {time.strftime('%Y-%m-%d %H:%M:%S')} ===",
        f"REASON: {reason}",
    ]
    if resumes_at:
        lines.append(f"RESUMES AUTOMATICALLY AT: {resumes_at}")
        lines.append("ACTION NEEDED: none by default -- the script resumes itself. "
                      "If this is taking too long or you want a second opinion, hand "
                      "this file plus runs/full/pipeline.log to an agent.")
    else:
        lines.append("RESUMES AUTOMATICALLY: no -- this requires a human action first.")
        if action:
            lines.append(f"ACTION NEEDED: {action}")
    p = _stop_reason_path(data_dir)
    tmp = p.with_suffix(".tmp")
    tmp.write_text("\n".join(lines) + "\n")
    tmp.rename(p)


def _clear_stop_reason(data_dir):
    _stop_reason_path(data_dir).unlink(missing_ok=True)


def _banner(message):
    """Unmissable terminal output for anything that pauses or stops the run
    -- no need to parse a stack trace or scroll back through normal log
    lines to understand what happened."""
    line = "=" * min(len(message) + 4, 100)
    print(f"\n{line}\n  {message}\n{line}\n", flush=True)


def _write_status(data_dir):
    p = _progress
    pct = (p["done"] / p["total"] * 100) if p["total"] else 0
    pause_remaining = max(0, _flood_pause_until - time.time())
    lines = [
        f"question {p['q_index']}/{p['q_total']}: {p['q_id']}",
        f"students done: {p['done']}/{p['total']} ({pct:.1f}%)",
    ]
    if pause_remaining > 0:
        lines.append(f"PAUSED: FloodWait, resuming in {pause_remaining:.0f}s")
    lines.append(f"updated: {time.strftime('%Y-%m-%d %H:%M:%S')}")
    tmp = _status_path(data_dir).with_suffix(".tmp")
    tmp.write_text("\n".join(lines) + "\n")
    tmp.rename(_status_path(data_dir))


def slugify(email):
    return re.sub(r"[^a-zA-Z0-9]+", "_", email.strip().lower()).strip("_")


def render(text, vars_):
    """Fill $name placeholders with this student's vars (as JSON literals).
    substitute() raises KeyError if the text needs a var we didn't generate -
    fail loudly here, before anything is sent to a bot."""
    try:
        return Template(text).substitute({k: json.dumps(v) for k, v in vars_.items()})
    except KeyError as e:
        raise SystemExit(f"message needs var {e} not generated for this student: {text!r}")


def result_path(data_dir, email, question_id):
    d = Path(data_dir) / slugify(email)
    d.mkdir(parents=True, exist_ok=True)
    return d / f"{question_id}.json"


def write_result_atomic(path, result):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(result, indent=2))
    tmp.rename(path)


async def _converse(client, bot, messages, timeout, email, qid, data_dir):
    """Run the exchange and classify the outcome as (status, detail, sent,
    replies). Every failure is captured except PeerFloodError, which is
    account-level and re-raised to pause the whole run.

    FloodWaitError has no retry limit: per the documented contract, the
    correct response to "wait X seconds" is to wait X seconds (on this same
    account/session) and then repeat the action -- however large X is. We do
    that via the shared _flood_pause_until gate rather than per-task, so one
    task's flood also holds back every other task's next attempt."""
    global _flood_pause_until
    while True:
        await _wait_out_global_pause(email, qid, data_dir)
        sent, replies = [], []
        try:
            async with client.conversation(bot, timeout=timeout) as conv:
                for msg in messages:
                    await conv.send_message(msg)
                    sent.append(msg)
                    replies.append((await conv.get_response()).raw_text)
            return "ok", None, sent, replies
        except asyncio.TimeoutError:
            return "timeout", "no reply within budget", sent, replies
        except (UsernameInvalidError, UsernameNotOccupiedError,
                InputUserDeactivatedError, ValueError) as e:
            # bad username, or the bot's own Telegram account was deleted -
            # permanent, student's problem, never fixed by retrying.
            return "bad_bot", str(e), sent, replies
        except ForbiddenError as e:
            # 403 FORBIDDEN, e.g. UserPrivacyRestrictedError: this specific
            # peer's privacy settings, not our account's problem, and not
            # something a retry ever fixes -> terminal, like bad_bot.
            return "forbidden", f"{type(e).__name__}: {e}", sent, replies
        except PeerFloodError:
            raise  # account-level rate limit -> handled by run_wave_resilient
        except (UnauthorizedError, AuthKeyError) as e:
            # 401 UNAUTHORIZED / AUTH_KEY_DUPLICATED: our session itself is
            # dead (revoked, expired, deactivated, or invalidated by a
            # second process using the same session concurrently). No wait
            # fixes this -- stop immediately rather than let every remaining
            # student fail identically and get logged as a misleading
            # generic "error".
            action = (
                "Run login.py again for a fresh TELEGRAM_SESSION_STRING (revoked/expired/"
                "deactivated session), or if this is AuthKeyDuplicatedError, first check "
                "`ps aux | grep collect.py` for a duplicate already-running process before "
                "assuming it's something else. Update .env, then re-run "
                "./run_pipeline.sh (already-collected results are preserved and skipped)."
            )
            reason = f"{type(e).__name__}: {e}"
            _write_stop_reason(data_dir, "STOPPED", reason, action=action)
            _banner(f"STOPPED (needs you): {reason}")
            sys.exit(f"FATAL: {reason}\n{action}")
        except FloodError as e:
            # 420 FLOOD (FloodWaitError, FloodPremiumWaitError, ...): all
            # expose .seconds. Per the documented contract, wait that many
            # seconds on this same account/session, then repeat -- however
            # large. Pauses the WHOLE run via the shared gate, not just this
            # one request, since these waits have been near-identical across
            # different peers in practice (account-level, not per-peer).
            resume_at = time.time() + e.seconds + FLOOD_RESUME_BUFFER
            if resume_at > _flood_pause_until:
                _flood_pause_until = resume_at
            resumes_at_str = time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(_flood_pause_until))
            reason = f"{type(e).__name__} {e.seconds}s ({e.seconds / 3600:.2f}h) on [{email}] {qid}"
            _write_stop_reason(data_dir, "PAUSED", reason, resumes_at=resumes_at_str)
            _banner(f"PAUSED (auto-resuming at {resumes_at_str}): {reason}")
            _write_status(data_dir)
            # loop back around: _wait_out_global_pause will sleep out the
            # (possibly extended-by-another-task) shared window before retry
        except Exception as e:  # our-side/unexpected -> capture, retry on next run
            return "error", f"{type(e).__name__}: {e}", sent, replies


async def run_one(client, row, question, vars_, data_dir, sem):
    email = row["email"]
    out_path = result_path(data_dir, email, question["id"])
    if out_path.exists() and json.loads(out_path.read_text()).get("status") in TERMINAL:
        # Already resolved in a previous run - not re-attempted, but still
        # counts toward this question's progress (set once up front in
        # main_async, not here) so a resumed run's STATUS.txt isn't wrong.
        return

    messages = [render(t, vars_) for t in question["messages"]]  # raises before any send if a placeholder is unfilled
    async with sem:
        _progress["attempted"] += 1
        # "attempted" counts NEW attempts this run, not position in the full
        # roster -- already-resolved students (see the early return above)
        # never reach here at all, so this label must not look like "N/595"
        # (which reads as "starting over"). "to_attempt" = total - however
        # many were already done when this question started.
        print(f"[Q{_progress['q_index']}/{_progress['q_total']} {question['id']}] "
              f"new attempt {_progress['attempted']}/{_progress['to_attempt']} this run "
              f"({_progress['done']}/{_progress['total']} total resolved so far): {email} -- starting...")
        status, detail, sent, replies = await _converse(
            client, row["telegram_bot_username"], messages, question.get("timeout_seconds", 300),
            email, question["id"], data_dir)

    result = {"status": status, "vars": vars_, "sent": sent, "replies": replies}
    if detail:
        result["detail"] = detail
    write_result_atomic(out_path, result)
    print(f"[{email}] {question['id']}: {status} ({len(replies)} replies)")

    _progress["done"] += 1
    _write_status(data_dir)


async def run_question_wave(client, students, question, inputs_q, data_dir, concurrency, stagger_seconds):
    sem = asyncio.Semaphore(concurrency)
    tasks = []
    for row in students:
        tasks.append(asyncio.create_task(
            run_one(client, row, question, inputs_q[row["email"]], data_dir, sem)))
        await asyncio.sleep(stagger_seconds)  # throttles how fast new bots get first-contacted

    for coro in asyncio.as_completed(tasks):
        try:
            await coro
        except PeerFloodError:
            for t in tasks:
                t.cancel()
            raise  # to run_wave_resilient, which backs off and retries the wave


async def run_wave_resilient(client, students, question, inputs_q, data_dir, concurrency, stagger_seconds):
    """Run a question wave, absorbing account-level PeerFlood rate limiting with
    exponential backoff. Re-running the wave naturally resumes (done students
    are skipped). Only a PeerFlood that persists past the retries stops the run."""
    for attempt in range(PEERFLOOD_RETRIES):
        try:
            await run_question_wave(client, students, question, inputs_q,
                                    data_dir, concurrency, stagger_seconds)
            _clear_stop_reason(data_dir)
            return
        except PeerFloodError:
            wait = min(BACKOFF_BASE * 2 ** attempt, PEERFLOOD_MAX_WAIT)
            resumes_at_str = time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(time.time() + wait))
            reason = f"PeerFlood (account rate-limited), attempt {attempt + 1}/{PEERFLOOD_RETRIES}"
            _write_stop_reason(data_dir, "PAUSED", reason, resumes_at=resumes_at_str)
            _banner(f"PAUSED (auto-resuming at {resumes_at_str}): {reason}")
            await asyncio.sleep(wait)
    action = ("Verify the account via @SpamBot in Telegram, then re-run ./run_pipeline.sh - "
              "recorded students (and our-side 'error' retries) are handled correctly.")
    reason = f"still PeerFlood-limited after {PEERFLOOD_RETRIES} backed-off retries"
    _write_stop_reason(data_dir, "STOPPED", reason, action=action)
    _banner(f"STOPPED (needs you): {reason}")
    sys.exit(f"FATAL: {reason}\n{action}")


def _count_terminal(students, question, data_dir):
    done = 0
    for row in students:
        p = result_path(data_dir, row["email"], question["id"])
        if p.exists() and json.loads(p.read_text()).get("status") in TERMINAL:
            done += 1
    return done


async def main_async(students, questions, inputs, data_dir, concurrency, stagger_seconds):
    api_id = int(os.environ["TELEGRAM_API_ID"])
    api_hash = os.environ["TELEGRAM_API_HASH"]
    # Telethon's defaults (connection_retries=5, retry_delay=1s) give up after
    # ~5s of reconnect attempts and then silently stay disconnected -- every
    # subsequent request instantly raises ConnectionError instead of the
    # process noticing and stopping. connection_retries=None retries forever
    # (Telethon's documented value for "never give up"), so a transient
    # network blip self-heals instead of leaving the run stuck for hours.
    client = TelegramClient(
        StringSession(os.environ["TELEGRAM_SESSION_STRING"]), api_id, api_hash,
        connection_retries=None, retry_delay=5,
    )
    _clear_stop_reason(data_dir)  # a fresh start implies any prior stop was already addressed
    async with client:
        for i, question in enumerate(questions, 1):  # question-major: everyone finishes Q_n before Q_n+1 starts
            already_done = _count_terminal(students, question, data_dir)
            print(f"=== question '{question['id']}' ({i}/{len(questions)}): {len(students)} students, "
                  f"{already_done} already resolved from a previous run, "
                  f"{len(students) - already_done} still need a new attempt ===")
            _progress.update(q_index=i, q_total=len(questions), q_id=question["id"],
                              done=already_done, total=len(students),
                              attempted=0, to_attempt=len(students) - already_done)
            _write_status(data_dir)
            await run_wave_resilient(client, students, question, inputs[question["id"]],
                                     data_dir, concurrency, stagger_seconds)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--students", required=True, help="roster CSV: email,github_url,telegram_bot_username")
    ap.add_argument("--questions", default="evals/questions.json")
    ap.add_argument("--inputs", default="inputs.json", help="from generate.py; run it first")
    ap.add_argument("--data-dir", default="data")
    ap.add_argument("--concurrency", type=int, default=5, help="max simultaneous bot conversations")
    ap.add_argument("--stagger-seconds", type=float, default=2.0,
                     help="min delay between starting new conversations")
    args = ap.parse_args()

    students = list(csv.DictReader(open(args.students, newline="")))
    questions = json.load(open(args.questions))
    inputs = json.load(open(args.inputs))

    missing = [r["email"] for q in questions for r in students if r["email"] not in inputs.get(q["id"], {})]
    if missing:
        sys.exit(f"{len(missing)} (student, question) pairs missing from {args.inputs} - "
                 f"run generate.py first. e.g. {missing[:3]}")

    asyncio.run(main_async(students, questions, inputs, args.data_dir, args.concurrency, args.stagger_seconds))


if __name__ == "__main__":
    main()
