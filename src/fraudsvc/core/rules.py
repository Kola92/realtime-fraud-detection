"""The rule engine (RULES_AND_SCENARIOS section 1, ADR-011).

Every rule is a pure function of (event, profile, feature mapping) that returns a RuleHit or None.
The engine runs all rules, in code order, and never short-circuits: a reviewer looking at a flagged
transaction should see every reason, not just the first one. Only HIGH hits flag an event alone.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import IntEnum
from math import log1p
from zoneinfo import ZoneInfo

from fraudsvc.core.features import FEATURE_NAMES, FeatureVector
from fraudsvc.core.fx import to_ngn_minor
from fraudsvc.core.models import AccountProfile, Channel, TransactionEvent

RULES_VERSION = "rules-v1"

# Thresholds. Distances and speeds are compared in log1p space, because that is how the feature
# vector stores them. Comparing log1p(x) > log1p(limit) is exact; converting back with expm1 would
# let float round-off flip a decision sitting right on the limit.
VELOCITY_BURST_COUNT_1H = 6
IMPOSSIBLE_SPEED_LOG = log1p(900.0)  # km/h
CARD_TESTING_COUNT_1H = 4
CARD_TESTING_MAX_AMOUNT_NGN_MINOR = 500_000  # NGN 5,000
TAKEOVER_HOME_DISTANCE_LOG = log1p(300.0)  # km
TAKEOVER_ZSCORE = 2.5
DRAIN_ZSCORE = 4.0
DRAIN_MIN_HISTORY = 10
NEW_DEVICE_ZSCORE = 2.0
MULTI_COUNTRY_24H = 3
ODD_HOUR_START = 1  # inclusive, home time
ODD_HOUR_END = 5  # exclusive, home time


class Severity(IntEnum):
    LOW = 1
    MEDIUM = 2
    HIGH = 3


@dataclass(frozen=True)
class RuleHit:
    code: str
    name: str
    severity: Severity
    detail: str


@dataclass(frozen=True)
class RuleVerdict:
    rules_version: str
    hits: tuple[RuleHit, ...]

    @property
    def flagged(self) -> bool:
        return any(h.severity is Severity.HIGH for h in self.hits)

    @property
    def max_severity(self) -> Severity | None:
        return max((h.severity for h in self.hits), default=None)


Features = Mapping[str, float]
Rule = Callable[[TransactionEvent, AccountProfile, Features], RuleHit | None]


def _hit(code: str, name: str, severity: Severity, detail: str) -> RuleHit:
    return RuleHit(code, name, severity, detail)


def r001_velocity_burst(event: TransactionEvent, profile: AccountProfile, f: Features):
    if f["count_1h"] >= VELOCITY_BURST_COUNT_1H:
        return _hit(
            "R001", "VELOCITY_BURST", Severity.HIGH, f"{int(f['count_1h'])} prior txns in 1h"
        )
    return None


def r002_impossible_travel(event: TransactionEvent, profile: AccountProfile, f: Features):
    if f["log_geo_velocity_kmh"] > IMPOSSIBLE_SPEED_LOG:
        return _hit(
            "R002", "IMPOSSIBLE_TRAVEL", Severity.HIGH, "location jump faster than 900 km/h"
        )
    return None


def r003_card_testing(event: TransactionEvent, profile: AccountProfile, f: Features):
    small = to_ngn_minor(event.amount_minor, event.currency) <= CARD_TESTING_MAX_AMOUNT_NGN_MINOR
    if f["count_1h"] >= CARD_TESTING_COUNT_1H and small and event.channel is Channel.CARD_ONLINE:
        return _hit(
            "R003",
            "CARD_TESTING",
            Severity.HIGH,
            f"{int(f['count_1h'])} prior txns in 1h, small online card amount",
        )
    return None


def r004_takeover_pattern(event: TransactionEvent, profile: AccountProfile, f: Features):
    away = f["is_foreign_country"] == 1.0 or f["log_home_distance_km"] > TAKEOVER_HOME_DISTANCE_LOG
    if f["is_new_device"] == 1.0 and away and f["amount_zscore"] >= TAKEOVER_ZSCORE:
        return _hit(
            "R004",
            "TAKEOVER_PATTERN",
            Severity.HIGH,
            f"new device, away from home, amount z={f['amount_zscore']:.1f}",
        )
    return None


def r005_account_drain(event: TransactionEvent, profile: AccountProfile, f: Features):
    if (
        event.channel is Channel.TRANSFER
        and f["amount_zscore"] >= DRAIN_ZSCORE
        and f["history_n"] >= DRAIN_MIN_HISTORY
    ):
        return _hit(
            "R005", "ACCOUNT_DRAIN", Severity.HIGH, f"transfer, amount z={f['amount_zscore']:.1f}"
        )
    return None


def r006_new_device_high_value(event: TransactionEvent, profile: AccountProfile, f: Features):
    if f["is_new_device"] == 1.0 and f["amount_zscore"] >= NEW_DEVICE_ZSCORE:
        return _hit(
            "R006",
            "NEW_DEVICE_HIGH_VALUE",
            Severity.MEDIUM,
            f"new device, amount z={f['amount_zscore']:.1f}",
        )
    return None


def r007_multi_country_24h(event: TransactionEvent, profile: AccountProfile, f: Features):
    if f["distinct_countries_24h"] >= MULTI_COUNTRY_24H:
        return _hit(
            "R007",
            "MULTI_COUNTRY_24H",
            Severity.MEDIUM,
            f"{int(f['distinct_countries_24h'])} countries in prior 24h",
        )
    return None


def r008_odd_hour_foreign(event: TransactionEvent, profile: AccountProfile, f: Features):
    hour = event.occurred_at.astimezone(ZoneInfo(profile.home_tz)).hour
    if (
        ODD_HOUR_START <= hour < ODD_HOUR_END
        and f["is_foreign_country"] == 1.0
        and event.channel is Channel.CARD_ONLINE
    ):
        return _hit("R008", "ODD_HOUR_FOREIGN", Severity.LOW, f"foreign online card at {hour:02d}h")
    return None


RULES: tuple[Rule, ...] = (
    r001_velocity_burst,
    r002_impossible_travel,
    r003_card_testing,
    r004_takeover_pattern,
    r005_account_drain,
    r006_new_device_high_value,
    r007_multi_country_24h,
    r008_odd_hour_foreign,
)


def evaluate_rules(
    event: TransactionEvent, profile: AccountProfile, vector: FeatureVector
) -> RuleVerdict:
    features = dict(zip(FEATURE_NAMES, vector, strict=True))
    hits = tuple(h for rule in RULES if (h := rule(event, profile, features)) is not None)
    return RuleVerdict(RULES_VERSION, hits)
