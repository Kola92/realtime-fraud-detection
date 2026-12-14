# Rules, Fraud Scenarios and Evaluation Plan (v1)

Rules and generator scenarios are designed together so the evaluation
tests something real. All thresholds are v1 starting points, tuned on
validation data, never on the test split.

## 1. Rule catalog

Rules are pure functions of the feature vector plus the raw event, so
they are trivially unit-testable. Each hit carries a code, a severity
and a detail string. Only HIGH hits flag an event on their own.

| Code | Severity | Condition |
|---|---|---|
| R001 VELOCITY_BURST | HIGH | count_1h >= 6 |
| R002 IMPOSSIBLE_TRAVEL | HIGH | geo velocity above 900 km/h |
| R003 CARD_TESTING | HIGH | count_1h >= 4 and amount_ngn_minor <= 500000 (NGN 5,000) and channel is card_online |
| R004 TAKEOVER_PATTERN | HIGH | is_new_device and (is_foreign_country or home distance above 300 km) and amount_zscore >= 2.5 |
| R005 ACCOUNT_DRAIN | HIGH | channel is transfer and amount_zscore >= 4 and history_n >= 10 |
| R006 NEW_DEVICE_HIGH_VALUE | MEDIUM | is_new_device and amount_zscore >= 2 |
| R007 MULTI_COUNTRY_24H | MEDIUM | distinct_countries_24h >= 3 |
| R008 ODD_HOUR_FOREIGN | LOW | home-time hour between 01 and 05 and is_foreign_country and channel is card_online |

rules_version is stamped on every scored event.

## 2. Generator scenarios and their legitimate twins

Fraud injected at roughly 1 percent of transactions. Each fraud scenario
has a legitimate twin at a comparable rate, so a detector cannot win by
flagging every unusual transaction.

| Fraud scenario | Pattern | Legitimate twin |
|---|---|---|
| Account takeover | new device, foreign geo, amount 3 to 8 times the account's typical | Legit traveler: foreign geo, known device, normal amounts. New-device upgrade: new device at home location |
| Card testing | 5 to 12 card_online transactions within 10 minutes, NGN 100 to 2,000, mixed merchants | Shopping burst: 3 to 5 normal-amount purchases within an hour |
| Impossible travel | two transactions 20 to 90 minutes apart, cities more than 1,000 km apart | Long-haul travel: same cities with a gap of 6 hours or more |
| Velocity burst | 8 to 15 transactions within 30 minutes at ordinary amounts | Salary day: 4 to 6 bill-payment transfers within an hour |
| Account drain | 1 to 3 transfers at 5 to 15 times typical amount | Rent or fees: one known-payee transfer at 4 to 6 times typical |

Some fraud is deliberately subtle (for example takeover at only 2.5
times typical). Perfect recall on all scenarios means the generator is
too easy.

## 3. Evaluation plan

- Split by time: train on the first part of the simulated period,
  validate on the next, test on the last. Never a random split, because
  per-account state would leak across the boundary.
- The Isolation Forest fits unsupervised on training features. Labels
  are never used in fit.
- The anomaly threshold is chosen on the validation split for a target
  alert rate (starting point: about 1.5 percent), then frozen.
- Report on the test split: precision and recall overall, recall per
  scenario, and the model's average precision (AP).
- Ablation: rules alone, model alone, combined. Per-scenario recall for
  the model alone shows which patterns it misses, which is the most
  honest and most useful table in the write-up.
- All of it is synthetic, so the numbers demonstrate the pipeline, not
  real-world fraud detection performance.

## 4. Measured false-positive baseline on normal traffic

Draft v1 thresholds against 280,541 normal events (2,000 accounts, 60
days, seed 42, no fraud injected). Percent of all events:

| Rule condition | Fires on normal traffic |
|---|---|
| R001 count_1h >= 6 | 0.000 |
| R002 geo velocity above 900 km/h | 0.000 (0.001 before the 50 km movement floor) |
| R003 count_1h >= 4, small amount, card_online | 0.002 |
| R005 transfer, zscore >= 4, history >= 10 | 0.009 |
| R006 new device and zscore >= 2 (MEDIUM) | 0.023 |

The R002 finding came from this exact check: location scatter inside one
city, combined with the 60 second time floor, produced fake impossible
travel until the 50 km floor was added.

