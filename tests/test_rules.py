from datetime import UTC, datetime, timedelta
from math import log1p

import pytest

from fraudsvc.core.features import FEATURE_NAMES, FeatureExtractor
from fraudsvc.core.geo import FOREIGN_CITIES
from fraudsvc.core.models import AccountProfile, Channel, Currency, Geo, TransactionEvent
from fraudsvc.core.rules import (
    RULES,
    RULES_VERSION,
    RuleHit,
    RuleVerdict,
    Severity,
    evaluate_rules,
)
from fraudsvc.core.state import InMemoryStateStore

T0 = datetime(2026, 3, 2, 10, 0, tzinfo=UTC)  # 11:00 in Lagos
COUNTER = iter(range(1, 10_000_000))
PROFILE = AccountProfile(
    account_id="acc_000001",
    created_at=T0 - timedelta(days=100),
    home_country="NG",
    home_city="Lagos",
    home_lat=6.5244,
    home_lon=3.3792,
    home_tz="Africa/Lagos",
)
NEUTRAL = {name: 0.0 for name in FEATURE_NAMES}


def event(
    channel=Channel.CARD_ONLINE,
    amount=1_000_000,
    currency=Currency.NGN,
    at=T0,
    country="NG",
):
    physical = channel in (Channel.CARD_PRESENT, Channel.USSD)
    return TransactionEvent(
        txn_id=f"00000000-0000-4000-8000-{next(COUNTER):012d}",
        occurred_at=at,
        account_id="acc_000001",
        amount_minor=amount,
        currency=currency,
        merchant_id="mch_a",
        merchant_category="5411",
        channel=channel,
        ip=None if physical else "192.0.2.1",
        geo=Geo(country=country, city="Somewhere", lat=6.5244, lon=3.3792),
        device_id=None if physical else "dev_a",
    )


def run(ev=None, **overrides):
    """Evaluate the engine on a neutral vector with some features overridden."""
    values = {**NEUTRAL, **overrides}
    vector = tuple(values[name] for name in FEATURE_NAMES)
    return evaluate_rules(ev or event(), PROFILE, vector)


def codes(verdict):
    return [h.code for h in verdict.hits]


def test_neutral_vector_fires_nothing():
    v = run()
    assert v.hits == () and not v.flagged and v.max_severity is None


def test_rules_version_is_stamped():
    assert run().rules_version == RULES_VERSION == "rules-v1"


# R001 ----------------------------------------------------------------------------------------
def test_r001_fires_at_exactly_six_prior_txns():
    assert "R001" in codes(run(count_1h=6))
    assert "R001" not in codes(run(count_1h=5))


# R002 ----------------------------------------------------------------------------------------
def test_r002_strictly_above_900_kmh():
    assert "R002" in codes(run(log_geo_velocity_kmh=log1p(900.0) + 1e-9))
    assert "R002" not in codes(run(log_geo_velocity_kmh=log1p(900.0)))


# R003 ----------------------------------------------------------------------------------------
def test_r003_needs_burst_small_amount_and_online_card():
    assert "R003" in codes(run(event(amount=500_000), count_1h=4))
    assert "R003" not in codes(run(event(amount=500_001), count_1h=4))
    assert "R003" not in codes(run(event(amount=500_000), count_1h=3))
    assert "R003" not in codes(run(event(channel=Channel.TRANSFER, amount=1000), count_1h=4))


def test_r003_compares_the_ngn_amount_not_the_raw_amount():
    # USD 4 is 400 cents (small as a raw number) but NGN 6,000 once normalised: above the limit.
    assert "R003" not in codes(run(event(amount=400, currency=Currency.USD), count_1h=4))
    # USD 3 is NGN 4,500: below the limit.
    assert "R003" in codes(run(event(amount=300, currency=Currency.USD), count_1h=4))


# R004 ----------------------------------------------------------------------------------------
def test_r004_new_device_away_and_unusual_amount():
    assert "R004" in codes(run(is_new_device=1, is_foreign_country=1, amount_zscore=2.5))
    assert "R004" in codes(
        run(is_new_device=1, log_home_distance_km=log1p(300.0) + 1e-9, amount_zscore=3)
    )


@pytest.mark.parametrize(
    "overrides",
    [
        {"is_new_device": 0, "is_foreign_country": 1, "amount_zscore": 5},  # known device
        {"is_new_device": 1, "is_foreign_country": 1, "amount_zscore": 2.49},  # normal amount
        {"is_new_device": 1, "log_home_distance_km": log1p(300.0), "amount_zscore": 5},  # at home
        {"is_new_device": 1, "amount_zscore": 5},  # new device, home, big amount: R006 not R004
    ],
)
def test_r004_stays_quiet_when_a_leg_is_missing(overrides):
    assert "R004" not in codes(run(**overrides))


