"""The scorer and producer loops their entry points run."""

import threading
import time

import pytest

from fraudsvc.core.redis_state import RedisStateStore
from fraudsvc.core.streams import StreamNames
from fraudsvc.producer.population import GeneratorConfig, build_population
from fraudsvc.producer.publisher import Publisher, labelled_events
from fraudsvc.producer.runner import run_producer
from fraudsvc.scorer.consumer import Scorer, ScorerConfig
from fraudsvc.scorer.lease import LeaseHeldError
from fraudsvc.scorer.runner import run_scorer

SMALL = GeneratorConfig(n_accounts=4, days=10)


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


class FakeStop:
    """A stop event on the fake clock: wait() moves time forward instead of sleeping."""

    def __init__(self, clock, stop_after=None):
        self.clock = clock
        self.waits = []
        self.stop_after = stop_after
        self._set = False

    def wait(self, seconds):
        self.waits.append(round(seconds, 6))
        self.clock.now += seconds
        if self.stop_after is not None and len(self.waits) >= self.stop_after:
            self._set = True
        return self._set

    def is_set(self):
        return self._set


class FakePublisher:
    def __init__(self, clock, delays=()):
        self.clock = clock
        self.delays = list(delays)
        self.at = []

    def publish(self, event, truth):
        self.at.append(self.clock.now)
        if self.delays:
            self.clock.now += self.delays.pop(0)


def traffic(n):
    return [(object(), None) for _ in range(n)]


def test_the_producer_publishes_on_a_fixed_schedule():
    clock = FakeClock()
    publisher = FakePublisher(clock, delays=[0.1, 0.1, 0.1, 0.1])
    count = run_producer(publisher, traffic(5), 2.0, FakeStop(clock), clock=clock)
    assert count == 5
    assert publisher.at == pytest.approx([0.0, 0.5, 1.0, 1.5, 2.0])


def test_after_a_stall_the_producer_does_not_burst():
    clock = FakeClock()
    publisher = FakePublisher(clock, delays=[3.0])  # the first publish stalls for 3 s
    run_producer(publisher, traffic(4), 1.0, FakeStop(clock), clock=clock)
    assert publisher.at == pytest.approx([0.0, 3.0, 4.0, 5.0])


def test_the_producer_stops_when_told():
    clock = FakeClock()
    publisher = FakePublisher(clock)
    count = run_producer(publisher, traffic(10), 1.0, FakeStop(clock, stop_after=3), clock=clock)
    assert count == 3


def test_a_rate_of_zero_is_refused():
    with pytest.raises(ValueError, match="positive"):
        run_producer(FakePublisher(FakeClock()), traffic(1), 0, threading.Event())


@pytest.mark.redis
def test_the_scorer_runs_until_stopped_and_releases_its_lease(redis_client, redis_prefix, model):
    names = StreamNames(redis_prefix)
    store = RedisStateStore(redis_client, redis_prefix)
    for hp in build_population(SMALL):
        store.put_profile(hp.profile)
    events = list(labelled_events(SMALL))[:30]
    publisher = Publisher(redis_client, names, limit=len(events) + 1)
    for event, truth in events:
        publisher.publish(event, truth)

    scorer = Scorer(redis_client, store, model, names, ScorerConfig(block_ms=20))
    stop = threading.Event()
    result = {}
    worker = threading.Thread(target=lambda: result.setdefault("n", run_scorer(scorer, stop)))
    worker.start()
    deadline = time.monotonic() + 30
    while redis_client.xlen(names.scored) < len(events) and time.monotonic() < deadline:
        time.sleep(0.05)
    stop.set()
    worker.join(timeout=10)

    assert not worker.is_alive()
    assert result["n"] == len(events)
    assert redis_client.xlen(names.scored) == len(events)
    assert redis_client.exists(names.lease) == 0


@pytest.mark.redis
def test_a_held_lease_stops_the_scorer_before_it_reads(redis_client, redis_prefix, model):
    names = StreamNames(redis_prefix)
    redis_client.set(names.lease, "another-scorer", px=60_000)
    scorer = Scorer(redis_client, RedisStateStore(redis_client, redis_prefix), model, names)
    with pytest.raises(LeaseHeldError):
        run_scorer(scorer, threading.Event())
    assert redis_client.get(names.lease) == b"another-scorer"
