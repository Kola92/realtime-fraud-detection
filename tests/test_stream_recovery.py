"""Dead letters, the failure counter, XAUTOCLAIM and the lease when its key is gone.

Needs Redis (REDIS_URL): skipped on the laptop, enforced in CI.
"""

import pytest
from test_state import make_event
from test_stream_scorer import (
    PROFILE,
    Killed,
    new_scorer,
    pending,
    publish,
    scored_entries,
)

import fraudsvc.scorer.consumer as consumer_module
from fraudsvc.core.redis_state import RedisStateStore
from fraudsvc.core.state import ConcurrentUpdateError
from fraudsvc.core.streams import GROUP, StreamNames, encode_event
from fraudsvc.scorer.consumer import MAX_FAILURES
from fraudsvc.scorer.lease import LeaseLostError

pytestmark = pytest.mark.redis

# Every poll claims stale entries at once, so a failed message comes back on the next poll.
EAGER = {"claim_every_ms": 0, "claim_min_idle_ms": 0, "block_ms": 20}


@pytest.fixture
def setup(redis_client, redis_prefix, model):
    names = StreamNames(redis_prefix)
    store = RedisStateStore(redis_client, redis_prefix)
    store.put_profile(PROFILE)
    scorer = new_scorer(redis_client, names, model, **EAGER)
    scorer.start()
    return redis_client, names, store, scorer


def dead_entries(client, names):
    return [{k.decode(): v.decode() for k, v in f.items()} for _, f in client.xrange(names.dead)]


def drain(scorer, rounds=20):
    for _ in range(rounds):
        scorer.poll_once()


def fail_on(monkeypatch, txn_id):
    """Rule evaluation raises for one event, every time: a poison message. Returns the attempts."""
    real = consumer_module.evaluate_rules
    attempts = []

    def evaluate(event, *args):
        if event.txn_id == txn_id:
            attempts.append(True)
            raise ValueError("poison")
        return real(event, *args)

    monkeypatch.setattr(consumer_module, "evaluate_rules", evaluate)
    return attempts


def test_a_poison_message_is_dead_lettered_after_exactly_three_counted_failures(setup, monkeypatch):
    """Retried in place, so the account's later event still comes after it, in order."""
    client, names, _, scorer = setup
    good1, poison, good2 = (make_event(minutes=i, n=i + 1) for i in range(3))
    publish(client, names, good1, poison, good2)
    attempts = fail_on(monkeypatch, poison.txn_id)

    drain(scorer)

    assert len(attempts) == MAX_FAILURES
    [dead] = dead_entries(client, names)
    assert dead["reason"] == "failed"
    assert dead["failures"] == str(MAX_FAILURES)
    assert dead["error"] == "ValueError: poison"
    assert dead["payload"] == encode_event(poison)["payload"]
    assert int(dead["deliveries"]) >= 1
    assert [p["txn_id"] for p in scored_entries(client, names)] == [
        str(good1.txn_id),
        str(good2.txn_id),
    ]
    assert not client.exists(names.fail(poison.txn_id))
    assert pending(client, names) == 0


def test_the_failure_count_survives_a_restart(redis_client, redis_prefix, model, monkeypatch):
    """Two counted failures, a crash, a restart: the third failure dead-letters it."""
    client, names = redis_client, StreamNames(redis_prefix)
    store = RedisStateStore(client, redis_prefix)
    store.put_profile(PROFILE)
    poison = make_event(n=1)
    publish(client, names, poison)
    attempts = fail_on(monkeypatch, poison.txn_id)
    killed = []
    scorer = new_scorer(client, names, model, **EAGER)
    scorer.start()
    real_log = consumer_module.log.warning

    def warn_then_maybe_kill(msg, failures, *rest):
        real_log(msg, failures, *rest)
        if failures == 2 and not killed:
            killed.append(True)
            raise Killed("killed between tries")

    monkeypatch.setattr(consumer_module.log, "warning", warn_then_maybe_kill)
    with pytest.raises(Killed):
        scorer.poll_once()
    assert client.get(names.fail(poison.txn_id)) == b"2"

    client.delete(names.lease)
    restarted = new_scorer(client, names, model, **EAGER)
    restarted.start()
    drain(restarted, rounds=2)

    assert len(attempts) == MAX_FAILURES
    [dead] = dead_entries(client, names)
    assert dead["failures"] == str(MAX_FAILURES)
    assert pending(client, names) == 0


