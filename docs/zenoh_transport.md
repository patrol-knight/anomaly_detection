# Using `ZenohTransport` for Anomaly Detection

[`ZenohTransport`](../transport/client.py) lets anomaly detection receive
skeleton frames and device locations, exchange anomalies with
`mission_manager`, and get the restricted zones. You never need to
`import zenoh` yourself. The transport owns the session, the key expressions
and the wire encoding, and your code only passes and receives plain Python
values. [`topics_format.md`](./topics_format.md) describes every payload.

```mermaid
flowchart LR
    BR["zenoh_bridge"]
    subgraph AD["anomaly_detection"]
        T["ZenohTransport"]
        D["Detector/Tracker"]
        Y[("config/geofences.yaml")]
    end
    MM["mission_manager"]

    BR -->|"devices/{device_id}/skeleton"| T
    BR -->|"devices/{device_id}/state"| T
    T -->|"subscribe_skeletons()"| D
    T -->|"device_state()"| D
    D -->|"publish_anomaly()"| T
    T -->|"anomalies/{anomaly_id}/state"| MM
    MM -->|"anomalies/{anomaly_id}/feedback"| T
    T -->|"on_anomaly_resolved()"| D
    D -->|"fetch_geofences()"| T
    T -.->|"query geofences/restricted_zones"| MM
    MM -.->|"reply: full zone set"| T
    T <-->|"read at connect, replaced on change"| Y
```

## 1. Connecting

```python
from transport import ZenohTransport

transport = ZenohTransport(
    router="tcp/192.168.1.10:7447",
    geofence_path="config/geofences.yaml",
)
transport.connect()      # blocks and retries until the router is reachable
...
transport.close()        # undeclares subscribers and closes the session
```

It also works as a context manager:

```python
with ZenohTransport(router="tcp/localhost:7447") as transport:
    ...
```

| Constructor | Default | Meaning |
|---|---|---|
| `router` | `tcp/localhost:7447` | Zenoh router (`zenohd`) endpoint |
| `mode` | `client` | Zenoh session mode, normally left as is |
| `max_queue` | `128` | Ring buffer size for `subscribe_skeletons()` |
| `geofence_path` | `None` | Restricted-zones YAML file. Set it to use section 6 |

Every other method raises `RuntimeError` if called before `connect()`. With a
`geofence_path`, `connect()` raises if that file is missing or invalid.

## 2. Receiving skeleton frames

`subscribe_skeletons()` is a blocking generator. Frames are processed on your
thread as you iterate:

```python
for frame in transport.subscribe_skeletons():          # "*" = every device
    for person in frame["persons"]:
        joints = [j for j in person["joints"] if j[0] is not None]
        ...

for frame in transport.subscribe_skeletons("iot-01"):  # one device only
    ...
```

Each `frame` is a dict:

```python
{
    "device_id": "iot-01",
    "timestamp": 1793721600.125,                       # capture time, unix seconds
    "frame_index": 42,
    "persons": [
        {
            "person_id": 7,                            # unique per device only
            "score": 0.96,
            "joints": [[4.23, 1.88, 1.64, 0.97], [None, None, None, 0.91], ...],  # 17 joints
            "connections": [[15, 13], [13, 11], ...],
        },
    ],
}
```

- Each joint is `[X, Y, Z, confidence]`: map-frame meters, with `Z` as the
  height above the ground. `X`, `Y`, `Z` are all `None` when the joint has no
  usable position, so check before using them.
- `persons` can be empty. That frame still tells you nobody is in view.
- `"*"` also receives devices that come online later.
- Frames go through a ring of `max_queue`, shared by the devices of that
  subscription. When it's full, the oldest frames are dropped, so a slow
  consumer processes recent frames instead of falling behind.
- Malformed payloads are logged and dropped before they reach you.

## 3. Publishing anomalies

```python
from transport import new_anomaly_id

anomaly_id = new_anomaly_id()                 # once, when your detector decides a new event started

transport.publish_anomaly(
    anomaly_id=anomaly_id,
    detected_at=1759665600.123,               # when the event started, unix seconds
    source_device_id="iot-01",
    types=["lying_down", "loitering"],
    x=12.4,
    y=-3.1,
    confidence=0.92,
    degrade_sec=30.0,
)
```

The **first** publish of an `anomaly_id` creates the anomaly. Every later publish with the same id **refreshes** it. Both
use the same call, and every field is required each time. `updated_at` is
added for you in transport. The call returns the payload it sent. A value that breaks the contract raises `ValueError` naming the field. A
missing or misspelled argument raises `TypeError`.

