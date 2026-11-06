# Using `ZenohTransport` for Anomaly Detection

[`ZenohTransport`](../transport/client.py) lets anomaly detection receive
skeleton frames and exchange anomalies with `mission_manager` over Zenoh. You
never need to `import zenoh` yourself. The transport owns the session, the
key expressions and the wire encoding, and your code only passes and receives
plain Python values.

```mermaid
flowchart LR
    BR["IoT zenoh_bridge"]
    subgraph AD["anomaly_detection"]
        T["ZenohTransport"]
        D["Detector/Tracker"]
    end
    MM["mission_manager"]

    BR -->|"devices/{device_id}/skeleton"| T
    T -->|"skeletons"| D
    D -->|"publish anomaly"| T
    T -->|"anomalies/{anomaly_id}/state"| MM
    MM -->|"anomalies/{anomaly_id}/feedback"| T
    T -->|"resolved anomaly"| D
```

## 1. Connecting

```python
from transport import ZenohTransport

transport = ZenohTransport(router="tcp/192.168.1.10:7447")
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
| `geofence_path` | `None` | Restricted-zones YAML file. Set it to enable section 5 |

Every other method raises `RuntimeError` if called before `connect()`.

## 2. Receiving skeleton frames

Two ways to receive the same frames. Pick whichever fits your threading.

```python
# Pull: a blocking generator, simplest for a single main loop
for frame in transport.subscribe_skeletons():          # "*" = every device
    ...

# Push: a callback, for your own threads and queues
transport.on_skeleton(callback, device_id="*")          # callback(frame: dict)
```

| | `subscribe_skeletons()` | `on_skeleton()` |
|---|---|---|
| Runs on | Your thread, as you iterate | Zenoh's thread |
| Buffering | Ring of `max_queue` frames shared by all subscribed devices. When full, the oldest are dropped | None: every frame reaches your callback |
| Good for | A main loop that processes frames one at a time | Per-device queues and workers |

- `device_id="*"` receives every device, including ones that come online
  later. Pass a specific id (e.g. `"iot-01"`) for one device only.
- Each `frame` is a dict. Malformed
  payloads are logged and dropped before they reach you.
- `on_skeleton()` callbacks must be quick (e.g. hand the frame to your own
  queue): a slow callback delays every other message on the session.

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

transport.on_device_state(callback, device_id="*") # callback(state: dict)
```

```python
{
    "device_id": "iot-01",
    "pose": {"frame_id": "map", "x": -50.0, "y": 65.0, "yaw": 0.0},
    "timestamp": 1793721600.125,
    # ... plus every other field the bridge sends
}
```

- `pose` is `None` while a robot isn't localized, so check it before reading
  `x`, `y` or `yaw`. The device is still online and its other fields are valid.
- The cache keeps a device's last state after it goes offline. Pass
  `max_age_sec` wherever an old pose would be wrong.
- A state with a missing or malformed `device_id`, `pose` or `timestamp` is
  logged and dropped. `pose: null` is valid.

## 6. Reading geofences

Pass `geofence_path` to read restricted zones from that file and keep them in
step with `mission_manager`:

```python
updates = Queue()
transport = ZenohTransport(router=router, geofence_path="config/geofences.yaml")
transport.connect()                     # Raises if the file is missing or invalid
transport.on_geofences(updates.put)     # Register first, so no update is missed
zones = parse_restricted_zones(transport.geofences())

# In the main loop:
while not updates.empty():
    zones = parse_restricted_zones(updates.get_nowait())
```

Both `geofences()` and the callback give the file's shape:

```python
{"updated_at": 1759665600.0, "restricted_zones": {"zone_1": {"frame_id": "map", "polygon": [[1.0, -1.0], ...]}}}
```

- Without `mission_manager`, the zones in the file stay in effect.
- An accepted update replaces the file, so it survives a restart. The file's
  comments are replaced by a short header.
- An invalid update is logged and rejected as a whole; the previous zones stay
  in effect.
- An update whose `updated_at` isn't newer than the current one is ignored.
- `restricted_zones: {}` is valid: the operator removed every zone.

### What `mission_manager` has to do

Nothing above needs to change when `mission_manager` starts sending zones:

- Publish the **full** zone set on `geofences/restricted_zones` on every
  change, and once at startup.
- Declare a queryable on the same key that replies with the current set, for an
  anomaly detection process that starts later.
- `updated_at` is required, in epoch seconds, and must grow with every change.

```json
{
  "updated_at": 1759665600.0,
  "restricted_zones": {
    "zone_1": {
      "frame_id": "map",
      "polygon": [[1.0, -1.0], [3.0, -1.0], [3.0, 1.0], [1.0, 1.0]]
    }
  }
}
```

## 7. Threading

- `publish_anomaly()`, `device_state()`, `device_states()` and `geofences()`
  can be called from any thread.
- Callbacks (`on_skeleton`, `on_anomaly_resolved`, `on_device_state`,
  `on_geofences`) run on Zenoh's threads.
  An exception raised in a callback is logged and doesn't stop later
  messages.
- Anything a callback shares with your other threads needs a lock or a
  queue.


## 8. Examples

### 8.1 A single main loop

[`transport/example.py`](../transport/example.py) is a complete, runnable
version of this. The rule (every joint near the ground) is only a placeholder;
the point is the event bookkeeping around `publish_anomaly()`.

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

With one shared `subscribe_skeletons()` buffer, a busy device can push
another device's frames out. To isolate devices, give each one its own queue
and worker:

```python
queues = defaultdict(lambda: queue.Queue(maxsize=64))

def on_frame(frame):                              # Zenoh thread: just enqueue
    q = queues[frame["device_id"]]
    if q.full():
        q.get_nowait()                            # drop the oldest frame of this device only
    q.put_nowait(frame)
    start_worker_once(frame["device_id"])         # your worker drains queues[device_id]

transport.on_skeleton(on_frame)
```

Workers can call `publish_anomaly()` directly. Lock any state they share,
such as events seen by more than one camera.
