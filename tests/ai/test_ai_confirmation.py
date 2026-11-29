"""AI confirmation: registry state machine, dispatcher limits, evidence, main-loop integration, display.

Every reviewer here is a MOCK (scripted async fake). Nothing reaches the real Claude API (tests/conftest.py)."""

import asyncio
import threading
import time

import pytest

import main
from anomaly_detection import AnomalyEvent, AnomalyRegistry, CONFIRM, DENY, PENDING, compute_degrade_sec
from anomaly_detection.ai_confirmation import ReviewDispatcher, ReviewError, ReviewResult
from anomaly_detection.ai_confirmation import dispatcher as dmod
from anomaly_detection.ai_confirmation.dispatcher import AIUpdate
from anomaly_detection.common import OUTCOME_NORMAL, OUTCOME_UNKNOWN
from anomaly_detection.evidence import ABSENT, evidence_payload, geofence_hash
from anomaly_detection.ai_confirmation import prompt
from temporal.frames import NS_PER_SEC
from tests.detectors.test_pipeline import CONFIG, CONTRACT_FIELDS, ZONES, FakeTransport, normalized, stream
from visualization import bridge
from visualization import scene as vs

DEVICE = "iot-01"


# --- mock reviewer -------------------------------------------------------------------------------------

class MockReviewer:
    """MOCK. behaviour(evidence, n) -> ("confirm"|"deny"|"insufficient", text) | Exception | "hang"."""

    def __init__(self, behaviour):
        self.behaviour = behaviour
        self.calls = []
        self.lock = threading.Lock()
        self.running = 0
        self.max_running = 0

    async def review(self, evidence):
        with self.lock:
            self.calls.append(evidence)
            n = len(self.calls)
            self.running += 1
            self.max_running = max(self.max_running, self.running)
        try:
            b = self.behaviour(evidence, n)
            if b == "hang":
                await asyncio.sleep(3600)
            if isinstance(b, tuple) and b and b[0] == "sleep":
                await asyncio.sleep(b[1])
                b = b[2]
            if isinstance(b, BaseException):
                raise b
            return ReviewResult(*b)
        finally:
            with self.lock:
                self.running -= 1

    async def aclose(self):
        return None


def by_type(**verdicts):
    return lambda evidence, n: verdicts.get(evidence.anomaly_type, ("confirm", "mock"))


def drain(dispatcher, registry, now, until=lambda: False, timeout=3.0):
    """Run maintain() until nothing is running (or `until()`), applying updates. Returns them."""
    seen, deadline = [], time.monotonic() + timeout
    while time.monotonic() < deadline:
        for u in dispatcher.maintain(now, registry.is_live):
            registry.apply_ai_update(u)
            seen.append(u)
        if until() or (dispatcher.in_flight == 0 and dispatcher.queued == 0):
            break
        time.sleep(0.01)
    return seen


def obs(anomaly_type, person_id=7, ts=100.0, confidence=0.9, x=1.0, y=2.0, device_id=DEVICE):
    return AnomalyEvent(anomaly_type, device_id, person_id, ts, x, y, confidence)


@pytest.fixture
def registry():
    ids = (f"00000000-0000-4000-8000-{n:012d}" for n in range(1, 10**6))
    clock = {"mono": 0.0}
    reg = AnomalyRegistry(new_id=lambda: next(ids), clock=lambda: 1_759_000_000.0, mono=lambda: clock["mono"])
    reg.test_clock = clock
    return reg


def update(key, kind, attempt=1, detail="mock reason", at=1.0, retry_at=None):
    return AIUpdate(key, attempt, kind, detail, at, retry_at)


# --- registry: confidence, publish filtering, identities -----------------------------------------------

