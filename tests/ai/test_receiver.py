"""main.SkeletonReceiver: the application-side receiver thread + bounded queue that lets the main loop handle AI
results, retries, cleanup and the view while no skeleton frames arrive. Transport is unchanged.

Real time and real threads (marker real_receiver). Every reviewer is a MOCK; nothing reaches the Claude API."""

import asyncio
import json
import queue
import threading
import time
from multiprocessing import Pipe

import pytest

import main
from anomaly_detection import CONFIRM, DENY
from anomaly_detection.ai_confirmation import ReviewResult
from tests.detectors.test_pipeline import CONFIG, FakeSession, FakeTransport, ZONES, normalized
from transport import ZenohTransport, keys
from visualization import bridge
from visualization import scene as vs

pytestmark = pytest.mark.real_receiver


CLOSED = object()


class MonoClock:
    @property
    def now(self):
        return time.monotonic()


class LiveTransport(FakeTransport):
    """Real ZenohTransport publish path on a fake session; skeleton frames are fed by the test in real time.
    Like the real transport, subscribe_skeletons() blocks until a frame arrives and ends on close()."""

    def __init__(self):
        super().__init__(script=None)
        self._session = FakeSession(MonoClock())
        self.inbox = queue.Queue()
        self.subscriptions = 0

    def subscribe_skeletons(self, device_id="*"):
        self.subscriptions += 1

        def frames():
            while True:
                item = self.inbox.get()
                if item is CLOSED:
                    return
                yield item
        return frames()

    def close(self):
        self.inbox.put(CLOSED)


class GatedReviewer:
    """MOCK: answers only after `release` is set (i.e. after skeleton input has stopped), then `delay` s."""

    def __init__(self, verdicts, release, delay=0.3):
        self.verdicts, self.release, self.delay = verdicts, release, delay
        self.calls, self.answered = [], []

    async def review(self, evidence):
        self.calls.append(evidence.anomaly_type)
        while not self.release.is_set():
            await asyncio.sleep(0.02)
        await asyncio.sleep(self.delay)
        self.answered.append((time.monotonic(), evidence.anomaly_type))
        return ReviewResult(*self.verdicts[evidence.anomaly_type])

    async def aclose(self):
        return None


class FakeProcess:
    def poll(self):
        return None

    def wait(self, timeout=None):
        return 0

    def terminate(self):
        pass

    kill = terminate


class ViewerEnd(threading.Thread):
    """Stands in for the viewer process at the other end of the real bridge pipe: acks every snapshot and
    records (receive time, anomalies, notices)."""

    def __init__(self, conn):
        super().__init__(name="test-viewer", daemon=True)
        self.conn, self.snapshots, self.stop = conn, [], threading.Event()

    def run(self):
        self.conn.send(("ready", None))
        try:
            while not self.stop.is_set():
                if self.conn.poll(0.05):
                    kind, data = self.conn.recv()
                    if kind == "snapshot":
                        self.snapshots.append((time.monotonic(), data["anomalies"], data["notices"]))
                        self.conn.send(("ack", None))
        except (EOFError, OSError):
            pass


def feed(transport, scene, t0, t1, persons_at, fps=20):
    """Real-time skeleton input. Returns the wall time of the last frame put."""
    start = time.monotonic()
    for k in range(round(t0 * fps), round(t1 * fps)):
        t = k / fps
        delay = start + (t - t0) - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        transport.inbox.put(normalized(scene, t, persons_at(t), index=k))
    return time.monotonic()


def start_main(transport, reviewer, holder, view=None):
    real = main.AnomalyRegistry
    receiver = main.SkeletonReceiver(transport)
    orig = main.AnomalyRegistry

    def make(*a, **k):
        return holder.setdefault("r", real(*a, **k))

    main.AnomalyRegistry = make
    thread = threading.Thread(target=main.run, name="test-main", daemon=True, kwargs=dict(
        transport=transport, config=CONFIG, zones=ZONES, clock=time.monotonic, reviewer=reviewer, view=view,
        receiver=receiver))
    thread.start()
    return thread, receiver, lambda: setattr(main, "AnomalyRegistry", orig)


def shutdown(transport, thread, receiver):
    """What main() does: close the transport (ends the stream), then join."""
    transport.close()
    thread.join(5.0)
    assert not thread.is_alive(), "main loop did not return after the stream ended"
    assert receiver.join(main.RECEIVER_JOIN_SEC) and not receiver.alive


def lingering(before):
    return [t for t in threading.enumerate() if t not in before and t.is_alive()]


# --- SkeletonReceiver unit behaviour --------------------------------------------------------------------

class ListTransport:
    def __init__(self, items, block=None, error=None):
        self.items, self.block, self.error = items, block, error

    def subscribe_skeletons(self, device_id="*"):
        def frames():
            yield from self.items
            if self.block is not None:
                self.block.wait()
            if self.error is not None:
                raise self.error
        return frames()


