import pytest

from temporal.timeline import TargetTimeline, starts_new_segment

MS = 1_000_000


def test_grid_is_uniform_at_20_fps():
    tl = TargetTimeline(20)
    tl.reset(1_000 * MS)
    assert [tl.target_ns(n) for n in range(4)] == [1_000 * MS, 1_050 * MS, 1_100 * MS, 1_150 * MS]


def test_grid_does_not_drift_for_non_integer_period():
    tl = TargetTimeline(30)
    tl.reset(0)
    assert tl.target_ns(30) == 1_000 * MS
    assert tl.target_ns(30 * 3600) == 3600 * 1_000 * MS


def test_due_targets_wait_for_lookahead_and_are_consumed_once():
    tl = TargetTimeline(20)
    tl.reset(0)
    assert tl.due_targets(latest_ns=249 * MS, lookahead_ns=250 * MS) == []
    assert tl.due_targets(latest_ns=250 * MS, lookahead_ns=250 * MS) == [0]
    assert tl.due_targets(latest_ns=360 * MS, lookahead_ns=250 * MS) == [50 * MS, 100 * MS]
    assert tl.due_targets(latest_ns=360 * MS, lookahead_ns=250 * MS) == []


def test_no_targets_before_anchor():
    assert TargetTimeline(20).due_targets(10**18, 0) == []


def test_reset_moves_anchor_and_restarts_grid():
    tl = TargetTimeline(20)
    tl.reset(0)
    tl.due_targets(500 * MS, 0)
    tl.reset(5_000 * MS)
    assert tl.due_targets(5_120 * MS, 0) == [5_000 * MS, 5_050 * MS, 5_100 * MS]


def test_segment_starts_on_first_frame_or_gap_over_one_second():
    assert starts_new_segment(None, 0)
    assert not starts_new_segment(0, 1_000 * MS)
    assert starts_new_segment(0, 1_000 * MS + 1_000)
    assert not starts_new_segment(5_000 * MS, 100 * MS)


@pytest.mark.parametrize("fps", [0, -5, 20.0])
def test_invalid_fps_is_rejected(fps):
    with pytest.raises(ValueError):
        TargetTimeline(fps)
