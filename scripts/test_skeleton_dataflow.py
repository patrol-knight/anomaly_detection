#!/usr/bin/env python3
"""One-shot manual test for the iot -> zenohd -> anomaly_detection dataflow
(docs/topic_format.md §1). Not part of the real detector (main.py) --
just proves ZenohTransport actually receives what zenoh_bridge's
SkeletonRelayComponent publishes, then round-trips a fake anomaly back
through publish_anomaly() the same way a real detector eventually will.

Usage (from repo root):
    .venv/bin/python3 scripts/test_skeleton_dataflow.py \
        --zenoh-router tcp/localhost:7447 --timeout-sec 30

Exits 0 and prints "DATAFLOW OK" after the first frame is received and the
matching anomaly is published; exits 1 on timeout.

Nothing publishes a real skeleton frame on its own yet (no skeleton
detection node wired up) -- run this while the above is waiting, from the
iot repo, to fake one via the zenoh_bridge container's own ROS2 graph:

    cd iot && docker compose -f docker/docker-compose.yml --project-directory . \
      exec -T zenoh_bridge bash -c '
    source /opt/ros/humble/setup.bash && source /opt/zenoh_bridge/setup.bash
    ros2 topic pub --once /skeleton_detection/frame zenoh_bridge_msgs/msg/SkeletonFrame "{
      header: {frame_id: camera},
      frame_index: 1,
      timestamp: 1700000000.0,
      persons: [
        {
          person_id: 0,
          score: 0.9,
          bbox: [100.0, 100.0, 50.0, 120.0],
          joints: [],
          connections: [],
          position: {x: 1.5, y: 2.5, z: 0.0}
        }
      ]
    }"
    '

zenoh_bridge must already be up (./launch.sh up realsense:=false) and its
zenoh.connect (config/device.example.yaml) must reach this same zenohd.
"""

import argparse
import os
import sys
import threading

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from transport import ZenohTransport


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--zenoh-router", default=os.environ.get("ZENOH_ROUTER", "tcp/localhost:7447"))
    parser.add_argument("--device-id", default="*", help="Device to subscribe to (default: any)")
    parser.add_argument("--timeout-sec", type=float, default=30.0)
    args = parser.parse_args()

    transport = ZenohTransport(router=args.zenoh_router)
    transport.connect()
    print(f"[test] connected to {args.zenoh_router}, waiting up to {args.timeout_sec:.0f}s for a skeleton frame")

    # subscribe_skeletons() iterates a blocking RingChannel with no timeout
    # of its own -- force the process to exit if nothing shows up in time.
    def _on_timeout() -> None:
        print(f"[test] no frame received within {args.timeout_sec:.0f}s -- DATAFLOW FAILED")
        os._exit(1)

    timer = threading.Timer(args.timeout_sec, _on_timeout)
    timer.daemon = True
    timer.start()

    try:
        frames = transport.subscribe_skeletons(args.device_id)
        for frame in frames:
            timer.cancel()
            print(f"[test] received frame: device_id={frame.get('device_id')} "
                  f"frame_index={frame.get('frame_index')} persons={len(frame.get('persons', []))}")

            persons = frame.get("persons") or []
            if not persons:
                print("[test] frame has no persons, waiting for the next one")
                continue

            x, y = persons[0].get("position", [0.0, 0.0])
            payload = transport.publish_anomaly(
                x, y, "lying_down", confidence=0.42,
                source_device_id=frame.get("device_id"),
                description="test_skeleton_dataflow.py manual round-trip",
            )
            print(f"[test] published {payload['anomaly_id']} at ({x}, {y}) -- DATAFLOW OK")
            return

        print(f"[test] no frame received within {args.timeout_sec:.0f}s -- DATAFLOW FAILED")
        raise SystemExit(1)
    finally:
        transport.close()


if __name__ == "__main__":
    main()
