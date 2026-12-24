"""Seeding the demo's account state (Chat 2, addendum 2A, 3A, 3D)."""

from datetime import timedelta

import pytest

import fraudsvc.demo.seed as seed_module
from fraudsvc.core.features import FeatureExtractor
from fraudsvc.core.redis_state import RedisStateStore
from fraudsvc.core.streams import StreamNames
from fraudsvc.demo.memory_redis import MemoryRedis
from fraudsvc.demo.seed import (
    MAX_BATCH_COMMANDS,
    SEED_COMMANDS_PER_S,
    Pacer,
    clear,
    replay,
    seed,
)
from fraudsvc.demo.timeline import START_HOUR, build_timeline
from fraudsvc.producer.population import GeneratorConfig
from fraudsvc.scorer.lease import Lease, LeaseLostError

SMALL = GeneratorConfig(n_accounts=12, days=16, seed=44)


class Clock:
    def __init__(self):
        self.now = 0.0

    def sleep(self, seconds):
        self.now += seconds


class Killed(BaseException):
    pass


def fast_pacer():
    return Pacer(per_s=1_000_000, sleep=lambda _s: None)


@pytest.fixture(scope="module")
def timeline():
    return build_timeline(SMALL, start_day=14)


# ---------------------------------------------------------------- no Redis needed


def test_the_timeline_splits_at_day_14_and_is_the_same_every_time(timeline):
    again = build_timeline(SMALL, start_day=14)
    assert [e.txn_id for e in timeline.warmup] == [e.txn_id for e in again.warmup]
    assert [e.txn_id for e, _ in timeline.live] == [e.txn_id for e, _ in again.live]
    assert timeline.warmup and timeline.live
    cutoff = timeline.live[0][0].occurred_at
    assert all(e.occurred_at < cutoff for e in timeline.warmup)


def test_the_demo_opens_at_08_00_utc_on_day_14(timeline):
    # Kola's start time (step 8c-2): day 14 up to 07:59 is warm-up, never published.
    opening = SMALL.start + timedelta(days=14, hours=8)
    assert START_HOUR == 8
    assert timeline.live[0][0].occurred_at >= opening
    assert all(e.occurred_at < opening for e in timeline.warmup)
    assert any(e.occurred_at >= SMALL.start + timedelta(days=14) for e in timeline.warmup)
    midnight = build_timeline(SMALL, start_day=14, start_hour=0)
    assert len(midnight.warmup) < len(timeline.warmup)
    assert len(midnight.live) - len(timeline.live) == len(timeline.warmup) - len(midnight.warmup)


def test_memory_redis_orders_and_trims_like_redis():
    r = MemoryRedis()
    r.zadd("z", {"b": 1, "a": 1, "c": 2, "d": 0})
    assert r.zrange("z", 0, -1) == [b"d", b"a", b"b", b"c"]  # (score, member) order
    r.zremrangebyrank("z", 0, -3)  # keep the top two
    assert r.zrange("z", 0, -1, withscores=True) == [(b"b", 1.0), (b"c", 2.0)]
    r.zremrangebyscore("z", "-inf", 1)  # inclusive
    assert r.zrange("z", 0, -1) == [b"c"]


def test_seeding_never_sends_more_than_60_commands_in_any_second():
    clock = Clock()
    pacer = Pacer(clock=lambda: clock.now, sleep=clock.sleep)
    pacer.log = sends = []
    for n in [MAX_BATCH_COMMANDS, 53, 1, 5, 5, 60, 12, 60, 60, 7, 1, 1, 1, 58, 2]:
        pacer.reserve(n)
    assert clock.now > 0
    for t, _ in sends:
        in_window = sum(n for at, n in sends if t <= at < t + 1.0)
        assert in_window <= SEED_COMMANDS_PER_S, (t, in_window)


def test_a_batch_bigger_than_the_pace_is_refused():
    with pytest.raises(ValueError, match="over the pace"):
        Pacer(sleep=lambda _s: None).reserve(SEED_COMMANDS_PER_S + 1)


# ---------------------------------------------------------------- real Redis


