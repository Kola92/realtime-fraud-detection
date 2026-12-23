"""RedisStateStore against InMemoryStateStore (ADR-007 parity, ADR-014).

Every test here needs a real Redis server: it skips when REDIS_URL is unset and errors when the
server is unreachable (tests/conftest.py).
"""

import os

import numpy as np
import pydantic
import pytest
import redis
from test_state import T0, make_event

import fraudsvc.core.redis_state as redis_state_module
from fraudsvc.core.models import AccountProfile
from fraudsvc.core.redis_state import RedisStateStore
from fraudsvc.core.state import (
    MAX_DEVICES,
    WINDOW_24H_MS,
    ConcurrentUpdateError,
    InMemoryStateStore,
    OutOfOrderEventError,
    UnknownAccountError,
)
from fraudsvc.evaluation.harness import score_accounts
from fraudsvc.producer.population import GeneratorConfig

pytestmark = pytest.mark.redis

PARITY = GeneratorConfig(n_accounts=50, days=20)  # same size as the step 6 parity fixture

PROFILE = AccountProfile(
    account_id="acc_000001",
    created_at=T0,
    home_country="NG",
    home_city="Lagos",
    home_lat=6.524379,
    home_lon=3.379206,
    home_tz="Africa/Lagos",
)


def snapshot(store, account_id="acc_000001"):
    """Comparable form of a snapshot. Same-millisecond events may come back in another order
    from Redis (by txn_id), and no feature depends on that order, so txns are sorted."""
    s = store.load(account_id)
    return (
        sorted(s.txns),
        s.n,
        s.mean,
        s.m2,
        dict(s.devices),
        dict(s.merchants),
        dict(s.countries),
        s.last,
    )


def feed(stores, events):
    for i, event in enumerate(events):
        for store in stores:
            store.record(event, event.amount_minor + i)


def test_profile_round_trip_is_exact(redis_store):
    redis_store.put_profile(PROFILE)
    assert redis_store.get_profile("acc_000001") == PROFILE


def test_unknown_account_raises(redis_store):
    with pytest.raises(UnknownAccountError):
        redis_store.get_profile("acc_999999")


def test_tampered_profile_is_rejected_on_read(redis_store, redis_client):
    """Anyone with the password can write to the demo database (ADR-014 D4), so reads validate."""
    redis_store.put_profile(PROFILE)
    key = next(redis_client.scan_iter(match="test:*acc_000001:profile"))
    redis_client.hset(key, "home_lat", "999")
    with pytest.raises(pydantic.ValidationError):
        redis_store.get_profile("acc_000001")


def test_empty_state_matches(redis_store):
    assert snapshot(redis_store) == snapshot(InMemoryStateStore())


def test_snapshot_matches_after_events(redis_store):
    memory = InMemoryStateStore()
    events = [
        make_event(minutes=0, n=1),
        make_event(minutes=5, n=2, device="dev_b", merchant="mch_b"),
        make_event(minutes=5, n=3, device=None, country="GH"),  # same minute, no device
        make_event(minutes=90, n=4, merchant="mch_c"),
    ]
    feed([memory, redis_store], events)
    assert snapshot(redis_store) == snapshot(memory)


def test_24h_window_trims_at_exactly_24h(redis_store):
    """An entry exactly 24h older than the newest goes; one a minute younger stays."""
    memory = InMemoryStateStore()
    day = WINDOW_24H_MS // 60_000
    events = [
        make_event(minutes=0, n=1),
        make_event(minutes=1, n=2),
        make_event(minutes=day, n=3),
    ]
    feed([memory, redis_store], events)
    assert snapshot(redis_store) == snapshot(memory)
    assert [ts for ts, _ in redis_store.load("acc_000001").txns] == [
        ts for ts, _ in memory.load("acc_000001").txns
    ]
    assert len(memory.load("acc_000001").txns) == 2


def test_eviction_tie_matches_at_the_cap(redis_store):
    """MAX_DEVICES + 1 devices in the same minute: all tie on last seen, so the smallest key goes
    in both stores."""
    memory = InMemoryStateStore()
    events = [
        make_event(minutes=0, n=i, device=f"dev_{MAX_DEVICES - i:03d}")
        for i in range(MAX_DEVICES + 1)
    ]
    feed([memory, redis_store], events)
    devices = dict(redis_store.load("acc_000001").devices)
    assert devices == dict(memory.load("acc_000001").devices)
    assert len(devices) == MAX_DEVICES
    assert "dev_000" not in devices


def test_out_of_order_event_is_rejected_and_writes_nothing(redis_store):
    redis_store.record(make_event(minutes=10, n=1), 1_000_000)
    before = snapshot(redis_store)
    with pytest.raises(OutOfOrderEventError):
        redis_store.record(make_event(minutes=9, n=2), 1_000_000)
    assert snapshot(redis_store) == before


def test_welford_floats_round_trip_exactly(redis_store):
    memory = InMemoryStateStore()
    events = [make_event(minutes=m, n=m) for m in range(0, 60 * 30, 7)]
    for i, event in enumerate(events):
        amount = 1_000_003 + i * 7_919
        memory.record(event, amount)
        redis_store.record(event, amount)
    a, b = redis_store.load("acc_000001"), memory.load("acc_000001")
    assert (a.n, a.mean, a.m2) == (b.n, b.mean, b.m2)  # exact, not approximately equal


@pytest.fixture(scope="module")
def in_memory_rows():
    return score_accounts(PARITY, keep_txn_ids=True)


def test_parity_features_and_rules_match_in_memory(in_memory_rows, redis_store):
    """ADR-007: the same events through both stores give identical features and verdicts."""
    on_redis = score_accounts(PARITY, keep_txn_ids=True, new_store=lambda: redis_store)
    assert len(on_redis) == len(in_memory_rows) > 2000
    assert on_redis.txn_ids == in_memory_rows.txn_ids
    assert np.array_equal(on_redis.features, in_memory_rows.features)
    assert np.array_equal(on_redis.rule_flag, in_memory_rows.rule_flag)
    assert np.array_equal(on_redis.rule_codes, in_memory_rows.rule_codes)


def test_second_writer_between_read_and_exec_raises_and_one_update_stands(redis_store, monkeypatch):
    """Two clients, one account. B records while A sits between its read and its EXEC.

    A must raise ConcurrentUpdateError, not retry, and the stored state must be exactly B's
    one update. The pause is made by wrapping the log() that record() calls after reading."""
    second_client = redis.Redis.from_url(os.environ["REDIS_URL"])  # its own connection
    writer_a = redis_store
    writer_b = RedisStateStore(second_client, prefix=redis_store._prefix)
    event_a, event_b = make_event(minutes=0, n=1), make_event(minutes=0, n=2)

    real_log = redis_state_module.log
    interleaved = []

    def log_after_b_writes(value):
        if not interleaved:
            interleaved.append(True)
            writer_b.record(event_b, 2_000_003)  # its own log() call takes the plain path
        return real_log(value)

    monkeypatch.setattr(redis_state_module, "log", log_after_b_writes)
    try:
        with pytest.raises(ConcurrentUpdateError):
            writer_a.record(event_a, 1_000_003)
    finally:
        second_client.close()

    only_b = InMemoryStateStore()
    only_b.record(event_b, 2_000_003)
    assert interleaved == [True]
    assert snapshot(redis_store) == snapshot(only_b)
