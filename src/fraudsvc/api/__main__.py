"""`python -m fraudsvc.api`: the API under uvicorn, on FRAUDSVC_HOST and PORT (ADR-016)."""

import sys

import uvicorn

from fraudsvc.api.app import create_app
from fraudsvc.core.settings import Settings, SettingsError

# WebSocket limits from ADR-016 D7, set on the server so no code of ours handles them.
WS_PING_INTERVAL_S = 30.0
WS_PING_TIMEOUT_S = 10.0
WS_MAX_SIZE = 1024


def main() -> int:
    try:
        settings = Settings.from_env()
    except SettingsError as exc:
        print(f"fraudsvc.api: {exc}", file=sys.stderr)
        return 2
    uvicorn.run(
        create_app(settings),
        host=settings.host,
        port=settings.port,
        ws_ping_interval=WS_PING_INTERVAL_S,
        ws_ping_timeout=WS_PING_TIMEOUT_S,
        ws_max_size=WS_MAX_SIZE,
        log_level="info",
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
