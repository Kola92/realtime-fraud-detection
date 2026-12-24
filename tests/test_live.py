"""The WebSocket, the daily caps and the REST byte budget (ADR-015 D3, ADR-016 D7).

The unmarked tests run the hub and the budget with fakes, so they run on the laptop too. The
Redis tests use a real uvicorn server and the websockets client.
"""

import asyncio
import inspect
import json
import threading
import time
import uuid
from collections import deque
from dataclasses import replace

import pytest
from apikit import ORIGIN, Server, add, scored, settings_for, wait_for
from websockets.exceptions import ConnectionClosed, InvalidStatus
from websockets.sync.client import connect

from fraudsvc.api.app import create_app
from fraudsvc.api.live import (
    CLOSE_LIMIT,
    CLOSE_TIMEOUT_S,
    CLOSE_TRY_AGAIN,
    QUEUE_SIZE,
    SNAPSHOT_EVENTS,
    DailyCounter,
    Hub,
    RestBudget,
    Viewer,
    send_loop,
)
from fraudsvc.core.settings import DAILY_MESSAGE_CAP
from fraudsvc.core.streams import StreamNames, ensure_group

NAMES = StreamNames("unit:")


class Today:
    """A settable UTC day for the caps."""

    def __init__(self, day="20260115"):
        self.day = day

    def __call__(self):
        return self.day


class FakeSocket:
    """A WebSocket stand-in that records what it was sent, or never finishes sending."""

    def __init__(self, stuck=False):
        self.stuck = stuck
        self.sent = []
        self.closed_with = None

    async def send_text(self, text):
        if self.stuck:
            await asyncio.Event().wait()
        self.sent.append(json.loads(text))

    async def close(self, code=1000):
        if self.stuck:
            await asyncio.Event().wait()
        self.closed_with = code


def hub(message_cap=1000, event_cap=1000, today=None):
    return Hub(NAMES, message_cap=message_cap, event_cap=event_cap, today=today or Today())


async def maybe(value):
    return await value if inspect.isawaitable(value) else value


# ---------------------------------------------------------------- no Redis needed


def test_an_event_during_join_is_in_the_snapshot_or_the_queue_once():
    """The snapshot and the queue registration happen with no await between them."""

    async def scenario():
        h = hub()
        window = deque([(f"{i}-0", scored(i)) for i in range(3)])
        viewer = Viewer(FakeSocket())

        async def broadcast_soon():
            window.append(("3-0", scored(3)))
            h.broadcast("3-0", scored(3))

        task = asyncio.create_task(broadcast_soon())
        snapshot = await maybe(h.join(viewer, window))
        await task
        queued = [json.loads(viewer.queue.get_nowait()) for _ in range(viewer.queue.qsize())]
        return [s["id"] for s in snapshot], [q["id"] for q in queued]

    snapshot, queued = asyncio.run(scenario())
    assert (snapshot + queued).count("3-0") == 1


def test_a_full_queue_drops_the_viewer_without_waiting():
    h = hub()
    slow, fast = Viewer(FakeSocket()), Viewer(FakeSocket())
    h.viewers |= {slow, fast}
    for i in range(QUEUE_SIZE):
        slow.queue.put_nowait("x")
    done = threading.Event()

    def run():
        h.broadcast("1-0", scored(1))
        done.set()

    threading.Thread(target=run, daemon=True).start()
    assert done.wait(2), "broadcast waited on a slow viewer"
    assert slow not in h.viewers and slow.kicked.is_set()
    assert fast in h.viewers and fast.queue.qsize() == 1


def test_a_stuck_viewer_is_closed_with_a_timeout():
    async def scenario():
        h = hub()
        viewer = Viewer(FakeSocket(stuck=True))
        h.viewers.add(viewer)
        task = asyncio.create_task(send_loop(viewer, h))
        await asyncio.sleep(0)
        h.drop(viewer)
        started = time.monotonic()
        await asyncio.wait_for(task, 5)
        return time.monotonic() - started

    assert asyncio.run(scenario()) < CLOSE_TIMEOUT_S * 3


def test_the_message_cap_disconnects_every_viewer_with_limit():
    async def scenario():
        h = hub(message_cap=3)
        sockets = [FakeSocket(), FakeSocket()]
        viewers = [Viewer(s) for s in sockets]
        h.viewers |= set(viewers)
        tasks = [asyncio.create_task(send_loop(v, h)) for v in viewers]
        h.count(2)
        assert not any(v.kicked.is_set() for v in viewers)
        h.broadcast("1-0", scored(1))  # two sends: the count reaches 4
        await asyncio.wait_for(asyncio.gather(*tasks), 5)
        return sockets, h

    sockets, h = asyncio.run(scenario())
    assert not h.viewers
    for s in sockets:
        assert s.sent[-1] == {"type": "limit"}
        assert s.closed_with == CLOSE_LIMIT


def test_the_event_cap_counts_too():
    h = hub(event_cap=5)
    h.published.roll("20260115")
    h.published.flushed = 5
    assert h.limited()


def test_counters_start_again_on_a_new_day():
    today = Today()
    h = hub(message_cap=3, today=today)
    h.count(3)
    assert h.limited()
    today.day = "20260116"
    assert not h.limited()


