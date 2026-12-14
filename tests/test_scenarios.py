"""Each scenario builder, checked against RULES_AND_SCENARIOS section 2 and ADR-012 D3 and D4."""

import re
from datetime import timedelta
from itertools import pairwise

import numpy as np
import pytest

from fraudsvc.core.features import FeatureExtractor
from fraudsvc.core.fx import to_ngn_minor
from fraudsvc.core.geo import FOREIGN_CITIES, NIGERIAN_CITIES, haversine_km
from fraudsvc.core.models import Channel, Currency
from fraudsvc.core.rules import evaluate_rules
from fraudsvc.core.state import InMemoryStateStore
from fraudsvc.producer.injection import merge_account, warmup_window
from fraudsvc.producer.population import DOC_IPS, GeneratorConfig, build_population
from fraudsvc.producer.scenarios import (
    BUILDERS,
    LONG_HAUL_MIN_GAP,
    OwnerContext,
    card_currency,
    connection_city,
    flight_gap,
    long_haul_gap,
    typical_ngn,
)
from fraudsvc.producer.traffic import generate_account_events
from fraudsvc.producer.truth import Scenario

CFG = GeneratorConfig(n_accounts=12, days=40, seed=11)
DEVICE_FORMAT = re.compile(r"^dev_[0-9a-f]{8}$")
CITIES = {c.name: c for c in (*NIGERIAN_CITIES, *FOREIGN_CITIES)}
DOC_IP_SET = set(DOC_IPS)
RUNS = 25


@pytest.fixture(scope="module")
def owners():
    out = []
    for hp in build_population(CFG):
        normal = tuple(generate_account_events(hp, CFG))
        window = warmup_window(normal, CFG)
        if window is not None:
            out.append((OwnerContext(hp, normal, CFG), window))
    assert len(out) >= 8
    return out


def build_many(owners, scenario):
    """Run one builder many times over several owners; every run must fit the window."""
    built = []
    for k in range(RUNS):
        ctx, window = owners[k % len(owners)]
        instance = BUILDERS[scenario](ctx, window, np.random.default_rng(1000 + k))
        assert instance is not None
        assert instance.scenario is scenario
        assert window.earliest <= instance.start and instance.last < window.end
        times = [e.occurred_at for e in instance.events]
        assert times == sorted(times)
        built.append((ctx, instance))
    return built


def km_from_home(ctx, event):
    p = ctx.hp.profile
    return haversine_km(p.home_lat, p.home_lon, event.geo.lat, event.geo.lon)


def ngn(event):
    return to_ngn_minor(event.amount_minor, event.currency) / 100


def multiple_of_typical(ctx, event):
    return ngn(event) / typical_ngn(ctx.hp, event.channel)


def assert_attacker(ctx, event):
    """Attacker values come from the normal pools and formats, never the owner's own."""
    if event.device_id is not None:
        assert DEVICE_FORMAT.match(event.device_id)
        assert event.device_id not in ctx.hp.devices
    if event.ip is not None:
        assert str(event.ip) in DOC_IP_SET and str(event.ip) not in ctx.hp.ip_pool
    own = {m.merchant_id for m in (*ctx.hp.card_merchants, *ctx.hp.payees)}
    assert event.merchant_id not in own


def assert_owner(ctx, event):
    if event.device_id is not None:
        assert event.device_id in ctx.hp.devices
    if event.ip is not None:
        assert str(event.ip) in ctx.hp.ip_pool


# ----------------------------------------------------------------------------- fraud


def test_account_takeover(owners):
    domestic = 0
    for ctx, inst in build_many(owners, Scenario.ACCOUNT_TAKEOVER):
        assert 1 <= len(inst.events) <= 3
        assert len({e.device_id for e in inst.events}) == 1
        for e in inst.events:
            assert_attacker(ctx, e)
            assert e.channel in (Channel.TRANSFER, Channel.CARD_ONLINE)
            assert 2.5 * 0.99 <= multiple_of_typical(ctx, e) <= 8 * 1.01
            if e.geo.country == "NG":
                assert km_from_home(ctx, e) > 300
                assert e.currency is Currency.NGN
        domestic += inst.events[0].geo.country == "NG"
    assert domestic < RUNS  # mostly foreign


def test_card_testing(owners):
    for ctx, inst in build_many(owners, Scenario.CARD_TESTING):
        assert 5 <= len(inst.events) <= 12
        assert inst.events[-1].occurred_at - inst.events[0].occurred_at < timedelta(minutes=10)
        assert len({e.merchant_id for e in inst.events}) == len(inst.events)  # mixed merchants
        for e in inst.events:
            assert_attacker(ctx, e)
            assert e.channel is Channel.CARD_ONLINE and e.currency is Currency.NGN
            assert 100 <= ngn(e) <= 2_000