def test_confidence_and_degrade_formulas(registry):
    registry.sync(DEVICE, [obs("lying_down", confidence=0.84), obs("trespassing", confidence=0.95)])
    (ly, tr) = registry.take_new_episodes()
    p = registry.payload((DEVICE, 7))
    assert p["confidence"] == pytest.approx(0.95)                       # pending: combined = rule
    registry.apply_ai_update(update(ly, "requesting"))
    registry.apply_ai_update(update(ly, "confirm"))
    p = registry.payload((DEVICE, 7))
    assert p["confidence"] == pytest.approx(0.95)                       # confirm 0.84 -> 0.92 < 0.95: max stays
    registry.apply_ai_update(update(tr, "requesting", attempt=2))
    registry.apply_ai_update(update(tr, "confirm", attempt=2))
    p = registry.payload((DEVICE, 7))
    assert p["confidence"] == pytest.approx(0.95 + 0.5 * 0.05)
    # degrade_sec from the RAW rule scores, never the fused ones
    assert p["degrade_sec"] == pytest.approx(compute_degrade_sec({"lying_down": 0.84, "trespassing": 0.95}))
    assert set(p) == CONTRACT_FIELDS - {"updated_at", "frame_id"}


def test_confirm_keeps_id_and_detected_at_and_deny_filters_one_type(registry):
    registry.sync(DEVICE, [obs("lying_down", confidence=0.9), obs("trespassing", confidence=0.85)])
    ly, tr = registry.take_new_episodes()
    before = registry.payload((DEVICE, 7))
    for k, kind, a in ((ly, "confirm", 1), (tr, "deny", 2)):
        registry.apply_ai_update(update(k, "requesting", attempt=a))
        registry.apply_ai_update(update(k, kind, attempt=a))
    after = registry.payload((DEVICE, 7))
    assert (after["anomaly_id"], after["detected_at"]) == (before["anomaly_id"], before["detected_at"])
    assert after["types"] == ["lying_down"]
    assert after["confidence"] == pytest.approx(0.95)
    assert after["degrade_sec"] == pytest.approx(compute_degrade_sec({"lying_down": 0.9}))
    # A later detector observation does not overwrite the AI state.
    registry.sync(DEVICE, [obs("lying_down", confidence=0.88, ts=101), obs("trespassing", confidence=1.0, ts=101)])
    assert registry.episodes[(DEVICE, 7, "lying_down")].ai.status == CONFIRM
    assert registry.episodes[(DEVICE, 7, "trespassing")].ai.status == DENY
    assert registry.payload((DEVICE, 7))["types"] == ["lying_down"]
    assert registry.take_new_episodes() == []                           # no second review while suppressed


def test_all_types_denied_stops_the_event_and_never_sends_empty_types(registry):
    registry.sync(DEVICE, [obs("lying_down")])
    (ly,) = registry.take_new_episodes()
    anomaly_id = registry.active[(DEVICE, 7)].anomaly_id
    registry.apply_ai_update(update(ly, "requesting"))
    registry.apply_ai_update(update(ly, "deny"))
    assert (DEVICE, 7) not in registry.active and registry.payloads() == []
    registry.sync(DEVICE, [obs("lying_down", ts=101)])                   # rule still true: suppressed
    assert registry.payloads() == [] and registry.take_new_episodes() == []
    # A different, non-denied type of the same person is still published, under a NEW id (the old one ended).
    assert registry.sync(DEVICE, [obs("lying_down", ts=102), obs("loitering", ts=102)]) == [(DEVICE, 7)]
    p = registry.payload((DEVICE, 7))
    assert p["types"] == ["loitering"] and p["anomaly_id"] != anomaly_id


def test_stale_attempts_old_episodes_and_ended_events_are_ignored(registry):
    registry.sync(DEVICE, [obs("lying_down")])
    (k1,) = registry.take_new_episodes()
    registry.apply_ai_update(update(k1, "requesting", attempt=1))
    registry.apply_ai_update(update(k1, "retry_wait", attempt=1))
    registry.apply_ai_update(update(k1, "requesting", attempt=2))
    registry.apply_ai_update(update(k1, "deny", attempt=1))             # late answer of the timed-out attempt
    assert registry.episodes[(DEVICE, 7, "lying_down")].ai.status == PENDING
    # Device session restarts (silence / reset): the same person id is a new episode; old results never match.
    registry.start_session(DEVICE)
    registry.sync(DEVICE, [obs("lying_down")])
    (k2,) = registry.take_new_episodes()
    assert k2.session != k1.session and k2.generation != k1.generation
    registry.apply_ai_update(update(k1, "confirm", attempt=2))
    assert registry.episodes[(DEVICE, 7, "lying_down")].ai.status == PENDING
    assert not registry.is_live(k1) and registry.is_live(k2)
    # Ended episode: the late result is ignored and noted, nothing is revived.
    registry.forget_persons(DEVICE, [7])
    registry.apply_ai_update(update(k2, "confirm"))
    assert registry.episodes == {} and any("late AI result ignored" in n[-1] for n in registry.notices)


