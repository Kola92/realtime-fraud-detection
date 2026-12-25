"""The demo's scorer and producer, each in its own thread (Chat 2, addendum 2A and 2B).

The scorer thread waits for the lease, seeds if there is no cursor, then polls; it also runs
the loop when the producer reaches the end of the timeline, because only the lease holder may
write account state. The producer thread starts publishing only after the lease is held and
the state is seeded, publishes only while someone watches (`demo:active`) and under the daily
event cap, and advances the cursor in the same transaction as each publish.
"""

import logging
import threading
import time
from collections.abc import Callable

import redis

from fraudsvc.api.live import COUNTER_TTL_S, utc_day
from fraudsvc.core.redis_state import RedisStateStore
from fraudsvc.core.streams import StreamNames
from fraudsvc.demo.seed import Pacer, seed
from fraudsvc.demo.timeline import Timeline
from fraudsvc.producer.publisher import TRUTH_TTL_S, Publisher
from fraudsvc.scorer.consumer import Scorer, ScorerConfig
from fraudsvc.scorer.lease import LeaseHeldError, LeaseLostError
from fraudsvc.scorer.model import LiveModel

log = logging.getLogger(__name__)

LEASE_RETRY_S = 2.0
IDLE_POLL_S = 5.0  # how often the producer checks demo:active and the cap while it can't publish
ACTIVE_CHECK_S = 5.0  # how often it checks demo:active while publishing
JOIN_TIMEOUT_S = 15.0


class Role(threading.Thread):
    """A daemon thread that keeps the exception that ended it."""

    def __init__(self, name: str, target: Callable[[], None]) -> None:
        super().__init__(name=name, daemon=True)
        self._target_fn = target
        self.error: BaseException | None = None

    def run(self) -> None:
        try:
            self._target_fn()
        except BaseException as exc:
            self.error = exc
            log.exception("%s thread ended with an error", self.name)


