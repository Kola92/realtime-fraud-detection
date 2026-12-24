"""`python -m fraudsvc.api`: the API under uvicorn, on FRAUDSVC_HOST and PORT (ADR-016)."""

import sys

import uvicorn

from fraudsvc.api.app import SERVER_OPTIONS, create_app
from fraudsvc.core.settings import Settings, SettingsError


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
        log_level="info",
        **SERVER_OPTIONS,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
