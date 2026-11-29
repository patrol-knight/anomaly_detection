"""Temporal Resampler V1.2: per-device person FOV keep-mask between ID stabilization and interpolation.

Behavioural tests drive the production path (ResamplerRouter.push -> TemporalResampler -> queue) with
an injected device-state provider; V1.1 (no provider) is the reference for every fail-open case.
"""

import logging
import math
import time

import pytest

from temporal import NormalizedFrameQueue, ResamplerRouter, parse_resampler_config
from temporal import fov
from temporal.config import DEFAULT_FOV_DEG, DEFAULT_FOV_RANGE_M
from temporal.frames import NS_PER_SEC, to_ns
from temporal.fov import camera_pose, in_fov, keep_mask
from temporal.frames import MapPerson
from transport import ZenohTransport

BASE_S = 1_725_000_000
BASE_NS = BASE_S * NS_PER_SEC
GRID_NS = NS_PER_SEC // 20
RAW_CONFIG = {
    "target_fps": 20, "queue_maxlen": 1024,
    "devices": {
        "iot-01": {"raw_buffer_retention_ms": 1500, "search_radius_ms": 500},
        "iot-02": {"raw_buffer_retention_ms": 1500, "search_radius_ms": 500},
    },
}
COCO = [[15, 13], [13, 11], [16, 14], [14, 12], [11, 12], [5, 11], [6, 12], [5, 6], [5, 7], [6, 8],
        [7, 9], [8, 10], [1, 2], [0, 1], [0, 2], [1, 3], [2, 4], [3, 5], [4, 6]]
HALF = math.radians(60.0)


# ----------------------------------------------------------------------------------------- helpers
def offsets(i):
    """Same body as the V1.1 tests; the per-axis median offset is exactly 0, so the person XY is (x, y)."""
    return (0.1 * (i % 5) - 0.2, 0.1 * (i % 3) - 0.1, 0.1 * i)


def person(pid, x=0.0, y=0.0, score=0.9, conf=0.9, missing=()):
    joints = []
    for i in range(17):
        if i in missing:
            joints.append([None, None, None, 0.12])
        else:
            dx, dy, dz = offsets(i)
            joints.append([x + dx, y + dy, dz, conf])
    return {"person_id": pid, "score": score, "joints": joints, "connections": COCO}


def frame(t_ms, persons=(), device="iot-01"):
    return {"device_id": device, "timestamp": BASE_S + t_ms / 1000.0, "frame_index": 0, "persons": list(persons)}


def state(device="iot-01", x=0.0, y=0.0, yaw=0.0, frame_id="map"):
    return {"device_id": device, "pose": {"frame_id": frame_id, "x": x, "y": y, "yaw": yaw},
            "timestamp": 1.0, "type": "iot", "status": {"fov_deg": 10.0, "fov_range_m": 0.5}}


class Provider:
    """Records every lookup. `respond(device_id, call_index)` returns the state or raises."""

    def __init__(self, respond):
        self.respond = respond
        self.calls = []

    def __call__(self, device_id):
        self.calls.append(device_id)
        return self.respond(device_id, len(self.calls) - 1)


def fixed(value):
    return Provider(lambda device_id, k: value(device_id) if callable(value) else value)


def make(provider=None, config=RAW_CONFIG):
    queue = NormalizedFrameQueue(maxlen=config["queue_maxlen"])
    return ResamplerRouter(parse_resampler_config(config), queue, state_provider=provider), queue


def run(frames, provider=None, config=RAW_CONFIG):
    router, queue = make(provider, config)
    for f in frames:
        router.push(f)
    return queue.drain()


def ms(out) -> float:
    return (to_ns(out["timestamp"]) - BASE_NS) / 1_000_000


def at(outputs, t_ms, device="iot-01"):
    (match,) = [o for o in outputs if o["device_id"] == device and ms(o) == t_ms]
    return match


def ids(out):
    return [p["person_id"] for p in out["persons"]]


