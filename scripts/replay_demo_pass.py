"""Replay one pass of the hosted demo in memory and count what it flags (step 8d, Chat 2's 8c-4
review, section 3).

The demo publishes the same timeline every pass: 300 accounts, seed 44, from day 14 at 08:00 UTC
(fraudsvc.demo.timeline). This builds that timeline, warms the accounts up on the events before
the cutoff exactly as seeding does, then scores every published event with the rules and the
model in artifacts/, the way the stream scorer does: rules flag on a HIGH hit, the model flags
at or above the model card's threshold. It prints the totals for one whole pass, so the
article can put the demo's own flag rate next to the offline 1.37%.

    python scripts/replay_demo_pass.py

No Redis, no network. Fails unless the model file is the one the hosted demo reports.
"""

import argparse
import sys

import numpy as np

from fraudsvc.core.features import FeatureExtractor
from fraudsvc.core.rules import evaluate_rules
from fraudsvc.core.settings import DEFAULT_MODEL_DIR
from fraudsvc.core.state import InMemoryStateStore
from fraudsvc.demo.timeline import DEMO_ACCOUNTS, DEMO_DAYS, DEMO_SEED, build_timeline
from fraudsvc.producer.population import GeneratorConfig
from fraudsvc.scorer.model import anomaly_scores, load_model

# What /api/v1/model on the hosted demo reports (read 25 Dec 2026): the model card's sha256,
# first 12 characters, and its threshold.
HOSTED_VERSION = "41f859989560"
HOSTED_THRESHOLD = "0.573152593859"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--accounts", type=int, default=DEMO_ACCOUNTS)
    args = parser.parse_args()

    forest, card = load_model(DEFAULT_MODEL_DIR)
    version = card.sha256[:12]
    if version != HOSTED_VERSION or f"{card.threshold:.12g}" != HOSTED_THRESHOLD:
        print(f"model {version} at {card.threshold:.12g} is not the hosted one", file=sys.stderr)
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

    total = len(timeline.live)
    flagged = rules | model

    def line(label: str, n: int) -> str:
        return f"{label:<22}{n:>7}  {n / total:7.2%}"

    first, last = timeline.live[0][0].occurred_at, timeline.live[-1][0].occurred_at
    print(f"model {version}, threshold {card.threshold:.12g}")
    print(f"accounts {args.accounts}, seed {DEMO_SEED}; warm-up events {len(timeline.warmup)}")
    print(f"one pass: {first:%Y-%m-%d %H:%M} to {last:%Y-%m-%d %H:%M} UTC")
    print(f"{'scored':<22}{total:>7}")
    print(line("flagged", int(flagged.sum())))
    print(line("  rules only", int((rules & ~model).sum())))
    print(line("  model only", int((model & ~rules).sum())))
    print(line("  both", int((rules & model).sum())))
    return 0


if __name__ == "__main__":
    sys.exit(main())