def test_operator_resolution_wins_over_ai(registry):
    registry.sync(DEVICE, [obs("lying_down"), obs("trespassing")])
    ly, tr = registry.take_new_episodes()
    registry.resolve(registry.active[(DEVICE, 7)].anomaly_id)
    registry.apply_ai_update(update(ly, "requesting"))
    registry.apply_ai_update(update(ly, "confirm"))
    assert registry.payloads() == []                                    # a confirm never re-publishes it
    registry.apply_ai_update(update(tr, "requesting", attempt=2))
    registry.apply_ai_update(update(tr, "deny", attempt=2))
    entry = registry.active[(DEVICE, 7)]
    assert entry.resolved and set(entry.observations) == {"lying_down", "trespassing"}  # original semantics
    assert registry.payloads() == []


def test_deny_is_lifted_only_after_3_s_of_valid_normal_and_missing_data_breaks_the_run(registry):
    ns = lambda t: round(t * NS_PER_SEC)
    registry.sync(DEVICE, [obs("lying_down")])
    (k,) = registry.take_new_episodes()
    registry.apply_ai_update(update(k, "requesting"))
    registry.apply_ai_update(update(k, "deny"))
    registry.sync(DEVICE, [], [(7, "lying_down", ns(0.0), OUTCOME_NORMAL)])
    registry.sync(DEVICE, [], [(7, "lying_down", ns(2.0), OUTCOME_NORMAL)])
    registry.sync(DEVICE, [], [(7, "lying_down", ns(2.2), OUTCOME_UNKNOWN)])   # occluded: run broken
    registry.sync(DEVICE, [], [(7, "lying_down", ns(3.5), OUTCOME_NORMAL)])
    assert (DEVICE, 7, "lying_down") in registry.episodes                    # only 0 s of normal so far
    registry.sync(DEVICE, [], [(7, "lying_down", ns(6.4), OUTCOME_NORMAL)])
    assert (DEVICE, 7, "lying_down") in registry.episodes                    # 2.9 s
    registry.sync(DEVICE, [], [(7, "lying_down", ns(6.5), OUTCOME_NORMAL)])
    assert (DEVICE, 7, "lying_down") not in registry.episodes                # 3.0 s: suppression lifted
    registry.sync(DEVICE, [obs("lying_down")])
    assert len(registry.take_new_episodes()) == 1                            # a new event is reviewed again


def test_flicker_keeps_the_episode_without_publishing_the_inactive_type(registry):
    registry.sync(DEVICE, [obs("lying_down")])
    (k,) = registry.take_new_episodes()
    registry.sync(DEVICE, [], [(7, "lying_down", 10, OUTCOME_NORMAL)])        # rule cleared briefly
    assert registry.payloads() == []                                         # not published while inactive
    registry.sync(DEVICE, [obs("lying_down", ts=101)])                       # back within 3 s
    assert registry.take_new_episodes() == [] and registry.episode(k) is not None


def test_deny_of_one_type_leaves_another_type_of_the_same_person_alone(registry):
    registry.sync(DEVICE, [obs("trespassing")])
    (tr,) = registry.take_new_episodes()
    registry.apply_ai_update(update(tr, "requesting"))
    registry.apply_ai_update(update(tr, "deny"))
    registry.sync(DEVICE, [obs("trespassing"), obs("lying_down")])
    (ly,) = registry.take_new_episodes()
    assert ly.anomaly_type == "lying_down" and registry.payload((DEVICE, 7))["types"] == ["lying_down"]