def scene(t_end=2500, step=50):
    """Person 1 in front of the camera (kept), person 2 behind it (dropped), person 3 with no valid joint."""
    return [frame(t, [person(1, x=3.0 + t / 1000.0), person(2, x=-4.0), person(3, missing=range(17))])
            for t in range(0, t_end + 1, step)]


def map_person(x, y, missing=()):
    joints = tuple((None, None, None, 0.1) if i in missing else (x, y, 0.1 * i, 0.9) for i in range(17))
    return MapPerson(person_id=1, score=0.9, joints=joints, connections=None)


# ------------------------------------------------------------------------------------ configuration
def test_shipped_yaml_carries_the_v1_2_fov_defaults():
    import os, yaml
    path = os.path.join(os.path.dirname(__file__), "..", "..", "config", "temporal_resampler.yaml")
    with open(path) as fh:
        config = parse_resampler_config(yaml.safe_load(fh))
    for device in config.devices.values():
        assert (device.fov_deg, device.fov_range_m) == (120.0, 8.0)
        assert (device.raw_buffer_retention_ms, device.search_radius_ms) == (1500, 500)


def test_fov_keys_default_and_override_independently():
    config = parse_resampler_config({**RAW_CONFIG, "devices": {
        "a": {"raw_buffer_retention_ms": 1500, "search_radius_ms": 500},
        "b": {"raw_buffer_retention_ms": 1500, "search_radius_ms": 500, "fov_deg": 90},
        "c": {"raw_buffer_retention_ms": 1500, "search_radius_ms": 500, "fov_range_m": 4.5},
        "d": {"raw_buffer_retention_ms": 1500, "search_radius_ms": 500, "fov_deg": 360, "fov_range_m": 0.1},
    }})
    got = {d: (c.fov_deg, c.fov_range_m) for d, c in config.devices.items()}
    assert got == {"a": (DEFAULT_FOV_DEG, DEFAULT_FOV_RANGE_M), "b": (90.0, 8.0), "c": (120.0, 4.5), "d": (360.0, 0.1)}
    assert (DEFAULT_FOV_DEG, DEFAULT_FOV_RANGE_M) == (120.0, 8.0)


@pytest.mark.parametrize("key, value, message", [
    ("fov_deg", 0, r"\(0, 360\]"), ("fov_deg", -10, r"\(0, 360\]"), ("fov_deg", 360.5, r"\(0, 360\]"),
    ("fov_deg", float("nan"), "finite"), ("fov_deg", float("inf"), "finite"), ("fov_deg", "120", "finite"),
    ("fov_deg", True, "finite"), ("fov_deg", None, "finite"),
    ("fov_range_m", 0, "> 0"), ("fov_range_m", -1.0, "> 0"), ("fov_range_m", float("inf"), "finite"),
    ("fov_range_m", "8", "finite"),
])
def test_invalid_fov_config_is_rejected(key, value, message):
    device = {"raw_buffer_retention_ms": 1500, "search_radius_ms": 500, key: value}
    with pytest.raises(ValueError, match=message):
        parse_resampler_config({**RAW_CONFIG, "devices": {"iot-01": device}})


def test_other_new_keys_are_still_rejected():
    device = {"raw_buffer_retention_ms": 1500, "search_radius_ms": 500, "fov_enabled": True}
    with pytest.raises(ValueError, match="unknown keys"):
        parse_resampler_config({**RAW_CONFIG, "devices": {"iot-01": device}})


