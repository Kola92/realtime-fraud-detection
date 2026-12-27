"""The stream scorer against real Redis: one transaction per message, the lease and its fence.

Every test needs Redis (REDIS_URL): skipped on the laptop, enforced in CI. The model is a small
Isolation Forest trained here on random rows; these tests are about the stream mechanics, and
the evaluation model in artifacts/ is gitignored, so CI could not load it anyway.
"""

import time
from datetime import timedelta

import pytest
from test_state import T0, make_event

import fraudsvc.scorer.consumer as consumer_module
from fraudsvc.core.features import FeatureExtractor
from fraudsvc.core.models import AccountProfile
from fraudsvc.core.redis_state import RedisStateStore
from fraudsvc.core.rules import evaluate_rules
from fraudsvc.core.state import ConcurrentUpdateError, InMemoryStateStore
from fraudsvc.core.streams import GROUP, StreamNames, encode_event
from fraudsvc.scorer.consumer import Outcome, Scorer, ScorerConfig, scored_payload
from fraudsvc.scorer.lease import Lease, LeaseHeldError, LeaseLostError

pytestmark = pytest.mark.redis

PROFILE = AccountProfile(
    account_id="acc_000001",
    created_at=T0 - timedelta(days=400),
    home_country="NG",
    home_city="Lagos",
    home_lat=6.524379,
    home_lon=3.379206,
    home_tz="Africa/Lagos",
)


@pytest.fixture
def env(redis_client, redis_prefix, model):
    names = StreamNames(redis_prefix)
    store = RedisStateStore(redis_client, redis_prefix)
    store.put_profile(PROFILE)
    scorer = Scorer(redis_client, store, model, names)
    scorer.start()
    return redis_client, names, store, scorer


class Killed(BaseException):
    """A process kill: not an Exception, so no handler in the scorer can catch it."""


def new_scorer(client, names, model, **config):
    store = RedisStateStore(client, names.prefix)
    return Scorer(client, store, model, names, ScorerConfig(**config))


def publish(client, names, *events):
    for event in events:
        client.xadd(names.raw, encode_event(event))


def scored_entries(client, names):
    return [scored_payload(fields) for _, fields in client.xrange(names.scored)]


def pending(client, names):
    return client.xpending(names.raw, GROUP)["pending"]


def nothing_written(client, names, store, event):
    """No scored event, no state, no dedupe mark: the step left no trace."""
    assert scored_entries(client, names) == []
    assert store.load(event.account_id).n == 0
    assert not client.exists(names.dedupe(event.txn_id))


def pause_inside_step(monkeypatch, action):
    """Run action() once, inside the scorer step, after its WATCH and load, before its EXEC."""
    real = consumer_module.compute_features
    done = []

    def wrapped(*args):
        if not done:
            done.append(True)
            action()
        return real(*args)

    monkeypatch.setattr(consumer_module, "compute_features", wrapped)
    return done


def test_one_message_is_scored_stored_marked_and_acked_together(env):
    client, names, store, scorer = env
    event = make_event(n=1)
    publish(client, names, event)

    assert scorer.poll_once() == 1

    [out] = scored_entries(client, names)
    expected = FeatureExtractor(memory := InMemoryStateStore())
    memory.put_profile(PROFILE)
    vector = expected.process(event)
    assert tuple(out["features"]) == vector
    assert [h["code"] for h in out["rule_hits"]] == [
        h.code for h in evaluate_rules(event, PROFILE, vector).hits
    ]
    assert out["txn_id"] == str(event.txn_id)
    assert "is_fraud" not in out and "scenario" not in out
    assert store.load("acc_000001").n == 1
    assert pending(client, names) == 0
    assert 0 < client.ttl(names.dedupe(event.txn_id)) <= consumer_module.DEDUPE_TTL_S


