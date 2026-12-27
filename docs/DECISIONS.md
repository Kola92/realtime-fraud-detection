# Architecture Decision Records

Every ADR answers three questions: what problem it solves, what was
traded away, and what breaks if it changes.

---

## ADR-001: Backend is full Python/FastAPI, no Node + ML sidecar

**Status:** Accepted

**Problem solved:** The Isolation Forest model must sit in the scoring
hot path. scikit-learn is Python-only in practice. One language means
one shared `core` package for feature definitions, used identically by
training and live scoring, which prevents train/serve skew.

**Traded away:** Speed of development in my strongest language (JS).
Also forgoes a polyglot microservice story, which would add a network
hop per score, a second runtime and a second deploy unit on a $0 budget
for no functional gain.

**What breaks if changed:** A Node API plus Python scorer needs an RPC
call per transaction and two copies of the feature logic. Drift between
the copies silently degrades model quality.

**Shape:** One repo, three entrypoints sharing `core/`: producer
(synthetic generator, XADD to txn.raw), scorer (consumer-group worker,
features + rules + model, writes txn.scored), api (FastAPI REST,
Swagger, WebSocket fan-out).

**Flags:** Pin the scikit-learn version (joblib artifacts break across
versions). Only load self-trained model artifacts (pickle executes
code). Check Redis host command limits and free-tier sleep behaviour
before choosing hosting; the generator needs a rate-controlled demo
mode.

---

## ADR-002: Synthetic data from a seeded, profile-based generator

**Status:** Accepted

**Problem solved:** Realistic, reproducible transaction data for
training, evaluation and a replayable live demo, with no dependency on
any other project.

**Design:** A population of synthetic accounts, each with a profile
(home city, lognormal amount distribution, active hours, usual devices
and merchants, transaction rate). Normal traffic samples from the
profile. Fraud scenarios injected at roughly 1 percent: account
takeover, card testing, impossible travel, velocity burst, account
drain. Hard negatives included (legitimate travel, salary-day
transfers, new-device upgrades). Money stored as integer minor units.
Account profile data lives in a profile store, not on the event.
Derived features (velocity, z-score, geo velocity, new-device flags,
cyclical hour encoding) are computed at score time from Redis state.

**Ground truth:** Scenario labels are stored in a separate hash keyed by
txn_id, never in the event payload. Used only for evaluation.

**Traded away:** Realism. Metrics on synthetic data prove the pipeline
works, not real-world fraud efficacy. This is stated plainly in the
README and the article.

**What breaks if changed:** Labels in the payload allow leakage. No hard
negatives makes metrics meaningless. An unseeded generator makes bugs
and demos unreproducible.

---

## ADR-003: Redis Streams as the event backbone

**Status:** Accepted

**Problem solved:** A durable, replayable, consumer-group event log
between the generator, the scorer and the API, with no extra
infrastructure. Pub/Sub would drop messages whenever a consumer is down.

**Topology:** producer XADDs to `txn.raw`. A consumer group `scorers`
reads it (XREADGROUP), scores, writes `txn.scored` and XACKs. Each API
instance reads `txn.scored` with plain XREAD (no group) so every
instance sees every event and can broadcast to its own WebSocket
clients. After N failed deliveries a message moves to `txn.dead`.
Crashed consumers are recovered with XAUTOCLAIM.

**Traded away:** Kafka-class partitioning and retention. Streams are
memory-bound, so both streams are trimmed with MAXLEN. Delivery is
at-least-once, so the scorer must be idempotent (dedupe on txn_id).

**Ordering:** A group gives no ordering across consumers, and velocity
features depend on per-account order. v1 runs a single scorer consumer.
The scale path is sharding streams by hash(account_id) modulo N.

**What breaks if changed:** Pub/Sub loses events when a consumer is
down. Kafka is too heavy and not $0. Multiple unsharded consumers
corrupt velocity features silently.

---

## ADR-004: Angular with SSR (@angular/ssr) for the dashboard

**Status:** Accepted

**Problem solved:** Demonstrates Angular, my deepest production skill,
which Projects 1 to 3 did not show. RxJS fits a continuous stream: a
WebSocket Observable with retry and backoff, combineLatest to merge the
alert stream with aggregate stats, async pipe and OnPush change
detection to keep rendering cheap.

**Traded away:** SSR adds a Node server to deploy and gives little for
the live dashboard itself, since the WebSocket only exists in the
browser. Its real value is the app shell, a public landing or summary
view, and first paint. The article must say this honestly.

**What breaks if changed:** Browser-only APIs (WebSocket, window) must
be guarded with platform checks, otherwise the server render tries to
open a socket and fails. Hosting for an SSR Angular app on a free tier
is an open question, decided later in its own ADR.

**Flag:** Confirm the current Angular version and the @angular/ssr
setup at scaffold time.

---

## ADR-005: Rules and Isolation Forest as two separate signals

**Status:** Accepted

**Problem solved:** Rules catch known patterns and give reason codes,
which fraud and compliance teams require. Isolation Forest catches
unusual behaviour no rule anticipated.

**Design:** Every scored event carries both `rule_hits` (with severity)
and `anomaly_score`. An event is flagged if any rule of sufficient
severity fires OR the anomaly score passes a threshold. The threshold is
chosen from validation data (target alert rate and precision/recall on
the held-out labeled set), not guessed. The model sees the derived
features, never the rule outputs, to avoid redundancy and leakage. The
model trains unsupervised on mostly normal traffic, and we use the raw
score with our own threshold, not predict().

**Traded away:** Isolation Forest returns a score, not reasons. The
dashboard shows rule reason codes for rule hits and the anomaly score
for model hits. Surfacing top deviating features is a possible later
improvement.

**What breaks if changed:** A single blended score hides which signal
fired and kills explainability. Rules only misses novel fraud. Model
only is unexplainable. Evaluate each signal alone and combined
(ablation), which is also good article material.

---

## ADR-006: Event contract and time semantics

**Status:** Accepted

**Problem solved:** A versioned, validated contract between producer,
scorer and API, and windows that behave identically in live, replay and
training runs.

**Decision:** Each stream entry carries `v` and one JSON `payload`.
Pydantic validates strictly at the consumer: enums, bounded string
lengths, lat/lon ranges, amount bounds. Invalid events go to `txn.dead`
with a reason and never crash the scorer. All windows are computed from
`occurred_at` (event time), never the wall clock. Money is integer
minor units.

**Traded away:** Redis cannot filter inside a JSON payload. Out-of-order
events are not handled in v1: the producer emits in order per account,
and this is a documented limitation.

**What breaks if changed:** Wall-clock windows make replays and training
disagree with live scoring. Float money introduces rounding drift.
Skipping validation lets one malformed message poison the consumer
group.

---

## ADR-007: Features from prior state, with train/serve parity

**Status:** Accepted

**Problem solved:** Train/serve skew and within-event leakage.

**Decision:** Features are computed from state strictly before the
current event, and state is updated only after scoring. A single
`compute_features` function runs against a `StateStore` interface with
two implementations: in-memory (batch training and evaluation) and
Redis (live). A parity test feeds the same event sequence through both
and asserts identical vectors. The feature schema hash is stored in the
model artifact, and the scorer refuses to load a model whose hash does
not match. The scorer sees only bank-visible profile fields and learns
per-account baselines online.

**Traded away:** An abstraction layer and a second state implementation
to maintain. Slightly slower than hand-tuned Redis code.

**What breaks if changed:** Two separate feature implementations drift
silently. Counting the current event in its own window leaks signal.
Giving the scorer generator internals makes every metric meaningless.

---

## ADR-008: Normalize amounts to NGN with a static, versioned FX table

**Status:** Accepted

**Problem solved:** amount_minor in different currencies is not
comparable (USD 100 is 10,000 cents, NGN 100 is 10,000 kobo). Features
built on raw amount_minor mix currency noise into amount signals and
corrupt per-account z-scores.

**Decision:** The event keeps the original amount_minor and currency.
The scorer derives amount_ngn_minor = amount_minor * rate, where rate
comes from a static table with a version string (fx_version). All amount
features and amount-based rules use amount_ngn_minor. The fx_version is
recorded in the model artifact and in every ScoredEvent.

**Traded away:** Real exchange-rate movement. Rates are illustrative
constants, fixed so that training, replay and live scoring agree
exactly and no external service is needed.

**What breaks if changed:** Live FX rates make replays and training
non-reproducible and add a failure dependency to the scoring path.
Using raw amount_minor reintroduces the currency-mixing bug.

---

## ADR-009: One independent random stream per account

**Status:** Accepted

**Problem solved:** Reproducible data that stays stable as the project
grows. Account i is generated from its own SeedSequence child, derived
from (seed, i) only, and split again into a profile stream and a traffic
stream.

**Decision:** Adding or removing accounts never changes any other
account's data, and changing traffic logic never changes who the
accounts are. Merchants are chosen with Zipf weights so each account has
a few favourites. IP addresses come from the RFC 5737 documentation
ranges so no real address appears anywhere.

**Traded away:** Accounts are statistically independent, so there are no
cross-account effects such as shared fraud-ring devices or shared IPs.
Acceptable for v1, noted as a limitation.

**What breaks if changed:** One shared RNG drawn sequentially makes every
account depend on all earlier ones, so a regression test or a demo
replay silently changes when the population size changes.

---

## ADR-010: StateStore snapshot interface and precise feature definitions

**Status:** Accepted

**Problem solved:** One feature function must give identical vectors in
batch training and in live scoring (ADR-007), and must never see the
event it is scoring.

**Decision:** A StateStore Protocol with four methods: put_profile,
get_profile, load, record. load returns an immutable AccountState
snapshot, compute_features is a pure function of (event, profile,
snapshot), and record is called only after scoring. In Redis this maps
to one pipelined read and one pipelined write per event, which keeps the
command budget small. Per-account memory is bounded (devices 50,
merchants 200, countries 20, least recently seen evicted first).
Out-of-order events for an account are rejected, not silently absorbed,
which makes the ADR-006 limitation explicit. Precise definitions are in
DATA_MODEL Amendment 2.

**Traded away:** An abstraction layer and snapshot copies on every load.
Known limitation: flagged events still feed the account baseline, so a
fraud burst widens what counts as normal for the next transaction.
Whether to exclude flagged events from the baseline is decided after the
evaluation numbers exist.

**What breaks if changed:** Reading state piecemeal during scoring
invites races and leakage in the Redis store. Recording before computing
makes every event count itself. Letting an out-of-order event through
corrupts windows without any error.

---

## ADR-011: Rule engine as pure functions, all rules always evaluated

**Status:** Accepted

**Problem solved:** Rules must be unit-testable one by one, identical
offline (evaluation) and online (scorer), and explainable per
transaction. The dashboard has to show why something was flagged.

**Decision:** Each rule is a pure function of (event, profile, feature
mapping) returning a RuleHit or None. evaluate_rules runs every rule in
code order and returns a RuleVerdict with all hits and the
rules_version. Only HIGH hits flag an event. Distance and speed limits
are compared in log1p space against precomputed constants, because the
feature vector stores log1p values and a round trip through expm1 can
flip a decision exactly on a limit. R003 compares the NGN-normalised
amount (ADR-008). R008 uses the account's home-time hour, 01:00
inclusive to 05:00 exclusive, which resolves the catalog's "between 01
and 05".

**Traded away:** Speed. Evaluating all eight rules on every event costs
a few extra comparisons, and rules do not get first-match-wins
shortcuts. Also, thresholds are hard-coded constants in v1, not
configuration; changing one means a new rules_version.

**What breaks if changed:** Short-circuiting on the first hit hides the
other reasons from reviewers and corrupts the rules-versus-model
ablation. Comparing in linear space reintroduces boundary flips. Rules
that read state directly, instead of the feature vector, would break the
train/serve parity guarantee of ADR-007.

---

## ADR-012: Fraud injection, legitimate twins and a separate truth store

**Status:** Accepted

**Problem solved:** Fraud scenarios and their legitimate twins
(RULES_AND_SCENARIOS section 2) must be added to normal traffic at about
1 percent, without breaking per-account determinism (ADR-009), without
leaking labels to the scorer (ADR-002), and without the generator itself
creating false positives. Writing the spec out against real numbers
exposed two problems. The longest distance between any two of our
Nigerian cities is Lagos to Kano, 835 km, so "impossible travel, cities
more than 1,000 km apart" cannot happen inside Nigeria. And a flat
"6 hours or more" for long-haul travel makes legitimate trips look
impossible: Lagos to New York in 6 hours is 1,412 km/h and Lagos to Dubai
is 980 km/h, both above R002's 900 km/h. The six decisions below settle
scheduling, the truth store, where field values come from, geography,
what gets measured, and the Welford baseline. Code lives in
producer/truth.py, producer/scenarios.py (one pure builder per scenario),
producer/injection.py and scripts/describe_scenarios.py. All scenario
constants are versioned together as `scenarios-v1` (`scenarios-v2` after
the D4 correction below).

### D1. Scheduling and rate control

- Each account gets at most one scenario instance. Which one comes from a
  categorical draw on the account's own injection stream, built as
  `SeedSequence([seed, INJECTION_TAG]).spawn(n_accounts)`.
- Each of the 5 fraud scenarios has probability 0.056. Each matching twin
  also has 0.056; takeover's two twins (legitimate traveler, new-device
  upgrade) split theirs 50/50. About 44 percent of accounts stay clean.
- Instances average about 25 fraud events summed across the 5 scenarios,
  so 2,000 x 0.056 x 25 is about 2,800 fraud events, about 1 percent of
  traffic. The real rate is measured, not assumed.
- Warm-up: an instance starts no earlier than
  `max(start + 7 days, the account's 10th normal event + 1 minute)` and
  must finish before the period ends. Start times are drawn uniformly over
  that window, so the train, validation and test splits each get their
  share. An account whose window is empty is demoted to clean and counted.
- Twins that copy the owner's own behaviour (new-device upgrade, shopping
  burst, salary day, rent) keep the drawn day but take their clock time
  from the owner's hour weights, so a twin is not odd just for its hour.
  Fraud keeps the uniform time.

### D2. Truth store shape and transport

- producer/truth.py defines a frozen
  `TruthRecord(is_fraud, scenario, is_twin, group_id)` and a `TruthStore`
  mapping txn_id to TruthRecord. Only injected events are stored. An event
  with no entry is ordinary normal traffic.
- `inject()` returns `InjectedTraffic(events, truth, ...)`. The scorer
  path only ever receives `events`.
- `group_id` is `"{scenario}:{account_id}"`, readable and unique because
  each account has at most one instance.
- In Redis (step 7) records go to `truth:{txn_id}` as a HASH with no
  expiry for evaluation runs and a 24 hour expiry for the live demo only
  (DATA_MODEL Amendment 3).
- An import-boundary test fails if anything under core/, scorer/ or api/
  imports producer.truth, directly or transitively. api/ is included
  because DATA_MODEL section 7 already says the API never reads labels.

### D3. Where scenario field values come from

Every field comes from one of two places, set per scenario.