# ------------------------------------------------------------------------------------- geometry
@pytest.mark.parametrize("cx, cy", [(0.0, 0.0), (-50.0, 65.0), (12.5, -3.0)])
@pytest.mark.parametrize("yaw", [0.0, 0.7, -2.0, math.pi, -math.pi, 7.5 * math.pi, -11.0, 100.0])
def test_sector_boundaries_are_inclusive_for_any_pose(cx, cy, yaw):
    pose = (cx, cy, yaw)

    def point(distance, angle):
        return (cx + distance * math.cos(yaw + angle), cy + distance * math.sin(yaw + angle))

    for angle in (0.0, HALF, -HALF, 0.5 * HALF):
        assert in_fov(point(8.0, angle), pose, 120.0, 8.0)          # exactly 8 m, exactly +-60 deg
        assert in_fov(point(2.0, angle), pose, 120.0, 8.0)
    assert not in_fov(point(8.0 + 1e-6, 0.0), pose, 120.0, 8.0)    # just beyond the range
    assert not in_fov(point(5.0, HALF + 1e-6), pose, 120.0, 8.0)   # just beyond either angle
    assert not in_fov(point(5.0, -HALF - 1e-6), pose, 120.0, 8.0)
    assert not in_fov(point(5.0, math.radians(61.0)), pose, 120.0, 8.0)
    assert not in_fov(point(3.0, math.pi), pose, 120.0, 8.0)       # behind the camera
    assert in_fov((cx, cy), pose, 120.0, 8.0)                       # at the camera itself


def test_sector_parameters_are_the_device_ones():
    pose = (0.0, 0.0, 0.0)
    assert in_fov((5.0, 2.0), pose, 120.0, 8.0) and not in_fov((5.0, 2.0), pose, 120.0, 3.0)
    assert not in_fov((1.0, 1.0), pose, 60.0, 8.0) and in_fov((1.0, 1.0), pose, 90.0, 8.0)
    assert in_fov((-3.0, 0.0), pose, 360.0, 8.0)  # 360 deg: only the range limits


def test_keep_mask_judges_whole_persons_by_median_xy_and_keeps_jointless_ones():
    pose = (-50.0, 65.0, -math.pi / 2)  # looking along map -y
    persons = [
        map_person(-50.0, 60.0),                       # 5 m straight ahead
        map_person(-50.0, 70.0),                       # behind
        map_person(-50.0, 50.0),                       # 15 m ahead: out of range
        map_person(-48.0, 61.0, missing=range(0, 12)), # 5 valid joints, still inside
        map_person(0.0, 0.0, missing=range(17)),       # no valid XYZ: kept, V1.1 decides
    ]
    assert keep_mask(persons, pose, 120.0, 8.0) == (True, False, False, True, True)
    assert keep_mask([], pose, 120.0, 8.0) == ()


def test_median_xy_ignores_outlier_joints():
    joints = [(4.0, 0.0, 0.1, 0.9)] * 14 + [(-30.0, 0.0, 0.1, 0.9)] * 3  # three wild joints behind
    p = MapPerson(1, 0.9, tuple(joints), None)
    assert keep_mask([p], (0.0, 0.0, 0.0), 120.0, 8.0) == (True,)


# ---------------------------------------------------------------------------------- device state
def test_valid_state_gives_the_pose_and_ignores_status_fov():
    assert camera_pose("iot-01", state(x=-50.0, y=65, yaw=-1.0)) == ((-50.0, 65.0, -1.0), None)


@pytest.mark.parametrize("bad, reason", [
    (None, "device state unavailable"),
    ("not a dict", "malformed device state"),
    ({**state(), "device_id": "iot-02"}, "device id mismatch"),
    ({"device_id": "iot-01", "timestamp": 1.0}, "device pose missing"),
    ({**state(), "pose": None}, "device pose missing"),
    ({**state(), "pose": [0.0, 0.0, 0.0]}, "malformed device pose"),
    (state(frame_id="odom"), "invalid frame_id 'odom'"),
    ({**state(), "pose": {"x": 0.0, "y": 0.0, "yaw": 0.0}}, "invalid frame_id None"),
    ({**state(), "pose": {"frame_id": "map", "y": 0.0, "yaw": 0.0}}, "invalid x"),
    (state(x="1.0"), "invalid x"),
    (state(x=True), "invalid x"),
    (state(x=float("nan")), "invalid x"),
    (state(y=float("inf")), "invalid y"),
    (state(y=None), "invalid y"),
    (state(yaw=float("nan")), "invalid yaw"),
    (state(yaw=-float("inf")), "invalid yaw"),
    ({**state(), "pose": {"frame_id": "map", "x": 0.0, "y": 0.0}}, "invalid yaw"),
])
def test_invalid_state_skips_filtering_with_the_reason(bad, reason, caplog):
    assert camera_pose("iot-01", bad)[0] is None and reason in camera_pose("iot-01", bad)[1]

    frames = scene(1500)
    caplog.set_level(logging.WARNING, logger="temporal.fov")
    provider = fixed(bad)
    router, queue = make(provider)
    for f in frames:
        router.push(f)
    assert queue.drain() == run(frames)                      # every V1.1 observation, nothing filtered
    assert router.resamplers["iot-01"]._fov_keep == {}
    assert len(provider.calls) == len(frames)
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert warnings and all(m.startswith(f"FOV filter skipped for iot-01: {reason}") for m in warnings)
    assert len(warnings) == 1                                # one condition, one warning (throttled)


