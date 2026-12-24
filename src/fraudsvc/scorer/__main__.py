"""`python -m fraudsvc.scorer`: the stream scorer as its own process (ADR-014 Amendment 2)."""

import logging
import signal
import sys
import threading

from fraudsvc.core.redis_state import RedisStateStore
from fraudsvc.core.settings import Settings, SettingsError, redis_client
from fraudsvc.core.streams import StreamNames
from fraudsvc.scorer.consumer import Scorer
from fraudsvc.scorer.model import LiveModel, load_model
from fraudsvc.scorer.runner import run_scorer


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    try:
        settings = Settings.from_env()
    except SettingsError as exc:
        print(f"fraudsvc.scorer: {exc}", file=sys.stderr)
        return 2
    forest, card = load_model(settings.model_dir)
    model = LiveModel(forest, card.threshold, card.sha256[:12])
    client = redis_client(settings, "scorer")
    scorer = Scorer(
        client, RedisStateStore(client, settings.prefix), model, StreamNames(settings.prefix)
    )
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    run_scorer(scorer, stop)
    return 0


if __name__ == "__main__":
    sys.exit(main())
