# Anomaly Detection

Standalone anomaly detection service. It subscribes to skeleton frames and
publishes anomalies over Zenoh.

## Structure

```
anomaly_detection
├── anomaly_detection/      # rule-based detectors, the active-anomaly registry, AI confirmation
├── transport/              # Zenoh transport package (ZenohTransport)
├── docs/                   # transport guide and topic formats
├── experiment/             # publishes fake anomalies to test the transport
├── scripts/                # local zenohd, standalone 2D visualizers
├── visualization/          # live 3D view for `main.py --visualize` (optional GUI deps)
├── docker/
│   └── Dockerfile
├── main.py                 # entrypoint
├── docker-compose.yml
├── requirements.txt
├── requirements-visualize.txt  # optional: only for --visualize
└── README.md
```

## Getting started

### 1. Zenoh router

- **Real deployment**: connect to `mission_manager`'s Zenoh router.
- **Local testing**: start a router with `scripts/test_zenohd.sh`. The
  default `tcp/localhost:7447` connects to it.

### 2. Running

**Python venv**: fine if all your dependencies are Python packages.

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

python3 main.py --args <your-args>
```

**Docker**: recommended if you need apt packages, C++, CUDA or TensorRT.
Add them to [`docker/Dockerfile`](./docker/Dockerfile).

```bash
docker compose up --build
```

Both options install the Python dependencies from
[`requirements.txt`](./requirements.txt).

## Temporal Resampler

The Temporal Resampler converts irregular skeleton frames from Zenoh into a
fixed-rate skeleton stream for downstream anomaly detection. It runs separately
for each IoT device and preserves the existing skeleton JSON format.

### Running

**1. Start a local Zenoh router** (anomaly detection repo)

    ./scripts/test_zenohd.sh

This starts a throwaway local Zenoh router. Keep this terminal open and stop it
with `Ctrl+C` when you're done.

**2. Start the IoT stack and skeleton detection**

IoT repo:

    ./launch.sh up diagnose:=true

Skeleton detection repo:

    docker compose up

Skeleton detection publishes `SkeletonFrame` on ROS 2. The IoT `zenoh_bridge`
converts each person's position to map-frame `(x, y)` using the device pose and
camera offset, then publishes the frame over Zenoh.

**3. Open the raw skeleton visualizer** (anomaly detection repo)

    source .venv/bin/activate
    python -m scripts.skeleton_visualizer --device-id iot-01

This shows the raw skeleton frames received directly from Zenoh.

**4. Open the resampled skeleton visualizer** (anomaly detection repo)

In another terminal:

    source .venv/bin/activate
    python -m scripts.resampled_skeleton_visualizer --device-id iot-01

This passes the same Zenoh skeleton stream through the Temporal Resampler and
shows the normalized output. By default, the resampler outputs a 20 FPS
source-time stream.

### Joint spike repair (V1.3, untested)

Between ID stabilization and interpolation, the resampler repairs the raw joints it is about to use:

- a joint more than 1.5 m from its person's per-frame median centre is interpolated from neighbouring
  in-sphere observations, or projected onto the sphere when a reference is missing;
- an isolated spike that both neighbouring 2-frame trends agree on is replaced.

Every output person is then limited to 1.5 m around its fixed median centre. Missing joints are never
filled, and publication latency is unchanged.

Parameters, the master switch (`JOINT_REPAIR_ENABLED`) and the diagnostics switches are constants at
the top of `temporal/joint_repair.py`. A per-device summary line (`joint repair iot-01 (last 30 s): …`)
is logged at WARNING at most every 30 s. See
[`docs/temporal_resampler_v1.3.md`](./docs/temporal_resampler_v1.3.md). Not yet covered by tests or
live validation.

## AI Confirmation

Each new rule-based anomaly type is also reviewed asynchronously by Claude (`claude-opus-5-5`). The verdict
(pending / confirm / deny) is local only: the published JSON is unchanged, and a denied type is simply removed
from `types`. The key is read at start-up from `--claude-api-key-file`, `$CLAUDE_API_KEY_FILE` or
`config/claude_api_key` in this repository (one key line; blank lines and `#` comments are ignored). See [docs/ai_confirmation.md](docs/ai_confirmation.md).

## Rule-based Anomaly Detection

The rule-based anomaly detection pipeline consumes the normalized skeleton stream
produced by the Temporal Resampler and detects three classical anomalies:
`lying_down`, `trespassing`, and `loitering`.

Each detector evaluates recent skeleton history independently and decides
whether its anomaly type is currently active for each person. Active types of
the same person are merged into one anomaly and published over Zenoh.

### Detectors

- **Lying Down**
  - Evaluated at 5 Hz.
  - Uses a 2-second history window.
  - Requires at least 80% of valid observations to satisfy:
    - bounding-box width / height > 1.2
    - torso angle > 60° from vertical
  - A person must have a full 2 seconds of history before an anomaly can be
    confirmed.

- **Trespassing**
  - Evaluated at 5 Hz.
  - Uses a 2-second history window.
  - Requires at least 80% of valid map-frame `(x, y)` observations to lie inside
    a configured geofence.
  - Geofences are defined as 2D polygons in `config/geofences.yaml`.
  - A person must have a full 2 seconds of history before an anomaly can be
    confirmed.

- **Loitering**
  - Evaluated at 1 Hz.
  - Uses a 30-second `(timestamp, x, y)` history.
  - The first valid position in the current window is used as the anchor.
  - At least 80% of valid samples must remain within a 2 m radius of the anchor.
  - A full 30 seconds of history is required before an anomaly can be confirmed.

### Publishing

