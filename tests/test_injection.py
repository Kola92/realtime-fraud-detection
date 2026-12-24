"""Injection invariants (ADR-012 D1, D2, D4)."""

from collections import Counter
from datetime import timedelta
from itertools import pairwise
from uuid import uuid4

import numpy as np
import pytest

from fraudsvc.core.geo import haversine_km
from fraudsvc.producer.injection import (
    SCENARIO_PROBABILITIES,
    WARMUP_MIN_EVENTS,
    InjectionConfig,
    draw_scenario,
    inject,
    inject_account,
    injection_seeds,
    merge_account,
)
from fraudsvc.producer.population import GeneratorConfig, build_population
from fraudsvc.producer.scenarios import FLIGHT_KMH
from fraudsvc.producer.traffic import generate_account_events, iter_normal_transactions
from fraudsvc.producer.truth import FRAUD_SCENARIOS, Scenario, group_id_for

CFG = GeneratorConfig(n_accounts=400, days=40, seed=7)


@pytest.fixture(scope="module")
def population():
    return build_population(CFG)


@pytest.fixture(scope="module")
def normal(population):
    return list(iter_normal_transactions(population, CFG))


@pytest.fixture(scope="module")
def traffic(population):
    return inject(population, CFG)


def dumps(events):
    return [e.model_dump_json() for e in events]


def test_injection_off_is_byte_identical_to_normal_traffic(population, normal):
    off = inject(population, CFG, InjectionConfig(enabled=False))
    assert dumps(off.events) == dumps(normal)
    assert len(off.truth) == 0 and off.suppressed_normal == 0


def test_surviving_normal_events_are_an_exact_ordered_subset(normal, traffic):
    survivors = dumps(e for e in traffic.events if e.txn_id not in traffic.truth)
    original = iter(dumps(normal))
    assert all(any(s == o for o in original) for s in survivors)  # ordered subsequence
    assert len(normal) - len(survivors) == traffic.suppressed_normal
    assert traffic.suppressed_normal > 0


def test_truth_has_exactly_one_entry_per_injected_event(traffic):
    injected = [e for i in traffic.instances.values() for e in i.events]
    assert len(traffic.truth) == len(injected)
    assert {e.txn_id for e in injected} == set(traffic.truth)
    stream_ids = [e.txn_id for e in traffic.events]
    assert sum(1 for t in stream_ids if t in traffic.truth) == len(traffic.truth)


def test_txn_ids_are_unique_across_normal_and_injected(traffic):
    ids = [e.txn_id for e in traffic.events]
    assert len(ids) == len(set(ids))


def test_one_instance_per_account_with_matching_group(traffic):
    for account_id, instance in traffic.instances.items():
        group = group_id_for(instance.scenario, account_id)
        assert {traffic.truth[e.txn_id].group_id for e in instance.events} == {group}
        assert {e.account_id for e in instance.events} == {account_id}
    fraud = Counter(r.is_fraud for r in traffic.truth.values())
    assert fraud[True] > 0 and fraud[False] > 0


def test_labels_match_scenarios(traffic):
    for instance in traffic.instances.values():
        fraud = instance.scenario in FRAUD_SCENARIOS
        for event in instance.events:
            record = traffic.truth[event.txn_id]
            assert record.scenario is instance.scenario
            assert record.is_fraud is fraud and record.is_twin is not fraud


def test_stream_is_ordered_and_normal_wins_ties(traffic):
    times = [e.occurred_at for e in traffic.events]
    assert times == sorted(times)
    per_account: dict = {}
    for e in traffic.events:
        injected = e.txn_id in traffic.truth
        prev = per_account.get(e.account_id)
        if prev is not None and prev[0] == e.occurred_at:
            assert not (prev[1] and not injected), "injected event placed before a normal tie"
        per_account[e.account_id] = (e.occurred_at, injected)


def test_events_carry_no_labels(traffic):
    for e in traffic.events[:200]:
        assert set(e.model_dump()) == set(type(e).model_fields)


def test_instances_respect_warm_up_and_period_end(population, traffic):
    end = CFG.start + timedelta(days=CFG.days)
    by_id = {hp.profile.account_id: hp for hp in population}
    for account_id, instance in traffic.instances.items():
        normal = generate_account_events(by_id[account_id], CFG)
        tenth = normal[WARMUP_MIN_EVENTS - 1].occurred_at
        assert instance.start >= CFG.start + timedelta(days=7)
        assert instance.start > tenth
        assert instance.last < end
        for after, _until in instance.suppress:
            assert after >= CFG.start + timedelta(days=7)