def test_impossible_travel(owners):
    for ctx, inst in build_many(owners, Scenario.IMPOSSIBLE_TRAVEL):
        (e,) = inst.events
        assert_attacker(ctx, e)
        assert e.geo.country != "NG" and km_from_home(ctx, e) > 1_000
        assert e.currency is (Currency.GBP if e.geo.country == "GB" else Currency.USD)
        before = [n for n in ctx.normal if n.occurred_at <= e.occurred_at]
        gap = e.occurred_at - before[-1].occurred_at
        assert timedelta(minutes=0) < gap <= timedelta(minutes=90)
        if e.channel is Channel.CARD_PRESENT:
            assert e.device_id is None and e.ip is None


def test_velocity_burst(owners):
    for ctx, inst in build_many(owners, Scenario.VELOCITY_BURST):
        assert 8 <= len(inst.events) <= 15
        assert inst.events[-1].occurred_at - inst.events[0].occurred_at < timedelta(minutes=30)
        for e in inst.events:
            assert_attacker(ctx, e)
            assert e.geo.city == ctx.hp.profile.home_city


def test_account_drain(owners):
    owner_device = 0
    for ctx, inst in build_many(owners, Scenario.ACCOUNT_DRAIN):
        assert 1 <= len(inst.events) <= 3
        for e in inst.events:
            assert e.channel is Channel.TRANSFER and e.currency is Currency.NGN
            assert e.merchant_id not in {p.merchant_id for p in ctx.hp.payees}  # mule
            assert 5 * 0.99 <= multiple_of_typical(ctx, e) <= 15 * 1.01
        owner_device += inst.events[0].device_id in ctx.hp.devices
    assert 0 < owner_device < RUNS  # authorised push payment fraud uses the owner's own phone


# ----------------------------------------------------------------------------- twins


def assert_trip_speeds(ctx, inst, minimum_gap):
    """Every move between places, including leaving and coming home, is slower than a plane."""
    after, until = inst.suppress[0]
    anchor = next(n for n in ctx.normal if n.occurred_at == after)
    path = [anchor, *inst.events]
    for p, q in pairwise(path):
        if p.geo.city != q.geo.city:
            km = haversine_km(CITIES[p.geo.city].lat, CITIES[p.geo.city].lon,
                              CITIES[q.geo.city].lat, CITIES[q.geo.city].lon)  # fmt: skip
            assert q.occurred_at - p.occurred_at >= minimum_gap(km)
    last = inst.events[-1]
    home_km = haversine_km(CITIES[last.geo.city].lat, CITIES[last.geo.city].lon,
                           ctx.hp.profile.home_lat, ctx.hp.profile.home_lon)  # fmt: skip
    assert until - last.occurred_at >= minimum_gap(home_km)


def test_legit_traveler(owners):
    countries = set()
    for ctx, inst in build_many(owners, Scenario.LEGIT_TRAVELER):
        assert len(inst.suppress) == 1
        for e in inst.events:
            assert_owner(ctx, e)
            assert e.geo.country != "NG"
            if e.channel is not Channel.TRANSFER:
                assert e.currency is card_currency(CITIES[e.geo.city])
        visited = [e.geo.country for e in inst.events]
        countries.add(len(set(visited)))
        if len(set(visited)) > 1:
            assert_connection(ctx, inst)
        assert_trip_speeds(ctx, inst, flight_gap)
    assert countries == {1, 3}  # one country, or two plus the connecting airport


def assert_connection(ctx, inst):
    """A two-country trip opens with one in-person airport purchase in a third country, on the
    shortest route to the first destination (ADR-012 D4 correction)."""
    stop, *rest = inst.events
    assert stop.channel is Channel.CARD_PRESENT
    assert stop.currency is card_currency(CITIES[stop.geo.city])
    assert stop.merchant_id not in {m.merchant_id for m in ctx.hp.card_merchants}
    assert all(e.geo.country != stop.geo.country for e in rest)
    destinations = list(dict.fromkeys(e.geo.city for e in rest))
    assert len(destinations) == 2 and destinations[0] != "Accra"
    hub = connection_city(ctx.home, CITIES[destinations[0]], CITIES[destinations[1]])
    assert stop.geo.city == hub.name


def test_two_country_trips_never_fly_to_accra_first(owners):
    """Accra is a short hop from Nigeria, so a trip that includes it visits it last."""
    seen = 0
    for k in range(300):
        ctx, window = owners[k % len(owners)]
        inst = BUILDERS[Scenario.LEGIT_TRAVELER](ctx, window, np.random.default_rng(5000 + k))
        if inst is not None and len({e.geo.country for e in inst.events}) == 3:
            assert_connection(ctx, inst)
            seen += any(e.geo.city == "Accra" for e in inst.events[1:])
    assert seen >= 5


