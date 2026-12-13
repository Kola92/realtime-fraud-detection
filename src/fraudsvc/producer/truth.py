"""Ground truth for injected events (ADR-002, ADR-012 D2).

Labels live here and only here, never on the event. Only injected events (fraud and legitimate
twins) have an entry; a txn_id with no entry is ordinary normal traffic. core/, scorer/ and api/
must never import this module, and tests/test_truth_boundary.py enforces it.
"""

from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from uuid import UUID


class Scenario(StrEnum):
    # Fraud (RULES_AND_SCENARIOS section 2, left column)
    ACCOUNT_TAKEOVER = "account_takeover"
    CARD_TESTING = "card_testing"
    IMPOSSIBLE_TRAVEL = "impossible_travel"
    VELOCITY_BURST = "velocity_burst"
    ACCOUNT_DRAIN = "account_drain"
    # Legitimate twins (right column)
    LEGIT_TRAVELER = "legit_traveler"
    DEVICE_UPGRADE = "device_upgrade"
    SHOPPING_BURST = "shopping_burst"
    LONG_HAUL_TRAVEL = "long_haul_travel"
    SALARY_DAY = "salary_day"
    RENT_PAYMENT = "rent_payment"


FRAUD_SCENARIOS: tuple[Scenario, ...] = (
    Scenario.ACCOUNT_TAKEOVER,
    Scenario.CARD_TESTING,
    Scenario.IMPOSSIBLE_TRAVEL,
    Scenario.VELOCITY_BURST,
    Scenario.ACCOUNT_DRAIN,
)

# The fraud scenario each legitimate twin is designed to be confused with.
TWIN_OF: Mapping[Scenario, Scenario] = MappingProxyType(
    {
        Scenario.LEGIT_TRAVELER: Scenario.ACCOUNT_TAKEOVER,
        Scenario.DEVICE_UPGRADE: Scenario.ACCOUNT_TAKEOVER,
        Scenario.SHOPPING_BURST: Scenario.CARD_TESTING,
        Scenario.LONG_HAUL_TRAVEL: Scenario.IMPOSSIBLE_TRAVEL,
        Scenario.SALARY_DAY: Scenario.VELOCITY_BURST,
        Scenario.RENT_PAYMENT: Scenario.ACCOUNT_DRAIN,
    }
)


def group_id_for(scenario: Scenario, account_id: str) -> str:
    """Readable and unique, because each account carries at most one instance (ADR-012 D1)."""
    return f"{scenario.value}:{account_id}"


@dataclass(frozen=True)
class TruthRecord:
    is_fraud: bool
    scenario: Scenario
    is_twin: bool
    group_id: str

    def __post_init__(self) -> None:
        fraud = self.scenario in FRAUD_SCENARIOS
        if self.is_fraud is not fraud or self.is_twin is fraud:
            raise ValueError(f"inconsistent labels for {self.scenario.value}")


class TruthStore(Mapping[UUID, TruthRecord]):
    """Read-only txn_id -> TruthRecord map. Used only by evaluation, never by the scorer."""

    def __init__(self, records: Mapping[UUID, TruthRecord]) -> None:
        self._records = MappingProxyType(dict(records))

    def __getitem__(self, txn_id: UUID) -> TruthRecord:
        return self._records[txn_id]

    def __iter__(self) -> Iterator[UUID]:
        return iter(self._records)

    def __len__(self) -> int:
        return len(self._records)
