"""Temporal Resampler: map-frame XYZC payload -> ResamplerRouter -> NormalizedFrameQueue.

Every behavioural test drives the production path (ResamplerRouter.push -> TemporalResampler ->
ID stabilization -> joint repair -> interpolation -> NormalizedFrameQueue) with joint repair at its
default (enabled), unless a test explicitly isolates interpolation (`interpolation_only`). Unit tests pin
the exact scoring formulas. Joint repair itself is covered in test_joint_repair.py.
"""

import json
import math
import os

import pytest
import yaml

from temporal import UnknownDeviceError, parse_resampler_config
from temporal.frames import parse_map_frame
from temporal.track_stabilization import (
    ACCEPT_SCORE, MAX_SPEED_MPS, REJECTED, W_IOU, W_POSITION, W_VELOCITY, best_candidate, candidate_score,
    decide_id, iou_3d, pair_score, representative_xy, resolve_one_to_one, side_tracks, velocity_score,
)
from temporal import joint_repair
from transport import codec

from tests.temporal.raw_frames import (
    BASE_NS, BASE_S, RAW_CONFIG, at, frame, make, ms, offsets, person, run,
)

CONFIG_PATH = os.path.join(os.path.dirname(__file__), "..", "..", "config", "temporal_resampler.yaml")


# ----------------------------------------------------------------------------------------- helpers
@pytest.fixture
def interpolation_only(monkeypatch):
    """Isolate stage 2: these tests move single joints by metres to make the interpolation arithmetic
    exact, which the default-enabled joint repair would (correctly) treat as spikes and project."""
    monkeypatch.setattr(joint_repair, "JOINT_REPAIR_ENABLED", False)


def obs(t_ms, p):
    """(ts_ns, MapPerson) for unit tests."""
    parsed = parse_map_frame(frame(t_ms, [p]))
    return parsed.ts_ns, parsed.persons[0]


def walk(ids_at=None, t_end=2500, step=50, present=lambda t: True):
    """One person walking +x at 1 m/s; ids_at overrides the raw id at given times."""
    ids_at = ids_at or {}
    return [frame(t, [person(ids_at.get(t, 1), x=t / 1000.0)] if present(t) else [])
            for t in range(0, t_end + 1, step)]


# ---------------------------------------------------------------------- configuration and devices
def test_shipped_yaml_is_the_v1_1_config():
    with open(CONFIG_PATH) as fh:
        config = parse_resampler_config(yaml.safe_load(fh))
    assert (config.target_fps, config.queue_maxlen) == (20, 128)
    assert set(config.devices) == {"iot-01", "iot-02"}
    for device in config.devices.values():
        assert (device.raw_buffer_retention_ms, device.search_radius_ms) == (1500, 500)


@pytest.mark.parametrize("device, message", [
    ({"raw_buffer_retention_ms": 1499, "search_radius_ms": 500}, r">= 3 \* search_radius_ms"),
    ({"raw_buffer_retention_ms": 1500, "search_radius_ms": 0}, "positive int"),
    ({"raw_buffer_retention_ms": 1500}, "search_radius_ms"),
    ({"raw_buffer_retention_ms": 1500, "search_radius_ms": 500, "lookahead_ms": 1000}, "unknown keys"),
])
def test_invalid_device_config_is_rejected(device, message):
    with pytest.raises(ValueError, match=message):
        parse_resampler_config({**RAW_CONFIG, "devices": {"iot-01": device}})


def test_retention_of_exactly_three_radii_is_accepted():
    config = parse_resampler_config({**RAW_CONFIG, "devices": {"d": {"raw_buffer_retention_ms": 900,
                                                                      "search_radius_ms": 300}}})
    assert config.devices["d"].retention_ns == 3 * config.devices["d"].radius_ns


def test_missing_devices_section_is_rejected():
    with pytest.raises(ValueError, match="devices"):
        parse_resampler_config({"target_fps": 20, "queue_maxlen": 128})