def test_a_slim_event_has_no_features_or_versions():
    from fraudsvc.api.live import slim_json

    slim = slim_json("1-0", scored(1))["event"]
    for field in ("features", "feature_schema_hash", "rules_version", "model_version"):
        assert field not in slim
    assert slim["anomaly_score"] == 0.42


class FakeApp:
    async def __call__(self, scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"x" * 400})


def call(app, path):
    sent = []

    async def send(message):
        sent.append(message)

    async def receive():
        return {"type": "http.request"}

    asyncio.run(app({"type": "http", "path": path}, receive, send))
    return sent[0]["status"]


def test_the_rest_budget_returns_429_and_resets_at_the_next_day():
    today = Today()
    counter = DailyCounter(NAMES.demo_rest_bytes)
    budget = RestBudget(FakeApp(), counter=counter, cap=1000, today=today)
    assert [call(budget, "/api/v1/alerts") for _ in range(3)] == [200, 200, 200]
    assert counter.total == 1200
    assert call(budget, "/api/v1/stats") == 429
    assert call(budget, "/health") == 200
    assert call(budget, "/ready") == 200
    today.day = "20260116"
    assert call(budget, "/api/v1/alerts") == 200


# ---------------------------------------------------------------- real server, real Redis


@pytest.fixture
def stream(redis_client):
    """A fresh prefix with 40 scored events and the group; cleaned up afterwards."""
    prefix = f"test:{uuid.uuid4()}:"
    names = StreamNames(prefix)
    ensure_group(redis_client, names)
    for i in range(40):
        add(redis_client, names, scored(i, flagged=i % 10 == 9))
    yield names
    keys = list(redis_client.scan_iter(match=f"{prefix}*", count=1000))
    if keys:
        redis_client.delete(*keys)


def server(names, tmp_path, *, today=None, max_viewers=20, **caps):
    settings = replace(settings_for(names.prefix, tmp_path, allowed_origins=(ORIGIN,)), **caps)
    app = create_app(
        settings,
        reader_block_ms=50,
        max_viewers=max_viewers,
        refresh_s=0.2,
        today=today or Today(),
    )
    return Server(app)


def receive(ws, timeout=5):
    return json.loads(ws.recv(timeout=timeout))


def closed_code(ws, timeout=5):
    try:
        while True:
            ws.recv(timeout=timeout)
    except ConnectionClosed as closed:
        return closed.rcvd.code if closed.rcvd else None


@pytest.mark.redis
def test_snapshot_then_live_with_stream_ids(redis_client, stream, tmp_path):
    with server(stream, tmp_path) as srv:
        wait_for(lambda: len(srv.server.config.app.state.reader.events) == 40)
        with connect(srv.ws + "/ws/events", origin=ORIGIN, open_timeout=5) as ws:
            snapshot = receive(ws)
            hub = srv.server.config.app.state.hub
            wait_for(lambda: hub.messages.total >= SNAPSHOT_EVENTS)
            counted_after_snapshot = hub.messages.total
            entry = add(redis_client, stream, scored(40, flagged=True))
            live = receive(ws)
    # The newest SNAPSHOT_EVENTS of the 40, oldest first, and each counts toward the daily cap.
    assert snapshot["type"] == "snapshot" and len(snapshot["events"]) == SNAPSHOT_EVENTS == 20
    assert [uuid.UUID(e["event"]["txn_id"]).int - 1 for e in snapshot["events"]] == list(
        range(20, 40)
    )
    assert counted_after_snapshot == SNAPSHOT_EVENTS
    assert live == {"type": "event", "pass": 1, "id": entry, "event": live["event"]}
    assert snapshot["pass"] == 1  # entries without a pass field count as pass 1
    assert uuid.UUID(live["event"]["txn_id"]).int - 1 == 40
    assert "features" not in live["event"]


@pytest.mark.redis
@pytest.mark.parametrize("origin", ["https://elsewhere.example", None])
def test_a_wrong_or_missing_origin_gets_403(stream, tmp_path, origin):
    with server(stream, tmp_path) as srv, pytest.raises(InvalidStatus) as refused:
        connect(srv.ws + "/ws/events", origin=origin, open_timeout=5)
    assert refused.value.response.status_code == 403


@pytest.mark.redis
def test_the_viewer_over_the_limit_is_accepted_then_closed_with_1013(stream, tmp_path):
    with server(stream, tmp_path, max_viewers=2) as srv:
        url = srv.ws + "/ws/events"
        with connect(url, origin=ORIGIN) as one, connect(url, origin=ORIGIN) as two:
            receive(one), receive(two)
            with connect(url, origin=ORIGIN) as three:
                code = closed_code(three)
    assert code == CLOSE_TRY_AGAIN


@pytest.mark.redis
def test_heartbeats_are_ignored_and_oversize_messages_close_with_1009(
    redis_client, stream, tmp_path
):
    with server(stream, tmp_path) as srv, connect(srv.ws + "/ws/events", origin=ORIGIN) as ws:
        receive(ws)
        ws.send(json.dumps({"type": "hb"}))
        add(redis_client, stream, scored(40))
        assert receive(ws)["type"] == "event"
        ws.send("x" * 2048)
        assert closed_code(ws) == 1009