def test_lookup_exception_fails_open_and_warns(caplog):
    def boom(device_id, k):
        raise ConnectionError("cache gone")

    frames = scene(1500)
    caplog.set_level(logging.WARNING, logger="temporal.fov")
    assert run(frames, Provider(boom)) == run(frames)
    (message,) = [r.getMessage() for r in caplog.records]
    assert message.startswith("FOV filter skipped for iot-01: device state lookup failed")
    assert "cache gone" in message


def test_stale_state_from_the_real_transport_cache_skips_filtering():
    transport = ZenohTransport()
    transport._session = object()  # device_state() only needs a session to exist; no network.
    provider = Provider(lambda d, k: transport.device_state(d, max_age_sec=2.0))
    frames = scene(1500)
    filtered = run(frames, fixed(state()))
    assert filtered != run(frames)

    transport._device_states["iot-01"] = (state(), time.monotonic())        # fresh: filtering applies
    assert run(frames, provider) == filtered
    transport._device_states["iot-01"] = (state(), time.monotonic() - 3.0)  # stale: V1.1
    assert run(frames, provider) == run(frames)
    del transport._device_states["iot-01"]                                  # never received: V1.1
    assert run(frames, provider) == run(frames)


def test_state_recovering_mid_stream_filters_only_the_frames_with_a_pose(caplog):
    frames = scene(2500)
    good_from = 20
    provider = Provider(lambda d, k: state() if k >= good_from else None)
    caplog.set_level(logging.INFO, logger="temporal.fov")
    router, queue = make(provider)
    for f in frames:
        router.push(f)
    keep = router.resamplers["iot-01"]._fov_keep
    assert keep and all(ts >= to_ns(frames[good_from]["timestamp"]) for ts in keep)
    messages = [r.getMessage() for r in caplog.records]
    assert messages == ["FOV filter skipped for iot-01: device state unavailable", "FOV filter resumed for iot-01"]


def test_warnings_are_throttled_per_condition():
    now = [0.0]
    warnings = fov.SkipWarnings("iot-01", clock=lambda: now[0])
    records = []
    handler = logging.Handler()
    handler.emit = lambda record: records.append(record.getMessage())
    fov.logger.addHandler(handler)
    try:
        for _ in range(50):
            warnings.skipped("device state unavailable")
        now[0] = fov.WARNING_REPEAT_SEC
        warnings.skipped("device state unavailable")
        warnings.skipped("invalid yaw")
    finally:
        fov.logger.removeHandler(handler)
    assert records == [
        "FOV filter skipped for iot-01: device state unavailable",
        "FOV filter skipped for iot-01: device state unavailable "
        "(49 more frame(s) skipped for this reason since the last warning)",
        "FOV filter skipped for iot-01: invalid yaw",
    ]