def test_unknown_device_is_rejected_without_allocating_a_buffer():
    router, queue = make()
    with pytest.raises(UnknownDeviceError, match="iot-99"):
        router.push(frame(0, [person(1)], device="iot-99"))
    assert set(router.resamplers) == {"iot-01", "iot-02"} and len(queue) == 0


def test_devices_are_independent_with_identical_person_ids():
    frames = []
    for t in range(0, 1501, 50):
        frames.append(frame(t, [person(1, x=0.0)], device="iot-01"))
        frames.append(frame(t, [person(1, x=50.0)], device="iot-02"))
    frames.append(frame(1600, [], device="iot-01"))  # iot-01 runs ahead; iot-02 must not be affected
    out = run(frames)
    one = [o for o in out if o["device_id"] == "iot-01"]
    two = [o for o in out if o["device_id"] == "iot-02"]
    assert [o["frame_index"] for o in one] == list(range(len(one)))
    assert [o["frame_index"] for o in two] == list(range(len(two)))
    assert len(one) == len(two) + 2  # targets 550 and 600 released only on iot-01
    assert all(p["joints"][0][0] == pytest.approx(-0.2) for o in one for p in o["persons"])
    assert all(p["joints"][0][0] == pytest.approx(49.8) for o in two for p in o["persons"])


# -------------------------------------------------------------------------- structural validation
@pytest.mark.parametrize("mutate, message", [
    (lambda p: p["joints"].__setitem__(0, [1.0, 2.0, 0.9]), r"\[X, Y, Z, confidence\]"),  # legacy triple
    (lambda p: p["joints"].__setitem__(0, [1.0, None, 0.0, 0.9]), "all null"),
    (lambda p: p["joints"].__setitem__(0, [1.0, 2.0, 3.0, None]), "confidence"),
    (lambda p: p["joints"].__setitem__(0, [1.0, 2.0, float("nan"), 0.9]), "finite"),
    (lambda p: p["joints"].pop(), "exactly 17"),
    (lambda p: p.__setitem__("person_id", True), "person_id"),
])
def test_malformed_payload_is_rejected(mutate, message):
    p = person(1)
    mutate(p)
    router, queue = make()
    with pytest.raises(ValueError, match=message):
        router.push(frame(0, [p]))
    assert len(queue) == 0


def test_negative_person_ids_are_dropped_like_v1():
    out = run([frame(t, [person(-1, x=5.0), person(2)]) for t in range(0, 1001, 50)])
    assert [p["person_id"] for p in at(out, 0)["persons"]] == [2]


def test_legacy_fields_are_not_required_and_not_emitted():
    p = person(1)
    p["bbox"], p["position"] = [1, 2, 3, 4], [9.0, 9.0]  # ignored if present
    out = run([frame(t, [p]) for t in range(0, 1001, 50)])
    assert set(out[0]["persons"][0]) == {"person_id", "score", "joints", "connections"}


# ------------------------------------------------------------------------------- stage 2 / output
def test_exact_frame_preserves_measured_values_missing_slots_and_score():
    p = person(4, x=1.0, score=0.66, conf=0.41, missing=(2, 9))
    out = run([frame(t, [p]) for t in range(0, 1001, 50)])
    (q,) = at(out, 0)["persons"]
    assert q["person_id"] == 4 and q["score"] == 0.66
    assert q["joints"] == p["joints"]  # including [None, None, None, 0.12]
    assert q["joints"][2] == [None, None, None, 0.12]


def test_interpolation_is_linear_in_source_time_with_min_confidence_and_mean_score(interpolation_only):
    a = person(1, score=0.6, overrides={0: [0.0, 0.0, 0.0, 0.8]})
    b = person(1, score=0.9, overrides={0: [1.0, 2.0, 3.0, 0.5]})
    out = run([frame(0, [a]), frame(100, [b]), frame(1100, [])])
    (q,) = at(out, 50)["persons"]
    assert q["joints"][0] == pytest.approx([0.5, 1.0, 1.5, 0.5])
    assert q["score"] == pytest.approx(0.75)


