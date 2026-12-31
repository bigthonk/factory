"""Rehearse an outage against disposable memory and print sanitized observations."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from integrations.exograph.client.fixture_server import FixtureServer

from . import Drill

if __name__ == "__main__":
    with TemporaryDirectory() as directory, FixtureServer() as server:
        for observation in Drill(server, Path(directory)).rehearse():
            print(json.dumps(observation))