## 5. Rule engine v1 notes (ADR-011)

- R008 window: home-time hour from 01:00 inclusive to 05:00 exclusive.
- R004 "home distance above 300 km" and R002 "above 900 km/h" are strict
  comparisons, evaluated in log1p space.
- Measured on the same 280,541 normal events: R003 fires 6 times, R005
  26 times, R006 65 times; R001, R002, R004, R007 and R008 never fire.
  32 events are flagged (any HIGH), 0.0114 percent. This is the false
  alarm floor. It says nothing about recall, which needs the fraud
  scenarios and their legitimate twins (next step). R004, R007 and R008
  cannot fire on normal traffic by construction, because normal traffic
  has no foreign or distant activity, so their false-positive rate is
  only measurable once the legitimate twins exist.

## 6. Scenario generator v1 and first measured recall (ADR-012)

Generator notes beyond the section 2 table:

- Impossible travel uses cities really more than 1,000 km from home, so
  a foreign city is always involved. Accra qualifies only from Kano
  (1,198 km); from Lagos it is 407 km.
- Long-haul twins wait `max(6 h, distance / 700 km/h + 2 h)` between the
  last home event and the first event abroad, and every flight leg of
  every trip takes at least `distance / 700 km/h + 2 h`. The spec's flat
  6 hours would have made Lagos to New York 1,412 km/h.
- Travel twins suppress the owner's home traffic for the trip plus the
  flights. Fraud never suppresses anything.
- Travelers pay in person at local merchants they have never used, and
  online at their usual merchants, on their own device.
- Card payments abroad are GBP in London and USD elsewhere; transfers
  stay NGN.
- Two-country trips fly out through a connecting airport in a third
  country and buy one thing there (ADR-012 D4 correction, scenarios-v2).

Measured with `scripts/describe_scenarios.py` (2,000 accounts, 60 days,
seed 42, rules-v1, scenarios-v2). 284,526 events: 279,224 normal, 2,739
fraud (0.96 percent) and 2,563 twin. 1,317 normal events were suppressed
during travel, and 1 impossible-travel account was demoted to clean
because its window did not fit.

| Fraud scenario | Instances | Events | Recall per event | Recall per instance | Rules |
|---|---|---|---|---|---|
| Account takeover | 107 | 211 | 27.5% | 53.3% | R004 39, R002 31, R005 1 |
| Card testing | 110 | 881 | 51.1% | 100% | R003 450, R001 239 |
| Impossible travel | 107 | 107 | 100% | 100% | R002 107 |
| Velocity burst | 110 | 1,269 | 50.8% | 100% | R001 618, R003 85 |
| Account drain | 136 | 271 | 7.4% | 13.2% | R005 20 |

| Twin | Of | Instances | FP per event | FP per instance | Rule hits (any severity) |
|---|---|---|---|---|---|
| Legitimate traveler | takeover | 40 | 0% | 0% | R008 5, R007 3 |
| New-device upgrade | takeover | 60 | 0% | 0% | R006 2 |
| Shopping burst | card testing | 108 | 1.4% | 5.6% | R003 6 |
| Long-haul travel | impossible travel | 108 | 0% | 0% | R008 15 |
| Salary day | velocity burst | 107 | 1.9% | 9.3% | R001 9, R005 1, R006 1 |
| Rent or fees | account drain | 110 | 0.9% | 0.9% | R005 1, R006 1 |

Echo false positives (the owner's genuine events flagged within 24 hours
after the fraud ends): impossible travel 58 of 272 events (21.3%), all
R002, the owner's next home transaction after the foreign one; takeover
32 of 247 (13.0%), all R002; velocity burst 10 of 274 (3.6%) and card
testing 9 of 274 (3.3%), all R001; drain none. Organic false positives
on the 897 untouched accounts: 12 of 122,859 events (0.01%), R005 11 and
R003 1.

What the numbers say:

- Card testing reaches 100 percent per instance but only 51 percent per
  event, as expected: R003 needs 4 prior transactions in the hour.
- Drain is the weak spot. The median amount z-score of a drain transfer
  is 3.0 (10th to 90th percentile 2.3 to 3.8), so R005's threshold of 4
  misses most of them. Rent twins sit at a median of 2.6, so the two
  overlap. The account-wide baseline mixes channels, and transfers are
  typically 3 times a card payment, which compresses a transfer's
  z-score. Tuning belongs to the validation split, not to this table.
