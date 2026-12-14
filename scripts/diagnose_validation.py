"""Read-only diagnosis of the two weak spots in the step 6 ablation, on VALIDATION rows only.

1. Drain: is the model's drain recall limited by the z-score baseline? This closes, or reopens,
   ADR-013 D6's trigger. A missed drain is one neither signal alerted on.
2. Travel: which features drive the model's alerts on legitimate rows?

Validation, not test: any rules-v2 or baseline change these findings lead to must not be informed
by test, which was read once for the headline. The script only reads; it changes no code in src/,
no model and no rules. It loads the frozen model through the checked loader and recomputes the
threshold first, exactly as run_ablation.py does.
"""

import hashlib
import sys
import time
from itertools import pairwise
from math import log1p
from pathlib import Path

import numpy as np

from fraudsvc.core.features import FEATURE_NAMES
from fraudsvc.core.rules import DRAIN_MIN_HISTORY, DRAIN_ZSCORE
from fraudsvc.evaluation.harness import (
    ADR013_PLAN,
    SCENARIOS,
    Split,
    freeze_threshold,
    score_accounts,
)
from fraudsvc.producer.population import GeneratorConfig
from fraudsvc.producer.truth import Scenario
from fraudsvc.scorer.model import anomaly_scores, load_model, model_alerts

ARTIFACTS = Path(__file__).resolve().parents[1] / "artifacts"
CONFIG = GeneratorConfig(n_accounts=6000, days=60)

# The drain verdict rule, fixed by Chat 2's review before this version was run. "The z-score
# limits the model's drain recall" is YES when the model's catch rate in the z >= 3.5 bands
# combined is at least double its rate in the z < 3.0 bands combined, and the z >= 3.5 group
# holds at least 10 events. INCONCLUSIVE when either group has fewer than 10 events. NO
# otherwise. Model alone: the rules are left out, because R005 fires only at z >= 4 and would
# make the answer true by construction.
Z_BAND_EDGES = (2.5, 3.0, 3.5, 4.0)
HIGH_Z = 3.5
LOW_Z = 3.0
RATE_RATIO = 2.0
MIN_GROUP_EVENTS = 10

# Distance from home, in km, for the travel bands. The feature is log1p(km).
DISTANCE_BANDS_KM = (0, 50, 300, 1000, 3000)


def column(name: str) -> int:
    return FEATURE_NAMES.index(name)


def score_sha256(scores: np.ndarray) -> str:
    """SHA-256 of the float64 scores, little-endian, so two machines can prove bit-identity."""
    return hashlib.sha256(np.ascontiguousarray(scores, dtype="<f8").tobytes()).hexdigest()


def alert_sha256(scores: np.ndarray, threshold: float) -> str:
    """SHA-256 of the alert decisions as uint8. Unlike the score hash, this must match across
    machines: raw scores differ in their last bits between Windows and Linux (ADR-013
    Amendment 1), but if these hashes match, every alert decision is identical."""
    alerts = model_alerts(scores, threshold).astype(np.uint8)
    return hashlib.sha256(alerts.tobytes()).hexdigest()


def print_cross_machine_checks(scores: np.ndarray, split: np.ndarray, threshold: float) -> None:
    """The checks Chat 2 asked for after the score hashes differed between machines."""
    validation = split == Split.VALIDATION
    test = split == Split.TEST
    print(f"validation alert sha256 {alert_sha256(scores[validation], threshold)}")
    print(f"test alert sha256       {alert_sha256(scores[test], threshold)}")
    # The threshold is itself a validation score (np.quantile with method="higher"), so the
    # smallest margin over all rows is always 0. Count the rows sitting exactly on it, which
    # alert on both machines because each machine's threshold is its own copy of that score,
    # and report the smallest margin among the rest.
    distance = np.abs(scores[validation | test] - threshold)
    print(f"rows exactly at the threshold, validation and test: {np.sum(distance == 0)}")
    print(f"smallest margin to threshold among the others: {np.min(distance[distance > 0]):.17g}")
    v = scores[validation]
    print(f"validation score sum {np.sum(v):.17g}")
    for q in (0.001, 0.5, 0.985, 0.999):
        print(f"validation score quantile {q:g}: {np.quantile(v, q):.17g}")


