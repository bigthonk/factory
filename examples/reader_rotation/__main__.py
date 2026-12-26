"""Run the offline reader credential rotation rehearsal and print sanitized JSON."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from integrations.exograph.client.fixture_server import FixtureServer

from . import RotationRehearsal

if __name__ == "__main__":
    with TemporaryDirectory() as directory, FixtureServer() as server:
        report = RotationRehearsal(server, Path(directory)).rehearse()
        print(json.dumps(report, indent=2))