### Lifetime rules

```mermaid
sequenceDiagram
    participant D as detector
    participant M as mission_manager

    Note left of D: event starts
    D->>M: publish_anomaly (new id, degrade_sec=30)
    Note right of M: shown in the UI, expires in 30 s
    loop while the event lasts
        D->>M: publish_anomaly (same id, every field)
        Note right of M: expiry pushed back
    end
    Note left of D: event ends: stop refreshing
    Note right of M: removed after expiry
```

`mission_manager` keeps each anomaly until expire time. A refresh can only extend
the lifetime, never shorten it, and there is no "end" message. That gives you
four rules:

1. **Refresh while the event lasts.** Publish again before `degrade_sec`
   runs out. Don't publish on every frame.
2. **Time refreshes with the wall clock** (`time.time()`), not with frame
   timestamps. `mission_manager` counts the grace period from when it
   *receives* a message.
3. **To end an event, stop refreshing.** It disappears after `degrade_sec`.
   If it comes back after that, it's a new event, use a new id.
4. **Never publish a resolved anomaly again** (see the next section).

## 4. Receiving resolutions

When the operator verifies or dismisses an anomaly on `mission_manager`,
your callback receives a dict:

```python
transport.on_anomaly_resolved(callback)       # callback(feedback: dict)

{"anomaly_id": "6f1c2a8e-...", "resolution": "true_positive", "resolved_at": 1759666000.0}
```

```mermaid
sequenceDiagram
    participant D as Your detector
    participant M as mission_manager
    participant O as Operator

    D->>M: publish_anomaly (id A)
    O->>M: verify / dismiss A
    M->>D: on_anomaly_resolved (feedback for A)
    Note left of D: add A to resolved_ids, keep tracking the event
    D--xM: never publish A again
```

- After a resolution, **stop publishing that id, but keep tracking the
  event** until it really ends. If you forget it right away, the next frame
  looks like a new event and the operator sees the same thing again.
- The simplest way: add the id to a set, and skip publishing any id in it.
  `set.add()` and `in` are atomic, so the set needs no lock even though the
  callback runs on Zenoh's thread. Remove the id when the event ends, so the
  set doesn't grow forever.

  ```python
  resolved_ids = set()
  transport.on_anomaly_resolved(lambda feedback: resolved_ids.add(feedback["anomaly_id"]))
  ```

- The callback runs on Zenoh's thread: keep it short. If it needs to do more
  than that, hand the feedback to your main loop through a `queue.Queue`.
- Delivery is best-effort: a resolution sent while your process is down is
  lost. `mission_manager` ignores refreshes of resolved anomalies, so this
  is safe.

## 5. Reading device location

The transport caches the latest `devices/{device_id}/state` of every device
from `connect()` on, so a main loop can read it without a thread hand-off:

```python
transport.device_state("iot-01")                   # dict | None
transport.device_state("iot-01", max_age_sec=2.0)  # None once the state is too old
transport.device_states()                          # {device_id: dict}
transport.device_states(max_age_sec=2.0)           # leaves out the old ones

transport.on_device_state(callback, device_id="*") # callback(state: dict), on every update
```

For example, to read where a device is:

```python
state = transport.device_state("husky-01", max_age_sec=2.0)
if state is None:
    ...                                            # nothing received recently
elif state["pose"] is None:
    ...                                            # online, but not localized
else:
    x, y, yaw = state["pose"]["x"], state["pose"]["y"], state["pose"]["yaw"]
```

The state is a dict:

```python
{
    "device_id": "iot-01",
    "pose": {"frame_id": "map", "x": -50.0, "y": 65.0, "yaw": 0.0},
    "timestamp": 1793721600.125,
    # ... plus every other field the bridge sends
}
```

- `pose` is `None` while a robot isn't localized. The device is still online
  and its other fields are valid.
- The cache keeps a device's last state after it goes offline. Pass
  `max_age_sec` wherever an old pose would be wrong.
- A state with a missing or malformed `device_id`, `pose` or `timestamp` is
  logged and dropped. `pose: null` is valid.

## 6. Getting geofences

Call `fetch_geofences()` whenever you want the current restricted zones. It
asks `mission_manager`, and without a reply it returns the last known zones, so
the same code works with or without `mission_manager`:

```python
transport = ZenohTransport(router=router, geofence_path="config/geofences.yaml")
transport.connect()
zones = parse_restricted_zones(transport.fetch_geofences())

# In the main loop, every few seconds:
if geofence_refresh.due(now):
    zones = parse_restricted_zones(transport.fetch_geofences())
```

It returns the same shape as the file:

```python
{"restricted_zones": {"zone_1": {"frame_id": "map", "polygon": [[1.0, -1.0], ...]}}}
```

```mermaid
sequenceDiagram
    participant D as Your detector
    participant T as ZenohTransport
    participant M as mission_manager
    participant Y as geofences.yaml

    Note over T,Y: connect(): load the last known zones
    D->>T: fetch_geofences()
    T->>M: query geofences/restricted_zones
    alt mission_manager replies with different zones
        M-->>T: full zone set
        T->>Y: replace the file
        T-->>D: new zones
    else no reply, an invalid reply or the same zones
        T-->>D: last known zones
    end
```

- It blocks for up to `timeout_sec` (default 1 second) when `mission_manager`
  is slow. Call it at startup and every few seconds, not on every frame.
- Zones change only when you call it, so that interval is how long a zone
  change can take to reach your detector.
- Different zones replace the file, so they survive a restart. The file's
  comments are replaced by a short header.
- An invalid reply is logged and rejected as a whole.
- `restricted_zones: {}` is valid: there are no restricted zones.

### What `mission_manager` has to do

Declare a queryable on `geofences/restricted_zones` that replies with the
**full** zone set. There is nothing to publish. Nothing on the anomaly
detection side changes when it starts replying.

```json
{
  "restricted_zones": {
    "zone_1": {
      "frame_id": "map",
      "polygon": [[1.0, -1.0], [3.0, -1.0], [3.0, 1.0], [1.0, 1.0]]
    }
  }
}
```

## 7. Threading

- `publish_anomaly()`, `device_state()`, `device_states()` and
  `fetch_geofences()` can be called from any of your threads.
- Callbacks (`on_anomaly_resolved`, `on_device_state`) run on Zenoh's threads:
  keep them short. An exception raised in a callback is logged and doesn't stop
  later messages.
- Never call `fetch_geofences()` from a callback. The reply can't arrive while
  the callback holds Zenoh's thread, so the call waits for the whole timeout and
  returns the last known zones. Do it on your own thread instead.
- Anything a callback shares with your other threads needs a lock or a queue.

## 8. Examples

### 8.1 A single main loop

[`transport/example.py`](../transport/example.py) is a complete, runnable
version of this, which also uses `fetch_geofences()` and `device_state()`. The
rules (every joint near the ground, inside a restricted zone) are only
placeholders; the point is the event bookkeeping around `publish_anomaly()`.

```python
REFRESH_SEC = DEGRADE_SEC / 3

resolved_ids = set()
transport.on_anomaly_resolved(lambda feedback: resolved_ids.add(feedback["anomaly_id"]))
events = {}                                       # (device_id, person_id) -> Event

for frame in transport.subscribe_skeletons():
    now = time.time()

    for person in frame["persons"]:
        if not is_anomalous(person):
            continue
        key = (frame["device_id"], person["person_id"])
        event = events.get(key)
        if event is None:                         # a new event: the detector creates the id
            event = events[key] = Event(anomaly_id=new_anomaly_id(), started_at=frame["timestamp"], ...)
        event.update(person, seen_at=now)

        if event.anomaly_id in resolved_ids:      # resolved: keep tracking, never publish again
            continue
        if now - event.last_published_at >= REFRESH_SEC:
            transport.publish_anomaly(
                anomaly_id=event.anomaly_id,
                detected_at=event.started_at,
                source_device_id=frame["device_id"],
                types=event.types,
                x=event.x,
                y=event.y,
                confidence=event.confidence,
                degrade_sec=DEGRADE_SEC,
            )
            event.last_published_at = now

    forget_events_not_seen_for(events, LOST_SEC, now)   # ended: stop refreshing, drop its id from resolved_ids
```

### 8.2 Per-device workers

With one shared `subscribe_skeletons()` buffer, a busy device can push another
device's frames out. To isolate devices, give each one its own subscription and
thread, so each gets its own ring:

```python
def worker(device_id):
    for frame in transport.subscribe_skeletons(device_id):
        process(frame)

for device_id in ("iot-01", "iot-02"):
    threading.Thread(target=worker, args=(device_id,), daemon=True).start()
```

Workers can call `publish_anomaly()` directly. Lock any state they share, such
as events seen by more than one camera.