def test_geofence_change_invalidates_trespassing_results(registry):
    registry.geofence_hash = geofence_hash(ZONES)
    registry.sync(DEVICE, [obs("trespassing")])
    (k,) = registry.take_new_episodes()
    registry.apply_ai_update(update(k, "requesting"))
    registry.geofence_hash = geofence_hash({"z": [(0, 0), (1, 0), (1, 1)]})
    assert not registry.is_live(k)
    registry.apply_ai_update(update(k, "deny"))
    assert registry.episodes[(DEVICE, 7, "trespassing")].ai.status == PENDING


# --- dispatcher: concurrency, queue, timeouts, retries -------------------------------------------------

@pytest.fixture
def live():
    return lambda episode: True


def test_at_most_two_in_flight_and_a_bounded_queue(live):
    reviewer = MockReviewer(lambda e, n: "hang")
    d = ReviewDispatcher(reviewer)
    try:
        ups = [d.submit(("ep", i), object(), 0.0) for i in range(dmod.QUEUE_MAX + 3)]
        assert [u.kind for u in ups].count("failed") == 3 and "queue full" in ups[-1].detail
        d.maintain(0.0, live)
        time.sleep(0.2)
        d.maintain(0.1, live)
        assert d.in_flight == 2 and d.queued == dmod.QUEUE_MAX - 2 and reviewer.max_running == 2
        # Queued longer than 20 s: cancelled with a reason, snapshot released.
        ups = d.maintain(20.5, live)
        assert d.queued == 0 and sum("queued over 20 s" in u.detail for u in ups) == dmod.QUEUE_MAX - 2
    finally:
        d.close()


def test_timeout_retries_once_after_10_s_then_fails_and_frees_the_slot(registry):
    reviewer = MockReviewer(lambda e, n: "hang")
    d = ReviewDispatcher(reviewer, timeout_sec=0.2)
    threads_before = threading.active_count()
    try:
        registry.sync(DEVICE, [obs("lying_down")])
        (k,) = registry.take_new_episodes()
        registry.apply_ai_update(d.submit(k, object(), 0.0))
        ups = drain(d, registry, 0.0)
        assert [u.kind for u in ups][-1] == "retry_wait" and "timeout" in ups[-1].detail
        assert d.in_flight == 0 and d.retry_waiting == 1
        assert drain(d, registry, 9.9) == [] and d.retry_waiting == 1          # not before 10 s
        ups = drain(d, registry, 10.0)
        assert [u.kind for u in ups] == ["requesting", "failed"] and ups[0].attempt_id != 1
        ai = registry.episodes[(DEVICE, 7, "lying_down")].ai
        assert ai.status == PENDING and ai.stage == "failed" and ai.detail.startswith("API failed: timeout")
        assert len(reviewer.calls) == 2 and d.in_flight == d.queued == d.retry_waiting == 0
    finally:
        d.close()
    assert threading.active_count() <= threads_before


def test_auth_errors_are_not_retried_and_block_later_sends():
    reviewer = MockReviewer(lambda e, n: ReviewError("auth", "auth/permission error (HTTP 401)"))
    d = ReviewDispatcher(reviewer)
    reg = AnomalyRegistry(mono=lambda: 0.0)
    try:
        reg.sync(DEVICE, [obs("lying_down", person_id=1), obs("lying_down", person_id=2)])
        k1, k2 = reg.take_new_episodes()
        reg.apply_ai_update(d.submit(k1, object(), 0.0))
        drain(d, reg, 0.0)
        reg.apply_ai_update(d.submit(k2, object(), 1.0))
        ups = drain(d, reg, 1.0)
        assert len(reviewer.calls) == 1                                      # the second one was never sent
        assert ups[-1].kind == "failed" and "not sent" in ups[-1].detail
        for k in (k1, k2):
            assert reg.episode(k).ai.status == PENDING and reg.episode(k).ai.stage == "failed"
    finally:
        d.close()


