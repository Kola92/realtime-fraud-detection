# Real-Time Fraud Detection Service

A streaming fraud detector you can watch work. A seeded generator invents banking traffic
(card payments, transfers, USSD) with five fraud scenarios mixed in. Each transaction goes
through Redis Streams to a scorer that runs eight rules and an Isolation Forest, and every
scored event lands on a live Angular dashboard over a WebSocket. Everything runs on free
tiers, at $0.

- **Live dashboard:** https://fraudsvc-dashboard.vercel.app
- **Recorded playback, for when the free server is asleep:** https://fraudsvc-dashboard.vercel.app/sample
- **API and its Swagger page:** https://fraudsvc-api.onrender.com/docs

The free API server sleeps after 15 minutes without visitors. The first visit wakes it in
about a minute, and the dashboard says so while it waits.

**Status:** complete (steps 1 to 8). Python 3.13, FastAPI, redis-py, scikit-learn; Angular 22
with server-side rendering.

## How it works

```mermaid
flowchart LR
    G[Generator<br/>300 accounts, seed 44] -->|XADD| R[(Redis Streams<br/>txn.raw)]
    R -->|consumer group| S[Scorer<br/>21 features, 8 rules,<br/>Isolation Forest]
    S -->|XADD| SC[(txn.scored)]
    S -.->|after retries| D[(txn.dead)]
    SC --> API[FastAPI<br/>REST + WebSocket]
    API --> W[Angular SSR dashboard<br/>on Vercel]
```

1. **Generate.** Each account gets a profile (home city, income, habits) and its own random
   stream, so traffic is the same on every run (ADR-002, ADR-009). Fraud is injected as whole
   scenarios: account takeover, card testing, impossible travel, velocity bursts and account
   drain. Each has a legitimate look-alike, such as a real trip abroad or salary day, so the
   detector is tested on what it would confuse. Labels go to a separate truth store that the
   scorer never reads (ADR-012).
2. **Stream.** The producer writes to a Redis stream; the scorer reads it as a consumer group.
   A fenced lease keeps a single scorer, failed events retry and then go to a dead-letter
   stream, and a crash mid-event is recovered without double-counting (ADR-003, ADR-014).
3. **Score.** 21 features from the account's prior state (amount z-score, velocity, distance
   from home, new merchant and more). The same feature code runs in training and in
   production (ADR-007). Eight rules (R001 to R008) and the Isolation Forest are separate
   signals; an event is flagged if either fires, and the dashboard shows which (ADR-005).
4. **Watch.** FastAPI keeps the newest 500 scored events and fans them out over a WebSocket.
   The dashboard is rendered on the server for the first paint, then goes live in the browser
   (ADR-016, ADR-017).

## Results

