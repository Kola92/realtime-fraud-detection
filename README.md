# Real-Time Fraud Detection Service

Real-time fraud detection over a Redis Streams event pipeline. Every
transaction is scored by two independent signals, a rule engine and an
Isolation Forest anomaly model, and flagged transactions appear on a
live Angular dashboard over WebSockets.

**Status:** in progress. Built and tested offline: core event models,
the seeded normal-traffic generator, fraud scenarios with legitimate
twins and a separate truth store, the 21-feature pipeline, the rule
engine, the Isolation Forest and the rules-against-model evaluation.
Not built yet: Redis Streams and the Redis state store (step 7), the
scorer service, the API and the dashboard.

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
