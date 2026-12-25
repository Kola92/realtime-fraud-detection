"""The scorer's timing line (8c-4 measurements). Pure: no Redis."""

from fraudsvc.scorer.consumer import timing_line


def test_p50_and_p95_per_part():
    samples = [(float(i), 2.0 * i, 0.5, 10.0, 0.25, 1.0) for i in range(1, 101)]
    line = timing_line(samples)
    assert line == (
        "scoring time over 100 events, p50/p95 ms: redis reads 51.0/96.0, "
        "features and rules 102.0/192.0, model 0.5/0.5, write 10.0/10.0; "
        "scorer thread cpu p50/p95 ms: model 0.2/0.2, write 1.0/1.0"
    )


def test_one_sample():
    assert timing_line([(1.0, 2.0, 3.0, 4.0, 5.0, 6.0)]).endswith(
        "redis reads 1.0/1.0, features and rules 2.0/2.0, model 3.0/3.0, write 4.0/4.0; "
        "scorer thread cpu p50/p95 ms: model 5.0/5.0, write 6.0/6.0"
    )


def test_cpu_columns_are_separate_from_wall_time():
    """A throttled model step: about 95 ms of wall time, about 18 ms of the thread's CPU."""
    samples = [(5.0, 0.1, 95.0 + i % 8, 2.0, 18.0 + (i % 3) * 0.5, 0.4) for i in range(100)]
    line = timing_line(samples)
    wall, cpu = line.split("; ")
    assert "model 98.0/102.0" in wall
    assert cpu == "scorer thread cpu p50/p95 ms: model 18.5/19.0, write 0.4/0.4"