def rule_codes_on_instance(ctx, inst):
    """Score the owner's whole stream (home traffic minus suppressed, plus the trip) and return
    the rule codes hit on each trip event."""
    after, until = inst.suppress[0]
    kept = [e for e in ctx.normal if not after < e.occurred_at <= until]
    store = InMemoryStateStore()
    store.put_profile(ctx.hp.profile)
    extractor = FeatureExtractor(store)
    trip = {e.txn_id for e in inst.events}
    codes = []
    for e in merge_account(kept, inst.events):
        verdict = evaluate_rules(e, ctx.hp.profile, extractor.process(e))
        if e.txn_id in trip:
            codes.append({h.code for h in verdict.hits})
    return codes


def test_r007_fires_only_on_connecting_trips_and_r002_never(owners):
    """D4 correction: R007 now has a false-positive rate to measure, and the connection
    still keeps R002 silent on legitimate travel."""
    r007 = {1: 0, 3: 0}
    for ctx, inst in build_many(owners, Scenario.LEGIT_TRAVELER):
        codes = rule_codes_on_instance(ctx, inst)
        assert not any("R002" in c for c in codes)
        r007[len({e.geo.country for e in inst.events})] += any("R007" in c for c in codes)
    assert r007[1] == 0
    assert r007[3] >= 1


def test_long_haul_travel(owners):
    for ctx, inst in build_many(owners, Scenario.LONG_HAUL_TRAVEL):
        assert {e.geo.country for e in inst.events} != {"NG"}
        assert all(km_from_home(ctx, e) > 1_000 for e in inst.events)
        for e in inst.events:
            assert_owner(ctx, e)
        assert_trip_speeds(ctx, inst, long_haul_gap)


def test_device_upgrade(owners):
    for ctx, inst in build_many(owners, Scenario.DEVICE_UPGRADE):
        assert 2 <= len(inst.events) <= 5
        (device,) = {e.device_id for e in inst.events}
        assert DEVICE_FORMAT.match(device) and device not in ctx.hp.devices
        own = {m.merchant_id for m in (*ctx.hp.card_merchants, *ctx.hp.payees)}
        for e in inst.events:
            assert e.geo.city == ctx.hp.profile.home_city and km_from_home(ctx, e) < 20
            assert e.merchant_id in own and str(e.ip) in ctx.hp.ip_pool


def test_shopping_burst(owners):
    for ctx, inst in build_many(owners, Scenario.SHOPPING_BURST):
        assert 3 <= len(inst.events) <= 5
        assert inst.events[-1].occurred_at - inst.events[0].occurred_at < timedelta(hours=1)
        own = {m.merchant_id for m in ctx.hp.card_merchants}
        for e in inst.events:
            assert_owner(ctx, e)
            assert e.channel in (Channel.CARD_ONLINE, Channel.CARD_PRESENT)
            assert e.merchant_id in own


def test_salary_day(owners):
    for ctx, inst in build_many(owners, Scenario.SALARY_DAY):
        assert 4 <= len(inst.events) <= 6
        assert inst.events[-1].occurred_at - inst.events[0].occurred_at < timedelta(hours=1)
        billers = {m.merchant_id for m in (*ctx.hp.utilities, *ctx.hp.payees)}
        for e in inst.events:
            assert_owner(ctx, e)
            assert e.channel is Channel.TRANSFER and e.merchant_id in billers


def test_rent_payment(owners):
    for ctx, inst in build_many(owners, Scenario.RENT_PAYMENT):
        (e,) = inst.events
        assert_owner(ctx, e)
        assert e.channel is Channel.TRANSFER
        assert e.merchant_id in {p.merchant_id for p in ctx.hp.payees}
        assert 4 * 0.99 <= multiple_of_typical(ctx, e) <= 6 * 1.01


# ----------------------------------------------------------------------------- helpers


def test_long_haul_gap_keeps_legitimate_trips_below_rule_r002():
    lagos = CITIES["Lagos"]
    for name in ("London", "New York", "Dubai", "Johannesburg"):
        km = haversine_km(lagos.lat, lagos.lon, CITIES[name].lat, CITIES[name].lon)
        assert km / (long_haul_gap(km).total_seconds() / 3600) < 900
    assert long_haul_gap(100) == LONG_HAUL_MIN_GAP


def test_card_currency_abroad():
    assert card_currency(CITIES["London"]) is Currency.GBP
    assert card_currency(CITIES["Dubai"]) is Currency.USD
    assert card_currency(CITIES["Accra"]) is Currency.USD
    assert card_currency(CITIES["Kano"]) is Currency.NGN


def test_builders_cover_every_scenario():
    assert set(BUILDERS) == set(Scenario)


def test_builders_are_deterministic(owners):
    ctx, window = owners[0]
    for builder in BUILDERS.values():
        a = builder(ctx, window, np.random.default_rng(5))
        b = builder(ctx, window, np.random.default_rng(5))
        assert (a is None) == (b is None)
        if a is not None:
            assert [e.model_dump_json() for e in a.events] == [
                e.model_dump_json() for e in b.events
            ]
