"""Persistent trespassing tracking: once triggered, a pending/confirmed trespassing episode follows the same
stable ID outside the zone, is held at its last observed XY for TRACK_HOLD_SEC after the person is gone, and
ends on deny or expiry. lying_down and loitering keep their rule-bound lifetime.

Every reviewer is a MOCK; nothing reaches the Claude API (tests/conftest.py)."""

import asyncio
import threading
import time

import pytest

import main
from anomaly_detection import AnomalyEvent, AnomalyRegistry, CONFIRM, DENY, PENDING, compute_degrade_sec
from anomaly_detection.ai_confirmation import ReviewResult
from anomaly_detection.ai_confirmation.dispatcher import AIUpdate
from anomaly_detection.common import OUTCOME_NORMAL
from anomaly_detection.registry import MIN_DEGRADE_SEC, TRACK_HOLD_SEC
from temporal.frames import NS_PER_SEC
from tests.detectors.test_pipeline import CONFIG, ZONES, FakeTransport, normalized
from visualization import bridge
from visualization import scene as vs

DEVICE = "iot-01"
BASE_NS = 1_759_000_000 * NS_PER_SEC


def obs(anomaly_type="trespassing", person_id=5, t=0.0, x=2.0, y=0.0, confidence=0.9, device_id=DEVICE):
    return AnomalyEvent(anomaly_type, device_id, person_id, (BASE_NS + round(t * NS_PER_SEC)) / NS_PER_SEC, x, y,
                        confidence)


def pos(t, **xy):
    """positions argument of AnomalyRegistry.sync: (ts_ns, {person_id: (x, y)})."""
    return BASE_NS + round(t * NS_PER_SEC), {int(k[1:]): v for k, v in xy.items()}


@pytest.fixture
def reg():
    ids = (f"00000000-0000-4000-8000-{n:012d}" for n in range(1, 10**6))
    clock = {"mono": 0.0}
    registry = AnomalyRegistry(new_id=lambda: next(ids), clock=lambda: 1_759_000_000.0, mono=lambda: clock["mono"])
    registry.clock = clock
    return registry


def at(registry, mono):
    registry.clock["mono"] = mono
    return registry


def ai(key, kind, attempt=1, at_=0.0):
    return AIUpdate(key, attempt, kind, "mock reason", at_)


def start(registry, attempt=1):
    """Trigger person 5 inside the zone at mono 0 and start its (single) AI attempt."""
    at(registry, 0.0).sync(DEVICE, [obs(t=0.0)], positions=pos(0.0, p5=(2.0, 0.0)))
    (key,) = registry.take_new_episodes()
    registry.apply_ai_update(ai(key, "requesting", attempt))
    return key


def tres(registry, person_id=5, device_id=DEVICE):
    return registry.episodes.get((device_id, person_id, "trespassing"))


# --- registry -------------------------------------------------------------------------------------------

def test_pending_episode_follows_the_person_outside_the_zone_without_a_new_request(reg):
    key = start(reg)
    anomaly_id = reg.active[(DEVICE, 5)].anomaly_id
    for k in range(1, 40):                         # walks out: rule inactive, outcomes normal, 2 s+ of them
        t = k * 0.1
        at(reg, t).sync(DEVICE, [], [(5, "trespassing", BASE_NS + round(t * NS_PER_SEC), OUTCOME_NORMAL)],
                        tracked={5}, positions=pos(t, p5=(2.0 + t, 0.0)))
    episode = tres(reg)
    assert episode.key == key and episode.ai.status == PENDING and not episode.rule_active
    (payload,) = reg.payloads()
    assert (payload["anomaly_id"], payload["types"]) == (anomaly_id, ["trespassing"])
    assert (payload["x"], payload["y"]) == pytest.approx((2.0 + 3.9, 0.0))       # current position
    assert reg.take_new_episodes() == []

    assert reg.apply_ai_update(ai(key, "confirm", at_=4.0)) == "AI confirm"   # confirm lands outside the zone
    at(reg, 4.0).sync(DEVICE, [], tracked={5}, positions=pos(4.0, p5=(7.0, 1.0)))
    (payload,) = reg.payloads()
    assert tres(reg).ai.status == CONFIRM and payload["anomaly_id"] == anomaly_id
    assert (payload["x"], payload["y"]) == (7.0, 1.0) and payload["confidence"] > 0.9

    # Re-entering the zone (rule active again) keeps the episode, its id, and asks nothing.
    at(reg, 5.0).sync(DEVICE, [obs(t=5.0, x=2.5)], tracked={5}, positions=pos(5.0, p5=(2.5, 0.0)))
    assert tres(reg).key == key and reg.take_new_episodes() == [] and reg.payloads()[0]["anomaly_id"] == anomaly_id


