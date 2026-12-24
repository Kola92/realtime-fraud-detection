from datetime import UTC, datetime, timedelta
from math import log, log1p

import pytest

from fraudsvc.core.features import (
    FEATURE_NAMES,
    FEATURE_SCHEMA_HASH,
    STD_FLOOR,
    FeatureExtractor,
)
from fraudsvc.core.geo import FOREIGN_CITIES, City
from fraudsvc.core.models import AccountProfile, Channel, Currency, Geo, TransactionEvent
from fraudsvc.core.state import InMemoryStateStore, OutOfOrderEventError, UnknownAccountError

T0 = datetime(2026, 3, 2, 10, 0, tzinfo=UTC)  # 11:00 in Lagos
IDX = {name: i for i, name in enumerate(FEATURE_NAMES)}
COUNTER = iter(range(1, 10_000_000))


def profile():
    return AccountProfile(
        account_id="acc_000001",
        created_at=T0 - timedelta(days=100),
        home_country="NG",
        home_city="Lagos",
        home_lat=6.5244,
        home_lon=3.3792,
        home_tz="Africa/Lagos",
    )


def ev(
    minutes=0.0,
    amount=1_000_000,
    currency=Currency.NGN,
    channel=Channel.CARD_ONLINE,
    device="dev_a",
    merchant="mch_a",
    city=None,
    seconds=0,
):
    lat, lon, country, name = 6.5244, 3.3792, "NG", "Lagos"
    if city is not None:
        lat, lon, country, name = city.lat, city.lon, city.country, city.name
    physical = channel in (Channel.CARD_PRESENT, Channel.USSD)
    return TransactionEvent(
        txn_id=f"00000000-0000-4000-8000-{next(COUNTER):012d}",
        occurred_at=T0 + timedelta(minutes=minutes, seconds=seconds),
        account_id="acc_000001",
        amount_minor=amount,
        currency=currency,
        merchant_id=merchant,
        merchant_category="5411",
        channel=channel,
        ip=None if physical else "192.0.2.1",
        geo=Geo(country=country, city=name, lat=lat, lon=lon),
        device_id=None if physical else device,
    )


@pytest.fixture
def fx():
    store = InMemoryStateStore()
    store.put_profile(profile())
    return FeatureExtractor(store)


def f(vec, name):
    return vec[IDX[name]]


def test_vector_has_21_named_features_in_fixed_order():
    assert len(FEATURE_NAMES) == 21 and len(set(FEATURE_NAMES)) == 21
    assert FEATURE_NAMES[0] == "log_amount" and FEATURE_NAMES[-1] == "ch_ussd"


def test_schema_hash_is_stable_and_16_hex_chars():
    assert len(FEATURE_SCHEMA_HASH) == 16
    int(FEATURE_SCHEMA_HASH, 16)


def test_unknown_account_is_an_error():
    with pytest.raises(UnknownAccountError):
        FeatureExtractor(InMemoryStateStore()).process(ev())


def test_first_event_has_cold_start_values(fx):
    v = fx.process(ev(amount=1_000_000))
    assert f(v, "history_n") == 0 and f(v, "count_1h") == 0 and f(v, "count_24h") == 0
    assert f(v, "amount_zscore") == 0.0
    assert f(v, "log_geo_velocity_kmh") == 0.0
    assert f(v, "log_sum_1h") == 0.0
    assert f(v, "log_secs_since_last") == pytest.approx(log1p(30 * 24 * 3600))
    assert f(v, "is_new_device") == 1.0 and f(v, "is_new_merchant") == 1.0


def test_features_use_prior_state_only_not_the_current_event(fx):
    first = fx.process(ev(minutes=0))
    assert f(first, "count_1h") == 0
    second = fx.process(ev(minutes=0))  # same timestamp
    assert f(second, "count_1h") == 1


def test_window_boundaries_are_exclusive_at_the_edge(fx):
    fx.process(ev(minutes=0))
    inside = fx.process(ev(minutes=59, seconds=59))
    assert f(inside, "count_1h") == 1
    fx2 = FeatureExtractor(_fresh_store())
    fx2.process(ev(minutes=0))
    at_edge = fx2.process(ev(minutes=60))  # exactly one hour later: no longer inside
    assert f(at_edge, "count_1h") == 0 and f(at_edge, "count_24h") == 1


def _fresh_store():
    store = InMemoryStateStore()
    store.put_profile(profile())
    return store


def test_log_sum_1h_adds_prior_amounts(fx):
    fx.process(ev(minutes=0, amount=100_000))
    fx.process(ev(minutes=5, amount=250_000))
    v = fx.process(ev(minutes=10))
    assert f(v, "log_sum_1h") == pytest.approx(log1p(350_000))


def test_amounts_are_normalised_to_ngn(fx):
    v = fx.process(ev(amount=10_000, currency=Currency.USD))  # USD 100 -> NGN 150,000
    assert f(v, "log_amount") == pytest.approx(log(15_000_000))


def test_zscore_needs_five_prior_observations(fx):
    for i in range(4):
        fx.process(ev(minutes=i, amount=1_000_000 + i * 1000))
    # Four observations of history: still the cold-start value, even for an extreme amount.
    assert f(fx.process(ev(minutes=10, amount=50_000_000)), "amount_zscore") == 0.0


def test_zscore_flags_an_outlier_against_a_clean_history(fx):
    for i in range(6):
        fx.process(ev(minutes=i, amount=900_000 + i * 40_000))
    v = fx.process(ev(minutes=20, amount=50_000_000))
    assert f(v, "amount_zscore") > 4