def test_a_good_message_redelivered_by_three_restarts_is_scored_once_not_dead_lettered(
    redis_client, redis_prefix, model, monkeypatch
):
    """Crashes are not message failures. Only fail:{txn_id} counts toward the dead letter."""
    client, names = redis_client, StreamNames(redis_prefix)
    store = RedisStateStore(client, redis_prefix)
    store.put_profile(PROFILE)
    event = make_event(n=1)
    publish(client, names, event)
    real = consumer_module.compute_features
    kills = []

    def killed_three_times(*args):
        if len(kills) < 3:
            kills.append(True)
            raise Killed("scorer process killed")
        return real(*args)

    monkeypatch.setattr(consumer_module, "compute_features", killed_three_times)
    for _ in range(4):
        client.delete(names.lease)  # the dead scorer's lease lapses
        scorer = new_scorer(client, names, model, **EAGER)
        scorer.start()
        try:
            scorer.poll_once()
        except Killed:
            continue

    assert len(kills) == 3
    assert dead_entries(client, names) == []
    assert len(scored_entries(client, names)) == 1
    assert store.load("acc_000001").n == 1
    assert pending(client, names) == 0


@pytest.mark.parametrize(
    ("make_fields", "reason"),
    [
        (lambda: {"v": "1", "payload": "not json"}, "invalid"),
        (
            lambda: encode_event(make_event(n=1).model_copy(update={"account_id": "acc_999999"})),
            "unknown_account",
        ),
    ],
)
def test_messages_no_retry_can_fix_go_straight_to_the_dead_stream(setup, make_fields, reason):
    client, names, _, scorer = setup
    client.xadd(names.raw, make_fields())
    drain(scorer, rounds=2)

    [dead] = dead_entries(client, names)
    assert dead["reason"] == reason
    assert dead["failures"] == "0"
    assert scored_entries(client, names) == []
    assert pending(client, names) == 0


def test_an_out_of_order_event_goes_straight_to_the_dead_stream(setup):
    client, names, store, scorer = setup
    later, earlier = make_event(minutes=10, n=1), make_event(minutes=5, n=2)
    publish(client, names, later, earlier)
    drain(scorer, rounds=2)

    [dead] = dead_entries(client, names)
    assert dead["reason"] == "out_of_order"
    assert [p["txn_id"] for p in scored_entries(client, names)] == [str(later.txn_id)]
    assert store.load("acc_000001").n == 1
    assert pending(client, names) == 0


def test_stop_the_scorer_errors_are_never_counted(setup, monkeypatch, redis_prefix):
    client, names, _, scorer = setup
    event, other = make_event(minutes=5, n=1), make_event(minutes=1, n=2)
    publish(client, names, event)
    intruder = RedisStateStore(client, redis_prefix)
    real = consumer_module.compute_features
    done = []

    def intrude(*args):
        if not done:
            done.append(True)
            intruder.record(other, 2_000_003)
        return real(*args)

    monkeypatch.setattr(consumer_module, "compute_features", intrude)
    with pytest.raises(ConcurrentUpdateError):
        scorer.poll_once()

    assert not client.exists(names.fail(event.txn_id))
    assert dead_entries(client, names) == []
    assert pending(client, names) == 1


def test_a_dead_letter_move_by_a_scorer_that_lost_its_lease_writes_nothing(setup):
    client, names, _, scorer = setup
    client.xadd(names.raw, {"v": "1", "payload": "not json"})
    [(entry_id, fields)] = client.xreadgroup(GROUP, "scorer-1", {names.raw: ">"})[0][1]
    client.set(names.lease, "the-other-scorer", px=15_000)

    with pytest.raises(LeaseLostError):
        scorer.handle(entry_id, fields)

    assert dead_entries(client, names) == []
    assert pending(client, names) == 1


def test_renewal_after_the_lease_expired_with_no_one_else_stops_the_scorer(setup):
    """Chat 2, commit 1+2 review, section 2: a missing lease key is a lost lease. Only a fresh
    start, through SET NX, may take it again."""
    client, names, store, scorer = setup
    first, second = make_event(minutes=0, n=1), make_event(minutes=1, n=2)
    publish(client, names, first)
    scorer.poll_once()
    client.delete(names.lease)  # expired by hand between two messages
    publish(client, names, second)
    scorer._renewed_at = 0.0  # make the next renewal due

    with pytest.raises(LeaseLostError):
        scorer.poll_once()

    assert not client.exists(names.lease)
    assert [p["txn_id"] for p in scored_entries(client, names)] == [str(first.txn_id)]
    assert store.load("acc_000001").n == 1


def test_xautoclaim_brings_back_an_entry_left_by_a_dead_scorer(setup):
    client, names, _, scorer = setup
    event = make_event(n=1)
    publish(client, names, event)
    client.xreadgroup(GROUP, "scorer-0", {names.raw: ">"})  # read, never acked: scorer-0 died

    drain(scorer, rounds=2)

    assert [p["txn_id"] for p in scored_entries(client, names)] == [str(event.txn_id)]
    assert pending(client, names) == 0
    assert scorer.trimmed_claims == 0


def test_xautoclaim_counts_pending_entries_that_were_already_trimmed(setup):
    client, names, _, scorer = setup
    publish(client, names, make_event(n=1))
    [(entry_id, _)] = client.xreadgroup(GROUP, "scorer-0", {names.raw: ">"})[0][1]
    client.xdel(names.raw, entry_id)  # what MAXLEN trimming does to an old pending entry

    scorer.claim_stale()

    assert scorer.trimmed_claims == 1