class DemoRoles:
    def __init__(
        self,
        scorer_client: redis.Redis,
        producer_client: redis.Redis,
        names: StreamNames,
        model: LiveModel,
        timeline: Timeline,
        *,
        rate_per_s: float,
        daily_event_cap: int,
        today: Callable[[], str] = utc_day,
        scorer_config: ScorerConfig | None = None,
        seed_pacer: Callable[[], Pacer] = Pacer,
        lease_retry_s: float = LEASE_RETRY_S,
        idle_poll_s: float = IDLE_POLL_S,
        active_check_s: float = ACTIVE_CHECK_S,
        after_publish: Callable[[int], None] | None = None,
    ) -> None:
        self._sc = scorer_client
        self._pc = producer_client
        self._names = names
        self._timeline = timeline
        self._rate = rate_per_s
        self._cap = daily_event_cap
        self._today = today
        self._seed_pacer = seed_pacer
        self._lease_retry_s = lease_retry_s
        self._idle_s = idle_poll_s
        self._active_check_s = active_check_s
        self._after_publish = after_publish
        self.scorer = Scorer(
            scorer_client, RedisStateStore(scorer_client, names.prefix), model, names, scorer_config
        )
        self.publisher = Publisher(producer_client, names, truth_ttl_s=TRUTH_TTL_S)
        self.lease_held = threading.Event()
        self.seeded = threading.Event()
        self.loop_requested = threading.Event()
        self.stop_producer = threading.Event()
        self.stop_scorer = threading.Event()
        self.stopping = False
        self.published = 0  # by this process, for logs and tests
        self.scorer_thread = Role("scorer", self._scorer_main)
        self.producer_thread = Role("producer", self._producer_main)
        self.threads = [self.scorer_thread, self.producer_thread]

    # ------------------------------------------------------------ lifecycle

    def start(self) -> None:
        for thread in self.threads:
            thread.start()

    def failure(self) -> BaseException | None:
        """Why a thread ended, if one ended while no shutdown was asked for."""
        if self.stopping:
            return None
        for thread in self.threads:
            if not thread.is_alive():
                return thread.error or RuntimeError(f"{thread.name} thread ended")
        return None

    def stop(self) -> None:
        """SIGTERM order (Chat 2, 2B): the producer, then the scorer, which releases the lease."""
        self.stopping = True
        producer, scorer = self.producer_thread, self.scorer_thread
        self.stop_producer.set()
        if producer.is_alive():
            producer.join(JOIN_TIMEOUT_S)
        self.stop_scorer.set()
        if scorer.is_alive():
            scorer.join(JOIN_TIMEOUT_S)

    # ------------------------------------------------------------ the scorer thread

    def _scorer_main(self) -> None:
        while True:
            if self.stop_scorer.is_set():
                return
            try:
                self.scorer.start()
                break
            except LeaseHeldError:
                # A deploy starts the new instance while the old one still runs (Chat 2, 2B).
                self.stop_scorer.wait(self._lease_retry_s)
        self.lease_held.set()
        try:
            cursor = self._sc.get(self._names.demo_cursor)
            if cursor is None:
                self._seed()
            else:
                # The restart path in the logs (8c-4 review, item 2): no seeding, no keys cleared.
                demo_pass = self._sc.get(self._names.demo_pass)
                log.info(
                    "resuming at cursor %s, pass %s: state kept, no seeding",
                    int(cursor),
                    int(demo_pass or 1),
                )
            self.seeded.set()
            while not self.stop_scorer.is_set():
                if self.loop_requested.is_set():
                    self._loop()
                    self.loop_requested.clear()
                    self.seeded.set()
                    continue
                self.scorer.poll_once()
        finally:
            self.scorer.stop()

    def _seed(self) -> None:
        t = self._timeline
        seed(
            self._sc,
            self._names,
            self.scorer.lease,
            t.profiles,
            t.warmup,
            self._seed_pacer(),
            self.scorer.renew_if_due,
        )

    def _loop(self) -> None:
        """End of the timeline: in one fenced transaction delete the cursor and start the next
        pass, then seed again (seeding clears acct, dedupe and fail keys first)."""
        names, lease = self._names, self.scorer.lease
        with self._sc.pipeline(transaction=True) as pipe:
            pipe.watch(lease.key)
            if not lease.holds(pipe.get(lease.key)):
                raise LeaseLostError(f"{lease.key} is no longer held; the loop stopped")
            pipe.multi()
            pipe.delete(names.demo_cursor)
            pipe.incr(names.demo_pass)
            _, new_pass = pipe.execute()
        log.info("end of the timeline: pass %s begins", new_pass)
        self._seed()

    # ------------------------------------------------------------ the producer thread

    def _producer_main(self) -> None:
        names, live = self._names, self._timeline.live
        interval = 1.0 / self._rate
        while not self.stop_producer.is_set():
            if not self.seeded.wait(timeout=0.2):
                continue
            cursor = int(self._pc.get(names.demo_cursor) or 0)
            pass_number = int(self._pc.get(names.demo_pass) or 1)
            day, published_today = "", 0
            next_at = time.monotonic()
            active_until = 0.0  # demo:active was seen until this time; checked every 5 s
            while not self.stop_producer.is_set() and self.seeded.is_set():
                if cursor >= len(live):
                    self._finish_pass()
                    break
                if time.monotonic() >= active_until:
                    if not self._pc.exists(names.demo_active):
                        self.stop_producer.wait(self._idle_s)
                        next_at = time.monotonic()
                        continue
                    active_until = time.monotonic() + self._active_check_s
                if self._today() != day:
                    day = self._today()
                    published_today = int(self._pc.get(names.demo_published(day)) or 0)
                if published_today >= self._cap:
                    self.stop_producer.wait(self._idle_s)
                    continue
                wait = next_at - time.monotonic()
                if wait > 0 and self.stop_producer.wait(wait):
                    break
                self._publish(cursor, pass_number, day)
                if self._after_publish is not None:
                    self._after_publish(cursor)
                cursor += 1
                published_today += 1
                self.published += 1
                next_at = max(next_at + interval, time.monotonic())

    def _publish(self, cursor: int, pass_number: int, day: str) -> None:
        names = self._names
        event, truth = self._timeline.live[cursor]
        published_key = names.demo_published(day)

        def also(pipe: redis.client.Pipeline) -> None:
            pipe.set(names.demo_cursor, cursor + 1)
            pipe.incr(published_key)
            pipe.expire(published_key, COUNTER_TTL_S)

        self.publisher.publish(event, truth, extra_fields={"pass": str(pass_number)}, also=also)

    def _finish_pass(self) -> None:
        """Wait for the scorer to finish every published event, then ask it to loop."""
        while not self.stop_producer.is_set():
            backlog = self.publisher.backlog()
            if backlog == 0:
                self.seeded.clear()
                self.loop_requested.set()
                return
            self.stop_producer.wait(self._idle_s)
