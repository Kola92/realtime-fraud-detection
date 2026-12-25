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

Dead letters (Chat 2, change D). A message that can never be scored goes straight to txn.dead:
not a valid event, an unknown account, or out of event-time order. Any other failure is counted
in fail:{txn_id} and retried at once; on its third counted failure it goes to txn.dead. The
counter lives in Redis, so a crash between tries doesn't reset it. The stop-the-scorer errors (a lost lease, a second writer,
Redis itself unreachable) are never counted, so restarts can't dead-letter a good message. Every
move to txn.dead is one fenced MULTI/EXEC: the dead entry, the XACK and the counter's removal.
"""

import json
import logging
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
from fraudsvc.core.state import (
    ConcurrentUpdateError,
    OutOfOrderEventError,
    UnknownAccountError,
    require_in_order,
)
from fraudsvc.core.streams import (
    GROUP,
    MAXLEN_DEAD,
    MAXLEN_SCORED,
    SCHEMA_VERSION,
    InvalidMessageError,
    StreamNames,
    decode_event,
    ensure_group,
)
from fraudsvc.scorer.lease import BLOCK_MS, RENEW_EVERY_MS, Lease, LeaseLostError

CONSUMER_NAME = "scorer-1"  # fixed, so a restarted scorer finds its own pending entries
DEDUPE_TTL_S = 3_600  # provisional until the step 7 measurement (Chat 2, change B)
BATCH = 10
MAX_FAILURES = 3  # counted processing failures before a message is dead-lettered
FAIL_TTL_S = 86_400
CLAIM_EVERY_MS = 30_000
CLAIM_MIN_IDLE_MS = 60_000

log = logging.getLogger(__name__)

# Every TIMING_EVERY scored events the scorer logs where the step's time went (8c-4
# measurements): Redis reads, features and rules, the model, and the write. The total is already
# in each event's score_latency_ms; this splits it without changing the event's schema.
# The model and the write also get the scorer thread's own CPU time (time.thread_time), so wall
# time well above CPU time shows the thread waiting, for example on a CPU quota (Chat 2, 8c-4).
TIMING_EVERY = 100
TIMING_PARTS = ("redis reads", "features and rules", "model", "write")
CPU_PARTS = ("model", "write")

# One sample: wall ms per TIMING_PARTS, then thread CPU ms per CPU_PARTS.
TimingSample = tuple[float, float, float, float, float, float]


def timing_line(samples: list[TimingSample]) -> str:
    """One log line of p50 and p95 per part, in milliseconds, over the given steps."""

    def quantile(values: list[float], q: float) -> float:
        ordered = sorted(values)
        return ordered[min(len(ordered) - 1, int(q * len(ordered)))]

    def column(i: int) -> str:
        values = [sample[i] for sample in samples]
        return f"{quantile(values, 0.5):.1f}/{quantile(values, 0.95):.1f}"

    wall = [f"{name} {column(i)}" for i, name in enumerate(TIMING_PARTS)]
    cpu = [f"{name} {column(len(TIMING_PARTS) + i)}" for i, name in enumerate(CPU_PARTS)]
    return (
        f"scoring time over {len(samples)} events, p50/p95 ms: "
        + ", ".join(wall)
        + "; scorer thread cpu p50/p95 ms: "
        + ", ".join(cpu)
    )


# Errors that mean "this scorer must stop", not "this message is bad". Never counted, never
# dead-lettered; the message stays pending for the next scorer.
STOP_ERRORS = (LeaseLostError, ConcurrentUpdateError, redis.ConnectionError, redis.TimeoutError)
# Messages no retry can fix: straight to txn.dead.
_IMMEDIATE = {
    InvalidMessageError: "invalid",
    UnknownAccountError: "unknown_account",
    OutOfOrderEventError: "out_of_order",
}


class Model(Protocol):
    threshold: float
    version: str

    def score(self, vector) -> float: ...


class Outcome(StrEnum):
    SCORED = "scored"
    DUPLICATE = "duplicate"
    DEAD = "dead"  # moved to txn.dead


@dataclass(frozen=True)
class ScorerConfig:
    consumer: str = CONSUMER_NAME
    dedupe_ttl_s: int = DEDUPE_TTL_S
    block_ms: int = BLOCK_MS
    renew_every_ms: int = RENEW_EVERY_MS
    batch: int = BATCH
    claim_every_ms: int = CLAIM_EVERY_MS
    claim_min_idle_ms: int = CLAIM_MIN_IDLE_MS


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
        self._claimed_at = 0.0
        self._replay_own = True
        self.trimmed_claims = 0  # pending entries XAUTOCLAIM found already deleted by MAXLEN
        self._timings: list[TimingSample] = []

    # ------------------------------------------------------------------ lifecycle

    def start(self) -> None:
        ensure_group(self._r, self._names)
        self.lease.acquire()
        self._renewed_at = self._claimed_at = time.monotonic()

    def stop(self) -> None:
        self.lease.release()

    def renew_if_due(self) -> None:
        """Called in the scorer's own loop, between messages, never from another thread."""
        if (time.monotonic() - self._renewed_at) * 1000 >= self._config.renew_every_ms:
            self.lease.renew()
            self._renewed_at = time.monotonic()

    def poll_once(self) -> int:
        """Read and process one batch. Own pending entries first after a start, then new ones.
        Stale pending entries (a failed message, or one left by a dead scorer) come back through
        XAUTOCLAIM every claim_every_ms."""
        self.renew_if_due()
        if (time.monotonic() - self._claimed_at) * 1000 >= self._config.claim_every_ms:
            processed = self.claim_stale()
            self._claimed_at = time.monotonic()
            if processed:
                return processed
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
            self.handle(entry_id, fields)
            self.renew_if_due()
        return len(entries)

    def claim_stale(self) -> int:
        """XAUTOCLAIM pending entries idle for claim_min_idle_ms, to this scorer, and process
        them. Entries already trimmed out of the stream are counted, never silently dropped."""
        _, claimed, deleted = self._r.xautoclaim(
            self._names.raw,
            GROUP,
            self._config.consumer,
            min_idle_time=self._config.claim_min_idle_ms,
            start_id="0-0",
            count=self._config.batch,
        )
        if deleted:
            self.trimmed_claims += len(deleted)
            log.error(
                "XAUTOCLAIM found %d pending entries already trimmed: %s", len(deleted), deleted
            )
        for entry_id, fields in claimed:
            self.handle(entry_id, fields)
            self.renew_if_due()
        return len(claimed)

    def handle(self, entry_id: bytes | str, fields: dict) -> Outcome:
        """step(), with the dead-letter rules around it.

        A counted failure is retried at once, in place, not left for XAUTOCLAIM: by the time a
        claim brings it back, later events of the same account would already be scored and the
        retry would be out of order. Retrying in place keeps per-account order."""
        while True:
            try:
                return self.step(entry_id, fields)
            except STOP_ERRORS:
                raise
            except tuple(_IMMEDIATE) as exc:
                reason = next(r for kind, r in _IMMEDIATE.items() if isinstance(exc, kind))
                self._dead_letter(entry_id, fields, reason, exc, failures=0)
                return Outcome.DEAD
            except Exception as exc:  # noqa: BLE001 - the dead-letter boundary: any other failure counts
                fail_key = self._names.fail(decode_event(fields).txn_id)
                with self._r.pipeline(transaction=True) as pipe:
                    pipe.incr(fail_key)
                    pipe.expire(fail_key, FAIL_TTL_S)
                    failures, _ = pipe.execute()
                log.warning(
                    "step failed (%d of %d) for %s: %r", failures, MAX_FAILURES, entry_id, exc
                )
                if failures >= MAX_FAILURES:
                    self._dead_letter(entry_id, fields, "failed", exc, failures=failures)
                    return Outcome.DEAD

    def _dead_letter(
        self, entry_id: bytes | str, fields: dict, reason: str, exc: Exception, failures: int
    ) -> None:
        """Move one entry to txn.dead: the dead entry, the XACK and the counter's removal in one
        fenced MULTI/EXEC. The XPENDING delivery count is recorded for the log only."""
        names = self._names
        text = {_text(k): _text(v) for k, v in fields.items()}
        info = self._r.xpending_range(names.raw, GROUP, min=entry_id, max=entry_id, count=1)
        deliveries = info[0]["times_delivered"] if info else 0
        try:
            fail_key = names.fail(decode_event(fields).txn_id)
        except InvalidMessageError:
            fail_key = None
        with self._r.pipeline(transaction=True) as pipe:
            pipe.watch(names.lease)
            if not self.lease.holds(pipe.get(names.lease)):
                raise LeaseLostError(f"{names.lease} is no longer held by this scorer")
            pipe.multi()
            pipe.xadd(
                names.dead,
                {
                    "v": SCHEMA_VERSION,
                    "source_id": _text(entry_id),
                    "payload": text.get("payload", ""),
                    "source_v": text.get("v", ""),
                    "reason": reason,
                    "error": f"{type(exc).__name__}: {exc}"[:500],
                    "failures": str(failures),
                    "deliveries": str(deliveries),
                },
                maxlen=MAXLEN_DEAD,
                approximate=True,
            )
            pipe.xack(names.raw, GROUP, entry_id)
            if fail_key is not None:
                pipe.delete(fail_key)
            try:
                pipe.execute()
            except redis.WatchError as exc_watch:
                raise LeaseLostError(
                    f"{names.lease} moved during a dead-letter move"
                ) from exc_watch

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
            read_done = time.perf_counter()
            require_in_order(event, state)  # before the features, as on the in-memory path
            vector = compute_features(event, profile, state)
            verdict = evaluate_rules(event, profile, vector)
            rules_done = time.perf_counter()
            model_cpu = time.thread_time()
            score = self._model.score(vector)
            model_done = time.perf_counter()
            model_cpu = time.thread_time() - model_cpu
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
            out = {"v": SCHEMA_VERSION, "payload": scored.model_dump_json()}
            pass_number = fields.get(b"pass", fields.get("pass"))
            if pass_number is not None:  # the demo's pass through its timeline (Chat 2, 3B)
                out["pass"] = _text(pass_number)
            pipe.xadd(names.scored, out, maxlen=MAXLEN_SCORED, approximate=True)
            pipe.set(dedupe_key, "1", ex=self._config.dedupe_ttl_s)
            pipe.xack(names.raw, GROUP, entry_id)
            write_started = time.perf_counter()
            write_cpu = time.thread_time()
            self._execute(pipe, account)
            write_done = time.perf_counter()
            write_cpu = time.thread_time() - write_cpu
            self._record_timing(
                (
                    (read_done - started) * 1000,
                    (rules_done - read_done) * 1000,
                    (model_done - rules_done) * 1000,
                    (write_done - write_started) * 1000,
                    model_cpu * 1000,
                    write_cpu * 1000,
                )
            )
            return Outcome.SCORED

    def _record_timing(self, sample: TimingSample) -> None:
        self._timings.append(sample)
        if len(self._timings) >= TIMING_EVERY:
            log.info("%s", timing_line(self._timings))
            self._timings.clear()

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


def _text(value: bytes | str) -> str:
    return value.decode() if isinstance(value, bytes) else value


def scored_payload(fields: dict) -> dict:
    """Decode a txn.scored entry's payload (tests and the API reader)."""
    raw = fields.get(b"payload", fields.get("payload"))
    return json.loads(raw)
