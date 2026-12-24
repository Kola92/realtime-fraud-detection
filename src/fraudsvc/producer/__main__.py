"""`python -m fraudsvc.producer`: the producer as its own process, for local runs.

It writes the account profiles, then publishes the seeded traffic at FRAUDSVC_RATE_PER_S. It
refuses to start on a stream that already has entries: replaying the same seed would give
duplicates or out-of-order events. Restarts and the hosted demo's timeline come with step 8a
commit 4.
"""

import signal
import sys
import threading

from fraudsvc.core.redis_state import RedisStateStore
from fraudsvc.core.settings import Settings, SettingsError, redis_client
from fraudsvc.core.streams import StreamNames
from fraudsvc.producer.population import GeneratorConfig, build_population
from fraudsvc.producer.publisher import TRUTH_TTL_S, Publisher, labelled_events
from fraudsvc.producer.runner import run_producer


def main() -> int:
    try:
        settings = Settings.from_env()
    except SettingsError as exc:
        print(f"fraudsvc.producer: {exc}", file=sys.stderr)
        return 2
    names = StreamNames(settings.prefix)
    client = redis_client(settings, "producer")
    if client.exists(names.raw) and client.xlen(names.raw) > 0:
        print(
            f"fraudsvc.producer: {names.raw} already has entries; use a new FRAUDSVC_PREFIX",
            file=sys.stderr,
        )
        return 2
    config = GeneratorConfig(n_accounts=settings.accounts, days=settings.days, seed=settings.seed)
    store = RedisStateStore(client, settings.prefix)
    for hp in build_population(config):
        store.put_profile(hp.profile)
    publisher = Publisher(client, names, truth_ttl_s=TRUTH_TTL_S)
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    count = run_producer(publisher, labelled_events(config), settings.rate_per_s, stop)
    print(f"fraudsvc.producer: published {count} events")
    return 0


if __name__ == "__main__":
    sys.exit(main())
