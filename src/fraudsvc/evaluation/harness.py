"""The step 6 evaluation harness (ADR-013).

This package reads the ground truth, so it lives outside core/, scorer/ and api/, which must
stay blind to labels (ADR-002). It scores one account at a time (ADR-013 D4): each account's
events are generated, run through features and rules on a fresh state store, written into
preallocated arrays and dropped. The merged global stream is never built.

HIGH rule hits are stored per row as a bitmask: bit i is set when the i-th rule in
fraudsvc.core.rules.RULES fired at HIGH severity, so under rules-v1 bit 0 is R001 and bit 7 is
R008. Every ScoredRows carries the RULES_VERSION and the code order it was built with, so a
rules-v2 or a reordering of RULES can't be read with the old mapping.
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import IntEnum

import numpy as np

from fraudsvc.core.features import FEATURE_NAMES, FeatureExtractor
from fraudsvc.core.rules import RULES, RULES_VERSION, Severity, evaluate_rules
from fraudsvc.core.state import InMemoryStateStore, StateStore, to_ms
from fraudsvc.producer.injection import inject_account, injection_seeds
from fraudsvc.producer.population import GeneratorConfig, build_population
from fraudsvc.producer.truth import FRAUD_SCENARIOS, Scenario
from fraudsvc.scorer.model import choose_threshold

SCENARIOS: tuple[Scenario, ...] = tuple(Scenario)
FRAUD_CODES = np.array([SCENARIOS.index(s) for s in FRAUD_SCENARIOS], dtype=np.int8)
NORMAL = -1  # scenario code of an event no instance produced
RULE_CODES: tuple[str, ...] = tuple(rule.__name__[:4].upper() for rule in RULES)  # bit order
ROWS_PER_ACCOUNT = 200  # starting capacity; the arrays double if a run ever needs more


class Split(IntEnum):
    TRAIN = 0
    VALIDATION = 1
    TEST = 2


@dataclass(frozen=True)
class SplitPlan:
    """Days from config.start; the test split runs to the end of the config (ADR-013 D3)."""

    train_days: int = 30
    validation_days: int = 10

    def starts(self, config: GeneratorConfig) -> tuple[datetime, datetime]:
        if self.train_days <= 0 or self.validation_days <= 0:
            raise ValueError("train and validation need at least one day each")
        if self.train_days + self.validation_days >= config.days:
            raise ValueError("the split plan leaves no test days")
        validation = config.start + timedelta(days=self.train_days)
        return validation, validation + timedelta(days=self.validation_days)

    def dates(self, config: GeneratorConfig) -> dict[str, str]:
        """The four boundaries, ISO 8601 in UTC, for the model card."""
        validation, test = self.starts(config)
        end = config.start + timedelta(days=config.days)
        moments = (config.start, validation, test, end)
        names = ("train_start", "validation_start", "test_start", "test_end")
        return {n: m.isoformat() for n, m in zip(names, moments, strict=True)}

    def assign(self, time_ms: np.ndarray, config: GeneratorConfig) -> np.ndarray:
        """Each row's split by its own event time. Boundaries belong to the later split."""
        validation, test = (to_ms(m) for m in self.starts(config))
        split = np.full(len(time_ms), Split.TRAIN, dtype=np.int8)
        split[time_ms >= validation] = Split.VALIDATION
        split[time_ms >= test] = Split.TEST
        return split


ADR013_PLAN = SplitPlan()


def freeze_threshold(scores: np.ndarray, split: np.ndarray) -> float:
    """The only route from scores to the threshold: validation rows in, nothing else."""
    return choose_threshold(scores[split == Split.VALIDATION])


@dataclass(frozen=True)
class InstanceSpan:
    scenario: int  # index into SCENARIOS
    start_ms: int
    end_ms: int