def test_each_joint_uses_its_own_nearest_valid_endpoints(interpolation_only):
    left_far = person(1, score=0.2, overrides={3: [0.0, 0.0, 0.0, 0.9]})
    left_near = person(1, score=0.6, missing=(3,))           # joint 3 missing at the nearest left person
    right = person(1, score=0.8, overrides={3: [2.0, 0.0, 0.0, 0.7]})
    out = run([frame(0, [left_far]), frame(100, [left_near]), frame(200, [right]), frame(1200, [])])
    (q,) = at(out, 150)["persons"]
    assert q["joints"][3] == pytest.approx([1.5, 0.0, 0.0, 0.7])  # 0 ms -> 200 ms, alpha = 0.75
    assert q["joints"][0][:3] == pytest.approx(left_near["joints"][0][:3])  # same pose at 100 and 200
    assert q["score"] == pytest.approx((0.6 + 0.8) / 2)  # nearest bracketing PERSONS, not joint endpoints


def test_joint_missing_on_one_side_is_null_with_zero_confidence():
    out = run([frame(0, [person(1)]), frame(100, [person(1, missing=(5,))]), frame(1100, [])])
    (q,) = at(out, 50)["persons"]
    assert q["joints"][5] == [None, None, None, 0.0]


def test_endpoints_beyond_the_radius_are_not_used_and_nothing_is_extrapolated():
    out = run([frame(0, [person(1)]), frame(1100, [person(1)]), frame(2200, [])])
    assert at(out, 0)["persons"] != [] and at(out, 1100)["persons"] != []
    # Between the two measurements one endpoint is always more than R = 500 ms away.
    assert all(o["persons"] == [] for o in out if 0 < ms(o) < 1100)
    assert at(out, 500)["persons"] == [] and at(out, 600)["persons"] == []  # one side exactly 500 is not enough


def test_empty_frames_are_emitted_on_the_grid():
    out = run([frame(t, []) for t in range(0, 1501, 100)])
    assert [ms(o) for o in out] == [50.0 * k for k in range(11)]
    assert all(o["persons"] == [] for o in out)


def test_one_valid_joint_is_enough_and_zero_valid_joints_is_not():
    only_nose = person(1, missing=tuple(range(1, 17)))
    nobody = person(2, x=3.0, missing=tuple(range(17)))
    out = run([frame(t, [only_nose, nobody]) for t in range(0, 1001, 50)])
    persons = at(out, 0)["persons"]
    assert [p["person_id"] for p in persons] == [1]
    assert len(persons[0]["joints"]) == 17


def test_low_rate_input_produces_the_20_hz_source_time_grid():
    out = run([frame(t, [person(1, x=t / 1000.0)]) for t in range(0, 2001, 200)])  # 5 Hz
    assert [ms(o) for o in out] == [50.0 * k for k in range(21)]  # due while target + 2R <= 2000
    assert [o["frame_index"] for o in out] == list(range(21))
    q = at(out, 50)["persons"][0]
    assert q["joints"][0][0] == pytest.approx(-0.2 + 0.05)  # 1 m/s between the 0 and 200 ms frames


# ------------------------------------------------------------------ segments, gaps and late frames
def test_gap_longer_than_retention_reanchors_the_grid_without_backfill():
    first = [frame(t, [person(1, x=t / 1000.0)]) for t in range(0, 1001, 50)]
    second = [frame(t, [person(1, x=t / 1000.0)]) for t in range(2600, 4001, 50)]   # 1600 ms > 1500 ms gap
    out = run(first + second)
    assert [ms(o) for o in out] == [0.0] + [2600.0 + 50 * k for k in range(9)]       # anchor = resumed frame
    assert [o["frame_index"] for o in out] == list(range(len(out)))                  # index never resets


