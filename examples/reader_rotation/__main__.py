"""Run the offline reader credential rotation rehearsal and print sanitized JSON."""
import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from integrations.exograph.client.fixture_server import FixtureServer

from . import RotationRehearsal


def main() -> int:
    with TemporaryDirectory() as directory, FixtureServer() as server:
        rehearsal = RotationRehearsal(server, Path(directory))
        try:
            report = rehearsal.rehearse()
        finally:
            rehearsal.close()
        print(json.dumps(report, indent=2))
        return 0 if report["state"] == "passed" else 1


if __name__ == "__main__":
    sys.exit(main())
