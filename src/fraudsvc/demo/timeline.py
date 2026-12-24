"""The demo's timeline: 300 accounts, 60 days, seed 44, published from day 14 (Chat 2, 2A).

Days 0 to 13 only warm the accounts up: they are replayed into the seeded state and never
published, so the first visitor sees accounts with history and no cold-start false alarms.
Seed 42 trains the model and seed 43 is kept for rules-v2, so the demo uses 44.
"""

from dataclasses import dataclass
from datetime import timedelta

from fraudsvc.core.models import AccountProfile, TransactionEvent
from fraudsvc.producer.population import GeneratorConfig, build_population
from fraudsvc.producer.publisher import labelled_events
from fraudsvc.producer.truth import TruthRecord

DEMO_SEED = 44
DEMO_ACCOUNTS = 300
DEMO_DAYS = 60
START_DAY = 14


@dataclass(frozen=True)
class Timeline:
    profiles: list[AccountProfile]
    warmup: list[TransactionEvent]
    live: list[tuple[TransactionEvent, TruthRecord | None]]


def build_timeline(config: GeneratorConfig, start_day: int = START_DAY) -> Timeline:
    """The same lists every time for the same config, so a restart can skip to the cursor."""
    cutoff = config.start + timedelta(days=start_day)
    profiles = [hp.profile for hp in build_population(config)]
    warmup, live = [], []
    for event, truth in labelled_events(config):
        if event.occurred_at < cutoff:
            warmup.append(event)
        else:
            live.append((event, truth))
    return Timeline(profiles, warmup, live)
