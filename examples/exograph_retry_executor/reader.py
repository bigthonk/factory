"""Read the fixed synthetic 0.2.0 vault independently of the tool responses."""
from hashlib import sha256
import re

from providers.contract import strict_json


DESTINATION = {"vault": "org", "note": "retry.md"}
SEED = "Start the trial"
REASON = "Synthetic fixture"
DATE = r"[0-9]{4}-[0-9]{2}-[0-9]{2}"
HEADER = (r"---\ntitle: Retry\ntype: note\nderived: true\nauthor: tester\ncreated: "
          + DATE + r"\n---\n# Retry\n\n## Observations\n\n")


def require(condition):
    if not condition:
        raise ValueError("incomplete observation")


def checksum(data):
    return "sha256:" + sha256(data).hexdigest()


def parse_note(text, identity):
    """Validate the entire note, including setup, and identify each attributed line."""
    header = re.match(HEADER, text)
    require(header and text.endswith("\n"))
    lines = text[header.end():-1].split("\n")
    require(1 <= len(lines) <= 3)

    parsed = []
    prefix = header.group()
    for order, line in enumerate(lines, 1):
        expected = SEED if order == 1 else identity
        match = re.fullmatch(
            r"- \[decision\] " + re.escape(expected)
            + r" #stated \(by:tester@([0-9a-f]{8}) " + DATE
            + r"\) \(unsourced - owner fiat, " + REASON + r"\) \(" + DATE + r"\)", line)
        require(match)
        prefix += line + "\n"
        parsed.append((line, match[1], checksum(prefix.encode()), prefix.count("\n")))
    return parsed


def snapshot(home, identity):
    """Count whole attributed lines. Check each file prefix against its write."""
    vault = home / "store/vaults/org"
    text = (vault / DESTINATION["note"]).read_bytes().decode("utf-8")
    lines = parse_note(text, identity)
    records = {}
    for path in (vault / ".exograph/writes").glob("*/*.jsonl"):
        for raw in path.read_bytes().splitlines(keepends=True):
            require(raw.endswith(b"\n"))
            row = strict_json(raw.decode("utf-8"))
            order = row["order"]
            require(type(order) is int and order not in records)
            records[order] = row
    require(len(records) == len(lines))

    writes = []
    before = None
    for order, (line, author, after, number) in enumerate(lines, 1):
        row = records[order]
        require(row["vault"] == DESTINATION["vault"] and row["note"] == DESTINATION["note"]
                and row["author"] == author and row["lines"] == [line]
                and row["before"] == before and row["after"] == after
                and re.fullmatch(r"[0-9a-f]{12}\.[1-9][0-9]*", row["id"]))
        writes.append(dict(write_id=row["id"], before=before, after=after, line=line,
                           number=number))
        before = after
    require(len({w["write_id"] for w in writes}) == len(writes))
    return text, writes


def verify_read(response, text):
    require(response["loc"] == dict(DESTINATION, checksum=checksum(text.encode()))
            and response["text"] == text and response["truncated"] is False
            and response.get("cut", False) is False and "next" not in response
            and response.get("drift") == [] and "error" not in response)


def verify_receipt(receipt, write):
    line, = receipt["written"]
    require(receipt["note"] == DESTINATION["note"] and receipt["vault"] == DESTINATION["vault"]
            and receipt["checksum"] == write["after"] and receipt["write_id"] == write["write_id"]
            and type(line["line"]) is int and line["line"] == write["number"]
            and re.fullmatch("[0-9a-f]{12}", line["line_id"]) and "error" not in receipt)
    return line["line_id"]


def verify_sync(sync, line_count):
    require(sync["ok"] is True and sync["repos"] == [] and "error" not in sync)
    vault = sync["vault"]
    skipped = vault["skipped"]
    counts = (vault["notes"], vault["lines"], vault["defects"], vault["drifted"],
              skipped["oversize"], skipped["unreadable"])
    require(all(type(value) is int for value in counts)
            and counts == (1, line_count, 0, 0, 0, 0))
