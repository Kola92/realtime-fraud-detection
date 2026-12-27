# Build Log

Teaching-style record of how the Real-Time Fraud Detection Service was
built, updated as work happens.

## Entry 1: Repo setup

Created the repo at ~/personal-projects/realtime-fraud-detection. The
first attempt lived under a folder with a space in its name, which
breaks venv scripts, CLI tools and Docker mounts in confusing ways, so
the repo was moved to a space-free path before any commit. Verified git
identity before committing, because this machine is employer-managed
and a wrong-author commit has happened before. First commit contains
only .gitignore and .gitattributes: secrets, generated data and model
artifacts are excluded, and LF line endings are enforced so shell
scripts and Dockerfiles survive Windows checkouts.

## Entry 2: Decisions before code

Locked the backend language and the synthetic data strategy before
writing application code. See ADR-001 and ADR-002 in DECISIONS.md.

## Entry 3: Event backbone, frontend and detection design

Documented ADR-003 to ADR-005: Redis Streams topology with a single
scorer consumer for ordering, Angular with SSR and the honest limits of
SSR on a live dashboard, and two independent fraud signals with
validation-derived thresholds. Still no application code.

## Entry 4: Data model and event contract

Wrote docs/DATA_MODEL.md and ADR-006 and ADR-007. The key lessons: use
event time for windows so replays match live runs, compute features from
prior state and update state afterwards, and share one feature function
across training and live scoring behind a StateStore interface with a
parity test. The scorer is kept blind to generator internals so the
evaluation stays honest.

## Entry 5: A currency bug caught on paper, then rules and scenarios

Reviewing the feature spec before writing code, I found that amount
features mixed currencies: USD 100 is 10,000 cents while NGN 100 is
10,000 kobo, so a raw amount_minor is not comparable across currencies.
Fixed with ADR-008 (static, versioned FX table, amount_ngn_minor) and a
DATA_MODEL amendment. This is the argument for schema review before
code: the bug would have shown up as odd model behaviour weeks later.
Also wrote RULES_AND_SCENARIOS.md: the rule catalog, fraud scenarios
each paired with a legitimate twin, and a time-split evaluation plan
with a rules/model/combined ablation.

## Entry 6: Python scaffold and core models

Installed Python 3.13 per-user on a locked-down laptop (3.12 no longer
ships Windows installers), scaffolded a src-layout package with pinned
dependencies captured by pip freeze. Windows ships no timezone database,
so tzdata is an explicit dependency; without it ZoneInfo fails on
Windows. Wrote the core Pydantic models with extra=forbid (a label field
on an event is a validation error, enforcing ADR-002), strict integer
money, timezone-aware UTC datetimes, immutable instances, and the static
FX table from ADR-008, all with unit tests.

## Entry 7: Normal-traffic generator

Built the seeded population and the normal-traffic generator before any
fraud injection, so I can see what ordinary behaviour looks like first.
Each account gets its own random stream (ADR-009), hours are drawn in the
account's local timezone then converted to UTC, merchants follow a Zipf
distribution, and amounts are lognormal per account with a channel
multiplier. scripts/describe_traffic.py prints channel mix, amount
quantiles and hourly shape so the output is judged by eye, not assumed.

## Entry 8: StateStore, feature vector and a bug found by measuring

Built the StateStore interface with an in-memory implementation and the
21-feature pure function, with Welford running statistics, bounded
per-account memory and event-time windows. Two of my own tests failed on
first run, and both were wrong expectations that taught something real:
an outlier recorded into the history inflates the baseline for the next
outlier, and a transaction 25 hours later has no prior 24-hour history
because the current event is never counted. Then the important part:
running all 280k generated events through the pipeline and measuring how
often the draft HIGH rules fire on normal traffic exposed that
impossible-travel was firing on location noise inside one city. The fix
is a 50 km movement floor in the feature definition, written down as
DATA_MODEL Amendment 2 and recorded in RULES_AND_SCENARIOS section 4.

## Entry 9: The rule engine, and testing the tests

Eight rules as pure functions over the feature vector, one engine that
runs all of them and never stops at the first hit. The part worth
writing down: before trusting the rule tests I mutated the code on
purpose (>= to >, <= to <, raw amount instead of NGN amount, the R008
window edges) and confirmed each mutation made a test fail. Tests that
pass on the first run prove nothing until you know they can fail.
Also learned why distance limits are compared in log space: the feature
vector stores log1p values, and converting back introduces float
round-off exactly where a threshold decision sits. Normal traffic
produces 0.0114 percent flagged events, which is the floor the fraud
scenarios will be measured against.

## Entry 10: Fraud scenarios, legitimate twins and a truth store

Wrote ADR-012 before any code, because writing the spec against real
distances broke it twice: no two of my Nigerian cities are more than
835 km apart, so "impossible travel over 1,000 km" needs a foreign city,
and a flat 6 hour gap for long-haul travel made a legitimate Lagos to
New York trip look like 1,412 km/h. Then built one pure builder per
scenario, an injector that gives each account at most one scenario from
its own random stream, and a truth store that sits beside the events,
never on them. Legitimate travel removes the owner's home transactions
while they are away; fraud is laid on top of them, which is exactly the
conflict that impossible travel detects.

Tests that matter: with injection off the traffic is byte-identical to
before, with it on the surviving normal events are an exact ordered
subset, there is one truth entry per injected event, no legitimate pair
of events implies a plane faster than 700 km/h, and nothing under core/,
scorer/ or api/ can import the labels, directly or transitively. As in
Entry 9, every one of those tests was checked by breaking the code on
purpose, eight mutations in all (no suppression, flat 6 hour gap,
injected events winning timestamp ties, a label import in core, attacker
using the owner's phone, no 7-day warm-up, no 10-event warm-up, one
dropped label). Two mutants survived the first version of the tests;
both tests were fixed.

A lint lesson: the `# noqa: DTZ001` in test_models.py was not dead.
ruff 0.16.10, the version in requirements.lock, enables the DTZ rules by
default and 0.17.7 does not, so the comment was needed on one version and
an error (RUF100) on the other. The fix is to build the naive datetime
with `datetime.fromisoformat`, which is clean on both. pyproject.toml
selects no rules, so the lint result depends on ruff's defaults.

First measurement (RULES_AND_SCENARIOS section 6): fraud is 0.96 percent
of events. Impossible travel, card testing and velocity bursts are
caught per instance every time; takeover half the time; drain only 13
percent, because a drain transfer's z-score sits around 3 against
R005's 4. That is the most useful finding so far, and it goes to step 6
along with how much fraud contaminates the baseline.

## Entry 11: Closing the step 5 review

The review of step 5 gated it NEEDS WORK on three items.

The category draw. In the default run drain had 136 accounts against
112 expected (+2.33 standard deviations) and the traveler 40 against 56
(-2.17), and the two sit next to each other in the probability list, so
a boundary bug was a fair suspicion. A new test draws the category for
200,000 accounts through the real path (one fresh stream per account
from injection_seeds) and checks every share, clean included, against
targets written out in the test, within 0.3 percentage points. It
passes. At 200,000 draws drain is 0.12 points below its target and the
traveler is on it, the opposite of a boundary bug. A chi-square test of
the 2,000-account draw gives p = 0.42, and of the 200,000 draw p = 0.12.
The default run's drain and traveler counts are binomial noise. The
draw is numpy's choice, which searches a cumulative sum, so there is no
hand-written boundary to get wrong. A first version of the test read
its targets from the constant it was checking, so a mutation that moved
0.4 points from traveler to drain passed; the targets are now literal.

R007. D4 promised R007 a measurable false-positive rate and did not
deliver one, because no trip reached 3 countries in 24 hours. Two-country
trips now connect through a third country with one airport purchase
(ADR-012 D4 correction, scenarios-v2). R007 now fires on 2 of 13
connecting trips and on nothing else, and R002 still never fires on
legitimate travel. describe_scenarios.py reports R002, R007 and R008 on
travel twins, split by one-country and connecting trips.

Ruff. Row 17 of the mistakes file records that a needed noqa was called
dead after a check on the wrong ruff version. pyproject.toml now pins
`[tool.ruff.lint] select` to exactly the 413 rules ruff 0.16.10 enables
by default, so 0.16.10 and 0.17.7 now run the same rule set, and both
flag a naive datetime as DTZ001.

Mutation checks on the new tests, six in all: no connection, a
connection with no flight time, drain taking 0.4 points of the
traveler's share, a trip connecting to Accra, R007's threshold raised
to 4, and the longest connection picked instead of the shortest. All
six fail a test. Commits from step 5 on use the GitHub noreply address
for the author email; the ten earlier commits keep the old one and are
not rewritten.

Verified on the real machine on 14 Dec 2026, before main moved: the
Omen laptop (Windows, Git Bash, Python 3.13.16, ruff 0.16.10) ran the
branch at `0d88ce1` from a clean tree. ruff passed, 165 tests passed in
18.6 s, and `describe_scenarios.py` and `describe_rules.py` matched the
sandbox digit for digit (284,526 events, 1,317 suppressed, 32 flagged
on normal traffic). Main was then fast-forwarded, with no force-push.

Test timings. The step 4 suite (`26087cf`) ran 116 tests in 0.68 s.
Step 5 took it to 165 tests in 14.40 s in the sandbox and 18.07 s on
the laptop. The five slowest tests on each machine:

| Test | Sandbox | Laptop |
|---|---|---|
| category draw, 200,000 accounts | 3.63 s | 6.91 s |
| same seed gives the same stream | 1.98 s | 1.57 s |
| injection off | 1.32 s | not in the top 5 |
| ordered-subset fixture setup | 1.31 s | 1.06 s |
| draw frequencies | 1.13 s | 1.03 s |
| truth boundary, transitive import | 0.12 s | 1.32 s |
| whole suite | 14.40 s | 18.07 s |

By file in the sandbox (13.65 s timed): test_injection.py 12.78 s,
test_scenarios.py 0.31 s, test_generator.py 0.24 s,
test_feature_pipeline.py 0.20 s, test_truth_boundary.py 0.12 s. The
category test alone is 25% of the sandbox run and 38% of the laptop
run.

Two predictions made before the laptop numbers came in were wrong.
Every test would be about 1.33 times slower on the laptop: the
category test was 1.9 times slower and the other injection tests were
faster. All five slowest laptop tests would be in test_injection.py:
the truth-boundary test, which starts a fresh Python with
`subprocess.run`, took 1.32 s there against 0.12 s in the sandbox.
Lesson kept: measure first, predict nothing.

The review's ruling on test speed: no test changes. The whole suite stays
under 30 s on the laptop, and the laptop time is reported at every
step. New step 6 tests use at most 200 accounts and 20 days with a
module-scoped fixture, and the 6,000-account run lives only in the
evaluation script.

## Entry 12: The evaluation harness (step 6, ADR-013)

Two new modules. `scorer/model.py` holds the label-blind half: the
warm-row filter, the float32 training matrix, the Isolation Forest fit
(200 trees, 256 samples, seeded), chunked scoring, the threshold and
the model file with its JSON card. scikit-learn and joblib are imported
inside the functions that use them, so importing scorer/ stays cheap.
`evaluation/harness.py` reads the truth, so it sits outside core/,
scorer/ and api/. It scores one account at a time into preallocated
arrays, assigns each row to train, validation or test by its own event
time, and is the only route from scores to the threshold:
`freeze_threshold` passes validation rows and nothing else. `artifacts/`
is gitignored.

The loader checks, in this order, the card's field list, the model
file's SHA-256, the feature schema hash, and the running scikit-learn
and numpy versions against the ones that saved it. Only then does it
call `joblib.load`. Any mismatch raises `ModelIntegrityError`. The tests
replace `joblib.load` with a function that fails the test, so a refusal
that happens after unpickling would show up.