@pytest.mark.redis
def test_the_message_cap_sends_limit_and_new_viewers_get_snapshot_then_limit(
    redis_client, stream, tmp_path
):
    # The cap leaves room for the snapshot and two live events, then the limit.
    with server(stream, tmp_path, daily_message_cap=SNAPSHOT_EVENTS + 2) as srv:
        url = srv.ws + "/ws/events"
        with connect(url, origin=ORIGIN) as ws:
            assert len(receive(ws)["events"]) == SNAPSHOT_EVENTS
            add(redis_client, stream, scored(40))
            add(redis_client, stream, scored(41))
            messages = [receive(ws), receive(ws), receive(ws)]
            code = closed_code(ws)
        with connect(url, origin=ORIGIN) as late:
            late_messages = [receive(late), receive(late)]
            late_code = closed_code(late)
    assert [m["type"] for m in messages] == ["event", "event", "limit"]
    assert code == CLOSE_LIMIT
    assert [m["type"] for m in late_messages] == ["snapshot", "limit"]
    assert late_code == CLOSE_LIMIT


@pytest.mark.redis
def test_counts_survive_a_restart_and_the_event_cap_applies(redis_client, stream, tmp_path):
    today = Today()
    redis_client.set(stream.demo_published(today.day), 10)
    with (
        server(stream, tmp_path, today=today, daily_event_cap=10) as srv,
        connect(srv.ws + "/ws/events", origin=ORIGIN) as ws,
    ):
        types = [receive(ws)["type"], receive(ws)["type"]]
        code = closed_code(ws)
    assert types == ["snapshot", "limit"] and code == CLOSE_LIMIT


@pytest.mark.redis
def test_message_counts_are_flushed_and_read_back(redis_client, stream, tmp_path):
    today = Today()
    with (
        server(stream, tmp_path, today=today) as srv,
        connect(srv.ws + "/ws/events", origin=ORIGIN) as ws,
    ):
        receive(ws)
        wait_for(
            lambda: int(redis_client.get(stream.demo_messages(today.day)) or 0) == SNAPSHOT_EVENTS
        )
    redis_client.set(stream.demo_messages(today.day), DAILY_MESSAGE_CAP - 10)
    with (
        server(stream, tmp_path, today=today) as srv,
        connect(srv.ws + "/ws/events", origin=ORIGIN) as ws,
    ):
        types = [receive(ws)["type"], receive(ws)["type"]]
    assert types == ["snapshot", "limit"]


@pytest.mark.redis
def test_demo_active_is_set_only_while_someone_watches(redis_client, stream, tmp_path):
    with server(stream, tmp_path) as srv:
        with connect(srv.ws + "/ws/events", origin=ORIGIN) as ws:
            receive(ws)
            wait_for(lambda: redis_client.exists(stream.demo_active))
            assert 0 < redis_client.ttl(stream.demo_active) <= 90
        wait_for(lambda: not srv.server.config.app.state.hub.viewers)
        redis_client.delete(stream.demo_active)
        time.sleep(0.6)  # three refreshes with nobody watching
        assert not redis_client.exists(stream.demo_active)


@pytest.mark.redis
def test_rest_is_gzipped_and_its_budget_trips_and_resets(redis_client, stream, tmp_path):
    today = Today()
    with server(stream, tmp_path, today=today, daily_rest_bytes=4000) as srv:
        wait_for(lambda: len(srv.server.config.app.state.reader.alerts) == 4)
        status, headers, body = srv.get("/api/v1/alerts", headers={"Accept-Encoding": "gzip"})
        assert status == 200 and headers.get("content-encoding") == "gzip"
        assert body["gzipped_bytes"] < 4000
        statuses = [srv.get("/api/v1/alerts")[0] for _ in range(6)]
        assert statuses[-1] == 429
        assert srv.get("/health")[0] == 200
        wait_for(lambda: int(redis_client.get(stream.demo_rest_bytes(today.day)) or 0) >= 4000)
        today.day = "20260116"
        assert srv.get("/api/v1/alerts")[0] == 200


@pytest.mark.redis
def test_stats_report_the_limit(redis_client, stream, tmp_path):
    today = Today()
    redis_client.set(stream.demo_published(today.day), 10)
    with server(stream, tmp_path, today=today, daily_event_cap=10) as srv:
        assert srv.get("/api/v1/stats")[2]["demo_limit_reached"] is True


@pytest.mark.redis
def test_the_first_viewer_marks_the_demo_active_at_once(redis_client, stream, tmp_path):
    """Not at the next 30 s refresh: the producer waits for demo:active before publishing."""
    settings = settings_for(stream.prefix, tmp_path, allowed_origins=(ORIGIN,))
    app = create_app(settings, reader_block_ms=50, refresh_s=60.0, today=Today())
    with Server(app) as srv, connect(srv.ws + "/ws/events", origin=ORIGIN) as ws:
        receive(ws)
        wait_for(lambda: redis_client.exists(stream.demo_active), timeout=2)
