"""Source-time conversion shared by the resampler, detectors and evidence. Map-frame payload parsing is
covered through the production path in test_resampler.py."""

from temporal.frames import NS_PER_SEC, to_ns, to_seconds

BASE_NS = 1_725_000_000 * NS_PER_SEC


def test_to_ns_converts_epoch_seconds_to_integer_ns():
    ns = to_ns(1725000000.123)
    assert isinstance(ns, int)
    assert ns == 1_725_000_000_123_000_000
    assert to_ns(0.05) == 50_000_000


def test_to_ns_round_trips_so_exact_matching_uses_integer_equality():
    for k in range(2000):
        ns = BASE_NS + k * 50_000_000 + (k % 7) * 1_000
        assert to_ns(to_seconds(ns)) == ns
