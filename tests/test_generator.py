from collections import Counter
from zoneinfo import ZoneInfo

import pytest

from fraudsvc.core.models import Channel
from fraudsvc.producer.population import GeneratorConfig, build_population
from fraudsvc.producer.traffic import generate_account_events, iter_normal_transactions

CFG = GeneratorConfig(n_accounts=60, days=14, seed=7)


@pytest.fixture(scope="module")
def population():
    return build_population(CFG)


@pytest.fixture(scope="module")
def events(population):
    return list(iter_normal_transactions(population, CFG))


def test_same_seed_gives_identical_output(population):
    again = build_population(CFG)
    a = [e.model_dump_json() for e in iter_normal_transactions(population, CFG)]
    b = [e.model_dump_json() for e in iter_normal_transactions(again, CFG)]
    assert a == b


def test_different_seed_gives_different_output(events):
    other = GeneratorConfig(n_accounts=60, days=14, seed=8)
    other_events = list(iter_normal_transactions(build_population(other), other))
    assert [e.txn_id for e in events[:20]] != [e.txn_id for e in other_events[:20]]


def test_account_does_not_depend_on_population_size():
    small = GeneratorConfig(n_accounts=5, days=14, seed=7)
    big = GeneratorConfig(n_accounts=50, days=14, seed=7)
    a = generate_account_events(build_population(small)[3], small)
    b = generate_account_events(build_population(big)[3], big)
    assert [e.model_dump_json() for e in a] == [e.model_dump_json() for e in b]


def test_stream_is_ordered_by_event_time(events):
    times = [e.occurred_at for e in events]
    assert times == sorted(times)


def test_txn_ids_are_unique(events):
    assert len({e.txn_id for e in events}) == len(events)


def test_volume_is_plausible(events):
    per_account_per_day = len(events) / CFG.n_accounts / CFG.days
    assert 1.0 < per_account_per_day < 5.0


def test_events_have_no_label_field(events):
    assert "label" not in " ".join(events[0].model_dump().keys())


def test_online_channels_carry_ip_and_device_physical_do_not(events):
    for e in events:
        if e.channel in (Channel.CARD_ONLINE, Channel.TRANSFER):
            assert e.ip is not None and e.device_id is not None
        else:
            assert e.ip is None and e.device_id is None


def test_all_events_are_at_home_and_close_to_home_city(population, events):
    homes = {hp.profile.account_id: hp.profile for hp in population}
    for e in events:
        p = homes[e.account_id]
        assert e.geo.country == p.home_country and e.geo.city == p.home_city
        assert abs(e.geo.lat - p.home_lat) <= 0.1 + 1e-9


def test_account_uses_a_small_stable_device_set(events):
    devices = {}
    for e in events:
        if e.device_id:
            devices.setdefault(e.account_id, set()).add(e.device_id)
    assert max(len(v) for v in devices.values()) <= 2


def test_nights_are_quieter_than_days(events):
    tz = ZoneInfo("Africa/Lagos")
    hours = Counter(e.occurred_at.astimezone(tz).hour for e in events)
    night = sum(hours[h] for h in (1, 2, 3, 4))
    day = sum(hours[h] for h in (10, 11, 12, 13))
    assert night * 4 < day


def test_mixed_currencies_present_but_ngn_dominates(events):
    c = Counter(e.currency.value for e in events)
    assert c["NGN"] > 0.95 * len(events)
    assert c["USD"] > 0


def test_config_rejects_bad_values():
    with pytest.raises(ValueError):
        GeneratorConfig(n_accounts=0)
    with pytest.raises(ValueError):
        GeneratorConfig(n_accounts=1_000_001)
    with pytest.raises(ValueError):
        GeneratorConfig(days=0)