def test_gap_within_retention_keeps_the_grid_and_empties_unbracketed_targets():
    frames = [frame(t, [person(1)]) for t in range(0, 501, 50)] + \
             [frame(t, [person(1)]) for t in range(1700, 3001, 50)]                  # 1200 ms gap <= 1500 ms
    out = run(frames)
    assert [ms(o) for o in out] == [50.0 * k for k in range(41)]                     # due while t + 2R <= 3000
    assert at(out, 500)["persons"] and at(out, 1700)["persons"]
    assert all(o["persons"] == [] for o in out if 500 < ms(o) < 1700)                # one endpoint > R away


def test_gap_shorter_than_the_radius_is_interpolated_across():
    out = run([frame(t, [person(1, x=t / 1000.0)]) for t in (0, 50, 400, 450, 500, 550, 600, 1500)])
    (q,) = at(out, 200)["persons"]
    assert q["joints"][0][0] == pytest.approx(-0.2 + 0.2)                            # between 50 and 400 ms


def test_late_frame_within_retention_does_not_rebuild_emitted_targets():
    router, queue = make()
    for t in range(0, 1501, 50):
        router.push(frame(t, [person(1)]))
    assert [ms(o) for o in queue.drain()] == [50.0 * k for k in range(11)]
    assert router.push(frame(20, [person(1, x=5.0)])) == 0                           # buffered, nothing re-emitted
    assert len(queue) == 0


def test_boundary_300_800_1300_1800():
    """Target 800, R = 500: endpoints 300 and 1300, ID evidence for 1300 through 1800, retention 1500."""
    router, queue = make()
    router.push(frame(300, [person(1, x=0.0, score=0.4)]))
    router.push(frame(1300, [person(1, x=1.0, score=0.8)]))
    router.push(frame(1799, []))
    assert 800.0 not in [ms(o) for o in queue.drain()]  # 1300's ID evidence is not complete yet
    released = router.push(frame(1800, []))
    out = queue.drain()
    assert [ms(o) for o in out][-1] == 800.0 and released == len(out)
    resampler = router.resamplers["iot-01"]
    assert resampler._buffer.snapshot(float("-inf"), float("inf"))[0].ts_ns == BASE_NS + 300 * 1_000_000
    (q,) = out[-1]["persons"]
    assert q["joints"][0][0] == pytest.approx(-0.2 + 0.5)    # alpha = 0.5 between 300 and 1300
    assert q["score"] == pytest.approx(0.6)


def test_duplicate_timestamps_do_not_crash_or_change_results():
    frames = walk(t_end=1500)
    doubled = [f for f in frames for _ in (0, 1)]
    router, queue = make()
    for f in doubled:
        router.push(f)
    assert queue.drain() == run(frames)
    assert router.resamplers["iot-01"].duplicates == len(frames)


def test_many_targets_released_by_one_push_are_deterministic_and_ordered():
    frames = [frame(0, [person(1)]), frame(400, [person(1, x=0.4)]), frame(1500, [])]
    first, second = run(frames), run(frames)
    assert first == second
    assert [ms(o) for o in first] == sorted(ms(o) for o in first)


# --------------------------------------------------------------------- stage 1 through the queue
def test_transient_switch_with_strong_bilateral_support_is_repaired():
    out = run(walk(ids_at={1000: 7}))
    assert [p["person_id"] for p in at(out, 1000)["persons"]] == [1]
    assert {p["person_id"] for o in out for p in o["persons"]} == {1}


def test_one_sided_support_does_not_rename():
    # Track 1 ends with a raw id 7 at 1000 ms and nobody afterwards: only past evidence for 7 -> 1.
    out = run(walk(ids_at={1000: 7}, present=lambda t: t <= 1000))
    assert [p["person_id"] for p in at(out, 1000)["persons"]] == [7]
    assert decide_id(7, (1, 0.95), None) == (7, 0.0)
    assert decide_id(7, None, (1, 0.95)) == (7, 0.0)


