# Data Model and Event Contracts (v1)

Schema first, endpoints later. Everything here is the contract that the
producer, scorer and API share. Money is always integer minor units
(kobo for NGN). Timestamps are UTC ISO 8601 with a trailing Z.

## 1. Redis streams

| Stream | Written by | Read by | Notes |
|---|---|---|---|
| txn.raw | producer | scorer (consumer group `scorers`) | trimmed with MAXLEN |
| txn.scored | scorer | api (plain XREAD, every instance) | trimmed with MAXLEN |
| txn.dead | scorer | operators | invalid or repeatedly failing messages, with reason |

Each stream entry has two fields: `v` (schema version, integer) and
`payload` (one JSON document). Entries the hosted demo publishes carry a
third, optional field, `pass` (an integer as text): which pass through the
demo's timeline the event belongs to. The scorer copies it from a txn.raw
entry onto the txn.scored entry it writes, and the API clears its windows
when it changes (step 8a commit 4b, ADR-016 D11). It is outside the payload,
so neither `TransactionEvent` nor `ScoredEvent` changes and `v` stays 1.
**An entry without `pass` counts as pass 1**: the plain `fraudsvc.producer`
path and any entry written before the field existed have none. The scorer
then writes none on the txn.scored entry, and the reader reads that as 1.

## 2. TransactionEvent (txn.raw, v=1)

| Field | Type | Notes |
|---|---|---|
| txn_id | string (UUID) | idempotency key, derived from the seeded RNG |
| occurred_at | datetime UTC | event time; all windows use this |
| account_id | string | pattern acc_ followed by 6 digits |
| amount_minor | integer | greater than 0, hard upper bound enforced |
| currency | enum | NGN, USD, GBP, EUR |
| merchant_id | string | bounded length |
| merchant_category | string | 4-digit MCC |
| channel | enum | card_present, card_online, transfer, ussd |
| ip | string or null | null for card_present and ussd |
| geo | object | country (ISO 3166 alpha-2), city, lat, lon |
| device_id | string or null | null for card_present and ussd |

Deliberately NOT on the event: account age, home location, any label.

## 3. Account profile (bank-visible fields only)

Stored as a hash at `acct:{id}:profile`: created_at, home_country,
home_city, home_lat, home_lon, home_tz. This is what a bank's CRM or KYC
record would hold. Generator internals (amount distribution, usual
devices, transaction rate) never reach the scorer.

## 4. Redis key layout for feature state

| Key | Type | Content |
|---|---|---|
| acct:{id}:profile | HASH | fields from section 3 |
| acct:{id}:txns | ZSET | score = occurred_at ms, member = txn_id:amount_minor, trimmed to 24h |
| acct:{id}:stats | HASH | n, mean, m2 of ln(amount_minor), Welford running update |
| acct:{id}:devices | ZSET | device_id with last-seen ms, size-capped |
| acct:{id}:merchants | ZSET | merchant_id with last-seen ms, size-capped |
| acct:{id}:countries | ZSET | country with last-seen ms, size-capped |
| acct:{id}:last | HASH | ts, lat, lon of the previous transaction |
| dedupe:{txn_id} | STRING | SET NX with 24h expiry; scorer idempotency |
| truth:{txn_id} | STRING | scenario label, 24h expiry; evaluation only |

## 5. Feature vector v1 (21 columns, fixed order)

| Feature | Definition |
|---|---|
| log_amount | ln(amount_minor) |
| amount_zscore | z-score of log_amount against the account's own history; 0 if history is under 5 |
| history_n | prior transaction count, capped at 50 |
| count_1h, count_24h | prior transactions in the window |
| log_sum_1h | log1p of the summed prior amounts in the last hour |
| log_secs_since_last | log1p of seconds since the previous transaction, capped at 30 days |
| distinct_devices_24h | distinct devices seen in the last 24h, prior state |
| distinct_countries_24h | same, for countries |
| is_new_device, is_new_merchant | 1 if never seen on this account |
| log_geo_velocity_kmh | log1p of implied speed from the previous location; time delta floored at 60s, speed capped at 5000 km/h; 0 with no prior location |
| log_home_distance_km | log1p of distance from home |
| is_foreign_country | 1 if country differs from home_country |
| hour_sin, hour_cos | cyclical hour of day in the account's home timezone |
| log_account_age_days | log1p of account age at occurred_at |
| ch_card_present, ch_card_online, ch_transfer, ch_ussd | one-hot channel |

Cold-start rules are written above (zscore, geo velocity, secs since
last) so the training and live paths agree exactly.