# ------------------------------------------------------------------------------- pipeline: lookups
def test_exactly_one_lookup_per_accepted_frame():
    provider = fixed(state())
    router, queue = make(provider)
    accepted = 0
    for t in range(0, 3001, 50):
        router.push(frame(t, [person(1, x=3.0)]))
        accepted += 1
        assert len(provider.calls) == accepted       # never more, however many targets / IDs finalize
    router.push(frame(1500, [person(1, x=3.0)]))     # duplicate timestamp: ignored
    router.push(frame(100, [person(1, x=3.0)]))      # older than the retention cutoff: refused
    with pytest.raises(ValueError):
        router.push(frame(3050, [{"person_id": 1}]))  # malformed: rejected before buffering
    assert len(provider.calls) == accepted and set(provider.calls) == {"iot-01"}
    assert router.resamplers["iot-01"].duplicates == 1


def test_lookups_use_the_frame_device_id():
    provider = fixed(lambda d: state(device=d))
    frames = [frame(t, [person(1, x=3.0)], device=d) for t in range(0, 1001, 50) for d in ("iot-01", "iot-02")]
    run(frames, provider)
    assert provider.calls == [f["device_id"] for f in frames]


# ------------------------------------------------------------------------ pipeline: mask semantics
def test_mask_aligns_with_buffered_persons_after_negative_id_drop():
    provider = fixed(state())
    router, _ = make(provider)
    router.push(frame(0, [person(-1, x=3.0), person(1, x=3.0), person(2, x=-3.0), person(3, x=4.0)]))
    resampler = router.resamplers["iot-01"]
    (buffered,) = resampler._buffer.snapshot(float("-inf"), float("inf"))
    assert [p.person_id for p in buffered.persons] == [1, 2, 3]
    assert resampler._fov_keep[buffered.ts_ns] == (True, False, True)


def test_raw_buffer_and_stable_ids_are_untouched_by_the_mask():
    frames = scene(2500)
    frames[20]["persons"][0]["person_id"] = 7  # transient switch: V1.1 repairs it to 1
    glitch_ns = to_ns(frames[20]["timestamp"])
    plain, _ = make()
    masked, _ = make(fixed(state()))
    seen_glitch = []
    for f in frames:
        plain.push(f)
        masked.push(f)
        a, b = plain.resamplers["iot-01"], masked.resamplers["iot-01"]
        everything = (float("-inf"), float("inf"))
        assert a._buffer.snapshot(*everything) == b._buffer.snapshot(*everything)
        assert a._stable_ids == b._stable_ids
        if glitch_ns in b._stable_ids:
            seen_glitch.append(b._stable_ids[glitch_ns])
            (buffered,) = b._buffer.snapshot(glitch_ns, glitch_ns)
            assert buffered.persons[0].person_id == 7          # the raw observation still says 7
            assert b._fov_keep[glitch_ns] == (True, False, True)
    assert seen_glitch and set(seen_glitch) == {(1, 2, 3)}     # repaired to 1; person 2 keeps its ID


def test_masks_are_pruned_with_the_raw_buffer_and_stable_ids():
    router, _ = make(fixed(state()))
    resampler = router.resamplers["iot-01"]
    for f in scene(4000):
        router.push(f)
        buffered = {f.ts_ns for f in resampler._buffer.snapshot(float("-inf"), float("inf"))}
        assert set(resampler._fov_keep) == buffered
        assert set(resampler._stable_ids) <= set(resampler._fov_keep)
    assert min(resampler._fov_keep) == to_ns(BASE_S + 2.5)  # 4000 - 1500 ms retention, boundary kept


def test_filtered_person_never_reaches_the_output():
    outputs = run(scene(2500), fixed(state()))
    assert outputs and all(ids(o) == [1] for o in outputs)
    assert all(ids(o) == [1, 2] for o in run(scene(2500)))  # V1.1: 2 is emitted, 3 has no valid joint


