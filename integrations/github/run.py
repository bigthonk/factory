"""Reconstruct outcomes from a synthetic fixture. No network, no token, no writes to GitHub."""
import argparse
import json
import sys
import tempfile
import time
from pathlib import Path

from fixture import SAMPLE, FixtureTransport, load, stop_after
from outcomes import reconstruct
from reader import Checkpoint, Interrupted, Response, sync


def demonstrate(data, path):
    """Read with every page doubled, two rate limits and two lost connections."""
    now = 1000
    transport = FixtureTransport(data, repeat=2, faults={
        3: Response(429, {"retry-after": "30"}, {}),
        9: Interrupted("connection lost"),
        14: Response(403, {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "5000"}, {}),
        25: Interrupted("connection lost"),
    })
    while True:
        # A new Checkpoint has only what the last one left on disk, as after a restart.
        checkpoint = Checkpoint(path, data["repository"])
        result = sync(transport, checkpoint, lambda: now)
        print("simulated: t=%d %s after %d requests" % (now, result.status, result.requests), file=sys.stderr)
        if result.status == "complete":
            return checkpoint
        now = result.resume_after or now


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixture", type=Path, default=SAMPLE)
    parser.add_argument("--state", type=Path, help="keep the checkpoint in this file")
    parser.add_argument("--stop-after", type=int, metavar="N", help="cut the connection after N requests")
    parser.add_argument("--faults", action="store_true", help="simulate repeated pages, limits and restarts")
    args = parser.parse_args()
    if args.faults and (args.state or args.stop_after is not None):
        parser.error("--faults uses its own checkpoint and stops")
    data = load(args.fixture)
    with tempfile.TemporaryDirectory() as directory:
        path = args.state or Path(directory) / "state.json"
        if args.faults:
            checkpoint = demonstrate(data, path)
        else:
            faults = stop_after(args.stop_after) if args.stop_after is not None else None
            checkpoint = Checkpoint(path, data["repository"])
            result = sync(FixtureTransport(data, faults=faults), checkpoint, time.time)
            print("%s after %d requests" % (result.status, result.requests), file=sys.stderr)
            if result.status != "complete":
                return 75  # Run again with the same --state to continue.
        print(json.dumps(reconstruct(checkpoint.load()["snapshot"]), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
