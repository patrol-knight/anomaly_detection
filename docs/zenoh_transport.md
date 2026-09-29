# Using `ZenohTransport` for Anomaly Detection

This guide is for whoever implements the detection logic. It covers how to
receive skeleton frames and publish anomalies through
[`ZenohTransport`](../transport/client.py), and how to plug your detector
into [`main.py`](../main.py). You never need to `import zenoh` yourself. `ZenohTransport` owns the session,
the key expressions and the protocol encoding, so your code only works with interface and operates plain Python dicts.

## 1. Connecting

```python
from transport import ZenohTransport

transport = ZenohTransport(router="tcp/[zenoh-router-ip:port]")
transport.connect()      # blocks and retries every second until the router is reachable
...
transport.close()        # undeclares subscribers and closes the session
```

It also works as a context manager, which calls `connect()` and `close()`
for you:

```python
with ZenohTransport(router="tcp/localhost:7447") as transport:
    ...
```

| Constructor arg | Default | Meaning |
|---|---|---|
| `router` | `tcp/localhost:7447` | Zenoh router (`zenohd`) endpoint to connect to |
| `mode` | `client` | Zenoh session mode, which you normally leave as is |
| `max_queue` | `128` | Size of the subscriber's ring buffer. When it is full, the oldest frames are dropped, so a slow detector processes recent frames instead of falling further behind |

Calling `subscribe_skeletons()` or `publish_anomaly()` before `connect()`
raises `RuntimeError`.

## 2. Subscribing to skeleton frames

```python
frames = transport.subscribe_skeletons()          # all devices: devices/*/skeleton
frames = transport.subscribe_skeletons("iot-01")  # one device only

for frame in frames:                              # blocks, yields one dict per frame
    print(frame["device_id"], len(frame["persons"]))
```