def test_insufficient_evidence_and_bad_requests_are_not_retried(registry):
    outcomes = iter([("insufficient", "only 1.2 s of data"), ReviewError("fatal", "request rejected (HTTP 400)")])
    reviewer = MockReviewer(lambda e, n: next(outcomes))
    d = ReviewDispatcher(reviewer)
    try:
        registry.sync(DEVICE, [obs("lying_down"), obs("loitering")])
        for k in registry.take_new_episodes():
            registry.apply_ai_update(d.submit(k, object(), 0.0))
        drain(d, registry, 0.0)
        drain(d, registry, 30.0)
        assert len(reviewer.calls) == 2
        stages = sorted(e.ai.stage for e in registry.episodes.values())
        assert stages == ["failed", "insufficient"] and all(e.ai.status == PENDING for e in registry.episodes.values())
    finally:
        d.close()


def test_ended_events_cancel_their_running_request_and_free_the_slot(registry):
    reviewer = MockReviewer(lambda e, n: "hang")
    d = ReviewDispatcher(reviewer)
    try:
        registry.sync(DEVICE, [obs("lying_down")])
        (k,) = registry.take_new_episodes()
        registry.apply_ai_update(d.submit(k, object(), 0.0))
        d.maintain(0.0, registry.is_live)
        time.sleep(0.1)
        registry.forget_persons(DEVICE, [7])
        ups = drain(d, registry, 0.5)
        assert any(u.kind == "cancelled" for u in ups) and d.in_flight == 0 and reviewer.running == 0
    finally:
        d.close()


# --- evidence ------------------------------------------------------------------------------------------

def test_evidence_snapshots_hold_only_that_person_and_say_what_is_missing(scene):
    device = main.DeviceDetectors(DEVICE, ZONES, 20)
    for k in range(141):                                           # 7 s; person 2 absent 4.0-4.5 s; gap 5-5.5 s
        t = k / 20
        if 5.0 < t < 5.5:
            continue                                               # the device produced nothing (grid gap)
        persons = [scene.person(1, x=2.0, pose="lying")]
        if not 4.0 <= t < 4.5:
            persons.append(scene.person(2, x=8.0, missing=(0, 1, 2) if t > 6 else ()))
        device.update(normalized(scene, t, persons, index=k))
    from anomaly_detection import EpisodeKey
    e = device.evidence(EpisodeKey("s", DEVICE, 2, "lying_down", 1))
    assert e.frames[-1][0] == scene.ns(7.0) and e.frames[0][0] == scene.ns(2.0)
    assert all(v is ABSENT or v.person_id == 2 for _, v in e.frames)
    payload = evidence_payload(e)
    runs = [r for r in payload["frames"] if "status" in r]
    assert {"person_not_observed", "device_no_frame"} == {r["status"] for r in runs}
    assert payload["coverage"]["device_missing_frames"] == 9
    assert any(r["joints"][0][0] is None for r in payload["frames"] if "joints" in r)  # null stays null
    t = device.evidence(EpisodeKey("s", DEVICE, 1, "trespassing", 2))
    tp = evidence_payload(t)
    assert t.geofence_hash == geofence_hash(ZONES) and tp["restricted_zones"][0]["zone_id"] == "zone_1"
    lo = evidence_payload(device.evidence(EpisodeKey("s", DEVICE, 1, "loitering", 3)))
    assert lo["coverage"]["requested_sec"] == 35.0 and lo["coverage"]["covered_sec"] == pytest.approx(7.0)
    assert "shorter than requested" in lo["coverage"]["note"] and "joints" not in str(lo["samples"][:3])
    text = str(payload) + str(tp) + str(lo)
    for leak in ("scenario", "ground_truth", "synthetic", "mock"):
        assert leak not in text.lower()


def test_request_body_uses_the_fixed_prompt_and_no_tools():
    body = prompt.request_body("lying_down", {"x": 1})
    assert body["model"] == "claude-opus-5-5" and "tools" not in body and "fallbacks" not in body
    assert body["output_config"]["format"]["schema"] == prompt.OUTPUT_SCHEMA and body["system"] == prompt.SYSTEM_PROMPT
    assert prompt.parse_verdict('{"evidence_sufficient": false, "verdict": "none", "explanation": "x"}')[0] == "insufficient"
    with pytest.raises(prompt.InvalidResponse):
        prompt.parse_verdict('{"evidence_sufficient": true, "verdict": "none", "explanation": "x"}')
    long = "First sentence about the hips at z 0.95 m. " * 12
    short = prompt.shorten(long)
    assert len(short) <= prompt.MAX_EXPLANATION_CHARS + 2 and short.endswith(". …")


