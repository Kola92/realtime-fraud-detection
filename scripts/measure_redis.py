"""Measure what the stream pipeline costs in Redis: commands, memory, connections (ADR-014 D5).

Run against a Redis on this machine (the sandbox's 7.0.15, or the CI service); it refuses any
other host unless --allow-remote is given. Everything is written under a fresh measure:<uuid>:
prefix and deleted at the end. The CONFIG RESETSTAT it uses resets the server's command
counters, so don't run it against a server whose stats matter.

    REDIS_URL=redis://127.0.0.1:6379/0 python scripts/measure_redis.py

Prints a report; the numbers go into ADR-014 Amendment 4.
"""

import argparse
import os
import sys
import time
import uuid
from urllib.parse import urlsplit

import numpy as np
import redis

from fraudsvc.core.redis_state import RedisStateStore
from fraudsvc.core.streams import MAXLEN_DEAD, MAXLEN_RAW, MAXLEN_SCORED, StreamNames
from fraudsvc.evaluation.harness import score_accounts
from fraudsvc.producer.population import GeneratorConfig, build_population
from fraudsvc.producer.publisher import (
    BACKLOG_LIMIT,
    TRUTH_TTL_S,
    Publisher,
    labelled_events,
    truth_key,
)
from fraudsvc.scorer.consumer import DEDUPE_TTL_S, Scorer, ScorerConfig
from fraudsvc.scorer.model import LiveModel, anomaly_scores, choose_threshold, fit_isolation_forest

LOCAL = {"localhost", "127.0.0.1", "::1"}
MB = 1024 * 1024
DEMO_RATE_PER_S = 1.0  # transactions a second in the live demo (ADR-014 D5)
IGNORED = {"config", "info", "client", "memory", "scan", "flushdb", "ping", "dbsize"}


def command_calls(client: redis.Redis) -> dict[str, int]:
    stats = client.info("commandstats")
    return {
        name.removeprefix("cmdstat_").split("|")[0]: entry["calls"]
        for name, entry in stats.items()
        if name.removeprefix("cmdstat_").split("|")[0] not in IGNORED
    }


def total(calls: dict[str, int]) -> int:
    return sum(calls.values())


def usage(client: redis.Redis, keys: list) -> int:
    return sum(client.memory_usage(k, samples=0) or 0 for k in keys)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--accounts", type=int, default=100)
    parser.add_argument("--days", type=int, default=20)
    parser.add_argument("--idle-seconds", type=float, default=60.0)
    parser.add_argument("--allow-remote", action="store_true")
    args = parser.parse_args()

    url = os.environ.get("REDIS_URL", "")
    if not url:
        print("REDIS_URL is not set", file=sys.stderr)
        return 2
    host = urlsplit(url).hostname
    if host not in LOCAL and not args.allow_remote:
        print(f"refusing host {host!r}: pass --allow-remote to measure it", file=sys.stderr)
        return 2

    client = redis.Redis.from_url(url)
    prefix = f"measure:{uuid.uuid4().hex}:"
    names = StreamNames(prefix)
    try:
        return run(client, url, prefix, names, args)
    finally:
        keys = list(client.scan_iter(match=f"{prefix}*", count=1000))
        for start in range(0, len(keys), 500):
            client.delete(*keys[start : start + 500])


