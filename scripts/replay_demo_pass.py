"""Replay one pass of the hosted demo in memory and count what it flags (step 8d, the review's 8c-4
review, section 3).

The demo publishes the same timeline every pass: 300 accounts, seed 44, from day 14 at 08:00 UTC
(fraudsvc.demo.timeline). This builds that timeline, warms the accounts up on the events before
the cutoff exactly as seeding does, then scores every published event with the rules and the
model in artifacts/, the way the stream scorer does: rules flag on a HIGH hit, the model flags
at or above the model card's threshold. It prints the totals for one whole pass, so the
article can put the demo's own flag rate next to the offline 1.37% (combined rules and model,
test days 14 Feb to 5 Mar 2026, 6,000 accounts, seed 42; docs/RULES_AND_SCENARIOS.md). It
also prints the test days alone, so the two can be compared over the same simulated days.

    python scripts/replay_demo_pass.py

No Redis, no network. Hashes the model file itself and fails unless it is the one the hosted
demo reports. Two runs print the same bytes.
"""

import argparse
import hashlib
import sys
from collections import Counter
from datetime import datetime

import numpy as np

from fraudsvc.api.reader import WINDOW_EVENTS
from fraudsvc.core.features import FeatureExtractor
from fraudsvc.core.rules import evaluate_rules
from fraudsvc.core.settings import DEFAULT_MODEL_DIR
from fraudsvc.core.state import InMemoryStateStore
from fraudsvc.demo.timeline import DEMO_ACCOUNTS, DEMO_DAYS, DEMO_SEED, build_timeline
from fraudsvc.producer.population import GeneratorConfig
from fraudsvc.scorer.model import MODEL_FILE, anomaly_scores, load_model

# What /api/v1/model on the hosted demo reports (read 25 Dec 2026): the model card's sha256,
# first 12 characters, and its threshold.
HOSTED_VERSION = "41f859989560"
HOSTED_THRESHOLD = "0.573152593859"


# The two readings on my phone, 27 Dec 2026 (the review's check A file): the dashboard's
# simulated clock, and the flagged count its tiles showed for the newest 500 events.
PHONE_READINGS = (("2026-01-23T11:06:00+00:00", 21), ("2026-01-23T11:22:00+00:00", 25))


def file_sha256(path) -> str:
    """The model file's own SHA-256, worked out here from its bytes, not read from the card."""
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--accounts", type=int, default=DEMO_ACCOUNTS)
    parser.add_argument(
        "--at",
        action="append",
        default=[],
        help="also print the window ending at the last event at or before this simulated time "
        "(ISO, e.g. 2026-01-23T11:06:30Z); repeatable",
    )
    args = parser.parse_args()

    sha = file_sha256(DEFAULT_MODEL_DIR / MODEL_FILE)
    if sha[:12] != HOSTED_VERSION:
        print(f"model file {sha[:12]} is not the hosted {HOSTED_VERSION}", file=sys.stderr)
        return 1
    # load_model hashes the same file again and refuses unless the card agrees with it.
    forest, card = load_model(DEFAULT_MODEL_DIR)
    if card.sha256 != sha or f"{card.threshold:.12g}" != HOSTED_THRESHOLD:
        print(
            f"model card {card.sha256[:12]} at {card.threshold:.12g} is not the hosted one",
            file=sys.stderr,
        )
        return 1

    config = GeneratorConfig(n_accounts=args.accounts, days=DEMO_DAYS, seed=DEMO_SEED)
    timeline = build_timeline(config)
    store = InMemoryStateStore()
    for profile in timeline.profiles:
        store.put_profile(profile)
    extractor = FeatureExtractor(store)
    for event in timeline.warmup:
        extractor.process(event)

    vectors, rule_flags = [], []
    for event, _truth in timeline.live:
        vector = extractor.process(event)
        vectors.append(vector)
        rule_flags.append(
            evaluate_rules(event, store.get_profile(event.account_id), vector).flagged
        )
    scores = anomaly_scores(forest, np.asarray(vectors, dtype=np.float64))
    rules = np.asarray(rule_flags)
    model = scores >= card.threshold

    # The evaluation's test split starts here (the model card's test_start, 14 Feb 2026): the
    # offline 1.37% was measured from this day on, over 6,000 accounts and seed 42.
    test_start = datetime.fromisoformat(card.test_start)
    in_test = np.asarray([event.occurred_at >= test_start for event, _ in timeline.live])
    first, last = timeline.live[0][0].occurred_at, timeline.live[-1][0].occurred_at
    print(f"model file sha256 {sha}")
    print(f"threshold {card.threshold:.12g}")
    print(f"accounts {args.accounts}, seed {DEMO_SEED}; warm-up events {len(timeline.warmup)}")
    report(f"one pass: {first:%Y-%m-%d %H:%M} to {last:%Y-%m-%d %H:%M} UTC", rules, model)
    report(
        f"test days only: {test_start:%Y-%m-%d} to {last:%Y-%m-%d %H:%M} UTC",
        rules[in_test],
        model[in_test],
    )
    windows(timeline, rules | model)
    for at in args.at:
        window_at(timeline, rules | model, datetime.fromisoformat(at))
    return 0