def test_lasting_id_change_keeps_the_new_raw_id():
    out = run(walk(ids_at={t: 7 for t in range(1000, 2501, 50)}))
    assert [p["person_id"] for p in at(out, 1000)["persons"]] == [7]


def test_repairs_do_not_cascade_into_later_evidence():
    router, queue = make()
    for f in walk(ids_at={1000: 7}):
        router.push(f)
    out = queue.drain()
    assert [p["person_id"] for p in at(out, 1000)["persons"]] == [1]
    # The raw observation keeps raw_id 7 as evidence for its neighbours; only the cached stable ID changed.
    resampler = router.resamplers["iot-01"]
    raw = [f for f in resampler._buffer.snapshot(float("-inf"), float("inf")) if f.ts_ns == BASE_NS + 10**9]
    assert raw[0].persons[0].person_id == 7 and resampler._stable_ids.get(BASE_NS + 10**9, (1,)) == (1,)


def test_two_consecutive_glitches_are_not_bootstrapped_into_a_repair():
    # Raw 7 at 1050 is the strongest future evidence for the raw 7 at 1000 (and vice versa): sides conflict.
    out = run(walk(ids_at={1000: 7, 1050: 7}))
    ids = {ms(o): [p["person_id"] for p in o["persons"]] for o in out}
    assert ids[1000] == ids[1050] == [7]


# ----------------------------------------------------------------------------- scoring formulas
def test_representative_xy_is_the_coordinate_wise_median_of_valid_joints():
    p = parse_map_frame(frame(0, [person(1, overrides={0: [100.0, -100.0, 0.0, 0.9]})])).persons[0]
    xs = sorted([100.0] + [offsets(i)[0] for i in range(1, 17)])
    ys = sorted([-100.0] + [offsets(i)[1] for i in range(1, 17)])
    assert representative_xy(p) == pytest.approx((xs[8], ys[8]))
    empty = parse_map_frame(frame(0, [person(1, missing=tuple(range(17)))])).persons[0]
    assert representative_xy(empty) is None


def test_speed_gate_matches_v1_limit():
    current = obs(0, person(1, x=0.0))
    assert MAX_SPEED_MPS == 5.0
    assert pair_score(current, obs(-100, person(1, x=-0.49))) not in (None, REJECTED)
    assert pair_score(current, obs(-100, person(1, x=-0.51))) is REJECTED
    track = [obs(-50, person(1, x=-0.05)), obs(-100, person(1, x=-0.51))]
    assert candidate_score(current, track) is REJECTED  # one failing pair rejects the candidate (V1)


def test_velocity_prediction_and_score():
    previous, evidence = obs(-100, person(1, x=-0.1)), obs(-50, person(1, x=-0.05))
    assert velocity_score(previous, evidence, obs(0, person(1, x=0.0))) == pytest.approx(1.0)
    assert velocity_score(previous, evidence, obs(0, person(1, x=0.5))) == pytest.approx(0.75)
    assert velocity_score(evidence, evidence, obs(0, person(1))) is None  # zero time difference


def test_pair_score_renormalizes_available_weights():
    current = obs(0, person(1, x=0.0))
    evidence, previous = obs(-50, person(1, x=-0.05)), obs(-100, person(1, x=-0.1))
    s_iou = iou_3d(current[1], evidence[1])
    assert pair_score(current, evidence) == pytest.approx((W_POSITION + W_IOU * s_iou) / (W_POSITION + W_IOU))
    assert pair_score(current, evidence, previous) == pytest.approx(W_POSITION + W_VELOCITY + W_IOU * s_iou)
    assert pair_score(current, obs(0, person(1))) is None  # zero time difference


