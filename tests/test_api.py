"""The txn.scored reader and the REST API (ADR-016), against a real Redis and a real uvicorn
server started in a thread. No httpx: REST through urllib (ADR-016 D9).

The unmarked tests at the top need neither and run on the laptop too.
"""

import asyncio
import json
import os
import threading
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta

import pytest
import redis
import redis.asyncio
import uvicorn

from fraudsvc.api.app import (
    METRICS_FILE,
    create_app,
    load_offline_metrics,
    score_buckets,
    threshold_text,
)
from fraudsvc.api.reader import ScoredReader, parse_id
from fraudsvc.core.models import (
    Channel,
    Currency,
    FlagReason,
    Geo,
    RuleHitOut,
    ScoredEvent,
)
from fraudsvc.core.settings import Settings
from fraudsvc.core.streams import GROUP, StreamNames, ensure_group
from fraudsvc.scorer.model import CARD_FILE, ModelCard

FROZEN_THRESHOLD = 0.5731525938585239  # artifacts card from scripts/train_model.py (ADR-013)
ORIGIN = "https://demo.example"
START = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)


def card(threshold: float = FROZEN_THRESHOLD) -> ModelCard:
    return ModelCard(
        sha256="ab" * 32,
        feature_schema_hash="1ecf5864a26e9318",
        threshold=threshold,
        seed=42,
        train_start="2026-01-05T00:00:00+00:00",
        validation_start="2026-02-04T00:00:00+00:00",
        test_start="2026-02-14T00:00:00+00:00",
        test_end="2026-03-06T00:00:00+00:00",
        sklearn_version="1.9.1",
        numpy_version="2.5.3",
        n_estimators=200,
        max_samples=256,
    )


def scored(i: int, *, flagged: bool = False, score: float = 0.42) -> ScoredEvent:
    rules = (RuleHitOut(code="R001", severity="HIGH", detail="5 prior txns in 1h"),)
    return ScoredEvent(
        txn_id=uuid.UUID(int=i + 1),
        occurred_at=START + timedelta(seconds=i),
        scored_at=START + timedelta(seconds=i, milliseconds=15),
        account_id=f"acc_{i % 1000:06d}",
        amount_minor=1000 + i,
        currency=Currency.NGN,
        merchant_id="m_0001",
        merchant_category="5411",
        channel=Channel.CARD_ONLINE,
        geo=Geo(country="NG", city="Lagos", lat=6.45, lon=3.39),
        features=(0.0,) * 21,
        rule_hits=rules if flagged else (),
        anomaly_score=score,
        flagged=flagged,
        flag_reasons=(FlagReason.RULE,) if flagged else (),
        model_version="test",
        feature_schema_hash="1ecf5864a26e9318",
        rules_version="rules-v1",
        score_latency_ms=14.0,
    )


def add(client: redis.Redis, names: StreamNames, event: ScoredEvent) -> str:
    entry = client.xadd(names.scored, {"v": "1", "payload": event.model_dump_json()})
    return entry.decode()


# ---------------------------------------------------------------- no Redis needed


def test_stream_ids_compare_as_numbers_not_text():
    assert parse_id("1798119669997-0") > parse_id("1798119669986-0")
    assert parse_id("10-0") > parse_id("9-5")
    assert parse_id(b"5-2") > parse_id("5-1")


def test_threshold_is_compared_to_twelve_significant_digits():
    assert threshold_text(FROZEN_THRESHOLD) == "0.573152593859"


def test_the_committed_metrics_belong_to_the_frozen_threshold():
    assert json.loads(METRICS_FILE.read_text())["threshold"] == "0.573152593859"
    metrics, note = load_offline_metrics(card())
    assert metrics is not None and metrics.model_average_precision == 0.8278
    assert "ADR-013" in note


def test_metrics_are_withheld_for_another_model():
    metrics, note = load_offline_metrics(card(threshold=0.6))
    assert metrics is None
    assert "withheld" in note


def test_metrics_are_withheld_with_no_card():
    assert load_offline_metrics(None)[0] is None


def test_score_buckets_are_five_hundredths_wide():
    buckets = score_buckets([0.41, 0.44, 0.57, 0.58, 1.0, -0.1])
    assert [(b.low, b.high, b.count) for b in buckets] == [
        (0.0, 0.05, 1),
        (0.4, 0.45, 2),
        (0.55, 0.6, 2),
        (0.95, 1.0, 1),
    ]