def test_filtered_observation_is_not_used_at_an_exact_target_or_as_an_endpoint():
    inside, behind = person(5, x=3.0), person(5, x=-3.0)
    late = person(5, x=4.0)
    frames = [frame(0, [inside]), frame(30, [behind]), frame(50, [behind]), frame(100, [late]),
              frame(1100, [person(9, x=3.0)])]
    outputs = run(frames, fixed(state()))
    assert ids(at(outputs, 0)) == [5]
    assert ids(at(outputs, 50)) == []                     # exact frame at 50: its person is filtered out
    v11 = run(frames)
    assert at(v11, 50)["persons"][0]["joints"][0][0] == pytest.approx(-3.0 - 0.2)

    frames = [frame(0, [inside]), frame(30, [behind]), frame(100, [late]), frame(1100, [person(9, x=3.0)])]
    (p,) = at(run(frames, fixed(state())), 50)["persons"]  # interpolated from 0 and 100, never from 30
    assert p["joints"][0][0] == pytest.approx(3.5 - 0.2)
    assert at(run(frames), 50)["persons"][0]["joints"][0][0] == pytest.approx((-3.0 + (4.0 + 3.0) * 2 / 7) - 0.2)


def test_no_post_interpolation_check():
    """300 deg FOV: a blind 60 deg wedge behind the camera. Two kept observations either side of it give an
    interpolated person inside the wedge, which V1.2 emits (accepted limitation)."""
    config = {**RAW_CONFIG, "devices": {"iot-01": {**RAW_CONFIG["devices"]["iot-01"], "fov_deg": 300}}}
    frames = [frame(0, [person(4, x=-5.0, y=4.0)]), frame(100, [person(4, x=-5.0, y=-4.0)]),
              frame(1100, [])]
    out = at(run(frames, fixed(state()), config), 50)
    (p,) = out["persons"]
    xy = (p["joints"][2][0], p["joints"][1][1])  # joints 2 / 1 carry zero x / y offsets
    assert xy == pytest.approx((-5.0, 0.0)) and not in_fov(xy, (0.0, 0.0, 0.0), 300.0, 8.0)


def test_devices_use_their_own_fov_settings():
    config = {**RAW_CONFIG, "devices": {
        "iot-01": {**RAW_CONFIG["devices"]["iot-01"]},                                  # 120 deg, 8 m
        "iot-02": {**RAW_CONFIG["devices"]["iot-02"], "fov_deg": 60, "fov_range_m": 3.0},
    }}
    frames = [frame(t, [person(1, x=5.0, y=2.0), person(2, x=2.0, y=0.5)], device=d)
              for t in range(0, 1501, 50) for d in ("iot-01", "iot-02")]
    outputs = run(frames, fixed(lambda d: state(device=d)), config)
    assert {tuple(ids(o)) for o in outputs if o["device_id"] == "iot-01"} == {(1, 2)}
    assert {tuple(ids(o)) for o in outputs if o["device_id"] == "iot-02"} == {(2,)}  # 5.4 m > 3 m


def test_devices_use_their_own_poses():
    frames = [frame(t, [person(1, x=3.0)], device=d) for t in range(0, 1501, 50) for d in ("iot-01", "iot-02")]
    poses = {"iot-01": state("iot-01", yaw=0.0), "iot-02": state("iot-02", x=10.0, yaw=0.0)}
    outputs = run(frames, fixed(lambda d: poses[d]))
    assert all(ids(o) == [1] for o in outputs if o["device_id"] == "iot-01")
    assert all(ids(o) == [] for o in outputs if o["device_id"] == "iot-02")  # person is behind iot-02


def test_grid_schema_and_frame_count_are_unchanged():
    frames = scene(2500, step=33)
    v11, v12 = run(frames), run(frames, fixed(state()))
    assert [o["timestamp"] for o in v12] == [o["timestamp"] for o in v11]
    assert [o["frame_index"] for o in v12] == list(range(len(v11)))
    assert all((to_ns(o["timestamp"]) - BASE_NS) % GRID_NS == 0 for o in v12)
    assert all(set(o) == {"device_id", "timestamp", "frame_index", "persons"} for o in v12)
    assert all(set(p) == {"person_id", "score", "joints", "connections"} for o in v12 for p in o["persons"])
    assert all(len(p["joints"]) == 17 and all(len(j) == 4 for j in p["joints"]) for o in v12 for p in o["persons"])