`subscribe_skeletons()` returns a **blocking generator**. Iterating it waits
for the next frame, so the `for` loop keeps the process alive on its own.
Payloads that are not valid JSON are logged and skipped, so they never reach
your code. Each `frame` is a dict in the skeleton frame format from
[`topics_format.md`](./topics_format.md#12-json-format):

```json
{
  "device_id": "iot-01",
  "timestamp": 1725000000.123,
  "frame_index": 42,
  "persons": [
    {
      "person_id": 0,
      "score": 0.91,
      "bbox": [120.0, 80.0, 60.0, 140.0],
      "joints": [[130.2, 95.1, 0.93], "... 17 coco keypoints [x, y, conf]"],
      "connections": [[15, 13], "... 19 joint-index pairs"],
      "position": [0.0, 0.0]
    }
  ]
}
```

A few points to keep in mind:

- `bbox` and `joints` are in **image pixels**. `position` is the person's
  **map-frame** location, and it is what you should report as the
  anomaly's position `(x, y)`. The IoT `zenoh_bridge` computes it: it takes
  the depth-based camera position from skeleton detection and transforms it
  into the map frame using the camera mounting offset and the device's live
  pose.
- `connections` is always the same fixed COCO skeleton.

## 3. Publishing an anomaly

```python
payload = transport.publish_anomaly(
    x, y,                          # map-frame position
    "lying_down",                  # anomaly type
    0.87,                          # confidence 0..1, optional
    source_device_id="iot-01",     # frame["device_id"]
)
print(payload["anomaly_id"])       # e.g. "anomaly-3f9a1c02"
```

The call publishes to `anomalies/{anomaly_id}/state` and returns the exact
dict it sent:

| Field | Value |
|---|---|
| `anomaly_id` | Auto-generated as `anomaly-xxxxxxxx` |
| `x`, `y` | Position that from skeleton detection or a representative of a region |
| `frame_id` | `"map"` by default |
| `type` | The anomaly type, e.g. `"lying_down"`, `"trespassing"`, or `"loitering"` |
| `detected_at`, `updated_at` | ISO 8601 UTC timestamp at publish time |
| `source_device_id` | Which device's stream triggered it |
| `description` | Optional free text |
| `confidence` | Optional, from 0 to 1 |

This is the contract `mission_manager`'s `ZenohGateway` reads. If you need a
new field, add it in `publish_anomaly()` and coordinate the change with
`mission_manager`. Don't publish your own payloads next to it.

## 4. Writing your detector

Put your logic in
[`anomaly_detection/detector.py`](../anomaly_detection/detector.py).
`main.py` only needs `AnomalyDetector.detect(frame)`:

- **Input**: one skeleton frame dict
- **Output**: `None` when nothing is anomalous, otherwise a finding dict with
  these keys:

```python
{
    "x": float,                 # map-frame x
    "y": float,                 # map-frame y
    "confidence": float | None, # 0..1
    "source_device_id": str,    # frame["device_id"]
}
```

Here is a minimal example that uses the old ROS heuristic ("bbox wider than
tall means lying down", from
[`lying_down_detection/rendering.py`](../anomaly_detection/lying_down_detection/rendering.py)):

```python
class AnomalyDetector(object):
    def detect(self, frame: dict) -> dict | None:
        for person in frame.get("persons", []):
            _, _, width, height = person["bbox"]
            if width <= height:
                continue
            
            x, y = person["position"]
            
            return {
                "x": x,
                "y": y,
                "confidence": person.get("score"),
                "source_device_id": frame.get("device_id"),
            }
        
        return None
```

> This example only shows the input and output formats. Don't ship it as it
> is. It runs on every frame, and `publish_anomaly()` creates a new
> `anomaly_id` on every call. One person lying on the floor for a minute
> would therefore flood `mission_manager` with hundreds of separate anomalies.
> A real detector should filter and group before it reports anything:
>
> - **Filter over time.** Raise an anomaly only after the condition holds
>   steadily, e.g. for most frames over the last few seconds. A single frame
>   is not enough, because a bbox can briefly look wide while someone bends
>   down or when a detection is noisy.
> - **Group into one anomaly.** Findings that belong to the same event should
>   become one anomaly. `person_id` is a per-device tracker ID, so use it to
>   group within one device. Across devices, group by map-frame distance:
>   two cameras watching the same area can see the same person under
>   different `person_id`s.
> - **Report once, then cool down.** After an anomaly is raised, ignore
>   later findings in the same group. Forget the group once the condition
>   clears, so the next occurrence can be reported again. Don't republish
>   with the same `anomaly_id=` to "update" it: `mission_manager` replaces
>   the whole stored anomaly, which resets its status back to `detected`
>   while a robot is already on its way.
>
> The detector is a normal object that lives for the whole process, so keep
> this state in `__init__`. You can also add sub-modules inside the
> `anomaly_detection/` package.

## 5. Wiring it into `main.py`

[`main.py`](../main.py) already connects the transport and builds
`AnomalyDetector()`. Its detection loop is commented out until `detect()`
exists. Once your detector works:

1. Uncomment the `subscribe_skeletons()` / `detect()` / `publish_anomaly()`
   loop.
2. Delete the `while True: time.sleep(1.0)` placeholder below it.
3. If your detector reports more than lying down, return the type in the
   finding (e.g. `"type": "loitering"`) and pass `finding["type"]` instead of
   the hardcoded `"lying_down"`.

The finished loop looks like this:

```python
for frame in transport.subscribe_skeletons():
    
    finding = detector.detect(frame)
    if finding is None:
        continue
    
    payload = transport.publish_anomaly(
        finding["x"],
        finding["y"],
        "lying_down",
        finding["confidence"],
        source_device_id=finding["source_device_id"],
    )
    print(f"[main] published {payload['anomaly_id']} from {finding['source_device_id']}")
```

This loop is just a simple example, and you can restructure it however
your detector needs. It handles every device's frames one at a time,
through one subscriber that shares one buffer (`max_queue`). That's fine for
a light heuristic. If `detect()` gets heavy, e.g. running a model on every
frame, a busy device can push other devices' frames out before they're
processed. You can, for example:

- keep a queue per device (e.g. `collections.deque(maxlen=N)` keyed by
  `device_id`) and let a worker drain them, or
- run one thread per device, each with its own
  `transport.subscribe_skeletons(device_id)`, so each gets its own buffer.

If you use threads, lock any state shared across devices (such as grouping
one person seen by two cameras), and join the worker threads so `main.py`
doesn't exit.

## 6. Running and testing

Every command below runs from the repo root. See the
[README](../README.md#getting-started) for setting up the venv or Docker.

**Against the real system.** Point `ZENOH_ROUTER` at the machine running
`mission_manager`'s `zenohd`:

```bash
python3 main.py --zenoh-router tcp/192.168.1.10:7447
```

**Locally, on one machine.** Start a throwaway router, then run anything
against the default `tcp/localhost:7447`:

```bash
# terminal 1: standalone zenohd in Docker
scripts/test_zenohd.sh

# terminal 2: your service
python3 main.py
```

**Checking the input.** To see what skeletons are arriving from a device,
open the live viewer:

```bash
python3 -m scripts.skeleton_visualizer --device-id iot-01
```


