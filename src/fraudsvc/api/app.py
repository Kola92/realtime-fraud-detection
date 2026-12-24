"""The FastAPI application (ADR-016). REST answers from the txn.scored reader's windows; the
WebSocket fans the same events out to viewers, inside the daily caps of ADR-015.

The API never imports fraudsvc.evaluation or fraudsvc.producer, which bring in the truth
module, and serves no ground-truth labels (ADR-016 D8).
"""

import asyncio
import contextlib
import json
import logging
import time
from collections import Counter
from collections.abc import AsyncIterator, Callable
from pathlib import Path

import redis.asyncio
from fastapi import FastAPI, HTTPException, Query, Response, WebSocket
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware

from fraudsvc.api.live import (
    CLOSE_TRY_AGAIN,
    MAX_VIEWERS,
    REFRESH_S,
    DailyCounter,
    Hub,
    RestBudget,
    Viewer,
    receive_loop,
    send_loop,
    utc_day,
)
from fraudsvc.api.reader import ScoredReader
from fraudsvc.api.schemas import (
    Alerts,
    Health,
    ModelInfo,
    OfflineMetrics,
    Ready,
    ScoreBucket,
    Stats,
)
from fraudsvc.core.settings import Settings, async_redis_client
from fraudsvc.core.streams import GROUP, StreamNames
from fraudsvc.scorer.model import ModelCard, read_card

log = logging.getLogger(__name__)

METRICS_FILE = Path(__file__).with_name("offline_metrics.json")
READY_CACHE_S = 5.0
KEEPALIVE_TTL_S = 60
BUCKET_WIDTH = 0.05
GZIP_MIN_BYTES = 500
# uvicorn options for every server of this app (ADR-016 D7): protocol pings, and messages over
# 1 KB from a client closed with 1009 by uvicorn itself.
SERVER_OPTIONS = {"ws_ping_interval": 30.0, "ws_ping_timeout": 10.0, "ws_max_size": 1024}


def threshold_text(value: float) -> str:
    """The threshold to 12 significant digits, as ADR-013 and the metrics file write it."""
    return f"{value:.12g}"


def load_offline_metrics(card: ModelCard | None) -> tuple[OfflineMetrics | None, str]:
    """The committed ADR-013 metrics, served only for the model they were measured on."""
    metrics = OfflineMetrics.model_validate(json.loads(METRICS_FILE.read_text(encoding="utf-8")))
    if card is None:
        return None, "no model card loaded"
    if threshold_text(card.threshold) != metrics.threshold:
        return None, (
            f"model threshold {threshold_text(card.threshold)} differs from the evaluated "
            f"{metrics.threshold}; offline metrics withheld"
        )
    return metrics, "offline metrics from the frozen test split (ADR-013)"


def score_buckets(scores: list[float]) -> list[ScoreBucket]:
    last = round(1 / BUCKET_WIDTH) - 1
    counts = Counter(min(max(int(s / BUCKET_WIDTH), 0), last) for s in scores)
    return [
        ScoreBucket(low=round(i * BUCKET_WIDTH, 2), high=round((i + 1) * BUCKET_WIDTH, 2), count=n)
        for i, n in sorted(counts.items())
    ]


