# Real-Time Fraud Detection Service

Real-time fraud detection over a Redis Streams event pipeline. Every
transaction is scored by two independent signals, a rule engine and an
Isolation Forest anomaly model, and flagged transactions appear on a
live Angular dashboard over WebSockets.

**Status:** in progress, step 8 of 8 (8a, the API). Built and tested: the event models,
the seeded traffic generator, fraud scenarios with legitimate twins and a
separate truth store, the 21-feature pipeline, the rule engine, the
Isolation Forest and its evaluation, the Redis state store, and the Redis
Streams pipeline (producer, scorer with a fenced lease, dead letters and
recovery). Not built yet: the API, the WebSocket, the Angular dashboard and the deploy.

## Roadmap

| Step | What | Status |
|---|---|---|
| 1 | Event models, FX table | Done |
| 2 | Seeded account population and normal traffic | Done |
| 3 | State store and the 21-feature pipeline | Done |
| 4 | Rule engine R001 to R008 | Done |
| 5 | Fraud scenarios, legitimate twins, truth store | Done |
| 6 | Isolation Forest training, evaluation, ablation | Done |
| 7 | Redis state store, CI, Redis Streams pipeline, crash tests, measurement | Done |
| 8a | FastAPI with Swagger, the `txn.scored` reader, WebSocket fan-out, entry points | Done |
| 8b | Angular SSR dashboard on Vercel (ADR-017) | In review |
| 8c | Hosting and deploy (ADR-015) | Next |
| 8d | README, build log write-up, article | Planned |

## Planned architecture

- **Producer:** seeded synthetic transaction generator (Python)
- **Event backbone:** Redis Streams with a consumer group
- **Scorer:** shared feature code, rule engine and Isolation Forest
- **API:** FastAPI, REST plus WebSocket fan-out
- **Dashboard:** Angular with SSR

## Documentation

- [docs/DECISIONS.md](docs/DECISIONS.md): architecture decision records
- [docs/DATA_MODEL.md](docs/DATA_MODEL.md): event contracts and features
- [docs/BUILD_LOG.md](docs/BUILD_LOG.md): how it is being built

## A note on the data

All transactions are synthetic. Evaluation metrics demonstrate that the
pipeline works end to end, not that the model would catch real-world
fraud. Fraud is about 1 percent of transactions, but it is spread over
about 28 percent of accounts, far more than any real bank sees. That is
deliberate: it gives each fraud scenario around a hundred instances, so
per-scenario recall means something (ADR-012).

**The sample-data page (`/sample`) is not live.** It plays back 1,000 scored
events recorded from the local demo (seed 44, 300 accounts, 1.5 events a
second, from the demo's 08:00 start; `scripts/record_sample.py`) in your browser, with no server behind it, and says so on the page.
It is there for when the free demo server is asleep. The live dashboard is
always at `/` (ADR-017 D14).

## Not in v1

Step 6 found two weaknesses that v1 documents rather than fixes, because
fixing them means changing the data or the rules after the test split
was read (BUILD_LOG Entry 16):

- **Drain detection:** the model alone catches 38 of 143 validation
  drain events. v2 investigates the generator's drain amounts and the
  R005 rule's line.
- **Travel:** normal traffic never leaves the home city, so the model
  treats being abroad as suspicious. v2 adds ordinary trips to normal
  traffic.
- **rules-v2:** evaluated on a fresh seed-43 population, never the spent
  step 6 test split.
- **Sharded scorers:** the scale path in ADR-003.

## Demo database

The demo database will run on a free tier without TLS. The data is
synthetic. A real deployment needs TLS (a paid tier or self-hosted
Redis). See ADR-014.

## Run it yourself

Python 3.13 and a local Redis 7:

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.lock && pip install --no-deps -e .
python scripts/train_model.py && python scripts/check_model.py   # about a minute
pytest -q                                                        # add REDIS_URL for the Redis tests
REDIS_URL=redis://127.0.0.1:6379/0 FRAUDSVC_ALLOWED_ORIGINS=http://localhost:4200 \
  python -m fraudsvc.demo                                        # API, scorer and producer on :8000
```

`requirements.lock` holds the runtime packages only (what the hosted demo installs);
`requirements-dev.lock` adds pytest and ruff at the same versions. The dashboard is in `web/`
(`npm ci`, then `npm start`).

## Hosting

The API, scorer and producer run as one free Render web service, described in `render.yaml`:
the build installs `requirements.lock`, trains the model and fails unless its threshold is the
evaluated one; a new `main` commit deploys only after its GitHub checks pass. The dashboard runs
on Vercel. A weekly GitHub Actions job (`keepalive.yml`) calls `/ready` so the free Redis
database isn't deleted for inactivity; it needs the repository variable `DEMO_URL` set to the
Render service's address.

**If the free database is deleted anyway** (Redis deletes it after 14 days without activity):
create a new free database, put its URL in the Render service's `REDIS_URL`, and redeploy. The
demo seeds itself on start.