## 6. ScoredEvent (txn.scored, v=1)

txn_id, occurred_at, scored_at, account_id, amount_minor, currency,
merchant_id, merchant_category, channel, geo, features (the vector, for
debugging and the dashboard), rule_hits (list of code, severity,
detail), anomaly_score (float, higher is more anomalous, defined as the
negated sklearn score_samples), flagged (bool), flag_reasons (RULE
and/or MODEL), model_version, feature_schema_hash, rules_version,
score_latency_ms. No label, ever.

## 7. Ground truth

Scenario labels live only under `truth:{txn_id}` and in the evaluation
output. The scorer and the API never read them.

## Amendment 1: amount normalization (ADR-008)

In section 5, every amount-based feature (log_amount, amount_zscore,
log_sum_1h) is computed from amount_ngn_minor, not amount_minor. The
account stats hash (section 4) accumulates ln(amount_ngn_minor). The
ZSET members in acct:{id}:txns store amount_ngn_minor. ScoredEvent gains
fx_version and amount_ngn_minor. The FX table is a versioned constant
in core, for example NGN 1, USD 1500, GBP 1900, EUR 1650 (illustrative).

## Amendment 2: feature definitions made precise (ADR-010)

- Windows are strict: a prior event is inside a window when its time is
  greater than (current time minus the window). Exactly one hour old is
  outside the one-hour window.
- amount_zscore uses the sample standard deviation of ln(amount_ngn_minor),
  floored at 0.25, and is 0 with fewer than 5 prior observations.
- log_secs_since_last uses the 30-day cap when there is no previous event.
- log_geo_velocity_kmh treats any location change under 50 km as zero
  movement (geo-IP and GPS noise), then applies the 60 second floor and
  the 5000 km/h cap as before.
- hour_sin and hour_cos use the fractional hour (hour + minute/60 +
  second/3600) in the account's home timezone.
- is_new_device is 0 when the event carries no device id.
- Per account, events must arrive in event-time order; the store rejects
  an event older than the last one recorded.

## Amendment 3: ground truth store (ADR-012)

This replaces the `truth:{txn_id}` row in section 4. A 24 hour expiry
would delete labels long before a 60-day evaluation finishes, and ADR-002
already calls the store a hash.

| Key | Type | Content |
|---|---|---|
| truth:{txn_id} | HASH | is_fraud, scenario, is_twin, group_id; no expiry for evaluation runs, 24h expiry for the live demo only |

- Only injected events (fraud and legitimate twins) have an entry. A
  txn_id with no entry is ordinary normal traffic.
- group_id is `{scenario}:{account_id}`; each account carries at most one
  scenario instance.
- Echo effects (an owner's genuine event flagged because of earlier
  fraud) are computed in evaluation from the truth store plus timestamps.
  They are never stored as labels.
- The producer is the only writer. core/, scorer/ and api/ never import
  producer.truth, and a test enforces it.

## Amendment 4: the Redis state store (ADR-014)

`RedisStateStore` (`src/fraudsvc/core/redis_state.py`) implements the
section 4 layout behind the same StateStore Protocol as the in-memory
store, and must give identical feature vectors (ADR-007).

- Every key carries a prefix (`{prefix}acct:{id}:...`), so tests and the
  demo can share a server; tests delete only their own prefix.
- `acct:{id}:profile` is a HASH of the AccountProfile fields, validated
  through the pydantic model on every read.
- `acct:{id}:stats` holds n, mean and m2 written with `repr()`, which
  round-trips a float exactly. Welford's update runs in Python, not Lua,
  so the arithmetic is the same code as the in-memory store's.
- The 24-hour list drops entries with ts <= newest - 24h, as the
  in-memory deque does. Events in the same millisecond come back ordered
  by txn_id rather than arrival; every feature over the list is a count
  or an integer sum, so the order changes nothing.
- Recency sets (devices 50, merchants 200, countries 20) evict the
  lowest (last seen, key). A Redis sorted set orders equal scores by
  member bytes, so the in-memory store now breaks ties on the smaller key
  too. On the full step 6 population (845,182 events) no set ever
  reached its cap, so this changed no feature, and `FEATURE_VERSION`
  stays `features-v1`.
- record() WATCHes the account's stats and last keys, reads them,
  rejects an out-of-order event before writing anything, then writes in
  one MULTI/EXEC transaction. If another writer touched either key in
  between, EXEC aborts and record() raises ConcurrentUpdateError without
  retrying. One writer per account is a deployment rule: one scorer
  consumer in v1, sharding by account later (ADR-014 Amendment 1).