def test_an_outlier_is_recorded_and_widens_the_baseline(fx):
    for i in range(6):
        fx.process(ev(minutes=i, amount=900_000 + i * 40_000))
    first = f(fx.process(ev(minutes=20, amount=50_000_000)), "amount_zscore")
    second = f(fx.process(ev(minutes=21, amount=50_000_000)), "amount_zscore")
    assert second < first  # known limitation: flagged events still feed the baseline


def test_zscore_std_is_floored(fx):
    for i in range(6):
        fx.process(ev(minutes=i, amount=1_000_000))  # identical amounts: std would be 0
    v = fx.process(ev(minutes=10, amount=2_000_000))
    assert f(v, "amount_zscore") == pytest.approx(log(2.0) / STD_FLOOR)


def test_history_n_is_capped_at_50(fx):
    for i in range(60):
        fx.process(ev(minutes=i))
    assert f(fx.process(ev(minutes=100)), "history_n") == 50


def test_new_device_flag_and_known_device(fx):
    fx.process(ev(minutes=0, device="dev_a"))
    assert f(fx.process(ev(minutes=1, device="dev_a")), "is_new_device") == 0.0
    assert f(fx.process(ev(minutes=2, device="dev_b")), "is_new_device") == 1.0


def test_physical_channels_never_count_as_new_device(fx):
    v = fx.process(ev(channel=Channel.CARD_PRESENT))
    assert f(v, "is_new_device") == 0.0


def test_new_merchant_flag(fx):
    fx.process(ev(minutes=0, merchant="mch_a"))
    assert f(fx.process(ev(minutes=1, merchant="mch_a")), "is_new_merchant") == 0.0
    assert f(fx.process(ev(minutes=2, merchant="mch_z")), "is_new_merchant") == 1.0


def test_impossible_travel_gives_very_high_velocity(fx):
    london = FOREIGN_CITIES[0]
    fx.process(ev(minutes=0))
    v = fx.process(ev(minutes=30, city=london))  # about 5,000 km in 30 minutes
    assert f(v, "is_foreign_country") == 1.0
    assert f(v, "log_geo_velocity_kmh") > log1p(900)
    assert f(v, "log_home_distance_km") > log1p(4000)


def test_long_haul_gap_is_not_impossible(fx):
    london = FOREIGN_CITIES[0]
    fx.process(ev(minutes=0))
    v = fx.process(ev(minutes=60 * 8, city=london))
    assert f(v, "log_geo_velocity_kmh") < log1p(900)


def test_geo_velocity_floors_time_delta_and_caps_speed(fx):
    london = FOREIGN_CITIES[0]
    fx.process(ev(minutes=0))
    v = fx.process(ev(minutes=0, city=london))  # zero seconds apart
    assert f(v, "log_geo_velocity_kmh") == pytest.approx(log1p(5000))


def test_location_noise_inside_a_city_is_not_travel(fx):
    nearby = City("Lagos", "NG", 6.6244, 3.3792, "Africa/Lagos")  # about 11 km away
    fx.process(ev(minutes=0))
    v = fx.process(ev(minutes=0, seconds=30, city=nearby))
    assert f(v, "log_geo_velocity_kmh") == 0.0


def test_movement_just_over_the_noise_floor_counts(fx):
    far = City("Ibadan", "NG", 7.3775, 3.9470, "Africa/Lagos")  # roughly 120 km away
    fx.process(ev(minutes=0))
    v = fx.process(ev(minutes=1, city=far))
    assert f(v, "log_geo_velocity_kmh") > log1p(900)


def test_distinct_countries_and_devices_in_24h(fx):
    fx.process(ev(minutes=0, device="dev_a"))
    fx.process(ev(minutes=1, device="dev_b", city=FOREIGN_CITIES[2]))  # Accra
    v = fx.process(ev(minutes=2, device="dev_c"))
    assert f(v, "distinct_devices_24h") == 2 and f(v, "distinct_countries_24h") == 2
    # 25 hours on, everything seen so far is outside the window. The current event is never
    # counted (prior state only), so both distinct counts are zero.
    later = fx.process(ev(minutes=60 * 25, device="dev_c"))
    assert f(later, "distinct_devices_24h") == 0 and f(later, "distinct_countries_24h") == 0


def test_hour_encoding_is_cyclical_in_home_time(fx):
    v = fx.process(ev())  # 10:00 UTC is 11:00 in Lagos
    assert f(v, "hour_sin") == pytest.approx(0.25881904510252074)
    assert f(v, "hour_cos") == pytest.approx(-0.9659258262890683)


def test_account_age_in_days(fx):
    assert f(fx.process(ev()), "log_account_age_days") == pytest.approx(log1p(100))


def test_channel_one_hot_has_exactly_one_hot(fx):
    for ch in Channel:
        v = fx.process(ev(minutes=5 * list(Channel).index(ch), channel=ch))
        hot = [f(v, n) for n in ("ch_card_present", "ch_card_online", "ch_transfer", "ch_ussd")]
        assert sum(hot) == 1.0


def test_same_sequence_gives_identical_vectors():
    def run():
        store = _fresh_store()
        x = FeatureExtractor(store)
        return [x.process(ev(minutes=i * 7, amount=200_000 + 13_000 * i)) for i in range(30)]

    assert run() == run()


def test_an_older_event_is_rejected_before_the_features_and_changes_nothing():
    """The same order check as the stream scorer, before compute_features: an older event raises
    OutOfOrderEventError, not the maths error the features would hit, and leaves the state as it
    was. An event at an equal timestamp is still accepted (ADR-006)."""
    store = InMemoryStateStore()
    store.put_profile(profile())
    x = FeatureExtractor(store)
    x.process(ev(minutes=10))
    before = store.load("acc_000001")

    with pytest.raises(OutOfOrderEventError):
        x.process(ev(minutes=5))

    assert store.load("acc_000001") == before
    x.process(ev(minutes=10))
    assert store.load("acc_000001").n == before.n + 1
