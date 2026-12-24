"""Measure what the hosted demo costs (step 8a commit 5, ADR-014 Amendment 6, ADR-015 budget).

Runs the real demo pieces against a Redis on this machine (it refuses any other host) and
prints:
- seeding: commands, network bytes, time;
- idle, nobody watching: commands and bytes a second;
- per published event (producer and scorer, the demo path): commands, and bytes in each
  direction;
- the API alone with 10 WebSocket viewers and REST polling: Redis commands and bytes a second,
  WebSocket bytes per message and per snapshot, and each REST response's size gzipped and not;
- the monthly totals at the ADR-015 caps, per provider, and the maximum event rate the Redis
  tier allows.

    REDIS_URL=redis://127.0.0.1:6379/0 python scripts/measure_demo.py

It uses CONFIG RESETSTAT and reads INFO stats, so don't run it against a server whose stats
matter. Everything goes under a fresh measure:<uuid>: prefix, deleted at the end.

Bytes are what Redis counts at its socket (`total_net_input_bytes` is what the clients sent,
which on the host is outbound traffic; `total_net_output_bytes` is what Redis sent back).
TLS and TCP overhead are not included; neither is HTTP framing on the WebSocket.
"""

import argparse
import json
import os
import sys
import threading
import time
import urllib.request
import uuid
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlsplit

import numpy as np
import redis
import uvicorn
from websockets.sync.client import connect

from fraudsvc.api.app import SERVER_OPTIONS, create_app
from fraudsvc.api.live import SNAPSHOT_EVENTS
from fraudsvc.api.reader import WINDOW_ALERTS
from fraudsvc.core.settings import (
    DAILY_EVENT_CAP,
    DAILY_MESSAGE_CAP,
    DAILY_REST_BYTES,
    DEFAULT_MODEL_DIR,
    Settings,
)
from fraudsvc.core.streams import StreamNames
from fraudsvc.demo.roles import DemoRoles
from fraudsvc.demo.timeline import build_timeline
from fraudsvc.evaluation.harness import score_accounts
from fraudsvc.producer.population import GeneratorConfig
from fraudsvc.scorer.consumer import ScorerConfig
from fraudsvc.scorer.model import (
    LiveModel,
    anomaly_scores,
    choose_threshold,
    fit_isolation_forest,
    load_model,
)

LOCAL = {"localhost", "127.0.0.1", "::1"}
ORIGIN = "http://measure.local"
IGNORED = {"config", "info", "client", "memory", "scan", "flushdb", "ping", "dbsize", "monitor"}
OPS_CEILING = 60  # ADR-014 D5: at most 60 of the free tier's 100 ops/sec
DAYS = 30
GB = 1e9
CPU_SHARE = 0.1  # Render free: 0.1 CPU


def calls(client: redis.Redis) -> int:
    return sum(
        entry["calls"]
        for name, entry in client.info("commandstats").items()
        if name.removeprefix("cmdstat_").split("|")[0] not in IGNORED
    )


def net(client: redis.Redis) -> tuple[int, int]:
    stats = client.info("stats")
    return stats["total_net_input_bytes"], stats["total_net_output_bytes"]


class Window:
    """Commands and bytes between start() and stop()."""

    def __init__(self, client: redis.Redis) -> None:
        self.client = client

    def start(self) -> None:
        self.client.config_resetstat()
        self.t0 = time.monotonic()
        self.in0, self.out0 = net(self.client)

    def stop(self) -> None:
        self.seconds = time.monotonic() - self.t0
        self.commands = calls(self.client)
        in1, out1 = net(self.client)
        self.bytes_in, self.bytes_out = in1 - self.in0, out1 - self.out0


def load_or_train(model_dir: Path | None) -> LiveModel:
    if model_dir is not None:
        forest, card = load_model(model_dir)
        return LiveModel(forest, card.threshold, card.sha256[:12])
    train = score_accounts(GeneratorConfig(n_accounts=200, days=20, seed=43))
    forest = fit_isolation_forest(train.features, np.ones(len(train), dtype=bool), seed=43)
    return LiveModel(forest, choose_threshold(anomaly_scores(forest, train.features)), "measure")