def test_hold_runs_from_the_last_valid_observation_only(reg):
    key = start(reg)
    at(reg, 8.0).sync(DEVICE, [], tracked={5}, positions=pos(8.0, p5=(9.0, 3.0)))       # last observation
    # The detector still holds its old active event; the same frame is re-sent; refreshes, AI and views run.
    for mono in (10.0, 20.0, 40.0, 67.9):
        at(reg, mono).sync(DEVICE, [obs(t=0.0)], tracked=set(), positions=pos(8.0, p5=(9.0, 3.0)))
        reg.payloads()
        bridge.anomaly_views(reg)
        reg.apply_ai_update(ai(key, "retry_wait", at_=mono))
        assert reg.expire(mono) == []
    episode = tres(reg)
    assert episode.observed_at == 8.0 and episode.expires_at == 8.0 + TRACK_HOLD_SEC
    assert (episode.observation.x, episode.observation.y) == (9.0, 3.0)
    assert reg.expire(68.0) == [key]
    assert reg.episodes == {} and reg.active == {} and reg.payloads() == []


def test_confirm_after_the_person_is_lost_keeps_the_original_deadline(reg):
    key = start(reg)
    at(reg, 8.0).sync(DEVICE, [], tracked={5}, positions=pos(8.0, p5=(9.0, 3.0)))       # last seen at t=8
    for mono in (9.0, 10.0, 11.0):
        at(reg, mono).sync(DEVICE, [], tracked={5}, positions=pos(mono, p6=(0.0, 0.0)))  # someone else only
    at(reg, 12.0)
    assert reg.apply_ai_update(ai(key, "confirm", at_=12.0)) == "AI confirm"
    episode = tres(reg)
    assert episode.ai.status == CONFIRM and episode.expires_at == 68.0                 # not 72
    assert (reg.payloads()[0]["x"], reg.payloads()[0]["y"]) == (9.0, 3.0)
    assert reg.expire(67.99) == [] and reg.expire(68.0) == [key] and reg.payloads() == []
    # A late result after expiry does not bring it back.
    assert reg.apply_ai_update(ai(key, "confirm", at_=70.0)) is None
    assert reg.episodes == {} and reg.active == {} and reg.payloads() == []
    assert "late AI result ignored" in reg.notices[-1][-1]


