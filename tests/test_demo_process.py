"""The demo process: timeline, restarts, the loop, the lease wait, the watcher and shutdown
(Chat 2, addendum 2A, 2B, 3B, 3D). Real Redis; the API runs in a real uvicorn server where a
test needs it.
"""

import asyncio
import logging
import os
import time
import uuid
from collections import Counter

import pytest
import redis
import redis.asyncio
from apikit import ORIGIN, Server, settings_for, wait_for

import fraudsvc.demo.seed as seed_module
from fraudsvc.api.reader import ScoredReader
from fraudsvc.core.streams import StreamNames
from fraudsvc.demo.process import ProcessState, demo_app
from fraudsvc.demo.roles import DemoRoles
from fraudsvc.demo.seed import Pacer
from fraudsvc.demo.timeline import build_timeline
from fraudsvc.producer.population import GeneratorConfig
from fraudsvc.scorer.consumer import ScorerConfig, scored_payload

pytestmark = pytest.mark.redis

SMALL = GeneratorConfig(n_accounts=10, days=16, seed=44)  # days 14, 15: 52 events, 5 labelled
FAST = ScorerConfig(block_ms=20, claim_every_ms=0, claim_min_idle_ms=0)


class Killed(BaseException):
    pass


@pytest.fixture(scope="module")
def timeline():
    return build_timeline(SMALL, start_day=14)


@pytest.fixture
def names(redis_client, redis_prefix):
    n = StreamNames(redis_prefix)
    redis_client.set(n.demo_active, "1", ex=600)  # someone is watching
    return n


def roles_for(names, model, timeline, **extra):
    url = os.environ["REDIS_URL"]
    options = {
        "rate_per_s": 1000.0,
        "daily_event_cap": 5_000,
        "scorer_config": FAST,
        "seed_pacer": lambda: Pacer(per_s=1_000_000, sleep=lambda _s: None),
        "lease_retry_s": 0.05,
        "idle_poll_s": 0.02,
        "active_check_s": 0.02,
        **extra,
    }
    return DemoRoles(
        redis.Redis.from_url(url, client_name="fraudsvc-scorer"),
        redis.Redis.from_url(url, client_name="fraudsvc-producer"),
        names,
        model,
        timeline,
        **options,
    )


def entries(client, stream, pass_number="1"):
    """Payloads of a stream's entries from one pass."""
    out = []
    for _, fields in client.xrange(stream):
        if fields.get(b"pass", b"").decode() == pass_number:
            out.append(scored_payload(fields))
    return out


def txn_ids(client, stream, pass_number="1"):
    return [p["txn_id"] for p in entries(client, stream, pass_number)]


def test_a_restart_continues_from_the_cursor_with_no_duplicates(
    redis_client, names, model, timeline, caplog
):
    first = roles_for(names, model, timeline, rate_per_s=50.0)
    first.start()
    wait_for(lambda: first.published >= 10, timeout=20)
    first.stop()
    assert redis_client.exists(names.lease) == 0
    assert 10 <= first.published < len(timeline.live), "the stop must fall inside the pass"
    cursor = int(redis_client.get(names.demo_cursor))

    caplog.set_level(logging.INFO, logger="fraudsvc")
    caplog.clear()
    second = roles_for(names, model, timeline)
    second.start()
    wait_for(lambda: second.seeded.is_set(), timeout=20)
    # The restart says so in the logs and doesn't seed (8c-4 review, item 2).
    assert f"resuming at cursor {cursor}, pass 1" in caplog.text
    assert "seeded" not in caplog.text
    total = len(timeline.live)
    wait_for(lambda: len(txn_ids(redis_client, names.scored)) >= total, timeout=30)
    second.stop()

    raw, scored = txn_ids(redis_client, names.raw), txn_ids(redis_client, names.scored)
    assert len(raw) == len(set(raw)) == total, "an event was published twice"
    assert Counter(scored) == Counter(str(e.txn_id) for e, _ in timeline.live)
    assert redis_client.xlen(names.dead) == 0


