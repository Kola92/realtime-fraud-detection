# Real-Time Fraud Detection Service

Real-time fraud detection over a Redis Streams event pipeline. Every
transaction is scored by two independent signals, a rule engine and an
Isolation Forest anomaly model, and flagged transactions appear on a
live Angular dashboard over WebSockets.

**Status:** in progress. Built and tested offline: core event models,
the seeded normal-traffic generator, fraud scenarios with legitimate
twins and a separate truth store, the 21-feature pipeline and the rule
engine. Not built yet: Redis Streams, the scorer service, the Isolation
Forest, the API and the dashboard.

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