def test_position_only_pairs_are_left_out_of_the_mean():
    current = obs(0, person(1, x=0.0))
    near = obs(-50, person(1, x=-0.05))
    two_joints = obs(-100, person(1, x=-0.1, missing=tuple(range(2, 17))))  # < 3 shared joints, no previous
    assert pair_score(current, two_joints) is None
    assert candidate_score(current, [near, two_joints]) == pytest.approx(pair_score(current, near, two_joints))
    assert candidate_score(current, [two_joints]) is None


def test_zero_iou_is_evidence_not_missing():
    current = obs(0, person(1, x=0.0))
    far = obs(-200, person(1, x=-0.9))  # 4.5 m/s passes the gate, boxes disjoint
    assert iou_3d(current[1], far[1]) == 0.0
    assert pair_score(current, far) == pytest.approx(W_POSITION / (W_POSITION + W_IOU))


def test_exact_tie_prefers_the_higher_raw_id_like_v1():
    current = obs(0, person(5, x=0.0))
    twins = parse_map_frame(frame(-50, [person(3, x=-0.05), person(8, x=-0.05)]))
    best = best_candidate(current, [twins])
    assert best[0] == 8 and best[1] >= ACCEPT_SCORE


def test_duplicate_id_and_timestamp_votes_once():
    dup = parse_map_frame(frame(-50, [person(3, x=-0.05), person(3, x=-0.05)]))
    assert [len(t) for t in side_tracks(0, [dup]).values()] == [1]


def test_same_frame_collisions_follow_v1():
    persons = parse_map_frame(frame(0, [person(10, score=0.6), person(11, x=0.05, score=0.9)])).persons
    assert resolve_one_to_one(persons, [(1, 0.80), (1, 0.90)]) == [10, 1]       # best claim wins, other raw
    persons = parse_map_frame(frame(0, [person(1, score=0.6), person(10, x=0.05, score=0.9)])).persons
    assert resolve_one_to_one(persons, [(1, 0.0), (1, 0.90)]) == [None, 1]      # residual collision: drop


def test_same_frame_collision_through_the_queue_never_duplicates_ids():
    frames = run([frame(t, [person(1, x=t / 1000.0)] + ([person(7, x=t / 1000.0 + 0.02)] if t == 1000 else []))
                  for t in range(0, 2501, 50)])
    ids = [p["person_id"] for p in at(frames, 1000)["persons"]]
    assert len(ids) == len(set(ids)) and 1 in ids


# --------------------------------------------------------------------------------- 3D IoU rules
def iou_persons(a_joints, b_joints):
    def mk(joints):
        filled = [[None, None, None, 0.1]] * 17
        for i, j in joints.items():
            filled = filled[:i] + [list(j) + [0.9]] + filled[i + 1:]
        return parse_map_frame(frame(0, [{"person_id": 1, "score": 0.9, "joints": filled}])).persons[0]
    return iou_3d(mk(a_joints), mk(b_joints))


def test_iou_needs_three_shared_joints():
    a = {0: (0, 0, 0), 1: (1, 1, 1), 2: (0.5, 0.5, 0.5)}
    b = {0: (0, 0, 0), 1: (1, 1, 1), 3: (0.5, 0.5, 0.5)}
    assert iou_persons(a, b) is None


def test_iou_uses_only_the_shared_indices():
    a = {0: (0, 0, 0), 1: (1, 1, 1), 2: (0.5, 0.5, 0.5), 9: (50, 50, 50)}  # 9 not shared: must not grow a's box
    b = {0: (0, 0, 0), 1: (1, 1, 1), 2: (0.2, 0.2, 0.2)}
    assert iou_persons(a, b) == pytest.approx(1.0)


