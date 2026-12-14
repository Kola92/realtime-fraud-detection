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

# Written before the numbers were seen: "clustered" means at least three in four missed drain
# events sit below the R005 z-score line. Every missed event is below the model threshold by
# definition, so the z-score share is the whole question.
CLUSTER_SHARE = 0.75

# Distance from home, in km, for the travel bands. The feature is log1p(km).
DISTANCE_BANDS_KM = (0, 50, 300, 1000, 3000)


def column(name: str) -> int:
    return FEATURE_NAMES.index(name)


def score_sha256(scores: np.ndarray) -> str:
    """SHA-256 of the float64 scores, little-endian, so two machines can prove bit-identity."""
    return hashlib.sha256(np.ascontiguousarray(scores, dtype="<f8").tobytes()).hexdigest()


def spread(values: np.ndarray) -> str:
    if values.size == 0:
        return "n/a (no events)"
    p10, median, p90 = np.percentile(values, [10, 50, 90])
    return f"median {median:7.3f}  p10 {p10:7.3f}  p90 {p90:7.3f}"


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
    print("(test scores are hashed only; nothing else below reads a test row)")

    x = scored.features[validation]
    s = scores[validation]
    fraud = scored.is_fraud[validation]
    scenario = scored.scenario[validation]
    rules = scored.rule_flag[validation]
    model_hit = model_alerts(s, threshold)
    either = rules | model_hit

    z = x[:, column("amount_zscore")]
    history = x[:, column("history_n")]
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
        below_z = missed & (z < DRAIN_ZSCORE)
        short = missed & (z >= DRAIN_ZSCORE) & (history < DRAIN_MIN_HISTORY)
        print(
            f"  missed: is_new_merchant {new_merchant[missed].mean():.4f}  "
            f"is_new_device {new_device[missed].mean():.4f}"
        )
        print(
            f"  missed with z below {DRAIN_ZSCORE:g}: {below_z.sum()} of {n_missed} "
            f"({100 * below_z.sum() / n_missed:.2f}%); z at or above {DRAIN_ZSCORE:g} but history "
            f"below {DRAIN_MIN_HISTORY}: {short.sum()}"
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
        clustered = below_z.sum() / n_missed >= CLUSTER_SHARE
        print(
            f"  clustered below z {DRAIN_ZSCORE:g} and below the threshold together "
            f"(at least {CLUSTER_SHARE:.0%} of missed): {'YES' if clustered else 'NO'}"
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