def test_same_id_resumes_within_the_hold_and_needs_a_new_trigger_after_it(reg):
    key = start(reg)
    anomaly_id = reg.active[(DEVICE, 5)].anomaly_id
    at(reg, 8.0).sync(DEVICE, [], tracked={5}, positions=pos(8.0, p5=(9.0, 3.0)))
    at(reg, 20.0).sync(DEVICE, [], tracked=set(), positions=pos(20.0))                  # forgotten by detectors
    at(reg, 50.0).sync(DEVICE, [], tracked={5, 6}, positions=pos(50.0, p5=(10.0, 4.0), p6=(9.0, 3.0)))
    assert tres(reg).key == key and reg.payloads()[0]["anomaly_id"] == anomaly_id
    assert (reg.payloads()[0]["x"], reg.payloads()[0]["y"]) == (10.0, 4.0)              # person 5, not 6
    assert tres(reg).expires_at == 110.0 and tres(reg, 6) is None and len(reg.payloads()) == 1

    # Another device with the same person_id is a different person.
    at(reg, 60.0).sync("iot-02", [], tracked={5}, positions=pos(60.0, p5=(0.0, 0.0)))
    assert reg.payloads()[0]["x"] == 10.0

    assert reg.expire(110.0) == [key]
    at(reg, 111.0).sync(DEVICE, [], tracked={5}, positions=pos(111.0, p5=(10.0, 4.0)))  # back, outside: nothing
    assert reg.active == {} and reg.take_new_episodes() == []
    at(reg, 115.0).sync(DEVICE, [obs(t=115.0)], tracked={5}, positions=pos(115.0, p5=(2.0, 0.0)))  # new trigger
    (new_key,) = reg.take_new_episodes()
    assert new_key != key and reg.active[(DEVICE, 5)].anomaly_id != anomaly_id


def test_deny_ends_tracking_and_keeps_the_persons_other_types(reg):
    at(reg, 0.0).sync(DEVICE, [obs(t=0.0), obs("lying_down", t=0.0)], positions=pos(0.0, p5=(2.0, 0.0)))
    keys = {k.anomaly_type: k for k in reg.take_new_episodes()}
    anomaly_id = reg.active[(DEVICE, 5)].anomaly_id
    reg.apply_ai_update(ai(keys["trespassing"], "requesting"))
    # Outside the zone, still lying, for a long time: trespassing stays only because it is tracked.
    for k in range(1, 50):
        t = k * 0.1
        at(reg, t).sync(DEVICE, [obs("lying_down", t=t, x=6.0)],
                        [(5, "trespassing", BASE_NS + round(t * NS_PER_SEC), OUTCOME_NORMAL)],
                        tracked={5}, positions=pos(t, p5=(6.0, 0.0)))
    assert reg.payloads()[0]["types"] == ["lying_down", "trespassing"]
    at(reg, 5.0)
    assert reg.apply_ai_update(ai(keys["trespassing"], "deny", at_=5.0)) == "AI deny"
    (payload,) = reg.payloads()
    assert (payload["anomaly_id"], payload["types"]) == (anomaly_id, ["lying_down"])
    episode = tres(reg)
    assert episode.ai.status == DENY and not episode.tracked and episode.expires_at is None
    # The existing deny feedback is shown (the episode is kept) until 3 s of valid normal after the decision.
    for k in range(51, 90):
        t = k * 0.1
        at(reg, t).sync(DEVICE, [obs("lying_down", t=t, x=6.0)],
                        [(5, "trespassing", BASE_NS + round(t * NS_PER_SEC), OUTCOME_NORMAL)],
                        tracked={5}, positions=pos(t, p5=(6.0, 0.0)))
        if t < 8.0:
            assert tres(reg) is not None
    assert tres(reg) is None and reg.payloads()[0]["types"] == ["lying_down"]


def test_deny_after_the_person_is_lost_ends_the_event_with_the_existing_flow(reg):
    key = start(reg)
    at(reg, 8.0).sync(DEVICE, [], tracked={5}, positions=pos(8.0, p5=(9.0, 3.0)))
    at(reg, 15.0).sync(DEVICE, [], tracked=set(), positions=pos(15.0))                  # stale for detectors
    assert reg.payloads()
    assert reg.apply_ai_update(ai(key, "deny", at_=16.0)) == "AI deny"
    assert reg.payloads() == [] and reg.active == {}
    at(reg, 16.1).sync(DEVICE, [], tracked=set(), positions=pos(16.1))                  # person is gone: ends
    assert reg.episodes == {}


