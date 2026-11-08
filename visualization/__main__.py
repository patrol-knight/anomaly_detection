"""Viewer process entry: `python -m visualization <fd>`, started by visualization.bridge only.

<fd> is this end of a socketpair to the detector. The first message is ("init", {...}).
"""

import sys
from multiprocessing.connection import Connection


def main() -> int:
    conn = Connection(int(sys.argv[1]))
    try:
        kind, init = conn.recv()
    except (EOFError, OSError):
        return 0  # Detector already gone.
    try:
        from . import viewer
    except Exception as exc:
        conn.send(("error", f"cannot import the GUI libraries ({exc!r})"))
        return 1
    try:
        viewer.run(conn, init)
    except Exception as exc:
        try:
            conn.send(("error", repr(exc)))
        except OSError:
            pass
        raise
    return 0


if __name__ == "__main__":
    sys.exit(main())
