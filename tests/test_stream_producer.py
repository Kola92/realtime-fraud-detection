"""The producer against real Redis: truth with its event, backpressure, and a small end-to-end.

Needs Redis (REDIS_URL): skipped on the laptop, enforced in CI.
"""

import numpy as np
import pytest

from fraudsvc.core.features import FEATURE_NAMES
from fraudsvc.core.redis_state import RedisStateStore
from fraudsvc.core.streams import GROUP, StreamNames, decode_event
from fraudsvc.evaluation.harness import score_accounts
from fraudsvc.producer.population import GeneratorConfig, build_population
from fraudsvc.producer.publisher import (
    BackpressureTimeout,
    Publisher,
    labelled_events,
    truth_fields,
    truth_key,
)
from fraudsvc.scorer.consumer import Scorer, scored_payload
from fraudsvc.scorer.model import LiveModel

pytestmark = pytest.mark.redis

SMALL = GeneratorConfig(n_accounts=8, days=20)


@pytest.fixture(scope="module")
def small_traffic():
    return list(labelled_events(SMALL))


def no_sleep(_seconds):
    pass


def test_every_injected_event_lands_with_its_truth_and_normal_events_with_none(
    redis_client, redis_prefix, small_traffic
):
    names = StreamNames(redis_prefix)
    publisher = Publisher(redis_client, names, limit=len(small_traffic) + 1)
    for event, truth in small_traffic:
        publisher.publish(event, truth)

    entries = redis_client.xrange(names.raw)
    assert [decode_event(f) for _, f in entries] == [e for e, _ in small_traffic]
    labelled = [(e, t) for e, t in small_traffic if t is not None]
    assert labelled, "the small population should carry at least one scenario"
    for event, truth in labelled:
        stored = redis_client.hgetall(truth_key(names, event.txn_id))
        assert {k.decode(): v.decode() for k, v in stored.items()} == truth_fields(truth)
        assert redis_client.ttl(truth_key(names, event.txn_id)) == -1  # evaluation: no expiry
    for event, truth in small_traffic:
        if truth is None:
            assert not redis_client.exists(truth_key(names, event.txn_id))


def test_demo_truth_keys_expire(redis_client, redis_prefix, small_traffic):
    names = StreamNames(redis_prefix)
    publisher = Publisher(redis_client, names, truth_ttl_s=100, limit=len(small_traffic) + 1)
    event, truth = next((e, t) for e, t in small_traffic if t is not None)
    publisher.publish(event, truth)
    assert 0 < redis_client.ttl(truth_key(names, event.txn_id)) <= 100


def test_the_producer_pauses_at_the_limit_and_drops_nothing(
    redis_client, redis_prefix, small_traffic
):
    names = StreamNames(redis_prefix)
    publisher = Publisher(redis_client, names, limit=20, sleep=no_sleep)
    events = small_traffic[:30]
    for event, truth in events[:20]:
        publisher.publish(event, truth, timeout_s=0.4)
    with pytest.raises(BackpressureTimeout):
        publisher.publish(*events[20], timeout_s=0.4)
    assert redis_client.xlen(names.raw) == 20


def test_delivered_but_unacked_entries_still_count_against_the_limit(
    redis_client, redis_prefix, small_traffic
):
    """lag alone would read 10 here and let the producer run on; lag + pending reads 20."""
    names = StreamNames(redis_prefix)
    publisher = Publisher(redis_client, names, limit=20, sleep=no_sleep)
    for event, truth in small_traffic[:20]:
        publisher.publish(event, truth)
    delivered = redis_client.xreadgroup(GROUP, "scorer-1", {names.raw: ">"}, count=10)[0][1]
    assert publisher.backlog() == 20
    with pytest.raises(BackpressureTimeout):
        publisher.publish(*small_traffic[20], timeout_s=0.4)

    redis_client.xack(names.raw, GROUP, *[entry_id for entry_id, _ in delivered[:5]])
    publisher.publish(*small_traffic[20], timeout_s=0.4)
    assert redis_client.xlen(names.raw) == 21


def test_unknown_lag_pauses_the_producer(redis_client, redis_prefix, small_traffic):
    """After an XDEL, Redis reports the group's lag as nil. Unknown must mean pause, not zero."""
    names = StreamNames(redis_prefix)
    publisher = Publisher(redis_client, names, limit=20, sleep=no_sleep)
    for event, truth in small_traffic[:3]:
        publisher.publish(event, truth)
    middle = redis_client.xrange(names.raw)[1][0]
    redis_client.xdel(names.raw, middle)

    assert publisher.backlog() is None
    with pytest.raises(BackpressureTimeout, match="unknown"):
        publisher.wait_for_room(timeout_s=0.4)


def test_small_population_through_both_streams_matches_the_in_memory_path(
    redis_client, redis_prefix, small_traffic
):
    """The streams must not change a feature or a rule verdict. Commit 4 runs this at 50 x 20
    with the model and crash points; this is the small version for the producer commit."""
    from sklearn.ensemble import IsolationForest

    names = StreamNames(redis_prefix)
    store = RedisStateStore(redis_client, redis_prefix)
    for hp in build_population(SMALL):
        store.put_profile(hp.profile)
    rows = np.random.default_rng(7).normal(size=(300, len(FEATURE_NAMES)))
    forest = IsolationForest(n_estimators=20, max_samples=64, random_state=7).fit(rows)
    scorer = Scorer(redis_client, store, LiveModel(forest, 0.55, "test-model"), names)
    scorer.start()
    publisher = Publisher(redis_client, names, limit=len(small_traffic) + 1)
    for event, truth in small_traffic:
        publisher.publish(event, truth)
    while scorer.poll_once():
        pass

    out = {
        p["txn_id"]: p for p in (scored_payload(f) for _, f in redis_client.xrange(names.scored))
    }
    memory = score_accounts(SMALL, keep_txn_ids=True)
    assert len(out) == len(memory) == len(small_traffic)
    for row, txn_id in enumerate(memory.txn_ids):
        assert tuple(out[txn_id]["features"]) == tuple(memory.features[row])
        assert ("RULE" in out[txn_id]["flag_reasons"]) is bool(memory.rule_flag[row])