def test_degrade_sec_never_extends_past_the_hold(reg):
    start(reg)
    formula = compute_degrade_sec({"trespassing": 0.9})
    assert reg.payloads()[0]["degrade_sec"] == formula                                 # visible: unchanged
    at(reg, 8.0).sync(DEVICE, [], tracked={5}, positions=pos(8.0, p5=(9.0, 3.0)))
    for mono in (9.0, 30.0, 60.0, 62.0, 65.5, 67.5, 67.99):
        at(reg, mono)
        degrade = reg.payloads()[0]["degrade_sec"]
        assert 0 < degrade <= formula and mono + degrade <= 68.0 + MIN_DEGRADE_SEC + 1e-9
    at(reg, 65.5)
    assert reg.payloads()[0]["degrade_sec"] == pytest.approx(2.5)


def test_device_session_end_detaches_the_track_until_its_hold_ends(reg):
    key = start(reg)
    anomaly_id = reg.active[(DEVICE, 5)].anomaly_id
    at(reg, 8.0).sync(DEVICE, [], tracked={5}, positions=pos(8.0, p5=(9.0, 3.0)))
    at(reg, 13.0).drop_device(DEVICE)                                                  # camera silent
    assert reg.episodes == {} and reg.active == {} and key in reg.detached
    (payload,) = reg.payloads()
    assert (payload["anomaly_id"], payload["x"], payload["y"]) == (anomaly_id, 9.0, 3.0)

    # A new session's person 5 is somebody else: never matched to the detached track.
    at(reg, 20.0).sync(DEVICE, [], tracked={5}, positions=pos(20.0, p5=(1.0, 1.0)))
    assert reg.detached[key].episode.observation.x == 9.0 and len(reg.payloads()) == 1
    at(reg, 21.0).sync(DEVICE, [obs(t=21.0, x=2.0)], tracked={5}, positions=pos(21.0, p5=(2.0, 0.0)))
    (new_key,) = reg.take_new_episodes()
    assert new_key.session != key.session and len({p["anomaly_id"] for p in reg.payloads()}) == 2

    # Its AI answer still applies, in place; no input is needed for it to expire.
    assert reg.is_live(key) and reg.apply_ai_update(ai(key, "confirm", at_=30.0)) == "AI confirm"
    assert reg.detached[key].episode.ai.status == CONFIRM
    views = [v for v in bridge.anomaly_views(reg) if v.detached]
    assert len(views) == 1 and (views[0].x, views[0].y) == (9.0, 3.0) and views[0].type_views[0].ai_status == CONFIRM
    assert (DEVICE, 5) in vs.anomaly_index(bridge.anomaly_views(reg))                  # the live person only
    assert vs.anomaly_index(bridge.anomaly_views(reg))[(DEVICE, 5)].anomaly_id != anomaly_id
    assert reg.expire(67.9) == [] and reg.expire(68.0) == [key] and key not in reg.detached
    assert anomaly_id not in [p["anomaly_id"] for p in reg.payloads()]
    assert reg.apply_ai_update(ai(key, "deny", at_=69.0)) is None


def test_resolved_tracking_event_is_never_published_again(reg):
    key = start(reg)
    anomaly_id = reg.active[(DEVICE, 5)].anomaly_id
    assert reg.resolve(anomaly_id)
    for mono, x, active in ((2.0, 6.0, []), (3.0, 2.0, [obs(t=3.0)]), (4.0, 7.0, [])):   # out, back in, out
        assert at(reg, mono).sync(DEVICE, active, tracked={5}, positions=pos(mono, p5=(x, 0.0))) == []
        assert reg.payloads() == [] and reg.active[(DEVICE, 5)].anomaly_id == anomaly_id
    reg.apply_ai_update(ai(key, "confirm", at_=5.0))
    assert reg.payloads() == []
    at(reg, 6.0).drop_device(DEVICE)                                                   # detached: still resolved
    assert reg.payloads() == [] and reg.resolve(anomaly_id)
    reg.expire(64.0)
    assert reg.detached == {}


