import math

import pytest

from anomaly_detection import LyingDownDetector
from anomaly_detection.lying_down import EVAL_HZ, is_lying, torso_elevation_deg

DEVICE_ID = "iot-01"  # Matches the scene fixture.


def lying_events(scene, frames):
    return scene.run(LyingDownDetector(DEVICE_ID), frames, EVAL_HZ)


def as_person(scene, **kw):
    return scene.frame(0, [scene.person(**kw)]).persons[0]


# --- per-frame rule (V2.1: 3D torso elevation + stoop exclusion) ---

LEFT_SHOULDER, RIGHT_SHOULDER, LEFT_HIP, RIGHT_HIP, LEFT_KNEE, RIGHT_KNEE = 5, 6, 11, 12, 13, 14


def posed(scene, shoulder_z, hip_z, knee_z, horizontal=0.5, missing=()):
    """Lying-pose joints with shoulders, hips and knees moved to the given heights."""
    raw = scene.person(pose="lying", missing=missing)
    for index, z in ((LEFT_SHOULDER, shoulder_z), (RIGHT_SHOULDER, shoulder_z), (LEFT_HIP, hip_z),
                     (RIGHT_HIP, hip_z), (LEFT_KNEE, knee_z), (RIGHT_KNEE, knee_z)):
        if raw["joints"][index][0] is not None:
            raw["joints"][index][2] = z
    for index in (LEFT_SHOULDER, RIGHT_SHOULDER):
        if raw["joints"][index][0] is not None:
            raw["joints"][index][0] = raw["joints"][LEFT_HIP][0] + horizontal
    return scene.frame(0, [raw]).persons[0]


def test_torso_elevation_is_measured_from_the_horizontal_plane(scene):
    assert torso_elevation_deg(as_person(scene, pose="upright")) == pytest.approx(90.0)
    assert torso_elevation_deg(as_person(scene, pose="lying")) == pytest.approx(0.0)


@pytest.mark.parametrize("angle_deg, expected", [(0.0, True), (29.0, True), (31.0, False), (60.0, False)])
def test_torso_elevation_threshold_is_30_degrees(scene, angle_deg, expected):
    rise = 0.5 * math.tan(math.radians(angle_deg))  # shoulders above the hips, knees level with the hips
    person = posed(scene, shoulder_z=0.2 + rise, hip_z=0.2, knee_z=0.2)
    assert torso_elevation_deg(person) == pytest.approx(angle_deg)
    assert is_lying(person) is expected


@pytest.mark.parametrize("shoulder_z, knee_z, expected", [
    (0.10, 0.10, False),   # shoulders and knees both 0.10 m below the hips: stoop, excluded
    (0.05, 0.05, False),
    (0.10, 0.15, True),    # knees only 0.05 m lower: not a stoop
    (0.15, 0.10, True),    # shoulders only 0.05 m lower: not a stoop
    (0.30, 0.10, True),    # shoulders above the hips
])
def test_stoop_exclusion_needs_shoulders_and_knees_both_low(scene, shoulder_z, knee_z, expected):
    # Torso nearly horizontal in every case (0.10 m over 0.5 m is about 11 deg).
    assert is_lying(posed(scene, shoulder_z=shoulder_z, hip_z=0.2, knee_z=knee_z)) is expected


def test_one_valid_knee_is_enough_and_its_height_is_used(scene):
    assert is_lying(posed(scene, 0.2, 0.2, 0.2, missing=(LEFT_KNEE,))) is True
    raw = scene.person(pose="lying", missing=(LEFT_KNEE,))
    raw["joints"][RIGHT_KNEE][2] = 0.05                             # hip 0.20: right knee 0.15 below
    for index in (LEFT_SHOULDER, RIGHT_SHOULDER):
        raw["joints"][index][2] = 0.05                              # shoulders 0.15 below
    assert is_lying(scene.frame(0, [raw]).persons[0]) is False      # stoop judged on the one knee


