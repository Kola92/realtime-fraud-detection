from datetime import UTC, datetime, timedelta

import numpy as np
import pytest

from fraudsvc.core.models import AccountProfile, Channel, Currency, Geo, TransactionEvent
from fraudsvc.core.state import (
    MAX_DEVICES,
    InMemoryStateStore,
    OutOfOrderEventError,
    UnknownAccountError,
    to_ms,
)

T0 = datetime(2026, 3, 2, 10, 0, tzinfo=UTC)


def make_event(minutes=0, amount=1_000_000, device="dev_a", merchant="mch_a", n=0, country="NG"):
    return TransactionEvent(
        txn_id=f"00000000-0000-4000-8000-{n:012d}",
        occurred_at=T0 + timedelta(minutes=minutes),
        account_id="acc_000001",
        amount_minor=amount,
        currency=Currency.NGN,
        merchant_id=merchant,
        merchant_category="5411",
        channel=Channel.CARD_ONLINE,
        ip="192.0.2.1",
        geo=Geo(country=country, city="Lagos", lat=6.5244, lon=3.3792),
        device_id=device,
    )


def test_unknown_account_raises():
    with pytest.raises(UnknownAccountError):
        InMemoryStateStore().get_profile("acc_999999")


def test_profile_round_trip():
    store = InMemoryStateStore()
    p = AccountProfile(
        account_id="acc_000001",
        created_at=T0,
        home_country="NG",
        home_city="Lagos",
        home_lat=6.5,
        home_lon=3.4,
        home_tz="Africa/Lagos",
    )
    store.put_profile(p)
    assert store.get_profile("acc_000001") == p


def test_empty_state_for_new_account():
    s = InMemoryStateStore().load("acc_000001")
    assert s.n == 0 and s.txns == () and s.last is None


def test_to_ms_is_exact_integer():
    assert to_ms(datetime(1970, 1, 1, 0, 0, 1, tzinfo=UTC)) == 1000


def test_welford_matches_numpy():
    store = InMemoryStateStore()
    amounts = [150_000, 900_000, 40_000, 2_500_000, 320_000, 77_000, 1_200_000]
    for i, a in enumerate(amounts):
        store.record(make_event(minutes=i, amount=a, n=i), a)
    s = store.load("acc_000001")
    logs = np.log(amounts)
    assert s.n == len(amounts)
    assert s.mean == pytest.approx(logs.mean())
    assert s.m2 / (s.n - 1) == pytest.approx(logs.var(ddof=1))


def test_txns_trimmed_to_24h():
    store = InMemoryStateStore()
    store.record(make_event(minutes=0, n=1), 1000)
    store.record(make_event(minutes=60 * 24 + 5, n=2), 1000)
    assert len(store.load("acc_000001").txns) == 1


def test_out_of_order_event_is_rejected():
    store = InMemoryStateStore()
    store.record(make_event(minutes=10, n=1), 1000)
    with pytest.raises(OutOfOrderEventError):
        store.record(make_event(minutes=5, n=2), 1000)


def test_equal_timestamps_are_allowed():
    store = InMemoryStateStore()
    store.record(make_event(minutes=10, n=1), 1000)
    store.record(make_event(minutes=10, n=2), 1000)
    assert store.load("acc_000001").n == 2


def test_device_memory_is_capped_and_evicts_least_recent():
    store = InMemoryStateStore()
    for i in range(MAX_DEVICES + 5):
        store.record(make_event(minutes=i, device=f"dev_{i:03d}", n=i), 1000)
    devices = store.load("acc_000001").devices
    assert len(devices) == MAX_DEVICES
    assert "dev_000" not in devices and f"dev_{MAX_DEVICES + 4:03d}" in devices


def test_loaded_state_is_a_snapshot_not_a_live_view():
    store = InMemoryStateStore()
    store.record(make_event(minutes=0, n=1), 1000)
    snapshot = store.load("acc_000001")
    store.record(make_event(minutes=1, n=2), 1000)
    assert snapshot.n == 1 and len(snapshot.txns) == 1
    with pytest.raises(TypeError):
        snapshot.devices["x"] = 1  # type: ignore[index]
