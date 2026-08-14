# TDS P1 — Telegram bot grading pipeline

Sends a fixed set of questions to each student's Telegram bot and grades the
replies, at class scale. Three decoupled stages — only `collect.py` touches
Telegram:

```
questions.json                    # messages + recipes + answer spec
   │  generate.py   (no network)
   ├─▶ inputs.json  public   { qid: { email: {<vars>} } }   per-student inputs
   └─▶ key.json     private  { qid: { email: <answer> } }   per-student answers
   │  collect.py    (Telegram: render, send, record raw)
   └─▶ data/<slug>/<qid>.json    { status, vars, sent, replies }
   │  grade.py      (no network: extract reply, compare to key.json)
   └─▶ data/<slug>/grade.json
```

`inputs.json`/`data/`/`key.json` are git-ignored; `key.json` is the private
answer key — never publish it.

## Setup

```
uv sync            # or: pip install -r requirements.txt
```

Bots can't message bots, so the grader logs in as a Telegram **user account**.
Copy `.env.example` to `.env` and fill it in (each step is in its comments):

- `TELEGRAM_API_ID` / `TELEGRAM_API_HASH` — https://my.telegram.org → *API
  development tools* → create an app.
- `TELEGRAM_SESSION_STRING` — run `python3 login.py` once in a real terminal
  (asks for your phone + the login code Telegram texts you); paste what it prints.
- `BOT_TOKEN` — only for the test bot below: message `@BotFather` → `/newbot`.

Use a number dedicated to grading. Roster is a CSV:
`email,github_url,telegram_bot_username`.

To test the pipeline without real students, run `python3 test_bot/fake_student_bot.py`
in its own terminal (needs `BOT_TOKEN`) and put its `@username` in a one-row roster.

## Run

```
python3 generate.py --students students.csv    # -> inputs.json, key.json
python3 collect.py  --students students.csv    # the only Telegram step
python3 grade.py    --students students.csv    # -> data/<slug>/grade.json
```

`collect.py` is resumable and safe to re-run: it records a `status` per attempt
— `ok` / `timeout` / `bad_bot` (terminal, skipped) or `error` (our-side,
retried). It never stops for a per-student failure, only for Telegram rate
limits (FloodWait → backoff-and-retry; persistent PeerFlood → stop, verify via
`@SpamBot`, re-run). Inputs are drawn deterministically from `email + question
id`, so runs are reproducible. Tune `--concurrency` (5) / `--stagger-seconds`
(2) to stay under Telegram's anti-spam limits.

## Answer contract

**What your bot receives:** a plain-text Telegram message from the grader's user
account (a real account, not a bot) containing one data-analysis question — no
attachments; everything the agent needs is in the text. Some questions are
multi-turn (a sequence of messages); answer the **last** one. Placeholders like
`$inputs` are substituted with that student's own values before sending.

A bot's **final reply must be exactly one JSON object, nothing else** — with two
keys:

```
{"answer": <your answer, in the shape the message asks for>, "log_url": "https://your-host/run.jsonl"}
```

- `answer` — the actual answer, shaped exactly as the message asks. This is the
  only field graded automatically (compared to the private key).
- `log_url` — a **public, `wget`-able** URL to your agent's run log as **JSONL**
  (a bucket, Google Drive, anywhere). Graders download it for offline review; it
  is *not* fetched by `grade.py`. Its shape is up to you — one JSON object per line
  capturing what your agent did.

Anything else (prose around the JSON, a missing `answer` key, non-JSON) is a
`format_error`.

**Worked example.** Your bot receives *exactly this message*:

```
Which state has the highest maternal mortality rate based on MOSPI data? Reply with ONLY this JSON object and nothing else: {"answer": {"state": "<state name>"}, "log_url": "<public wget-able URL to your agent's JSONL log>"}
```

and must reply with exactly:

```json
{"answer": {"state": "Assam"}, "log_url": "https://your-host/run.jsonl"}
```

The `{"state": …}` shape is specific to this question — each message spells out
the JSON shape it wants, so it isn't a fixed format. This repo is shared so you
can **self-test your bot end to end** against the same pipeline we grade with.

## Adding a question — edit `evals/questions.json` only

```json
{
  "id": "flow_rate_forecast",
  "timeout_seconds": 300,
  "randomize":     { "inputs": "rng.sample(range(10, 500), 5)" },
  "messages": ["Forecast for these inputs: $inputs. Reply with ONLY {\"answer\": {\"values\": [<numbers>]}, \"log_url\": \"<public JSONL log URL>\"}."],
  "expected_code": "{\"values\": [round(x * 1.02, 2) for x in inputs]}"
}
```

`randomize` draws per-student inputs (seeded `rng`, plus `math`/`statistics`);
omit it for questions with no inputs. `messages` uses `$name` placeholders
(literal `$` → `$$`); a list is a multi-turn exchange. Give the answer as a
static `expected`, or `expected_code` — a formula over that student's `vars`.
A new *match type* (e.g. numeric tolerance) is the only thing needing code: add
a branch to `grade()` in `grade.py`. Grading is exact-match today.