def run(client, url, prefix, names, args) -> int:
    server = client.info("server")["redis_version"]
    baseline_memory = client.info("memory")["used_memory"]
    config = GeneratorConfig(n_accounts=args.accounts, days=args.days)

    print(f"Redis {server}; population {config.n_accounts} accounts x {config.days} days")
    train = score_accounts(GeneratorConfig(n_accounts=200, days=20, seed=43))
    forest = fit_isolation_forest(train.features, np.ones(len(train), dtype=bool), seed=43)
    model = LiveModel(forest, choose_threshold(anomaly_scores(forest, train.features)), "measure")

    store = RedisStateStore(client, prefix)
    for hp in build_population(config):
        store.put_profile(hp.profile)
    traffic = list(labelled_events(config))
    n_events = len(traffic)
    labelled = sum(1 for _, t in traffic if t is not None)

    # ---- commands: producer, then scorer, each from a reset counter
    producer_client = redis.Redis.from_url(url, client_name="measure-producer")
    scorer_client = redis.Redis.from_url(url, client_name="measure-scorer")
    if n_events >= MAXLEN_RAW - 1:
        print(f"{n_events:,} events won't fit txn.raw ({MAXLEN_RAW:,}); use fewer accounts or days")
        return 2
    # Everything is published before scoring starts, so the limit is lifted to fit the run; the
    # backpressure itself is tested in tests/test_stream_producer.py.
    publisher = Publisher(producer_client, names, truth_ttl_s=TRUTH_TTL_S, limit=MAXLEN_RAW - 1)
    client.config_resetstat()
    started = time.perf_counter()
    for event, truth in traffic:
        publisher.publish(event, truth)
    producer_s = time.perf_counter() - started
    producer_calls = command_calls(client)

    scorer = Scorer(
        scorer_client, RedisStateStore(scorer_client, prefix), model, names, ScorerConfig()
    )
    scorer.start()
    client.config_resetstat()
    started = time.perf_counter()
    done = 0
    while done < n_events:
        done += scorer.poll_once()
    scorer_s = time.perf_counter() - started
    scorer_calls = command_calls(client)
    connections = [c for c in client.client_list() if c["name"].startswith("measure-")]

    # ---- memory per kind of key
    acct_keys = list(client.scan_iter(match=f"{prefix}acct:*", count=1000))
    state_bytes = usage(client, acct_keys)
    dedupe_keys = list(client.scan_iter(match=f"{prefix}dedupe:*", count=1000))
    truth_keys = [truth_key(names, e.txn_id) for e, t in traffic if t is not None]
    dedupe_each = usage(client, dedupe_keys) / max(len(dedupe_keys), 1)
    truth_each = usage(client, truth_keys) / max(len(truth_keys), 1)
    raw_each = usage(client, [names.raw]) / max(client.xlen(names.raw), 1)
    scored_each = usage(client, [names.scored]) / max(client.xlen(names.scored), 1)

    # ---- streams full at MAXLEN: copies of real entries in separate keys, so the live streams
    # and the scorer group are left as they are
    raw_sample = [f for _, f in client.xrange(names.raw, count=500)]
    scored_sample = [f for _, f in client.xrange(names.scored, count=500)]
    full_raw, full_scored, full_dead = (f"{prefix}full:{k}" for k in ("raw", "scored", "dead"))
    pipe = client.pipeline(transaction=False)
    for i in range(MAXLEN_RAW):
        pipe.xadd(full_raw, raw_sample[i % len(raw_sample)])
    for i in range(MAXLEN_SCORED):
        pipe.xadd(full_scored, scored_sample[i % len(scored_sample)])
    for i in range(MAXLEN_DEAD):
        fields = dict(raw_sample[i % len(raw_sample)])
        fields.update(
            {
                "source_id": "1798000000000-0",
                "source_v": "1",
                "reason": "failed",
                "error": "x" * 500,  # the longest error a dead entry keeps
                "failures": "3",
                "deliveries": "3",
            }
        )
        pipe.xadd(full_dead, fields)
    pipe.execute()
    raw_full = usage(client, [full_raw])
    scored_full = usage(client, [full_scored])
    dead_full = usage(client, [full_dead])

    # ---- idle: the scorer polling an empty stream, at its real timings
    client.config_resetstat()
    started = time.monotonic()
    while time.monotonic() - started < args.idle_seconds:
        scorer.poll_once()
    idle_s = time.monotonic() - started
    idle_calls = command_calls(client)
    scorer.stop()

    accounts = config.n_accounts
    per_account = state_bytes / accounts
    dedupe_demo = dedupe_each * DEMO_RATE_PER_S * DEDUPE_TTL_S
    labelled_share = labelled / n_events
    truth_demo = truth_each * DEMO_RATE_PER_S * TRUTH_TTL_S * labelled_share
    streams_full = raw_full + scored_full + dead_full

    print()
    print("Commands")
    print(f"  events published and scored     {n_events:,} ({labelled:,} labelled)")
    print(f"  producer commands per event     {total(producer_calls) / n_events:.2f}")
    print(f"    by command                    {dict(sorted(producer_calls.items()))}")
    print(f"  scorer commands per event       {total(scorer_calls) / n_events:.2f}")
    print(f"    by command                    {dict(sorted(scorer_calls.items()))}")
    both = (total(producer_calls) + total(scorer_calls)) / n_events
    print(f"  both, per event                 {both:.2f}")
    print(f"  idle scorer, commands a second  {total(idle_calls) / idle_s:.2f} over {idle_s:.0f} s")
    print(f"    by command                    {dict(sorted(idle_calls.items()))}")
    print(f"  scoring time per event          {scorer_s / n_events * 1000:.1f} ms")
    print(f"  publishing time per event       {producer_s / n_events * 1000:.2f} ms")
    print()
    print("Memory (MEMORY USAGE, exact)")
    print(f"  account state, per account      {per_account:,.0f} B")
    print(f"  dedupe key, each                {dedupe_each:,.0f} B")
    print(f"  truth hash, each                {truth_each:,.0f} B")
    print(f"  txn.raw entry, average          {raw_each:,.0f} B")
    print(f"  txn.scored entry, average       {scored_each:,.0f} B")
    print(f"  txn.raw full ({MAXLEN_RAW:,})          {raw_full / MB:.2f} MB")
    print(f"  txn.scored full ({MAXLEN_SCORED:,})        {scored_full / MB:.2f} MB")
    print(f"  txn.dead full ({MAXLEN_DEAD:,})          {dead_full / MB:.2f} MB")
    print(
        f"  dedupe at {DEMO_RATE_PER_S:g}/s, TTL {DEDUPE_TTL_S} s       {dedupe_demo / MB:.2f} MB"
    )
    print(
        f"  truth at {DEMO_RATE_PER_S:g}/s, TTL {TRUTH_TTL_S} s, "
        f"{labelled_share:.1%} labelled   {truth_demo / MB:.2f} MB"
    )
    print(f"  server baseline used_memory     {baseline_memory / MB:.2f} MB")
    for n in (500, 1_000, 2_000, 6_000):
        total_mb = (n * per_account + streams_full + dedupe_demo + truth_demo) / MB
        print(f"  dataset with {n:>5,} accounts      {total_mb:.2f} MB (plus baseline)")
    print()
    print("Connections")
    print(f"  measure clients open            {len(connections)}")
    for c in connections:
        print(f"    {c['name']}")
    print()
    print("Backlog")
    print(
        f"  limit {BACKLOG_LIMIT:,} against MAXLEN {MAXLEN_RAW:,}: margin {MAXLEN_RAW - BACKLOG_LIMIT:,}"
    )
    producer_client.close()
    scorer_client.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
