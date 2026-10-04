# Anomaly Detection

Standalone anomaly detection service. It subscribes to skeleton frames and
publishes anomalies over Zenoh.

## Structure

```
anomaly_detection
├── anomaly_detection/      # detection algorithm (AnomalyDetector)
├── transport/              # Zenoh transport package (ZenohTransport)
├── docs/                   # transport guide and topic formats
├── experiment/             # publishes fake anomalies to test the transport
├── scripts/                # local zenohd, skeleton visualizer
├── docker/
│   └── Dockerfile
├── main.py                 # entrypoint
├── docker-compose.yml
├── requirements.txt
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