def test_same_seed_gives_identical_output():
    """Two runs from the same seed are byte-identical. A determinism test has to generate
    twice, so it uses a 30-account population: the same code path at a small fraction of the
    cost of generating the module's 400 accounts a second time (step 8b-2 review, section 2)."""
    small = GeneratorConfig(n_accounts=30, days=40, seed=7)
    first = inject(build_population(small), small)
    again = inject(build_population(small), small)
    assert first.events and first.truth  # the small run still injects fraud
    assert dumps(again.events) == dumps(first.events)
    assert dict(again.truth) == dict(first.truth)


def test_account_does_not_depend_on_population_size():
    small = GeneratorConfig(n_accounts=40, days=40, seed=7)
    big = GeneratorConfig(n_accounts=400, days=40, seed=7)
    pop_small, pop_big = build_population(small), build_population(big)
    seeds_small, seeds_big = injection_seeds(small), injection_seeds(big)
    for i in (0, 3, 17, 39):
        a = inject_account(pop_small[i], small, seeds_small[i])
        b = inject_account(pop_big[i], big, seeds_big[i])
        assert a.drawn == b.drawn
        assert dumps(a.events) == dumps(b.events)


def test_draw_frequencies_match_the_configured_rates():
    rng = np.random.default_rng(0)
    n = 200_000
    counts = Counter(draw_scenario(rng) for _ in range(n))
    for scenario, p in SCENARIO_PROBABILITIES.items():
        assert abs(counts[scenario] / n - p) < 4 * (p * (1 - p) / n) ** 0.5
    assert abs(counts[None] / n - 0.44) < 0.01


@pytest.mark.slow  # runs in CI (RUN_SLOW_TESTS=1); see BUILD_LOG Entry 18
def test_category_shares_over_200k_accounts_match_targets():
    """The real path: one fresh stream per account from injection_seeds, first draw only.
    Every share, clean included, within 0.3 percentage points of its target."""
    config = GeneratorConfig(n_accounts=200_000, days=60)
    counts = Counter(draw_scenario(np.random.default_rng(s)) for s in injection_seeds(config))
    fraud, twin, half = 0.056, 0.056, 0.028  # ADR-012 D1, written out so a bad constant fails
    targets = {
        Scenario.ACCOUNT_TAKEOVER: fraud,
        Scenario.CARD_TESTING: fraud,
        Scenario.IMPOSSIBLE_TRAVEL: fraud,
        Scenario.VELOCITY_BURST: fraud,
        Scenario.ACCOUNT_DRAIN: fraud,
        Scenario.LEGIT_TRAVELER: half,
        Scenario.DEVICE_UPGRADE: half,
        Scenario.SHOPPING_BURST: twin,
        Scenario.LONG_HAUL_TRAVEL: twin,
        Scenario.SALARY_DAY: twin,
        Scenario.RENT_PAYMENT: twin,
        None: 0.44,
    }
    assert sum(counts.values()) == config.n_accounts
    for category, p in targets.items():
        assert abs(counts[category] / config.n_accounts - p) < 0.003, category


def test_every_scenario_is_produced(traffic):
    produced = {i.scenario for i in traffic.instances.values()}
    assert produced == set(Scenario)


def test_no_legitimate_event_implies_impossible_travel(traffic):
    """D4: once fraud is removed, no consecutive pair on an account moves faster than a plane."""
    by_account: dict = {}
    for e in traffic.events:
        record = traffic.truth.get(e.txn_id)
        if record is None or not record.is_fraud:
            by_account.setdefault(e.account_id, []).append(e)
    for events in by_account.values():
        for p, q in pairwise(events):
            km = haversine_km(p.geo.lat, p.geo.lon, q.geo.lat, q.geo.lon)
            hours = max((q.occurred_at - p.occurred_at).total_seconds(), 60) / 3600
            assert km < 50 or km / hours <= FLIGHT_KMH, (p.account_id, p.geo.city, q.geo.city)


def test_travel_twins_suppress_home_traffic(traffic):
    travel = (Scenario.LEGIT_TRAVELER, Scenario.LONG_HAUL_TRAVEL)
    trips = [i for i in traffic.instances.values() if i.scenario in travel]
    assert trips and all(len(i.suppress) == 1 for i in trips)
    for instance in trips:
        (after, until) = instance.suppress[0]
        account = instance.events[0].account_id
        home = [
            e for e in traffic.events if e.account_id == account and e.txn_id not in traffic.truth
        ]
        assert not any(after < e.occurred_at <= until for e in home)


def test_normal_event_wins_a_timestamp_tie(normal):
    owner = normal[0]
    twin = owner.model_copy(update={"txn_id": uuid4()})
    later = normal[1].model_copy(update={"account_id": owner.account_id, "txn_id": uuid4()})
    merged = merge_account([owner, later], [twin])
    assert [e.txn_id for e in merged[:2]] == [owner.txn_id, twin.txn_id]
    assert merge_account([], [twin]) == (twin,)
