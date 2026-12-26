"""Run the existing synthetic worker and optionally record boundary receipts."""
import argparse
import json

from integrations.exograph.reconciliation import worker

from . import record_delivery


def act(ticket, found, *, path=None, project, issue, attempt, minute):
    """Like reconciliation's begin(), hand only ticket and brief to work()."""
    brief = found["brief"]
    done = worker.work(ticket, brief)
    # A normal return confirms this call received these exact lines. Search
    # hits excluded from the brief have no receipt. No worker claims are used.
    if path is not None:
        authors = {item["source"]: item["author"] for item in found["found"]}
        for line in brief.splitlines():
            source = json.loads(line)["source"]
            record_delivery(path, project=project, issue=issue, attempt=attempt,
                            minute=minute, evidence=source, writer=authors[source], delivered=True)
    return done


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--receipts", help="append to a private JSONL file")
    args = parser.parse_args()
    for attempt, minute, source, writer, kind in (
        ("7:2", 12, "handoff:3626560464392806", "agent:writer-a", "decision"),
        ("7:3", 24, "handoff:1339311346261301", "agent:writer-b", "handoff"),
    ):
        brief = json.dumps(dict(source=source, kind=kind, topic=worker.RULING[0],
                                value=worker.RULING[1]))
        found = dict(brief=brief, found=[dict(source=source, author=writer)])
        act({}, found, path=args.receipts, project="p0", issue="7", attempt=attempt, minute=minute)


if __name__ == "__main__":
    main()
