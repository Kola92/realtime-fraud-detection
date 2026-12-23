"""The stream scorer: txn.raw in, txn.scored out (ADR-003, ADR-014 Amendments 1 and 2).

One writer per account is the rule, and this module is where it is enforced:

- Start-up takes the lease (scorer/lease.py), so a second scorer refuses to start.
- Each message is one optimistic transaction. The step WATCHes the lease key (the fence), the
  account's state keys and the message's dedupe key, then loads the state, scores, and in one
  MULTI/EXEC writes the new state, the scored event, the dedupe mark and the XACK. They land
  together or not at all.
- If EXEC aborts, the step raises LeaseLostError when the lease has moved, and
  ConcurrentUpdateError otherwise. Both stop the scorer with the message unacked. Neither is
  retried: the work was computed from a snapshot that is already stale.

The dedupe mark covers a genuine duplicate from the producer. A crash before EXEC leaves nothing
written, so redelivery redoes the step; after EXEC the entry is already acked.
"""

import json
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Protocol

import redis

from fraudsvc.core.features import FEATURE_SCHEMA_HASH, compute_features
from fraudsvc.core.fx import to_ngn_minor
from fraudsvc.core.models import FlagReason, RuleHitOut, ScoredEvent
from fraudsvc.core.redis_state import RedisStateStore
from fraudsvc.core.rules import evaluate_rules
from fraudsvc.core.state import ConcurrentUpdateError
from fraudsvc.core.streams import (
    GROUP,
    MAXLEN_SCORED,
    SCHEMA_VERSION,
    StreamNames,
    decode_event,
    ensure_group,
)
from fraudsvc.scorer.lease import BLOCK_MS, RENEW_EVERY_MS, Lease, LeaseLostError

CONSUMER_NAME = "scorer-1"  # fixed, so a restarted scorer finds its own pending entries
DEDUPE_TTL_S = 3_600  # provisional until the step 7 measurement (Chat 2, change B)
BATCH = 10


class Model(Protocol):
    threshold: float
    version: str

    def score(self, vector) -> float: ...


class Outcome(StrEnum):
    SCORED = "scored"
    DUPLICATE = "duplicate"


@dataclass(frozen=True)
class ScorerConfig:
    consumer: str = CONSUMER_NAME
    dedupe_ttl_s: int = DEDUPE_TTL_S
    block_ms: int = BLOCK_MS
    renew_every_ms: int = RENEW_EVERY_MS
    batch: int = BATCH


class Scorer:
    def __init__(
        self,
        client: redis.Redis,
        store: RedisStateStore,
        model: Model,
        names: StreamNames,
        config: ScorerConfig | None = None,
        lease: Lease | None = None,
    ) -> None:
        self._r = client
        self._store = store
        self._model = model
        self._names = names
        self._config = config or ScorerConfig()
        self.lease = lease or Lease(client, names.lease)
        self._renewed_at = 0.0
        self._replay_own = True

    # ------------------------------------------------------------------ lifecycle

    def start(self) -> None:
        ensure_group(self._r, self._names)
        self.lease.acquire()
        self._renewed_at = time.monotonic()

    def stop(self) -> None:
        self.lease.release()

    def renew_if_due(self) -> None:
        """Called in the scorer's own loop, between messages, never from another thread."""
        if (time.monotonic() - self._renewed_at) * 1000 >= self._config.renew_every_ms:
            self.lease.renew()
            self._renewed_at = time.monotonic()

    def poll_once(self) -> int:
        """Read and process one batch. Own pending entries first after a start, then new ones."""
        self.renew_if_due()
        if self._replay_own:
            reply = self._r.xreadgroup(
                GROUP, self._config.consumer, {self._names.raw: "0"}, count=self._config.batch
            )
            entries = reply[0][1] if reply else []
            if not entries:
                self._replay_own = False
        if not self._replay_own:
            reply = self._r.xreadgroup(
                GROUP,
                self._config.consumer,
                {self._names.raw: ">"},
                count=self._config.batch,
                block=self._config.block_ms,
            )
            entries = reply[0][1] if reply else []
        for entry_id, fields in entries:
            self.step(entry_id, fields)
            self.renew_if_due()
        return len(entries)

    # ------------------------------------------------------------------ one message

    def step(self, entry_id: bytes | str, fields: dict) -> Outcome:
        started = time.perf_counter()
        event = decode_event(fields)
        account = event.account_id
        names = self._names
        dedupe_key = names.dedupe(event.txn_id)
        with self._r.pipeline(transaction=True) as pipe:
            pipe.watch(names.lease, *self._store.watched_keys(account), dedupe_key)
            if not self.lease.holds(pipe.get(names.lease)):
                raise LeaseLostError(f"{names.lease} is no longer held by this scorer")
            if pipe.exists(dedupe_key):
                pipe.multi()
                pipe.xack(names.raw, GROUP, entry_id)
                self._execute(pipe, account)
                return Outcome.DUPLICATE

            profile = self._store.get_profile(account)
            state = self._store.load(account)
            vector = compute_features(event, profile, state)
            verdict = evaluate_rules(event, profile, vector)
            score = self._model.score(vector)
            reasons = []
            if verdict.flagged:
                reasons.append(FlagReason.RULE)
            if score >= self._model.threshold:
                reasons.append(FlagReason.MODEL)
            scored = ScoredEvent(
                txn_id=event.txn_id,
                occurred_at=event.occurred_at,
                scored_at=datetime.now(UTC),
                account_id=account,
                amount_minor=event.amount_minor,
                currency=event.currency,
                merchant_id=event.merchant_id,
                merchant_category=event.merchant_category,
                channel=event.channel,
                geo=event.geo,
                features=vector,
                rule_hits=tuple(
                    RuleHitOut(code=h.code, severity=h.severity.name, detail=h.detail)
                    for h in verdict.hits
                ),
                anomaly_score=score,
                flagged=bool(reasons),
                flag_reasons=tuple(reasons),
                model_version=self._model.version,
                feature_schema_hash=FEATURE_SCHEMA_HASH,
                rules_version=verdict.rules_version,
                score_latency_ms=(time.perf_counter() - started) * 1000,
            )

            self._store.stage_record(
                pipe, event, to_ngn_minor(event.amount_minor, event.currency), state
            )
            pipe.xadd(
                names.scored,
                {"v": SCHEMA_VERSION, "payload": scored.model_dump_json()},
                maxlen=MAXLEN_SCORED,
                approximate=True,
            )
            pipe.set(dedupe_key, "1", ex=self._config.dedupe_ttl_s)
            pipe.xack(names.raw, GROUP, entry_id)
            self._execute(pipe, account)
            return Outcome.SCORED

    def _execute(self, pipe: redis.client.Pipeline, account: str) -> None:
        try:
            pipe.execute()
        except redis.WatchError as exc:
            if not self.lease.holds(self._r.get(self._names.lease)):
                raise LeaseLostError(
                    f"{self._names.lease} moved during the step for {account}"
                ) from exc
            raise ConcurrentUpdateError(
                f"{account}: another writer changed this account during the scorer step"
            ) from exc


def scored_payload(fields: dict) -> dict:
    """Decode a txn.scored entry's payload (tests and the API reader)."""
    raw = fields.get(b"payload", fields.get("payload"))
    return json.loads(raw)