# ---------------------------------------------------------------- the reader, real Redis


def run(coro):
    return asyncio.run(coro)


def async_client():
    return redis.asyncio.Redis.from_url(os.environ["REDIS_URL"])


@pytest.mark.redis
def test_an_entry_added_between_backfill_and_first_read_is_read_once(redis_client, redis_prefix):
    names = StreamNames(redis_prefix)
    for i in range(3):
        add(redis_client, names, scored(i))

    async def scenario():
        client = async_client()
        reader = ScoredReader(client, names, block_ms=50)
        await reader.backfill()
        add(redis_client, names, scored(3))
        await reader.read_once()
        await reader.read_once()
        await client.aclose()
        return reader

    reader = run(scenario())
    assert [e.txn_id.int - 1 for _, e in reader.events] == [0, 1, 2, 3]


@pytest.mark.redis
def test_an_empty_stream_is_read_from_the_start(redis_client, redis_prefix):
    names = StreamNames(redis_prefix)

    async def scenario():
        client = async_client()
        reader = ScoredReader(client, names, block_ms=50)
        assert await reader.backfill() == 0
        assert reader.last_id == "0-0"
        add(redis_client, names, scored(0))
        await reader.read_once()
        await client.aclose()
        return reader

    assert len(run(scenario()).events) == 1


@pytest.mark.redis
def test_an_invalid_entry_is_counted_and_skipped(redis_client, redis_prefix):
    names = StreamNames(redis_prefix)
    add(redis_client, names, scored(0))
    redis_client.xadd(names.scored, {"v": "1", "payload": '{"txn_id": "not a uuid"}'})
    redis_client.xadd(names.scored, {"v": "1"})
    add(redis_client, names, scored(1))

    async def scenario():
        client = async_client()
        reader = ScoredReader(client, names, block_ms=50)
        await reader.backfill()
        await client.aclose()
        return reader

    reader = run(scenario())
    assert len(reader.events) == 2
    assert reader.invalid_scored == 2


@pytest.mark.redis
def test_alerts_come_from_the_whole_stream_not_the_last_500(redis_client, redis_prefix):
    names = StreamNames(redis_prefix)
    pipe = redis_client.pipeline(transaction=False)
    for i in range(1000):
        pipe.xadd(
            names.scored, {"v": "1", "payload": scored(i, flagged=i % 60 == 0).model_dump_json()}
        )
    pipe.execute()

    async def scenario():
        client = async_client()
        reader = ScoredReader(client, names, block_ms=50)
        await reader.backfill()
        await client.aclose()
        return reader

    reader = run(scenario())
    assert len(reader.events) == 500
    assert len(reader.alerts) == 17  # i = 0, 60, ..., 960
    assert reader.alerts[0][1].txn_id.int - 1 == 0


@pytest.mark.redis
def test_normal_traffic_counts_no_gap(redis_client, redis_prefix):
    names = StreamNames(redis_prefix)
    for i in range(5):
        add(redis_client, names, scored(i))

    async def scenario():
        client = async_client()
        reader = ScoredReader(client, names, block_ms=50)
        await reader.backfill()
        for i in range(5, 10):
            add(redis_client, names, scored(i))
            await reader.read_once()
        assert await reader.check_gap() is False
        await client.aclose()
        return reader

    assert run(scenario()).scored_gaps == 0


@pytest.mark.redis
def test_a_trim_past_the_reader_counts_one_gap(redis_client, redis_prefix):
    names = StreamNames(redis_prefix)
    for i in range(5):
        add(redis_client, names, scored(i))

    async def scenario():
        client = async_client()
        reader = ScoredReader(client, names, block_ms=50)
        await reader.backfill()
        for i in range(5, 15):
            add(redis_client, names, scored(i))
        redis_client.xtrim(names.scored, maxlen=3)  # entries 5 to 11 go unread
        assert await reader.check_gap() is True
        await reader.read_once()
        await client.aclose()
        return reader

    reader = run(scenario())
    assert reader.scored_gaps == 1
    assert [e.txn_id.int - 1 for _, e in reader.events][-3:] == [12, 13, 14]