# R005 ----------------------------------------------------------------------------------------
def test_r005_needs_transfer_big_amount_and_history():
    transfer = event(channel=Channel.TRANSFER)
    assert "R005" in codes(run(transfer, amount_zscore=4.0, history_n=10))
    assert "R005" not in codes(run(transfer, amount_zscore=3.99, history_n=10))
    assert "R005" not in codes(run(transfer, amount_zscore=4.0, history_n=9))
    assert "R005" not in codes(run(event(), amount_zscore=9.0, history_n=50))  # wrong channel


# R006 ----------------------------------------------------------------------------------------
def test_r006_is_medium_and_needs_new_device_and_z2():
    v = run(is_new_device=1, amount_zscore=2.0)
    assert codes(v) == ["R006"] and v.hits[0].severity is Severity.MEDIUM
    assert "R006" not in codes(run(is_new_device=1, amount_zscore=1.99))
    assert "R006" not in codes(run(is_new_device=0, amount_zscore=9))


# R007 ----------------------------------------------------------------------------------------
def test_r007_three_countries_in_24h():
    assert "R007" in codes(run(distinct_countries_24h=3))
    assert "R007" not in codes(run(distinct_countries_24h=2))


# R008 ----------------------------------------------------------------------------------------
def _at_lagos_hour(hour, minute=0):
    # Lagos is UTC+1 all year, so local hour H is UTC hour H-1.
    return datetime(2026, 3, 2, hour, minute, tzinfo=UTC) - timedelta(hours=1)


@pytest.mark.parametrize(
    ("hour", "minute", "expected"),
    [(0, 59, False), (1, 0, True), (4, 59, True), (5, 0, False), (12, 0, False)],
)
def test_r008_window_is_01_00_inclusive_to_05_00_exclusive_in_home_time(hour, minute, expected):
    ev = event(at=_at_lagos_hour(hour, minute), country="GB")
    assert ("R008" in codes(run(ev, is_foreign_country=1))) is expected


def test_r008_needs_foreign_and_online_card():
    night = _at_lagos_hour(3)
    assert "R008" not in codes(run(event(at=night), is_foreign_country=0))
    assert "R008" not in codes(run(event(at=night, channel=Channel.TRANSFER), is_foreign_country=1))
    v = run(event(at=night), is_foreign_country=1)
    assert v.hits[0].severity is Severity.LOW and not v.flagged


# Engine --------------------------------------------------------------------------------------
def test_catalog_has_eight_rules_with_unique_ascending_codes():
    assert len(RULES) == 8
    names = [r.__name__[:4].upper() for r in RULES]
    assert names == [f"R00{i}" for i in range(1, 9)]


def test_only_high_hits_flag_an_event():
    assert not run(is_new_device=1, amount_zscore=3).flagged  # R006 only (MEDIUM)
    assert run(count_1h=6).flagged


def test_engine_does_not_short_circuit_and_orders_by_code():
    v = run(event(amount=1000), count_1h=7, log_geo_velocity_kmh=log1p(2000.0))
    assert codes(v) == ["R001", "R002", "R003"]
    assert v.max_severity is Severity.HIGH


def test_hits_are_immutable_value_objects():
    v = run(count_1h=6)
    assert isinstance(v, RuleVerdict) and isinstance(v.hits[0], RuleHit)
    with pytest.raises(AttributeError):
        v.hits[0].code = "X"  # type: ignore[misc]


def test_engine_is_deterministic():
    assert run(count_1h=9, is_new_device=1, amount_zscore=3) == run(
        count_1h=9, is_new_device=1, amount_zscore=3
    )


# Rules and features agree --------------------------------------------------------------------
def test_impossible_travel_end_to_end_through_the_real_extractor():
    store = InMemoryStateStore()
    store.put_profile(PROFILE)
    fx = FeatureExtractor(store)
    london = FOREIGN_CITIES[0]

    def make(minutes, city=None):
        base = event(at=T0 + timedelta(minutes=minutes))
        if city is None:
            return base
        return base.model_copy(
            update={"geo": Geo(country=city.country, city=city.name, lat=city.lat, lon=city.lon)}
        )

    first = make(0)
    assert not evaluate_rules(first, PROFILE, fx.process(first)).flagged
    hop = make(30, london)
    verdict = evaluate_rules(hop, PROFILE, fx.process(hop))
    assert "R002" in codes(verdict) and verdict.flagged


def test_burst_end_to_end_through_the_real_extractor():
    store = InMemoryStateStore()
    store.put_profile(PROFILE)
    fx = FeatureExtractor(store)
    last = None
    for i in range(8):
        e = event(at=T0 + timedelta(minutes=i * 3), amount=1_000_000)
        last = evaluate_rules(e, PROFILE, fx.process(e))
    assert "R001" in codes(last) and last.flagged