@pytest.mark.parametrize("missing", [(LEFT_KNEE, RIGHT_KNEE), (LEFT_SHOULDER,), (RIGHT_SHOULDER,), (LEFT_HIP,), (RIGHT_HIP,)])
def test_missing_required_joints_make_the_frame_invalid(scene, missing):
    assert is_lying(as_person(scene, pose="lying", missing=missing)) is None


def test_zero_length_torso_is_invalid(scene):
    raw = scene.person(pose="lying")
    for index in (LEFT_SHOULDER, RIGHT_SHOULDER):
        raw["joints"][index] = list(raw["joints"][index + 6])  # shoulders on top of the hips
    assert is_lying(scene.frame(0, [raw]).persons[0]) is None


# --- temporal detector ---

def test_upright_person_does_not_trigger(scene):
    assert lying_events(scene, scene.stream(0, 5, lambda t: [scene.person(pose="upright")])) == []


def test_lying_person_triggers_once_while_lying(scene):
    detector = LyingDownDetector(DEVICE_ID)
    events = scene.run(detector, scene.stream(0, 8, lambda t: [scene.person(3, x=1.5, y=-0.5, pose="lying")]), EVAL_HZ)
    assert len(events) == 1
    event = events[0]
    assert (event.anomaly_type, event.device_id, event.person_id, event.x, event.y) == ("lying_down", DEVICE_ID, 3, 1.5, -0.5)
    assert event.confidence == 1.0
    assert round(event.timestamp - scene.ns(0) / 1e9, 3) == 2.0  # first full 2 s history
    assert set(detector.active) == {3}


def test_frames_missing_required_joints_stay_in_the_denominator(scene):
    # V2.1: half the frames have an invalid shoulder; they count as non-positive, so the ratio is ~0.5.
    frames = scene.stream(0, 3, lambda t: [scene.person(pose="lying", invalid_torso=round(t * 20) % 2 == 0)])
    assert lying_events(scene, frames) == []


def window(scene, positives: int, negatives: int, invalid: int = 0):
    """Frames spread evenly over exactly 2.0 s, so the history span is full at t=2.0."""
    persons = ([scene.person(pose="lying")] * positives + [scene.person(pose="upright")] * negatives
               + [scene.person(pose="lying", invalid_torso=True)] * invalid)
    last = len(persons) - 1
    return scene.history([scene.frame(2.0 * k / last, [p]) for k, p in enumerate(persons)])


def test_below_80_percent_does_not_trigger(scene):
    detector = LyingDownDetector(DEVICE_ID)
    assert detector.detect(window(scene, 7, 3), scene.ns(2.0)) == []
    assert detector.active == {}


def test_exactly_80_percent_triggers(scene):
    (event,) = LyingDownDetector(DEVICE_ID).detect(window(scene, 8, 2), scene.ns(2.0))
    assert event.confidence == pytest.approx(0.8)


def test_only_valid_frames_in_last_2_seconds_count(scene):
    history = scene.history(
        [scene.frame(k * 0.1, [scene.person(pose="upright")]) for k in range(10)]               # t 0.0..0.9
        + [scene.frame(1.0 + k * 0.1, [scene.person(pose="lying")]) for k in range(20)]        # t 1.0..2.9
    )
    (event,) = LyingDownDetector(DEVICE_ID).detect(history, scene.ns(2.9))
    assert event.confidence == pytest.approx(20 / 21)  # window [0.9, 2.9]: one upright frame left


def test_return_to_normal_resets_and_later_lying_triggers_again(scene):
    detector = LyingDownDetector(DEVICE_ID)

    def pose_at(t):
        return [scene.person(pose="lying" if t < 4 or t >= 8 else "upright")]

    frames = scene.stream(0, 12, pose_at)
    events, history = [], scene.history([])
    for frame in frames:
        history.append(frame)
        if round((frame.ts_ns - scene.ns(0)) / 1e6) % 200 == 0:
            events += detector.detect(history, frame.ts_ns)
        if frame.ts_ns == scene.ns(7):
            assert detector.active == {}
    # First at the first full 2 s history; re-lying from t=8 reaches 33/41 lying at t=9.6.
    assert [round(e.timestamp - scene.ns(0) / 1e9, 2) for e in events] == [2.0, 9.6]


