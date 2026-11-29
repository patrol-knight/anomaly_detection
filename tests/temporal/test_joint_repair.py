"""Joint spike repair with its production default (enabled), through ResamplerRouter -> NormalizedFrameQueue.

Static or slowly moving synthetic bodies keep every reference well inside the 1.5 m sphere, so each test
isolates one stage: A1 sphere repair, A2 trend repair, B output limit.
"""

import math
import statistics

import pytest

from temporal import joint_repair
from tests.temporal.raw_frames import at, frame, person, run

STILL = [frame(t, [person(1)]) for t in range(0, 1501, 50)]


def with_joint(t_ms, index, xyz):
    """STILL (one frame per 50 ms from 0 ms) with one joint replaced at `t_ms`, confidence kept."""
    joints = [list(j) for j in person(1)["joints"]]
    joints[index] = list(xyz) + [joints[index][3]]
    out = list(STILL)
    out[t_ms // 50] = frame(t_ms, [person(1, overrides={index: joints[index]})])
    return out


def median_center(joints):
    valid = [j[:3] for j in joints if j[0] is not None]
    return tuple(statistics.median(p[k] for p in valid) for k in range(3))


def test_repair_is_enabled_by_default():
    assert joint_repair.JOINT_REPAIR_ENABLED is True
    assert joint_repair.SPHERE_RADIUS_M == 1.5


def test_plausible_motion_is_left_unchanged():
    walk = [frame(t, [person(1, x=t / 1000.0)]) for t in range(0, 2001, 50)]
    out = run(walk)
    for t in (0, 300, 650, 1000):
        assert at(out, t)["persons"][0]["joints"] == walk[t // 50]["persons"][0]["joints"]


def test_sphere_outlier_with_in_sphere_neighbours_is_interpolated_from_them():
    spiked = with_joint(500, 0, (3.0, 0.0, 0.8))                 # nose 3 m off in one raw frame only
    (q,) = at(run(spiked), 500)["persons"]
    assert q["joints"][0] == pytest.approx(person(1)["joints"][0])       # neighbours at 450 / 550 ms agree


def test_sphere_outlier_without_references_is_projected_onto_the_sphere_and_nothing_is_filled():
    p = person(1, overrides={0: [5.0, 0.0, 0.8, 0.77], 3: [None, None, None, 0.3]})   # far in every frame
    (q,) = at(run([frame(t, [p]) for t in range(0, 1501, 50)]), 500)["persons"]
    # A1 projects onto the raw frame's sphere; B then limits to the sphere around the OUTPUT person's centre.
    raw_dir = [a - b for a, b in zip(p["joints"][0][:3], median_center(p["joints"]))]
    out_c = median_center(q["joints"])
    out_dir = [a - b for a, b in zip(q["joints"][0][:3], out_c)]
    assert math.dist(q["joints"][0][:3], out_c) == pytest.approx(1.5, abs=1e-6)
    cos = sum(a * b for a, b in zip(raw_dir, out_dir)) / (math.hypot(*raw_dir) * math.hypot(*out_dir))
    assert cos > 0.999                                                   # pulled in along its own direction
    assert q["joints"][0][3] == 0.77                                     # confidence kept
    assert q["joints"][3] == [None, None, None, 0.3]                     # missing joint never filled
    assert q["joints"][5] == p["joints"][5]                              # in-sphere joints untouched


def test_isolated_in_sphere_spike_against_both_trends_is_repaired():
    wrist = person(1)["joints"][9]
    spiked = with_joint(500, 9, (wrist[0] + 0.5, wrist[1], wrist[2]))   # 0.5 m > 0.30 m, inside 1.5 m
    (q,) = at(run(spiked), 500)["persons"]
    assert q["joints"][9] == pytest.approx(wrist)


def test_disabling_the_master_switch_restores_raw_values(monkeypatch):
    wrist = person(1)["joints"][9]
    spiked = with_joint(500, 9, (wrist[0] + 0.5, wrist[1], wrist[2]))
    monkeypatch.setattr(joint_repair, "JOINT_REPAIR_ENABLED", False)
    (q,) = at(run(spiked), 500)["persons"]
    assert q["joints"][9] == pytest.approx([wrist[0] + 0.5, wrist[1], wrist[2], wrist[3]])
