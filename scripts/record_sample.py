"""Record the sample-data view's events from the real demo (step 8c-2).

Starts `python -m fraudsvc.demo` against a Redis on this machine (the demo refuses any other
host by default), under a fresh key prefix, watches its WebSocket like a browser would, and
writes the first N scored events and the model card to web/src/app/sample/sample-data.ts. The
prefix's keys are deleted at the end. The events are the demo's own, scored by its own scorer:
nothing is made up or edited.

    REDIS_URL=redis://127.0.0.1:6379/0 python scripts/record_sample.py [--events 1000]

Then run `npx prettier --check src` in web/ (the data file is in .prettierignore) and the web
tests, which check the recording against the API's offline metrics.
"""

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.request
import uuid
from datetime import UTC, datetime
from pathlib import Path

import redis
from websockets.sync.client import connect

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "web" / "src" / "app" / "sample" / "sample-data.ts"
ORIGIN = "http://localhost:4000"
PORT = 8017
RATE_PER_S = 1.5  # the live demo's own maximum, so scored_at spacing looks like the real thing

HEADER = """// Recorded from the local demo on {date} with scripts/record_sample.py (seed 44, 300 accounts,
// {rate} events a second, starting at the demo's 08:00 UTC start): {count} real scored events and
// the model card, for the sample-data view (step 8c-2). Record again rather than editing by hand.
import {{ FeedEvent, ModelInfo }} from '../services/models';

"""


def wait_ready(base: str, proc: subprocess.Popen, timeout_s: float = 300) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise SystemExit(f"record_sample: the demo exited with {proc.returncode}")
        try:
            with urllib.request.urlopen(f"{base}/ready", timeout=5) as res:
                if res.status == 200:
                    return
        except OSError:
            pass
        time.sleep(1)
    raise SystemExit("record_sample: the demo wasn't ready in time")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--events", type=int, default=1000)
    args = parser.parse_args()

    url = os.environ.get("REDIS_URL")
    if not url:
        print("record_sample: set REDIS_URL to a Redis on this machine", file=sys.stderr)
        return 2
    prefix = f"sample:{uuid.uuid4().hex[:8]}:"
    env = {
        **os.environ,
        "FRAUDSVC_PREFIX": prefix,
        "FRAUDSVC_HOST": "127.0.0.1",
        "PORT": str(PORT),
        "FRAUDSVC_RATE_PER_S": str(RATE_PER_S),
        "FRAUDSVC_ALLOWED_ORIGINS": ORIGIN,
    }
    env.pop("FRAUDSVC_ALLOW_REMOTE_REDIS", None)
    base = f"http://127.0.0.1:{PORT}"
    proc = subprocess.Popen([sys.executable, "-m", "fraudsvc.demo"], env=env, cwd=ROOT)
    events: list[dict] = []
    try:
        wait_ready(base, proc)
        with urllib.request.urlopen(f"{base}/api/v1/model", timeout=10) as res:
            model = json.load(res)
        with connect(f"ws://127.0.0.1:{PORT}/ws/events", origin=ORIGIN, open_timeout=60) as ws:
            last_hb = time.monotonic()
            # Seeding runs first (about 45 s here) and the producer starts after it.
            deadline = time.monotonic() + 300 + 3 * args.events / RATE_PER_S
            while len(events) < args.events:
                if time.monotonic() > deadline:
                    raise SystemExit(f"record_sample: only {len(events)} events in time")
                if time.monotonic() - last_hb > 50:
                    ws.send('{"type":"hb"}')
                    last_hb = time.monotonic()
                try:
                    message = json.loads(ws.recv(timeout=10))
                except TimeoutError:
                    continue
                if message.get("type") == "snapshot":
                    if message["events"]:
                        raise SystemExit(
                            "record_sample: the demo wasn't fresh (snapshot not empty)"
                        )
                elif message.get("type") == "event":
                    events.append({"id": message["id"], "event": message["event"]})
                elif message.get("type") == "limit":
                    raise SystemExit("record_sample: hit the daily cap before enough events")
                if len(events) % 100 == 0 and events:
                    print(f"record_sample: {len(events)} events", flush=True)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=60)
        except subprocess.TimeoutExpired:
            proc.kill()
        client = redis.Redis.from_url(url)
        keys = list(client.scan_iter(f"{prefix}*", count=500))
        for start in range(0, len(keys), 500):
            client.delete(*keys[start : start + 500])

    ids = [e["event"]["txn_id"] for e in events]
    if len(set(ids)) != len(ids):
        raise SystemExit("record_sample: a transaction came twice; not writing the file")
    text = HEADER.format(
        date=datetime.now(UTC).strftime("%d %b %Y"), rate=RATE_PER_S, count=len(events)
    )
    text += f"export const SAMPLE_EVENTS: FeedEvent[] = {json.dumps(events, separators=(',', ':'))};\n\n"
    text += f"export const SAMPLE_MODEL: ModelInfo = {json.dumps(model, separators=(',', ':'))};\n"
    OUT.write_text(text, encoding="utf-8")
    flagged = sum(e["event"]["flagged"] for e in events)
    first, last = events[0]["event"]["occurred_at"], events[-1]["event"]["occurred_at"]
    print(f"record_sample: wrote {len(events)} events ({flagged} flagged), {first} to {last}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