# --- main loop integration (MOCK reviewer) -------------------------------------------------------------

def run_with(script, reviewer, **kw):
    transport = FakeTransport(script)
    main.run(transport, CONFIG, ZONES, clock=transport.clock, reviewer=reviewer, **kw)
    return transport


def ticks(t0, t1, step=0.25, real_sleep=0.02):
    """Idle ticks with no skeleton input (what the receiver returns after MAINTENANCE_SEC without a frame)."""
    t = t0
    while t < t1:
        time.sleep(real_sleep)
        yield t, None
        t += step


def test_published_json_keeps_the_contract_and_deny_filters_types(scene):
    reviewer = MockReviewer(lambda e, n: ("sleep", 0.05, ("confirm", "mock") if e.anomaly_type == "lying_down"
                                          else ("deny", "mock")))

    def script(transport):
        yield from stream(scene, 0, 3, lambda t: [scene.person(7, x=2.0, pose="lying")])   # lying + trespassing
        yield from ticks(3.0, 3.6)                                                          # no input: results land
        yield from stream(scene, 3.6, 8, lambda t: [scene.person(7, x=2.0, pose="lying")])

    transport = run_with(script, reviewer)
    published = transport.published()
    assert published and all(set(p) == CONTRACT_FIELDS for _, p in published)       # no AI field, ever
    assert len(transport.ids()) == 1
    early = [p for at, p in published if at < 3.0]
    late = [p for at, p in published if at > 4.0]
    assert early and all(p["types"] == ["lying_down", "trespassing"] for p in early)
    assert late and all(p["types"] == ["lying_down"] for p in late)
    assert all(p["types"] for _, p in published)
    assert late[-1]["confidence"] == pytest.approx(1.0) and len(reviewer.calls) == 2


def test_all_denied_stops_publishing_and_does_not_ask_again(scene):
    reviewer = MockReviewer(lambda e, n: ("deny", "mock"))

    def script(transport):
        yield from stream(scene, 0, 3, lambda t: [scene.person(7, x=8.0, pose="lying")])
        yield from ticks(3.0, 3.6)
        yield from stream(scene, 3.6, 10, lambda t: [scene.person(7, x=8.0, pose="lying")])

    transport = run_with(script, reviewer)
    assert len(transport.ids()) == 1 and max(at for at, _ in transport.published()) < 3.7
    assert len(reviewer.calls) == 1


def test_results_retries_and_silent_devices_are_handled_without_input(scene, monkeypatch):
    reviewer = MockReviewer(lambda e, n: ("sleep", 0.1, ("confirm", "mock")))
    holder, seen = {}, {}
    real = main.AnomalyRegistry
    monkeypatch.setattr(main, "AnomalyRegistry", lambda *a, **k: holder.setdefault("r", real(*a, **k)))

    def script(transport):
        yield from stream(scene, 0, 3, lambda t: [scene.person(7, x=8.0, pose="lying")])
        yield from ticks(3.0, 4.0, real_sleep=0.1)
        seen["after_ticks"] = dict(holder["r"].episodes)
        yield from ticks(4.0, 10.0, real_sleep=0.0)                     # silence > 5 s: device dropped
        seen["after_silence"] = dict(holder["r"].episodes)

    run_with(script, reviewer)
    (ep,) = seen["after_ticks"].values()
    assert ep.ai.status == CONFIRM                                        # applied during the idle ticks
    assert seen["after_silence"] == {}


def test_backwards_source_time_starts_a_new_device_session(scene):
    reviewer = MockReviewer(lambda e, n: ("confirm", "mock"))

    def script(transport):
        yield from stream(scene, 0, 3, lambda t: [scene.person(7, x=8.0, pose="lying")])
        for k in range(60):                                              # source clock jumps 100 s back
            yield 3.0 + k / 20, normalized(scene, -100 + k / 20, [scene.person(7, x=8.0, pose="lying")], index=k)

    transport = run_with(script, reviewer)
    assert len(transport.ids()) == 2                                     # old event dropped, new session


