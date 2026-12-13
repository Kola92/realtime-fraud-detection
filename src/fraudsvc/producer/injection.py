"""Fraud and legitimate-twin injection on top of normal traffic (ADR-012).

Scheduling (D1): each account draws at most one scenario from its own injection stream,
SeedSequence([seed, INJECTION_TAG]).spawn(n_accounts), so account i depends only on (seed, i)
and adding accounts never reshuffles who gets fraud. Labels go to a separate TruthStore (D2);
the events handed to the scorer carry none.
"""

import heapq
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import timedelta
from types import MappingProxyType

import numpy as np

from fraudsvc.core.models import TransactionEvent
from fraudsvc.producer.population import GeneratorConfig, HiddenProfile
from fraudsvc.producer.scenarios import BUILDERS, Instance, OwnerContext, Window
from fraudsvc.producer.traffic import generate_account_events
from fraudsvc.producer.truth import (
    FRAUD_SCENARIOS,
    Scenario,
    TruthRecord,
    TruthStore,
    group_id_for,
)

INJECTION_TAG = 0x494E4A  # "INJ": separates the injection streams from the population streams

FRAUD_PROBABILITY = 0.056  # per fraud scenario, per account
TWIN_PROBABILITY = 0.056  # per twin family; takeover's two twins split theirs 50/50

SCENARIO_PROBABILITIES: Mapping[Scenario, float] = MappingProxyType(
    {
        Scenario.ACCOUNT_TAKEOVER: FRAUD_PROBABILITY,
        Scenario.CARD_TESTING: FRAUD_PROBABILITY,
        Scenario.IMPOSSIBLE_TRAVEL: FRAUD_PROBABILITY,
        Scenario.VELOCITY_BURST: FRAUD_PROBABILITY,
        Scenario.ACCOUNT_DRAIN: FRAUD_PROBABILITY,
        Scenario.LEGIT_TRAVELER: TWIN_PROBABILITY / 2,
        Scenario.DEVICE_UPGRADE: TWIN_PROBABILITY / 2,
        Scenario.SHOPPING_BURST: TWIN_PROBABILITY,
        Scenario.LONG_HAUL_TRAVEL: TWIN_PROBABILITY,
        Scenario.SALARY_DAY: TWIN_PROBABILITY,
        Scenario.RENT_PAYMENT: TWIN_PROBABILITY,
    }
)
_CHOICES: tuple[Scenario | None, ...] = (*SCENARIO_PROBABILITIES, None)  # None means clean
_WEIGHTS = np.array([*SCENARIO_PROBABILITIES.values(), 1.0 - sum(SCENARIO_PROBABILITIES.values())])

# Warm-up (D1): R005 needs history_n >= 10 and the z-score needs history, so no instance starts
# before the account has a baseline.
WARMUP = timedelta(days=7)
WARMUP_MIN_EVENTS = 10
WARMUP_GAP = timedelta(minutes=1)


@dataclass(frozen=True)
class InjectionConfig:
    enabled: bool = True


@dataclass(frozen=True)
class AccountInjection:
    events: tuple[TransactionEvent, ...]  # normal (minus suppressed) and injected, merged
    instance: Instance | None
    drawn: Scenario | None  # what the account drew, even if it was then demoted
    suppressed: int


@dataclass(frozen=True)
class InjectedTraffic:
    events: tuple[TransactionEvent, ...]  # what the scorer sees: no labels anywhere
    truth: TruthStore  # evaluation only
    instances: Mapping[str, Instance]  # account_id -> its one instance
    demoted: Mapping[Scenario, int]  # drawn but did not fit the window, now clean
    suppressed_normal: int  # normal events removed because the owner was travelling


def injection_seeds(config: GeneratorConfig) -> list[np.random.SeedSequence]:
    return np.random.SeedSequence([config.seed, INJECTION_TAG]).spawn(config.n_accounts)


def draw_scenario(rng: np.random.Generator) -> Scenario | None:
    return _CHOICES[int(rng.choice(len(_CHOICES), p=_WEIGHTS))]


def warmup_window(normal: tuple[TransactionEvent, ...], config: GeneratorConfig) -> Window | None:
    """The span an instance must fit inside, or None if the account never builds a baseline."""
    if len(normal) < WARMUP_MIN_EVENTS:
        return None
    end = config.start + timedelta(days=config.days)
    earliest = max(config.start + WARMUP, normal[WARMUP_MIN_EVENTS - 1].occurred_at + WARMUP_GAP)
    return Window(earliest, end) if earliest < end else None


def merge_account(
    normal: Iterable[TransactionEvent], injected: Iterable[TransactionEvent]
) -> tuple[TransactionEvent, ...]:
    """One account's events by time. On equal timestamps the normal event comes first, because
    heapq.merge favours the earlier iterable; the scorer then sees the owner's genuine event
    before the injected one."""
    return tuple(heapq.merge(normal, injected, key=lambda e: e.occurred_at))


def inject_account(
    hp: HiddenProfile, config: GeneratorConfig, seed: np.random.SeedSequence
) -> AccountInjection:
    normal = tuple(generate_account_events(hp, config))
    rng = np.random.default_rng(seed)
    drawn = draw_scenario(rng)
    window = warmup_window(normal, config)
    instance = None
    if drawn is not None and window is not None:
        instance = BUILDERS[drawn](OwnerContext(hp, normal, config), window, rng)
    if instance is None:
        return AccountInjection(normal, None, drawn, 0)

    def suppressed(event: TransactionEvent) -> bool:
        return any(after < event.occurred_at <= until for after, until in instance.suppress)

    kept = [e for e in normal if not suppressed(e)]
    merged = merge_account(kept, instance.events)
    return AccountInjection(merged, instance, drawn, len(normal) - len(kept))


def inject(
    population: tuple[HiddenProfile, ...],
    config: GeneratorConfig,
    injection: InjectionConfig | None = None,
) -> InjectedTraffic:
    """Normal traffic plus scenarios, merged by event time, with labels kept to the side."""
    injection = injection or InjectionConfig()
    if not injection.enabled:
        streams = [generate_account_events(hp, config) for hp in population]
        events = tuple(heapq.merge(*streams, key=lambda e: e.occurred_at))
        return InjectedTraffic(
            events, TruthStore({}), MappingProxyType({}), MappingProxyType({}), 0
        )

    records: dict = {}
    instances: dict[str, Instance] = {}
    demoted: Counter[Scenario] = Counter()
    streams, suppressed = [], 0
    for hp, seed in zip(population, injection_seeds(config), strict=True):
        result = inject_account(hp, config, seed)
        streams.append(result.events)
        suppressed += result.suppressed
        if result.instance is None:
            if result.drawn is not None:
                demoted[result.drawn] += 1
            continue
        instance = result.instance
        account_id = hp.profile.account_id
        instances[account_id] = instance
        fraud = instance.scenario in FRAUD_SCENARIOS
        record = TruthRecord(
            is_fraud=fraud,
            scenario=instance.scenario,
            is_twin=not fraud,
            group_id=group_id_for(instance.scenario, account_id),
        )
        for event in instance.events:
            if event.txn_id in records:
                raise ValueError(f"duplicate txn_id {event.txn_id}")
            records[event.txn_id] = record

    events = tuple(heapq.merge(*streams, key=lambda e: e.occurred_at))
    return InjectedTraffic(
        events=events,
        truth=TruthStore(records),
        instances=MappingProxyType(instances),
        demoted=MappingProxyType(dict(demoted)),
        suppressed_normal=suppressed,
    )
