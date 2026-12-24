"""The FastAPI application (ADR-016). REST answers from the txn.scored reader's windows; the
WebSocket arrives in step 8a commit 4.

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
from fastapi import FastAPI, HTTPException, Query, Response
from fastapi.middleware.cors import CORSMiddleware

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
) -> FastAPI:
    names = StreamNames(settings.prefix)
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
        stop = asyncio.Event()
        task = asyncio.create_task(reader.run(stop))
        app.state.redis = client
        app.state.reader = reader
        app.state.ready_cache = (0.0, None)
        try:
            yield
        finally:
            stop.set()
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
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
        """Redis answers, the scorers' group exists and the reader is healthy. Cached for 5 s.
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
            cached = Ready(
                ready=redis_ok and group_ok and app.state.reader.healthy,
                redis=redis_ok,
                group=group_ok,
                reader=app.state.reader.healthy,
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
        )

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
