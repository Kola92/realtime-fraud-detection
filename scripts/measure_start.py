"""What the demo's first visitor sees, for a given start hour (step 8c-2).

Builds the demo timeline (seed 44, 300 accounts), replays the warm-up into an in-memory state
store, then scores the first published events exactly as the scorer does (features, rules, the
trained model) and prints, for the first simulated hour and for the first 1,000 events: how many
events, how many flagged and why, and which rules fired.

    python scripts/measure_start.py --hour 0    # the old start, day 14 at 00:00 UTC
    python scripts/measure_start.py --hour 8    # the new start, day 14 at 08:00 UTC
"""

import argparse
from collections import Counter
from datetime import timedelta

import numpy as np

from fraudsvc.core.features import FeatureExtractor
from fraudsvc.core.rules import Severity, evaluate_rules
from fraudsvc.core.settings import DEFAULT_MODEL_DIR
from fraudsvc.core.state import InMemoryStateStore
from fraudsvc.demo.timeline import DEMO_ACCOUNTS, DEMO_DAYS, DEMO_SEED, START_DAY, build_timeline
from fraudsvc.producer.population import GeneratorConfig
from fraudsvc.scorer.model import anomaly_scores, load_model

FIRST_EVENTS = 1000


def summarize(label: str, rows: list[dict]) -> None:
    flagged = [r for r in rows if r["rule"] or r["model"]]
    rules = Counter(code for r in rows for code in r["high"])
    span = f"{rows[0]['at']:%H:%M} to {rows[-1]['at']:%H:%M} UTC" if rows else "none"
    print(f"{label}: {len(rows)} events, {span}")
    if not rows:
        return
    print(
        f"  flagged {len(flagged)} ({len(flagged) / len(rows):.2%}): "
        f"rules {sum(r['rule'] for r in rows)}, model {sum(r['model'] for r in rows)}, "
        f"both {sum(r['rule'] and r['model'] for r in rows)}"
    )
    print(f"  HIGH rule hits: {dict(sorted(rules.items())) or 'none'}")
    first = next((i for i, r in enumerate(rows) if r["rule"] or r["model"]), None)
    if first is not None:
        print(f"  first flagged: event {first + 1}, at {rows[first]['at']:%H:%M} UTC")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--hour", type=int, required=True, help="start hour on day 14, UTC")
    parser.add_argument("--events", type=int, default=FIRST_EVENTS, help="how many to score")
    args = parser.parse_args()

    config = GeneratorConfig(n_accounts=DEMO_ACCOUNTS, days=DEMO_DAYS, seed=DEMO_SEED)
    timeline = build_timeline(config, start_hour=args.hour)
    store = InMemoryStateStore()
    for profile in timeline.profiles:
        store.put_profile(profile)
    profiles = {p.account_id: p for p in timeline.profiles}
    extractor = FeatureExtractor(store)
    for event in timeline.warmup:
        extractor.process(event)

    start = config.start + timedelta(days=START_DAY, hours=args.hour)
    first_hour_end = start + timedelta(hours=1)
    rows, vectors = [], []
    for event, _truth in timeline.live:
        if len(rows) >= args.events and event.occurred_at >= first_hour_end:
            break
        vector = extractor.process(event)
        verdict = evaluate_rules(event, profiles[event.account_id], vector)
        high = [h.code for h in verdict.hits if h.severity is Severity.HIGH]
        rows.append({"at": event.occurred_at, "rule": verdict.flagged, "high": high})
        vectors.append(vector)

    forest, card = load_model(DEFAULT_MODEL_DIR)
    scores = anomaly_scores(forest, np.asarray(vectors, dtype=np.float64))
    for row, score in zip(rows, scores, strict=True):
        row["model"] = bool(score >= card.threshold)

    print(
        f"Start: day {START_DAY} at {args.hour:02d}:00 UTC ({start:%Y-%m-%d %H:%M}), "
        f"{len(timeline.warmup)} warm-up events, {len(timeline.live)} published"
    )
    summarize("First simulated hour", [r for r in rows if r["at"] < first_hour_end])
    summarize(f"First {args.events} events", rows[: args.events])


if __name__ == "__main__":
    main()
