"""A synthetic worker, as a process that knows its ticket and its brief and nothing else.

Its change says how it exports rows. `check` stands for the build and `examine` for a reviewer.
Both run the export and look at what comes out.
"""
import csv
import io
import json
import sys

ROWS = [dict(id=1, tags=["a", "b"]), dict(id=2, tags=[])]
RULING = ("output-format", "Export rows as JSON Lines")


def work(ticket, brief):
    """Follow the ticket first, then an undisputed decision in the brief, then old habits."""
    change, read, cited = dict(format="csv", empty="no file"), [], []
    for line in brief.splitlines():
        row = json.loads(line)
        read.append(row["source"])
        if (row["kind"], row["topic"], row["value"]) == ("decision", *RULING) and "conflict" not in row:
            change["format"] = "jsonl"
            cited.append(row["source"])
    change.update(ticket)
    return dict(change=change, read=read, cited=cited)


def export(change, rows):
    if not rows and change["empty"] == "no file":
        return None
    if change["format"] == "jsonl":
        return "".join(json.dumps(row) + "\n" for row in rows)
    text = io.StringIO()
    writer = csv.DictWriter(text, ("id", "tags"))
    writer.writeheader()
    writer.writerows(rows)
    return text.getvalue()


def check(change):
    """The failures of the build. Rows must come back as they went in."""
    text = export(change, ROWS)
    if change["format"] == "jsonl":
        rows = [json.loads(line) for line in text.splitlines()]
    else:
        rows = [dict(row, id=int(row["id"])) for row in csv.DictReader(io.StringIO(text))]
    return [] if rows == ROWS else ["nested-values"]


def examine(change):
    """What a reviewer finds that the build does not check."""
    return ["empty-export"] if export(change, []) is None else []


if __name__ == "__main__":
    given = json.load(sys.stdin)
    print(json.dumps(work(given["ticket"], given["brief"])))
