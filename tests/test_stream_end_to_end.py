"""End to end through Redis: producer, txn.raw, scorer, txn.scored (step 7, commit 4).

Every event of a small population goes through the streams, and the result must equal the
in-memory path exactly: the same features, rule flags and model scores, every txn_id scored
exactly once, the same final account state. Then the same under three crash points and a
stall-and-takeover. The clean run also runs under MONITOR, to prove the scorer never touches a
truth: key: the labels now live in the same Redis as its inputs, so the import-boundary test
alone no longer covers it (Chat 2, commit 1+2 review, section 3).

The model is trained here (200 accounts x 20 days, seed 43, a population the tests never score),
because artifacts/ is gitignored and CI can't load the evaluation model.

Needs Redis (REDIS_URL): skipped on the laptop, enforced in CI.
"""

import os
import threading
from collections import Counter

import numpy as np
import pytest
import redis

import fraudsvc.scorer.consumer as consumer_module
from fraudsvc.core.features import FeatureExtractor
from fraudsvc.core.redis_state import RedisStateStore
from fraudsvc.core.state import InMemoryStateStore
from fraudsvc.core.streams import GROUP, StreamNames
from fraudsvc.evaluation.harness import score_accounts
from fraudsvc.producer.population import GeneratorConfig, build_population
from fraudsvc.producer.publisher import Publisher, labelled_events
from fraudsvc.scorer.consumer import CONSUMER_NAME, Scorer, ScorerConfig, scored_payload
from fraudsvc.scorer.lease import LeaseLostError
from fraudsvc.scorer.model import LiveModel, anomaly_scores, choose_threshold, fit_isolation_forest

pytestmark = pytest.mark.redis

PARITY = GeneratorConfig(n_accounts=20, days=20)  # the clean run, under MONITOR (Chat 2: 20 x 20)
CRASH = GeneratorConfig(n_accounts=10, days=20)  # each crash run, to keep CI time down
TRAIN = GeneratorConfig(n_accounts=200, days=20, seed=43)
FAST = {"block_ms": 20, "claim_every_ms": 0, "claim_min_idle_ms": 0}


class Killed(BaseException):
    """A process kill: not an Exception, so no handler in the scorer can catch it."""


@pytest.fixture(scope="module")
def trained(redis_client):
    rows = score_accounts(TRAIN)
    forest = fit_isolation_forest(rows.features, np.ones(len(rows), dtype=bool), seed=43)
    threshold = choose_threshold(anomaly_scores(forest, rows.features))
    return LiveModel(forest, threshold, "e2e-test-model")


def reference(config, model):
    """The in-memory path: scored rows by txn_id, and each account's final state."""
    rows = score_accounts(config, keep_txn_ids=True)
    scores = anomaly_scores(model.model, rows.features)
    by_txn = {
        txn_id: (tuple(rows.features[i]), bool(rows.rule_flag[i]), float(scores[i]))
        for i, txn_id in enumerate(rows.txn_ids)
    }
    finals = {}
    for event, _ in labelled_events(config):
        store = finals.setdefault(event.account_id, None)
        if store is None:
            store = finals[event.account_id] = InMemoryStateStore()
            store.put_profile(profiles(config)[event.account_id])
            finals[event.account_id] = store
        FeatureExtractor(store).process(event)
    return by_txn, {account: snapshot(store, account) for account, store in finals.items()}


_PROFILES: dict = {}


def profiles(config):
    if config not in _PROFILES:
        _PROFILES[config] = {hp.profile.account_id: hp.profile for hp in build_population(config)}
    return _PROFILES[config]


def snapshot(store, account):
    s = store.load(account)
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


def publish_all(client, names, config):
    store = RedisStateStore(client, names.prefix)
    for profile in profiles(config).values():
        store.put_profile(profile)
    traffic = list(labelled_events(config))
    publisher = Publisher(client, names, limit=len(traffic) + 1)
    for event, truth in traffic:
        publisher.publish(event, truth)
    return traffic


def scorer_for(client, names, model):
    return Scorer(client, RedisStateStore(client, names.prefix), model, names, ScorerConfig(**FAST))


def drain(scorer):
    idle = 0
    while idle < 3:
        idle = 0 if scorer.poll_once() else idle + 1


def restart(client, names, model):
    client.delete(names.lease)  # the dead scorer's lease lapses
    scorer = scorer_for(client, names, model)
    scorer.start()
    return scorer


def assert_matches_memory(client, names, config, model, *scorers):
    expected, finals = reference(config, model)
    out = [scored_payload(f) for _, f in client.xrange(names.scored)]
    counts = Counter(p["txn_id"] for p in out)
    assert set(counts) == set(expected)
    assert max(counts.values()) == 1, "a txn_id was scored more than once"
    for p in out:
        features, rule_flag, score = expected[p["txn_id"]]
        assert tuple(p["features"]) == features
        assert ("RULE" in p["flag_reasons"]) is rule_flag
        assert p["anomaly_score"] == score
        assert ("MODEL" in p["flag_reasons"]) is (score >= model.threshold)
    store = RedisStateStore(client, names.prefix)
    for account, final in finals.items():
        assert snapshot(store, account) == final, account
    assert client.xlen(names.dead) == 0
    assert client.xpending(names.raw, GROUP)["pending"] == 0
    assert all(s.trimmed_claims == 0 for s in scorers)