def test_a_crash_right_after_a_publish_republishes_nothing(redis_client, names, model, timeline):
    """The cursor moves in the publish's own transaction, so a crash just after it can't make
    the next start publish the same event again."""

    def crash_at_five(cursor):
        if cursor == 5:
            raise Killed("producer killed right after publishing event 5")

    first = roles_for(names, model, timeline, after_publish=crash_at_five)
    first.start()
    wait_for(lambda: first.failure() is not None, timeout=20)
    assert isinstance(first.failure(), Killed)
    first.stop()

    second = roles_for(names, model, timeline)
    second.start()
    total = len(timeline.live)
    wait_for(lambda: len(txn_ids(redis_client, names.scored)) >= total, timeout=30)
    second.stop()
    raw, scored = txn_ids(redis_client, names.raw), txn_ids(redis_client, names.scored)
    assert len(raw) == len(set(raw)) == total
    assert Counter(scored) == Counter(str(e.txn_id) for e, _ in timeline.live), "scored once"
    assert redis_client.xlen(names.dead) == 0


def test_a_crash_during_seeding_then_a_clean_start(
    redis_client, names, model, timeline, monkeypatch
):
    real = seed_module._fenced
    calls = []

    def dies_on_second(*args, **kwargs):
        calls.append(1)
        if len(calls) == 2:
            raise Killed("crash during seeding")
        return real(*args, **kwargs)

    monkeypatch.setattr(seed_module, "_fenced", dies_on_second)
    first = roles_for(names, model, timeline)
    first.start()
    wait_for(lambda: first.failure() is not None, timeout=20)
    first.stop()
    assert not redis_client.exists(names.demo_cursor)
    assert redis_client.xlen(names.raw) == 0, "nothing is published before seeding finishes"

    monkeypatch.setattr(seed_module, "_fenced", real)
    second = roles_for(names, model, timeline)
    second.start()
    total = len(timeline.live)
    wait_for(lambda: len(txn_ids(redis_client, names.scored)) >= total, timeout=30)
    second.stop()
    assert redis_client.xlen(names.dead) == 0


def test_the_loop_starts_pass_two_cleanly_and_the_reader_shows_only_pass_two(
    redis_client, names, model, timeline
):
    roles = roles_for(names, model, timeline)
    roles.start()
    wait_for(lambda: roles.seeded.is_set(), timeout=20)
    stale = names.fail(uuid.uuid4())
    redis_client.set(stale, 1, ex=600)  # a half-counted failure from pass 1
    wait_for(lambda: len(txn_ids(redis_client, names.scored, "2")) >= 5, timeout=40)
    roles.stop()

    assert redis_client.get(names.demo_pass) == b"2"
    assert redis_client.xlen(names.dead) == 0
    assert not redis_client.exists(stale)
    assert len(txn_ids(redis_client, names.scored, "1")) == len(timeline.live)

    async def read():
        client = redis.asyncio.Redis.from_url(os.environ["REDIS_URL"])
        reader = ScoredReader(client, names, block_ms=20)
        await reader.backfill()
        await client.aclose()
        return reader

    reader = asyncio.run(read())
    assert reader.pass_number == 2
    pass_two = set(txn_ids(redis_client, names.scored, "2"))
    assert {str(e.txn_id) for _, e in reader.events} <= pass_two


def test_while_another_process_holds_the_lease_nothing_is_published(
    redis_client, names, model, timeline
):
    redis_client.set(names.lease, "the-old-instance", px=60_000)
    roles = roles_for(names, model, timeline)
    roles.start()
    time.sleep(0.5)
    assert not roles.lease_held.is_set()
    assert redis_client.xlen(names.raw) == 0
    assert roles.failure() is None, "waiting for the lease is not a failure"
    redis_client.delete(names.lease)  # the old instance shuts down
    wait_for(lambda: redis_client.xlen(names.raw) > 0, timeout=20)
    roles.stop()