def test_lying_down_and_loitering_still_end_with_their_rule(reg):
    at(reg, 0.0).sync(DEVICE, [obs("lying_down"), obs("loitering")], positions=pos(0.0, p5=(2.0, 0.0)))
    reg.take_new_episodes()
    at(reg, 1.0).sync(DEVICE, [], tracked={5}, positions=pos(1.0, p5=(6.0, 0.0)))
    assert reg.active == {} and reg.payloads() == []
    assert all(not e.tracked and e.expires_at is None for e in reg.episodes.values())


# --- display --------------------------------------------------------------------------------------------

def test_tracked_marker_is_visible_without_the_rule_until_the_hold_ends():
    tv = vs.TypeView("trespassing", False, True, 0.9, 0.9, "pending", "requesting", "", "", 0.0, None, None,
                     tracked=True, observed_at=8.0, expires_at=68.0)
    assert vs.type_visible(tv, 8.1) and vs.type_visible(tv, 67.9) and not vs.type_visible(tv, 68.0)
    assert vs.track_text(tv, 8.2) == "following the person outside the zone"
    assert vs.track_text(tv, 20.0) == "last seen 12 s ago, held at that position, clears in 48 s"
    untracked = vs.TypeView("trespassing", False, True, 0.9, 0.9, "pending", "requesting", "", "", 0.0, None, None)
    assert not vs.type_visible(untracked, 1.0)


# --- main loop (fake clock, synchronous receiver) -------------------------------------------------------

class GatedReviewer:
    """MOCK reviewer: every review waits until `gate` is set, then returns `verdict`."""

    def __init__(self, verdict=("confirm", "mock: inside the zone for the whole window")):
        self.gate, self.verdict, self.calls = threading.Event(), verdict, []

    async def review(self, evidence):
        self.calls.append(evidence)
        while not self.gate.is_set():
            await asyncio.sleep(0.005)
        return ReviewResult(*self.verdict)

    async def aclose(self):
        return None


def person(scene, x, y=0.0, pid=5):
    return scene.person(pid, x=x, y=y)


def walk(scene, t0, t1, path, fps=20, pid=5):
    """Raw frames (wall == source time) of one person on path(t) -> (x, y), or nobody when path returns None."""
    for k in range(round(t0 * fps), round(t1 * fps)):
        t = k / fps
        xy = path(t)
        yield t, normalized(scene, t, [] if xy is None else [person(scene, *xy, pid=pid)], index=k)


def idle(t0, t1, step=0.25, real_sleep=0.0):
    t = t0
    while t < t1:
        if real_sleep:
            time.sleep(real_sleep)
        yield t, None
        t += step


def release(reviewer, t, holder, until):
    """Open the gate at wall t and tick (real sleeps) until `until()` holds."""
    reviewer.gate.set()
    for k in range(200):
        time.sleep(0.01)
        yield t, None
        if until():
            return
    raise AssertionError("AI result never applied")


def run(script, reviewer, monkeypatch):
    holder = {}
    real = main.AnomalyRegistry
    monkeypatch.setattr(main, "AnomalyRegistry", lambda *a, **k: holder.setdefault("r", real(*a, **k)))
    transport = FakeTransport(lambda tr: script(tr, holder))
    main.run(transport, CONFIG, ZONES, clock=transport.clock, reviewer=reviewer)
    return transport, holder


def trespassing_puts(transport):
    return [(at_, p) for at_, p in transport.published() if "trespassing" in p["types"]]