def spread(values: np.ndarray) -> str:
    if values.size == 0:
        return "n/a (no events)"
    p10, median, p90 = np.percentile(values, [10, 50, 90])
    return f"median {median:7.3f}  p10 {p10:7.3f}  p90 {p90:7.3f}"


def z_band_labels() -> list[str]:
    edges = Z_BAND_EDGES
    labels = [f"z < {edges[0]:g}"]
    labels += [f"{lo:g} <= z < {hi:g}" for lo, hi in pairwise(edges)]
    labels.append(f"z >= {edges[-1]:g}")
    return labels


def drain_verdict(high_events: int, high_caught: int, low_events: int, low_caught: int) -> str:
    if high_events < MIN_GROUP_EVENTS or low_events < MIN_GROUP_EVENTS:
        return "INCONCLUSIVE"
    high_rate = high_caught / high_events
    low_rate = low_caught / low_events
    return "YES" if high_rate >= RATE_RATIO * low_rate else "NO"


def rate(alerts: np.ndarray, rows: np.ndarray) -> str:
    n = int(rows.sum())
    hit = int((alerts & rows).sum())
    share = f"{100 * hit / n:6.2f}%" if n else "    n/a"
    return f"rows {n:7d}  alerts {hit:6d}  alert rate {share}"


def main() -> None:
    started = time.perf_counter()
    model, card = load_model(ARTIFACTS)
    dates = ADR013_PLAN.dates(CONFIG)
    expected = {"seed": CONFIG.seed, **dates}
    found = {k: getattr(card, k) for k in expected}
    if found != expected:
        sys.exit(f"model card {found} does not match this run {expected}; run train_model.py")

    scored = score_accounts(CONFIG)
    split = ADR013_PLAN.assign(scored.time_ms, CONFIG)
    scores = anomaly_scores(model, scored.features)
    threshold = freeze_threshold(scores, split)
    if threshold != card.threshold:
        sys.exit(f"validation threshold {threshold!r} differs from the card's {card.threshold!r}")
    print(f"threshold {threshold:.12g}, recomputed from validation, identical to the card")

    validation = split == Split.VALIDATION
    print(f"validation score sha256 {score_sha256(scores[validation])}")
    print(f"test score sha256       {score_sha256(scores[split == Split.TEST])}")
    print_cross_machine_checks(scores, split, threshold)
    print("(test scores are hashed and checked against the threshold; nothing below reads test)")

    x = scored.features[validation]
    s = scores[validation]
    fraud = scored.is_fraud[validation]
    scenario = scored.scenario[validation]
    rules = scored.rule_flag[validation]
    model_hit = model_alerts(s, threshold)
    either = rules | model_hit

    z = x[:, column("amount_zscore")]
    new_merchant = x[:, column("is_new_merchant")] == 1.0
    new_device = x[:, column("is_new_device")] == 1.0
    foreign = x[:, column("is_foreign_country")] == 1.0
    home_km_log = x[:, column("log_home_distance_km")]

    # ------------------------------------------------------------------ drain
    drain = scenario == SCENARIOS.index(Scenario.ACCOUNT_DRAIN)
    caught = drain & either
    missed = drain & ~either
    print(
        f"\nDRAIN (validation events, R005 line z >= {DRAIN_ZSCORE:g}, "
        f"history >= {DRAIN_MIN_HISTORY})"
    )
    print(
        f"  events {drain.sum()}  caught by rules {(drain & rules).sum()}  by model "
        f"{(drain & model_hit).sum()}  by either {caught.sum()}  missed by both {missed.sum()}"
    )
    print(f"  amount_zscore, caught  {spread(z[caught])}")
    print(f"  amount_zscore, missed  {spread(z[missed])}")
    gap = threshold - s[missed]
    print(f"  missed: model score    {spread(s[missed])}")
    print(f"  missed: threshold minus score  {spread(gap)}")
    n_missed = int(missed.sum())
    if n_missed:
        print(
            f"  missed: is_new_merchant {new_merchant[missed].mean():.4f}  "
            f"is_new_device {new_device[missed].mean():.4f}"
        )
        # The baseline question in D6 is contamination: an instance's earlier drain events feed
        # the account's Welford baseline before its later ones are scored. Only later events can
        # be affected, so split the missed events by their place in the instance.
        account = scored.account[validation]
        later = np.zeros(len(account), dtype=bool)
        index = np.flatnonzero(drain)
        later[index[1:]] = account[index[1:]] == account[index[:-1]]
        for name, rows in (("first", missed & ~later), ("later", missed & later)):
            print(
                f"  missed, {name} drain event of its instance in validation: {rows.sum():3d}"
                f"  z {spread(z[rows])}"
            )

    # Model alone, by amount z-score band, for drain fraud and for its rent-payment twin.
    rent = scenario == SCENARIOS.index(Scenario.RENT_PAYMENT)
    z_band = np.digitize(z, Z_BAND_EDGES)
    print("\n  MODEL ALONE by amount_zscore band (drain fraud, then its rent_payment twin)")
    print(f"    {'band':18s}  {'drain':>6s} {'caught':>6s} {'rate':>7s}      {'rent':>6s} {'alerts':>6s} {'rate':>7s}")  # fmt: skip
    for i, label in enumerate(z_band_labels()):
        d = drain & (z_band == i)
        r = rent & (z_band == i)
        d_rate = f"{100 * (d & model_hit).sum() / d.sum():6.2f}%" if d.sum() else "    n/a"
        r_rate = f"{100 * (r & model_hit).sum() / r.sum():6.2f}%" if r.sum() else "    n/a"
        print(
            f"    {label:18s}  {d.sum():6d} {(d & model_hit).sum():6d} {d_rate:>7s}"
            f"      {r.sum():6d} {(r & model_hit).sum():6d} {r_rate:>7s}"
        )
    high = drain & (z >= HIGH_Z)
    low = drain & (z < LOW_Z)
    high_n, high_c = int(high.sum()), int((high & model_hit).sum())
    low_n, low_c = int(low.sum()), int((low & model_hit).sum())
    print(
        f"  z >= {HIGH_Z:g} combined: {high_c} of {high_n} caught   "
        f"z < {LOW_Z:g} combined: {low_c} of {low_n} caught"
    )
    verdict = drain_verdict(high_n, high_c, low_n, low_c)
    print(
        f"  verdict, z limits the model's drain recall (rate at z >= {HIGH_Z:g} at least "
        f"{RATE_RATIO:g} times the rate at z < {LOW_Z:g}, at least {MIN_GROUP_EVENTS} events "
        f"in each group): {verdict}"
    )

    # ------------------------------------------------------------------ travel
    legit = ~fraud
    print("\nTRAVEL: model alert rate on legitimate validation rows")
    print(f"  all legitimate          {rate(model_hit, legit)}")
    print(f"  is_foreign_country 0    {rate(model_hit, legit & ~foreign)}")
    print(f"  is_foreign_country 1    {rate(model_hit, legit & foreign)}")
    print("  within foreign rows:")
    print(f"    is_new_merchant 0     {rate(model_hit, legit & foreign & ~new_merchant)}")
    print(f"    is_new_merchant 1     {rate(model_hit, legit & foreign & new_merchant)}")
    edges = [log1p(km) for km in DISTANCE_BANDS_KM[1:]]
    band = np.digitize(home_km_log, edges)
    labels = [f"{lo}-{hi} km" for lo, hi in pairwise(DISTANCE_BANDS_KM)]
    labels.append(f"{DISTANCE_BANDS_KM[-1]}+ km")
    for i, label in enumerate(labels):
        print(f"    home {label:12s}     {rate(model_hit, legit & foreign & (band == i))}")
    far_domestic = legit & ~foreign & (band > 0)
    print(f"  domestic rows more than {DISTANCE_BANDS_KM[1]} km from home: {far_domestic.sum()}")
    twin = scenario >= 0
    print(
        f"  foreign legitimate rows: twin {(legit & foreign & twin).sum()}  "
        f"normal {(legit & foreign & ~twin).sum()}"
    )

    print(f"\nwall clock {time.perf_counter() - started:.1f} s")


if __name__ == "__main__":
    main()