# --------------------------------------------------------------------------- backward compatibility
def busy_stream():
    """Irregular timestamps, several people, an ID glitch, missing joints, a gap and a duplicate."""
    frames = []
    times = [t for t in range(0, 4000, 37)] + [t for t in range(6000, 7000, 61)]
    for k, t in enumerate(times):
        persons = [person(1, x=-6.0 + t / 1000.0, y=1.0, missing=(3, 4) if k % 4 == 0 else ()),
                   person(2 if k != 30 else 8, x=2.0, y=-3.0 - t / 2000.0, score=0.7),
                   person(4, x=9.0, y=0.0, missing=range(5, 17))]
        if k % 5 == 0:
            persons.append(person(6, missing=range(17)))
        frames.append(frame(t, persons))
    frames.insert(40, frames[39])
    return frames


@pytest.mark.parametrize("respond", [
    lambda d, k: None,                                         # never received / stale
    lambda d, k: {**state(), "pose": None},                    # not localized
    lambda d, k: state(yaw=float("nan")),                      # invalid
    lambda d, k: (_ for _ in ()).throw(RuntimeError("down")),  # lookup raises
], ids=["none", "pose-none", "nan-yaw", "raises"])
def test_unavailable_state_on_every_frame_equals_v1_1(respond):
    frames = busy_stream()
    v11, v12 = run(frames), run(frames, Provider(respond))
    assert len(v12) == len(v11) and v12 == v11  # timestamps, IDs, joints, confidences, scores, counts


def test_all_inside_fov_equals_v1_1():
    frames = busy_stream()
    config = {**RAW_CONFIG, "devices": {"iot-01": {**RAW_CONFIG["devices"]["iot-01"], "fov_deg": 360,
                                                   "fov_range_m": 1000.0}}}
    assert run(frames, fixed(state()), config) == run(frames, None, config)


# --------------------------------------------------------------------------------- main.py wiring
class _Transport:
    def __init__(self, frames, device_state):
        self.frames = frames
        self._device_state = device_state
        self.lookups = []

    def on_anomaly_resolved(self, callback):
        pass

    def on_device_state(self, callback, device_id="*"):
        pass  # No camera health input in these tests.

    def subscribe_skeletons(self, device_id="*"):
        yield from self.frames

    def device_state(self, device_id, max_age_sec=None):
        self.lookups.append((device_id, max_age_sec))
        return self._device_state()


def test_main_run_looks_up_device_state_once_per_accepted_frame():
    import main

    frames = [frame(t, [person(1, x=3.0)]) for t in range(0, 1501, 50)]
    accepted = len(frames)
    frames.insert(5, frame(250, [person(1, x=3.0)]))                 # duplicate
    frames.insert(7, frame(300, [person(1)], device="tower-x"))      # unknown device
    frames.insert(9, {"device_id": "iot-01", "timestamp": "bad", "persons": []})  # malformed
    transport = _Transport(frames, lambda: state())
    main.run(transport, RAW_CONFIG, zones={}, clock=lambda: 0.0)
    assert transport.lookups == [("iot-01", main.DEVICE_STATE_MAX_AGE_SEC)] * accepted
    assert main.DEVICE_STATE_MAX_AGE_SEC == 2.0


def test_main_run_survives_a_failing_lookup(capsys, caplog):
    import main

    def broken():
        raise RuntimeError("transport not connected")

    frames = [frame(t, [person(1, x=3.0)]) for t in range(0, 1501, 50)]
    caplog.set_level(logging.WARNING, logger="temporal.fov")
    main.run(_Transport(frames, broken), RAW_CONFIG, zones={}, clock=lambda: 0.0)
    assert "internal error" not in capsys.readouterr().out
    assert any("device state lookup failed" in r.getMessage() for r in caplog.records)