class FlakyClient:
    """Passes everything to a real client, but the first `failures` XREADs raise."""

    def __init__(self, client, failures):
        self._client = client
        self.failures = failures
        self.gap_checks = 0

    async def xread(self, *args, **kwargs):
        if self.failures:
            self.failures -= 1
            raise redis.ConnectionError("simulated")
        return await self._client.xread(*args, **kwargs)

    async def xrange(self, *args, **kwargs):
        self.gap_checks += 1
        return await self._client.xrange(*args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._client, name)


@pytest.mark.redis
def test_a_redis_error_marks_the_reader_unhealthy_then_it_recovers(redis_client, redis_prefix):
    names = StreamNames(redis_prefix)
    add(redis_client, names, scored(0))

    async def scenario():
        real = async_client()
        flaky = FlakyClient(real, failures=1)
        reader = ScoredReader(flaky, names, block_ms=50)
        stop = asyncio.Event()
        task = asyncio.create_task(reader.run(stop))
        await asyncio.sleep(0.2)
        unhealthy = reader.healthy
        await asyncio.sleep(0.6)  # past the 0.5 s backoff
        add(redis_client, names, scored(1))
        await asyncio.sleep(0.3)
        stop.set()
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        await real.aclose()
        return reader, unhealthy, flaky.gap_checks

    reader, unhealthy, gap_checks = run(scenario())
    assert unhealthy is False
    assert reader.healthy is True
    assert gap_checks >= 1  # the head was checked after the error
    assert len(reader.events) == 2


# ---------------------------------------------------------------- the HTTP API, real server


class Server:
    def __init__(self, app):
        self.server = uvicorn.Server(
            uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning", lifespan="on")
        )
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def __enter__(self):
        self.thread.start()
        deadline = time.monotonic() + 10
        while not self.server.started:
            if time.monotonic() > deadline:
                raise RuntimeError("uvicorn didn't start")
            time.sleep(0.02)
        port = self.server.servers[0].sockets[0].getsockname()[1]
        self.base = f"http://127.0.0.1:{port}"
        return self

    def __exit__(self, *exc):
        self.server.should_exit = True
        self.thread.join(timeout=10)

    def get(self, path, headers=None):
        request = urllib.request.Request(self.base + path, headers=headers or {})
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return (
                    response.status,
                    dict(response.headers),
                    json.loads(response.read() or b"null"),
                )
        except urllib.error.HTTPError as err:
            return err.code, dict(err.headers), json.loads(err.read() or b"null")

    def get_text(self, path):
        with urllib.request.urlopen(self.base + path, timeout=10) as response:
            return response.status, response.read().decode()


def settings_for(prefix, model_dir, **extra):
    base = Settings(redis_url=os.environ["REDIS_URL"], prefix=prefix, model_dir=model_dir)
    return replace(base, **extra)