def create_app(
    settings: Settings,
    *,
    client_factory: Callable[[], redis.asyncio.Redis] | None = None,
    reader_block_ms: int | None = None,
    max_viewers: int = MAX_VIEWERS,
    refresh_s: float = REFRESH_S,
    today: Callable[[], str] = utc_day,
    scorer_ready: Callable[[], bool] | None = None,
) -> FastAPI:
    names = StreamNames(settings.prefix)
    hub = Hub(
        names,
        message_cap=settings.daily_message_cap,
        event_cap=settings.daily_event_cap,
        max_viewers=max_viewers,
        today=today,
    )
    rest_bytes = DailyCounter(names.demo_rest_bytes)

    async def refresh_once(client: redis.asyncio.Redis) -> None:
        try:
            await hub.refresh(client, names)
            rest_bytes.roll(today())
            await rest_bytes.flush(client)
        except redis.RedisError as exc:
            log.warning("refresh failed: %s", exc)

    async def refresh_forever(client: redis.asyncio.Redis) -> None:
        while True:
            await asyncio.sleep(refresh_s)
            await refresh_once(client)

    try:
        card: ModelCard | None = read_card(settings.model_dir)
    except FileNotFoundError:
        card = None
        log.warning("no model card in %s; /api/v1/model answers 503", settings.model_dir)
    metrics, metrics_note = load_offline_metrics(card)

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        client = client_factory() if client_factory else async_redis_client(settings, "api")
        kwargs = {} if reader_block_ms is None else {"block_ms": reader_block_ms}
        reader = ScoredReader(client, names, **kwargs)
        reader.listeners.append(hub.broadcast)
        app.state.redis = client
        app.state.reader = reader
        app.state.ready_cache = (0.0, None)
        await refresh_once(client)  # the day's totals so far, so a restart doesn't reset them
        stop = asyncio.Event()
        tasks = [
            asyncio.create_task(reader.run(stop)),
            asyncio.create_task(refresh_forever(client)),
        ]
        try:
            yield
        finally:
            stop.set()
            for task in tasks:
                task.cancel()
            for task in tasks:
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            await refresh_once(client)  # flush the last counts
            await client.aclose()

    app = FastAPI(
        title="Real-Time Fraud Detection Service",
        version="0.1.0",
        description=(
            "Scored transactions from the Redis Streams pipeline (ADR-016). Synthetic data; "
            "no ground-truth labels are served."
        ),
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.hub = hub
    app.state.rest_bytes = rest_bytes
    # Added innermost first: gzip, then the byte budget (so it counts compressed bytes), then
    # CORS outermost (so a 429 still carries the CORS header and the browser can read it).
    app.add_middleware(GZipMiddleware, minimum_size=GZIP_MIN_BYTES)
    app.add_middleware(RestBudget, counter=rest_bytes, cap=settings.daily_rest_bytes, today=today)
    if settings.allowed_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=list(settings.allowed_origins),
            allow_methods=["GET"],
            allow_credentials=False,
        )

    @app.get("/health", response_model=Health, tags=["ops"])
    def health() -> Health:
        """Liveness only: answers without touching Redis."""
        return Health(status="ok")

    @app.get("/ready", response_model=Ready, tags=["ops"])
    async def ready(response: Response) -> Ready:
        """Redis answers, the scorers' group exists, the reader is healthy and, in the demo
        process, the scorer holds the lease. Cached for 5 s.
        Writes one short-lived key, so the free database sees activity (ADR-015 D7)."""
        cached_at, cached = app.state.ready_cache
        if cached is None or time.monotonic() - cached_at >= READY_CACHE_S:
            client: redis.asyncio.Redis = app.state.redis
            redis_ok = group_ok = False
            try:
                await client.set(names.keepalive, "1", ex=KEEPALIVE_TTL_S)
                redis_ok = True
                groups = await client.xinfo_groups(names.raw)
                group_ok = any(
                    (g["name"].decode() if isinstance(g["name"], bytes) else g["name"]) == GROUP
                    for g in groups
                )
            except redis.RedisError:
                pass
            scorer = None if scorer_ready is None else scorer_ready()
            cached = Ready(
                ready=redis_ok and group_ok and app.state.reader.healthy and scorer is not False,
                redis=redis_ok,
                group=group_ok,
                reader=app.state.reader.healthy,
                scorer=scorer,
            )
            app.state.ready_cache = (time.monotonic(), cached)
        if not cached.ready:
            response.status_code = 503
        return cached

    @app.get("/api/v1/alerts", response_model=Alerts, tags=["scoring"])
    def alerts(limit: int = Query(50, ge=1, le=200)) -> Alerts:
        """The newest flagged events, newest first, from the reader's window of 200."""
        events = [event for _, event in reversed(app.state.reader.alerts)][:limit]
        return Alerts(count=len(events), events=events)

    @app.get("/api/v1/stats", response_model=Stats, tags=["scoring"])
    def stats() -> Stats:
        """Counts over the reader's window of the newest 500 scored events."""
        reader: ScoredReader = app.state.reader
        window = [event for _, event in reader.events]
        flagged = sum(e.flagged for e in window)
        reasons = Counter(r.value for e in window for r in e.flag_reasons)
        hits = Counter(h.code for e in window for h in e.rule_hits)
        return Stats(
            window_events=len(window),
            flagged=flagged,
            flag_rate=flagged / len(window) if window else 0.0,
            by_reason=dict(sorted(reasons.items())),
            rule_hits=dict(sorted(hits.items())),
            score_buckets=score_buckets([e.anomaly_score for e in window]),
            first_occurred_at=window[0].occurred_at if window else None,
            last_occurred_at=window[-1].occurred_at if window else None,
            invalid_scored=reader.invalid_scored,
            scored_gaps=reader.scored_gaps,
            demo_limit_reached=hub.limited(),
            pass_number=reader.pass_number,
        )

    @app.websocket("/ws/events")
    async def events(websocket: WebSocket) -> None:
        """A snapshot of the newest 20 events, then every scored event live (ADR-016 D7)."""
        if websocket.headers.get("origin") not in settings.allowed_origins:
            await websocket.close(code=1008)  # before accept: the client sees HTTP 403
            return
        await websocket.accept()
        if len(hub.viewers) >= hub.max_viewers:
            await websocket.close(code=CLOSE_TRY_AGAIN)
            return
        viewer = Viewer(websocket)
        snapshot = hub.join(viewer, app.state.reader.events)  # no await before this returns
        if len(hub.viewers) == 1:
            # The first viewer: mark the demo active now, not at the next 30 s refresh, so
            # events start flowing within a second of opening the page.
            asyncio.ensure_future(refresh_once(app.state.redis))
        try:
            message = {
                "type": "snapshot",
                "pass": app.state.reader.pass_number,
                "events": snapshot,
            }
            await websocket.send_text(json.dumps(message))
        except Exception:  # noqa: BLE001 - the client went away before the snapshot
            hub.leave(viewer)
            return
        hub.count(len(snapshot))
        sender = asyncio.create_task(send_loop(viewer, hub))
        receiver = asyncio.create_task(receive_loop(websocket))
        await asyncio.wait({sender, receiver}, return_when=asyncio.FIRST_COMPLETED)
        hub.leave(viewer)
        receiver.cancel()
        if not sender.done():
            viewer.kicked.set()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await sender
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await receiver

    @app.get("/api/v1/model", response_model=ModelInfo, tags=["model"])
    def model() -> ModelInfo:
        """The loaded model's card, and the ADR-013 offline metrics if they belong to it."""
        if card is None:
            raise HTTPException(status_code=503, detail="no model card loaded")
        return ModelInfo(
            version=card.sha256[:12],
            threshold=card.threshold,
            n_estimators=card.n_estimators,
            max_samples=card.max_samples,
            seed=card.seed,
            feature_schema_hash=card.feature_schema_hash,
            train_start=card.train_start,
            validation_start=card.validation_start,
            test_start=card.test_start,
            test_end=card.test_end,
            offline_metrics=metrics,
            metrics_note=metrics_note,
        )

    return app
