"""`python -m fraudsvc.demo`: the API, scorer and producer in one process, for the free host
(ADR-015 D1). Reads the same settings as the separate entry points."""

import logging
import sys

import uvicorn

from fraudsvc.api.app import SERVER_OPTIONS
from fraudsvc.core.settings import Settings, SettingsError, redis_client
from fraudsvc.core.streams import StreamNames
from fraudsvc.demo.process import ProcessState, demo_app
from fraudsvc.demo.roles import DemoRoles
from fraudsvc.demo.timeline import build_timeline
from fraudsvc.producer.population import GeneratorConfig
from fraudsvc.scorer.model import LiveModel, load_model


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    try:
        settings = Settings.from_env()
    except SettingsError as exc:
        print(f"fraudsvc.demo: {exc}", file=sys.stderr)
        return 2
    forest, card = load_model(settings.model_dir)
    model = LiveModel(forest, card.threshold, card.sha256[:12])
    config = GeneratorConfig(n_accounts=settings.accounts, days=settings.days, seed=settings.seed)
    roles = DemoRoles(
        redis_client(settings, "scorer"),
        redis_client(settings, "producer"),
        StreamNames(settings.prefix),
        model,
        build_timeline(config),
        rate_per_s=settings.rate_per_s,
        daily_event_cap=settings.daily_event_cap,
    )
    state = ProcessState()
    app = demo_app(settings, roles, state)
    server = uvicorn.Server(
        uvicorn.Config(
            app, host=settings.host, port=settings.port, log_level="info", **SERVER_OPTIONS
        )
    )
    state.server = server
    server.run()
    return state.exit_code


if __name__ == "__main__":
    sys.exit(main())
