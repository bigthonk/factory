"""Collect the scheduled Quill fixture in a disposable, isolated process."""
from dataclasses import asdict
import json
import os
from pathlib import Path
import sys


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from examples.closure_delivery.stage import PROJECTS, stage
    from integrations.exograph.trial_closure.verify_reader import snapshot

    sys.path.insert(0, sys.argv[1])
    os.environ["EXOGRAPH"] = sys.argv[2]
    from test_collect import Vault
    from test_explore import sample
    import explore

    root = Path.cwd()
    (root / "copy").mkdir()
    writer = Vault(root, PROJECTS)
    data = sample()
    scheduled = explore.propose(data)["candidates"][0]["request"]
    stage(writer, Vault(root / "copy", PROJECTS), data, scheduled, {})
    writer.sync()
    reader, records = snapshot(writer, PROJECTS)
    print(json.dumps(dict(reader=reader, records=[asdict(line) for line in records])))