All data is synthetic. These numbers show the pipeline works end to end, not that it would
catch real fraud (see [A note on the data](#a-note-on-the-data)).

**Offline evaluation** (6,000 accounts, 60 days, seed 42; test days 14 Feb to 5 Mar 2026:
281,325 events, 2,937 fraud; threshold frozen on validation before test was read;
`scripts/run_ablation.py`, [RULES_AND_SCENARIOS](docs/RULES_AND_SCENARIOS.md)):

| Signal | Alerts | Alert rate | Precision | Recall |
|---|---|---|---|---|
| Rules alone (any HIGH hit) | 1,594 | 0.567% | 90.21% | 48.96% |
| Model alone | 3,694 | 1.313% | 65.81% | 82.77% |
| Combined (either) | 3,849 | 1.368% | 63.94% | 83.79% |

Model average precision 0.8278, against 0.0104 for a random scorer.

**The hosted demo against the evaluation** (`python scripts/replay_demo_pass.py`, BUILD_LOG
entries 55 to 58):

| Measure | Value |
|---|---|
| Flag rate over the evaluation's test days | **1.22%** (170 of 13,901), against 1.37% offline, with the same model file and threshold. The demo has 300 accounts (seed 44); the evaluation had 6,000 (seed 42) |
| Flag rate over one whole demo pass | 1.43% (457 of 31,985) |
| Flags in a 500-event window, across the pass | median 5 (1.00%), 95th percentile 19 (3.80%), maximum 26 (5.20%); each spike is one injected burst |
| Replay against the live scorer | The offline replay matched the live scorer's window counts, with the same first and last event, at every reading we took (n = 4). Check one yourself: `python scripts/read_live_stats.py --api-only`, then `python scripts/replay_demo_pass.py --at <last_occurred_at>` |

**Live costs and timing** (Render free instance, 0.15 CPU; ADR-015 Amendment 4, 25 Dec 2026):

| Measure | Value |
|---|---|
| Model step, scorer thread CPU | p50 15.5 to 17.9 ms |
| Model step, wall time | p50 15.9 to 101.0 ms: the thread waits, most likely for CPU throttling |
| Redis operations, watched / at rest | about 31 to 33 a second / about 1.2 |
| Redis memory | 4.21 MB of the free 30 MB |
| Process memory | 225 to 231 MB of 512 MB |

## Run it yourself

Python 3.13 and a local Redis 7:

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.lock && pip install --no-deps -e .
python scripts/train_model.py && python scripts/check_model.py   # about a minute
REDIS_URL=redis://127.0.0.1:6379/0 FRAUDSVC_ALLOWED_ORIGINS=http://localhost:4200 \
  python -m fraudsvc.demo                                        # API, scorer and producer on :8000
```

The dashboard is in `web/`: `npm ci`, then `npm start`, and open http://localhost:4200.

`requirements.lock` holds the runtime packages only (what the hosted demo installs);
`requirements-dev.lock` adds pytest and ruff at the same versions.

## Tests

```bash
pytest -q                                              # 288 passed, 95 skipped without Redis
REDIS_URL=redis://127.0.0.1:6379/0 RUN_SLOW_TESTS=1 pytest -q   # 383 passed
ruff check src tests scripts && ruff format --check src tests scripts
cd web && npx ng test --watch=false                    # 122 passed
cd web && npm run build && node scripts/ssr-smoke.mjs  # 32 server-render checks
```

CI runs all of it on GitHub Actions: on Linux and Windows, against Redis 7 and Redis 8, and
it checks that the separate runs add up to the whole suite.

## Known limits

- **The free tiers set the pace.** Render's instance has 0.15 of a CPU, so the model step
  often waits about 100 ms for its 16 to 18 ms of work. It sleeps after 15 idle minutes and
  takes about a minute to wake. The demo publishes about one event a second, and only while
  someone is watching, with a cap of 5,000 events a day (ADR-015).
- **Cached pages.** Vercel keeps each rendered page for up to 5 minutes (and serves it stale
  while it re-renders), so the counts inside a page can be minutes old. The browser asks the API
  for fresh counts as soon as the page starts, past Angular's own cached copy, so the tiles don't
  show old numbers for long (ADR-017 D26).
- **No TLS to Redis.** The free Redis Cloud plan doesn't offer it. The data is synthetic; a
  real deployment needs TLS (ADR-014).
- **Drain detection is weak:** 52.5% of drain instances caught on test, combined. Normal
  traffic never travels, so the model treats any trip abroad as suspicious: it alerts on 92%
  of legitimate traveller instances. Both are documented, not fixed, because fixing them means
  changing the data or rules after the test split was read (BUILD_LOG entry 16).
- **One scorer.** The fenced lease allows one at a time; sharding is the scale path in
  ADR-003.

## A note on the data

All transactions are synthetic. Fraud is about 1% of transactions but spread over about 28%
of accounts, far more than any real bank sees. That is deliberate: it gives each scenario
around a hundred instances, so per-scenario recall means something (ADR-012).

The `/sample` page plays back 1,000 scored events recorded from the local demo (seed 44, 300
accounts; `scripts/record_sample.py`) in your browser, with no server behind it, and says so
on the page (ADR-017 D14).

## Hosting

The API, scorer and producer run as one free Render web service, described in `render.yaml`.
The build installs `requirements.lock`, trains the model and fails unless its threshold is
the evaluated one; a new `main` commit deploys only after its GitHub checks pass. The
dashboard runs on Vercel, with pages cached for 300 s so visits don't all land on Render. A
weekly GitHub Actions job (`keepalive.yml`) calls `/ready` so the free Redis database isn't
deleted for inactivity; it needs the repository variable `DEMO_URL` set to the Render
service's address.

If the free database is deleted anyway (after 14 days without activity), create a new free
database, put its URL in the Render service's `REDIS_URL`, and redeploy. The demo seeds itself
on start.

## Documentation

- [docs/DECISIONS.md](docs/DECISIONS.md): 17 architecture decision records, with amendments
- [docs/DATA_MODEL.md](docs/DATA_MODEL.md): event contracts and the 21 features
- [docs/RULES_AND_SCENARIOS.md](docs/RULES_AND_SCENARIOS.md): the rules, the scenarios and the full evaluation
- [docs/BUILD_LOG.md](docs/BUILD_LOG.md): how it was built, entry by entry
