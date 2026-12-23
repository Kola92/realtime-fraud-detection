"""Stream contract pieces that need no Redis: the message format and the timing rules."""

import pytest
from test_state import make_event

from fraudsvc.core.streams import MAXLEN_RAW, InvalidMessageError, decode_event, encode_event
from fraudsvc.producer.publisher import BACKLOG_LIMIT, Publisher
from fraudsvc.scorer.lease import BLOCK_MS, LEASE_TTL_MS, RENEW_EVERY_MS


def test_an_event_round_trips_through_the_stream_format():
    event = make_event(n=7)
    assert decode_event(encode_event(event)) == event
    assert decode_event({k.encode(): v.encode() for k, v in encode_event(event).items()}) == event


@pytest.mark.parametrize(
    "fields",
    [
        {"v": "2", "payload": "{}"},
        {"payload": "{}"},
        {"v": "1", "payload": "not json"},
        {"v": "1", "payload": '{"txn_id": "x"}'},
    ],
)
def test_anything_else_is_an_invalid_message(fields):
    with pytest.raises(InvalidMessageError):
        decode_event(fields)


def test_an_idle_scorer_wakes_in_time_to_renew_its_lease():
    """XREADGROUP blocks for BLOCK_MS at most, so renewal is never late by more than that."""
    assert BLOCK_MS < RENEW_EVERY_MS
    assert RENEW_EVERY_MS + BLOCK_MS < LEASE_TTL_MS


def test_the_backlog_limit_stays_under_the_stream_length():
    assert 0 < BACKLOG_LIMIT < MAXLEN_RAW
    for bad in (0, MAXLEN_RAW):
        with pytest.raises(ValueError):
            Publisher(client=None, names=None, limit=bad)
