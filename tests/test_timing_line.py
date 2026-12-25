"""The scorer's timing line (8c-4 measurements). Pure: no Redis."""

from fraudsvc.scorer.consumer import timing_line


def test_p50_and_p95_per_part():
    samples = [(float(i), 2.0 * i, 0.5, 10.0) for i in range(1, 101)]
    line = timing_line(samples)
    assert line == (
        "scoring time over 100 events, p50/p95 ms: redis reads 51.0/96.0, "
        "features and rules 102.0/192.0, model 0.5/0.5, write 10.0/10.0"
    )


def test_one_sample():
    assert timing_line([(1.0, 2.0, 3.0, 4.0)]).endswith(
        "redis reads 1.0/1.0, features and rules 2.0/2.0, model 3.0/3.0, write 4.0/4.0"
    )
