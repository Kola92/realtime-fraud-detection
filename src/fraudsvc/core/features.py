"""The feature vector (DATA_MODEL section 5, ADR-007, ADR-008).

compute_features is a pure function of (event, profile, prior state). The same function runs in
batch training and in live scoring, which is what prevents train/serve skew.
"""

import hashlib
from math import cos, log, log1p, pi, sin, sqrt
from zoneinfo import ZoneInfo

from fraudsvc.core.fx import FX_VERSION, to_ngn_minor
from fraudsvc.core.geo import haversine_km
from fraudsvc.core.models import AccountProfile, Channel, TransactionEvent
from fraudsvc.core.state import AccountState, StateStore, require_in_order, to_ms

FEATURE_NAMES: tuple[str, ...] = (
    "log_amount",
    "amount_zscore",
    "history_n",
    "count_1h",
    "count_24h",
    "log_sum_1h",
    "log_secs_since_last",
    "distinct_devices_24h",
    "distinct_countries_24h",
    "is_new_device",
    "is_new_merchant",
    "log_geo_velocity_kmh",
    "log_home_distance_km",
    "is_foreign_country",
    "hour_sin",
    "hour_cos",
    "log_account_age_days",
    "ch_card_present",
    "ch_card_online",
    "ch_transfer",
    "ch_ussd",
)
FEATURE_VERSION = "features-v1"
FEATURE_SCHEMA_HASH = hashlib.sha256(
    "|".join((FEATURE_VERSION, FX_VERSION, *FEATURE_NAMES)).encode()
).hexdigest()[:16]

HOUR_MS = 3600 * 1000
DAY_MS = 24 * HOUR_MS
MIN_HISTORY_FOR_ZSCORE = 5
STD_FLOOR = 0.25  # in ln units; stops near-identical histories from producing huge z-scores
HISTORY_N_CAP = 50
MAX_SECS_SINCE_LAST = 30 * 24 * 3600
MIN_GEO_DT_SECONDS = 60.0
MAX_GEO_SPEED_KMH = 5000.0
MIN_GEO_MOVE_KM = 50.0  # below this, a location change is geo-IP/GPS noise, not travel

FeatureVector = tuple[float, ...]


def compute_features(
    event: TransactionEvent, profile: AccountProfile, state: AccountState
) -> FeatureVector:
    t = to_ms(event.occurred_at)
    amount_ngn_minor = to_ngn_minor(event.amount_minor, event.currency)
    log_amount = log(amount_ngn_minor)

    if state.n >= MIN_HISTORY_FOR_ZSCORE:
        std = max(sqrt(state.m2 / (state.n - 1)), STD_FLOOR)
        zscore = (log_amount - state.mean) / std
    else:
        zscore = 0.0

    count_1h = sum(1 for ts, _ in state.txns if ts > t - HOUR_MS)
    count_24h = sum(1 for ts, _ in state.txns if ts > t - DAY_MS)
    sum_1h = sum(amt for ts, amt in state.txns if ts > t - HOUR_MS)

    if state.last is None:
        secs_since_last = MAX_SECS_SINCE_LAST
        geo_velocity = 0.0
    else:
        secs_since_last = min((t - state.last.ts_ms) / 1000, MAX_SECS_SINCE_LAST)
        distance = haversine_km(state.last.lat, state.last.lon, event.geo.lat, event.geo.lon)
        dt_seconds = max((t - state.last.ts_ms) / 1000, MIN_GEO_DT_SECONDS)
        if distance < MIN_GEO_MOVE_KM:
            geo_velocity = 0.0
        else:
            geo_velocity = min(distance / (dt_seconds / 3600), MAX_GEO_SPEED_KMH)

    local = event.occurred_at.astimezone(ZoneInfo(profile.home_tz))
    hour = local.hour + local.minute / 60 + local.second / 3600
    age_days = max((event.occurred_at - profile.created_at).total_seconds() / 86400, 0.0)
    home_distance = haversine_km(profile.home_lat, profile.home_lon, event.geo.lat, event.geo.lon)

    new_device = event.device_id is not None and event.device_id not in state.devices
    return (
        log_amount,
        zscore,
        float(min(state.n, HISTORY_N_CAP)),
        float(count_1h),
        float(count_24h),
        log1p(sum_1h),
        log1p(secs_since_last),
        float(sum(1 for ts in state.devices.values() if ts > t - DAY_MS)),
        float(sum(1 for ts in state.countries.values() if ts > t - DAY_MS)),
        1.0 if new_device else 0.0,
        1.0 if event.merchant_id not in state.merchants else 0.0,
        log1p(geo_velocity),
        log1p(home_distance),
        1.0 if event.geo.country != profile.home_country else 0.0,
        sin(2 * pi * hour / 24),
        cos(2 * pi * hour / 24),
        log1p(age_days),
        1.0 if event.channel is Channel.CARD_PRESENT else 0.0,
        1.0 if event.channel is Channel.CARD_ONLINE else 0.0,
        1.0 if event.channel is Channel.TRANSFER else 0.0,
        1.0 if event.channel is Channel.USSD else 0.0,
    )


class FeatureExtractor:
    """Reads prior state, checks event order, computes features, then records the event. In that
    order, always."""

    def __init__(self, store: StateStore) -> None:
        self._store = store

    def process(self, event: TransactionEvent) -> FeatureVector:
        profile = self._store.get_profile(event.account_id)
        state = self._store.load(event.account_id)
        require_in_order(event, state)
        features = compute_features(event, profile, state)
        self._store.record(event, to_ngn_minor(event.amount_minor, event.currency))
        return features