def test_stale_person_is_forgotten_after_5_seconds(scene):
    def present(start, end):
        return lambda t: [scene.person(pose="lying")] if start <= t < end else []

    short_gap = scene.stream(0, 10, lambda t: present(0, 3)(t) or present(6, 10)(t))   # unseen 3 s
    long_gap = scene.stream(0, 14, lambda t: present(0, 3)(t) or present(9, 14)(t))    # unseen 6 s
    assert len(lying_events(scene, short_gap)) == 1
    assert len(lying_events(scene, long_gap)) == 2


def test_people_are_tracked_independently(scene):
    frames = scene.stream(0, 4, lambda t: [scene.person(1, pose="lying"), scene.person(2, pose="upright")])
    assert [e.person_id for e in lying_events(scene, frames)] == [1]


def test_window_without_any_valid_frame_keeps_state(scene):
    detector = LyingDownDetector(DEVICE_ID)
    lying = scene.history([scene.frame(k / 20, [scene.person(pose="lying")]) for k in range(61)])
    (event,) = detector.detect(lying, scene.ns(3.0))
    # Required joints missing for the whole window [4, 6]: not evidence either way, state kept.
    invalid = scene.history([scene.frame(4 + k / 20, [scene.person(pose="lying", invalid_torso=True)]) for k in range(41)])
    assert detector.detect(invalid, scene.ns(6.0)) == []
    assert detector.active == {1: event}


def test_unknown_current_position_postpones_a_new_event_without_losing_it(scene):
    detector = LyingDownDetector(DEVICE_ID)
    few = tuple(range(2, 17))  # only the nose and left eye left: < 3 finite joints, map XY unknown
    # The newest frame has no position (and no lying vote) while the window is still 40/41 lying.
    frames = [scene.frame(k / 20, [scene.person(pose="lying")]) for k in range(40)]
    frames.append(scene.frame(2.0, [scene.person(pose="lying", missing=few)]))
    history = scene.history(frames)
    assert detector.detect(history, scene.ns(2.0)) == [] and detector.active == {}
    history.append(scene.frame(2.2, [scene.person(pose="lying")]))
    (event,) = detector.detect(history, scene.ns(2.2))
    assert event.timestamp == pytest.approx(scene.ns(2.2) / 1e9) and (event.x, event.y) == (2.0, 0.0)


# --- full 2.0 s history requirement ---

@pytest.mark.parametrize("history_sec", [0.2, 0.5, 1.0, 1.8])
def test_short_history_never_confirms_even_at_100_percent(scene, history_sec):
    detector = LyingDownDetector(DEVICE_ID)
    frames = scene.stream(0, history_sec, lambda t: [scene.person(pose="lying")])
    assert scene.run(detector, frames, EVAL_HZ) == []
    assert detector.active == {}


def test_confirms_once_full_2_second_history_exists(scene):
    events = lying_events(scene, scene.stream(0, 2.0, lambda t: [scene.person(pose="lying")]))
    assert len(events) == 1 and events[0].confidence == 1.0
    assert round(events[0].timestamp - scene.ns(0) / 1e9, 3) == 2.0


def test_invalid_observations_in_full_window_count_as_non_positive(scene):
    # 8 lying, 2 upright, 6 invalid over exactly 2.0 s: 8/16 = 0.5 (V2.0 excluded them: 8/10).
    assert LyingDownDetector(DEVICE_ID).detect(window(scene, 8, 2, invalid=6), scene.ns(2.0)) == []
    (event,) = LyingDownDetector(DEVICE_ID).detect(window(scene, 8, 0, invalid=2), scene.ns(2.0))
    assert event.confidence == pytest.approx(0.8)
