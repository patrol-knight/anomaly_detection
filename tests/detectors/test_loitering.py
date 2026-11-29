import math

import pytest

from anomaly_detection import LoiteringDetector
from anomaly_detection.loitering import EVAL_HZ

DEVICE_ID = "iot-01"  # Matches the scene fixture.


def loiter_events(scene, frames):
    return scene.run(LoiteringDetector(DEVICE_ID), frames, EVAL_HZ)


def at(scene, x, y, person_id=1):
    return [scene.person(person_id, x=x, y=y)]


def test_staying_within_radius_triggers_once_after_full_window(scene):
    detector = LoiteringDetector(DEVICE_ID)
    events = scene.run(detector, scene.stream(0, 90, lambda t: at(scene, 1.0, 1.0), fps=10), EVAL_HZ)
    assert len(events) == 1
    event = events[0]
    assert (event.anomaly_type, event.person_id, event.x, event.y, event.confidence) == ("loitering", 1, 1.0, 1.0, 1.0)
    assert event.timestamp == pytest.approx(scene.ns(30) / 1e9)
    assert set(detector.active) == {1}


def test_person_seen_for_less_than_the_window_is_not_judged(scene):
    assert loiter_events(scene, scene.stream(0, 29.5, lambda t: at(scene, 1.0, 1.0), fps=10)) == []


def test_wandering_inside_radius_triggers(scene):
    # Circle of radius 0.9 m: every sample is within 1.8 m of any anchor on it.
    events = loiter_events(scene, scene.stream(0, 40, lambda t: at(scene, 0.9 * math.cos(t / 3), 0.9 * math.sin(t / 3)), fps=10))
    assert len(events) == 1


def test_walking_through_does_not_trigger(scene):
    assert loiter_events(scene, scene.stream(0, 90, lambda t: at(scene, 0.2 * t, 0.0), fps=10)) == []


def one_hz_window(scene, outside_seconds):
    frames = [scene.frame(t, at(scene, 5.0 if t in outside_seconds else 0.0, 0.0)) for t in range(31)]
    detector, history, events = LoiteringDetector(DEVICE_ID), scene.history([]), []
    for frame in frames:
        history.append(frame)
        events += detector.detect(history, frame.ts_ns)
    return events


def test_80_percent_of_samples_within_radius_threshold(scene):
    (event,) = one_hz_window(scene, outside_seconds=range(10, 16))       # 25 of 31 within
    assert event.confidence == pytest.approx(25 / 31)
    assert one_hz_window(scene, outside_seconds=range(10, 17)) == []     # 24 of 31 within


def test_leaving_resets_and_loitering_again_triggers_again(scene):
    def path(t):
        if t < 35:
            return at(scene, 0.0, 0.0)
        return at(scene, min(t - 35, 10.0), 0.0)  # walk 10 m at 1 m/s, then stay

    detector, history, events = LoiteringDetector(DEVICE_ID), scene.history([]), []
    for frame in scene.stream(0, 100, path, fps=10):
        history.append(frame)
        if round((frame.ts_ns - scene.ns(0)) / 1e6) % 1000 == 0:
            events += detector.detect(history, frame.ts_ns)
        if frame.ts_ns == scene.ns(50):
            assert detector.active == {}
    assert len(events) == 2
    assert (events[1].x, events[1].y) == (10.0, 0.0)


def test_only_txy_samples_are_kept_at_about_1_hz(scene):
    detector = LoiteringDetector(DEVICE_ID)
    scene.run(detector, scene.stream(0, 10, lambda t: at(scene, 1.0, 2.0)), EVAL_HZ)  # 20 FPS input
    samples = detector._samples[1]
    assert len(samples) == 11
    assert all(len(s) == 3 and isinstance(s[0], int) for s in samples)


def test_stale_history_is_cleaned_up(scene):
    def present_until(end):
        return lambda t: at(scene, 1.0, 1.0) if t < end else []

    detector = LoiteringDetector(DEVICE_ID)
    scene.run(detector, scene.stream(0, 39, present_until(35), fps=10), EVAL_HZ)  # unseen ~4 s: kept
    assert 1 in detector._samples and set(detector.active) == {1}

    detector = LoiteringDetector(DEVICE_ID)
    scene.run(detector, scene.stream(0, 42, present_until(35), fps=10), EVAL_HZ)  # unseen ~7 s: forgotten
    assert detector._samples == {} and detector._first_seen_ns == {} and detector.active == {}


def test_anchor_is_the_first_sample_in_the_window(scene):
    # 6 samples at x=0 then 25 at x=5: 25/31 would be near the latest sample, but only 6/31 near the first.
    assert one_hz_window(scene, outside_seconds=range(6, 31)) == []


UNKNOWN = tuple(range(2, 17))  # 2 finite joints left: map XY unknown


def test_unknown_positions_store_no_sample(scene):
    detector = LoiteringDetector(DEVICE_ID)
    frames = scene.stream(0, 8, lambda t: [scene.person(x=1.0, y=1.0, missing=UNKNOWN if t >= 5 else ())], fps=10)
    scene.run(detector, frames, EVAL_HZ)
    assert [round((ts - scene.ns(0)) / 1e9) for ts, _, _ in detector._samples[1]] == [0, 1, 2, 3, 4]
    # No sample for over STALE_SEC: forgotten like an unseen person (V2.0 lifecycle: last_seen = last sample).
    scene.run(detector, scene.stream(8, 10, lambda t: [scene.person(x=1.0, y=1.0, missing=UNKNOWN)], fps=10), EVAL_HZ)
    assert 1 not in detector._samples


def test_unknown_current_position_postpones_a_new_event_then_recovers(scene):
    detector = LoiteringDetector(DEVICE_ID)
    # Stays put for 40 s, but map XY is unknown from t=29.5 to t=32.5: the first full window (t=30)
    # has no current position, so the event waits for t=33 instead of being published with an old XY.
    frames = scene.stream(0, 40, lambda t: [scene.person(x=1.0, y=1.0, missing=UNKNOWN if 29.5 <= t < 32.5 else ())], fps=10)
    events = scene.run(detector, frames, EVAL_HZ)
    assert [round(e.timestamp - scene.ns(0) / 1e9, 1) for e in events] == [33.0]
    assert (events[0].x, events[0].y) == (1.0, 1.0)