# --- display -------------------------------------------------------------------------------------------

def tv(status, decided=None, rule_active=True, stage="requesting", explanation="because", since=0.0):
    return vs.TypeView("lying_down", rule_active, status != "deny", 0.9, 0.9, status, stage, "", explanation,
                       since, decided, None)


def test_type_markers_and_reasons_follow_their_own_monotonic_windows():
    assert vs.DENY_SHOW_SEC == 10.0 and vs.CONFIRM_REASON_SEC == 5.0             # current display policy
    deny, confirm = tv("deny", decided=10.0, rule_active=True), tv("confirm", decided=10.0)
    assert vs.type_visible(deny, 19.9) and not vs.type_visible(deny, 20.1)       # 10 s, then gone
    assert vs.type_rgb(deny, 10.0) != vs.type_rgb(deny, 10.2)                    # blinking
    assert vs.type_visible(confirm, 100.0)                                       # green until the event ends
    a = vs.AnomalyView(DEVICE, 7, "id", ("lying_down",), (), 0.0, False, 0, 0, 1, (confirm,))
    rows, _ = vs.ai_rows((a,), (), 14.9)
    assert rows[0][5] == "because"
    rows, _ = vs.ai_rows((a,), (), 15.1)
    assert rows[0][5] == "" and rows[0][3] == "confirm"                          # reason hidden after 5 s
    # The same snapshot again later does not restart anything: timing depends only on decided_at.
    assert vs.ai_rows((a,), (), 15.1) == vs.ai_rows((a,), (), 15.1)


def test_two_types_of_one_person_have_independent_colours_and_rows_are_bounded():
    confirm = vs.TypeView("lying_down", True, True, 0.9, 0.95, "confirm", "done", "", "lying", 0, 1.0, None)
    deny = vs.TypeView("trespassing", True, False, 0.9, 0.9, "deny", "done", "", "outside", 0, 2.0, None)
    a = vs.AnomalyView(DEVICE, 7, "id", ("lying_down",), (), 0.0, False, 0, 0, 1, (confirm, deny))
    assert vs.type_rgb(confirm, 2.0) != vs.type_rgb(deny, 2.0)
    rows, _ = vs.ai_rows((a,), (), 3.0)
    assert {(r[2], r[3]) for r in rows} == {("lying_down", "confirm"), ("trespassing", "deny")}
    later = 2.0 + vs.DENY_SHOW_SEC + 0.5                                         # past the deny display window
    rows, _ = vs.ai_rows((a,), (), later - 1.0)
    assert ("trespassing", "deny") in {(r[2], r[3]) for r in rows}               # still shown inside the window
    rows, _ = vs.ai_rows((a,), (), later)
    assert {(r[2], r[3]) for r in rows} == {("lying_down", "confirm"), ("trespassing", "suppressed")}
    sup = next(r for r in rows if r[3] == "suppressed")
    assert sup[5] == "" and sup[6] != vs.STATUS_RGB["deny"]                      # no red, no reason afterwards
    assert not vs.type_visible(deny, later) and vs.type_visible(confirm, later)  # red ring gone, green stays
    many = tuple(vs.AnomalyView(DEVICE, i, "id", (), (), 0, False, 0, 0, 0, (tv("pending"),)) for i in range(30))
    rows, hidden = vs.ai_rows(many, (), 1.0)
    assert len(rows) == vs.MAX_AI_ROWS and hidden == 30 - vs.MAX_AI_ROWS


def test_bridge_views_carry_per_type_state(registry):
    registry.sync(DEVICE, [obs("lying_down"), obs("trespassing")])
    ly, tr = registry.take_new_episodes()
    registry.apply_ai_update(update(tr, "requesting", attempt=2))
    registry.apply_ai_update(update(tr, "deny", attempt=2, at=5.0))
    (view,) = bridge.anomaly_views(registry)
    assert view.types == ("lying_down",)
    assert {t.anomaly_type: t.ai_status for t in view.type_views} == {"lying_down": "pending", "trespassing": "deny"}
