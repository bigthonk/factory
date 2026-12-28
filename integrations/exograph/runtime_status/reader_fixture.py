"""Replay retained synthetic reader snapshots entirely in memory."""
import json
from dataclasses import replace

from integrations.exograph.client.fixture_server import Memory, VAULT, WORKERS
from integrations.exograph.client.model import document, status
from integrations.exograph.preflight import Claim, Query
from integrations.exograph.preflight.capabilities import Build, Report
from integrations.exograph.worker_read.snapshot import Snapshot, note_path
from providers.contract import Budget, Request

from . import Target, capture
from .evidence import Approval, Inventory, Revision
from .readers import Assignment, Reader, compare_readers

OLD = Build("a" * 64, "fixture", "generic")
NEW = Build("b" * 64, "fixture", "generic")
COMMAND = "reconcile-append"


def sample(attempt, image, supported):
    """Both images read the same reviewed correction, replacing handoff 7."""
    memory = Memory()
    worker = "worker-b"
    query = Query("sample/export", "B", "r2", ("result.txt",))
    note = note_path(query.repository)
    memory.notes[note] = ["- factory-v1 7 B r2 result.txt csv",
                          "- factory-v1 8 B r2 result.txt json"]
    catalog = {"csv": Claim("decision", "format", "CSV"),
               "json": Claim("decision", "format", "JSON Lines")}
    info = replace(status(memory.tool_status(worker, {})), version="0.2.0")
    body = memory.tool_read(worker, {"note": note})
    body["superseded"] = [{"line": 1, "by": [memory.location(note, 2)]}]
    doc = document(body)
    brief = Snapshot(doc, query, VAULT, catalog).brief(query, catalog)
    request = Request(attempt, query.issue, "default", "Check the format.",
                      Budget(5, 5, 500, 500), untrusted=(("memory_brief", brief.text),))

    target = Target(worker, "service", attempt, query.repository, VAULT,
                    WORKERS[worker], "0.2.0", local_executable="0.2.0")
    selected = Report("supported", NEW, supported=(COMMAND,))
    reader = Reader(target, 95, image, COMMAND, supported)
    receipt = capture(worker, target.endpoint, attempt, 96, status=info,
                      document=doc, brief=brief, received=request)
    inventory = Inventory(target, True, 99, doc.location.checksum,
                          (Approval(8, "corrected", 90, 150),),
                          (Revision(8, "corrected", "verified"),))
    return Assignment(target, True, COMMAND, selected), reader, receipt, inventory


def demo():
    assignments, readers, receipts, inventories = zip(
        sample("first", OLD, False), sample("second", NEW, True),
        sample("third", NEW, None))
    return compare_readers(assignments, readers, receipts, inventories=inventories,
                           now=100, max_age=10)


if __name__ == "__main__":
    print(json.dumps(demo(), indent=2))
