"""Response bodies for the REST API (ADR-016 D1). Every endpoint returns one of these."""

from datetime import datetime

from pydantic import BaseModel

from fraudsvc.core.models import ScoredEvent


class Health(BaseModel):
    status: str


class Ready(BaseModel):
    ready: bool
    redis: bool
    group: bool
    reader: bool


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