- Takeover's median z-score is 2.1, so most takeovers sit below R004's
  2.5 by design (D3). Half the takeover instances are caught.
- Impossible travel's 100 percent is easy by construction: every
  instance is one foreign in-person purchase 20 to 90 minutes after a
  home transaction, more than 1,000 km away. It shows R002 works, not
  that the rules catch travel fraud in general, and the overall recall
  must not be read as better than it is.
- R007 and R008 are not HIGH, so they never flag an event alone, but an
  analyst would see each hit. On legitimate trips:

| Trip | Instances | R007 per event / per instance | R008 per event / per instance |
|---|---|---|---|
| Traveler, one country | 27 | 0 / 0 | 1.3% / 11.1% |
| Traveler, connecting | 13 | 1.2% / 15.4% | 0.8% / 7.7% |
| Traveler, all | 40 | 0.6% / 5.0% | 1.0% / 10.0% |
| Long-haul | 108 | 0 / 0 | 1.9% / 13.9% |

  R007 fires on 2 of 13 connecting trips and on nothing else, fraud
  included. Thirteen trips make that a rough estimate. R008 hits are
  mostly New York trips, whose daytime is night in Lagos. In
  scenarios-v1 R007 never fired at all.
- Travel twins produce no R002 hit at all, which is the point of D4.

## 7. Step 6 ablation on test, rules-v1 headline (ADR-013)

This is the headline table. It is never replaced. Any rule tuning done
after it is reported as a separate table, labelled as tuned after test
was viewed once.

Setup: 6,000 accounts, 60 days, seed 42. Test is 14 Feb to 5 Mar 2026:
281,325 events, 2,937 of them fraud (prevalence 0.0104). The Isolation
Forest threshold, 0.573152593859, was frozen on validation for a 1.5%
alert rate before test was read. Produced by `scripts/run_ablation.py`.

**Per event, all of test:**

| Row | Alerts | Alert rate | Precision | Recall |
|---|---|---|---|---|
| Rules alone (any HIGH hit) | 1,594 | 0.567% | 90.21% | 48.96% |
| Model alone (score at or above threshold) | 3,694 | 1.313% | 65.81% | 82.77% |
| Combined (either) | 3,849 | 1.368% | 63.94% | 83.79% |

All of this is synthetic. The fraud scenarios are built to look
different from normal traffic, so these numbers say the pipeline works,
not that it would catch real fraud. Real fraud prevalence is also far
lower than 1%, so these precisions would not hold on real traffic.

A precision with no alerts is shown as n/a: a signal that never fires
has no precision.

- Model average precision (AP), scikit-learn's step-wise area under the
  PR curve, no interpolation: 0.8278, against a prevalence of 0.0104,
  which is what a random scorer gets. Trapezoidal PR-AUC is a different
  number and is not reported. There is no AP for rules or combined
  (ADR-013 D1).
- The model's precision ceiling at its 1.313% test alert rate is
  0.0104 / 0.01313 = 79.51%. It reaches 65.81%.
- Fraud events caught: 1,408 by both signals, 1,023 by the model only,
  30 by the rules only, and 476 by neither.
- False alerts on legitimate events: rules 156 (10 on twins, 146 on
  normal traffic), model 1,263 (639 twins, 624 normal), combined 1,388
  (647 twins, 741 normal).

**Fraud recall per scenario, test.** Per event counts each fraud event
in test. Per instance counts an instance in the split it starts in,
here test, and it is caught if any of its own events alerts, whichever
split that event falls in. An alert on the same account's normal
traffic doesn't catch it. One fraud instance crosses the
validation-to-test boundary, so the rule changes no number here.

| Scenario | Instances | Events | Rules event / instance | Model event / instance | Combined event / instance |
|---|---|---|---|---|---|
| account_takeover | 127 | 240 | 34.17% / 62.99% | 97.08% / 98.43% | 97.08% / 98.43% |
| card_testing | 117 | 956 | 51.99% / 100.00% | 88.08% / 100.00% | 88.18% / 100.00% |
| impossible_travel | 128 | 128 | 100.00% / 100.00% | 96.09% / 96.09% | 100.00% / 100.00% |
| velocity_burst | 119 | 1,384 | 51.01% / 100.00% | 84.25% / 100.00% | 84.47% / 100.00% |
| account_drain | 120 | 229 | 10.92% / 15.83% | 29.26% / 41.67% | 38.43% / 52.50% |

