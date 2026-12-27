"""The producer side of the streams: txn.raw and the truth store (ADR-003, ADR-012, ADR-014).

- The truth hash for an injected event and its txn.raw entry go in one MULTI/EXEC, so a
  published event never lacks its label, and the producer stays the only writer of truth:.
- Backpressure. Redis 7.0 trims txn.raw by MAXLEN whether or not the scorer group has read the
  entries, so a producer far ahead of the scorer would drop events silently. Before publishing,
  the producer reads the group's backlog: lag (not yet delivered) plus pending (delivered, not
  yet acked), both from XINFO GROUPS. It pauses while the backlog is at the limit. Redis
  reports lag as nil when it can't count it (after XDEL, for example); nil means unknown, so
  the producer pauses, never treats it as zero.
- The backlog check is not run per event. One producer is the only thing that adds to the
  backlog, one entry per publish, so after a check the producer can publish (limit - backlog)
  entries before it must look again. That keeps the command cost per transaction down.
"""

import time
from collections.abc import Callable, Iterator, Mapping

import redis

from fraudsvc.core.models import TransactionEvent
from fraudsvc.core.streams import GROUP, MAXLEN_RAW, StreamNames, encode_event, ensure_group
from fraudsvc.producer.injection import inject
from fraudsvc.producer.population import GeneratorConfig, build_population
from fraudsvc.producer.truth import TruthRecord

BACKLOG_LIMIT = MAXLEN_RAW // 2  # provisional; must stay well under MAXLEN_RAW
POLL_S = 0.2
TRUTH_TTL_S = 86_400  # live demo only, provisional (DATA_MODEL Amendment 3, the review change B)


class BackpressureTimeout(RuntimeError):
    """The scorer did not make room in time."""


def truth_key(names: StreamNames, txn_id: object) -> str:
    return f"{names.prefix}truth:{txn_id}"


def truth_fields(record: TruthRecord) -> dict[str, str]:
    return {
        "is_fraud": "1" if record.is_fraud else "0",
        "scenario": record.scenario.value,
        "is_twin": "1" if record.is_twin else "0",
        "group_id": record.group_id,
    }


def labelled_events(
    config: GeneratorConfig,
) -> Iterator[tuple[TransactionEvent, TruthRecord | None]]:
    """The injected traffic in event-time order, each event with its truth record or None."""
    traffic = inject(build_population(config), config)
    for event in traffic.events:
        yield event, traffic.truth.get(event.txn_id)


class Publisher:
    def __init__(
        self,
        client: redis.Redis,
        names: StreamNames,
        *,
        truth_ttl_s: int | None = None,
        limit: int = BACKLOG_LIMIT,
        poll_s: float = POLL_S,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if not 0 < limit < MAXLEN_RAW:
            raise ValueError("the backlog limit must be positive and under MAXLEN_RAW")
        self._r = client
        self._names = names
        self._truth_ttl_s = truth_ttl_s  # None: evaluation run, labels never expire
        self._limit = limit
        self._poll_s = poll_s
        self._sleep = sleep
        self._room = 0
        ensure_group(client, names)

    def backlog(self) -> int | None:
        """lag + pending for the scorer group, or None when Redis can't say."""
        for group in self._r.xinfo_groups(self._names.raw):
            name = group["name"]
            if (name.decode() if isinstance(name, bytes) else name) == GROUP:
                if group["lag"] is None:
                    return None
                return int(group["lag"]) + int(group["pending"])
        return None

    def wait_for_room(self, timeout_s: float) -> None:
        waited = 0.0
        while True:
            backlog = self.backlog()
            if backlog is not None and backlog < self._limit:
                self._room = self._limit - backlog
                return
            if waited >= timeout_s:
                raise BackpressureTimeout(
                    f"scorer backlog {backlog if backlog is not None else 'unknown'}, "
                    f"limit {self._limit}"
                )
            self._sleep(self._poll_s)
            waited += self._poll_s

    def publish(
        self,
        event: TransactionEvent,
        truth: TruthRecord | None,
        timeout_s: float = 60.0,
        *,
        extra_fields: Mapping[str, str] | None = None,
        also: Callable[[redis.client.Pipeline], None] | None = None,
    ) -> None:
        """Publish one event, and its truth record if it has one, in one MULTI/EXEC.

        `extra_fields` go on the txn.raw entry next to the payload (the demo's pass number);
        `also` queues more commands into the same transaction (the demo's cursor and daily
        count), so they can't drift from what was published.
        """
        if self._room <= 0:
            self.wait_for_room(timeout_s)
        with self._r.pipeline(transaction=True) as pipe:
            if truth is not None:
                key = truth_key(self._names, event.txn_id)
                pipe.hset(key, mapping=truth_fields(truth))
                if self._truth_ttl_s is not None:
                    pipe.expire(key, self._truth_ttl_s)
            fields = encode_event(event)
            if extra_fields:
                fields.update(extra_fields)
            pipe.xadd(self._names.raw, fields, maxlen=MAXLEN_RAW, approximate=True)
            if also is not None:
                also(pipe)
            pipe.execute()
        self._room -= 1
