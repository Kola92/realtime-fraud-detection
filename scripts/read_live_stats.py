"""Read the hosted demo's window counts two ways at the same moment (step 8d, Chat 2's review of
83fa7d5).

1. The dashboard page `/` from Vercel: its cache headers, and the stats the server render put
   inside it (Angular's transfer state, the `ng-state` script).
2. The API's `/api/v1/stats` from Render, asked directly.

If the page's counts are older than the API's while the headers say HIT or STALE, the CDN served
an old page. With `--api-only` it skips the page: three readings 30 s apart give the counts to set
against `replay_demo_pass.py --at`.

    python scripts/read_live_stats.py
    python scripts/read_live_stats.py --api-only --times 3 --every 30

Standard library only. Read-only: two GET requests a reading, to public addresses.
"""

import argparse
import json
import re
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

PAGE_URL = "https://fraudsvc-dashboard.vercel.app/"
API_URL = "https://fraudsvc-api.onrender.com/api/v1/stats"
CACHE_HEADERS = ("x-vercel-cache", "age", "cache-control", "date")
TIMEOUT_S = 90  # Render's free instance can take about a minute to wake
NG_STATE = re.compile(r'<script id="ng-state" type="application/json">(.*?)</script>', re.DOTALL)


def fetch(url: str) -> tuple[dict[str, str], str]:
    request = urllib.request.Request(url, headers={"User-Agent": "fraudsvc-read-live-stats"})
    with urllib.request.urlopen(request, timeout=TIMEOUT_S) as response:
        headers = {k.lower(): v for k, v in response.headers.items()}
        return headers, response.read().decode("utf-8")


def page_stats(html: str) -> dict | None:
    """The stats response the server render handed to the browser, or None if there is none."""
    match = NG_STATE.search(html)
    if match is None:
        return None
    for entry in json.loads(match.group(1)).values():
        if isinstance(entry, dict) and str(entry.get("u", "")).endswith("/api/v1/stats"):
            body = entry.get("b")
            return body if isinstance(body, dict) else None
    return None


def describe(stats: dict | None) -> str:
    if stats is None:
        return "none in the page"
    return (
        f"{stats.get('window_events')} events, {stats.get('flagged')} flagged, "
        f"window {stats.get('first_occurred_at')} to {stats.get('last_occurred_at')}, "
        f"pass {stats.get('pass')}"
    )


def reading(api_only: bool) -> list[str]:
    with ThreadPoolExecutor(max_workers=2) as pool:
        api = pool.submit(fetch, API_URL)
        page = None if api_only else pool.submit(fetch, PAGE_URL)
        lines = []
        if page is not None:
            headers, html = page.result()
            cache = ", ".join(f"{h} {headers.get(h, '-')}" for h in CACHE_HEADERS)
            lines.append(f"  page  {cache}")
            lines.append(f"  page  stats: {describe(page_stats(html))}")
        _, body = api.result()
        lines.append(f"  api   stats: {describe(json.loads(body))}")
    return lines


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--api-only", action="store_true", help="skip the page")
    parser.add_argument("--times", type=int, default=1, help="readings to take")
    parser.add_argument("--every", type=float, default=30.0, help="seconds between readings")
    args = parser.parse_args()
    for n in range(1, args.times + 1):
        if n > 1:
            time.sleep(args.every)
        print(f"reading {n} at {datetime.now(UTC):%Y-%m-%d %H:%M:%S} UTC")
        try:
            lines = reading(args.api_only)
        except OSError as exc:
            print(f"  failed: {exc}", file=sys.stderr)
            return 1
        print("\n".join(lines), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