class Monitor:
    """Record every command the server receives, from a separate connection."""

    SENTINEL = "monitor-stop-sentinel"

    def __init__(self, client):
        self._client = client
        self.commands = []
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def __enter__(self):
        self._thread.start()
        self._ready.wait(5)
        return self

    def _run(self):
        with self._client.monitor() as m:
            self._ready.set()
            for item in m.listen():
                if self.SENTINEL in item["command"]:
                    return
                self.commands.append(item)

    def __exit__(self, *exc):
        self._client.echo(self.SENTINEL)
        self._thread.join(10)


def test_clean_run_matches_memory_and_the_scorer_never_touches_truth(
    redis_client, redis_prefix, trained, monkeypatch
):
    """txn.scored is trimmed at about MAXLEN_SCORED (2,000) in service; this run writes more
    than that, so the test lifts the cap to keep every output for the comparison."""
    monkeypatch.setattr(consumer_module, "MAXLEN_SCORED", 1_000_000)
    names = StreamNames(redis_prefix)
    url = os.environ["REDIS_URL"]
    scorer_client = redis.Redis.from_url(url, client_name=CONSUMER_NAME)
    watcher = redis.Redis.from_url(url)
    try:
        with Monitor(watcher) as monitor:
            traffic = publish_all(redis_client, names, PARITY)
            scorer = Scorer(
                scorer_client,
                RedisStateStore(scorer_client, redis_prefix),
                trained,
                names,
                ScorerConfig(**FAST),
            )
            scorer.start()
            drain(scorer)
            scorer_addresses = {
                c["addr"] for c in scorer_client.client_list() if c["name"] == CONSUMER_NAME
            }
    finally:
        scorer_client.close()
        watcher.close()

    assert any(t is not None for _, t in traffic), "the population should carry scenarios"
    assert_matches_memory(redis_client, names, PARITY, trained, scorer)

    truth_prefix = f"{redis_prefix}truth:"
    by_scorer = [
        c
        for c in monitor.commands
        if f"{c['client_address']}:{c['client_port']}" in scorer_addresses
    ]
    assert len(by_scorer) > len(traffic), "MONITOR should have seen the scorer's commands"
    assert any(truth_prefix in c["command"] for c in monitor.commands), "the producer writes truth"
    touching = [c["command"] for c in by_scorer if truth_prefix in c["command"]]
    assert touching == [], f"the scorer touched truth keys: {touching[:3]}"


def kill_at(monkeypatch, target, name, k):
    """Make target.name raise Killed on its k-th call, before it runs."""
    real = getattr(target, name)
    calls = []

    def wrapped(*args, **kwargs):
        calls.append(True)
        if len(calls) == k:
            raise Killed(f"killed at call {k} of {name}")
        return real(*args, **kwargs)

    monkeypatch.setattr(target, name, wrapped)
    return calls


def kill_after(monkeypatch, target, name, k):
    """Run target.name, then raise Killed on its k-th call: the work is done, the process dies."""
    real = getattr(target, name)
    calls = []

    def wrapped(*args, **kwargs):
        result = real(*args, **kwargs)
        calls.append(True)
        if len(calls) == k:
            raise Killed(f"killed after call {k} of {name}")
        return result

    monkeypatch.setattr(target, name, wrapped)


@pytest.mark.parametrize(
    "crash_point",
    ["before_exec", "after_exec", "between_exec_and_next_read"],
)
def test_a_crash_and_restart_give_the_same_final_state_and_outputs(
    redis_client, redis_prefix, trained, monkeypatch, crash_point
):
    names = StreamNames(redis_prefix)
    traffic = publish_all(redis_client, names, CRASH)
    k = len(traffic) // 3
    if crash_point == "before_exec":
        kill_at(monkeypatch, consumer_module, "compute_features", k)
    elif crash_point == "after_exec":
        kill_after(monkeypatch, Scorer, "_execute", k)
    else:
        kill_after(monkeypatch, Scorer, "renew_if_due", k + 1)  # +1: the call before the first read

    first = scorer_for(redis_client, names, trained)
    first.start()
    with pytest.raises(Killed):
        drain(first)
    monkeypatch.undo()

    second = restart(redis_client, names, trained)
    drain(second)
    assert_matches_memory(redis_client, names, CRASH, trained, first, second)


def test_stall_and_takeover_end_to_end(redis_client, redis_prefix, trained, monkeypatch):
    """A stalls mid-step; its lease lapses; B starts and drains everything, including A's
    message; A wakes and its EXEC aborts. Every txn_id is still scored exactly once."""
    names = StreamNames(redis_prefix)
    traffic = publish_all(redis_client, names, CRASH)
    k = len(traffic) // 3
    real = consumer_module.compute_features
    calls = []
    scorers = []

    def stall_and_take_over(*args):
        calls.append(True)
        if len(calls) == k:
            redis_client.delete(names.lease)
            b = scorer_for(redis_client, names, trained)
            b.start()
            scorers.append(b)
            drain(b)
        return real(*args)

    monkeypatch.setattr(consumer_module, "compute_features", stall_and_take_over)
    a = scorer_for(redis_client, names, trained)
    a.start()
    with pytest.raises(LeaseLostError):
        drain(a)

    assert_matches_memory(redis_client, names, CRASH, trained, a, *scorers)