def test_pipeline_pending_exit_confirm_outside_lost_and_expiry(scene, monkeypatch):
    """Inside -> trigger (grey) -> walks out before the AI answers -> confirm outside (green) -> keeps walking
    -> leaves the view -> the camera stops sending -> held at the last point -> expires 60 s later."""
    reviewer, seen = GatedReviewer(), {}

    def script(transport, holder):
        yield from walk(scene, 0.0, 3.0, lambda t: (2.0, 0.0))                   # inside zone_1 (x 0..4)
        yield from walk(scene, 3.0, 6.0, lambda t: (2.0 + 2.0 * (t - 3.0), 0.0))  # out to x = 8
        seen["pending_outside"] = tres(holder["r"]).ai.status
        yield from release(reviewer, 6.0, holder, lambda: tres(holder["r"]).ai.status == CONFIRM)
        yield from walk(scene, 6.0, 9.0, lambda t: (8.0, (t - 6.0)))              # keeps walking outside
        yield from walk(scene, 9.0, 11.0, lambda t: None)                          # out of view, frames go on
        seen["last_observed_at"] = tres(holder["r"]).observed_at
        yield from idle(11.0, 80.0)                                                # camera silent, no input

    transport, holder = run(script, reviewer, monkeypatch)
    puts = trespassing_puts(transport)
    assert len(reviewer.calls) == 1 and len({p["anomaly_id"] for _, p in puts}) == 1
    assert seen["pending_outside"] == PENDING
    created = puts[0][0]
    assert 2.0 <= created <= 2.6 and puts[0][1]["x"] == pytest.approx(2.0)
    before_confirm = [p for at_, p in puts if 5.0 <= at_ < 6.0]
    assert before_confirm and all(p["x"] > 4.5 for p in before_confirm)        # pending, followed outside
    after_confirm = [p for at_, p in puts if 7.0 <= at_ < 9.0]
    assert after_confirm and all(p["confidence"] > before_confirm[-1]["confidence"] for p in after_confirm)
    assert after_confirm[-1]["x"] == pytest.approx(8.0) and after_confirm[-1]["y"] > 1.0
    last_seen = seen["last_observed_at"]
    assert 9.0 <= last_seen <= 9.3                                             # last frame with the person
    held = [p for at_, p in puts if at_ >= 9.5]
    assert held and len({(p["x"], p["y"]) for p in held}) == 1                  # frozen at the last point
    assert max(at_ for at_, _ in puts) < last_seen + TRACK_HOLD_SEC             # stops at the hold's end
    assert max(at_ for at_, _ in puts) >= last_seen + TRACK_HOLD_SEC - 1.1      # refreshed until then
    assert all(at_ + p["degrade_sec"] <= last_seen + TRACK_HOLD_SEC + MIN_DEGRADE_SEC for at_, p in puts if at_ >= 9.5)
    assert holder["r"].detached == {} and holder["r"].episodes == {} and holder["r"].active == {}


def test_pipeline_confirm_while_lost_keeps_deadline_and_late_result_is_ignored(scene, monkeypatch):
    reviewer, seen = GatedReviewer(), {}

    def script(transport, holder):
        yield from walk(scene, 0.0, 3.0, lambda t: (2.0, 0.0))
        yield from walk(scene, 3.0, 8.0, lambda t: (2.0 + (t - 3.0), 0.0))       # out to x = 7, last seen ~8
        yield from walk(scene, 8.0, 10.0, lambda t: None)
        episode = tres(holder["r"])
        seen["observed_at"], seen["key"] = episode.observed_at, episode.key
        yield from idle(10.0, 12.0)
        yield from release(reviewer, 12.0, holder,
                           lambda: holder["r"].episode(seen["key"]).ai.status == CONFIRM)
        seen["expires_at"] = holder["r"].episode(seen["key"]).expires_at
        yield from idle(12.0, 75.0)

    transport, holder = run(script, reviewer, monkeypatch)
    assert 8.0 <= seen["observed_at"] <= 8.3
    assert seen["expires_at"] == pytest.approx(seen["observed_at"] + TRACK_HOLD_SEC)   # ~68, not 72
    puts = trespassing_puts(transport)
    assert max(at_ for at_, _ in puts) < seen["expires_at"] and holder["r"].detached == {}
    assert len(reviewer.calls) == 1


