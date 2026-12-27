"""The step 6 ablation on the test split (ADR-013 D1, D2): rules alone, model alone, combined.

Needs the model that scripts/train_model.py saved to artifacts/ on this machine. It loads it
through the checked loader, refuses a model whose card doesn't match this run's seed and split
dates, and recomputes the validation threshold to prove it is the frozen one. Test rows are read
only after that.

This is the rules-v1 headline table. It is never replaced; any later tuning is reported as a
separate table (ADR-013, order of work).
"""

import hashlib
import sys
import time
from pathlib import Path

import numpy as np

from fraudsvc.evaluation.ablation import (
    average_precision,
    combine,
    operating_point,
    precision_ceiling,
    scenario_counts,
)
from fraudsvc.evaluation.harness import (
    ADR013_PLAN,
    SCENARIOS,
    Split,
    freeze_threshold,
    score_accounts,
)
from fraudsvc.producer.population import GeneratorConfig
from fraudsvc.producer.truth import FRAUD_SCENARIOS, TWIN_OF
from fraudsvc.scorer.model import anomaly_scores, load_model, model_alerts

ARTIFACTS = Path(__file__).resolve().parents[1] / "artifacts"
CONFIG = GeneratorConfig(n_accounts=6000, days=60)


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
    """The checks the review asked for after the score hashes differed between machines."""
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


def pct(part: int, whole: int) -> str:
    return f"{100 * part / whole:6.2f}%" if whole else "    n/a"


def main() -> None:
    started = time.perf_counter()
    model, card = load_model(ARTIFACTS)
    dates = ADR013_PLAN.dates(CONFIG)
    expected = {"seed": CONFIG.seed, **dates}
    found = {k: getattr(card, k) for k in expected}
    if found != expected:
        sys.exit(f"model card {found} does not match this run {expected}; run train_model.py")
    print(f"model card: seed {card.seed}, threshold {card.threshold:.12g}, split dates match")

    scored = score_accounts(CONFIG)
    split = ADR013_PLAN.assign(scored.time_ms, CONFIG)
    scores = anomaly_scores(model, scored.features)
    threshold = freeze_threshold(scores, split)
    if threshold != card.threshold:
        sys.exit(f"validation threshold {threshold!r} differs from the card's {card.threshold!r}")
    print(f"validation threshold recomputed: {threshold:.12g}, identical to the card")
    print(f"validation score sha256 {score_sha256(scores[split == Split.VALIDATION])}")
    print(f"test score sha256       {score_sha256(scores[split == Split.TEST])}")
    print_cross_machine_checks(scores, split, threshold)

    test = split == Split.TEST
    fraud = scored.is_fraud
    columns = {
        "rules": scored.rule_flag,
        "model": model_alerts(scores, threshold),
    }
    columns["combined"] = combine(columns["rules"], columns["model"])

    prevalence = fraud[test].mean()
    print(f"\nTEST {dates['test_start'][:10]} to {dates['test_end'][:10]} (end exclusive)")
    print(f"rows {test.sum()}  fraud events {fraud[test].sum()}  prevalence {prevalence:.4f}")

    print("\nHEADLINE (rules-v1), per event")
    print(f"  {'row':9s} {'alerts':>7s} {'alert rate':>10s} {'precision':>9s} {'recall':>7s}")
    points = {}
    for name, alert in columns.items():
        p = points[name] = operating_point(alert[test], fraud[test])
        precision = "n/a" if p.alerts == 0 else f"{100 * p.precision:.2f}%"
        print(
            f"  {name:9s} {p.alerts:7d} {100 * p.alert_rate:9.3f}% "
            f"{precision:>9s} {100 * p.recall:6.2f}%"
        )

    ap = average_precision(fraud[test], scores[test])
    print(f"\nmodel average precision (AP) {ap:.4f}  vs prevalence {prevalence:.4f}")
    ceiling = precision_ceiling(prevalence, points["model"].alert_rate)
    print(f"model precision ceiling at its test alert rate: {100 * ceiling:.2f}%")

    rules_hit = columns["rules"][test] & fraud[test]
    model_hit = columns["model"][test] & fraud[test]
    print("\nfraud events caught, by signal")
    print(f"  rules only {(rules_hit & ~model_hit).sum()}  model only {(model_hit & ~rules_hit).sum()}"
          f"  both {(rules_hit & model_hit).sum()}  neither {(fraud[test] & ~rules_hit & ~model_hit).sum()}")  # fmt: skip

    twin = (scored.scenario >= 0) & ~fraud
    print("\nfalse alerts (legitimate rows that alerted), by kind of row")
    for name, alert in columns.items():
        wrong = alert & test & ~fraud
        print(
            f"  {name:9s} {wrong.sum():5d}  twin {(wrong & twin).sum():5d}  normal {(wrong & ~twin).sum():5d}"
        )

    starts = {
        a: ADR013_PLAN.assign(np.array([span.start_ms]), CONFIG)[0] == Split.TEST
        for a, span in scored.instances.items()
    }
    counts = {
        name: scenario_counts(
            alert, test, scored.scenario, scored.account, scored.instances, starts
        )
        for name, alert in columns.items()
    }

    def table(title: str, scenarios) -> None:
        print(f"\n{title}")
        print(f"  {'scenario':18s} {'inst':>5s} {'events':>6s}   "
              + "   ".join(f"{n:>17s}" for n in columns))  # fmt: skip
        print(
            f"  {'':18s} {'':5s} {'':6s}   "
            + "   ".join(f"{'event':>8s} {'inst':>8s}" for _ in columns)
        )
        for scenario in scenarios:
            code = SCENARIOS.index(scenario)
            first = counts["rules"][code]
            cells = []
            for name in columns:
                c = counts[name][code]
                cells.append(
                    f"{pct(c.events_alerted, c.events):>8s} {pct(c.instances_alerted, c.instances):>8s}"
                )
            print(
                f"  {scenario.value:18s} {first.instances:5d} {first.events:6d}   "
                + "   ".join(cells)
            )

    table("FRAUD: recall per scenario (test)", FRAUD_SCENARIOS)
    table("TWINS: false-positive rate per scenario (test)", tuple(TWIN_OF))

    print(f"\nwall clock {time.perf_counter() - started:.1f} s")


if __name__ == "__main__":
    main()