def test_shutdown_stops_the_producer_then_releases_the_lease(redis_client, names, model, timeline):
    roles = roles_for(names, model, timeline, rate_per_s=50.0)
    roles.start()
    wait_for(lambda: roles.published >= 3, timeout=20)
    roles.stop()
    published = len(txn_ids(redis_client, names.raw))
    assert int(redis_client.get(names.demo_cursor)) == published
    assert redis_client.exists(names.lease) == 0
    assert not any(t.is_alive() for t in roles.threads)


def test_nothing_is_published_while_nobody_watches(redis_client, names, model, timeline):
    redis_client.delete(names.demo_active)
    roles = roles_for(names, model, timeline)
    roles.start()
    wait_for(lambda: roles.seeded.is_set(), timeout=20)
    time.sleep(0.3)
    assert redis_client.xlen(names.raw) == 0
    redis_client.set(names.demo_active, "1", ex=60)
    wait_for(lambda: redis_client.xlen(names.raw) > 0, timeout=20)
    roles.stop()


def test_the_daily_event_cap_stops_the_producer(redis_client, names, model, timeline):
    roles = roles_for(names, model, timeline, daily_event_cap=4, today=lambda: "20260115")
    roles.start()
    wait_for(lambda: roles.published >= 4, timeout=20)
    time.sleep(0.3)
    roles.stop()
    assert roles.published == 4
    assert redis_client.get(names.demo_published("20260115")) == b"4"


def demo_server(names, tmp_path, roles, state):
    settings = settings_for(names.prefix, tmp_path, allowed_origins=(ORIGIN,))
    app = demo_app(settings, roles, state, reader_block_ms=50, refresh_s=0.2)
    server = Server(app)
    state.server = server.server
    return server


def test_a_dead_scorer_thread_stops_the_process_with_status_1(
    redis_client, names, model, timeline, tmp_path, monkeypatch
):
    roles = roles_for(names, model, timeline)
    calls = []
    real_poll = roles.scorer.poll_once

    def poll_then_die():
        calls.append(1)
        if len(calls) == 3:
            raise RuntimeError("scorer thread died")
        return real_poll()

    monkeypatch.setattr(roles.scorer, "poll_once", poll_then_die)
    state = ProcessState()
    with demo_server(names, tmp_path, roles, state) as srv:
        assert srv.get("/health")[0] == 200
        srv.thread.join(timeout=20)  # the watcher stops the server
        assert not srv.thread.is_alive(), "the process kept running with a dead scorer"
    assert state.exit_code == 1


def test_ready_shows_the_scorer_and_the_monitor_sees_no_truth_reads(
    redis_client, names, model, timeline, tmp_path
):
    """Truth keys may be written only by the producer's connection and read by no one."""
    from test_stream_end_to_end import Monitor

    watcher = redis.Redis.from_url(os.environ["REDIS_URL"])
    roles = roles_for(names, model, timeline)
    state = ProcessState()
    with Monitor(watcher) as monitor, demo_server(names, tmp_path, roles, state) as srv:
        wait_for(lambda: len(txn_ids(redis_client, names.scored)) >= len(timeline.live), 30)
        status, _, body = srv.get("/ready")
        producer_addresses = {
            c["addr"] for c in redis_client.client_list() if c["name"] == "fraudsvc-producer"
        }
    watcher.close()
    assert status == 200 and body["scorer"] is True
    truth = f"{names.prefix}truth:"
    on_truth = [c for c in monitor.commands if truth in c["command"]]
    assert on_truth, "the producer writes truth for the labelled events"
    for c in on_truth:
        verb = c["command"].split()[0].upper()
        assert verb in {"HSET", "EXPIRE"}, c["command"]
        assert f"{c['client_address']}:{c['client_port']}" in producer_addresses, c["command"]
    assert state.exit_code == 0