def wait_for(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("condition not met in time")
        time.sleep(0.02)


@pytest.fixture(scope="module")
def card_dir(tmp_path_factory):
    directory = tmp_path_factory.mktemp("model")
    (directory / CARD_FILE).write_text(json.dumps(asdict(card())))
    return directory


@pytest.fixture(scope="module")
def api(redis_client, card_dir):
    """One server for the module: 40 scored events, 4 of them flagged, and the group."""
    prefix = f"test:{uuid.uuid4()}:"
    names = StreamNames(prefix)
    ensure_group(redis_client, names)
    for i in range(40):
        add(redis_client, names, scored(i, flagged=i % 10 == 9, score=0.40 + i / 400))
    app = create_app(settings_for(prefix, card_dir, allowed_origins=(ORIGIN,)), reader_block_ms=100)
    with Server(app) as server:
        server.names = names
        server.app = app
        wait_for(lambda: len(app.state.reader.events) == 40)
        yield server
    keys = list(redis_client.scan_iter(match=f"{prefix}*", count=1000))
    if keys:
        redis_client.delete(*keys)


def calls(redis_client, *commands):
    stats = redis_client.info("commandstats")
    return {c: stats.get(f"cmdstat_{c}", {}).get("calls", 0) for c in commands}


@pytest.mark.redis
def test_health_needs_no_redis(api):
    assert api.get("/health")[0::2] == (200, {"status": "ok"})


@pytest.mark.redis
def test_ready_when_redis_the_group_and_the_reader_are_up(api, redis_client):
    status, _, body = api.get("/ready")
    assert status == 200
    assert body == {"ready": True, "redis": True, "group": True, "reader": True}
    assert redis_client.ttl(api.names.keepalive) > 0  # the keepalive write (ADR-015 D7)


@pytest.mark.redis
def test_ready_is_cached_for_five_seconds(api, redis_client):
    api.app.state.ready_cache = (0.0, None)
    before = calls(redis_client, "set")
    for _ in range(5):
        api.get("/ready")
    assert calls(redis_client, "set")["set"] - before["set"] == 1


@pytest.mark.redis
def test_alerts_are_the_flagged_events_newest_first(api):
    status, _, body = api.get("/api/v1/alerts")
    assert status == 200
    assert body["count"] == 4
    assert [uuid.UUID(e["txn_id"]).int - 1 for e in body["events"]] == [39, 29, 19, 9]
    assert api.get("/api/v1/alerts?limit=2")[2]["count"] == 2
    assert api.get("/api/v1/alerts?limit=0")[0] == 422
    assert api.get("/api/v1/alerts?limit=201")[0] == 422


@pytest.mark.redis
def test_stats_count_the_window(api):
    body = api.get("/api/v1/stats")[2]
    assert body["window_events"] == 40
    assert body["flagged"] == 4
    assert body["flag_rate"] == pytest.approx(0.1)
    assert body["by_reason"] == {"RULE": 4}
    assert body["rule_hits"] == {"R001": 4}
    assert sum(b["count"] for b in body["score_buckets"]) == 40
    assert body["first_occurred_at"].startswith("2026-01-15T12:00:00")
    assert (body["invalid_scored"], body["scored_gaps"]) == (0, 0)


@pytest.mark.redis
def test_a_new_scored_event_reaches_rest(api, redis_client):
    add(redis_client, api.names, scored(40, flagged=True, score=0.9))
    wait_for(lambda: api.get("/api/v1/alerts?limit=1")[2]["events"][0]["anomaly_score"] == 0.9)


@pytest.mark.redis
def test_rest_reads_no_redis_however_many_requests(api, redis_client):
    """REST answers from the reader's windows (ADR-016 D2): only the reader's XREAD runs."""
    watched = ("xrange", "xrevrange", "get", "hgetall", "scan", "xlen")
    before = calls(redis_client, *watched)
    for _ in range(20):
        api.get("/api/v1/alerts")
        api.get("/api/v1/stats")
        api.get("/api/v1/model")
    assert calls(redis_client, *watched) == before


@pytest.mark.redis
def test_model_card_and_offline_metrics(api):
    status, _, body = api.get("/api/v1/model")
    assert status == 200
    assert body["version"] == "ab" * 6
    assert body["threshold"] == FROZEN_THRESHOLD
    assert body["offline_metrics"]["rows"][1]["signal"] == "model"
    assert body["offline_metrics"]["threshold"] == "0.573152593859"


@pytest.mark.redis
def test_swagger_and_the_schema_are_served(api):
    paths = api.get("/openapi.json")[2]["paths"]
    assert {"/health", "/ready", "/api/v1/alerts", "/api/v1/stats", "/api/v1/model"} <= set(paths)
    status, html = api.get_text("/docs")
    assert status == 200 and "swagger" in html.lower()


@pytest.mark.redis
def test_cors_allows_only_the_listed_origin(api):
    allowed = api.get("/api/v1/stats", headers={"Origin": ORIGIN})[1]
    other = api.get("/api/v1/stats", headers={"Origin": "https://elsewhere.example"})[1]
    assert allowed.get("access-control-allow-origin") == ORIGIN
    assert "access-control-allow-origin" not in other


@pytest.mark.redis
def test_not_ready_without_the_group_and_no_model_without_a_card(redis_client, tmp_path):
    prefix = f"test:{uuid.uuid4()}:"
    app = create_app(settings_for(prefix, tmp_path), reader_block_ms=100)
    with Server(app) as server:
        status, _, body = server.get("/ready")
        model_status = server.get("/api/v1/model")[0]
    keys = list(redis_client.scan_iter(match=f"{prefix}*", count=1000))
    if keys:
        redis_client.delete(*keys)
    assert status == 503
    assert body["redis"] is True and body["group"] is False and body["ready"] is False
    assert model_status == 503
    assert GROUP == "scorers"
