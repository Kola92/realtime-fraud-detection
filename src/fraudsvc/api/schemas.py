"""Response bodies for the REST API (ADR-016 D1). Every endpoint returns one of these."""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, Field

from fraudsvc.core.models import (
    Channel,
    Currency,
    FlagReason,
    Geo,
    RuleHitOut,
    ScoredEvent,
)


class Health(BaseModel):
    status: str


class Ready(BaseModel):
    ready: bool
    redis: bool
    group: bool
    reader: bool
    scorer: bool | None = None  # the demo process only: does its scorer hold the lease?


class SlimEvent(BaseModel):
    """A scored event as the WebSocket sends it: without `features`, `feature_schema_hash`,
    `rules_version` and `model_version`, which are on /api/v1/model (ADR-015 D3)."""

    txn_id: UUID
    occurred_at: datetime
    scored_at: datetime
    account_id: str
    amount_minor: int
    currency: Currency
    merchant_id: str
    merchant_category: str
    channel: Channel
    geo: Geo
    rule_hits: tuple[RuleHitOut, ...]
    anomaly_score: float
    flagged: bool
    flag_reasons: tuple[FlagReason, ...]
    score_latency_ms: float


class Alerts(BaseModel):
    count: int
    events: list[ScoredEvent]


class ScoreBucket(BaseModel):
    low: float
    high: float
    count: int


class Stats(BaseModel):
    window_events: int
    flagged: int
    flag_rate: float
    by_reason: dict[str, int]
    rule_hits: dict[str, int]
    score_buckets: list[ScoreBucket]
    first_occurred_at: datetime | None
    last_occurred_at: datetime | None
    invalid_scored: int
    scored_gaps: int
    demo_limit_reached: bool
    simulated_time: bool = True  # event times are the generator's, January 2026 onwards
    pass_number: int | None = Field(default=None, serialization_alias="pass")


class MetricsRow(BaseModel):
    signal: str
    alerts: int
    alert_rate: float
    precision: float
    recall: float


class OfflineMetrics(BaseModel):
    source: str
    threshold: str
    setup: str
    test_events: int
    test_fraud_events: int
    prevalence: float
    model_average_precision: float
    rows: list[MetricsRow]
    note: str


class ModelInfo(BaseModel):
    version: str
    threshold: float
    n_estimators: int
    max_samples: int
    seed: int
    feature_schema_hash: str
    train_start: str
    validation_start: str
    test_start: str
    test_end: str
    offline_metrics: OfflineMetrics | None
    metrics_note: str