- **Owner context**, from HiddenProfile: known devices, known payees and
  merchants, ip_pool, home city with the same jitter as normal traffic.
- **Attacker context**, from the injection stream: a new device id in the
  same `dev_%08x` format, an IP from DOC_IPS outside the owner's pool,
  card merchants outside the owner's 12, and payees outside the owner's 8
  (these play the mule accounts).
- No format leakage: attacker values come from the same pools and formats
  as normal traffic. No `dev_fraud_*` ids, no special IP range.
- "Typical" amount means the owner's
  `median_amount_ngn x CHANNEL_AMOUNT_MULTIPLIER[channel]`.
- Abroad: card_present carries no device or IP (the validator enforces
  this). Card payments abroad are in GBP in London and USD everywhere
  else, because GHS, AED and ZAR are not in the enum. Transfers stay in
  NGN, the account's own currency, wherever they are sent from.
- Attacker activity with no travel element (card testing, velocity burst,
  drain) geolocates to the owner's home city.
- Subtlety comes from parameter ranges whose low end sits below a rule
  threshold, not from a "subtle" flag. Takeover runs from 2.5 to 8 times
  typical, so at the low end the z-score is around 1.3 and R004 misses it.
  20 percent of takeovers come from a Nigerian city more than 300 km from
  home, to exercise R004's distance branch. 50 percent of drains use the
  owner's known device (authorised push payment fraud), so R004 and R006
  cannot catch them for free.

### D4. Keeping geography consistent

- Fraud is added on top of normal traffic. The real owner keeps
  transacting at home, which is exactly the conflict impossible travel
  detects.
- Legitimate travel replaces normal traffic. While a traveler or long-haul
  twin is away, their normal events are suppressed for the trip plus the
  flight time on each side, because a person who is abroad does not also
  shop at home.
- Impossible travel uses city pairs that really are more than 1,000 km
  apart, so a foreign city is always involved (Accra is 407 km from Lagos
  and only qualifies from Kano). The fraud event is placed 20 to 90 minutes
  after one of the owner's real normal events.
- The long-haul twin gap is `max(6 h, distance / 700 km/h + 2 h)`. Every
  flight leg of every trip uses at least `distance / 700 km/h + 2 h`.
- About 25 percent of travelers visit two countries, so R007 and R008
  get a measurable false-positive rate.
- Regression tests: with injection off, traffic is byte-identical to the
  normal generator; with it on, the surviving normal events are an exact,
  byte-identical, ordered subset of the original. The suppressed count is
  reported.

### D4 correction (step 5 review): a connecting airport on two-country trips

D4 said a quarter of travelers visit two countries so that R007 and R008
get a measurable false-positive rate. That held for R008 and failed for
R007. R007 needs 3 or more countries inside 24 hours, every country gets
at least 2 days, and no fraud scenario touches 3 countries, so in
scenarios-v1 R007 fired on nothing, fraud or legitimate.

The fix stays inside D4. A two-country trip now flies out through a
connecting airport in a third foreign country and makes one in-person
purchase there, at a shop the owner has never used, in that country's
card currency. The connection is the foreign city, other than the two
destinations, that makes the shortest route from home to the first
destination. Accra is a short hop from Nigeria, so a trip that includes
it visits Accra second. Every leg, the connection included, still takes
at least `distance / 700 km/h + 2 h`, and the purchase comes 15 to 90
minutes after the earliest arrival that rule allows. One-country trips
are unchanged, byte for byte.
The constants are now `scenarios-v2`.

**Problem it solves:** R007's false-positive rate on legitimate travel
can now be measured. Home, the connection and the first destination
can fall inside 24 hours, so R007 fires on some connecting trips and on
nothing else. R002 stays silent on all travel.

**Traded away:** Only 25 percent of about 40 travelers connect, so the
default run measures R007 on about a dozen trips, and its rate is a
rough estimate. With five foreign cities the shortest connection is
usually Accra, and a trip whose destinations include Accra connects
through a city a real traveler might not pick (Lagos to London through
Dubai, for example). The rules only see countries and speeds, and the
speed rule holds on every leg, so the oddity does not change a rule's
result.

**What breaks if changed:** Dropping the connection puts R007 back to
firing on nothing, so its false-positive rate is unmeasurable again. A
connection gap shorter than the flight-time rule makes R002 fire on a
legitimate traveler, which would be the generator's fault, not the
rule's. Letting a trip connect to Accra makes a 400 km flight go through
another country, which nobody does.

### D5. What scripts/describe_scenarios.py measures

Per scenario: instances and events; rule recall per event and per
instance (an instance is caught if any of its events is flagged); twin
false-positive rate per event and per instance; echo false positives,
counted separately (non-fraud events flagged on an account within 24
hours after that account's fraud group ends, computed from the truth
store and timestamps, never stored as labels); and the organic
false-positive rate on accounts never touched. Card testing cannot reach
100 percent per-event recall, because R003 needs 4 prior transactions in
the hour, so per-instance recall is the business metric.

### D6. Flagged and fraud events in the Welford baseline

No change in step 5. Flagged and fraud events keep feeding the account
baseline (ADR-010). Step 6 measures how much fraud contaminates the
z-score before anything is changed.

**Traded away:** Per-scenario counts vary binomially (about 112 plus or
minus 10 instances) instead of being exact. About 28 percent of accounts
carry fraud, far more than in reality; that buys enough instances for
per-scenario recall to mean something, and the README says so. Treating
a missing truth entry as normal means a dropped label fails silently,
which the truth-count invariant tests cover. With injection on, the
normal-event count drops by the suppressed travel events. More
parameters to track, all in one versioned constants block.

**What breaks if changed:** A global shuffle ties fraud assignment to
n_accounts and breaks ADR-009. Several instances per account mix echo
effects between scenarios. Dropping the warm-up means R005 (history of
10) and the z-score cannot fire, so recall falls to zero for the wrong
reason. Labels on the event leak into features, and a 24 hour truth expiry
during evaluation wipes the labels. A recognisable attacker device or IP
format gives perfect, meaningless recall. The spec's flat 6 hour long-haul
gap makes R002 fire on legitimate New York and Dubai trips, so the twin
false-positive rate would be the generator's fault. Not suppressing
traffic during travel has travelers shopping in Lagos and London in the
same hour. Reporting only per-event recall understates burst detection,
and lumping echo hits in with twin false positives blames R002 for a cost
the fraud itself caused.

---

## ADR-013: Isolation Forest training, time split and ablation

**Status:** Accepted

**Problem solved:** Step 6 trains the Isolation Forest of ADR-005 and
measures it against the rules, alone and combined. The evaluation plan
(RULES_AND_SCENARIOS section 3) left open how PR-AUC applies to a rule
engine with no score, what "combined" means, where the time split falls,
how many accounts give per-scenario recall that means something, how the
model is fitted and frozen, and whether fraud in the Welford baseline
(ADR-012 D6) needs fixing first. The six decisions below settle these.
The 6,000-account figures come from a sandbox prototype that was not
committed; it fitted the model only to measure memory, time and the
threshold, and computed no precision, recall or PR-AUC.

### Before the decisions: the D6 baseline measurement (ADR-012 D6)

Question: fraud events fold into each account's Welford mean and
variance of ln(amount). How much does that distort the amount z-score?

Method: no change to the repo. A scratch script ran the 2,000-account
stream three times with the same rules:

- **A, as built:** every event updates the baseline.
- **B, oracle:** fraud events never touch the baseline. This uses truth
  labels, so it isn't deployable; it is the upper bound.
- **C, deployable:** events the rules flag HIGH never touch the
  baseline.

| Scenario | A per-event / per-instance | B | C |
|---|---|---|---|
| account_drain | 7.4% / 13.2% (median z 3.0) | 11.4% / 14.0% (z 3.3) | 11.4% / 14.0% (z 3.1) |
| account_takeover | 27.5% / 53.3% | 28.4% / 53.3% | 28.4% / 53.3% |
| card_testing | 51.1% / 100% | same | same |
| impossible_travel | 100% / 100% | same | same |
| velocity_burst | 50.7% / 100% | same | same |

Legitimate events (normal plus twin) flagged HIGH:

| Group | Events | A | B | C |
|---|---|---|---|---|
| Accounts never defrauded | 200,602 | 44 | 44 | 46 |
| Before the account's first fraud event | 44,918 | 6 | 6 | 6 |
| Post-first-fraud 24 h | 1,380 | 111 | 111 | 111 |
| More than 24 h after the first fraud event | 34,887 | 2 | 2 | 2 |

"Post-first-fraud 24 h" starts at the account's first fraud event. It is
not step 5's echo window, which starts when the fraud instance ends and
holds 1,394 events. Both are correct; they measure different windows.

- On the 36,267 legitimate events after fraud, z moves by a median of
  -0.01. The 10th and 90th percentiles are -0.12 and +0.12.
- At the end of the period, the baseline mean on fraud accounts shifts
  by a median of +0.02 ln units (max +0.43). Card testing pulls it down
  by 0.13, because its probes are tiny amounts.
- **Conclusion:** contamination does not change a single false positive
  on legitimate traffic. Its only real cost is inside drain itself:
  earlier drain transfers raise the baseline for the later ones.
  Removing fraud from the baseline lifts drain per-event recall by 4
  points, but per-instance recall by only one instance (18 to 19 of
  136). Total flagged events: A 1,442, B 1,455, C 1,457.

---

### D1. PR-AUC applies to the model only

**Decision:** the ablation table reports precision and recall for all
three rows (rules alone, model alone, combined), and PR-AUC for the
model alone. Recall is reported per scenario, per event and per
instance, as in step 5.

Wherever PR-AUC is reported, the test split's fraud prevalence sits next
to it, because a random scorer's PR-AUC equals the prevalence. At 6,000
accounts the test split holds 2,937 fraud events out of 281,325, a
prevalence of 0.0104.

- **Problem solved:** the rule engine outputs flagged or not flagged,
  with no score. It gives one precision and recall point, not a curve,
  so a PR-AUC for rules would be invented. Next to the prevalence, a
  model PR-AUC shows how far it is above chance.
- **Traded away:** the three rows can't be compared on a single summary
  number. The comparison happens at the operating point.
- **What breaks if changed:** a PR-AUC for rules or for combined would
  need a made-up score, such as a count of rule hits, which ADR-005
  rejects. A PR-AUC printed without the prevalence can't be judged.

Precision ceiling: the model's precision on test can't exceed test
prevalence divided by its test alert rate. At exactly 1.5% that is
0.0104 / 0.015, about 70%. The write-up states the ceiling computed from
the measured test alert rate.

### D2. Combined means flagged if either signal flags

**Decision:** combined = (any HIGH rule hit) OR (anomaly score at or
above the frozen threshold). The two are never blended into one number.

- **Problem solved:** this follows ADR-005. Each alert keeps the reason
  it fired: rule codes, or an anomaly score.
- **Traded away:** OR can only add alerts. So combined recall is at
  least the better of the two, and the alert rate is at least the higher
  of the two. Combined precision has no fixed bound. It usually falls
  below rules alone, because the model's alerts are less precise. We
  report the measured number.
- **What breaks if changed:** a weighted blend hides which signal fired
  and kills explainability. AND would drop every fraud only one signal
  sees.

### D3. Split by event time: train days 0 to 30, validation 30 to 40, test 40 to 60

**Decision:**

- **Train:** 5 Jan to 3 Feb 2026.
- **Validation:** 4 Feb to 13 Feb.
- **Test:** 14 Feb to 5 Mar.

Boundaries are at 00:00 UTC. Features are computed for each account over
its whole stream in event-time order, so account state carries across
each boundary as it would in a live system. The split only decides which
rows are used to fit, to set the threshold and to report.

- Per-event metrics use each event's own time.
- Per-instance metrics assign an instance to the split where it starts.

An instance that starts in validation and ends in test counts toward
test's per-event metrics but not its per-instance metrics. At 6,000
accounts:

- 46 instances cross the validation-to-test boundary, 1 of them fraud.
- 42 instances cross the train-to-validation boundary, 1 of them fraud.

**Problem solved:**
- Train holds the 7-day warm-up plus enough normal traffic to fit on.
- Test gets the last third, the largest window that does not starve
  train.
- Validation needs only enough rows to place a 1.5% quantile: it has
  141,970 rows at 6,000 accounts.

**Traded away:**
- Validation is short, so rule tuning there (after the ablation) sees 57
  to 72 instances per fraud scenario at 6,000 accounts.
- Equal thirds would give validation more but leave train with less
  normal traffic, and train fraud counts don't matter to an unsupervised
  fit.

**What breaks if changed:**
- A random split leaks account state across the boundary.
- Recomputing features separately inside each split restarts every
  account cold at the boundary. That makes z-scores and the new-device
  and new-merchant flags wrong at the start of validation and test.

### D4. Evaluate on 6,000 accounts, one account at a time

**Decision:** the step 6 evaluation runs on
`GeneratorConfig(n_accounts=6000, days=60)`, seed 42. ADR-009 means
accounts 0 to 1,999 are identical to the 2,000-account run.

**How the run is built.** The evaluation scores one account at a time
and never builds the merged global stream. For each account it does the
following:
1. Generate the account's normal events and inject its instance
   (`inject_account`).
2. Run `FeatureExtractor` and `evaluate_rules` on a fresh state store.
3. Write its rows straight into preallocated arrays (grown if a run ever
   needs more rows).
4. Drop the account's events.

Only these are kept:
- the feature matrix (845,182 × 21 float64, about 142 MB);
- a per-row event time (int64 ms);
- an account index (int32);
- the rule flag and HIGH rule codes;
- each row's truth key.

Rows are never sorted globally, because the split assignment doesn't
need it.

This gives exactly the same rows as the merged stream. Feature state is
keyed by account, and rules read only the event, the profile and that
account's features. Nothing in features or rules depends on another
account.

Instances per split at 6,000 accounts, by start time:

| Scenario | Train | Val | Test |
|---|---|---|---|
| account_drain | 145 | 70 | 120 |
| account_takeover | 134 | 72 | 127 |
| card_testing | 136 | 65 | 117 |
| impossible_travel | 129 | 57 | 128 |
| velocity_burst | 148 | 72 | 119 |
| device_upgrade (twin) | 63 | 40 | 62 |
| legit_traveler (twin) | 74 | 28 | 61 |
| long_haul_travel (twin) | 139 | 78 | 118 |
| rent_payment (twin) | 142 | 55 | 133 |
| salary_day (twin) | 144 | 59 | 124 |
| shopping_burst (twin) | 153 | 62 | 133 |

Rows and fraud events per split at 6,000 accounts:

| Split | Rows | Fraud events | Prevalence |
|---|---|---|---|
| Train | 421,887 | 3,607 | 0.0085 |
| Validation | 141,970 | 1,712 | 0.0121 |
| Test | 281,325 | 2,937 | 0.0104 |

At 2,000 accounts the test window would hold only 34 to 48 instances per
fraud scenario:

| Scenario | Train | Val | Test |
|---|---|---|---|
| account_drain | 61 | 33 | 42 |
| account_takeover | 42 | 23 | 42 |
| card_testing | 54 | 22 | 34 |
| impossible_travel | 40 | 19 | 48 |
| velocity_burst | 54 | 22 | 34 |

**Problem solved:**
- Per-scenario recall on 34 instances has a 95% interval of about plus
  or minus 17 points at 50% recall. On 117 to 128 instances it is about
  plus or minus 9.
- Scoring one account at a time keeps memory low on a bank-managed
  laptop. The first draft held all 845,182 events and peaked at about
  1.8 GB.
- **Sandbox prototype, measured:** peak resident memory was 346 MB for
  the whole run, including scikit-learn, the fit and the scoring,
  against the 500 MB target.
  - Memory per stage: imports 44 MB, population 64 MB, features done 211
    MB, scikit-learn loaded 292 MB, fit matrix built 343 MB, peak 346
    MB.
  - This is the process's maximum resident set size (`ru_maxrss`), the
    same number `/usr/bin/time -v` reports. That tool isn't installed in
    the sandbox.

**Traded away:**
- There are two code paths that must agree: per-account for the
  evaluation, and the merged stream used by the step 5 scripts and
  tests. A parity test covers them (below).
- The run takes minutes, not seconds. In the sandbox, generation,
  features and rules took about 34 s, plus about 7 s for the model. The
  laptop will be slower.

**What breaks if changed:**
- At 2,000 accounts the per-scenario table is mostly noise, and
  differences between rows of the ablation would not be real.
- Going back to the merged stream brings back the 1.8 GB peak.

**Parity test (required):**
- On 50 accounts and 20 days, the per-account path and the merged-stream
  path must produce identical feature matrices and identical rule
  verdicts, row for row, after both are sorted by `(occurred_at,
  txn_id)`. In the sandbox prototype: 2,201 rows, all identical.
- **Mutation check, and why it differs from Chat 2's suggestion.** Chat
  2 suggested reusing one store without resetting it between accounts.
  That mutant **survives**: the store is keyed by account id, so a
  shared store still gives each account its own state. Running it left
  the output identical.
- The test's mutant instead carries the previous account's Welford
  count, mean and M2 into the next account. That is a real cross-account
  leak, and it fails both the feature and the verdict comparison.