@dataclass(frozen=True)
class ScoredRows:
    features: np.ndarray  # (rows, len(FEATURE_NAMES)) float64
    time_ms: np.ndarray  # int64
    account: np.ndarray  # int32, index into the population
    rule_flag: np.ndarray  # bool: any HIGH hit
    rule_codes: np.ndarray  # uint16 bitmask of HIGH hits, bit k for RULE_CODES[k]
    scenario: np.ndarray  # int8: NORMAL, or the index into SCENARIOS of the event's instance
    instances: dict[int, InstanceSpan]  # account index -> its one instance
    txn_ids: tuple[str, ...] | None  # kept only when asked for (parity checks)
    rules_version: str = RULES_VERSION
    rule_code_order: tuple[str, ...] = RULE_CODES

    def __len__(self) -> int:
        return len(self.time_ms)

    @property
    def is_fraud(self) -> np.ndarray:
        return np.isin(self.scenario, FRAUD_CODES)


class _Columns:
    def __init__(self, capacity: int) -> None:
        self.n = 0
        self.features = np.empty((capacity, len(FEATURE_NAMES)), dtype=np.float64)
        self.time_ms = np.empty(capacity, dtype=np.int64)
        self.account = np.empty(capacity, dtype=np.int32)
        self.rule_flag = np.empty(capacity, dtype=bool)
        self.rule_codes = np.empty(capacity, dtype=np.uint16)
        self.scenario = np.empty(capacity, dtype=np.int8)

    def reserve(self, extra: int) -> None:
        capacity = len(self.time_ms)
        if self.n + extra <= capacity:
            return
        while capacity < self.n + extra:
            capacity *= 2
        for name in ("features", "time_ms", "account", "rule_flag", "rule_codes", "scenario"):
            old = getattr(self, name)
            new = np.empty((capacity, *old.shape[1:]), dtype=old.dtype)
            new[: self.n] = old[: self.n]
            setattr(self, name, new)


def score_accounts(
    config: GeneratorConfig,
    *,
    keep_txn_ids: bool = False,
    new_store: Callable[[], StateStore] = InMemoryStateStore,
    initial_capacity: int | None = None,
) -> ScoredRows:
    """Features, rule verdicts and labels for every event, one account at a time.

    initial_capacity exists for the tests, to force the arrays to grow.
    """
    population = build_population(config)
    capacity = initial_capacity or ROWS_PER_ACCOUNT * max(config.n_accounts, 1)
    cols = _Columns(capacity)
    instances: dict[int, InstanceSpan] = {}
    txn_ids: list[str] = []
    for index, (hp, seed) in enumerate(zip(population, injection_seeds(config), strict=True)):
        result = inject_account(hp, config, seed)
        labelled: set = set()
        code = NORMAL
        if result.instance is not None:
            code = SCENARIOS.index(result.instance.scenario)
            labelled = {e.txn_id for e in result.instance.events}
            instances[index] = InstanceSpan(
                code,
                to_ms(result.instance.events[0].occurred_at),
                to_ms(result.instance.events[-1].occurred_at),
            )
        store = new_store()
        store.put_profile(hp.profile)
        extractor = FeatureExtractor(store)
        cols.reserve(len(result.events))
        for event in result.events:
            vector = extractor.process(event)
            verdict = evaluate_rules(event, hp.profile, vector)
            bits = 0
            for hit in verdict.hits:
                if hit.severity is Severity.HIGH:
                    bits |= 1 << RULE_CODES.index(hit.code)
            row = cols.n
            cols.features[row] = vector
            cols.time_ms[row] = to_ms(event.occurred_at)
            cols.account[row] = index
            cols.rule_flag[row] = verdict.flagged
            cols.rule_codes[row] = bits
            cols.scenario[row] = code if event.txn_id in labelled else NORMAL
            cols.n += 1
            if keep_txn_ids:
                txn_ids.append(str(event.txn_id))
    n = cols.n
    return ScoredRows(
        features=cols.features[:n],
        time_ms=cols.time_ms[:n],
        account=cols.account[:n],
        rule_flag=cols.rule_flag[:n],
        rule_codes=cols.rule_codes[:n],
        scenario=cols.scenario[:n],
        instances=instances,
        txn_ids=tuple(txn_ids) if keep_txn_ids else None,
    )