`anomaly_detection/registry.py` keeps one active anomaly per
`(device_id, person_id)` with a stable UUID, while the detectors keep only
their own per-type state:

- A person's first active type creates the anomaly and publishes it right away
  (`detected_at` is host wall-clock time). Further types join the same anomaly,
  e.g. `types = ["lying_down", "trespassing"]`; `confidence` is the highest
  per-type confidence and `x`/`y` come from the newest observation.
- Every unresolved active anomaly is refreshed at 1 Hz (wall clock). When no
  type is active any more, refreshes stop and `mission_manager` drops it after
  `degrade_sec`. If the person becomes anomalous again later, it is a new UUID.
- `degrade_sec` maps each type's confidence linearly over 0.80-1.00 onto
  loitering 3-4 s, trespassing 5-10 s, lying_down 15-30 s; a merged anomaly
  uses the longest.
- An anomaly the operator resolves is never published again, but stays tracked
  (including newly added types) until all its types end, so it is not raised
  again under a new UUID.
- A device with no skeleton frames for 5 s has its anomalies and detector
  state dropped; if it comes back, detection starts from scratch.

See [`docs/zenoh_transport.md`](./docs/zenoh_transport.md) for the transport
contract.

### Running

**1. Start a local Zenoh router** (anomaly detection repo)

    ./scripts/test_zenohd.sh

Keep this terminal open while testing.

**2. Start the IoT stack and skeleton detection**

IoT repo:

    ./launch.sh up diagnose:=true

Skeleton detection repo:

    docker compose up

Skeleton detection publishes `SkeletonFrame` on ROS 2. The IoT `zenoh_bridge`
converts each person's position to map-frame `(x, y)` using the device pose and
camera offset, then publishes the frame over Zenoh.

**3. Start rule-based anomaly detection** (anomaly detection repo)

    source .venv/bin/activate
    python3 main.py

`main.py` subscribes to the skeleton stream, runs the Temporal Resampler, and
evaluates the lying-down, trespassing, and loitering detectors.

Active anomalies are published and refreshed over Zenoh.

**4. Start the anomaly visualizer** (anomaly detection repo)

In another terminal:

    source .venv/bin/activate
    python -m scripts.anomaly_visualizer --device-id iot-01

The anomaly visualizer prints anomaly messages received over Zenoh and displays a
live top-down XY view showing:

- configured geofence polygons
- each detected person's current position and `person_id`
- whether each person is inside or outside a geofence
- published anomalies, until their `degrade_sec` would expire

This view is intended for local testing and makes it easier to compare a person's
map-frame position with the configured geofence while verifying detector output.

**5. Or view the whole pipeline in one window** (anomaly detection repo)

    source .venv/bin/activate
    python -m scripts.pipeline_visualizer --device-id iot-01

Shows the raw skeleton, resampled skeleton and anomaly views side by side
(`RAW INPUT | RESAMPLED SKELETON | ANOMALY DETECTION`), each drawn exactly as
its standalone visualizer draws it. Use `--panel-height` to resize the window.

## Live 3D view (`main.py --visualize`)

`--visualize` opens one 3D window showing what the running detector actually uses, for every
configured device at once, in the map frame (metres, equal XYZ scale):

- ground grid (1 m), the map origin and its X (red), Y (green), Z (blue) axes
- each camera: icon at Z = 1.2 m (display height only) at the device-state map XY, pointing along its
  yaw, labelled with device ID and map X/Y
- each camera's horizontal FOV sector on the ground, from `config/temporal_resampler.yaml` (the same
  parsed `fov_deg` / `fov_range_m` the V1.2 FOV filter uses; `status.fov_*` in the device state is ignored)
- the geofences the trespassing detector loaded, with their names
- the processed skeletons, i.e. the normalized frames handed to the detectors (after ID stabilization,
  FOV filtering and interpolation), labelled `device_id / person_id`
- people with an active anomaly in the registry: red ring and anomaly types; the side panel lists
  every registry entry (type, device, person, confidence, age, skeleton visible, published/resolved,
  degrade_sec, ID)

Install the optional GUI packages once, then start detection with the flag:

    source .venv/bin/activate
    pip install -r requirements-visualize.txt
    python3 main.py --visualize

| Input | Action |
|---|---|
| left-drag | rotate |
| middle-drag, right-drag or Ctrl+left-drag | pan |
| wheel | zoom |
| `R` / **Reset view** | default oblique view over the whole known scene |
| `F` / **Fit scene** | re-fit all cameras' FOVs and geofences, keeping the current angle |

The view fits itself to the known cameras and geofences until you first move it; after that, a camera
that appears later only adds a "press F" hint to the status bar. People never move the view.

Behaviour:

- Every device updates on its own. An empty processed frame clears that device's skeletons at once;
  after 2 s without a processed frame (local monotonic clock) they are cleared and the device is
  marked STALE, while its camera and FOV stay.
- No cross-device association: two devices seeing the same person show two skeletons.
- A device without a valid pose (no state, `pose: null`, wrong `frame_id`, non-finite x/y/yaw) gets
  no camera or FOV; the status bar says why. Its skeletons are still drawn. A pose older than 2 s is
  still drawn (faded), with a note that the FOV filter is currently skipping that device.
- Anomaly lifetime, merging and identity `(device_id, person_id)` are the registry's; an entry stays
  listed (skeleton "not visible") for as long as the registry keeps it.

The window runs in a separate process. Detection never waits for it, closing it does not stop
detection, and Ctrl+C stops both. Without the flag nothing GUI-related is imported. If the packages
or a display are missing, `--visualize` prints one line and detection runs without the window.
`--visualize` is not set up for the Docker image. The `scripts/` visualizers are unchanged,
standalone per-device 2D tools.
