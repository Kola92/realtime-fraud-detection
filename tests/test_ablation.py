"""Tests for the step 6 ablation metrics (ADR-013 D1, D2, D3). Hand-built arrays, plus one
50-account run that ties the per-scenario counts to the headline counts."""

import math

import numpy as np
import pytest

from fraudsvc.evaluation.ablation import (
    ScenarioCounts,
    average_precision,
    combine,
    operating_point,
    precision_ceiling,
    scenario_counts,
)
from fraudsvc.evaluation.harness import (
    NORMAL,
    SCENARIOS,
    InstanceSpan,
    Split,
    SplitPlan,
    score_accounts,
)
from fraudsvc.producer.population import GeneratorConfig
from fraudsvc.producer.truth import FRAUD_SCENARIOS, Scenario

TAKEOVER = SCENARIOS.index(Scenario.ACCOUNT_TAKEOVER)
DRAIN = SCENARIOS.index(Scenario.ACCOUNT_DRAIN)
TRAVELER = SCENARIOS.index(Scenario.LEGIT_TRAVELER)
FIFTY = GeneratorConfig(n_accounts=50, days=20)
FIFTY_PLAN = SplitPlan(train_days=10, validation_days=4)


def bools(*values: int) -> np.ndarray:
    return np.array(values, dtype=bool)


def test_operating_point_counts():
    p = operating_point(bools(1, 1, 0, 1, 0, 0), bools(1, 0, 1, 1, 0, 0))
    assert (p.rows, p.alerts, p.fraud, p.caught) == (6, 3, 3, 2)
    assert p.alert_rate == 0.5
    assert p.precision == pytest.approx(2 / 3)
    assert p.recall == pytest.approx(2 / 3)


def test_no_alerts_has_no_precision_rather_than_zero():
    p = operating_point(bools(0, 0, 0), bools(1, 0, 0))
    assert math.isnan(p.precision)
    assert p.recall == 0


def test_operating_point_refuses_scores_or_mismatched_rows():
    with pytest.raises(ValueError, match="boolean"):
        operating_point(np.array([0.9, 0.1]), bools(1, 0))
    with pytest.raises(ValueError, match="same shape"):
        operating_point(bools(1, 0, 1), bools(1, 0))


def test_combined_alerts_when_either_signal_does():
    rules = bools(1, 0, 1, 0)
    model = bools(0, 1, 1, 0)
    assert combine(rules, model).tolist() == [True, True, True, False]


def test_precision_ceiling():
    assert precision_ceiling(0.0104, 0.015) == pytest.approx(0.0104 / 0.015)
    assert precision_ceiling(0.02, 0.01) == 1.0


def test_average_precision_bounds():
    fraud = bools(0, 0, 1, 0, 1, 0, 0, 0)
    perfect = np.where(fraud, 1.0, 0.0)
    assert average_precision(fraud, perfect) == 1.0
    # A scorer that can't rank gets the prevalence, the chance level D1 reports beside it.
    assert average_precision(fraud, np.zeros(len(fraud))) == pytest.approx(fraud.mean())
    with pytest.raises(ValueError, match="at least one fraud"):
        average_precision(bools(0, 0), np.zeros(2))


def hand_built():
    """Three accounts. Account 0: takeover starting in validation, one event there and one in
    test. Account 1: takeover starting in test, two test events, only the second alerts. Account
    2: drain starting in test, its normal row alerts but its fraud row doesn't. Row 7 is a
    traveler twin event in test that alerts."""
    in_test = bools(0, 1, 1, 1, 1, 1, 0, 1)
    scenario = np.array(
        [TAKEOVER, TAKEOVER, TAKEOVER, TAKEOVER, NORMAL, DRAIN, NORMAL, TRAVELER], dtype=np.int8
    )
    account = np.array([0, 0, 1, 1, 2, 2, 3, 3], dtype=np.int32)
    alert = bools(1, 0, 0, 1, 1, 0, 0, 1)
    instances = {
        0: InstanceSpan(TAKEOVER, 0, 1),
        1: InstanceSpan(TAKEOVER, 2, 3),
        2: InstanceSpan(DRAIN, 5, 5),
        3: InstanceSpan(TRAVELER, 7, 7),
    }
    starts_in_test = {0: False, 1: True, 2: True, 3: True}
    return scenario_counts(alert, in_test, scenario, account, instances, starts_in_test)


def test_per_event_uses_each_events_own_split():
    counts = hand_built()
    # Account 0's test event counts; its validation event (the one that alerted) doesn't.
    assert counts[TAKEOVER].events == 3
    assert counts[TAKEOVER].events_alerted == 1


def test_per_instance_uses_the_split_the_instance_starts_in():
    counts = hand_built()
    # Account 0 started in validation, so only account 1 counts, caught by its second event.
    assert (counts[TAKEOVER].instances, counts[TAKEOVER].instances_alerted) == (1, 1)


def test_an_instance_is_not_caught_by_its_accounts_normal_rows():
    counts = hand_built()
    assert counts[DRAIN] == ScenarioCounts(
        events=1, events_alerted=0, instances=1, instances_alerted=0
    )


def test_twins_are_counted_the_same_way():
    assert hand_built()[TRAVELER].instances_alerted == 1


@pytest.fixture(scope="module")
def fifty():
    scored = score_accounts(FIFTY)
    split = FIFTY_PLAN.assign(scored.time_ms, FIFTY)
    starts = {
        a: FIFTY_PLAN.assign(np.array([s.start_ms]), FIFTY)[0] == Split.TEST
        for a, s in scored.instances.items()
    }
    return scored, split == Split.TEST, starts


def test_per_scenario_event_counts_add_up_to_the_headline(fifty):
    scored, test, starts = fifty
    alert = scored.rule_flag
    point = operating_point(alert[test], scored.is_fraud[test])
    counts = scenario_counts(alert, test, scored.scenario, scored.account, scored.instances, starts)
    fraud_codes = [SCENARIOS.index(s) for s in FRAUD_SCENARIOS]
    assert point.fraud > 0
    assert sum(counts[c].events for c in fraud_codes) == point.fraud
    assert sum(counts[c].events_alerted for c in fraud_codes) == point.caught
    assert sum(c.instances for c in counts.values()) == sum(starts.values())