def test_the_pass_field_is_copied_and_its_absence_is_not_an_error(env):
    """The demo's pass rides on txn.raw and is copied to txn.scored; an entry without it (the
    plain producer) is scored normally and its scored entry has none (DATA_MODEL section 1)."""
    client, names, _store, scorer = env
    plain, marked = make_event(n=1), make_event(n=2)
    publish(client, names, plain)
    client.xadd(names.raw, {**encode_event(marked), "pass": "3"})
    while scorer.poll_once():
        pass
    fields = [f for _, f in client.xrange(names.scored)]
    assert [f.get(b"pass") for f in fields] == [None, b"3"]
    assert client.xlen(names.dead) == 0


def test_a_duplicate_from_the_producer_is_scored_once_and_both_entries_acked(env):
    client, names, store, scorer = env
    event = make_event(n=1)
    publish(client, names, event, event)

    scorer.poll_once()

    assert len(scored_entries(client, names)) == 1
    assert store.load("acc_000001").n == 1
    assert pending(client, names) == 0


def test_a_crash_before_exec_writes_nothing_and_the_restart_scores_it_once(env, monkeypatch, model):
    client, names, store, scorer = env
    event = make_event(n=1)
    publish(client, names, event)

    def crash():
        raise Killed("killed mid-step")

    pause_inside_step(monkeypatch, crash)
    with pytest.raises(Killed):
        scorer.poll_once()
    nothing_written(client, names, store, event)
    assert pending(client, names) == 1

    client.delete(names.lease)  # the dead scorer's lease lapses
    restarted = new_scorer(client, names, model)
    restarted.start()
    restarted.poll_once()  # replays its own pending entry first (fixed consumer name)

    assert len(scored_entries(client, names)) == 1
    assert store.load("acc_000001").n == 1
    assert pending(client, names) == 0


def test_a_second_writer_during_the_step_stops_the_scorer_and_leaves_the_message_pending(
    env, monkeypatch, redis_prefix
):
    client, names, store, scorer = env
    event, other = make_event(minutes=5, n=1), make_event(minutes=1, n=2)
    publish(client, names, event)
    intruder = RedisStateStore(client, redis_prefix)
    pause_inside_step(monkeypatch, lambda: intruder.record(other, 2_000_003))

    with pytest.raises(ConcurrentUpdateError):
        scorer.poll_once()

    assert scored_entries(client, names) == []
    assert not client.exists(names.dedupe(event.txn_id))
    assert store.load("acc_000001").n == 1  # the intruder's event only
    assert pending(client, names) == 1


def test_a_scorer_whose_lease_was_taken_writes_nothing(env):
    """The stalled holder: its lease lapsed and another scorer took it before this step began."""
    client, names, store, scorer = env
    event = make_event(n=1)
    publish(client, names, event)
    client.set(names.lease, "the-other-scorer", px=15_000)

    with pytest.raises(LeaseLostError):
        scorer.poll_once()

    nothing_written(client, names, store, event)
    assert pending(client, names) == 1


def test_a_takeover_while_paused_mid_step_aborts_the_exec(env, monkeypatch, model):
    """A stalls inside the step; its lease lapses and B takes over; A's EXEC must abort."""
    client, names, store, scorer = env
    event = make_event(n=1)
    publish(client, names, event)
    b = new_scorer(client, names, model)

    def lapse_and_take_over():
        client.delete(names.lease)
        b.start()

    pause_inside_step(monkeypatch, lapse_and_take_over)
    with pytest.raises(LeaseLostError):
        scorer.poll_once()

    nothing_written(client, names, store, event)
    assert pending(client, names) == 1
    assert b.lease.holds(client.get(names.lease))


def test_a_second_scorer_cannot_start_while_the_lease_is_held(env, model):
    client, names, _, scorer = env
    second = new_scorer(client, names, model)
    with pytest.raises(LeaseHeldError):
        second.start()
    scorer.stop()
    second.start()
    assert second.lease.holds(client.get(names.lease))


