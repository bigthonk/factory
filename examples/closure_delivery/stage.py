"""Build two disposable public fixture homes in the isolated staging process."""

import json
from pathlib import Path
import shutil
import sys


PROJECTS = ("Quill", "Atlas", "Loft")
REQUEST_REF = "org/exploration/history.md#^2eb99e8d33a0"


def stage(writer, reader, snapshot, request, payload):
    """Recreate the public scheduled request even when release is denied."""
    if snapshot["policy"]["projects"] != list(PROJECTS):
        raise ValueError("unexpected project scope")
    findings = []
    for project, row in zip(PROJECTS, snapshot["records"]):
        if row["project"] != project:
            raise ValueError("unexpected finding")
        findings.append(writer.add(project, "finding", "{seq} {trigger} {symptom}".format(**row)))
    request["evidence_refs"] = findings
    if payload and request != payload["request"]:
        raise ValueError("different public request")
    if writer.add("history", "request", payload.get("request", request)) != REQUEST_REF:
        raise ValueError("different request line")
    if payload:
        receipt_ref = writer.add("Quill", "receipt", payload["receipt"])
        if receipt_ref != payload["closed"]["receipt_ref"]:
            raise ValueError("different receipt line")
        writer.add("history", "closed", payload["closed"])

    # Never transfer a directory, configuration, executor state or an index.
    for name in ("history", *PROJECTS):
        shutil.copyfile(writer.directory / f"{name}.md", reader.directory / f"{name}.md")


if __name__ == "__main__":
    sys.path.insert(0, sys.argv[1])
    from test_collect import Vault
    from test_explore import sample
    import explore

    data = sample()
    scheduled = explore.propose(data)["candidates"][0]["request"]
    payload = json.load(sys.stdin)
    writer = Path.cwd() / "writer"
    reader = Path(sys.argv[2]) / "reader"
    writer.mkdir()
    reader.mkdir()
    stage(Vault(writer, PROJECTS), Vault(reader, PROJECTS), data, scheduled, payload)