def keys_and_values(client, prefix):
    """Every account key under the prefix, with its raw contents, prefix removed."""
    out = {}
    for key in client.scan_iter(match=f"{prefix}acct:*", count=1000):
        name = key.decode().removeprefix(prefix)
        if client.type(key) == b"zset":
            out[name] = client.zrange(key, 0, -1, withscores=True)
        else:
            out[name] = client.hgetall(key)
    return out


def held_lease(client, names):
    lease = Lease(client, names.lease)
    lease.acquire()
    return lease


@pytest.mark.redis
def test_seeded_keys_are_byte_for_byte_what_record_writes(redis_client, redis_prefix, timeline):
    names = StreamNames(redis_prefix)
    reference = f"{redis_prefix}ref:"
    store = RedisStateStore(redis_client, reference)
    for profile in timeline.profiles:
        store.put_profile(profile)
    extractor = FeatureExtractor(store)
    for event in timeline.warmup:
        extractor.process(event)

    lease = held_lease(redis_client, names)
    seed(redis_client, names, lease, timeline.profiles, timeline.warmup, fast_pacer(), lambda: None)

    seeded = keys_and_values(redis_client, redis_prefix)
    expected = keys_and_values(redis_client, reference)
    seeded = {k: v for k, v in seeded.items() if not k.startswith("ref:")}
    assert seeded == expected
    assert len(expected) >= 7 * len(timeline.profiles) - len(timeline.profiles)
    seeded_store = RedisStateStore(redis_client, redis_prefix)
    for profile in timeline.profiles:
        assert seeded_store.load(profile.account_id) == store.load(profile.account_id)
    assert redis_client.get(names.demo_cursor) == b"0"
    assert redis_client.get(names.demo_pass) == b"1"


@pytest.mark.redis
def test_a_crash_during_seeding_leaves_no_cursor_and_the_next_seed_is_clean(
    redis_client, redis_prefix, timeline, monkeypatch
):
    names = StreamNames(redis_prefix)
    lease = held_lease(redis_client, names)
    real = seed_module._fenced
    calls = []

    def dies_on_third(*args, **kwargs):
        calls.append(1)
        if len(calls) == 3:
            raise Killed("crash during seeding")
        return real(*args, **kwargs)

    monkeypatch.setattr(seed_module, "_fenced", dies_on_third)
    with pytest.raises(Killed):
        seed(
            redis_client,
            names,
            lease,
            timeline.profiles,
            timeline.warmup,
            fast_pacer(),
            lambda: None,
        )
    assert not redis_client.exists(names.demo_cursor)

    monkeypatch.setattr(seed_module, "_fenced", real)
    seed(redis_client, names, lease, timeline.profiles, timeline.warmup, fast_pacer(), lambda: None)
    memory = replay(timeline.profiles, timeline.warmup, redis_prefix)
    store = RedisStateStore(redis_client, redis_prefix)
    expected = RedisStateStore(memory, redis_prefix)  # type: ignore[arg-type]
    for profile in timeline.profiles:
        assert store.load(profile.account_id) == expected.load(profile.account_id)
    assert redis_client.get(names.demo_cursor) == b"0"


@pytest.mark.redis
def test_clearing_removes_state_dedupe_and_failures_only(redis_client, redis_prefix):
    names = StreamNames(redis_prefix)
    lease = held_lease(redis_client, names)
    for key in ("acct:acc_000001:stats", "dedupe:x", "fail:y", "truth:z", "demo:pass"):
        redis_client.set(f"{redis_prefix}{key}", "1")
    deleted = clear(redis_client, names, lease, fast_pacer(), lambda: None)
    assert deleted == 3
    left = sorted(
        k.decode().removeprefix(redis_prefix) for k in redis_client.scan_iter(f"{redis_prefix}*")
    )
    assert left == ["demo:pass", "scorer:lease", "truth:z"]


@pytest.mark.redis
def test_seeding_stops_if_the_lease_is_lost(redis_client, redis_prefix, timeline):
    names = StreamNames(redis_prefix)
    lease = held_lease(redis_client, names)
    redis_client.set(names.lease, "someone-else")
    with pytest.raises(LeaseLostError):
        seed(
            redis_client,
            names,
            lease,
            timeline.profiles,
            timeline.warmup,
            fast_pacer(),
            lambda: None,
        )
    assert not redis_client.exists(names.demo_cursor)