def window_at(timeline, flagged: np.ndarray, at: datetime) -> None:
    """The window the API would report if its newest event were the last one at or before `at`.
    Its first and last times can be set against `first_occurred_at` and `last_occurred_at`."""
    times = [event.occurred_at for event, _ in timeline.live]
    last = max(i for i, t in enumerate(times) if t <= at)
    first = last + 1 - WINDOW_EVENTS
    count = int(flagged[first : last + 1].sum())
    print(
        f"window at {at:%Y-%m-%d %H:%M:%S} UTC: {count} of {WINDOW_EVENTS} flagged, events "
        f"{times[first]:%Y-%m-%d %H:%M:%S} to {times[last]:%Y-%m-%d %H:%M:%S} UTC"
    )


def windows(timeline, flagged: np.ndarray) -> None:
    """The dashboard's flag rate is over the newest 500 scored events (the reader's window). Every
    such window in the pass, then the ones ending at the phone's two readings."""
    times = [event.occurred_at for event, _ in timeline.live]
    sums = np.concatenate([[0], np.cumsum(flagged)])
    counts = sums[WINDOW_EVENTS:] - sums[:-WINDOW_EVENTS]  # counts[k]: events k .. k+499
    top = int(np.argmax(counts))
    print(f"every {WINDOW_EVENTS}-event window in the pass ({len(counts)} of them), flagged count")
    print(f"  median {np.median(counts):g} ({np.median(counts) / WINDOW_EVENTS:.2%})")
    p95 = np.percentile(counts, 95, method="lower")
    print(f"  95th percentile {p95:g} ({p95 / WINDOW_EVENTS:.2%})")
    end = times[top + WINDOW_EVENTS - 1]
    print(
        f"  maximum {counts[top]} ({counts[top] / WINDOW_EVENTS:.2%}), first reached by the window"
        f" {times[top]:%Y-%m-%d %H:%M} to {end:%Y-%m-%d %H:%M} UTC"
    )
    print("  flagged events in that window, by what the generator injected:")
    print_mix(timeline, flagged, top)
    print("phone readings against the window ending at the last event at or before that minute")
    for at, phone in PHONE_READINGS:
        cutoff = datetime.fromisoformat(at).replace(second=59)
        last = max(i for i, t in enumerate(times) if t <= cutoff)
        count = int(sums[last + 1] - sums[last + 1 - WINDOW_EVENTS])
        print(f"  {cutoff:%Y-%m-%d %H:%M} UTC: replay {count} of {WINDOW_EVENTS}, phone {phone}")
    print("  flagged events in the replay's window at the last reading:")
    print_mix(timeline, flagged, last + 1 - WINDOW_EVENTS)


def print_mix(timeline, flagged: np.ndarray, start: int) -> None:
    """What the generator injected behind each flagged event of the window starting at start."""
    span = slice(start, start + WINDOW_EVENTS)
    mix = Counter(
        truth.scenario.value if truth is not None else "normal"
        for (_, truth), hit in zip(timeline.live[span], flagged[span], strict=True)
        if hit
    )
    for name, n in sorted(mix.items(), key=lambda kv: (-kv[1], kv[0])):
        print(f"    {name:<20}{n:>4}")


def report(title: str, rules: np.ndarray, model: np.ndarray) -> None:
    total = len(rules)

    def line(label: str, n: int) -> str:
        return f"{label:<22}{n:>7}  {n / total:7.2%}"

    print(title)
    print(f"{'  scored':<22}{total:>7}")
    print(line("  flagged", int((rules | model).sum())))
    print(line("    rules only", int((rules & ~model).sum())))
    print(line("    model only", int((model & ~rules).sum())))
    print(line("    both", int((rules & model).sum())))


if __name__ == "__main__":
    sys.exit(main())
