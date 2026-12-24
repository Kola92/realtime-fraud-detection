"""Running the producer as a process: publish at a steady rate until told to stop."""

import threading
import time
from collections.abc import Callable, Iterable

from fraudsvc.core.models import TransactionEvent
from fraudsvc.producer.publisher import Publisher
from fraudsvc.producer.truth import TruthRecord


def run_producer(
    publisher: Publisher,
    traffic: Iterable[tuple[TransactionEvent, TruthRecord | None]],
    rate_per_s: float,
    stop: threading.Event,
    clock: Callable[[], float] = time.monotonic,
) -> int:
    """Publish one event every 1 / rate_per_s seconds until the traffic ends or `stop` is set.

    The schedule is fixed, so a slow publish doesn't push every later one back, but after a
    long stall (backpressure, a slow Redis) it doesn't burst to catch up either: at most one
    event goes out at once before the schedule restarts from now.

    Returns how many events it published.
    """
    if rate_per_s <= 0:
        raise ValueError("rate_per_s must be positive")
    interval = 1.0 / rate_per_s
    next_at = clock()
    published = 0
    for event, truth in traffic:
        wait = next_at - clock()
        if wait > 0 and stop.wait(wait):
            break
        if stop.is_set():
            break
        publisher.publish(event, truth)
        published += 1
        next_at = max(next_at + interval, clock())
    return published