def test_get_waits_at_most_the_timeout_and_reports_the_end():
    block = threading.Event()
    receiver = main.SkeletonReceiver(ListTransport([{"n": 1}], block=block))
    assert receiver.get(0.5) == {"n": 1}
    t0 = time.monotonic()
    assert receiver.get(0.5) is None                       # no input: back after the timeout, not blocked
    assert 0.45 <= time.monotonic() - t0 < 0.8
    block.set()
    assert receiver.get(0.5) is main.STREAM_END
    assert receiver.join(1.0)


def test_queue_is_bounded_and_drops_the_oldest(capsys):
    block = threading.Event()
    receiver = main.SkeletonReceiver(ListTransport([{"n": i} for i in range(1000)], block=block))
    deadline = time.monotonic() + 2.0
    while receiver.dropped < 1000 - main.FRAME_QUEUE_MAX and time.monotonic() < deadline:
        time.sleep(0.01)
    assert len(receiver._items) == main.FRAME_QUEUE_MAX
    assert receiver.dropped == 1000 - main.FRAME_QUEUE_MAX
    assert receiver.get(0.1) == {"n": 1000 - main.FRAME_QUEUE_MAX}   # the newest 64 survive, oldest first
    assert "dropped 936 oldest skeleton frame(s)" in capsys.readouterr().out
    block.set()
    assert receiver.join(1.0)


def test_a_stream_error_is_raised_on_the_main_thread_after_the_queued_frames():
    receiver = main.SkeletonReceiver(ListTransport([{"n": 1}], error=RuntimeError("decoder broke")))
    assert receiver.get(0.5) == {"n": 1}
    with pytest.raises(RuntimeError, match="decoder broke"):
        receiver.get(0.5)
    assert receiver.join(1.0)


def test_real_zenoh_frames_flow_and_close_ends_the_receiver_thread():
    """Unmodified ZenohTransport (peer mode, no router): its iterator ends on close(), so does the thread."""
    transport = ZenohTransport(router="tcp/127.0.0.1:17999", mode="peer")
    transport.connect()
    before = set(threading.enumerate())
    try:
        receiver = main.SkeletonReceiver(transport)
        frame = {"device_id": "iot-01", "timestamp": 1.0, "frame_index": 0, "persons": []}
        got = None
        for _ in range(20):
            transport._session.put(keys.device_skeleton("iot-01"), json.dumps(frame).encode())
            got = receiver.get(0.25)
            if got is not None:
                break
        assert got is not None and got["device_id"] == "iot-01"
    finally:
        transport.close()
    assert receiver.join(main.RECEIVER_JOIN_SEC), "receiver thread still alive after transport.close()"
    while receiver.get(0.0) is not main.STREAM_END:
        pass
    assert [t for t in lingering(before) if t.name == "skeleton-receiver"] == []


# --- end to end: AI results with no skeleton input ------------------------------------------------------

def test_confirm_and_deny_update_registry_and_view_after_input_stopped(scene, monkeypatch):
    """lying_down + trespassing go pending; input stops; only then the MOCK answers confirm / deny. The
    registry (main thread) and the real bridge snapshots must show both without any new frame, the deny shows
    for DENY_SHOW_SEC and then disappears, and every thread ends on shutdown.

    The silent-device timeout is raised for this test only, so the device is still live when the 10 s deny
    window ends: otherwise the row would disappear because the device was dropped, not because of the window."""
    monkeypatch.setattr(main, "SILENT_DEVICE_SEC", vs.DENY_SHOW_SEC + 5.0)
    before = set(threading.enumerate())
    transport, release, holder = LiveTransport(), threading.Event(), {}
    reviewer = GatedReviewer({"lying_down": ("confirm", "mock lying"), "trespassing": ("deny", "mock outside")},
                             release)
    conn_main, conn_view = Pipe()
    viewer_end = ViewerEnd(conn_view)
    viewer_end.start()
    view = bridge.Visualizer(FakeProcess(), conn_main, list(CONFIG["devices"]), lambda d, age: None, 2.0)
    thread, receiver, restore = start_main(transport, reviewer, holder, view=view)
    try:
        last_frame_at = feed(transport, scene, 0.0, 3.0, lambda t: [scene.person(7, x=2.0, pose="lying")])
        registry = holder["r"]
        assert sorted(reviewer.calls) == ["lying_down", "trespassing"]    # both pending, requests in flight
        release.set()                                                    # input has stopped: let the MOCK answer
        time.sleep(vs.DENY_SHOW_SEC + 1.5)    # < SILENT_DEVICE_SEC (patched): device still live; > deny window
        statuses = {e.key.anomaly_type: e.ai.status for e in registry.episodes.values()}
        assert statuses == {"lying_down": CONFIRM, "trespassing": DENY}
        assert all(at > last_frame_at for at, _ in reviewer.answered)   # results came after the last frame
        assert transport.inbox.empty()                                   # ...and no frame was fed since
        published = [(at, p) for at, _, p in transport._session.puts if at > last_frame_at]
        assert published and published[-1][1]["types"] == ["lying_down"]   # deny removed it, no new frame needed
    finally:
        shutdown(transport, thread, receiver)
        restore()
        viewer_end.stop.set()
        viewer_end.join(2.0)

    # View: AI states reached the viewer in snapshots taken after the input stopped.
    def rows(snap):
        at, anomalies, notices = snap
        return {(r[2], r[3]) for r in vs.ai_rows(anomalies, notices, at)[0]}

    deny_tv = next(tv for _, anomalies, _ in reversed(viewer_end.snapshots) for a in anomalies for tv in a.type_views
                   if tv.anomaly_type == "trespassing" and tv.ai_status == "deny")
    decided = deny_tv.decided_at
    assert decided > last_frame_at
    after = [s for s in viewer_end.snapshots if s[0] > decided]
    shown = [s for s in after if s[0] - decided <= vs.DENY_SHOW_SEC - 0.1]
    gone = [s for s in after if s[0] - decided >= vs.DENY_SHOW_SEC + 0.1]
    assert shown and all(("trespassing", "deny") in rows(s) for s in shown)
    assert gone and all(("trespassing", "deny") not in rows(s) for s in gone)
    assert all(("lying_down", "confirm") in rows(s) for s in after)
    assert not any(vs.type_visible(tv, s[0]) for s in gone for a in s[1] for tv in a.type_views
                   if tv.ai_status == "deny")

    # Shutdown: receiver, AI worker and visualizer sender all gone; nothing left behind.
    assert lingering(before) == [], [t.name for t in lingering(before)]