Parity. On 50 accounts and 20 days the per-account path and the merged
stream give the same 2,201 rows, the same features, the same flags and
the same HIGH rule codes. Labels match the truth store row for row. The
mutant that carries one account's Welford state into the next breaks
the comparison, and that mutant is now a test of its own. Neither 50 nor
200 accounts over 20 days has two events of one account at the same
millisecond, so ties don't occur in these tests. A separate test checks
that every account's events reach the merged stream in exactly the
order the per-account path processes them, which is what makes the
normal-first tie rule hold on both paths.

The threshold test sets every train and test score to NaN.
`choose_threshold` refuses non-finite scores, so the threshold comes
out the same only if no train or test row reaches it. Small configs use
10 train days and 4 validation days at 20 days. They have cold rows in
validation and test, which the 30-day plan doesn't, so the "no cold
rows after train" check belongs to the evaluation script.

Mutation checks, ten in all, each failing a test: the warm filter
removed, the threshold reading every row except train, a strict `>` at
the threshold, `method="linear"` in the quantile, the SHA-256 check
removed, the numpy version not checked, the schema check removed, a
whole account labelled with its scenario, MEDIUM rule codes recorded,
and the Welford leak. The `method="linear"` mutant first survived; a
test now checks that the threshold is an observed validation score.

Sandbox: 185 tests in 15.9 to 17.3 s over three runs, of which the new
file takes about 3 s.

The review of the harness gated it NEEDS WORK on four missing
tests and the laptop check. The laptop had already matched at `97ce8be`
(185 passed in 20.47 s, scikit-learn 1.9.1, numpy 2.5.3, joblib 1.6.0).
The follow-up commit adds:

- Boundary events at the ADR-013 dates: 2026-02-03T23:59:59.999Z is
  train, 2026-02-04T00:00:00.000Z is validation, 2026-02-13T23:59:59.999Z
  is validation, 2026-02-14T00:00:00.000Z is test. The plan-dates test
  now also pins the config start (2026-01-05) that they hang from.
- Array growth: `score_accounts` takes a test-only `initial_capacity`.
  At 16 on 50 accounts × 20 days, every array, the txn ids and the
  instances match the default run. A second test fills a 4-row array
  exactly and grows it, because growth normally happens before an
  account's rows are written and the array is rarely full at that
  moment.
- Same seed twice: the existing determinism test now also checks that
  the two thresholds are equal, not only the scores.
- The rule bitmask: bit i is the i-th rule in `RULES`, so under rules-v1
  bit 0 is R001 and bit 7 is R008. `RULE_CODES` is now derived from
  `RULES`, every `ScoredRows` carries `rules_version` and
  `rule_code_order`, and a test pins rules-v1 and the eight codes in
  order.

Mutation checks on these, each failing a test: `>` instead of `>=` at
the validation boundary and at the test boundary, 31 train days instead
of 30, growth copying one row fewer than are in use, one column not
grown, `random_state` dropped, and the bit order reversed. Growth
copying only up to the old capacity minus one, the mutant as the review
worded it, first survived: the run never grows a full array, so the
dropped slot was always unused. The full-array test now catches it.

Sandbox after this commit: 192 tests in 19.6 to 20.4 s over four runs.
The sandbox was slower this session as a whole: the previous commit's
185 tests ran in 19.91 s in the same session, against 15.9 to 17.3 s
the session before. The seven new tests add about 0.3 s.

## Entry 13: Training and freezing the model (step 6, ADR-013 D5)

`scripts/train_model.py` runs the full evaluation population, 6,000
accounts over 60 days with seed 42, through the harness, fits the
Isolation Forest on warm train rows, freezes the threshold on
validation scores and writes the model and its card to `artifacts/`.
It then loads the model back through the checked loader and confirms
the validation scores and the threshold come back identical. It prints
no precision, recall or average precision on any split. Those belong to the
ablation, once the threshold has matched on both machines.

Numbers from the sandbox, identical on two runs and matching the
ADR-013 prototype:

| | train | validation | test |
|---|---|---|---|
| rows | 421,887 | 141,970 | 281,325 |
| fraud events | 3,607 | 1,712 | 2,937 |
| prevalence | 0.0085 | 0.0121 | 0.0104 |
| cold rows | 30,000 | 0 | 0 |

845,182 rows in all. The fit used 391,887 warm train rows, the 30,000
cold train rows being the first five events of every account
(history_n below 5). Threshold 0.573152593859 (12 significant digits). Validation
alert rate 1.5003% (2,130 rows), test alert rate 1.3131% (3,694 rows).
The model file's SHA-256 was the same on both runs.

