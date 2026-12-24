"""Shared helpers for the API tests: scored events, a real uvicorn server in a thread."""

import json
import os
import threading
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import redis
import uvicorn

from fraudsvc.api.app import SERVER_OPTIONS
from fraudsvc.core.models import (
    Channel,
    Currency,
    FlagReason,
    Geo,
    RuleHitOut,
    ScoredEvent,
)
from fraudsvc.core.settings import Settings
from fraudsvc.core.streams import StreamNames
from fraudsvc.scorer.model import ModelCard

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


class Server:
    def __init__(self, app):
        self.server = uvicorn.Server(
            uvicorn.Config(
                app,
                host="127.0.0.1",
                port=0,
                log_level="warning",
                lifespan="on",
                **SERVER_OPTIONS,
            )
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
        self.ws = f"ws://127.0.0.1:{port}"
        return self

    def __exit__(self, *exc):
        self.server.should_exit = True
        self.thread.join(timeout=10)

    def get(self, path, headers=None):
        """(status, headers, body). A gzipped body comes back as its compressed size."""
        request = urllib.request.Request(self.base + path, headers=headers or {})
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, dict(response.headers), _body(response)
        except urllib.error.HTTPError as err:
            return err.code, dict(err.headers), _body(err)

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


def _body(response):
    raw = response.read()
    if response.headers.get("content-encoding") == "gzip":
        return {"gzipped_bytes": len(raw)}
    return json.loads(raw or b"null")