def wait_for(predicate, timeout: float) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise TimeoutError("measurement condition not met")
        time.sleep(0.05)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--model-dir", type=Path, default=None)
    parser.add_argument("--events", type=int, default=300)
    parser.add_argument("--idle-seconds", type=float, default=30.0)
    parser.add_argument("--api-seconds", type=float, default=30.0)
    parser.add_argument("--viewers", type=int, default=10)
    args = parser.parse_args()

    url = os.environ.get("REDIS_URL", "")
    if not url or urlsplit(url).hostname not in LOCAL:
        print("REDIS_URL must point at a Redis on this machine", file=sys.stderr)
        return 2
    client = redis.Redis.from_url(url)
    prefix = f"measure:{uuid.uuid4().hex}:"
    try:
        return run(client, url, prefix, args)
    finally:
        keys = list(client.scan_iter(match=f"{prefix}*", count=1000))
        for start in range(0, len(keys), 500):
            client.delete(*keys[start : start + 500])


def run(client: redis.Redis, url: str, prefix: str, args) -> int:
    names = StreamNames(prefix)
    model = load_or_train(args.model_dir)
    config = GeneratorConfig(n_accounts=300, days=60, seed=44)
    timeline = build_timeline(config)
    print(
        f"Redis {client.info('server')['redis_version']}; model {model.version}; demo timeline "
        f"{len(timeline.profiles)} accounts, {len(timeline.warmup):,} warm-up and "
        f"{len(timeline.live):,} live events"
    )
    window = Window(client)
    roles = DemoRoles(
        redis.Redis.from_url(url, client_name="fraudsvc-scorer"),
        redis.Redis.from_url(url, client_name="fraudsvc-producer"),
        names,
        model,
        timeline,
        rate_per_s=10.0,
        daily_event_cap=DAILY_EVENT_CAP,
        scorer_config=ScorerConfig(),
    )

    # ---- seeding, with the real 60-a-second pacing
    window.start()
    roles.start()
    wait_for(roles.seeded.is_set, timeout=300)
    window.stop()
    seed = window
    print("\nSeeding")
    print(
        f"  commands {seed.commands:,}, {seed.seconds:.1f} s, {seed.commands / seed.seconds:.1f} a s"
    )
    print(
        f"  bytes to Redis {seed.bytes_in / 1e6:.2f} MB, from Redis {seed.bytes_out / 1e6:.2f} MB"
    )

    # ---- idle, nobody watching: the scorer polls, the producer checks demo:active
    idle = Window(client)
    idle.start()
    time.sleep(args.idle_seconds)
    idle.stop()
    idle_cmd_s = idle.commands / idle.seconds
    idle_in_s, idle_out_s = idle.bytes_in / idle.seconds, idle.bytes_out / idle.seconds
    print("\nIdle, nobody watching")
    print(
        f"  {idle_cmd_s:.2f} commands a s; {idle_in_s:.0f} B/s to Redis, {idle_out_s:.0f} B/s back"
    )

    # ---- per event, the demo path (10 a second, minus the idle baseline)
    client.set(names.demo_active, "1", ex=3600)
    start_count = roles.published
    live = Window(client)
    live.start()
    wait_for(lambda: roles.published - start_count >= args.events, timeout=600)
    wait_for(lambda: roles.publisher.backlog() == 0, timeout=120)
    live.stop()
    n = roles.published - start_count
    per_cmd = (live.commands - idle_cmd_s * live.seconds) / n
    per_in = (live.bytes_in - idle_in_s * live.seconds) / n
    per_out = (live.bytes_out - idle_out_s * live.seconds) / n
    print(f"\nPer published event ({n} events, demo producer and scorer)")
    print(f"  {per_cmd:.2f} commands; {per_in:.0f} B to Redis, {per_out:.0f} B back")
    latencies = [
        json.loads(f[b"payload"])["score_latency_ms"] for _, f in client.xrange(names.scored)
    ][-n:]
    mean_ms = sum(latencies) / len(latencies)
    print(
        f"  scoring time {mean_ms:.1f} ms mean here; about {mean_ms / CPU_SHARE:.0f} ms at "
        f"{CPU_SHARE} CPU, so at most about {1000 * CPU_SHARE / mean_ms:.0f} events a s by CPU"
    )
    roles.stop()

    # ---- the API alone: 10 viewers, REST polling, events added at 1 a second
    api = measure_api(client, url, names, args)

    # ---- monthly totals at the caps
    events_month = DAILY_EVENT_CAP * DAYS
    awake_s = DAYS * 24 * 3600  # the worst case: awake all month
    # By the second for what runs while awake; by the event, at the cap, for what each event adds.
    render_redis = (per_in + api["event_in"]) * events_month + (idle_in_s + api["in_s"]) * awake_s
    redis_cloud = (per_in + per_out + api["event_in"] + api["event_out"]) * events_month + (
        idle_in_s + idle_out_s + api["in_s"] + api["out_s"]
    ) * awake_s
    ws = api["ws_bytes_per_msg"] * DAILY_MESSAGE_CAP * DAYS
    rest = DAILY_REST_BYTES * DAYS
    print(f"\nA month at the caps ({DAILY_EVENT_CAP:,} events and {DAILY_MESSAGE_CAP:,} viewer")
    print("messages a day, REST budget used in full, awake all month)")
    print(f"  Render outbound: Redis {render_redis / GB:.2f} GB + WebSocket {ws / GB:.2f} GB")
    print(f"    + REST {rest / GB:.2f} GB = {(render_redis + ws + rest) / GB:.2f} GB of 5")
    print(f"  Redis Cloud network: {redis_cloud / GB:.2f} GB of 5")

    ops_left = OPS_CEILING - idle_cmd_s - api["cmd_s"]
    print("\nMaximum event rate")
    print(
        f"  Redis: ({OPS_CEILING} - idle {idle_cmd_s:.2f} - API {api['cmd_s']:.2f}) / "
        f"{per_cmd:.2f} = {ops_left / per_cmd:.2f} events a s"
    )
    return 0