**Test speed (Chat 2's ruling):**
- The whole suite must stay under 30 s on the laptop, and the laptop
  time is reported at every step. If a step goes over, the first fix is
  a module-scoped fixture, not skipping or shrinking tests.
- New step 6 tests use at most 200 accounts and 20 days, with a
  module-scoped fixture for any generated stream.
- The 6,000-account run lives only in the evaluation script, never in
  pytest.

**Laptop check:** the Git Bash block for the evaluation script reports
the wall-clock time and, before the run, the laptop's memory with:

```bash
systeminfo | grep -E "Total Physical Memory|Available Physical Memory"
```

### D5. Isolation Forest setup

**Decision: fixed hyperparameters, no search.**
- scikit-learn's `IsolationForest` with `n_estimators=200`,
  `max_samples=256` and `random_state=seed`. Every other setting is left
  as scikit-learn ships it, and `contamination` is not used.
- 200 trees is double the default of 100, chosen to reduce score noise
  at a threshold this far in the tail. The cost is negligible: in the
  prototype the fit took 0.7 s against 0.3 s for 100 trees, and scoring
  all 845,182 rows took about 3.4 s.
- `max_samples=256` is what the default (`"auto"`, meaning `min(256,
  n_samples)`) gives at this size. It is written out explicitly.
- The setup is never called "defaults", in this ADR or in the ablation
  write-up.

**Fit only on warm rows.**
- The model fits on training rows with `history_n >= 5`
  (`MIN_HISTORY_FOR_ZSCORE`). It scores every validation and test row.
- This filters on a feature, not a label, so the hidden fraud in train
  stays in the fit.
- At 6,000 accounts the filter removes 30,000 of 421,887 training rows
  (7.1%, exactly each account's first 5 events), leaving 391,887.
- Measured new-device rate on legitimate rows at 6,000 accounts:

  | Rows with history_n of | New-device rate |
  |---|---|
  | 0 to 4 | 20.78% |
  | 5 to 9 | 2.45% |
  | 10 to 49 | 0.37% |
  | 50 (the cap) | 0.03% |

**Fit matrix type.**
- The fit matrix is copied into a float32 array, in chunks of 50,000
  rows.
- scikit-learn's trees convert their input to float32 anyway, so this
  changes no result. The prototype's threshold was identical to the
  float64 path to 12 significant digits.
- It avoids a 66 MB float64 copy.

**Score and threshold:**
- Anomaly score = `-score_samples(x)`, computed in chunks of 50,000
  rows.
- The threshold is `np.quantile(val_scores, 0.985, method="higher")`.
- An event is a model alert when `score >= threshold`.
- The threshold is frozen before the test split is read.

**Test alert rate.** The evaluation prints the alert rate the frozen
threshold produces on test, next to the 1.5% it was set for on
validation. A large drift is a finding to report, not something to fix.
The prototype's test alert rate (1.31%) was seen before approval. The
1.5% validation target and the frozen-threshold rule were fixed before
that number existed and are not adjusted because of it.

**Determinism.**
- The score and threshold are identical given the scikit-learn and numpy
  versions pinned in `requirements.lock` (scikit-learn 1.9.1, numpy
  2.5.3).
- Proof: the frozen threshold is printed to 12 significant digits
  (`f"{threshold:.12g}"`), and the sandbox and the laptop must match
  digit for digit.

**Model file security.**
- The model is saved with joblib to `artifacts/`, which is added to
  `.gitignore` in the same commit as the code that writes it.
- Next to it goes a JSON sidecar holding:
  - the model file's SHA-256;
  - `FEATURE_SCHEMA_HASH`;
  - the threshold;
  - the seed;
  - the split dates;
  - the scikit-learn and numpy versions.
- Loading follows this order:
  1. Check the file's SHA-256 against the sidecar **before** calling
     `joblib.load`.
  2. Check `FEATURE_SCHEMA_HASH` against the running code.
  3. Refuse on any mismatch (fail closed).
- joblib loading runs arbitrary code. So the loader only opens a file
  this script produced on the same machine, and never a model file that
  was downloaded or received from anyone.
- The sidecar check catches a stale or swapped file. It is not
  protection against someone who can write to that folder, because they
  could rewrite the sidecar too.

**Required tests (small configs):**
- The fit matrix contains no row with `history_n < 5`. Mutation-checked
  by removing the filter.
- Threshold boundary: a score exactly at the threshold alerts, and the
  next float below it (`np.nextafter`) does not.
- The loader refuses a model file whose SHA-256 or schema hash doesn't
  match.

**Problem solved:**
- This follows ADR-005: the model sees features, never rule outputs.
- The fit distribution matches the scoring distribution. Validation and
  test hold 0 rows with `history_n < 5` at 6,000 accounts, because every
  account's first 5 events fall in train.
- Trees don't need scaling.
- Pinned versions make the threshold reproducible.
- Freezing the threshold before test keeps the test split untouched.

**Traded away:**
- No hyperparameter search in step 6. These fixed settings are the
  baseline the ablation measures.
- A model refit costs a full feature pass.
- A cold-start event in a later split would be scored by a model that
  never saw cold rows, so it would tend to score as anomalous. The
  evaluation reports how many test rows have `history_n < 5`. In this
  setup that is 0, because every account's first 5 events fall in train.
  A future change to account creation dates would change it.

**What breaks if changed:**
- Fitting with labels turns this into a supervised model and contradicts
  the plan.
- Choosing the threshold on test inflates every test number.
- Committing a binary model ties the repo to one scikit-learn version's
  pickle format, and puts a file that runs code on load into the repo.
- Fitting on cold rows teaches the model that a new device and a new
  merchant are ordinary. That dilutes exactly the takeover signal the
  model should find.

### D6. Leave the baseline as built (closes ADR-012 D6)

**Decision:** no change. Fraud and flagged events keep feeding the
Welford baseline. Revisit only if the ablation shows the model's drain
recall is limited by the z-score.

- **Problem solved:** the measurement above shows no false-positive
  change on legitimate traffic. The one gain from excluding flagged
  events is a single drain instance, which costs 2 extra false
  positives.
- **Traded away:** drain per-event recall stays 4 points lower than it
  could be.
- **What breaks if changed:** skipping flagged events makes the model's
  input depend on the rule verdict. The model then indirectly sees rule
  outputs, which breaks ADR-005's separation and muddies the ablation.
  Skipping by truth is impossible in production.

---

### Order of work

1. **First commit, docs only:** this ADR, plus the BUILD_LOG Entry 11
   append (the sandbox and laptop timing table, the per-file breakdown
   and Chat 2's test-speed ruling). Noreply author, no exclamation marks
   in the message.
2. **Evaluation harness:**
   - per-account scoring, the split assignment and the parity test;
   - `artifacts/` added to `.gitignore`;
   - tests for "threshold chosen before test is read", the warm-row
     filter, the threshold boundary and the loader's hash check.
3. **Train and freeze.** Print the threshold to 12 significant digits
   for the sandbox-versus-laptop match.
4. **Run the ablation on test**, and add the per-scenario table to the
   docs.

**The rules-v1 ablation table is the headline result and is never
replaced.** Rule threshold tuning on validation comes after it. Any
rules-v2 tuned that way is reported on test as a separate table labelled
"tuned after test was viewed once". It never overwrites the headline.

Each step is checked on the laptop, with the suite time reported
against the 30 s budget.

### Amendment 1 (D5 determinism), 14 Dec 2026

D5 says, under Determinism:

> The score and threshold are identical given the scikit-learn and numpy
> versions pinned in `requirements.lock`.

That is false for the raw scores. With the same pinned versions, seed
and data, the score arrays hash differently on the Linux sandbox and the
Windows laptop:

| | Sandbox (Linux) | Laptop (Windows) |
|---|---|---|
| validation score SHA-256 | `ced77e7646d8d021…` | `0937466e73cf81fd…` |
| test score SHA-256 | `8c0f9067c4cdd682…` | `5ad2aa6ba3ef6e23…` |

The model files had already hashed differently (Entry 13), which was
the warning sign.

**Corrected claim:** raw anomaly scores differ in their last bits
between Windows and Linux (different maths libraries), so score-array
hashes differ. The threshold matches to 12 significant digits and every
alert decision on validation and test is identical: the alert-vector
hashes match. One validation row sits exactly on the threshold, because
the threshold is that row's own score; the nearest other row is about
3.3e-06 from it (sandbox: 3.2681666745082438e-06).

The alert-vector hashes, SHA-256 of `score >= threshold` as `uint8`,
printed by `run_ablation.py` and `diagnose_validation.py`:

- validation `de75cd79e1ebda41…`
- test `8d755839b5c8bf07…`

- **Problem solved:** the claim matches the evidence.
- **Traded away:** bit-identity across platforms.
- **What breaks if changed:** a future reader trusting score hashes
  across machines will think the model changed when it hasn't. Compare
  alert vectors, not scores.


---

## ADR-014: Where Redis runs for tests, development and the demo

**Status:** Accepted, 14 Dec 2026

**Problem solved:** Step 7 moves feature state (ADR-010) and the event
streams (ADR-003) onto Redis. The Redis code needs a real server to be
tested against, and the demo needs a hosted one. Four constraints
decide where: the development laptop is bank-managed (nothing that
needs admin rights or is an unvetted binary, and no new pip installs
without the owner's yes); the cost is $0; the laptop suite stays under
30 s; and provider limits are taken from the providers' own pages at
the time of the decision (sources below).

**Decision:**

- **D1. The laptop never runs or reaches a Redis server.** The
  in-memory StateStore stays the default. Redis-backed code sits behind
  the same StateStore Protocol, tested by tests marked
  `@pytest.mark.redis`:
  - `REDIS_URL` unset: they skip (the laptop case).
  - `REDIS_URL` set and the server unreachable: they error, never skip.
  - With `REDIS_URL` set, a conftest hook fails the session if any
    `redis` test was skipped, so a green run means every Redis test ran.
    This is tested by pointing `REDIS_URL` at a closed port.
- **D2. Real Redis runs in two places:** the development sandbox and a
  GitHub Actions job on a Linux runner with a `redis:7.0.15` service
  container on localhost. Both run ruff and the full suite with
  `REDIS_URL` set, so the ADR-007 parity test runs on real Redis. Both
  move together to the demo host's version at the deploy step.
- **D3. CI hardening:** `permissions: contents: read`; third-party
  actions pinned to a full commit SHA with the version in a comment;
  triggers `push` and `pull_request` only, never `pull_request_target`;
  no repository secrets (a change that needs one needs a new ADR);
  Python 3.13 with dependencies from `requirements.lock`, so CI runs the
  same ruff (0.16.10) and libraries as the laptop.
- **D4. Demo host: Redis Cloud Essentials Free (30 MB), without TLS.**
  Redis's TLS page states "TLS is not available for Free Redis Cloud
  Essentials plans", so the Redis password and every event cross the
  internet unencrypted. Accepted for synthetic data, with four
  mitigations: a long random password used only for this database, kept
  in the host's environment and never committed or reused; the one CIDR
  allow rule set to the API host's outbound range if it has a stable
  one, and recorded plainly as protecting nothing if it doesn't;
  everything read back from Redis validated through the pydantic models
  before it reaches the API or the WebSocket, with Angular's escaping
  never bypassed; and a README note. The database is created at the
  deploy step, not in step 7.
- **D5. Provisional demo ceilings,** replaced by measured numbers in a
  step 7 amendment: memory at most 20 MB of the 30 MB, measured with
  every stream full at its MAXLEN plus all account state; at most 60
  commands a second of the 100 ops/sec, counting idle blocking reads as
  well as per-transaction commands; at most 10 of the 30 connections,
  with an explicit `max_connections` on every redis-py pool.
- **D6. Redis data is disposable.** Everything in Redis is rebuilt from
  the seed and the generator, so a lost database costs a reseed. This is
  why free tiers without persistence, backups or TLS are acceptable here.

**Options considered:**

| Option | Hard limits (provider pages, 14 Dec 2026) | Verdict |
|---|---|---|
| Redis on the laptop (Windows build, WSL, Docker) | Needs admin rights or a new binary | Rejected |
| fakeredis in the laptop venv | New install; an emulation, so a pass doesn't prove streams, blocking reads or XAUTOCLAIM | Rejected |
| Sandbox Redis plus GitHub Actions service container | Within GitHub Free's included $12 a month for private repos (Linux 2-core $0.006 a minute) | Chosen for tests |
| Upstash Redis Free | 500K commands a month, 256 MB, 10 GB bandwidth, 1 database, deleted after about 30 days idle | Rejected: command cap |
| Render Key Value Free | One per workspace (already in use), no persistence, may restart at any time and lose all data | Rejected |
| Redis Cloud Essentials Free | 30 MB, 30 connections, 100 ops/sec, 5 GB bandwidth, 1 CIDR rule, deleted after about 14 days idle, no backups, no TLS | Chosen for the demo |

The Upstash cap, by estimate (measured in step 7): about 22 commands
per scored transaction (7 snapshot reads, about 10 writes and trims,
dedupe, truth, two XADDs, XACK), so 500K commands is about 22,000
transactions, roughly 6 hours at 1 a second. One `XREADGROUP BLOCK 5000`
loop makes 17,280 calls a day, so the scorer and the API reader idle at
about 1.04M commands a month, twice the cap.

**Traded away:** the laptop can't run the Redis tests, so real-Redis
evidence comes from the sandbox and CI. The demo link is plaintext; the
mitigations limit what a leaked password can do but don't make the link
private. 30 MB keeps the demo population small and the streams trimmed
hard. The database is deleted after about 14 idle days and is recreated
and reseeded, or kept alive (decided at the deploy step). A second
hosted account is needed.

**What breaks if changed:** Redis on the laptop breaks the device
rules. Upstash runs out of commands within hours of traffic, or about
two weeks of idle blocking reads. Render Key Value loses data on any
restart. A Redis test that skips silently in CI turns a green run into
false evidence. Moving real data onto this tier would be a security
defect, not a configuration change: real data needs TLS, which means a
paid tier or self-hosted Redis. Dropping the CI job leaves the parity
test with no real-Redis run the owner can open.

**Merge rule from step 7:** a commit merges to main when the laptop
output matches (`N passed, M skipped`), a CI run on the same commit is
green and its pytest summary, quoted in the status file with a link to
the run, shows 0 skipped, and Chat 2 gives the commit a PASS.

**Sources, read 14 Dec 2026:** upstash.com/pricing/redis;
upstash.com/docs/redis/help/faq; render.com/docs/free;
render.com/docs/key-value; redis.io Redis Cloud "Essentials plans" and
"TLS" pages; Redis support article "Preventing Database Deletion Due to
Inactivity in Redis Cloud"; docs.github.com "How use of GitHub Actions
is measured". Not stated on those pages: Upstash's free connection
limit, Render's free Key Value RAM and connections, Redis Cloud's free
persistence and Redis version (recorded when the database is created).

### ADR-014 Amendment 1: one writer per account (23 Dec 2026, Chat 2 step 7 review)

**Problem:** `RedisStateStore.record()` reads an account's stats and
last timestamp, computes Welford and the out-of-order check in Python,
then writes. Two writers on one account at the same moment would both
read the same n, mean and M2 and one update would be lost, silently.
The in-memory store can't have this race, so the parity test can't
catch it.

**Constraint:** a correct feature needs one writer per account at a
time, because the snapshot read before scoring must be the state after
that account's previous event. Locking can't fix a stale snapshot; only
the topology can.
- In v1, exactly one scorer consumer processes `txn.raw` (ADR-003).
- Scaling out is ADR-003's path, already in the v2 backlog: shard
  `txn.raw` by hash(account_id) modulo N, one consumer per shard, so
  each account still has one writer.

**Enforcement:** a breach is loud, not silent. `record()` WATCHes the
account's `stats` and `last` keys before reading them and writes in one
MULTI/EXEC. If another writer touches either key in between, EXEC
aborts and `record()` raises `ConcurrentUpdateError`. It never retries:
the retried update would be computed from a snapshot that is already
stale, so the error is surfaced as a deployment fault. Every `record()`
writes both watched keys, so any second writer is seen.

`WATCH` guards the read-modify-write inside `record()` only. It does not cover the gap between
`load()` and `record()` in `FeatureExtractor`, so a second writer there would still produce
features from a stale snapshot. The single-consumer rule is what prevents that; `WATCH` turns
most violations into an error instead of silent corruption.

**Cost:** one more command per scored transaction (WATCH), and the two
reads are now two round trips instead of one pipeline, because a
watched read runs at once. The command estimate above becomes about 23
per transaction; the step 7 measurement replaces both.

**Test:** two clients on one account, the second writing between the
first's read and its EXEC: the first raises `ConcurrentUpdateError` and
the stored state equals the second writer's single update. Mutants
caught: WATCH on an unrelated key, and a retry on WatchError.

**Test safety, same review:** the Redis tests write and delete keys, so
`tests/conftest.py` stops the session before any test runs when
`REDIS_URL` names a host other than localhost, 127.0.0.1 or ::1 (CI
reaches its service container at 127.0.0.1), unless
`FRAUDSVC_ALLOW_REMOTE_REDIS_TESTS=1`. The message names the host only,
never the URL, which may carry the password. This keeps the demo
database (D4) out of reach of a stray `pytest`.

### ADR-014 Amendment 2: the scorer step, the fenced lease and producer backpressure (23 Dec 2026)

Chat 2 approved the stream plan on 23 Dec with six changes (A to F); this records them as built
in the first two stream commits.

**Problem solved:** Amendment 1 makes one writer per account the rule, but `WATCH` inside
`record()` can't see a second writer between `load()` and `record()`, and nothing stopped a
second scorer from starting. Delivery is at-least-once, so a crash or a duplicate could also
apply an event twice or lose it.

**Decision:**
- **One transaction per message.** The scorer WATCHes the lease key, the account's `stats` and
  `last` keys and `dedupe:{txn_id}`, checks the lease token, loads the state, scores, then in
  one MULTI/EXEC writes the state, `XADD txn.scored`, `SET dedupe:{txn_id}` and
  `XACK txn.raw scorers <id>` (change A). Everything lands or nothing does: a crash before EXEC
  leaves the entry pending and redelivery redoes the step; after EXEC the entry is acked. The
  dedupe mark only matters for a genuine duplicate from the producer side.
- **The lease, fenced (change C).** `scorer:lease` is taken with `SET NX PX 15000` and a random
  token; a second scorer that finds it held refuses to start (`LeaseHeldError`). Every step
  WATCHes the lease key and checks the token before MULTI, so a scorer whose lease lapsed while
  it stalled can't commit: a token mismatch, or a takeover between the check and EXEC, raises
  `LeaseLostError`. Like `ConcurrentUpdateError`, it stops the scorer with the message unacked,
  never dead-lettered, never retried.
- **Renewal inline.** The scorer renews in its own loop, between messages, never from a
  thread: a renewal changes the watched lease key and would abort the scorer's own EXEC. Idle
  reads block for at most 2 s, renewal runs every 5 s, the lease lasts 15 s. Renewal is a Lua
  compare-and-renew (`GET` equals token, then `PEXPIRE`): one atomic round trip, with no retry
  loop as a WATCH/MULTI version would need.
- **A fixed consumer name, `scorer-1` (change F),** separate from the random lease token, so a
  restarted scorer reads its own pending entries (`XREADGROUP ... 0`) before new ones.
- **Backpressure on lag plus pending (change E).** Redis 7.0 trims `txn.raw` by MAXLEN whether
  or not the group has read or acked the entries. The producer reads the scorer group's `lag`
  and `pending` from XINFO GROUPS and pauses while their sum is at the limit (provisionally
  5,000 against a MAXLEN of 10,000, a margin of 5,000 entries; `MAXLEN ~ N` never trims
  below N, so a limit under MAXLEN keeps every outstanding entry). A nil `lag` (Redis can't count it, for example after an
  XDEL) means unknown, so the producer pauses. One producer is the only thing that adds to the
  backlog, so after a check it may publish (limit minus backlog) entries before checking again.
- **Truth with its event.** The producer writes `truth:{txn_id}` and the `txn.raw` entry in one
  MULTI/EXEC, so no published event lacks its label. It stays the only writer of `truth:`.
- **Provisional TTLs (change B):** dedupe 1 hour; truth 24 hours in the live demo, none in
  evaluation runs. The measurement amendment sets both from measured memory.

**Traded away:** two more round trips per message (the watched reads run at once), and one
more command each for WATCH, the lease GET and the dedupe EXISTS, to be counted by the
measurement. A scorer that stalls past 15 s stops instead of carrying on, and needs a restart.

**What breaks if changed:** dropping the lease WATCH lets a stalled scorer commit after a
takeover; dropping the token check lets a scorer that lost its lease before a step write
freely; renewing from a thread aborts the scorer's own steps; a bare `SET NX` dedupe before
scoring loses the event on a crash; counting lag without pending, or a nil lag as zero, lets
MAXLEN trim entries the scorer hasn't finished.

**Not covered yet:** an entry that stays pending while 10,000 newer entries are acked would
still be trimmed, because the backlog count only bounds how many are outstanding, not how old
they are. The dead-letter commit handles a message that keeps failing, and counts trimmed
entries that `XAUTOCLAIM` reports as deleted.

### ADR-014 Amendment 3: dead letters, retries and recovery (23 Dec 2026)

Chat 2's change D and its commit 1+2 review, as built in the dead-letter commit.

**Problem solved:** a message that can't be scored must not block the stream or be retried
forever, and a message that is fine must not be dead-lettered because the scorer kept
crashing.

**Decision:**
- **Straight to `txn.dead`:** a message that isn't a valid version-1 event, names an unknown
  account, or arrives out of event-time order. No retry can fix these.
- **Counted failures, retried in place.** Any other exception from a step increments
  `fail:{txn_id}` (INCR, 24 h TTL) and the step is retried at once. On the third counted
  failure the message goes to `txn.dead`. The plan had the retry come back through
  XAUTOCLAIM; building it showed why that is wrong. By the time a claim returns the message,
  later events of the same account are already scored, so the retry is out of order and would
  be dead-lettered for the wrong reason. Retrying in place keeps per-account order. The counter
  is in Redis, so a crash between tries doesn't reset it.
- **Never counted:** `LeaseLostError`, `ConcurrentUpdateError`, and Redis being unreachable.
  They stop the scorer. The `XPENDING` delivery count goes into the dead entry as a log field
  only, so scorer restarts can't dead-letter a good message.
- **Each move is one fenced MULTI/EXEC:** WATCH the lease, check the token, then `XADD
  txn.dead` (source id, original payload and version, reason, error, failures, deliveries),
  `XACK txn.raw` and `DEL fail:{txn_id}`.
- **A missing lease key is a lost lease.** The compare-and-renew script returns 0 when the key
  is gone, and the scorer stops with `LeaseLostError`. It never sets the key again; only a
  fresh start, through `SET NX`, may take it.
- **XAUTOCLAIM every 30 s, for entries idle 60 s,** to the fixed consumer name. It is the
  safety net for entries left under another consumer name. Entries it reports as already
  deleted (trimmed by MAXLEN while pending) are logged and counted in `trimmed_claims`; the
  end-to-end tests assert 0.
- **The out-of-order check runs before the features,** not only in `stage_record()`. The
  feature function assumes time moves forward and raised a math domain error first, which
  would have been counted as a failure instead of dead-lettered as out of order. The in-memory
  `FeatureExtractor.process` had the same order and the same bug, so both paths now call one
  helper, `require_in_order()`, after `load()` and before the features (Chat 2, commits 3 to 5
  review).

**Retrying in place, the three questions (Chat 2, commits 3 to 5 review):**
- **Problem solved:** per-account order holds through a retry.
- **Traded away:** a poison message holds up the stream for its 3 tries.
- **What breaks if changed:** retries come back out of order and are dead-lettered as
  `out_of_order`.

**Traded away:** a message that fails for a passing reason gets three quick tries, not three
spaced ones. Dead-lettering is final in v1: nothing replays `txn.dead`.

**What breaks if changed:** counting deliveries dead-letters good messages after three
crashes; counting the stop errors does the same for a deployment fault; retrying through
XAUTOCLAIM turns a passing failure into a wrong out-of-order dead letter; re-acquiring a
missing lease lets a stalled scorer take the lease back from one that is just starting.

### ADR-014 Amendment 4: measured costs, the demo limits and the TTLs (23 Dec 2026)

Replaces the estimates in this ADR (about 22 commands per transaction) and confirms or
replaces the provisional D5 ceilings and the Amendment 2 TTLs. Measured with
`scripts/measure_redis.py` on the sandbox's Redis 7.0.15, 100 accounts x 20 days (4,636
events, 297 of them labelled), model trained as in the end-to-end test. A 50 x 60 run (6,475
events) gave the same commands per event and 2,005 B per account.

**Units:** MiB here is 1,048,576 bytes. Redis Cloud's plan page gives the free database as
"30 MB" without saying which unit, so this ADR reads it as the smaller, 30,000,000 bytes
(28.6 MiB), and the 20 MB ceiling (D5) likewise as 20,000,000 bytes (19.07 MiB).

| Measure | Value |
|---|---|
| Producer commands per event | 3.13 (MULTI, XADD, EXEC; HSET and EXPIRE for a labelled event) |
| Scorer commands per event | 24.14 |
| Both, per transaction | 27.27 |
| Idle scorer | 1.03 commands a second (XREADGROUP every 2 s, the renewal script every 5 s, XAUTOCLAIM every 30 s) |
| Scoring time per event (sandbox) | 14.2 ms, most of it scikit-learn scoring one row with 200 trees |
| Account state, per account | 1,922 B after 20 days, 2,005 B after 60 (bounded by the 24 h window and the recency caps) |
| Dedupe key / truth hash, each | 136 B / 236 B |
| `txn.raw` / `txn.scored` / `txn.dead` full at MAXLEN | 3.89 MiB / 1.68 MiB / 1.04 MiB (6.61 MiB together) |
| Dedupe keys at 1 transaction a second, 1 h TTL | 0.47 MiB |
| Truth hashes at 1 transaction a second, 24 h TTL, 6.41% labelled | 1.25 MiB |
| Server baseline `used_memory` | 1.06 MiB |
| Connections in use | 3 (scorer 2, producer 1) |

Scorer commands by kind, per event: 4 `ZRANGE` (load), about 3.5 `ZADD` and 2.5
`ZREMRANGEBYRANK` (state writes and recency caps), 2 `HMGET`, 2 `HSET`, 1 each of `WATCH`,
`GET` (lease), `EXISTS` (dedupe), `HGETALL` (profile), `MULTI`, `ZREMRANGEBYSCORE`, `XADD`,
`SET`, `XACK`, `EXEC`, and 0.1 `XREADGROUP`.

**Decisions:**
- **Demo rate: 1 transaction a second by default,** paced by the producer: about 28 commands
  a second (27.27 plus the idle scorer's 1.03), well inside the 60 a second ceiling (D5) of
  the 100 ops/sec tier. **A maximum of 2 a second is provisional until step 8a measures the
  API's command rate:** at 2 a second the pipeline alone is 2 x 27.27 + 1.03, about 55.6
  commands a second, which leaves about 4 a second for the API's `txn.scored` reader and the
  WebSocket side, which don't exist yet.
- **Demo population: at most 2,000 accounts.** With full streams, dedupe and truth at 1 a
  second, 2,000 accounts come to 3.67 MiB of state + 6.61 of streams + 0.47 of dedupe + 1.25
  of truth + 1.06 of baseline = 13.05 MiB, inside the 19.07 MiB ceiling. 6,000 accounts would
  be about 20.4 MiB, over it.
- **TTLs confirmed:** dedupe 1 hour, demo truth 24 hours, evaluation truth none. Together they
  cost 1.7 MiB at 1 a second, so the truth TTL stays at Amendment 3's 24 hours and DATA_MODEL
  needs no Amendment 5. The failure counter's 24 h TTL is negligible (only failing messages).
- **Connections:** 3 in use against the 10 ceiling. Every service entry point will set
  `max_connections` on its pool when the processes get their entry points at step 8.
- **Backlog:** limit 5,000 against MAXLEN 10,000. At 1 a second the producer pauses after the
  scorer has been down for about 83 minutes, and nothing outstanding can be trimmed before
  that.

**Traded away:** the profile is read from Redis on every event (one `HGETALL`); caching it in
the scorer would save one command per event but adds a cache to keep correct, so it waits
until the command budget needs it.

**What breaks if changed:** a demo rate over 1 a second before 8a measures the API's reads,
or idle loops added without counting, can pass the 100 ops/sec tier's limit; a population
near 6,000 accounts or longer TTLs pass the 20 MB ceiling of the 30 MB database; a TTL
shorter than the duplicate window lets a late duplicate through.


## ADR-015: Where the demo runs, at $0

**Status:** Accepted, 25 Dec 2026, after the step 8c-4 screenshot and console check: the demo
runs live on these hosts at $0, measured in Amendment 4. Proposed 24 Dec 2026 (Chat 2 review of the
draft, same day); the demo process itself (D1's process rules and D3's timeline) was settled in the
step 8a commit 4 addendum.

**Problem solved:** ADR-004 left SSR hosting open, and ADR-014 D4 left questions for the deploy
step. The demo needs a public Angular SSR page, a FastAPI service holding WebSockets open, the
scorer and producer running, and Redis Cloud Free (ADR-014 D4), all at $0 with no card on file.
Four questions decide it: whether free tiers keep WebSockets open or sleep and drop them; where
Angular SSR runs; whether the API host has a stable egress IP for Redis Cloud's CIDR rule; and
what CORS and origin rules apply.

**Facts from provider pages (read 24 Dec 2026):**

| Provider and page | Fact that matters here |
|---|---|
| Render, "Deploy for Free" | Free web services spin down after 15 minutes "without receiving any inbound traffic"; inbound HTTP and WebSocket messages on an existing connection count. Spin-up takes about a minute. 750 free instance hours per workspace a month, shared by every free service in it. One instance. Only web services, Postgres and Key Value have free instances. Free services "can be suspended" for an uncommonly high volume of service-initiated traffic; no number is given |
| Render changelog, 24 Feb 2026 | Incoming WebSocket messages on an existing connection now delay spin-down |
| Render, "WebSockets on Render" | No maximum connection duration; connections close when the instance is replaced, with a 30 s SIGTERM window; pings both ways and reconnect with exponential backoff recommended |
| Render, "Outbound bandwidth" | Hobby: 5 GB a month. WebSocket responses to browsers are billed. With no payment method, over the limit "Render spins down your workspace's services until the start of the next month", which includes MedTrack |
| Render, compute plans | Free web service: 0.1 CPU, 512 MB RAM (the live service's limit is 0.15 CPU: Amendment 3, Correction 2) |
| Render, "Outbound IP addresses" | "Outbound IP ranges are shared across *all* services in the same region"; static IPs are a paid feature |
| Redis Cloud, "Essentials plans" | Free 30 MB: 30 connections, 100 ops/sec, 5 GB monthly network bandwidth, "CIDR allow rules: 1" |
| Redis Cloud, "Configure CIDR allow list" | "This feature is not supported on free Redis Cloud Essentials plans" (contradicts the plan table) |
| Redis support, inactivity article | A free database inactive for 14 consecutive days is deleted; "Only Redis read or write commands reset the inactivity timer"; `PING` is not mentioned |
| GitHub, "Disabling and enabling a workflow" | "In a public repository, scheduled workflows are automatically disabled when no repository activity has occurred in 60 days" |
| Vercel, "Hobby Plan" (updated 12 Nov 2026) | Free; 1M function invocations, 4 active CPU-hours, 100 GB fast data transfer a month; over a limit the feature pauses for 30 days, no charge |
| Vercel, "Supported Frameworks" | Angular has a preset; Angular is not in the SSR support matrix |

**Measured (sandbox, Redis 7.0.15, 50 accounts x 20 days, 2,201 events):** Redis traffic per
event from `INFO stats` `total_net_input_bytes` and `total_net_output_bytes`: producer 508 in,
42 out; scorer 2,941 in, 1,781 out; 5,272 in total; idle polling 144 B a second. What Redis
receives is what the API host sends: 3,449 B per event outbound from Render. The full
`ScoredEvent` is about 768 B of JSON; without `features` and the three version fields, 479 B.

**Budget, 30 days, measured in step 8a commit 5** and corrected in the follow-up
(`scripts/measure_demo.py`, ADR-014 Amendment 6), at the caps of D3 and in the worst case of the
service awake all month, in decimal GB (10^9 bytes):

| Traffic | Render outbound (5 GB a workspace) | Redis Cloud network (5 GB) |
|---|---|---|
| Producer and scorer, 5,000 events a day (4,712 B to Redis and 2,142 B back per event) | 0.71 GB | 1.03 GB |
| The API's reader receiving each event (78 B to Redis and 854 B back per event) | 0.01 GB | 0.14 GB |
| Idle loops and the API with viewers, awake all month (202 B/s to Redis, 175 B/s back) | 0.52 GB | 0.98 GB |
| Viewer messages, 30,000 a day at 614 B each | 0.55 GB | 0 |
| REST responses, 15 MB a day after gzip | 0.45 GB | 0 |
| **Total, at most** | **2.24 GB** | **2.15 GB** |

One REST call costs at most 32.6 KB gzipped (160.2 KB plain): `/api/v1/alerts?limit=200` with the
alerts window full. `?limit=50` is 9.6 KB gzipped. The 15 MB budget is about 460 full calls a day.

The first draft's caps (10,000 events, 50,000 messages, 30 MB of REST a day) measured 4.09 GB
out of Render, which would leave MedTrack, on the same workspace, under 1 GB; the caps were
lowered in commit 5. The REST budget is a global daily count of response bytes after
compression, kept in memory, flushed to Redis every 30 s and reset at 00:00 UTC; past it every
REST path except `/health` and `/ready` answers 429 (ADR-016 D10). It exists because the
WebSocket caps don't cover REST.

**Still open before this ADR is Accepted:** Render's 5 GB is per workspace and MedTrack shares it.
The 2.24 GB above fits only if MedTrack uses under about 2 GB a month with margin. Kola's Render
billing numbers (this month's free hours, outbound bandwidth, and whether a payment method is
on file) decide it; if they don't leave room, the caps come down again first.

**Decision:**

- **D1. One Render free web service runs everything server-side:** `python -m fraudsvc.demo`
  runs the API, the scorer and the producer in one process. Render has no free worker, and
  three web services would triple the share of the 750 workspace hours. Region: Frankfurt,
  with the Redis Cloud database in AWS `eu-central-1` if the free plan offers it there. A
  worker thread that dies does **not** take the process down by itself (a thread's exception
  leaves `/health` answering 200), so the demo process watches its threads and exits non-zero
  if one ends unexpectedly; the rules for that, the lease wait during a deploy overlap and the
  shutdown order are in the commit 4 addendum.
- **D2. The service sleeps when nobody watches.** A browser can't send protocol pings, so the
  dashboard sends `{"type":"hb"}` every 60 s, which keeps the service awake while a tab is
  open. The first visitor after a quiet spell waits about a minute; the page says the demo is
  waking up and retries the socket with exponential backoff (1, 2, 4, 8 s, capped at 30 s). A
  tab costs hours only while it is connected: when a daily cap is reached (D3) every viewer is
  disconnected, so a forgotten tab can't keep the service awake all day.
- **D3. The producer runs only while someone watches, under two daily caps:** at most 5,000
  events a UTC day (1 h 23 min of viewing at 1 a second) and at most 30,000 messages a day to
  viewers, snapshot events included, counted in Redis so a restart doesn't reset them. At
  either cap the server sends `{"type":"limit"}` to every viewer and closes; until the next UTC
  day a new viewer gets the snapshot and is closed, and the client does not reconnect after
  `limit`. At most 20 viewers at once. The socket carries a slim event without `features` and
  the version fields. What the producer publishes, from where, and across restarts (the demo
  timeline) is in the commit 4 addendum.
- **D4. Angular SSR runs on Vercel Hobby,** as a separate project; the browser opens the
  WebSocket straight to the Render service. Vercel's SSR matrix doesn't list Angular, so step
  8b starts with a spike that deploys the scaffolded `@angular/ssr` app and confirms a
  server-rendered response. If it fails, the landing and summary routes are prerendered
  instead, and the article says so. SSR never calls the API during a render.
  **Changed 24 Dec 2026 (step 8b plan, decision A, approved by Kola and Chat 2):** the server
  render fetches `/api/v1/stats` and `/api/v1/model` only, with a 1.5 s timeout and no retry,
  and passes them to the browser through `TransferState`. Alerts are never fetched on the
  server. A timeout, 429 or 5xx renders the page without numbers and is cached for 30 s only.
  The spike (step 8b-1) passed: `@angular/ssr` renders on Vercel Hobby through a Node function
  wrapper, with `/` routed to the function before the filesystem.
- **D5. No CIDR rule, recorded as protecting nothing.** Render's outbound ranges are shared by
  every Render service in the region, and Redis's own CIDR page says the free plan doesn't
  support it. ADR-014 D4's other mitigations stand.
- **D6. CORS and origins.** REST: `CORSMiddleware` with the exact list in
  `FRAUDSVC_ALLOWED_ORIGINS` (the Vercel production domain; in development, also
  `http://localhost:4200` in the same variable), `GET` only, no credentials, no wildcard. The
  WebSocket endpoint checks `Origin` against the same list before accepting, so a wrong
  origin gets HTTP 403. `Origin` stops other websites from embedding the feed, not scripts,
  which can send any header; the viewer and message caps cover scripts. No cookies or auth,
  so no CSRF surface.
- **D7. Keeping the free database alive.** A scheduled GitHub Actions workflow (weekly, plus
  `workflow_dispatch`) calls the public `GET /ready` with `curl` retries for up to about 3
  minutes, to ride out the cold start. `/ready` does `SET` with a short TTL, since only read
  and write commands reset Redis's 14-day timer. No secret is needed (ADR-014 D3 stands). In a
  public repository GitHub disables scheduled workflows after 60 days without activity, so the
  keepalive stops once the project goes quiet, and the database is deleted about 14 days
  later. The README carries the recovery: create a database, set `REDIS_URL` on Render, and
  the app seeds itself on start.

**Options considered:**

| Option | Verdict |
|---|---|
| Render free web service, all in one process | Chosen (D1) |
| Three Render free web services | Rejected: three times the hours |
| Render background worker for the scorer | Rejected: no free instance type |
| Angular SSR on a second Render free web service | Rejected: a second cold start of about a minute, and more of the shared hours |
| Angular SSR on Vercel Hobby | Chosen, behind the 8b spike (D4) |
| Render Key Value instead of Redis Cloud | Rejected: one free instance per workspace, already used by MedTrack (ADR-014) |
| Producer at 1 a second around the clock | Rejected: 13.7 GB a month of Redis traffic and about 9 GB from Render, each against a 5 GB limit |
| 20,000 events a day and 50 viewers (first draft) | Rejected in review: Render's own 5 GB outbound limit was missed (mistakes row 23) |
| 10,000 events, 50,000 messages and 30 MB of REST a day (4a) | Lowered in commit 5: measured at 4.09 GB a month out of Render |

**Traded away:** the first visitor after a quiet spell waits about a minute. Scoring runs only
while someone watches, so there is no history from quiet periods. One process shares 0.1 CPU
and 512 MB among the API, the scorer and the producer; sandbox scoring is 14.2 ms of CPU per
event, about 14% of a 0.1 CPU quota at 1 a second, to be checked on the real instance in 8c.
MedTrack shares the 750 hours and the 5 GB outbound on the same workspace, and going over the
outbound limit with no card would stop MedTrack too.

**What breaks if changed:** removing the heartbeat lets Render spin the service down under an
open dashboard. Removing the viewer gate or the caps passes a 5 GB limit within days and can
stop every service on the workspace. Letting SSR call the API makes page loads hang for a
minute. A wildcard origin lets any site embed the live feed. Moving real data here still needs
TLS (ADR-014).

**Sources, read 24 Dec 2026:** render.com/docs/free; render.com/changelog (free web services
and WebSocket messages, 24 Feb 2026); render.com/docs/websocket; render.com/docs/outbound-bandwidth;
render.com/docs/compute-plans; render.com/docs/outbound-ip-addresses; render.com/docs/key-value;
redis.io Redis Cloud "Essentials plans", "Configure CIDR allow list" and "TLS"; Redis support
article 33138489404818 (inactivity); docs.github.com "Disabling and enabling a workflow";
vercel.com/docs/plans/hobby; vercel.com/docs/frameworks/more-frameworks.

### ADR-015 Amendment 1: the demo opens at 08:00 UTC (step 8c-2, 24 Dec 2026)

**Problem solved:** the demo published from day 14 at 00:00 UTC, so the first visitor after a
deploy, and after every loop (ADR-016 D11), saw night-time traffic first. Kola chose 08:00.

**Decision:** `build_timeline` cuts at day 14, 08:00 UTC on the simulated clock the dashboard
shows (09:00 at the accounts' home time in Lagos). Day 14 from 00:00 to 07:59 moves into the
warm-up, which is replayed into the seeded state and never published.

**Measured** with `scripts/measure_start.py` (the scorer's own features, rules and model, on seed
44's timeline):

| | Start 00:00 | Start 08:00 |
|---|---|---|
| Warm-up events / published | 9,711 / 32,107 | 9,833 / 31,985 |
| First simulated hour | 19 events, 11 flagged (57.9%), all one card-testing burst (R001 7, R003 4) | 42 events, 0 flagged |
| First 1,000 events | 28 flagged (2.80%) | 16 flagged (1.60%) |
| First flagged event | event 5 | event 141 (about 2 min 20 s at 1 a second) |

The old start opened on a fraud burst, so the first visitor saw more than half the events flagged,
which misrepresents a 1.4% offline alert rate. The new start opens on ordinary daytime traffic, and
the first flag arrives about two minutes in. The start only matters after a deploy or a loop: the
producer's cursor carries on across sleeps.

### ADR-015 Amendment 2: the deploy files (step 8c-3, 24 Dec 2026)

From Chat 2's 8c plan review, changes 1 to 4, plus one setting found in `Settings`:
- **Two lock files.** `requirements.lock` is runtime only (29 packages); `requirements-dev.lock`
  adds iniconfig, packaging, pluggy, Pygments, pytest and ruff at the same versions. Render
  installs the first; CI and the laptop install the second (the laptop's venv already has it all).
  A test keeps the two in step. Checked in a fresh venv with only the runtime file: `pip check`
  clean, all 41 modules import, `train_model.py` trains (78 s, 352 MB peak) and `check_model.py`
  passes, and `python -m fraudsvc.demo` with `render.yaml`'s variables listens on 0.0.0.0 and
  answers `/health` and `/ready` 200 against a local Redis.
- **`render.yaml`:**
  - one free web service, Frankfurt, one instance;
  - `autoDeployTrigger: checksPass`, so a new `main` commit deploys only after its GitHub checks
    pass;
  - the build trains the model and fails unless the threshold is 0.573152593859;
  - `healthCheckPath: /health`;
  - `PYTHON_VERSION` 3.13.18, CI's patch version;
  - `FRAUDSVC_HOST=0.0.0.0`;
  - `FRAUDSVC_ALLOW_REMOTE_REDIS=1`, since `Settings` refuses a Redis on another machine without
    it and the service would exit with status 2. The service needs it because Redis Cloud is
    remote by design. It is the service's switch only: the test suite's guard is the separate
    `FRAUDSVC_ALLOW_REMOTE_REDIS_TESTS`, which stays off everywhere, and a test checks that the
    service's switch alone still stops a pytest session pointed at a remote Redis;
  - `FRAUDSVC_ALLOWED_ORIGINS` set to the Vercel production origin;
  - `REDIS_URL` with `sync: false`, so Render asks Kola for it and it never sits in the repo.
- **The Redis URL never comes back out.** `Settings.redis_url` is left out of `repr`. A test
  starts `fraudsvc.demo` and `fraudsvc.api` with a password in the URL and an unreachable Redis,
  reads the API's `/health`, `/ready` and `/api/v1/stats`, and finds the password in none of the
  output or responses, though redis-py's connection error is there. Mutants: logging the URL at
  start, and putting `redis_url` back in `repr`, each fail it.
- **Keep-alive (D7):** `.github/workflows/keepalive.yml`, weekly and manual, calls `/ready` with
  retries for about 3 minutes. The address comes from the repository variable `DEMO_URL`, a
  public address rather than a secret; unset, the job does nothing. No secrets, no checkout, no
  third-party actions, and no token permissions.

### ADR-015 Amendment 3: the live deploy (step 8c-4, 25 Dec 2026)

Moved here from Amendment 2, which covers the deploy files only (Chat 2's 8c-4 reviews asked
whether the two were one amendment). What was created on the deploy day, and the settings that
live outside the repo:
- **Redis Cloud Free:** database `fraudsvc-demo`, AWS `eu-central-1` (Frankfurt, the Render
  region), 30 MB, 100 ops/sec, 30 connections, $0, no card. Eviction set to `noeviction` (the
  default was `volatile-lru`, which drops keys that have a TTL, and the truth and dedup keys do),
  so a full database refuses writes rather than losing state quietly. Version 8.8, the newest
  offered; CI tests against both 7.0.15 and 8.8.6 from step 8c-4 (Correction below). No TLS: Redis's
  documentation says "TLS is not available for Free Redis Cloud Essentials plans" (read 25 Dec), so
  ADR-014 D4's no-TLS trade-off and its mitigations stand. Kola typed the URL into Render's form
  only.
- **Render:** Blueprint `fraudsvc`, service `fraudsvc-api`, free, Frankfurt,
  `https://fraudsvc-api.onrender.com`. First deploy of `8e3011e`: 2 min 52 s from start to live,
  model training and `check_model.py` included. Seeding took 52.3 s (300 accounts, 9,833 warm-up
  events, 2,580 commands). The logs name the database host and port, never the password.
- **`FRAUDSVC_API_URL` on Vercel is set for Production only** (Chat 2's 8c-3 review). Previews keep
  the localhost default of ADR-017 D20, so a preview never sends visitors' browsers to the live
  demo, and the API's allowed origins stay the one production origin.
- **A redeploy to pick up an environment variable skips itself:** ADR-017 D8's ignored build step
  sees no change under `web/` and cancels it. The fix used on the deploy day: clear the ignored
  build step, redeploy, then set it back to the same command.
- **Render redeployed once by itself** when that Vercel production deploy finished (trigger
  `new_commit`, same commit), probably because Vercel's GitHub check made `checksPass` fire again.
  It cost one restart and no seeding (Correction below). Watched on the next commit, `f68e8f1`:
  Vercel's status landed at 13:00:47 UTC, CI finished at 13:02:20, and Render deployed once, at
  13:02:22. The second deploy happens only when a Vercel check lands after Render has deployed the
  commit, which a normal merge doesn't do (on `8e3011e` it was the manual redeploy above). So
  `checksPass` stays; if a normal merge ever deploys twice, switch to `commit`. The restart after
  `f68e8f1` also seeded nothing, and `/ready` reported the scorer ready.
- **Correction (25 Dec, from Chat 2's review of this amendment):** the first version said TLS
  "waits for its own commit" and that the self-redeploy cost "one seeding". Both were guesses, and
  both were wrong. The free plan has no TLS at all. The logs show one seeding only, at 12:24:42 UTC
  by the first instance; the second instance, started at 12:35:35, found `demo:cursor` and resumed
  without a log line. It now logs "resuming at cursor N, pass P: state kept, no seeding", and the
  restart test checks that line and the absence of a seeding. CI's Redis image now also runs the
  demo host's version, 8.8.6, beside 7.0.15.
- **Correction 2 (25 Dec, Chat 2's review of the first measurements):** this ADR assumed a 0.1
  CPU limit, from Render's compute plans page. Render's own metrics for `fraudsvc-api` report
  `cpu_limit` 0.15 for every 5-minute point from 13:55 to 14:25 UTC on 25 Dec (instances `l7dzw`
  and `4wdtp`). The 0.1 figures in the source table and the step 8a estimates were the page's, not
  the instance's. The live scorer logs its thread's CPU time next to wall time for the model and
  the write, so throttling under that quota can be shown rather than assumed.

### ADR-015 Amendment 4: measured on the live demo (step 8c-4, 25 Dec 2026)

All times UTC, 25 Dec 2026. "p50/p95" are the scorer's log lines, over 100 scored events each.
The dashboard's tile is a different measure: median and p99 of `score_latency_ms` (reads, rules
and model, not the write) over its last 20 to 50 events. Each number names its source; a number
with no source wasn't measured.

| Measure | Value | Source |
|---|---|---|
| Redis read step (decode, WATCH, lease GET, dedupe EXISTS, profile and state reads) | p50 4.4 to 6.4 ms, p95 7.1 to 11.3 ms | scorer log, all 18 windows, 14:12:17 to 15:38:43 |
| Features and rules | 0.1 / 0.1 ms | all 18 windows |
| Model, wall time | p50 15.9 to 101.0 ms, p95 54.8 to 110.5 ms | all 18 windows |
| Model, scorer thread CPU | p50 15.5 to 17.9 ms, p95 21.0 to 22.8 ms | scorer log, the 8 windows since `8bf201b`, 15:13:18 to 15:38:43 |
| Write (`EXEC` and its round trip), wall time | p50 1.3 to 2.1 ms, p95 3.5 to 84.3 ms | all 18 windows |
| Write, scorer thread CPU | p50 0.5 ms, p95 0.6 to 0.7 ms | the 8 windows since `8bf201b` |
| Dashboard tile | median 20.5 to 107.2 ms, p99 108.2 to 198.7 ms | Kola's screenshots 14:20 and 14:58; my browser 15:30 to 15:38 |
| CPU, whole process | 1-minute peaks 0.0117 to 0.0263 cores while watched, 0.0020 to 0.0031 at rest; 5-minute averages 0.0055 to 0.0205; limit 0.15 | Render metrics, 14:15 to 14:25 and 15:25 to 15:39 |
| Memory, whole process | 225 to 231 MB steady, 258.6 MB just after a start; limit 512 MB | Render metrics, instances `l7dzw`, `4wdtp`, `fjk9l` |
| Outbound bandwidth | 1.55 MB (12:00 hour: first deploy and first visits), 0.47 MB (13:00), 0.40 MB (14:00 hour, watched about 14:10 to 14:28) | Render metrics, hourly buckets |
| Redis operations | about 31 to 33 a second watched, about 1.2 at rest; hour average 6.99, max 33.33 | Redis Cloud graphs, 13:33 to 14:33 (Kola's screenshots) |
| Redis memory and keys | 4.21 MB of 30 MB; 2.82K keys, from about 2.1K before watching | same graphs |
| Redis connections | 4 at rest, 5 while watched, of 30 | same graphs |
| Redis evictions | 0 | same graphs |
| Redis server-side latency | average 0.06 ms, max 0.18 ms | same graphs |
| Redis network | in 141 B/s at rest, peaks about 3.8 KB/s; out peaks about 3.2 KB/s | same graphs |
| Render deploy, start to live | 2 min 30 s to 2 min 52 s over six deploys (`8e3011e`, `f68e8f1`, `5e9cb40`, `5ab0378`, `5bf64fa`, `8bf201b`) | Render deploy records |
| Start command to Uvicorn up | 40 to 41 s | Render logs, `5ab0378` (14:06:36 to 14:07:17) and `8bf201b` (15:09:22 to 15:10:02) |
| Restart resumes without seeding | logged 13:47:49 (cursor 130), 14:07:17 (cursor 130), 15:10:04 (cursor 1203); the only seeding was 12:24:42 | Render logs |
| Wake from Render's sleep | one seen: the idle instance `fjk9l` logged `Shutting down` at 16:06:28, 15 minutes after its last request (15:51); a new instance `dj4vg` ran its start command at 16:11:25 and Uvicorn was up at 16:12:05 (40 s). The time from the waking request to the start command isn't in the logs | Render logs |

**Against the estimates:**
- Redis operations: 31 to 33 a second watched against 31.24 commands per event at about one event a
  second (step 8a); about 1.2 at rest against 1.13 to 1.17 (step 8a). Inbound traffic at rest,
  141 B/s against 129 B/s. Memory 4.21 MB against the 13.05 MiB estimate for 2,000 accounts with
  full streams (the demo has 300 accounts and its streams weren't full yet). The key count grows
  while watched, consistent with one dedupe key (1 h TTL) and one truth hash (24 h TTL) per event;
  not checked key by key.
- Outbound: 0.40 MB in the 14:00 hour, close to about 650 events at 620 B per WebSocket message.

**Why the model step takes up to 100 ms.** On Render's free instance (0.15 CPU), the model step
needs about 16 to 18 ms of CPU (p50, the scorer thread's own CPU time) but often takes about 100 ms
of wall time: p50 from 15.9 ms (15:33:43) to 101.0 ms (15:30:23 and 15:38:43), p95 103 to 110 ms in
seven of the eight windows since `8bf201b`. The difference is the thread waiting, not computing
(proven by the two columns). The write shows the same pattern: 0.5 ms of CPU, p95 wall often 81 to
84 ms. Why it waits is not proven; two candidates:
1. **CPU throttling on the 0.15 CPU instance (most consistent).** The jumps of about 85 to 90 ms
   are close to the rest of a 100 ms scheduling period, and total process CPU stays low on average
   (0.012 to 0.026 cores), as short bursts held back inside each period would give. One wrinkle: a
   strict 15 ms per 100 ms quota could never finish a 16 to 17 ms call in one period, yet in some
   windows half the calls did (p50 wall equal to CPU). So Render's limit is probably not a plain
   quota and allows some bursting; the exact mechanics aren't visible on the free plan.
2. **Python's GIL (less likely).** The API and producer threads could hold the interpreter lock
   while the scorer waits, but hand-offs come about every 5 ms and those threads use little CPU, so
   they can't account for regular jumps of 85 to 90 ms.

Scoring one row is expected to run in the calling thread (default `n_jobs`); not separately
verified on the live box. At 1 to 1.5 events a second this costs nothing visible. A paid instance
with more CPU should remove it (not tested). Earlier readings (59.8 ms median at 12:35, about 95 ms
in the 14:12 to 14:17 windows) fit the same pattern; the model code was the same for both.

**Decision: the model stays as it is.** Fewer trees would change the threshold and the ADR-013
results. At the demo's 1 to 1.5 events a second, up to about 100 ms per step is fine: a step's own
work costs at most about 35 ms (model CPU p95 22.8 ms, plus the read step's wall p95 11.3 ms, the
rules and the write's CPU), against the 150 ms of CPU a second the quota allows: room for about four
events a second before other threads take their share (arithmetic from the table, not a load test).

## ADR-016: API surface, the `txn.scored` reader and WebSocket fan-out

**Status:** Accepted, 24 Dec 2026 (Chat 2 review of the step 8a plan). The WebSocket parts land
in step 8a commit 4, after its addendum.

**Problem solved:** the dashboard (ADR-004) needs recent alerts, summary numbers, the model's
details and a live feed, from a pipeline that runs on a 100 ops/sec, 5 GB Redis tier. The API
must not let Redis traffic grow with the number of viewers, and must never touch ground truth
(ADR-012).

**Decision:**

- **D1. Endpoints:** `GET /health` (liveness, no Redis); `GET /ready` (200 when Redis answers
  and the `scorers` group exists, else 503, cached 5 s; it also does the keepalive `SET` of
  ADR-015 D7, so the API writes to Redis for that and for the demo switch, nothing else);
  `GET /api/v1/alerts?limit=50`; `GET /api/v1/stats`; `GET /api/v1/model`; `WS /ws/events`;
  FastAPI's `/docs` and `/openapi.json`. Every body is a pydantic model, versioned under
  `/api/v1`.
- **D2. One reader per process, REST from memory.** An asyncio task reads `txn.scored` with
  plain `XREAD BLOCK 2000` (never the scorers' group). At start it backfills the whole stream
  (at most `MAXLEN_SCORED`, 2,000 entries) with `XREVRANGE`, then reads live from the last ID
  it loaded; an empty stream starts from `0-0`, never `$`. Two windows: the newest 500 events,
  and the newest 200 flagged events (about 1.5% of events are flagged, so a 500-event window
  holds only 7 or 8 alerts). REST answers from these windows, so viewers cost no Redis
  commands.
- **D3. Validate before serving.** Every entry passes `ScoredEvent.model_validate` before it
  enters a window; an invalid one is logged by stream ID, counted in `invalid_scored` and
  skipped (ADR-014 D4).
- **D4. Possible loss is detected from the stream's head, not from ID sequence.** Stream IDs
  are timestamps, so there is no "expected next" ID, and `max-deleted-entry-id` stays `0-0`
  after a trim on 7.0.15. After an error or a stall, the reader reads the stream's first entry;
  if its ID is newer than the last ID the reader saw, entries may have been trimmed past it,
  and `scored_gaps` goes up by 1.
- **D5. Errors:** a Redis error backs off 0.5, 1, 2, then 5 s capped; `/ready` is 503 while the
  reader is down, and the windows keep serving what they hold.
- **D6. The model card** comes from the loaded model (version, threshold, trees) and a small
  committed JSON of the ADR-013 offline metrics carrying the threshold `0.573152593859`; the
  API refuses to serve the metrics if the loaded threshold differs. The API never imports
  `fraudsvc.evaluation`, which imports the truth module.
- **D7. WebSocket (commit 4):** snapshot then live, each message with its stream ID; the
  snapshot is taken and the viewer's queue registered with no `await` between them; a slim
  event model without `features` and the version fields; one bounded queue per viewer, and a
  full queue removes the viewer from the reader's set and signals that viewer's own task,
  which closes with a short timeout and then cancels (a stuck client may see 1006, so no close
  code is promised); at most 20 viewers, the 21st accepted then closed with 1013; a wrong
  origin refused before accepting (HTTP 403); uvicorn `ws_max_size=1024` (oversize closes with
  1009), `ws_ping_interval=30`, `ws_ping_timeout=10`; the client's `{"type":"hb"}` read and
  ignored; the caps and `limit` message of ADR-015 D3.
  **Changed 24 Dec 2026 (step 8b plan review, change 1, Kola's decision):** the snapshot is
  the newest 20 events, not 50. Every snapshot event counts toward the daily message cap
  (ADR-015 D3), so a snapshot of 50 allowed at most 600 page views a day and 20 allows about
  1,500. The dashboard's feed starts with 20 and fills to 50 from live events; its alerts
  panel takes its 50 from REST.
- **D8. No ground-truth labels** in the API or the dashboard. The dashboard shows scores, flags
  and rule hits, and the offline metrics as a static model card. A live evaluation view would
  need its own ADR.
- **D10. REST is gzipped and has a daily byte budget** (step 8a commit 4a, Chat 2's review of
  the addendum): `GZipMiddleware` for responses over 500 bytes, and a global budget of 15 MB a
  UTC day (30 MB in 4a, lowered in commit 5) counted after compression (ADR-015's budget table). Middleware order, innermost
  first: gzip, the budget, then CORS, so a 429 still carries the CORS header. Per-IP limits
  behind Render's proxy depend on `X-Forwarded-For` and wait until the demo is actually abused.
- **D11. The demo's pass number** (step 8a commit 4b, Chat 2's addendum review, 3B). At the end
  of the timeline the demo starts again from day 14, so simulated time jumps back about seven
  weeks and the same `txn_id`s come round again. The producer puts `pass` on every txn.raw
  entry, the scorer copies it to the txn.scored entry, and the reader clears both windows when
  it changes. `/api/v1/stats` reports `pass` and `simulated_time: true`, and every WebSocket
  message carries `pass`, so the dashboard can show "replay 2" and never mixes two passes.
- **D9. Tests use a real server:** uvicorn started in a thread on a free port, `urllib.request`
  for REST and `websockets.sync.client` for the socket. No `httpx`, so no new dependency on the
  laptop. Slow-viewer tests use a fake sender, since a real local socket buffers thousands of
  messages before a queue fills.

**Traded away:** the windows reset on restart and are refilled from the stream, so `stats`
covers at most the 2,000 entries `txn.scored` keeps. Labels would make a more striking
dashboard; leaving them out keeps the claim that the scorer can't see the answers easy to
check.

**What breaks if changed:** REST that reads Redis per request makes Redis traffic grow with
viewers. Starting the reader at `$` after the backfill can lose the entries in between. An
`await` between the snapshot and registering the queue can lose an event. A reader that waits
on a viewer lets one stuck browser stall every other viewer. Importing `fraudsvc.evaluation`
into the API puts the truth module on the serving path.

### ADR-014 Amendment 5: the demo's seeding, the one exception to one writer (24 Dec 2026)

**Problem solved:** the hosted demo publishes from day 14 of its timeline (Chat 2, addendum
2A), so the 300 accounts need days 0 to 13 of history before the first visitor arrives, and
again at every loop. Writing that history through the scorer's step would take about 98,000
commands, half an hour at the tier's 100 ops/sec.

**Decision:**
- Seeding replays the warm-up events through `RedisStateStore`'s own code against an
  in-memory stand-in (`demo/memory_redis.py`), then writes only each account's final keys:
  about 2,600 commands for 300 accounts. A test checks the keys are byte for byte what
  `record()` writes. **Why not write `AccountState` directly** (the addendum's first plan): the
  in-memory state keeps `(ts, amount)` pairs, but the `txns` members in Redis are
  `txn_id:amount`, so its bytes could never match; running the same `_stage` code against the
  stand-in is what makes parity possible. The parity test (`tests/test_demo_seed.py`, marked
  `redis`, so CI enforces it) is the guard that keeps the stand-in's eight commands honest.
- **It is the one writer of account state besides the scorer's step,** and it runs in the
  scorer's own thread: after the lease is acquired, before the scorer's loop polls, and at the
  loop after a backlog of 0. Every batch is fenced (WATCH the lease, check the token, MULTI,
  EXEC), and the lease is renewed inline between batches, never from another thread.
- **Paced to at most 60 commands in any one-second window** (D5), with batches of at most 60
  commands (Chat 2, 3A). A burst is not free because it is pipelined: every command counts
  against the 100 ops/sec. 300 accounts seed in about 45 s; measured 43.2 s in the sandbox.
- The cursor is set last, so a crash before it leaves no cursor and the next start seeds
  again. Seeding first clears `acct:*`, `dedupe:*` and `fail:*` under the prefix with `SCAN`,
  never `KEYS`, paced the same way. The dedupe marks matter because the next pass reuses
  every `txn_id`.

**Traded away:** a second code path writes account state, though it runs the same `_stage`
code and is held to byte-for-byte parity. The first start and every loop take about 45 s with
nothing published.

**What breaks if changed:** seeding outside the lease, or while the scorer polls, gives two
writers. Unpaced seeding sends about 2,600 commands in a burst against a 100 ops/sec tier.
Setting the cursor before the state lets a crash leave a cursor over missing accounts. Keeping
the dedupe marks at the loop drops the whole next pass as duplicates.

### ADR-014 Amendment 6: the demo measured, the maximum rate and the caps (24 Dec 2026)

Measured with `scripts/measure_demo.py` on the sandbox's Redis 7.0.15, with the trained
200-tree model and the demo timeline (300 accounts, 9,711 warm-up and 32,107 live events):

| Measure | Value |
|---|---|
| Seeding | 2,611 commands in 43.0 s (60.7 a second, paced); 0.69 MB to Redis, 0.04 MB back |
| Idle, nobody watching (scorer loop, producer polling every 5 s) | 1.13 commands a second; 129 B/s to Redis, 67 B/s back |
| Per published event, demo producer and scorer | 31.24 commands; 4,711 B to Redis, 2,142 B back |
| API with 10 viewers and 1 event a second | 1.33 commands a second; about 129 B/s to Redis, 303 B/s back |
| WebSocket | 620 B per event message; 27.8 KB per snapshot of 50 |
| REST, gzipped | alerts 3,424 B (31,504 plain); stats 298 B; model 596 B; `/openapi.json` 2,474 B; `/docs` 536 B |
| Scoring time | 11.7 ms in the sandbox, so about 117 ms at Render's 0.1 CPU: about 9 events a second by CPU |

Per event is 4 commands more than Amendment 4's 27.27: the demo producer's cursor `SET`, the
daily count's `INCR` and `EXPIRE`, and the `pass` field. The producer checks `demo:active` once
every 5 s, not on every event; checking it on every event, and every second while idle, cost 1
command a second more.

**Decisions:**
- **Maximum rate 1.5 events a second,** replacing the provisional 2: 60 ops/sec, less 1.13 idle
  and 1.33 for the API, divided by 31.24, gives 1.84; 1.5 keeps a margin. The default stays 1 a
  second. CPU allows about 9.
- **Caps lowered** to 5,000 events, 30,000 viewer messages and 15 MB of REST a UTC day, so the
  worst month is 2.38 GB out of Render and 2.66 GB through Redis Cloud (corrected below to 2.24
  and 2.15 GB; ADR-015's budget table).
- **The producer polls `demo:active` and the daily cap every 5 s** while it can't publish, so
  the first event after a quiet spell can take up to 5 s.

**Traded away:** half the daily viewing time of the first caps (about 1 h 23 min of events at 1 a
second), to leave room for MedTrack on the same Render workspace.

**What breaks if changed:** a rate over 1.5 a second, or a new idle loop, can pass the 60
ops/sec ceiling; caps raised without Kola's Render usage can stop every service on the
workspace for the rest of the month.

**Correction (step 8a follow-up, Chat 2's review of commit 5).** Units throughout are decimal GB
(10^9 bytes), not the MiB of Amendment 4. Two figures changed:
- **The API's Redis traffic was split wrongly.** Commit 5 measured one XADD's cost while the API's
  reader was already running, so the reader's receiving that event was subtracted as if it were
  the script's. Measured before the API starts, and with a quiet window (viewers, no events) taken
  separately: the API costs 73 B/s to Redis and 108 B/s back while awake, and each event adds 78 B
  to Redis and 854 B back as the reader receives it. Commit 5 multiplied its per-second figure over
  the whole month instead. The month is now 2.24 GB out of Render (was 2.38) and 2.15 GB through
  Redis Cloud (was 2.66).
- **REST sizes were taken with 36 alerts held,** so `?limit=50` and `?limit=200` were the same
  response. With the window full: 9.6 KB and 32.6 KB gzipped. `limit` was always applied; a test
  now proves it with 250 alerts.

The idle cost (1.13 to 1.17 commands a second across runs), the per-event cost (31.24
commands) and the maximum rate (1.84, capped at 1.5) are unchanged. Scoring time varies between runs in the sandbox, from 11.7 to
20.5 ms, so CPU allows about 5 to 9 events a second at 0.1 CPU: still well over 1.5.

## ADR-017: The Angular SSR dashboard on Vercel

**Status:** Accepted, 25 Dec 2026, after the step 8c-4 screenshot and console check: production
is public at `fraudsvc-dashboard.vercel.app` and streams the live demo (ADR-015 Amendments 3 and
4). Proposed 24 Dec 2026 with step 8b-4; D22 and D23 came from the live deploy.

**Problem solved:** ADR-004 picked Angular with SSR and ADR-015 D4 put it on Vercel Hobby. The
plan left open how the server render talks to a free API that sleeps, how long Vercel's CDN may
keep a page, how the live socket behaves when it can't connect, how a forgotten tab is stopped
from spending the day's caps, and which headers protect a page that shows text from the API.

**Decision:**

- **D1. Server render fetches two things, quickly** (decision A, ADR-015 D4 note). The server asks
  only for `/api/v1/stats` and `/api/v1/model`, with a 1.5 s timeout, and hands both to the
  browser through Angular's HTTP transfer cache. Alerts are fetched in the browser only (50), and
  the socket opens in the browser only.
- **D2. Cache times on Vercel's CDN.**

  | Page | `Cache-Control` |
  |---|---|
  | Normal render | `public, s-maxage=300, stale-while-revalidate=600` |
  | Degraded render: the server's stats or model fetch timed out, or got a 429 or 5xx | `public, s-maxage=30` |
  | Hashed JS and CSS (`main-`, `chunk-`, `polyfills-`, `styles-` plus 8 characters) | `public, max-age=31536000, immutable` |

  The normal value comes from the server route config; the dashboard lowers it through Angular's
  `RESPONSE_INIT` when a server fetch didn't return data. A "waking" or "paused until 00:00 UTC"
  page is then never served to everyone for 15 minutes, or past midnight.
- **D3. Security headers** on every rendered page, set in `server.ts`:
  - `Content-Security-Policy`: `default-src 'self'`; `script-src 'self'` plus the SHA-256 hash of
    each inline script in that render; `style-src 'self' 'unsafe-inline'` (Angular's component
    styles are inline); `img-src 'self' data:`; `connect-src 'self'` plus the API's http(s) and
    ws(s) origins, from `FRAUDSVC_API_URL`; `frame-ancestors 'none'`; `base-uri 'self'`;
    `form-action 'self'`; `object-src 'none'`.
  - `X-Content-Type-Options: nosniff` (also on the hashed files) and `Referrer-Policy:
    strict-origin-when-cross-origin`.
  - No `X-Powered-By`, and no runtime version on the page (spike review, item 4).
  - Hashes, not a nonce. A nonce works only if it is new for every response, so an attacker
    can't learn it in advance. Vercel's CDN caches the page together with its headers for up to
    15 minutes (D2), so every viewer in that time gets the same nonce, and anyone can read it from
    one fetch and use it in an injected script. A hash names the exact script, so a cached page and
    its cached header stay in step and nothing reusable is exposed. Angular's `autoCsp` was tried first; Angular 22.3 refuses it with
    SSR ("Cannot set both SSR and auto-CSP at the same time"), so `server.ts` hashes the scripts
    itself. The transfer-state block is `type="application/json"`, which isn't run, so it needs no
    hash.
  - **`'unsafe-inline'` for styles is a known, reasoned exception** (Chat 2, 8b-4 review). Angular
    puts component styles in `<style>` elements. Inline styles are dangerous when injected markup
    can reach the page; here Angular's escaping and CI's raw-HTML check keep it out. Scripts, the
    real risk, stay strict.
  - **HSTS comes from Vercel.** Checked 24 Dec on the project's `vercel.app` production deployment
    (`dpl_GWwB8yV6RuYHfgYeKM4cWanZmKMW`) and its previews: `strict-transport-security:
    max-age=63072000; includeSubDomains; preload`. `server.ts` doesn't set it, so a local run
    over plain http doesn't pin the browser to https.
- **D4. Proxy headers.** Angular trusts only `x-forwarded-proto` and `x-forwarded-host`, which
  Vercel's edge sets. `allowedHosts` is `localhost` and `*.vercel.app` until step 8c narrows it to
  the project's own host.
- **D5. How the socket closes** (correcting the 8b plan's table, 2.4):

  | What happens | What the page says | Reconnects? |
  |---|---|---|
  | `{"type":"limit"}` | demo limit reached, starts again at 00:00 UTC | Never |
  | Close 1013 (20 viewers) | the demo is full, with Try again | Only when pressed |
  | Drop, no answer, or a refused origin (403) | the waking line | Backoff 1, 2, 4, 8, 16, 30 s for up to 2 minutes, then Try again |

  The browser's WebSocket API doesn't expose the handshake's status, so a 403 looks like a
  sleeping server. Nine handshakes over 2 minutes from one tab is harmless, and the server still
  enforces and tests the 403.
- **D6. Hidden tabs.** After 60 s hidden (Page Visibility API), the page closes the socket
  normally (1000) and says "Paused while this tab is in the background". Visible again, it
  reconnects, except after `limit`. In Chromium on Windows a window fully covered by another
  window also counts as hidden, so the pause can start without switching tabs (seen live on 25 Dec:
  Kola's session paused about 2 minutes in while another window covered the browser).
  - *Problem solved:* a tab left open in the background kept Render awake, spending free hours
    shared with MedTrack, and spent the 5,000-event and 30,000-message caps on nobody.
  - *Traded away:* someone watching the feed in a second window that isn't focused but is visible
    keeps it; someone who switches tabs for over a minute sees one reconnect and a fresh snapshot.
  - *What breaks if changed:* without it, one forgotten tab can use most of a day's demo for
    everyone else before `limit` stops it.
- **D7. Node is pinned to 22.x:** `engines` `>=22.22.3 <23`, `.nvmrc` `22`, the Vercel project's
  Node 22.x, and CI's `check-node.mjs`. Angular 22.3 needs 22.22.3 or later on the 22 line.
- **D8. Builds only when `web/` changed.** Vercel's ignored build step is
  `[ -n "$VERCEL_GIT_PREVIOUS_SHA" ] && git diff --quiet "$VERCEL_GIT_PREVIOUS_SHA" HEAD -- .`.
  It fails safe: a missing previous SHA, or a shallow clone where `git diff` can't find it, exits
  non-zero, which means "build". Seen both ways: `88383ab` changed `web/` and built
  (`dpl_8QhfDZP3RdUsmzsh7gPJJqSvkXeT`); `1d1749c` didn't and was skipped
  (`dpl_EeU3fZYyyrZdVfSdz1zCb2CdgJFf`).
- **D9. Measured in the 8b-1 spike** (function in `fra1`, near the Render API):

  | Measure | Value |
  |---|---|
  | CPU per render | 210 ms cold, 320 ms prewarmed, 56 ms hot |
  | Renders the shared 4 CPU-hours allow, at 320 ms | about 45,000 a month |
  | Renders the CDN allows through, per region | about 288 a day at most (one per 5 minutes) |
  | Peak memory | 199 MB |
  | Build | 19 s |

  The 4 CPU-hours are shared with Kola's other Vercel projects; the CDN cache keeps real use far
  below the limit.

- **D10. Colour contrast** (8b-3 review, item 2). Both themes' tokens live in `web/src/styles.css`,
  and `web/scripts/check-contrast.mjs` checks every pairing the page uses in CI: text 4.5:1, chart
  marks 3:1. It also fails if the dark tokens written for the switch and for the system setting
  drift apart. The chart has no axis; its marks are the dots and the threshold line. The lowest
  ratio for each colour:

  | Colour | Minimum | Light theme | Dark theme |
  |---|---|---|---|
  | `text` | 4.5:1 | 14.99 (on `alert-soft`) | 10.40 (on `info-soft`) |
  | `text-2` (secondary text) | 4.5:1 | 6.32 (on `alert-soft`) | 5.76 (on `info-soft`) |
  | `accent` | 4.5:1 | 4.75 (on `accent-soft`) | 8.00 (on `accent-soft`) |
  | `alert` (flag text, chips) | 4.5:1 | 5.28 (on `alert-soft`) | 5.11 (on `alert-soft`) |
  | `alert` (flagged dots, threshold line) | 3:1 | 5.72 (on the shaded band) | 5.73 (on the shaded band) |
  | `warn` | 4.5:1 | 4.86 (on `warn-soft`) | 7.47 (on `warn-soft`) |
  | `ok` | 4.5:1 | 4.78 (on `ok-soft`) | 7.12 (on `ok-soft`) |
  | `info` | 4.5:1 | 5.72 (on `info-soft`) | 6.83 (on `info-soft`) |
  | `surface` (button text on `accent`) | 4.5:1 | 5.47 | 11.72 |
  | `dot` (chart dots) | 3:1 | 3.49 (on the shaded band) | 4.44 (on the shaded band) |

  Colour is never the only signal: a flagged row carries a "Flagged" chip, and an alert lists its
  rules and model score in words.
- **D11. Screen readers hear a summary, not each row** (8b-3 review, item 1). A polite live region
  says what arrived in the feed at most every 10 s ("12 new events, 2 flagged"), and nothing when
  nothing arrived. It speaks only while the socket is live: while paused, waking or after `limit`
  it says nothing and doesn't save up what arrived. The feed table itself is not a live region. At
  1.5 events a second, a row-by-row announcement would make a screen reader unusable. The detail panel takes focus when it opens and closes with Escape.
- **D12. Amounts in their own currency** (8b-3 review, item 3). `money()` divides by the currency's
  own minor-unit factor, read from `Intl.NumberFormat`, and shows the narrow symbol: `₦1,250.00`,
  `£45.99`, `$1.00`, `€2,500.50`. It was dividing by 100 for every currency, which happened to be
  right for all four the generator uses; a currency without a minor unit is now right too.
- **D13. Light and dark themes** (Kola, 24 Dec). The server renders no theme, so a cached page
  holds no visitor's choice; the CSS follows the system setting. The switch stores the choice in
  `localStorage` (`fraudsvc-theme`), and an inline script in `index.html` applies it before the
  first paint, so a returning visitor sees no flash of the wrong theme. That script is hashed into
  the CSP like the others (D3).
- **D14. The sample-data view, `/sample`.** The dashboard on 1,000 real scored events recorded
  from the local demo (seed 44, 300 accounts, 1.5 a second) with `scripts/record_sample.py`, from
  the demo's 08:00 UTC start (re-recorded in step 8c-2; the first recording had 420 events from
  00:18), played back in the browser at the demo's rate. Playback starts 8 events before the
  first flagged one (event 141, 10:55 simulated time), with the 20 before that as the snapshot, so
  a visitor sees a flag within about 5 s instead of after 90 s; the stats cover the whole
  recording, and the next pass plays it from the start. It is labelled "Sample data" in a banner and in the status
  light, and the live page offers it in the notice while the free server wakes, is full, is done
  for the day, or has given up. It makes no network calls and lives in a lazy chunk (78 KB
  compressed with 1,000 events; 22 KB with 420), so the live page doesn't load it.
  - *Problem solved:* a visitor who arrives while Render sleeps saw only a "waking" line and empty
    panels for up to a minute; and before 8c nobody could see the populated page at all (the
    sandbox has no browser), so the visual review had nothing to look at.
  - *Traded away:* a second route to keep in step with the dashboard, and 177 KB of recorded data
    in the repository, regenerated from the demo rather than edited.
  - *What breaks if changed:* unlabelled, recorded events would pass for live ones.
  - **Conditions (Chat 2, 8b-5 review):** the label can't be dismissed: the banner has no close
    control and stays, with the blue status light and the page title, for the whole visit (a test
    checks it after a full playback pass). `/` is always the live dashboard; `/sample` is reached
    only from the notice's link, the "How it works" page, or directly, never by an automatic
    redirect. The README and the article say what it is. A test fails if the recording's model
    threshold differs from `api/offline_metrics.json` to 12 significant digits, the rule
    `check_model.py` applies to the live model, so a changed model forces a re-recording. In 8c
    the sample is re-recorded from 08:00 simulated time, to open the way the live demo will.
- **D15. The detail panel is a modal dialog** (8b-5 review, item 4): `role="dialog"`,
  `aria-modal="true"`, named by its heading. It takes focus on open, keeps Tab and Shift+Tab
  inside, closes with Escape, the close button or the backdrop, and gives focus back to the
  element that opened it.
- **D16. The theme survives blocked storage** (8b-5 review, item 5). Reading the saved choice in
  the inline script and writing it from the switch are both in `try`/`catch`; with storage
  blocked, the page follows `prefers-color-scheme` and the switch still works for the visit. The
  smoke test runs the inline script against a storage that throws.
- **D18. No transaction shows twice in the feed** (visual review, fix 1). `LiveFeed` and
  `SampleFeed` drop an event whose `txn_id` is already in the feed, so the snapshot-then-live
  boundary of a reconnect can't repeat one. The repeats in the review's full-page captures were the
  capture tool stitching a scrolling page while a new event arrived; the recording holds no
  repeats, and a test plays two full passes without one.
- **D19. Phones get a two-line feed** (visual review, fix 2): below 640 px each event is a grid
  row (time, amount, score and chip on line 1; merchant, channel and city on line 2), with no
  sideways scrolling. The table keeps explicit ARIA table roles, because changing a table's CSS
  display can drop its semantics, and the time button stays the keyboard route to the detail.
- **D17. Component-style budget 10 kB warning, 16 kB error** (Angular's default is 4 and 8). The
  dashboard's own CSS is 7.4 kB because the page uses no UI library: every panel, chip, table and
  the detail panel are styled by hand, which keeps the bundle small overall.
- **D20. Production never falls back to localhost** (step 8c-1, from Kola's console check on 24
  Dec: production with no `FRAUDSVC_API_URL` made 3 fetches and up to about 9 socket attempts to
  `localhost:8000` from every visitor's browser, and said "Waking the demo server" forever).
  `resolveApiUrl` gives "no API" when `VERCEL_ENV` is `production` and the variable is unset or
  blank; previews and development keep the localhost default. With no API: the server render
  makes no fetch, TransferState hands the browser an empty address, `ApiClient` answers without a
  request, `LiveFeed` sets `no-api` and never opens a socket or retries, the CSP's `connect-src`
  is `'self'` only, and the page says "This page can't connect to the demo server right now."
  with the sample-data link, the status light "Offline" and no Try again button. The four tiles
  show a dash, not the loading dots, since nothing is coming (Chat 2's phone check, 25 Dec).
- **D21. Allowed hosts are this deployment's names** (step 8c-1). Angular's `allowedHosts` takes
  only a leading `*.`, so the build listed all of `*.vercel.app`. The build list is now `localhost`
  only, and the server adds `VERCEL_URL`, `VERCEL_BRANCH_URL` and `VERCEL_PROJECT_PRODUCTION_URL`
  at run time (plus `NG_ALLOWED_HOSTS`, if set). Any other host, as `Host` or the trusted
  `x-forwarded-host`, gets 400. The team-scoped alias
  `fraudsvc-dashboard-adekola-olawales-projects.vercel.app` is not among them and answers 400; it
  can be added through `NG_ALLOWED_HOSTS` if it's ever needed.
- **D22. The summary tiles refresh every 15 s while live** (step 8c-4, found on the live deploy).
  The tiles came from the one stats fetch of the server render. After the demo server sleeps, its
  reader starts with an empty window, so the first visitor saw "Events scored 0 · +43 since you
  arrived" while events streamed in. The browser now asks for `/api/v1/stats` every 15 s while the
  feed is live (the server's window is in memory, so this costs no Redis commands), and only an
  answer that loaded replaces the tiles. No refresh on the server, on the sample page or with no
  API. Cost (Chat 2): `live` ends at the daily message cap, 30,000 viewer messages at about one
  event a second, so at most about 30,000 viewer-seconds a day, about 2,000 refreshes of about
  1 KB, about 2 MB a day, inside the 15 MB REST budget of ADR-015.
- **D23. The global stylesheet blocks the first paint** (step 8c-4, Kola on the live site). With
  Angular's default critical-CSS inlining, the build kept only the global rules that match the
  server's HTML, which has no `data-theme` attribute, and loaded the full sheet after the first
  paint (`media="print"`, swapped on load). So a visitor with a saved dark choice, or a dark
  system setting, saw a light page for a moment before it turned dark. Production now sets
  `inlineCritical: false`: the 2.4 KB sheet (about 1 KB gzipped) is a normal stylesheet link that
  the browser reads before painting, after the inline script has set `data-theme`. Cost: one
  render-blocking request for a small, hashed, cacheable file. The SSR smoke test checks that the
  link isn't deferred and that the sheet holds the dark rules; with inlining back on, it fails.

- **D24. An empty stats tile shows a dash after an error, and the page keeps asking** (step 8c-4,
  Chat 2's gate review). The tiles showed "…" whenever no stats call had loaded. The browser only
  asked again while the feed was live, so a page whose server render's call failed and whose feed
  never went live sat on "…" for ever. Now: a failed or refused stats call (an error status or a
  429) shows "—"; the dots stay only while an answer may still come (none yet, or the server is
  waking). The 15 s refresh also runs while nothing has loaded, in any feed state but `paused`,
  `limit`, `idle` and `no-api`, and the page asks at once when the feed turns live with no stats.
  Five new tests; mutants that drop the dash, the early retry or the ask on going live each fail
  one. What produced the "…" in Kola's phone-size shot at 16:11 UTC isn't proven: the Render logs
  show no API or WebSocket request from any visitor between 15:51 and 16:40, the old instance shut
  down at 16:06:28 and the new one started at 16:11:25.
- **D25. A socket still connecting is closed once it opens** (step 8c-4, Chat 2's gate review).
  Leaving the dashboard before the socket connected called `close()` on a `CONNECTING` socket,
  and Chromium warned "WebSocket is closed before the connection is established" (seen in Kola's
  phone-size shots of How it works). Now the feed drops its handlers and closes the socket from
  `onopen`, so nothing is handled after the page goes and no warning is logged. A socket that never
  opens just fails, as before. One new test; a mutant that closes at once fails it. The brief
  connection this leaves only marks the demo active if the API's 30 s refresh lands inside it.
- **D26. The browser asks for the stats once as soon as the page starts** (step 8d, Chat 2's
  review of 83fa7d5). The page the CDN hands out can be up to 15 minutes old (`s-maxage=300,
  stale-while-revalidate=600`), and its tiles showed that render's counts until the first 15 s
  refresh: on 27 Dec Kola's phone showed 21 flagged where the API's window most likely held 25.
  Now `afterNextRender` makes one `/stats` call straight away, with `transferCache: false`, since
  hydration's transfer cache answers a plain call with the render's own copy until the app is
  stable (Angular 22.3, `canUseOrCacheRequest` in `@angular/common/http`). The 15 s refresh, the
  retries while nothing has loaded and the server-rendered first paint stay as they were. Going
  live before that first ask no longer asks too, so the start makes one call, not two.
  - **Costs:** one more `/stats` call per visit, about 1 KB gzipped, against the 15 MB daily REST
    cap.
  - **Buys:** the CDN still saves Render the page renders, but no tile shows cached counts for
    longer than one request takes. If Render is asleep, the call goes down the existing waking path.
  - **Not done:** shortening the cache time. That would put more renders on the 0.15 CPU instance,
    which is what this ADR's cache policy protects.
  - **Tests:** 4 dashboard and 1 API client. Mutants: without the start-up ask, 3 fail; with the
    old ask on going live, the "exactly once" test fails; with `transferCache` dropped, the API
    client test fails.

**Effect on preview deployments:** previews load Vercel's toolbar script from `vercel.live`,
which the CSP blocks, so the toolbar and its comments don't show on previews. Nothing else
changes; the page itself works.

**Traded away:** `'unsafe-inline'` for styles, since Angular inlines component CSS; the hashes are
recomputed on every render (about 0.02 ms for the 8 KB page in the sandbox, against 56 to 320 ms
for the render); and degraded pages render up to ten times as often while the API is asleep.

**What breaks if changed:** a nonce-based CSP breaks on CDN-cached pages; dropping the 30 s rule
serves a stale "waking" page for 15 minutes after the API wakes; trusting all proxy headers lets a
request choose the host Angular builds URLs from; adding a third-party script or API origin needs
the CSP changed, or the browser blocks it. `web/scripts/ssr-smoke.mjs` in CI checks D1 to D4.
