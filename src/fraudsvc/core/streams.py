"""Stream and key names shared by the producer and the scorer (DATA_MODEL section 1, ADR-003).

Label-blind: nothing here knows about truth. The producer writes truth:{txn_id} itself; the
scorer never reads it.

Every name carries a prefix, as the state store's keys do, so tests can share one server.
"""

from dataclasses import dataclass

import redis
from pydantic import ValidationError

from fraudsvc.core.models import TransactionEvent

SCHEMA_VERSION = "1"
GROUP = "scorers"

# Provisional, sized against the 20 MB demo ceiling by the step 7 measurement (ADR-014 D5).
MAXLEN_RAW = 10_000
MAXLEN_SCORED = 2_000
MAXLEN_DEAD = 1_000


class InvalidMessageError(ValueError):
    """A txn.raw entry that is not a valid version-1 TransactionEvent."""


@dataclass(frozen=True)
class StreamNames:
    prefix: str = ""

    @property
    def raw(self) -> str:
        return f"{self.prefix}txn.raw"

    @property
    def scored(self) -> str:
        return f"{self.prefix}txn.scored"

    @property
    def dead(self) -> str:
        return f"{self.prefix}txn.dead"

    @property
    def lease(self) -> str:
        return f"{self.prefix}scorer:lease"

    @property
    def keepalive(self) -> str:
        """Written by the API's /ready, so the free database sees a write (ADR-015 D7)."""
        return f"{self.prefix}api:keepalive"

    @property
    def demo_active(self) -> str:
        """Set by the API while it has viewers; the demo producer publishes only while it exists."""
        return f"{self.prefix}demo:active"

    @property
    def demo_cursor(self) -> str:
        """Index of the next timeline event to publish; set last by seeding (Chat 2, 2A)."""
        return f"{self.prefix}demo:cursor"

    @property
    def demo_pass(self) -> str:
        """Which pass through the timeline this is; incremented at the loop (Chat 2, 3B)."""
        return f"{self.prefix}demo:pass"

    def demo_published(self, day: str) -> str:
        """Events published on a UTC day (YYYYMMDD), for the daily event cap (ADR-015 D3)."""
        return f"{self.prefix}demo:published:{day}"

    def demo_messages(self, day: str) -> str:
        """Messages sent to viewers on a UTC day, for the daily message cap (ADR-015 D3)."""
        return f"{self.prefix}demo:messages:{day}"

    def demo_rest_bytes(self, day: str) -> str:
        """REST response bytes sent on a UTC day, after compression (ADR-015 budget)."""
        return f"{self.prefix}demo:rest_bytes:{day}"

    def dedupe(self, txn_id: object) -> str:
        return f"{self.prefix}dedupe:{txn_id}"

    def fail(self, txn_id: object) -> str:
        return f"{self.prefix}fail:{txn_id}"


def encode_event(event: TransactionEvent) -> dict[str, str]:
    return {"v": SCHEMA_VERSION, "payload": event.model_dump_json()}


def decode_event(fields: dict) -> TransactionEvent:
    text = {_text(k): _text(v) for k, v in fields.items()}
    if text.get("v") != SCHEMA_VERSION:
        raise InvalidMessageError(f"unsupported schema version {text.get('v')!r}")
    try:
        return TransactionEvent.model_validate_json(text.get("payload", ""))
    except ValidationError as exc:
        raise InvalidMessageError(f"payload is not a valid TransactionEvent: {exc}") from exc


def ensure_group(client: redis.Redis, names: StreamNames) -> None:
    """Create the scorer group from the start of txn.raw, so no entry is ever missed."""
    try:
        client.xgroup_create(names.raw, GROUP, id="0", mkstream=True)
    except redis.ResponseError as exc:
        if "BUSYGROUP" not in str(exc):
            raise


def _text(value: bytes | str) -> str:
    return value.decode() if isinstance(value, bytes) else value