def measure_api(client: redis.Redis, url: str, names: StreamNames, args) -> dict:
    from fraudsvc.core.models import ScoredEvent
    from fraudsvc.scorer.consumer import scored_payload

    sample = [scored_payload(f) for _, f in client.xrange(names.scored, count=50)]

    def add_one(i: int) -> None:
        payload = ScoredEvent.model_validate(sample[i % len(sample)]).model_dump_json()
        client.xadd(names.scored, {"v": "1", "pass": "1", "payload": payload})

    # What one of this script's XADDs costs on its own, measured before the API
    # starts, so the reader's receiving each event stays in the API's numbers.
    probe = Window(client)
    probe.start()
    for i in range(20):
        add_one(i)
    probe.stop()
    xadd_in, xadd_out = probe.bytes_in / 20, probe.bytes_out / 20
    time.sleep(1.0)
    settings = replace(
        Settings(redis_url=url, prefix=names.prefix, model_dir=args.model_dir or DEFAULT_MODEL_DIR),
        allowed_origins=(ORIGIN,),
    )
    app = create_app(settings)
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning", **SERVER_OPTIONS)
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    wait_for(lambda: server.started, timeout=10)
    port = server.servers[0].sockets[0].getsockname()[1]
    base = f"http://127.0.0.1:{port}"

    received: list[int] = []
    snapshots: list[int] = []
    stop = threading.Event()

    def viewer() -> None:
        with connect(f"ws://127.0.0.1:{port}/ws/events", origin=ORIGIN) as ws:
            snapshots.append(len(ws.recv(timeout=10)))
            while not stop.is_set():
                try:
                    received.append(len(ws.recv(timeout=1)))
                except TimeoutError:
                    ws.send('{"type":"hb"}')

    viewers = [threading.Thread(target=viewer, daemon=True) for _ in range(args.viewers)]
    for v in viewers:
        v.start()
    wait_for(lambda: len(snapshots) == args.viewers, timeout=20)

    # The API with viewers but no events: what it costs by the second, awake or not.
    quiet = Window(client)
    quiet.start()
    time.sleep(args.api_seconds / 2)
    quiet.stop()
    base_in_s, base_out_s = quiet.bytes_in / quiet.seconds, quiet.bytes_out / quiet.seconds

    window = Window(client)
    window.start()
    added = 0
    started = time.monotonic()
    while time.monotonic() - started < args.api_seconds:
        add_one(added)
        added += 1
        time.sleep(1.0)
    window.stop()
    stop.set()
    for v in viewers:
        v.join(5)

    def size(path: str) -> tuple[int, int]:
        plain = urllib.request.urlopen(base + path, timeout=10).read()
        request = urllib.request.Request(base + path, headers={"Accept-Encoding": "gzip"})
        zipped = urllib.request.urlopen(request, timeout=10).read()
        if zipped[:2] != b"\x1f\x8b":  # under the 500-byte minimum: sent plain
            return len(plain), len(plain)
        return len(plain), len(zipped)

    paths = [
        "/api/v1/alerts?limit=50",
        "/api/v1/alerts?limit=200",
        "/api/v1/stats",
        "/api/v1/model",
        "/openapi.json",
        "/docs",
        "/health",
        "/ready",
    ]
    alerts_held = len(app.state.reader.alerts)
    sizes = {p: size(p) for p in paths}

    # The run above leaves few alerts, so ?limit=200 can't show its real size. Fill the window
    # with 200 distinct scored events from this run (real alerts first, the rest marked flagged)
    # and measure the alerts paths again.
    scored = [scored_payload(f) for _, f in client.xrange(names.scored)]
    scored.sort(key=lambda p: not p["flagged"])
    real_alerts = sum(1 for p in scored[:WINDOW_ALERTS] if p["flagged"])
    for payload in scored[:WINDOW_ALERTS]:
        event = ScoredEvent.model_validate({**payload, "flagged": True}).model_dump_json()
        client.xadd(names.scored, {"v": "1", "pass": "1", "payload": event})
    wait_for(lambda: len(app.state.reader.alerts) == WINDOW_ALERTS, timeout=20)
    full = {p: size(p) for p in paths[:2]}
    server.should_exit = True
    thread.join(10)

    # One XADD a second came from this script, not the API: take it out.
    api_cmd_s = (window.commands - added) / window.seconds
    api_in_s = (window.bytes_in - added * xadd_in) / window.seconds
    api_out_s = (window.bytes_out - added * xadd_out) / window.seconds
    # What each event adds on top of the quiet cost: mostly the reader receiving it.
    event_in = (api_in_s - base_in_s) * window.seconds / added
    event_out = (api_out_s - base_out_s) * window.seconds / added
    ws_msg = sum(received) / max(len(received), 1)
    print(f"\nAPI alone, {args.viewers} viewers, 1 event a second for {window.seconds:.0f} s")
    print(
        f"  Redis: {api_cmd_s:.2f} commands a s; about {api_in_s:.0f} B/s to Redis, "
        f"{api_out_s:.0f} B/s back"
    )
    print(
        f"  of which quiet (viewers, no events): {base_in_s:.0f} B/s to Redis, {base_out_s:.0f} B/s"
        f" back; each event adds {event_in:.0f} B to Redis, {event_out:.0f} B back (the reader)"
    )
    print(
        f"  WebSocket: {ws_msg:.0f} B per event message, {sum(snapshots) / len(snapshots):,.0f} B "
        f"per snapshot of {SNAPSHOT_EVENTS}"
    )
    print(f"  REST, bytes plain / gzipped ({alerts_held} alerts held):")
    for path, (plain, zipped) in sizes.items():
        print(f"    {path:<28} {plain:>8,} / {zipped:>7,}")
    print(f"  With the alerts window full ({WINDOW_ALERTS}, {real_alerts} of them real alerts):")
    for path, (plain, zipped) in full.items():
        print(f"    {path:<28} {plain:>8,} / {zipped:>7,}")
    return {
        "cmd_s": api_cmd_s,
        "in_s": base_in_s,
        "out_s": base_out_s,
        "event_in": event_in,
        "event_out": event_out,
        "ws_bytes_per_msg": ws_msg,
    }


if __name__ == "__main__":
    sys.exit(main())
