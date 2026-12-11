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

Reviewing the feature spec before writing code, we found that amount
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
fraud injection, so we can see what ordinary behaviour looks like first.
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
