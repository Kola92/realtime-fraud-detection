"""Train and freeze the Isolation Forest (ADR-013 D3 to D5) on 6,000 accounts over 60 days.

Prints every number the sandbox and the laptop compare: rows and fraud events per split, cold
rows, the warm rows used in the fit, same-account timestamp ties, the threshold to 12
significant digits and the alert rates it gives. It computes no precision, recall or average
precision on any split; those belong to the ablation, after the threshold has matched on both
machines.

The model and its card are written to artifacts/ (gitignored), then loaded back through the
fail-closed loader to prove the saved threshold reproduces.
"""

import hashlib
import sys
import time
from collections import Counter
from pathlib import Path

import numpy as np

from fraudsvc.core.features import FEATURE_SCHEMA_HASH
from fraudsvc.core.rules import RULES_VERSION
from fraudsvc.evaluation.harness import (
    ADR013_PLAN,
    NORMAL,
    SCENARIOS,
    Split,
    freeze_threshold,
    score_accounts,
)
from fraudsvc.producer.population import GeneratorConfig
from fraudsvc.producer.truth import FRAUD_SCENARIOS
from fraudsvc.scorer.model import (
    anomaly_scores,
    fit_isolation_forest,
    load_model,
    model_alerts,
    save_model,
    training_matrix,
    warm_rows,
)

ARTIFACTS = Path(__file__).resolve().parents[1] / "artifacts"
CONFIG = GeneratorConfig(n_accounts=6000, days=60)
SPLIT_NAMES = {Split.TRAIN: "train", Split.VALIDATION: "validation", Split.TEST: "test"}


def score_sha256(scores: np.ndarray) -> str:
    """SHA-256 of the float64 scores, little-endian, so two machines can prove bit-identity."""
    return hashlib.sha256(np.ascontiguousarray(scores, dtype="<f8").tobytes()).hexdigest()


def peak_memory() -> str:
    """Peak resident memory where the platform reports it. Windows needs a tool we don't have
    (no psutil), so there the answer is plainly 'not measured'."""
    try:
        import resource
    except ImportError:
        return "not measured on this platform"
    return f"{resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024:.0f} MB (ru_maxrss)"


def same_account_ties(account: np.ndarray, time_ms: np.ndarray) -> int:
    """Rows that share an account and a millisecond with the row before them. Rows are written
    one account at a time in processing order, so neighbours are enough."""
    return int(np.sum((account[1:] == account[:-1]) & (time_ms[1:] == time_ms[:-1])))


def main() -> None:
    import sklearn

    started = time.perf_counter()
    print(
        f"python {sys.version.split()[0]}  scikit-learn {sklearn.__version__}  numpy {np.__version__}"
    )
    print(f"seed {CONFIG.seed}  accounts {CONFIG.n_accounts}  days {CONFIG.days}")
    print(f"rules {RULES_VERSION}  feature schema {FEATURE_SCHEMA_HASH}")
    dates = ADR013_PLAN.dates(CONFIG)
    print("split dates: " + "  ".join(f"{k} {v[:10]}" for k, v in dates.items()))

    scored = score_accounts(CONFIG)
    split = ADR013_PLAN.assign(scored.time_ms, CONFIG)
    x = scored.features
    fraud = scored.is_fraud
    warm = warm_rows(x)
    scored_at = time.perf_counter()
    print(f"\nrows {len(scored)}  (generation, features and rules: {scored_at - started:.1f} s)")
    print(
        f"same-account ties (same account, same millisecond): {same_account_ties(scored.account, scored.time_ms)}"
    )

    print("\nsplit        rows  fraud events  prevalence  cold rows")
    for value, name in SPLIT_NAMES.items():
        rows = split == value
        print(
            f"{name:<10} {rows.sum():>7}  {fraud[rows].sum():>12}  {fraud[rows].mean():>10.4f}"
            f"  {(rows & ~warm).sum():>9}"
        )

    starts = Counter()
    for span in scored.instances.values():
        span_split = ADR013_PLAN.assign(np.array([span.start_ms]), CONFIG)[0]
        starts[(SCENARIOS[span.scenario], Split(span_split))] += 1
    print("\ninstances by start split   train    val   test")
    for scenario in SCENARIOS:
        counts = [starts[(scenario, s)] for s in Split]
        kind = "fraud" if scenario in FRAUD_SCENARIOS else "twin"
        print(f"  {scenario.value:<18} {kind:<5} {counts[0]:>5}  {counts[1]:>5}  {counts[2]:>5}")
    labelled = (scored.scenario != NORMAL).sum()
    print(f"  labelled events {labelled}, of which fraud {fraud.sum()}")

    train = split == Split.TRAIN
    fit_rows = len(training_matrix(x, train))
    print(f"\nfit rows (warm train) {fit_rows}  removed cold train rows {(train & ~warm).sum()}")
    model = fit_isolation_forest(x, train, CONFIG.seed)
    fitted_at = time.perf_counter()
    scores = anomaly_scores(model, x)
    validation = split == Split.VALIDATION
    threshold = freeze_threshold(scores, split)
    frozen_at = time.perf_counter()
    print(f"fit {fitted_at - scored_at:.1f} s, scoring {frozen_at - fitted_at:.1f} s")
    print(f"\nTHRESHOLD {threshold:.12g}")

    card = save_model(model, ARTIFACTS, threshold=threshold, seed=CONFIG.seed, split_dates=dates)
    print(f"saved {ARTIFACTS.name}/ (model sha256 {card.sha256[:16]}...)")

    test = split == Split.TEST
    for name, rows in (("validation", validation), ("test", test)):
        alerts = model_alerts(scores[rows], threshold)
        print(f"{name} alert rate {alerts.mean():.4%}  ({alerts.sum()} of {rows.sum()})")
    for name, rows in (("validation", validation), ("test", test)):
        print(f"{name} score sha256 {score_sha256(scores[rows])}")

    loaded, loaded_card = load_model(ARTIFACTS)
    rescored = anomaly_scores(loaded, x[validation])
    same = np.array_equal(rescored, scores[validation]) and loaded_card.threshold == threshold
    print(f"reloaded through the checked loader: validation scores and threshold identical {same}")
    if not same:
        raise SystemExit("reloaded model does not reproduce the frozen threshold")

    print(f"\nwall clock {time.perf_counter() - started:.1f} s  peak memory {peak_memory()}")


if __name__ == "__main__":
    main()