def test_renewal_fails_once_the_lease_belongs_to_someone_else(redis_client, redis_prefix):
    lease = Lease(redis_client, f"{redis_prefix}scorer:lease")
    lease.acquire()
    redis_client.set(lease.key, "someone-else")
    with pytest.raises(LeaseLostError):
        lease.renew()


def test_inline_renewal_never_aborts_the_scorers_own_step(env, monkeypatch, model):
    """Steps slower than the renewal interval: renewing between messages must not abort them.
    A renewal from a background thread would PEXPIRE the watched lease mid-step and fail this."""
    client, names, store, scorer = env
    scorer.stop()
    slow = new_scorer(client, names, model, renew_every_ms=50, batch=1)
    slow.start()
    real = consumer_module.compute_features

    def slow_features(*args):
        time.sleep(0.12)
        return real(*args)

    monkeypatch.setattr(consumer_module, "compute_features", slow_features)
    events = [make_event(minutes=i, n=i + 1) for i in range(5)]
    publish(client, names, *events)

    while slow.poll_once():
        pass

    assert len(scored_entries(client, names)) == 5
    assert store.load("acc_000001").n == 5
    assert pending(client, names) == 0


def test_step_outcomes(env):
    client, names, _, scorer = env
    event = make_event(n=1)
    publish(client, names, event, event)
    [(first_id, first), (second_id, second)] = [
        (i, f) for i, f in client.xreadgroup(GROUP, "scorer-1", {names.raw: ">"})[0][1]
    ]
    assert scorer.step(first_id, first) is Outcome.SCORED
    assert scorer.step(second_id, second) is Outcome.DUPLICATE


def test_the_scorer_logs_where_the_step_time_went(env, monkeypatch, caplog):
    """8c-4 measurements: every TIMING_EVERY scored events, one line with p50/p95 per part."""
    client, names, _, scorer = env
    monkeypatch.setattr(consumer_module, "TIMING_EVERY", 3)
    caplog.set_level("INFO", logger="fraudsvc.scorer.consumer")
    publish(client, names, *(make_event(minutes=i, n=i + 1) for i in range(4)))
    while scorer.poll_once():
        pass
    lines = [r.getMessage() for r in caplog.records if "scoring time over" in r.getMessage()]
    assert len(lines) == 1, "one line after 3 events, none yet for the 4th"
    assert lines[0].startswith("scoring time over 3 events, p50/p95 ms: redis reads ")
    for part in ("features and rules ", "model ", "write "):
        assert part in lines[0]
    _, cpu = lines[0].split("; ")
    assert cpu.startswith("scorer thread cpu p50/p95 ms: model ")
    assert ", write " in cpu


def test_the_cpu_columns_leave_out_time_the_thread_spent_waiting(env, monkeypatch, caplog):
    """A model step that waits 40 ms (as under a CPU quota) shows 40 ms of wall time and little
    of the scorer thread's CPU (the review's throttling check, 8c-4)."""
    client, names, _, scorer = env

    class Waiting:
        def __init__(self, inner):
            self._inner = inner

        def __getattr__(self, name):
            return getattr(self._inner, name)

        def score(self, vector):
            time.sleep(0.04)
            return self._inner.score(vector)

    monkeypatch.setattr(scorer, "_model", Waiting(scorer._model))
    monkeypatch.setattr(consumer_module, "TIMING_EVERY", 3)
    caplog.set_level("INFO", logger="fraudsvc.scorer.consumer")
    publish(client, names, *(make_event(minutes=i, n=i + 1) for i in range(3)))
    while scorer.poll_once():
        pass
    [line] = [r.getMessage() for r in caplog.records if "scoring time over" in r.getMessage()]
    wall, cpu = line.split("; ")
    model_wall = float(wall.split("model ")[1].split("/")[0])
    model_cpu = float(cpu.split("model ")[1].split("/")[0])
    assert model_wall >= 40.0
    assert model_cpu < 20.0, line