def test_pipeline_same_id_resumes_and_other_ids_do_not(scene, monkeypatch):
    reviewer = GatedReviewer()

    def script(transport, holder):
        yield from walk(scene, 0.0, 3.0, lambda t: (2.0, 0.0))
        yield from walk(scene, 3.0, 6.0, lambda t: (2.0 + 2.0 * (t - 3.0), 0.0))
        yield from walk(scene, 6.0, 18.0, lambda t: None)                           # gone 12 s, frames go on
        yield from walk(scene, 18.0, 20.0, lambda t: (9.0, 2.0))                    # same ID back, outside
        yield from walk(scene, 20.0, 22.0, lambda t: (6.0, -2.0), pid=6)            # someone else, outside
        yield from walk(scene, 22.0, 26.0, lambda t: (2.0, 0.0), pid=6)             # ... who trespasses
        yield from walk(scene, 26.0, 30.0, lambda t: None)

    transport, holder = run(script, reviewer, monkeypatch)
    puts = trespassing_puts(transport)
    first_id = puts[0][1]["anomaly_id"]
    resumed = [p for at_, p in puts if 19.0 <= at_ < 20.0]
    assert resumed and all(p["anomaly_id"] == first_id and p["x"] == pytest.approx(9.0) for p in resumed)
    later_first = [p for at_, p in puts if at_ >= 21.0 and p["anomaly_id"] == first_id]
    assert later_first and all(p["x"] == pytest.approx(9.0) for p in later_first)     # never moved by person 6
    assert len({p["anomaly_id"] for _, p in puts}) == 2 and len(reviewer.calls) == 2   # person 6: own trigger


def test_pipeline_after_expiry_the_person_must_trigger_again(scene, monkeypatch):
    reviewer = GatedReviewer()

    def script(transport, holder):
        yield from walk(scene, 0.0, 3.0, lambda t: (2.0, 0.0))
        yield from walk(scene, 3.0, 5.0, lambda t: (6.0, 0.0))
        yield from walk(scene, 5.0, 70.0, lambda t: None, fps=4)                    # hold ends at ~65
        yield from walk(scene, 70.0, 72.0, lambda t: (6.0, 0.0))                     # back outside: nothing
        yield from walk(scene, 72.0, 76.0, lambda t: (2.0, 0.0))                     # inside again: new event

    transport, holder = run(script, reviewer, monkeypatch)
    puts = trespassing_puts(transport)
    assert not [p for at_, p in puts if 65.5 <= at_ < 73.5]      # re-trigger needs 80 % of a 2 s window inside
    ids = list(dict.fromkeys(p["anomaly_id"] for _, p in puts))
    assert len(ids) == 2 and len(reviewer.calls) == 2


def test_pipeline_resolved_event_stays_unpublished_while_tracked(scene, monkeypatch):
    reviewer = GatedReviewer()
    seen = {}

    def script(transport, holder):
        yield from walk(scene, 0.0, 3.0, lambda t: (2.0, 0.0))
        (first_id,) = transport.ids()
        seen["resolved_at"] = 3.0
        transport.resolve({"anomaly_id": first_id, "resolution": "true_positive", "resolved_at": 1.0})
        yield from walk(scene, 3.0, 6.0, lambda t: (6.0, 0.0))                       # out
        yield from release(reviewer, 6.0, holder, lambda: tres(holder["r"]).ai.status == CONFIRM)
        yield from walk(scene, 6.0, 10.0, lambda t: (2.0, 0.0))                      # back in, rule active
        yield from walk(scene, 10.0, 12.0, lambda t: None)
        yield from idle(12.0, 75.0)                                                  # expires, never republished

    transport, holder = run(script, reviewer, monkeypatch)
    assert len(transport.ids()) == 1
    assert max(at_ for at_, _ in transport.published()) < seen["resolved_at"] + 0.1
    assert len(reviewer.calls) == 1
