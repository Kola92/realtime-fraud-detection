"""Ablation metrics for step 6 (ADR-013 D1 and D2).

Three alert columns are compared on the test split: rules alone (any HIGH hit), the model alone
(anomaly score at or above the frozen threshold) and combined (either one). Everything here reads
the truth, so it lives in evaluation/, beside the harness.

Recall is counted two ways, as in step 5:
- per event: each labelled event in the split, by its own time;
- per instance: each instance that starts in the split (ADR-013 D3), caught when any of its
  events alerted.
For a legitimate twin the same counts are false-positive rates, not recall.

Average precision (AP) is the model's alone: scikit-learn's step-wise area under the PR curve,
no interpolation. It always comes with the split's fraud prevalence, which is what a random
scorer gets.
"""

from collections.abc import Mapping
from dataclasses import dataclass

import numpy as np

from fraudsvc.evaluation.harness import SCENARIOS, InstanceSpan


@dataclass(frozen=True)
class OperatingPoint:
    """One alert column on one set of rows."""

    rows: int
    alerts: int
    fraud: int
    caught: int  # fraud rows that alerted

    @property
    def alert_rate(self) -> float:
        return self.alerts / self.rows if self.rows else float("nan")

    @property
    def precision(self) -> float:
        return self.caught / self.alerts if self.alerts else float("nan")

    @property
    def recall(self) -> float:
        return self.caught / self.fraud if self.fraud else float("nan")


def operating_point(alert: np.ndarray, fraud: np.ndarray) -> OperatingPoint:
    if alert.shape != fraud.shape or alert.dtype != bool or fraud.dtype != bool:
        raise ValueError("alert and fraud must be boolean arrays of the same shape")
    return OperatingPoint(
        rows=len(alert),
        alerts=int(alert.sum()),
        fraud=int(fraud.sum()),
        caught=int((alert & fraud).sum()),
    )


def combine(rules: np.ndarray, model: np.ndarray) -> np.ndarray:
    """ADR-013 D2: an event alerts when either signal flags it. Never a blend of the two."""
    return rules | model


def precision_ceiling(prevalence: float, alert_rate: float) -> float:
    """The best precision an alert column can reach: every fraud row alerts, and the rest of the
    alerts are legitimate. Capped at 1 when there are fewer alerts than fraud rows."""
    return min(1.0, prevalence / alert_rate) if alert_rate else float("nan")


@dataclass(frozen=True)
class ScenarioCounts:
    events: int
    events_alerted: int
    instances: int
    instances_alerted: int


def scenario_counts(
    alert: np.ndarray,
    in_split: np.ndarray,
    scenario: np.ndarray,
    account: np.ndarray,
    instances: Mapping[int, InstanceSpan],
    starts_in_split: Mapping[int, bool],
) -> dict[int, ScenarioCounts]:
    """Per-event and per-instance counts for every scenario code.

    `alert`, `in_split`, `scenario` and `account` are full-length row arrays. `starts_in_split`
    says, for each account with an instance, whether that instance starts in the split. A row
    belongs to an instance when its scenario code is not NORMAL; each account has at most one.
    """
    labelled = scenario >= 0
    # Per instance: did any of its rows alert, anywhere in the period.
    hit_accounts = set(np.unique(account[labelled & alert]).tolist())
    counts = {}
    for code in range(len(SCENARIOS)):
        rows = in_split & (scenario == code)
        mine = [a for a, span in instances.items() if span.scenario == code and starts_in_split[a]]
        counts[code] = ScenarioCounts(
            events=int(rows.sum()),
            events_alerted=int((rows & alert).sum()),
            instances=len(mine),
            instances_alerted=sum(a in hit_accounts for a in mine),
        )
    return counts


def average_precision(fraud: np.ndarray, scores: np.ndarray) -> float:
    """The model's average precision (AP): scikit-learn's step-wise area under the PR curve."""
    from sklearn.metrics import average_precision_score

    if not fraud.any():
        raise ValueError("average precision needs at least one fraud row")
    return float(average_precision_score(fraud, scores))
