"""Bounded state over a long simulated run (MOCK reviewer). Simulated time, not wall time: 20 simulated
minutes of two devices with a new person every 6-14 s, flicker, denies, people leaving, slow / failing API,
device reconnects, a source-clock reset and periods where every device is silent."""

import threading

from tests.ai import longrun

SIM_SEC = 20 * 60


def test_long_simulated_run_keeps_every_container_bounded(monkeypatch):
    threads_before = threading.active_count()
    probe, transport, reviewer, wall = longrun.run(monkeypatch, SIM_SEC, sample_every=30.0)
    s = probe.samples
    assert len(s) >= SIM_SEC / 30 - 2
    limits = {"active": 12, "episodes": 24, "notices": 8, "sessions": 2, "running": 2, "device_objs": 2,
              "history": 161, "positions": 801, "publish_log": 32, "person_maps": 12, "detector_maps": 80}
    for key, limit in limits.items():
        worst = max(x[key] for x in s)
        assert worst <= limit, (key, worst)
    assert max(x["queued"] + x["retry"] for x in s) <= 16
    assert reviewer.max_running <= 2
    # No growth trend: the population is random, so compare averages, not peaks.
    third = len(s) // 3
    mean = lambda xs, k: sum(x[k] for x in xs) / len(xs)  # noqa: E731
    for key in ("episodes", "active", "detector_maps", "person_maps"):
        assert mean(s[-third:], key) <= 1.5 * mean(s[:-third], key) + 2, key
    # Lots of distinct events really happened (continuous new IDs, reviews, retries, failures).
    assert len(transport.ids()) > 40 and reviewer.calls > 40
    # After the loop: dispatcher closed, worker thread gone, nothing in flight.
    assert probe.dispatcher.in_flight == 0 and threading.active_count() <= threads_before
