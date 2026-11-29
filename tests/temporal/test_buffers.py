import threading

from temporal import NormalizedFrameQueue, RawTemporalBuffer
from temporal.frames import RawFrame

MS = 1_000_000


def raw(t_ms: int) -> RawFrame:
    return RawFrame(ts_ns=t_ms * MS, persons=())


def times(frames) -> list:
    return [f.ts_ns // MS for f in frames]


# --- RawTemporalBuffer ---

def test_append_and_snapshot():
    buf = RawTemporalBuffer()
    for t in (0, 33, 66):
        assert buf.append(raw(t))
    snap = buf.snapshot(0, 66 * MS)
    assert isinstance(snap, tuple)
    assert times(snap) == [0, 33, 66]
    assert buf.latest_ns == 66 * MS


def test_out_of_order_frame_is_inserted_sorted():
    buf = RawTemporalBuffer()
    for t in (0, 66, 33, 100, 80):
        buf.append(raw(t))
    assert times(buf.snapshot(0, 10**12)) == [0, 33, 66, 80, 100]


def test_snapshot_bounds_are_inclusive():
    buf = RawTemporalBuffer()
    for t in (0, 50, 100, 150):
        buf.append(raw(t))
    assert times(buf.snapshot(50 * MS, 100 * MS)) == [50, 100]


def test_prune_keeps_one_second_of_source_time():
    buf = RawTemporalBuffer()
    for t in range(0, 1501, 100):
        buf.append(raw(t))
    buf.prune()
    assert times(buf.snapshot(0, 10**12))[0] == 500
    assert len(buf) == 11


def test_frame_older_than_retention_cutoff_is_rejected():
    buf = RawTemporalBuffer()
    buf.append(raw(2000))
    assert not buf.append(raw(999))
    assert buf.append(raw(1000))
    assert times(buf.snapshot(0, 10**12)) == [1000, 2000]


def test_concurrent_appends_stay_sorted_and_complete():
    buf = RawTemporalBuffer(retention_sec=1000.0)

    def worker(offset):
        for k in range(250):
            buf.append(raw(k * 4 + offset))

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    snap = buf.snapshot(0, 10**12)
    assert len(snap) == 1000
    assert times(snap) == sorted(times(snap))


# --- NormalizedFrameQueue ---

def test_queue_is_fifo():
    q = NormalizedFrameQueue(maxlen=4)
    for i in range(3):
        q.put({"i": i})
    assert [q.get()["i"] for _ in range(3)] == [0, 1, 2]
    assert q.get() is None


def test_queue_default_maxlen_is_128_and_configurable():
    q = NormalizedFrameQueue()
    for i in range(200):
        q.put({"i": i})
    assert len(q) == 128
    small = NormalizedFrameQueue(maxlen=5)
    for i in range(7):
        small.put({"i": i})
    assert len(small) == 5


def test_full_queue_drops_oldest_and_keeps_newest():
    q = NormalizedFrameQueue(maxlen=3)
    for i in range(5):
        q.put({"i": i})
    assert q.dropped == 2
    assert [f["i"] for f in q.drain()] == [2, 3, 4]
    assert len(q) == 0


def test_concurrent_puts_respect_maxlen():
    q = NormalizedFrameQueue(maxlen=128)

    def worker():
        for i in range(500):
            q.put({"i": i})

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(q) == 128
    assert q.dropped == 4 * 500 - 128