Same-account ties. 34 pairs of events share an account and a
millisecond. The 50 × 20 and 200 × 20 configurations have none, which
is why Entry 12 added an order test instead. Ties don't break parity,
and no forced-tie test is needed (the review's ruling), for four reasons:

1. All of one account's events reach the global merge as a single
   input list.
2. A single input is consumed in its own order, whatever the merge
   does with ties between inputs.
3. The harness test already asserts that the merged stream keeps each
   account's `inject_account(...).events` order.
4. The step 5 tie test covers normal-before-injected order within that
   list.

A tie never straddles a split boundary either, because both events
have the same time.

Memory and time. Peak resident memory 338 MB (`ru_maxrss`), against
346 MB for the prototype. Wall clock 56 s: 47 s to generate, featurise
and run the rules, under 1 s to fit and 7 s to score. The prototype
took about 34 s and 7 s; the sandbox ran slow all session, as Entry 12
notes. On Windows the script says the peak isn't measured, because
there is no `resource` module and psutil isn't installed.

## Entry 14: The ablation on test (step 6, ADR-013 D1 and D2)

`evaluation/ablation.py` holds the metrics: one operating point per
alert column (alerts, alert rate, precision, recall), the OR that makes
the combined column, the precision ceiling, per-scenario per-event and
per-instance counts, and the model's average precision.
`scripts/run_ablation.py` loads the model `train_model.py` saved,
refuses it if the card's seed or split dates differ from this run,
recomputes the validation threshold and stops unless it is identical to
the card's. Only then does it read test. The results are in
RULES_AND_SCENARIOS section 7 and are the rules-v1 headline.

Choices worth recording:

- Precision with no alerts is "not a number", not 0, and tables and
  the script show it as n/a. A column that never fires has no
  precision, and 0 would read as "every alert was wrong".
- Per instance, an instance counts in the split it starts in, and it
  is caught if any of its own events alerts, whichever split that event
  falls in. An alert on the same account's normal traffic doesn't
  count.
- The model's ranking metric is average precision (AP), scikit-learn's
  step-wise area under the PR curve, no interpolation. It is not
  called PR-AUC, because trapezoidal PR-AUC is a different number.

Eleven new tests in `tests/test_ablation.py`: ten on hand-built arrays
and one on 50 accounts × 20 days, which checks that the per-scenario
event counts add up to the headline counts. Mutation checks, each
failing a test: AND in place of OR, per-instance counts ignoring the
start split, per-event counts ignoring the event's split, an account's
normal rows catching its instance, precision 0 with no alerts, no cap
on the precision ceiling, and caught counting every alert.

Sandbox: 203 tests in 20.73 s. The ablation script takes 56 s, almost
all of it regenerating and featurising the 6,000 accounts.

## Entry 15: Diagnosing drain and travel on validation (step 6)

The review passed the training and ablation commits and asked for one
read-only diagnosis before step 6 closes, on validation rows only, so
that any change it leads to is not informed by test.
`scripts/diagnose_validation.py` loads the frozen model through the
checked loader, recomputes the threshold, and reads only validation
rows, apart from hashing test scores and alerts. It changes nothing in
the model or the rules; the only `src/` change is docstring wording
(below).

The first version of this commit got two things wrong, and the review's
review caught both.

**Score hashes and alert decisions.** `train_model.py`,
`run_ablation.py` and the diagnosis script print the SHA-256 of the
float64 score array for validation and test. The first version said
matching hashes would prove the scores bit-identical across machines.
They don't match: sandbox validation `ced77e7646d8d021…` and test
`8c0f9067c4cdd682…`, laptop `0937466e73cf81fd…` and
`5ad2aa6ba3ef6e23…`. Each machine is consistent with itself across the
three scripts, and every printed number matched, but the raw scores
differ in their last bits between Windows and Linux. That falsified a
sentence in ADR-013 D5, which Amendment 1 corrects.

What the claim needs is that every alert decision is identical, and
that can be checked exactly. `run_ablation.py` and the diagnosis script
now print:

- the SHA-256 of the alert vector, `score >= threshold` as `uint8`, for
  validation (`de75cd79e1ebda41…`) and test (`8d755839b5c8bf07…`). These
  must match on both machines;
- the rows exactly at the threshold: 1. The threshold is chosen with
  `np.quantile(..., method="higher")`, so it is one validation row's own
  score, and that row alerts on both machines. The smallest margin over
  all rows is therefore always 0, so the script reports the smallest
  margin among the other rows: 3.2681666745082438e-06 in the sandbox;
- the validation score sum and its 0.001, 0.5, 0.985 and 0.999
  quantiles to 17 significant digits. The difference between machines
  estimates the size of the last-bits disagreement. It is an estimate,
  not an exact per-row maximum, because the two arrays are never on one
  machine.

Sandbox values: sum 65718.802966582065; quantiles 0.39549208903890143,
0.45312073434277961, 0.57314882018322977 and 0.64955111972229662.

**Drain.** 143 validation drain events: the rules catch 6, the model
38, either 44, and 99 are missed by both. Missed events sit a median
0.036 below the threshold (p10 0.006, p90 0.070), all go to a new
merchant, and 23% come from a new device.

The first version tested whether missed drains cluster below z 4. That
test was circular: a drain the rules missed, with enough history, has z
below 4 by construction, because that is exactly when R005 doesn't
fire. So it could only answer yes. The replacement looks at the model
alone, by amount z-score band, with the rule fixed before the run: YES
if the model's catch rate at z 3.5 or more is at least double its rate
below z 3.0, with at least 10 events in each group; INCONCLUSIVE if
either group has fewer than 10; NO otherwise.

| z band | Drain events | Model caught | Rate | Rent twin rows | Model alerts |
|---|---|---|---|---|---|
| below 2.5 | 18 | 2 | 11.11% | 23 | 0 |
| 2.5 to 3.0 | 54 | 16 | 29.63% | 22 | 0 |
| 3.0 to 3.5 | 45 | 15 | 33.33% | 8 | 0 |
| 3.5 to 4.0 | 20 | 5 | 25.00% | 2 | 0 |
| 4.0 or more | 6 | 0 | 0.00% | 0 | 0 |

At z 3.5 or more the model catches 5 of 26 (19%); below z 3.0, 18 of
72 (25%). The verdict is **NO**: the z-score is not what limits the
model's drain recall, so ADR-013 D6's trigger does not fire and D6
stands as decided. All 6 drains at z 4 or more are caught by the rules
and by none of the model, so the model does not rank the most extreme
amounts as most anomalous. That is the clearest case in the data for
keeping both signals. R005's line is z 4, so the rule side holds by
construction; the finding is the model's 0 of 6. The rules catch no
other drains.

Contamination, the effect D6 was about, can only touch an instance's
later events. First events can't be contaminated, and they are missed
as often as later ones (51 against 48, median z 3.115 against 2.834),
so contamination is not the main cause.

**Travel**, model alert rate on legitimate validation rows:

| Rows | Count | Alerts | Alert rate |
|---|---|---|---|
| all legitimate | 140,258 | 750 | 0.53% |
| domestic | 139,434 | 461 | 0.33% |
| foreign | 824 | 289 | 35.07% |
| foreign, known merchant | 288 | 33 | 11.46% |
| foreign, new merchant | 536 | 256 | 47.76% |
| foreign, 300 to 1,000 km from home | 74 | 17 | 22.97% |
| foreign, 3,000 km or more | 750 | 272 | 36.27% |

The 0 to 300 km and 1,000 to 3,000 km foreign bands are empty. No
domestic row is more than 50 km from home, and every foreign legitimate
row is a twin event: normal traffic never leaves the home city. Being
abroad drives the alerts, a new merchant abroad roughly quadruples the
rate, and distance adds less. Part of that is the generator's design,
not only the model; section 7 says so.

**Docs and docstrings.** RULES_AND_SCENARIOS section 7 leads with the
travel trap, has the synthetic caveat next to the headline table, the
"whichever split" rule for per-instance counts, n/a for a precision
with no alerts, AP in place of PR-AUC, and both findings under Findings.
The two docstrings in `src/fraudsvc/evaluation/ablation.py` that said
PR-AUC now say average precision (AP). That is a docstring-only change.

Sandbox: 203 tests pass. The three scripts take about 45 s each.

## Entry 16: Step 6 closed, the v2 backlog, and where Redis runs

The review passed the diagnosis fixes (`546f6b4`), which closes step 6. Its
review also caught its own mistake: the margin check it had specified,
`min(abs(score - threshold))`, is always 0, because the threshold is a
validation row's own score. The scripts already print the rows at the
threshold and the smallest margin among the others instead.

**Not in v1.** Step 6 found two weaknesses that v1 documents rather
than fixes, because fixing them means changing the data or the rules
after the test split has been read.

1. **Drain detection.** The model alone catches 38 of 143 validation
   drain events. The z-band test said the z-score is not the limit, so
   ADR-013 D6 stands and this is not a baseline-contamination fix. v2
   investigates, from the data only, the generator's drain amount
   multiplier and where R005's line sits against it.
2. **Ordinary travel in normal traffic.** Every legitimate foreign row
   is a planted twin and no domestic row is more than 50 km from home,
   so the model learns that far from home means fraud: 35.07% alert rate
   on legitimate foreign rows, against 0.33% domestic. v2 adds ordinary
   trips to the normal-traffic generator and measures again, comparing
   alert vectors (ADR-013 Amendment 1).
3. **rules-v2.** A rule set revised against the step 6 findings. It is
   evaluated on a fresh population with a different seed: seed 43, the
   same 6,000 accounts over 60 days, fixed before any rules-v2 work
   starts. A new split of the seed-42 data would overlap the spent test
   period.
4. **Sharded scorers.** The ADR-003 scale path, streams sharded by
   hash(account_id) modulo N. Not needed for a demo under the 100
   ops/sec cap.

**Where Redis runs (ADR-014).** Step 7 puts feature state and the
streams on Redis, and the laptop this is built on is bank-managed: no
admin installs, no unvetted binaries. So the laptop never runs or
reaches a Redis server. Redis-backed tests carry a `redis` marker and
skip when `REDIS_URL` is unset. When it is set, an unreachable server is
an error, and any skipped Redis test fails the session, so a green run
can't hide a dead server. Real Redis runs in the sandbox and in a GitHub
Actions service container, both on Redis 7.0.15. The demo will use
Redis Cloud's free 30 MB plan, which has no TLS: accepted for synthetic
data, with the risk and four mitigations written into ADR-014. Upstash
was rejected because idle blocking reads alone would use about twice
its 500K monthly command allowance; Render's one free Key Value
instance is already in use and loses data on restart.

From step 7, a commit merges to main when the laptop output matches, a
CI run on the same commit is green with 0 skipped tests quoted in the
status file, and the review gives it a PASS.

## Entry 17: The Redis state store and the test rule (step 7, ADR-014)

`RedisStateStore` implements the StateStore Protocol on the DATA_MODEL
section 4 keys (details in DATA_MODEL Amendment 4). The point of the
step is parity: the same events through Redis and through the in-memory
store must give identical feature vectors, so every choice below is
about exactness rather than speed.

- **Floats.** Welford's update runs in Python, not in a Lua script, and
  floats are stored with `repr()`. A test asserts n, mean and m2 are
  equal, not approximately equal, after 258 events.
- **Eviction ties.** A Redis sorted set breaks equal scores by member
  bytes; the in-memory store broke them by insertion order. The
  in-memory store now breaks ties on the smaller key. Before changing
  it, the full step 6 population was replayed with an eviction counter:
  0 evictions in 845,182 events, so no feature and no step 6 number can
  have moved.
- **Read-back validation.** Profiles are validated through the pydantic
  model when read, and a test writes a bad latitude straight into Redis
  to prove it is rejected (ADR-014 D4).

**The ADR-014 D1 rule** lives in `tests/conftest.py`. Redis tests use a
`redis_client` fixture that skips when `REDIS_URL` is unset and pings
the server when it is set, so a dead server errors instead of skipping.
A session hook fails the run if `REDIS_URL` is set and any `redis`
test was skipped. `tests/test_redis_rule.py` runs a throwaway pytest
session for each of the three cases, so the rule is tested on every
machine, the laptop included, with no server.

**Mutation checks**, each run against the new tests and each caught:

| Mutant | Caught by |
|---|---|
| 24h trim uses `<` instead of `<=` | the exactly-24h trim test |
| in-memory ties broken by insertion again | the eviction tie test |
| mean stored to 12 significant digits | 4 tests, the exact-float test included |
| eviction keeps one entry too many | the eviction tie test |
| profile read without validation | 3 tests, the tampered-profile test included |
| dead server skips instead of erroring | the unreachable-server rule test |
| the session hook removed | the skipped-test rule test |

Sandbox: without `REDIS_URL`, 206 passed and 10 skipped; with it, on
Redis 7.0.15, 216 passed and 0 skipped; with `REDIS_URL` pointing at a
closed port, the 10 Redis tests error.

## Entry 18: The step 7 review: one writer per account, local-only tests, the slow marker

The review gave `d960b63` NEEDS WORK with four items. All four are in one
fix commit.

**1. Lost-update race.** `record()` read the account's stats, computed
Welford in Python, then wrote in a separate MULTI/EXEC. Two writers on
one account would each read the same n, mean and M2, and one update
would vanish without an error. The in-memory store can't race, so the
parity test was blind to it. The fix is in two parts (ADR-014
Amendment 1): the topology keeps one writer per account (one consumer
in v1, sharding by account later), and `record()` now WATCHes the
stats and last keys so a breach raises `ConcurrentUpdateError` instead
of corrupting the baseline. No retry, because a retried update would
be computed from a stale snapshot. The test pauses one client between
its read and its EXEC (by wrapping the `log()` call that sits there)
while a second client records; the first must raise and the stored
state must equal the second's single update. Mutants: WATCH on an
unrelated key fails the test; retrying on WatchError fails the test.

**2. Local-only Redis tests.** Once the demo database exists, a stray
`pytest` with its URL in the environment would write and delete keys
in it. `tests/conftest.py` now stops the session before any test runs
unless `REDIS_URL` names localhost, 127.0.0.1 or ::1, or
`FRAUDSVC_ALLOW_REMOTE_REDIS_TESTS=1` is set. The message shows the
host only, because the URL can hold the password, and a test checks the
password never appears. Mutants: removing the guard fails a test;
ignoring the opt-in fails a test. Cleanup was already per test: each
store gets a fresh `test:<uuid4>:` prefix, and the fixture teardown
SCANs that prefix and DELs what it finds.

**3. Laptop budget and the slow marker.** Three laptop runs on
unchanged code took 60.86 s, 55.80 s and 50.00 s, with 6,088, 4,631 and
5,720 MB free; the 200,000-account category-shares test alone took
13.4 to 14.0 s of each (between 4.2 and 14.7 s on 14 Dec, depending on load). The review ruled against
changing `draw_scenario` in `src/` to save test time, and instead:
`test_category_shares_over_200k_accounts_match_targets` is marked
`slow`, skips unless `RUN_SLOW_TESTS=1`, and CI sets it; the same
session hook that guards `redis` fails the run if any `slow` test
skipped while it is set. The laptop budget covers the default run.

This reverses the step 5 ruling "don't add a marker that excludes it by
default". That ruling existed so the test would never stop running. It
still runs on every push in CI, and a green CI run with 0 skipped is
part of the merge evidence, so it is enforced on every commit.

The Redis connect timeout in the tests drops from 2 s to 0.5 s. The
server is always on this machine now, and Windows takes about 2 s to
refuse a closed localhost port, which made the closed-port rule test
the laptop's fourth slowest.

**4. ADR-014 as committed.** The four agreed edits were already in
`3e98d6a`: D4 records the missing TLS with its four mitigations; the
step 7 merge rule requires the CI summary to show 0 skipped; D3 forbids
`pull_request_target`; the rules-v2 backlog item names the fresh seed 43
population (BUILD_LOG Entry 16 and README).

Also from the review: the eviction tie-break replay (0 evictions in
845,182 events) is in DATA_MODEL Amendment 4, which now states that
`FEATURE_VERSION` stays `features-v1` because no feature moved.

## Entry 19: Which laptop runs count against the 30 s budget

The review passed `127dcae` on the code. Its laptop runs kept landing over
budget on unchanged code, and the suite's time roughly doubles when the
laptop is short of memory: the four runs on this branch had 4,631 to
6,088 MB available, against about 7 GB on 14 Dec, when the suite ran in
21 to 23 s. Throwing runs out case by case wasn't working, so the rule
is now fixed (review, 23 Dec):

- A laptop suite run counts against the 30 s budget only if `systeminfo`
  shows at least 7,000 MB available just before it.
- A run below that is still reported, and its counts must still match,
  but its time doesn't count either way.
- If a qualifying run is over 30 s, the next fix is the already-approved
  module-scoped fixture refactor of `test_injection.py` (shared streams
  for the same-seed and draw-frequency tests). No `src/` change.

The first run of `127dcae` on the laptop, after a restart with Teams,
Outlook and VS Code closed, gave `209 passed, 12 skipped in 33.62s`
with 5,528 MB available: the counts match; the time doesn't count.

## Entry 20: The stream scorer and the producer (step 7, commits 1 and 2)

The review approved the stream plan with six changes; ADR-014 Amendment 2
has the decisions. What was built:

- `core/streams.py`: stream and key names under a prefix, the version-1
  message format (`v`, `payload`), `InvalidMessageError`, and the group
  created from id 0 so no entry is missed.
- `scorer/lease.py`: the lease with a Lua compare-and-renew and
  compare-and-release.
- `scorer/consumer.py`: one optimistic transaction per message, the
  fence, own-pending replay at start, inline renewal, and `ScoredEvent`
  (DATA_MODEL section 6, now a pydantic model in `core/models.py`).
- `core/redis_state.py`: `stage_record()`, so the scorer queues the same
  writes as `record()` inside its own transaction. `record()` and
  `stage_record()` share one helper, so Welford stays one piece of code.
- `scorer/model.py`: `LiveModel`, one row at a time through the same
  `anomaly_scores` as batch.
- `producer/publisher.py`: truth and event in one transaction, and the
  lag-plus-pending backpressure.

The stream tests use a small Isolation Forest trained in the test on
random rows, because `artifacts/` is gitignored and CI can't load the
evaluation model.

Mutants, each caught: the lease token check removed; the lease key not
watched; a bare `SET NX` dedupe before the transaction (loses the event
on a crash); renewal from a background thread; every abort reported as
a lost lease; backlog counted from lag alone; a nil lag read as zero.
Removing dedupe from the transaction outright breaks eight tests at
once, so the bare `SET NX` is the fair mutant.

The commit also includes the own-pending replay at start, which the
plan placed in the recovery commit, because the crash test needs a
restarted scorer to find its message.

## Entry 21: Dead letters and recovery (step 7, commit 3)

ADR-014 Amendment 3 has the rules. Two things changed from the plan
while building it:

- **Retries happen in place, not through XAUTOCLAIM.** The first
  version left a failed message pending for XAUTOCLAIM to bring back.
  The poison-message test showed the problem: by the time the claim
  returned it, the account's next event had been scored, so the retry
  was out of order and went to `txn.dead` as `out_of_order` instead of
  `failed`. A passing failure would have been lost the same way.
- **The out-of-order check moved ahead of the features.** An event older
  than the account's last one made `compute_features` raise a math domain
  error before `stage_record()` could reject it, so it was counted as a
  failure. The scorer now checks event time against the loaded state
  first.

Tests (all marked `redis`): a poison message is tried exactly three
times and dead-lettered with its payload and error, while the account's
later event is still scored after it; the failure count survives a
crash and restart; a good message killed three times by restarts is
scored once and never dead-lettered; invalid, unknown-account and
out-of-order messages go straight to `txn.dead`; a stop error leaves no
failure count; a dead-letter move by a scorer that lost its lease writes
nothing; a lease expired by hand between messages stops the scorer at
its next renewal, with nothing more written; XAUTOCLAIM brings back an
entry left by a dead consumer, and counts one that was already trimmed.

Mutants, each caught: counting deliveries instead of failures; renewal
re-acquiring a missing lease; an unfenced dead-letter move; counting the
stop errors; retrying the no-retry cases; not counting trimmed claims.

The stream tests' small model moved into `tests/conftest.py` as a shared
fixture.

## Entry 22: End to end through the streams, crashes and the truth keys (step 7, commit 4)

`tests/test_stream_end_to_end.py` (marked `redis`) runs every event of a
population through the producer, `txn.raw`, the scorer and `txn.scored`,
then checks the result against the in-memory path: every txn_id scored
exactly once, the same features, rule flags and model scores (compared
exactly, not approximately), and each account's final state equal to an
in-memory replay. No dead letters, nothing pending, and XAUTOCLAIM's
trimmed-entry count at 0.

- **Clean run:** 50 accounts x 20 days, with the model trained in the
  test on a separate 200 x 20 population (seed 43), because
  `artifacts/` is gitignored.
- **Crash points,** each on 10 accounts x 20 days, killed a third of the
  way in and restarted: before EXEC, after EXEC, and between EXEC and the
  next read. The kill is a `BaseException`, so no handler in the scorer
  can catch it, the way a real kill can't be caught.
- **Stall and takeover:** scorer A stalls mid-step, its lease lapses,
  scorer B starts and drains everything including A's message, and A's
  EXEC aborts with `LeaseLostError`. Every txn_id is still scored once.
- **The scorer never touches `truth:`.** The labels now live in the same
  Redis as the scorer's inputs, so the import-boundary test alone can't
  cover it. The clean run's scorer connects with `CLIENT SETNAME
  scorer-1`, a separate connection runs MONITOR for the whole run, and
  the test asserts no command from the scorer's connections names a
  `truth:` key, while checking MONITOR did see the producer write them.
  Mutant: one `HGET truth:<id> is_fraud` in `Scorer.step()`. The test
  fails and prints the commands.

The clean run lifts the `txn.scored` cap for the test, because 50 x 20
writes more than the 2,000 entries the stream keeps in service.

Cost: one scored event takes about 10 ms in the sandbox, most of it
scikit-learn scoring a single row with 200 trees. The clean run takes
about 33 s under MONITOR.

## Entry 23: Measuring the pipeline in Redis (step 7, commit 5)

`scripts/measure_redis.py` publishes and scores a population through a
local Redis under its own prefix, reads `INFO commandstats` after
resetting it for each phase, measures every kind of key with `MEMORY
USAGE ... SAMPLES 0`, fills copies of the three streams to their MAXLEN
with real entries, and times a minute of an idle scorer. It refuses a
non-local host unless told otherwise, and deletes its prefix at the end.

The estimate was about 22 commands per transaction; the measured number
is 27.3 (3.1 producer, 24.1 scorer). The gap is the fence and the
recency caps: WATCH, the lease GET and the dedupe EXISTS were added in
Amendment 2, and `ZREMRANGEBYRANK` runs on every recency-set write. At
the tier's 100 ops/sec that sets the demo at 1 transaction a second by
default and 2 at most, and the dataset at about 13 MB for 2,000
accounts. The numbers and the decisions are in ADR-014 Amendment 4.

One thing the measurement showed about the producer: with the scorer
stopped, a 50 x 60 run hit the 5,000-entry backlog limit and timed out,
as designed. The script lifts the limit only because it publishes
everything before scoring starts.

## Entry 24: The order check on the in-memory path too (the commits 3 to 5 review)

The review passed commits 3 to 5 and asked for one fix. The scorer checks
event order before the features (Entry 21), but the in-memory
`FeatureExtractor.process` still ran `load`, then `compute_features`,
then `record`, so an older event failed inside the features with a
`ValueError` instead of `OutOfOrderEventError`. Both paths now call
`require_in_order()` in `core/state.py`, after `load()` and before the
features.

The new test runs on the laptop too: an older event raises
`OutOfOrderEventError` and leaves the state unchanged, and an event at
an equal timestamp is still accepted. Mutant: the check moved after
`compute_features`; the test fails with the maths error.

**No step 6 number can move.** The evaluation harness never sends an
out-of-order event (each account's events are generated in time order),
so the new check never fires there, and the parity tests still pass.

Also from the review: ADR-014 Amendment 3 now carries the three
questions for retrying in place; Amendment 4 writes MiB and says how it
reads Redis Cloud's "30 MB"; and the 2-a-second demo maximum is
provisional until step 8a measures the API's command rate, with 1 a
second the default.


## Step 8a in brief (Entries 25 to 31)

What step 8a delivered:
- A FastAPI service with Swagger.
- REST served from memory, with no Redis reads per request.
- A WebSocket feed with origin checks, caps and slow-viewer handling.
- A demo process that seeds at a paced rate, restarts where it stopped, loops cleanly with a pass
  marker, and stops the whole service if any part dies.
- Every cost measured against two free tiers, with the caps lowered when the first measurement
  didn't fit.

## Entry 25: Step 8a starts: the CI speed budget, ADR-015 and ADR-016 (step 8a, commit 1)

Step 7 closed at `6287a79`. One review covered the 8a plan and the hosting draft together and
released commits 1 to 3; commit 4 (the WebSocket and the demo process) waits for an addendum on
the demo timeline, the process rules, the budget and the model file.

**The CI speed budget.** The laptop run now checks counts only; speed is checked in CI. The
pytest step times the pytest command alone and prints the time in every outcome. Over 120 s it
fails with an error annotation; over 90 s it passes with a warning that the approved
`test_injection.py` module-fixture refactor is due. pytest's own exit code is kept first, so a
failing suite still reads as a failing suite. Before this commit, a throwaway branch with the
limits set to 1 s and 0.5 s proved the error path on GitHub Actions (run linked in the status
file); the branch was then deleted.

**ADR-015 (Proposed)** records the $0 hosting: one Render free web service for the API, scorer
and producer; Angular SSR on Vercel Hobby behind an 8b spike; no CIDR rule; exact-origin CORS
and an `Origin` check on the socket; a weekly keepalive. The draft budgeted Redis Cloud's 5 GB a
month and missed Render's own 5 GB outbound limit on the same traffic (mistakes row 23). The
review cut the producer to 10,000 events a day, added a 50,000-message daily cap on what viewers
receive, a slim event on the socket and 20 viewers at most, which keeps both providers near
2 GB a month before the API's own reads.

**ADR-016 (Accepted)** records the API: REST answered from the reader's in-process windows, so
Redis traffic doesn't grow with viewers; one plain `XREAD` reader per process; validation before
anything is served; no ground-truth labels. The review ran the plan's details on the locked
versions and corrected four: stream IDs are timestamps, so a gap is detected from the stream's
head, not from an "expected next" ID; a separate window of flagged events, since 1.5% of 500 is
7 or 8 alerts; a wrong origin gets HTTP 403, not a 1008 close; and closing a stuck viewer can
hang, so the reader only drops it and the viewer's own task closes it with a timeout.

**Laptop:** one new unmarked test file, `tests/test_api_imports.py` (4 tests): fastapi, uvicorn
and `websockets.sync.client` import, and `requirements.lock` has no httpx. A pass on the laptop
shows its venv already has what the API tests need.

## Entry 26: Settings and the entry points (step 8a, commit 2)

Every process now starts from one `Settings`, read from the environment in
`core/settings.py`, and opens Redis only through `redis_client()` or `async_redis_client()`,
which set `max_connections` from one table: api 3, scorer 2, producer 2. Together that is 7,
under ADR-014 D5's ceiling of 10, and a test holds the sum there.

**What `Settings` refuses:** any `FRAUDSVC_*` variable it doesn't know (so a misspelt
`FRAUDSVC_RATE_PER_SEC` stops the process instead of silently running at the default), with
one named exception, `FRAUDSVC_ALLOW_REMOTE_REDIS_TESTS`, which the test suite reads; a missing
`REDIS_URL`; a Redis that isn't on this machine unless `FRAUDSVC_ALLOW_REMOTE_REDIS=1`; a rate
outside 0 to 2 a second (the provisional maximum until commit 5); a wildcard or malformed
origin; a bad `PORT`. Render passes `PORT`; the host defaults to `127.0.0.1` and is set to
`0.0.0.0` with `FRAUDSVC_HOST` on the host.

**Entry points:** `python -m fraudsvc.api` (uvicorn, with the WebSocket ping and size limits
from ADR-016 D7 set on the server), `python -m fraudsvc.scorer` (loads the model through
`load_model`, takes the lease, polls until SIGTERM, releases the lease) and
`python -m fraudsvc.producer` (writes the profiles, publishes the seeded traffic at the set
rate). Every `__main__.py` is guarded, and a test imports all three in a fresh interpreter with
no `REDIS_URL`: an unguarded one would exit with status 2 during the import. The producer
refuses to start on a stream that already has entries, because replaying a seed gives
duplicates or out-of-order events (the review measured both); restarts belong to the demo timeline
in commit 4. `fraudsvc.demo`, the one-process demo, also moves to commit 4.

The producer keeps a fixed schedule but never bursts after a stall: once behind, the schedule
restarts from now.

**Sandbox run of all three processes** (prefix `smoke8a:`, 20 accounts, 10 days, 2 a second,
SIGTERM after a few seconds): 24 published, 24 scored, 0 dead letters, lease released, `/health`
200 and `/openapi.json` served; the producer started again on the same prefix refused with
status 2.

**Mutants, each caught:** `max_connections` dropped from one pool; unknown variables let
through; an unguarded `scorer/__main__.py`; the producer catching up in a burst after a stall.

**Laptop:** two new test files. `test_settings.py` runs there in full; `test_runners.py` runs
there except its two Redis tests.

## Entry 27: The txn.scored reader and the REST API (step 8a, commit 3)

The API now serves `/health`, `/ready`, `/api/v1/alerts`, `/api/v1/stats`, `/api/v1/model` and
FastAPI's Swagger UI at `/docs`. REST answers from one reader per process (`api/reader.py`), so
Redis traffic doesn't grow with the number of people using the dashboard. A test makes 60 REST
requests and checks that Redis's own command counters show no `XRANGE`, `XREVRANGE`, `GET`,
`HGETALL`, `SCAN` or `XLEN` from them.

**The reader** reads `txn.scored` with plain `XREAD BLOCK 2000`, never through the scorers'
group. At start it loads the whole stream (at most 2,000 entries), then reads from the last ID
it loaded; an empty stream starts from `0-0`. Never from `$`: a test adds an entry between the
load and the first read and checks it arrives exactly once. Two windows: the newest 500 events,
and the newest 200 flagged events, since about 1.5% of events are flagged and a 500-event
window would hold only 7 or 8 alerts (the review). Every entry passes `ScoredEvent` validation
first; an invalid one is counted in `invalid_scored` and skipped.

**Possible loss** is detected the way the review found works on 7.0.15: after an error or a stall,
the reader reads the stream's oldest entry, and if that is newer than the last entry it saw,
entries were trimmed past it (`scored_gaps` + 1). Stream IDs are timestamps, so comparing with
an "expected next" ID would count every event as a gap. Tests: normal traffic gives 0; a trim
past the reader gives 1 and the reader carries on from the oldest remaining entry.

**On a Redis error** the reader backs off (0.5, 1, 2, then 5 s), `/ready` answers 503, and the
windows keep serving. A test fails the first `XREAD` and checks the reader recovers, checks the
stream head, and reads the next event.

**`/ready`** sets one key with a 60 s TTL (the keepalive write of ADR-015 D7), checks the
`scorers` group, and caches the answer for 5 s; a test makes five calls and sees one `SET`.

**`/api/v1/model`** reads the model card without unpickling the model (a new `read_card()`,
which `load_model()` now also uses) and serves the ADR-013 offline metrics from the committed
`api/offline_metrics.json` only when the card's threshold matches `0.573152593859` to 12
significant digits. With no card it answers 503. The API imports neither `fraudsvc.evaluation`
nor `fraudsvc.producer`, so the truth module stays off the serving path, and the truth-boundary
tests still pass.

**CORS:** exact origins from `FRAUDSVC_ALLOWED_ORIGINS`, `GET` only, no credentials; a test
checks the listed origin gets the header and another doesn't.

**Tests run against a real uvicorn server** in a thread, through `urllib`. The 24 tests in
`tests/test_api.py` take about 2.3 s in the sandbox.

**Mutants, each caught:** reading from `$` after the load (5 tests fail); invalid entries not
counted; a gap counted whenever the oldest entry differs from the last seen; `/ready` not
cached; `/api/v1/alerts` reading Redis.

**Laptop:** the 6 unmarked tests at the top of `test_api.py` run there; the 18 that need Redis
skip.

## Entry 28: The WebSocket, the daily caps and the REST budget (step 8a, commit 4a)

The review passed commits 1 to 3, and my laptop run on `716d5a1` matched (259 passed, 64
skipped). The review approved the commit 4 addendum with four changes; this commit carries the ones
for 4a.

**`WS /ws/events`** (`api/live.py`). A wrong or missing `Origin` is refused before accepting, so
the client gets HTTP 403. The 21st viewer is accepted, then closed with 1013, so the browser sees
why. A new viewer gets `{"type":"snapshot"}` with the newest 50 events, then
`{"type":"event"}` for each new one, every message with its stream ID. The snapshot is taken and
the viewer's queue registered in one synchronous call, with no `await` between them. Each viewer
has its own queue of 256. The reader's broadcast never waits: a full queue removes that viewer
and signals its own task, which closes it with a 1 s timeout. The socket carries a slim event,
without `features` or the three version fields. Client messages are read and ignored, so the
`{"type":"hb"}` heartbeat works. uvicorn's `ws_max_size=1024` closes anything bigger with 1009,
and `ws_ping_interval=30`.

**Caps.** The API counts messages sent to viewers (snapshot events included) and reads the
producer's daily published count. Both are kept in memory and flushed to Redis every 30 s, with
`demo:active` (TTL 90 s) refreshed while anyone is watching. At 50,000 messages or 10,000
published events in a UTC day, every viewer gets `{"type":"limit"}` and a normal close. Until
the next UTC day a new viewer gets the snapshot, then `limit`, then the close. A restart starts
from the flushed totals. All three caps are settings, each refused above its ADR-015 ceiling.

**REST.** Gzip for responses over 500 bytes. A global daily budget of 30 MB of response bytes,
counted after compression. Past it, REST answers 429 until 00:00 UTC, except `/health` and
`/ready`. ADR-015's budget table now has the REST row: at most about 2.9 GB a month out of
Render and 2.0 GB through Redis Cloud, each against 5 GB. `/api/v1/stats` reports
`demo_limit_reached`.

**A bug the tests caught before commit.** The first draft added a message to the day's count
and then moved the counter to today. On the first message of a day that reset the count it had
just added. Every count now moves the counter to today first.

**The CI timer** prints its configured limits in every message, and the warning and the error
name the three slowest tests from `--durations=5`. Run on GitHub's `bash -eo pipefail` with and
without a durations section.

**The slow test.** The MONITOR truth check now runs on 20 accounts x 20 days (855 events, 52
labelled) instead of 50 x 20. The guarantee comes from the scorer's code path, not from the
population size. The truth-read mutant (an `HGET` on a truth key in `Scorer.handle`) still
fails it. In the sandbox the test went from 31.4 s to 12.9 s. The crash points were already 10
x 20.

**Mutants, each caught:**
- an `await` inside the join (the event is lost);
- a broadcast that waits on a full queue;
- the origin check removed;
- REST bytes not counted;
- `/health` inside the budget;
- a count added before the day moves on;
- a close with no timeout.

**Laptop:** `tests/test_live.py` has 8 unmarked tests (the hub, the caps and the budget with
fakes), which run there. The API helpers moved to `tests/apikit.py`.

## Entry 29: The demo process (step 8a, commit 4b)

`python -m fraudsvc.demo` runs the API on the event loop and the scorer and producer in their
own threads (ADR-015 D1), over the timeline the review measured: 300 accounts, 60 days, seed 44,
published from day 14 (`demo/timeline.py`).

**Seeding** (`demo/seed.py`, ADR-014 Amendment 5). Days 0 to 13 run through
`RedisStateStore`'s own code against `demo/memory_redis.py`. Only each account's final keys are
written to Redis, byte for byte what `record()` writes (a test compares raw `ZRANGE` and
`HGETALL` for every key). It runs in the scorer's thread, fenced per batch, with the lease
renewed inline. It is paced so no one-second window holds more than 60 commands. A fake-clock
test checks every window, and the first version of the pacer failed it: "wait n/60 after
sending n" lets a later burst land in the same second. The pacer now looks back over the last
second before each batch. The cursor is set last.

**Sandbox run of the real thing** (the trained 200-tree model, 300 x 60, seed 44, 1 a second, one
WebSocket viewer for 40 s):
- seeding: 9,711 warm-up events, 2,583 commands, 43.2 s;
- peak memory (`VmHWM`): 249 MB, against Render's 512 MB;
- traffic: 21 events streamed, 0 dead letters;
- `/ready`: `"scorer": true`, and `/api/v1/stats`: `pass` 1;
- SIGTERM: the lease released, and the cursor equal to the 21 published.
That run also showed the first viewer waiting up to 30 s for `demo:active`. The first viewer now
triggers a refresh at once (tested).

**The cursor** moves in the same `MULTI` as the `XADD`, with the daily count's `INCR` and
`EXPIRE`, through a new `also` hook on `Publisher.publish`. A test kills the producer right after
event 5's transaction. The next start publishes nothing twice: every `txn_id` appears exactly
once in txn.raw.

**The loop.** At the end of the timeline the producer waits for a backlog of 0 and asks the
scorer thread to loop. That thread deletes the cursor and increments `demo:pass` in one fenced
transaction, then seeds again, which clears `acct:*`, `dedupe:*` and `fail:*` first.

**The pass marker** (ADR-016 D11) rides outside the payload as a `pass` field on txn.raw, copied
to txn.scored (DATA_MODEL section 1). The reader clears its windows when it changes. A test runs
into pass 2 and checks the reader holds only pass-2 events and reports pass 2, and that a planted
`fail:` key is gone.

**The process** (`demo/process.py`, `demo/roles.py`):
- The scorer thread retries the lease every 2 s while another instance holds it. `/health` stays
  200 and `/ready` shows `"scorer": false`.
- The producer starts only after the lease is held and seeding is done. It publishes only while
  `demo:active` exists and under the daily event cap.
- A watcher checks the threads every second and stops the server with exit status 1 if one ends
  unexpectedly.
- Shutdown stops the producer, then the scorer, which releases the lease. A test caught the first
  version joining the threads in the wrong order.
- `MONITOR` on the whole demo process: every command on a truth key is an `HSET` or `EXPIRE` from
  the producer's connection.
- The demo producer, unlike `fraudsvc.producer`, restarts on a non-empty stream by design. Two
  restart tests cover it.

**`scripts/check_model.py`** fails a build unless the model card's threshold is the one in
`api/offline_metrics.json`, to 12 significant digits. Render's build command runs it after
`train_model.py` (8c).

**Mutants, each caught:**
- pacing removed;
- the cursor set outside the publish transaction;
- the cursor set before the state;
- dedupe marks kept at the loop (the loop test fails too);
- `fail:` keys kept;
- the watcher ignoring a dead thread;
- the producer starting before the lease;
- the reader not clearing on a new pass.

**Laptop:** `tests/test_check_model.py` (4 tests) and the 4 unmarked tests in
`tests/test_demo_seed.py` run there. The process tests need Redis.

## Entry 30: The demo measured, and the caps lowered (step 8a, commit 5)

The review passed 4a and 4b. My laptop run on `cec3b28` matched (276 passed, 90 skipped).

**`scripts/measure_demo.py`** runs the real demo pieces against a local Redis and prints what they
cost: seeding, idle, per event, the API with 10 viewers, WebSocket and REST sizes, and the month
at the caps per provider. Its numbers are ADR-014 Amendment 6.

**What the measurement changed:**
1. **The caps were too high.** At 10,000 events, 50,000 viewer messages and 30 MB of REST a day,
   the worst month came to 4.09 GB out of Render. That would leave MedTrack, on the same
   workspace's 5 GB, under 1 GB. Lowered to 5,000, 30,000 and 15 MB: 2.38 GB out of Render, 2.66
   GB through Redis Cloud.
2. **The producer polled too often.** It checked `demo:active` on every event and every second
   while idle, about 1 command a second of the idle cost. It now checks every 5 s, which took
   idle from 1.97 to 1.13 commands a second.
3. **The maximum rate is 1.5 events a second,** replacing the provisional 2. The Redis tier allows
   1.84 after idle and the API; CPU allows about 9.

ADR-015 stays **Proposed**. Its budget table now has the measured numbers, but whether 2.38 GB
fits depends on MedTrack's share of the workspace's 5 GB, and that needs my Render billing
numbers.

**The review's three follow-ups:**
- The crash-after-event-5 test now also checks every `txn_id` is scored exactly once.
- **An entry without `pass` counts as pass 1.** The reader defaults to 1, so an unmarked stream
  reports pass 1 and isn't cleared when a pass-1 entry follows. The scorer writes no `pass` when
  the raw entry has none. DATA_MODEL section 1 says so. Two new tests: the scorer copies `pass`
  and scores an unmarked entry without a dead letter; the reader treats missing and "1" as the
  same pass and clears on "2".
- **The guard for `demo/memory_redis.py`** is
  `tests/test_demo_seed.py::test_seeded_keys_are_byte_for_byte_what_record_writes`. It is marked
  `redis`, so CI runs it on every commit and fails the session if it skips. If the stand-in ever
  orders, trims or encodes differently from Redis, that test fails.

## Entry 31: The review's check on the alerts limit, and the API's traffic re-measured (step 8a follow-up)

The review passed commit 5 and asked one thing: commit 5's REST table had `/api/v1/alerts?limit=50`
and `?limit=200` at exactly the same size. Was `limit` ignored?

**It wasn't.** The window held 36 alerts when the sizes were taken, so both calls returned all
36. The existing test only cut 4 alerts to 2, so a new test adds 250 alerts and checks that
`limit=50` returns the newest 50 and `limit=200` the newest 200. A mutant that ignores `limit` fails
it. `measure_demo.py` now also fills the window with 200 alerts and measures again: 9.6 KB and
32.6 KB gzipped (39.3 KB and 160.2 KB plain). The bigger one goes into ADR-015's table as the most
one call can cost.

**Re-measuring found a mistake in commit 5's API numbers.** The script measured what its own
XADD costs while the API's reader was already running, so the reader's receiving each event got
subtracted along with it. Commit 5's 303 B/s back was mostly noise from that. Measured before the
API starts, with a quiet window of viewers and no events taken first:
- quiet: 73 B/s to Redis, 108 B/s back;
- each event: 78 B to Redis, 854 B back, as the reader receives it.

The month now counts the per-second part for every hour awake and the per-event part at the cap,
where commit 5 multiplied a per-second figure that included events over the whole month. Worst
month: **2.24 GB out of Render** (was 2.38), **2.15 GB through Redis Cloud** (was 2.66). Recorded as a
correction under ADR-014 Amendment 6, in decimal GB, as the review asked.

## Entry 32: The whole repo formatted once, and CI checks it

I agreed to the one-off format commit the review recommended. `ruff format --check src tests
scripts` with the locked ruff 0.16.10 found one file left unformatted, `scripts/describe_features.py`,
where five long `print` lines were wrapped. Its syntax tree before and after is identical
(`ast.dump` compared), so no code changed. Ruff 0.17.7 agrees that all 83 files are formatted.

CI now runs `ruff format --check src tests scripts` after `ruff check`, so an unformatted file
fails the run instead of being found later (mistakes rows 22 and 24). This ends the rule that
`ruff format` runs only on named files I created: running it on one named file is still the way
to fix a failure, and the check stops anything slipping through.

## Entry 33: The 8b plan and the Vercel spike (step 8b, commit 8b-1)

The review approved the 8b plan with six changes. I approved its three decisions:
- **A, the server render's fetch:** only `/api/v1/stats` and `/api/v1/model`, with a 1.5 s
  timeout. ADR-015 D4 is amended in place.
- **B, merging web-only commits:** on CI, the sandbox run and the review's PASS, because my laptop
  can't install npm packages.
- **C, the Vercel project:** I create it through the connector, within the review's limits.

**The spike** scaffolded Angular 22.3 with `@angular/ssr`, zoneless, and deployed it to a new
Vercel Hobby project, `fraudsvc-dashboard` (Frankfurt, Node 22.x).
- **The first deploy failed for `/`.** Vercel matched the root against the filesystem and served
  the static CSR shell, `index.csr.html`, so the home page was never server-rendered. `/about`
  was fine.
- **The fix:** `routes` sends `/` to the function first, then real files, then everything else to
  the function.
- **The second deploy passed all four criteria:** both routes rendered on the server with Node
  v22.24.0, a repeat request was `x-vercel-cache: HIT`, and static files never reached the
  function.

| Invocation | Active CPU |
|---|---|
| Cold | 210 ms |
| Prewarmed | 320 ms |
| Hot | 56 ms |

Peak memory was 199 MB.

## Entry 34: The snapshot cut to 20, the dashboard's data layer, and the CI web job (8b-2)

**Snapshot 20, not 50** (the review's change 1, my decision). Every snapshot event counts toward
the 30,000-message daily cap, so 50 allowed at most 600 page views a day; 20 allows about 1,500.
The test checks the snapshot is the newest 20, oldest first, and that it adds 20 to the count.
Setting the constant back to 50 fails it. ADR-016 D7 records the change.

**The data layer, in `web/src/app/services`:**
- `ApiConfig`: the API's URL from `FRAUDSVC_API_URL` on the server, passed to the browser through
  `TransferState`.
- `ApiClient`:
  - maps each response to what the page shows: ok, paused on a 429, waking on a timeout, a
    network error or a 5xx, and failed on anything else;
  - the server waits 1.5 s and never asks for alerts;
  - the browser asks for 50 alerts.
- **Transfer cache:** HTTP's transfer cache hands only stats and model to the browser.
- `LiveFeed`:
  - the socket, browser only, with snapshot then live;
  - a new pass clears the feed, and late events from an older pass are dropped;
  - never reconnects after `limit`; after 1013, only when Try again is pressed;
  - backoff of 1, 2, 4, 8, 16, then 30 s, giving up after 2 minutes;
  - a heartbeat every 60 s.

A browser can't see the HTTP status of a refused handshake, so a 403 for a wrong origin backs off
and gives up like any failed connect. The plan's "no reconnect after a 403" can't be told apart
in the browser.

**Tests:** 22 Vitest tests. Four mutants, each one rule removed, were each caught:
- the late-pass drop;
- the server-render guard;
- the 1013 handling;
- the server's no-alerts rule.

**CI `web` job:**
- Node from `web/.nvmrc`, with `scripts/check-node.mjs` failing below 22.22.3;
- `npm ci`, then a step that fails on `[innerHTML]` or `bypassSecurityTrust` in `web/src`;
- `npm audit --omit=dev --audit-level=high` gating, with exceptions in `web/AUDIT_EXCEPTIONS.md`
  (none today); the full audit reported only;
- the unit tests, then `ng build`.

## Entry 35: CI split into two parallel Python jobs (step 8b, before 8b-3)

The review passed 8b-2. It noted that the same tests had taken 64, 71, 104 and 73 s on different
runners, close to the 120 s limit, and asked for a split before 8b-3.

**The split.**
- `test-core` runs everything not marked `redis`, with `RUN_SLOW_TESTS=1`, plus ruff.
- `test-redis` runs the `redis` tests against the Redis 7.0.15 service.
- Each has its own 90 s warning and 120 s limit, through `scripts/ci_timed_pytest.sh`. The script
  also fails on any skipped test.
- `suite-complete` runs after both. It fails unless their passed counts add up to
  `pytest --collect-only`'s total, 369 today.
- The two selections are complements, so a test with a new marker still lands in `test-core`.
  The check catches a selection drifting: `-m "not redis and not slow"` in `test-core` gave 276 +
  92 = 368, which it rejects.

**First run (`88383ab`):**

| Job | Time |
|---|---|
| `test-core` | 277 passed, 26.7 s |
| `test-redis` | 92 passed, 39.6 s |
| `web` | 18.8 s |
| Whole run, wall clock | 77 s |

The single job before it took 72 to 104 s for pytest alone.

**Also:**
- **`test_same_seed_gives_identical_output`** generates twice from a 30-account population instead
  of regenerating the module's 400. A determinism test has to generate twice, so it can't just
  compare against the fixture.
- **The web job's raw-HTML check** (`web/scripts/check-no-raw-html.sh`) now catches `innerHTML`,
  `outerHTML`, `insertAdjacentHTML`, `bypassSecurityTrust` and `document.write`, in templates and
  in TypeScript. A component that sets `nativeElement.innerHTML` fails it.
- **The web job's time budget:** warn at 90 s, fail at 180 s.

## Entry 36: The dashboard page, and hidden tabs paused (step 8b, commit 8b-3)

**The page** replaces the spike's home route at `/`. It is one standalone `OnPush` component with
signals, plain CSS, and one hand-written SVG chart:
- **Header:** the title, the simulated clock (the newest event's time, or `/stats`'
  `last_occurred_at` before events arrive), and a "Replay N" badge from the second pass on.
- **One notice line** saying why live data isn't flowing, if it isn't:

  | Case | Line | Button |
  |---|---|---|
  | `limit` | "starts again at 00:00 UTC (HH:MM your time)" | none |
  | `full` | the demo is full | Try again |
  | `gave-up` | the server didn't answer | Try again |
  | `paused` | the hidden-tab line | none |
  | waking | the waking line | none |
  | a REST 429 | "Live data is paused until 00:00 UTC" | none |

  A server render that timed out shows the waking line only until the socket is live.
- **Tiles:** events in the window, flagged and flag rate from `/stats`. Scoring time p50 and p99
  comes from the feed's `score_latency_ms`, labelled "last N events".
- **Chart:** anomaly scores of the feed's events, oldest left, flagged dots in the alert colour,
  and the model's threshold as a dashed line. The `aria-label` and caption say the same in
  words.
- **Live feed:** time, amount, channel, category, score and flag, newest first.
- **Alerts:** live flagged events merged with the 50 from REST, newest first, without repeats,
  each with its rule codes and model score. A new pass clears the REST alerts.
- **Model card:** version, trees, threshold, train and test dates, and the offline results table
  with its synthetic-data note.

**Hidden tabs** (the 8b-2 review, section 3):
- `LiveFeed` listens to the Page Visibility API.
- After 60 s hidden, it closes the socket normally and shows "Paused while this tab is in the
  background".
- Visible again, it reconnects, except after `limit`.
- Five tests: 59 s stays open, 60 s closes and stays paused, visible reconnects, a short hide
  resets the clock, and nothing after `limit`.
- Making it ignore visibility fails two of them.

**Tests:** 43 Vitest tests. Three mutants were caught: alerts without the de-duplication, the
waking line shown while live, and alerts fetched on the server. The waking-while-live mutant
first survived, which is how a test for it was added.

**Checked against the local demo:**
- Uvicorn and the demo process were on the sandbox's Redis, and the SSR server ran with
  `FRAUDSVC_API_URL`.
- A server render took 0.2 s and carried the stats and the model card in the HTML.
- With an unreachable API, the page rendered with the waking line and empty tiles.
- A WebSocket viewer got a 20-event snapshot, then live events.

## Entry 37: Server render hardening, and ADR-017 (step 8b, commit 8b-4)

**Degraded pages are cached for 30 s.** The 8b-3 preview showed the problem: a page rendered
while the API slept was cached `public, s-maxage=300, stale-while-revalidate=600`, so the waking
line could be served to everyone for 15 minutes after the API woke. Now the server route sets the
normal value, and the dashboard lowers it to `public, s-maxage=30` through Angular's
`RESPONSE_INIT` when the server's stats or model fetch didn't return data (timeout, 429 or 5xx).

**Security headers** (the review's change 4), added in `server.ts` to every rendered page: a CSP with
script hashes, `frame-ancestors 'none'` and `connect-src` limited to the site and the API's
origins; `nosniff`; `strict-origin-when-cross-origin`; and no `X-Powered-By`.
- Angular's `autoCsp` was the first try. Angular 22.3 refuses it with SSR ("Cannot set both SSR
  and auto-CSP at the same time").
- A nonce would be cached with the page by the CDN, so `server.ts` hashes each inline script in
  the render instead. That costs about 0.02 ms a page.

**Also:** proxy headers trusted are only `x-forwarded-proto` and `x-forwarded-host`; hashed JS
and CSS get a one-year `immutable` cache in `vercel.json`.

**Tests:**
- Three new Vitest tests for the cache time (46 in all). Narrowing the rule to "failed" only
  fails two of them.
- `web/scripts/ssr-smoke.mjs`, a new CI step: it starts a fake API and the built server, and
  checks 20 things across a healthy API, a 429, a 2.5 s timeout and the About page, including the
  cache header, every security header, that every inline script matches a hash in the CSP, that
  the timed-out render still returns within 2.4 s, and that the server never fetched alerts or
  opened a WebSocket.

**ADR-017** records the dashboard's decisions: the server fetch, the cache table, the headers, the
corrected socket table (a 403 backs off like a drop), hidden tabs, the Node pin, the ignored build
step, and the spike's measurements.

## Entry 38: A livelier dashboard, light and dark themes, and a sample-data view (step 8b-5)

I looked at the 8b-3 preview and found it plain, with two bare links at the top. I asked for a
page with personality that pulls people in, and for light and dark modes. The 8b-3 review
asked for three accessibility and correctness items in the same commit.

**The page:**
- A sticky top bar: a shield logo, Dashboard and "How it works" as pill tabs, and a sun/moon switch.
- A hero that says what you're watching, with a status light (Live, pulsing; Waking; Paused; Done
  for today; Sample data) and the simulated clock.
- Tiles that move: "+N since you arrived" for events and flags, the flag rate labelled with its
  window and the offline test rate, and the median scoring time with its p99.
- The chart shades the band above the threshold, joins the dots with a faint trace, and opens an
  event when a dot is clicked.
- The feed: rows slide in, categories and channels in plain words ("Money transfer", "Card in
  store"), a score bar, a "Flagged" chip, an All/Flagged filter and a Pause button that freezes the
  table while the socket keeps running.
- Alerts as cards with their rules named ("R001 Velocity burst") and the model score.
- A detail panel for any event: amount, verdict in words, a score gauge against the threshold,
  each rule with its severity and detail, and the transaction's facts.
- "How it works" replaces the spike's About page: four steps from generator to dashboard.

**The review's items:** a polite live region with a summary at most every 10 s; colour contrast
measured and gated in CI (`check-contrast.mjs`, 78 pairings, both themes); amounts in their own
currency.

**The sample-data view** (`/sample`) plays 420 recorded events in the browser. It exists so the
populated page can be seen before 8c, and so a visitor isn't left staring at "waking".

**Tests:** 75 Vitest tests, up from 46. Mutants caught: dividing every currency by 100, removing
the "Flagged" chip, counting the server's snapshot as arrivals, and two contrast mutants (a lighter
secondary text fails 7 pairings; a changed dark token fails the drift check). The SSR smoke test
gained a sample-view check (21 in all).

**Not checked in a browser by this commit:** the build ran without one. The preview's `/sample`
page was for my own look, and the visual-review gate in 8c stands.

## Entry 39: 8b polish, from the visual review (step 8b, closes it)

I took screenshots of `/sample` on the preview, desktop and phone, both themes, and the review
reviewed them. The design passed; these were fixed in `step8b-polish`:
- **Round dots:** the chart drew a fixed 640-wide picture stretched to the card, so dots became
  ovals on wide screens. It now measures its own width.
- **The feed fits:** the channel moved under the merchant; below 640 px each event is a two-line
  row, with no sideways scrolling; the Flagged chip fits at laptop widths.
- **No repeats:** both feeds drop a transaction already shown. The repeats in the full-page captures
  were the capture tool, not the data, but the snapshot-then-live boundary could cause them for
  real.
- **The detail panel is a proper dialog:** focus kept inside, given back to the opener.
- **Smaller items:** the model table's header is plain, not sticky; an empty chart says "Waiting for
  the first events"; the theme survives blocked storage; the sample's model is checked against
  the API's; the sample banner can't be dismissed; `/sample` is proven to make no requests.

Tests: 91 Vitest, 23 smoke checks.

## Entry 40: production never tries localhost (step 8c-1)

My Incognito console on production showed every visitor's browser trying `localhost:8000`:
no API address is set on Vercel yet, and the app fell back to the development default. Now, in
production with no `FRAUDSVC_API_URL`, nothing is fetched and no socket opens; the page says it
can't connect and offers the sample data (ADR-017 D20). The same commit narrows the allowed hosts
from all of `*.vercel.app` to this deployment's own names, read from Vercel's variables at run
time (D21).

Tests: 102 Vitest (11 new), 30 smoke checks (7 new: production with no API, and allowed hosts).
Mutants caught: the old fallback in production; a feed that ignores the missing address; a client
that still sends the request; a dashboard that misses the no-API line on the server render; a CSP
that still names localhost; `*.vercel.app` back in the build list.

## Entry 41: the demo opens at 08:00, and the sample recorded again (step 8c-2)

I chose 08:00 for the demo's start. The timeline now cuts at day 14, 08:00 UTC; the night of
day 14 joins the warm-up (ADR-015 Amendment 1). `scripts/measure_start.py` scores the first
published events with the scorer's own features, rules and model:
- the old 00:00 start opened on a card-testing burst: 11 of the first 19 events flagged (57.9%);
- the 08:00 start's first hour is 42 ordinary events, none flagged, and the first flag is event
  141, about 2 min 20 s in at 1 a second; over the first 1,000 events, 1.6% flagged.

The sample-data view was recorded again from the 08:00 start with `scripts/record_sample.py`
(now in the repo instead of my sandbox): the real demo against a local Redis, watched over its
WebSocket, 1,000 events, 16 flagged. With only two flags in the first 420 events, 1,000 keeps the
view interesting; the lazy chunk grows from 22 KB to 78 KB compressed. Playback starts just before
the first flag, so a visitor sees one within about 5 s (ADR-017 D14).

The plan's change 6 (hide the repo link while the repo is private) needed no code: the site has
no link to the repo.

Tests: Python 1 new (the 08:00 cut); Vitest 103 (1 new: the first flag within 9 steps); smoke 30.

## Entry 42: the deploy files (step 8c-3)

Nothing is created on Render yet. This commit adds what the deploy needs, for the review
first (ADR-015 Amendment 2):
- `requirements.lock` is runtime only, and `requirements-dev.lock` adds the test and lint tools.
  A fresh venv with only the runtime file installs cleanly, trains and checks the model, and runs
  the demo with Render's settings.
- `render.yaml`: one free Frankfurt service that deploys `main` once its checks pass, and whose
  build trains and checks the model.
- `Settings` no longer shows the Redis URL in its `repr`, and a test proves the password never
  reaches the logs or the API's responses.
- `keepalive.yml` calls `/ready` weekly, once the repository variable `DEMO_URL` is set.
- The README explains how to run the project locally, how it's hosted, and how to recover if the
  database is deleted.

Tests: Python 6 new (two lock checks, the `repr`, the password check on two entry points, and
the service's remote-Redis switch not opening the test suite to a remote database).

## Entry 43: deploy prep, first commit (step 8c-4)

- **Secret-scanner alert, 24 Dec.** GitGuardian flagged a "Generic Password" in
  `tests/test_secrets.py` at 0f94b63; it was a made-up test value against a refused local port,
  not a credential, so nothing needed rotating, and 6ebaec8 makes it a random value per run.
- The two older test URLs with fake passwords (`test_redis_rule.py`, `test_settings.py`) now
  build theirs the same way. A one-time scan of every blob in the history with detect-secrets
  1.5.0 found only those three test placeholders, hex hashes and npm integrity hashes.
- With no API configured, the dashboard's tiles show a dash instead of the loading dots.
- My laptop run of 6ebaec8 failed the two password tests: they looked for Linux's
  "Error 111", and Windows words a refused connection as "Error 22" or WinError 10061. They now
  look for the refused address or `ConnectionRefusedError`, which both systems print. CI runs on
  Linux only, so the laptop run is the one that catches wording like this.
- ADR-015 Amendment 2 records that `FRAUDSVC_API_URL` is set on Vercel for Production only.

Tests: Python, none new (two existing tests now use random passwords; mutants still fail them).
Web 1 new and 1 extended (dashes with no API, dots while the server wakes).

## Entry 44: the suite runs on Windows in CI (step 8c-4)

- New `test-windows` job (the 8c-4 review, section 2): Windows Server 2025, Python 3.13,
  `pytest -m "not redis"` with slow tests on, the same timer and limits. `suite-complete` checks
  it passed as many tests as `test-core`. My laptop run still gates the merge.
- Its first run passed 284, like `test-core`, but took 101 s, over the 90 s refactor trigger. The
  demo case of the password test took 66 s. Cause, found with a one-off Windows run of the demo
  alone (it exits in 3.6 s there): the test sent the demo's output to a pipe it didn't read until
  the end. The demo's start-up traceback is about 5 KB, more than a Windows pipe holds, so the
  demo blocked writing it and was stopped at the test's 60 s deadline, with the traceback's last
  line unwritten. That is also why the laptop's output at 6ebaec8 lacked that line. The output
  now goes to a file, and the test checks redis-py's "connecting to 127.0.0.1:1", which both
  systems print once the line is written. A first fix that blamed Windows' slow refused
  connections (4c31d18) was wrong and is undone here.

## Entry 45: the demo is live (step 8c-4)

- Redis Cloud Free in Frankfurt, the Render service from `render.yaml`, and `FRAUDSVC_API_URL` on
  Vercel for Production. ADR-015 Amendment 3 records the settings, the first deploy's timings and
  two surprises (a redeploy that skipped itself, and a Render restart set off by Vercel's check).
- First live check in a browser: status Live, 44 events in about a minute, scoring median 59.8 ms
  and p99 162.1 ms over those 44. Redis is in the same city, so most of that is likely the free
  server's 0.1 CPU; the measurements split it.
- The summary tiles stayed at 0 on a fresh server (ADR-017 D22); they now refresh every 15 s
  while live.

Tests: web 4 new (refresh while live, none while not live, a failed refresh keeps the counts, no
refresh with no API, on the sample page or on the server). Mutant: tiles ignoring the refresh
fails one.

## Entry 46: two corrections, and the restart says so (step 8c-4)

- The review of the live deploy caught two guesses in my status: the free plan has no TLS
  at all (Redis's documentation), and Render's self-redeploy did not seed again (the logs show
  one seeding, by the first instance). ADR-015 Amendment 3 carries a Correction.
- A restart now logs "resuming at cursor N, pass P: state kept, no seeding". The restart test
  checks that line and that nothing seeded. Mutant (always seed) fails it.
- ADR-017 D22 now has the refresh's cost: about 2 MB a day at the message cap.

Tests: Python, one extended (the restart's log line).


## Entry 47: CI runs the Redis tests on Redis 8 too (step 8c-4)

- New job `test-redis-8`: the redis-marked tests against `redis:8.8.6`, the newest 8.8 patch and
  the demo host's version, beside `test-redis` on 7.0.15 (the 8c-4 review, section 3).
  `suite-complete` checks that both pass the same number of tests. 7.0.15 stays while the sandbox
  runs it; dropping it later is a decision of its own. A separate job rather than a matrix,
  because matrix legs share one output and the counts have to be compared.

## Entry 48: the scorer says where its time goes (step 8c-4)

- For the live measurements (the 8c-4 review, section 3): every 100 scored events the
  scorer logs one line, "scoring time over 100 events, p50/p95 ms: redis reads …, features and
  rules …, model …, write …". Each event's `score_latency_ms` already holds the total of the
  first three; the write was outside it. The event schema is unchanged.

Tests: Python 3 new (two for the line's arithmetic, no Redis; one that the scorer logs it once
per 100 events, Redis). Mutant (`>` for `>=`) fails the Redis one.

## Entry 49: no light flash before the dark theme (step 8c-4)

- I saw the live page paint light for a moment, then turn dark. Cause: critical-CSS inlining
  kept only the global rules matching the server's HTML (no `data-theme` there) and deferred the
  full stylesheet past the first paint. Production now turns that inlining off, so the 2.4 KB
  sheet loads before painting. ADR-017 D23.

Tests: two new SSR smoke checks (the stylesheet isn't deferred; it holds the dark rules). With
inlining back on, the first fails.

## Entry 50: CPU time next to wall time in the scorer's timing line (step 8c-4)

- The first live lines showed the model step at about 95 ms of wall time, against about 2 to 20 ms
  in the sandbox, while Render's 5-minute CPU average stayed at 0.014 to 0.02 of a 0.15 limit.
  The review's hypothesis: CPU quota throttling. To test it, the line now ends with the scorer
  thread's own CPU time (`time.thread_time`) for the model and the write: "; scorer thread cpu
  p50/p95 ms: model …, write …". Wall time far above CPU time means the thread was waiting.
- ADR-015 Amendment 3, Correction 2: the live CPU limit is 0.15 (Render's metrics), not 0.1.

Tests: one new pure test (wall and CPU columns are separate), one new Redis test (a model step
that waits 40 ms shows 40 ms of wall time and under 20 ms of CPU), two extended. Mutant (CPU
measured with the wall clock) fails the Redis one.

## Entry 51: the live measurements, and ADR-015 and ADR-017 accepted (step 8c-4)

- ADR-015 Amendment 4 holds the deploy day's measurements, each with its source: the scorer's
  timing lines, Render's CPU, memory, bandwidth and deploy records, and the Redis Cloud graphs.
- The live model step: about 16 to 18 ms of the scorer thread's CPU, and up to about 100 ms of wall
  time. The gap is the thread waiting, which fits throttling under Render's 0.15 CPU limit. The
  model stays at 200 trees.
- ADR-015 and ADR-017 move to Accepted after the screenshot and console check on production.

Docs only; no test change.

## Entry 52: the throttling wording, and D6 on covered windows (step 8c-4)

- The review of the CPU result: proven, the thread waits rather than computes; not proven,
  why. ADR-015 Amendment 4 now names both candidates: CPU throttling (most consistent, with the
  bursting wrinkle) and the GIL (less likely).
- ADR-017 D6: a window covered by another window counts as hidden in Chromium on Windows, so the
  pause can start without switching tabs.
- Lessons row 31 (in the project's working files): a wrong skipped count in a laptop
  expectation; any mismatch stops a merge until it's explained.

Docs only; no test change.

## Entry 53: stats tiles that never sit on "…", and a quiet socket close (step 8c-4)

- The gate review found the phone-size dashboard with three stats tiles on "…" while the
  feed read Live. The code had a real gap: after a failed server-render stats call, the browser
  only asked again while live, and an error showed the loading dots. Now an error shows "—", the
  page retries every 15 s while nothing has loaded (not from a paused tab or after the day's
  limit), and it asks at once when the feed turns live. ADR-017 D24. The exact cause of that one
  screenshot isn't proven; the Render logs show no visitor request in that window.
- Leaving the dashboard before its socket connected logged a Chromium warning. The feed now
  closes a connecting socket once it opens, with nothing handled in between. ADR-017 D25.
- ADR-015 Amendment 4: the first observed wake from Render's sleep (start command to Uvicorn,
  40 s).

Tests: web 6 new, 1 changed (a 429 now shows a dash), 114 in all. No Python change.


## Entry 54: the demo's own flag rate, and a test that Live can't outlive the server (step 8d)

- `scripts/replay_demo_pass.py` replays one whole pass of the hosted demo in memory: the same
  timeline (300 accounts, seed 44, from day 14 at 08:00 UTC), the same warm-up (9,833 events, the
  number the hosted seeding logged), and the model the host reports (`41f859989560`, threshold
  0.573152593859). One pass scores 31,985 events and flags 457, 1.43%: 15 by the rules only, 272
  by the model only, 170 by both. That is the number to set beside the offline 1.37%, which came
  from 6,000 accounts, not 300. A 500-event window on the dashboard swings around it (1.60%,
  1.80%, 3.60% were seen on 25 Dec) when it lands on an injected burst.
- The review asked for a test that the Live badge can't stay on after the server goes away. There
  wasn't one: the existing drop tests closed sockets that had never opened. Three new cases: an
  open, live socket closed with 1001, 1006 or 1012 moves the feed to `waking` and reconnects.
  Mutant (stay `live` on a close) fails all three.

Tests: web 3 new (117 in all). No Python test change.

## Entry 55: the demo's flag rate, checked against the right file and the right days (step 8d)

The review of entry 54 asked for three things before the article quotes the number.

- **Same file, not just the same label.** `replay_demo_pass.py` now hashes
  `artifacts/isolation_forest.joblib` itself and refuses unless the first 12 characters are the
  hosted `41f859989560`, then lets `load_model` hash it again against the card. The hosted label is
  the same thing: the card's `sha256` is the file's hash, and `load_model` refuses to start the
  scorer when they differ. With the version changed by one character, the script refuses (exit 1).
- **Anyone can reproduce it.** Two runs print the same bytes (compared with `cmp`). The command and
  its whole output, in the sandbox on 27 Dec 2026:

```
python scripts/replay_demo_pass.py
model file sha256 41f85998956036acc21ab5ba7092b132ed43237bce99346eb0916d548cdaa6b1
threshold 0.573152593859
accounts 300, seed 44; warm-up events 9833
one pass: 2026-01-19 08:03 to 2026-03-05 22:59 UTC
  scored                31985
  flagged                 457    1.43%
    rules only             15    0.05%
    model only            272    0.85%
    both                  170    0.53%
test days only: 2026-02-14 to 2026-03-05 22:59 UTC
  scored                13901
  flagged                 170    1.22%
    rules only              4    0.03%
    model only            103    0.74%
    both                   63    0.45%
```

- **What 1.37% covers.** It is the combined row (either signal) in docs/RULES_AND_SCENARIOS.md:
  3,849 alerts in 281,325 events, 1.368%, over the test days only (14 Feb to 5 Mar 2026), with
  6,000 accounts and seed 42. The demo's whole pass covers more days (19 Jan from 08:00 to 5 Mar)
  and fewer, different accounts (300, seed 44). Over the same test days the demo flags 1.22% (170 of
  13,901). Its higher whole-pass rate, 1.43%, comes from the earlier days.

So the honest sentence for the article: over the evaluation's test days the hosted demo flags
1.22% of events, against 1.37% offline; the population is 300 accounts and seed 44, against
6,000 accounts and seed 42. Over one whole pass of the demo it is 1.43%.

Tests: no change (the script is checked by running it, as above).

## Entry 56: how far the demo's 500-event flag rate swings, and the replay against the phone (step 8d)

My phone showed a flag rate of 4.20% then 5.00% (the review's check A file), against 1.43% for a
whole pass. The review asked for that to be measured, not explained. `replay_demo_pass.py` now also
counts the flags in every 500-event window of the pass (the API's window, `WINDOW_EVENTS`), the
injected scenarios behind the flags in the busiest one, and the windows ending at the phone's two
readings. Two runs print the same bytes. The command and the new part of its output, 27 Dec 2026:

```
python scripts/replay_demo_pass.py
every 500-event window in the pass (31486 of them), flagged count
  median 5 (1.00%)
  95th percentile 19 (3.80%)
  maximum 26 (5.20%), first reached by the window 2026-01-25 10:12 to 2026-01-26 07:47 UTC
  flagged events in that window, by what the generator injected:
    velocity_burst        23
    normal                 2
    account_drain          1
phone readings against the window ending at the last event at or before that minute
  2026-01-23 11:06 UTC: replay 25 of 500, phone 21
  2026-01-23 11:22 UTC: replay 25 of 500, phone 25
  flagged events in the replay's window at the last reading:
    card_testing          20
    normal                 3
    shopping_burst         2
```

- **Swing.** The median window holds 5 flags (1.00%), the 95th percentile 19 (3.80%) and the
  maximum 26 (5.20%). A reading of 4 to 5% is in the top 5% of windows, not outside the range. The
  busiest window is one velocity burst (23 of its 26 flags); the phone's window at 11:22 is one
  card-testing burst (20 of 25). A 500-event window at about one event a second holds a burst for
  over 8 minutes, so one burst moves the tile by several points.
- **Phone against replay.** At 11:22 the two agree: 25 and 25. At 11:06 they don't: the phone
  showed 21 and the replay has 25 for every window ending from 10:50 to 11:25. The replay's
  window did hold exactly 21 earlier that simulated day (03:21 to 08:47, and 09:20 to 09:24).
  The likely cause is the page, not the scorer. The tiles start from the stats the server
  rendered into the page. Vercel's CDN keeps a page for 300 s and serves it stale for up to 600 s
  more (`PAGE_CACHE_CONTROL`, web/src/app/cache-policy.ts). The browser's first own fetch of
  `/stats` comes 15 s after the page loads (`STATS_REFRESH_MS`). The first screenshot was taken
  9 events after arrival, so before that fetch. My laptop check had loaded `/` about four
  minutes before. **Not proven:** I didn't see that request's cache headers.

Tests: no change.

## Entry 57: the tiles ask for fresh counts at start, and a way to read the page and the API together (step 8d)

The review approved the fix proposed in entry 56 and asked for a way to test the cached-page explanation.

- **The fix (ADR-017 D26).** The dashboard now asks for `/stats` as soon as it starts in the browser,
  past hydration's transfer cache (`transferCache: false`). Without that option, the call would
  get the server render's copy back: Angular serves cached responses until the app is stable. The
  tiles still paint from the server render first, and the 15 s refresh is unchanged. Web tests:
  5 new, 122 in all. Mutants are listed in D26.
- **`scripts/read_live_stats.py`.** Standard library only. It fetches the dashboard page and the
  API's `/api/v1/stats` at the same moment, then prints the page's cache headers (`x-vercel-cache`,
  `age`), the stats the render put in the page (the `/api/v1/stats` entry in `ng-state`), and the
  API's own stats. With `--api-only --times 3 --every 30`, it takes three API readings for the
  replay comparison. Two Python tests check the page parsing on the shape a production build
  renders. With no network, nothing else runs.
- **`replay_demo_pass.py --at TIME`** prints the replay's window ending at the last event at or
  before that time, with its first and last event times. So an API reading can be matched on its
  `first_occurred_at` and `last_occurred_at` as well as on its count. The default output is unchanged
  byte for byte (checked with `cmp`).

Python tests: 2 new. Without Redis: 288 passed, 95 skipped. With Redis and slow tests: 383 passed.

## Entry 58: the replay against live, check C, and the page cache settled (step 8d)

Live checks on 27 Dec 2026, with main at `ad26b91` (Vercel production ready at 18:30 UTC; Render
live at 18:34:47 UTC, both read through the providers' APIs). After this entry, live
verification for step 8 is closed.

- **Replay against the live scorer: four readings, four exact matches.** I ran
  `read_live_stats.py` once before the merge and `--api-only --times 3 --every 30` after it,
  with the dashboard open so the demo was publishing. For each reading, `replay_demo_pass.py
  --at <last_occurred_at>` gave the same flagged count and the same first and last event:

  | Reading (UTC) | Flagged of 500 | Window (simulated, Jan 2026) |
  |---|---|---|
  | 18:29:36 | 4 | 23rd 09:39:21 to 23rd 19:29:25 |
  | 18:34:54 | 3 | 23rd 10:49:40 to 23rd 21:27:00 |
  | 18:35:25 | 3 | 23rd 11:38:12 to 23rd 23:22:16 |
  | 18:35:56 | 7 | 23rd 12:24:02 to 24th 04:42:30 |

  The offline replay matched the live scorer's window counts, with the same first and last event,
  at every reading I took (n = 4). The merge didn't touch the scorer, so the pre-merge reading
  counts.
- **Vercel caches the page, and the cached page carried old counts.** Two readings 12 s apart,
  19:15:45 and 19:15:57 UTC: `x-vercel-cache HIT`, `age 281` then `293`, page rendered at
  19:11:05. The stats inside the page showed 5 flagged with the window ending 24 Jan 15:18:52; the
  API showed 1 flagged, ending 18:15:11. So ADR-017's cache policy works as written. The
  earlier MISSes each followed a gap longer than the copy's freshness. In the 19:06/19:07 pair,
  Render was asleep, so the first render carried no stats, got the degraded `s-maxage=30`, and
  the second request came 64 s later. My output for that pair:

  ```
  reading 1 at 2026-12-27 19:06:45 UTC
    page  x-vercel-cache MISS, age 0, cache-control public, date Sun, 27 Dec 2026 19:06:48 GMT
    page  stats: none in the page
    api   stats: 500 events, 7 flagged, window 2026-01-23T23:47:58Z to 2026-01-24T15:12:14Z, pass 1
  reading 1 at 2026-12-27 19:07:49 UTC
    page  x-vercel-cache MISS, age 0, cache-control public, date Sun, 27 Dec 2026 19:07:50 GMT
    page  stats: 500 events, 7 flagged, window 2026-01-23T23:47:58Z to 2026-01-24T15:12:14Z, pass 1
    api   stats: 500 events, 7 flagged, window 2026-01-23T23:47:58Z to 2026-01-24T15:12:14Z, pass 1
  ```

  The first page had no stats in it (most likely the server render's 1.5 s wait for the sleeping Render ran out), which
  is the render that gets `s-maxage=30`; 19:06:48 + 30 s = 19:07:18, before the second request
  at 19:07:49. Vercel's docs say it consumes `s-maxage` (Caching >
  Cache-Control headers: "Vercel consumes s-maxage, so the browser receives cache-control:
  public, max-age=0, must-revalidate"). The browser-side header here reads `public` only, so the docs'
  example doesn't match this site exactly. The server's own header, seen on a local production build,
  is `public, s-maxage=300, stale-while-revalidate=600`.
- **Check C (19:17 UTC, Incognito): one `stats` request about 3 s after load.** The page
  carried stats (it was served from a cached or freshly rendered copy with the API awake), so
  the old no-stats path couldn't fire; the request is D26's start-up ask. Whether the tiles
  replaced cached counts isn't shown, because the copy's age at that load wasn't captured: the
  copy rendered at 19:11:05 was fresh until 19:16:05 (19:11:05 + 300 s), and the load came about
  55 s after that, so it was either served `STALE` or rendered again. (An earlier draft of this
  check said the copy was still fresh; the review caught the subtraction, lessons row 33.)
- **The phone's 21 at 11:06 (entry 56):** well supported, not proven for that one request. The
  mechanism, a cached page carrying older stats, is now seen on live, and D26 removes it for
  visitors.

No code change. Tests unchanged: 288 passed, 95 skipped without Redis.