**False-positive rate on legitimate twins, test:**

| Twin (of) | Instances | Events | Rules event / instance | Model event / instance | Combined event / instance |
|---|---|---|---|---|---|
| legit_traveler (takeover) | 61 | 719 | 0.00% / 0.00% | 30.46% / 91.80% | 30.46% / 91.80% |
| device_upgrade (takeover) | 62 | 234 | 0.00% / 0.00% | 2.99% / 9.68% | 2.99% / 9.68% |
| shopping_burst (card testing) | 133 | 517 | 0.77% / 3.01% | 1.16% / 3.76% | 1.93% / 6.77% |
| long_haul_travel (impossible travel) | 118 | 890 | 0.00% / 0.00% | 38.09% / 88.14% | 38.09% / 88.14% |
| salary_day (velocity burst) | 124 | 626 | 0.80% / 4.03% | 10.54% / 34.68% | 11.02% / 35.48% |
| rent_payment (drain) | 133 | 133 | 0.75% / 0.75% | 1.50% / 1.50% | 2.26% / 2.26% |

What the table shows:

- The model falls into the trap the twins were built to expose:
  legitimate travel. About half of its false alerts (639 of 1,263) are
  travel twin events, and it alerts on 92% of legit_traveler and 88% of
  long_haul_travel instances, where the rules alert on none. Its 97%
  takeover recall probably comes mostly from the same signal, foreign
  activity. That is a likely reading, not a measured one; the travel
  finding below measures the false-alert side on validation.
- The model alone catches 83% of fraud events and the rules 49%, at
  66% against 90% precision. The rules add only 30 fraud events the
  model misses.
- Account drain is the weakest scenario for every row: 42% of instances
  for the model, 53% (63 of 120) combined.

### Findings (validation only, `scripts/diagnose_validation.py`)

These come from validation rows, never test, so any rules-v2 or
baseline change they lead to is not informed by test.

**Drain.** Of 143 validation drain events, the rules catch 6, the model
38 and either 44; 99 are missed by both, just under the model threshold
(median 0.036 below). The question ADR-013 D6 asks is whether the
z-score limits the model, so the test uses the model alone, by amount
z-score band. The rule, fixed before the run: YES if the model's catch
rate at z 3.5 or more is at least double its rate below z 3.0, with at
least 10 events in each group. It catches 5 of 26 events at z 3.5 or
more (19%) and 18 of 72 below z 3.0 (25%), so the answer is **no**: the
z-score is not what limits the model's drain recall. Its catch rate
hardly moves with z (11% below 2.5, 30% to 33% between 2.5 and 3.5, 0 of
6 at 4 or more, all 6 caught by the rules). The rent_payment twin sits
mostly below z 3 (45 of 55 rows) and the model alerts on none of it.
First drain events of an instance can't be contaminated by fraud in the
baseline, and they are missed as often as later ones (51 against 48),
so contamination is not the main cause either.

**Travel.** On legitimate validation rows the model alerts on 0.33% of
domestic rows and 35.07% of foreign rows. Within foreign rows it
alerts on 47.76% of new-merchant rows against 11.46% of known-merchant
rows, and on 36.27% of rows 3,000 km or more from home against 22.97%
at 300 to 1,000 km. Being abroad is the main driver and a new merchant
abroad makes it worse; distance adds less. Every foreign legitimate row
is a twin event, and no domestic row is more than 50 km from home, so
the generator has no ordinary travel. Foreign rows are 824 of 140,258
legitimate validation rows (0.6%), and to an Isolation Forest anything
that rare looks anomalous, which is a likely part of why it alerts on
trips.

In this generator, normal traffic never leaves the home city, so every
foreign legitimate transaction comes from a twin scenario. The model's
false alerts on travel (35% of foreign legitimate rows, against 0.33%
at home) partly reflect that design choice, not only the model. A
generator with ordinary travel in normal traffic would be needed to
measure this fairly.