def test_iou_zero_union_is_unavailable_and_disjoint_is_zero():
    flat = {0: (0, 0, 0), 1: (1, 0, 0), 2: (2, 0, 0)}  # zero-volume boxes on both sides
    assert iou_persons(flat, flat) is None
    a = {0: (0, 0, 0), 1: (1, 1, 1), 2: (0.5, 0.5, 0.5)}
    b = {0: (5, 5, 5), 1: (6, 6, 6), 2: (5.5, 5.5, 5.5)}
    assert iou_persons(a, b) == 0.0
    half = {0: (0.5, 0, 0), 1: (1.5, 1, 1), 2: (1, 0.5, 0.5)}
    assert iou_persons(a, half) == pytest.approx(0.5 / 1.5)


# ---------------------------------------------------------------------- agreed JSON payload -> queue
PAYLOAD = """{
  "device_id": "iot-02", "timestamp": %.3f, "frame_index": %d,
  "persons": [{
    "person_id": 3, "score": 0.88,
    "joints": [%s],
    "connections": [[15, 13], [13, 11], [16, 14], [14, 12], [11, 12], [5, 11], [6, 12], [5, 6], [5, 7],
                    [6, 8], [7, 9], [8, 10], [1, 2], [0, 1], [0, 2], [1, 3], [2, 4], [3, 5], [4, 6]]
  }]
}"""


def test_agreed_json_payload_reaches_the_normalized_queue():
    router, queue = make()
    for k, t in enumerate(range(0, 1101, 100)):  # 10 Hz
        x = 2.0 + t / 1000.0
        joints = ", ".join(
            "[null, null, null, 0.18]" if i == 4 else f"[{x + offsets(i)[0]:.3f}, {-1 + offsets(i)[1]:.3f}, "
                                                      f"{offsets(i)[2]:.3f}, 0.93]"
            for i in range(17))
        data = (PAYLOAD % (BASE_S + t / 1000.0, k, joints)).encode("utf-8")
        router.push(codec.decode_skeleton(data))

    out = queue.drain()
    assert [ms(o) for o in out] == [0.0, 50.0, 100.0]  # due while target + 2R <= 1100
    exact, mid, _ = out
    assert exact["device_id"] == "iot-02" and exact["frame_index"] == 0
    (p,) = exact["persons"]
    assert p["person_id"] == 3 and p["score"] == 0.88 and len(p["joints"]) == 17
    assert p["joints"][4] == [None, None, None, 0.18]
    (q,) = mid["persons"]
    assert q["joints"][0] == pytest.approx([1.85, -1.1, 0.0, 0.93])
    assert q["joints"][4] == [None, None, None, 0.0]
    text = json.dumps(mid, allow_nan=False)  # null, never NaN
    assert '"joints": [[1.85' in text and "null, null, null, 0.0" in text
    assert not math.isnan(q["score"])


# ------------------------------------------------------------------------ production entry point
class _EntryPointTransport:
    """Just what main.run() touches, fed from a list of raw frames."""

    def __init__(self, frames):
        self.frames = frames

    def on_anomaly_resolved(self, callback):
        pass

    def on_device_state(self, callback, device_id="*"):
        pass  # No camera health input in these tests.

    def device_state(self, device_id, max_age_sec=None):
        return None  # No device state received (V1.2 FOV filter skipped, V1.1 behaviour).

    def subscribe_skeletons(self, device_id="*"):
        yield from self.frames


def test_main_run_routes_v1_1_frames_and_rejects_unknown_devices(capsys):
    import main

    frames = [frame(t, [person(1, x=t / 1000.0)]) for t in range(0, 1501, 50)]
    frames.insert(3, frame(150, [person(1)], device="tower-x"))
    main.run(_EntryPointTransport(frames), RAW_CONFIG, zones={}, clock=lambda: 0.0)
    log = capsys.readouterr().out
    assert "rejecting skeleton frame" in log and "'tower-x'" in log
    # V2.1 detectors read V1.1 normalized frames directly: no skipping, no internal error.
    assert "internal error" not in log and "cannot read" not in log