def test_late_results_do_not_revive_an_expired_or_resolved_event(scene, monkeypatch):
    """Silent device dropped (expired) and operator-resolved events stay ended when a late verdict lands."""
    monkeypatch.setattr(main, "SILENT_DEVICE_SEC", 1.5)
    before = set(threading.enumerate())

    # 1) expired: the device goes silent past SILENT_DEVICE_SEC before the MOCK answers.
    transport, release, holder = LiveTransport(), threading.Event(), {}
    reviewer = GatedReviewer({"lying_down": ("confirm", "late"), "trespassing": ("confirm", "late")}, release)
    thread, receiver, restore = start_main(transport, reviewer, holder)
    try:
        # Outside the zone (lying_down only): a tracked trespassing event would outlive the device session.
        last = feed(transport, scene, 0.0, 3.0, lambda t: [scene.person(7, x=8.0, pose="lying")])
        time.sleep(2.2)                                    # idle ticks drop the silent device (no frame needed)
        assert holder["r"].episodes == {} and holder["r"].active == {}
        release.set()
        time.sleep(1.0)
        assert holder["r"].episodes == {} and holder["r"].active == {}   # not re-created by the late result
        assert not [p for at, _, p in transport._session.puts if at > last + 1.6]   # nothing published again
    finally:
        shutdown(transport, thread, receiver)
        restore()

    # 2) resolved by the operator while pending: the late confirm does not re-publish it.
    monkeypatch.setattr(main, "SILENT_DEVICE_SEC", 4.0)
    transport, release, holder = LiveTransport(), threading.Event(), {}
    reviewer = GatedReviewer({"lying_down": ("confirm", "late"), "trespassing": ("confirm", "late")}, release)
    thread, receiver, restore = start_main(transport, reviewer, holder)
    try:
        feed(transport, scene, 0.0, 3.0, lambda t: [scene.person(7, x=2.0, pose="lying")])
        (entry,) = holder["r"].active.values()
        transport.resolve({"anomaly_id": entry.anomaly_id})   # as from Zenoh's thread
        time.sleep(0.8)                                       # applied on an idle tick
        assert entry.resolved
        resolved_at = time.monotonic()
        release.set()
        time.sleep(1.0)                                       # 1.8 s silent < SILENT_DEVICE_SEC 4 s: still live
        assert {e.ai.status for e in holder["r"].episodes.values()} == {CONFIRM}   # the late result did land
        assert entry.resolved and holder["r"].payloads() == []
        assert not [p for at, _, p in transport._session.puts if at > resolved_at]
    finally:
        shutdown(transport, thread, receiver)
        restore()
    assert lingering(before) == [], [t.name for t in lingering(before)]


def test_main_closes_transport_then_joins_the_receiver(monkeypatch):
    """main(): KeyboardInterrupt in run() -> transport.close() ends the stream -> receiver thread joined."""
    created = {}

    class Transport(LiveTransport):
        def __init__(self, router):
            super().__init__()
            created["t"] = self

        def connect(self):
            return self

    def interrupted_run(*a, receiver, **k):
        created["receiver"] = receiver
        raise KeyboardInterrupt

    monkeypatch.setattr(main, "ZenohTransport", Transport)
    monkeypatch.setattr(main, "run", interrupted_run)
    monkeypatch.setattr("sys.argv", ["main.py"])
    main.main()
    assert not created["receiver"].alive
