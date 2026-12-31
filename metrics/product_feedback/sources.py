"""Read the worker export, the review export and the local labels. Errors never repeat a value."""
from collections import Counter
from itertools import product

from integrations.exograph.audit_export import opaque
from metrics.handoff_audit.inputs import RowError, fields, require
from metrics.memory import report as memory
from metrics.scorecard.scorecard import is_name
from review.route import holds, route

STAGES = ("claim", "prepare", "lookup", "work", "check", "review", "handoff", "land")
CAPABILITIES = ("search", "read", "links", "write", "access", "client", "workspace",
                "build", "review", "repository", "other")
CAUSES = ("product", "setup", "orchestration")
BASES = ("reproduced", "compared", "fixed")
# Failures the memory log and the audit already state. They need no label.
OUTAGE, DENIED, DEGRADED = "lookup-outage", "lookup-denied", "lookup-degraded"
LOOKUPS = {"timeout": OUTAGE, "unavailable": OUTAGE, "denied": DENIED, "degraded": DEGRADED}
RESERVED = (OUTAGE, DENIED, DEGRADED)
LOOKUP_GROUP = ("lookup", "search")

LABELS = {
    "failure": ("failure", "stage", "capability"),
    "finding": ("issue", "finding", "failure"),
    "used": ("issue", "attempt", "stage", "capability"),
    "cause": ("issue", "failure", "cause", "basis", "evidence", "by"),
    "client": ("issue", "attempt", "client"),
    "abandoned": ("issue",),
}
CHOICES = {"stage": STAGES, "capability": CAPABILITIES, "cause": CAUSES, "basis": BASES}
# The review router ignores extra fields. Here they are refused, so nothing else gets read.
REVIEWS = {
    "started": ({"author", "revision"}, set()),
    "revised": ({"author", "revision"}, set()),
    "passed": ({"revision"}, set()),
    "failed": ({"revision"}, set()),
    "review": ({"reviewer", "revision"}, {"findings", "fixed"}),
    "adjudication": ({"adjudicator", "revision", "decisions"}, set()),
    "landed": (set(), set()),
}
ENTRIES = {
    "findings": ({"id", "severity", "scope", "claim"}, {"evidence"}),
    "fixed": ({"id", "evidence"}, set()),
    "decisions": ({"id", "decision", "reason"}, {"evidence"}),
}


class Names:
    """Match names across inputs. digest is the project label if audit_export replaced the bundle's names."""

    def __init__(self, digest=None):
        self.digest = digest
        self.reserved = self.forms(RESERVED)

    def bundle(self, value):
        """The name as the bundle has it. Text the exporter would refuse has no digest."""
        return opaque(self.digest, value) if self.digest and is_name(value) else value

    def failure(self, value):
        return value if value in RESERVED else self.bundle(value)

    def forms(self, values):
        """Every way these may be written: as they are, trimmed, in lower case as the router does, or digested."""
        plain = {form for v in values for form in (v, v.strip(), v.strip().casefold())}
        return plain | {self.bundle(v) for v in plain}

    def overlap(self, one, other):
        return not self.forms(one).isdisjoint(self.forms(other))

    def outside(self, value, known):
        """Can a plain assessor or citation be distinguished from every known name?"""
        if not self.forms([value]).isdisjoint(known):
            return False
        if not self.digest:
            return True
        # The exporter preserves case. Compare the supplied ASCII label in every
        # spelling, or abstain for opaque or long labels. Bound work per label.
        if len(value) >= 64 or sum(c.isalpha() for c in value) > 10:
            return None
        spellings = product(*(c.lower() + c.upper() if c.isalpha() else c for c in value))
        return all(self.bundle("".join(s)) not in known for s in spellings)

    def check_memory(self, row):
        memory.validate(row)
        require(self.reserved.isdisjoint(row.get("failures", ())))


def check_label(row):
    kind = row["kind"]
    require(isinstance(kind, str) and kind in LABELS)
    fields(row, ("id", "minute", "kind", *LABELS[kind]))
    for name, value in row.items():
        if name in CHOICES:
            require(isinstance(value, str) and value in CHOICES[name])
        elif name == "evidence":
            require(isinstance(value, list) and value and all(map(is_name, value)))
        elif name not in ("minute", "kind", "finding"):
            require(is_name(value))
    # Router finding IDs may be any nonempty text.
    require("finding" not in row or isinstance(row["finding"], str) and row["finding"].strip())
    require(kind == "cause" or row.get("failure") not in RESERVED)


def check_review(row):
    kind = row["kind"]
    require(isinstance(kind, str) and kind in REVIEWS and isinstance(row["issue"], str))
    required, optional = REVIEWS[kind]
    fields(row, {"id", "issue", "minute", "kind"} | required, optional)
    for name, (needed, extra) in ENTRIES.items():
        require(isinstance(row.get(name, []), list))
        for entry in row.get(name, []):
            fields(entry, needed, extra)
            if entry.get("evidence") is not None:
                fields(entry["evidence"], ("command", "observed"))


def read_lines(path, label):
    """Return the records of a JSON Lines file. Rows are counted without blank lines."""
    return [] if path is None else [row for _, row in memory.load(path, label)]


def names_in(value):
    """Every string in a record, at any depth. Used to recognise names and never printed."""
    if isinstance(value, dict):
        value = list(value.values())
    if isinstance(value, list):
        return {name for item in value for name in names_in(item)}
    return {value} if isinstance(value, str) else set()


def read_reviews(rows, as_of, limit):
    """Return a summary of each reviewed issue, and the distinct rows recorded by the cutoff."""
    issues, found, authors, failed, minutes, kept = {}, {}, {}, {}, {}, {}
    for number, row in enumerate(rows, 1):
        try:
            require(isinstance(row, dict))
            check_review(row)
            require(isinstance(row["id"], str) and memory.is_count(row["minute"]))
        except (ValueError, TypeError, KeyError):
            raise RowError(f"Invalid reviews row {number}.") from None
        if row["minute"] <= as_of:
            if row["id"] not in kept:
                failed[row["issue"]] = failed.get(row["issue"], 0) + (row["kind"] == "failed")
                if row["kind"] == "review":
                    minutes.setdefault(row["issue"], Counter())[row["minute"]] += 1
                for item in filter(holds, row.get("findings", [])):
                    found.setdefault((row["issue"], item["id"]), []).append(number)
                if isinstance(row.get("author"), str):
                    authors.setdefault(row["issue"], set()).add(row["author"])
            # The router repeats this check, but only on rows it is given.
            if kept.setdefault(row["id"], row) != row:
                raise RowError(f"Invalid reviews row {number}.")
    try:
        summary = route(kept.values(), limit)["issues"]
    except ValueError:
        # The router's own message quotes the input.
        raise RowError("The review export breaks a router rule. Run review/route.py on it locally.") from None
    for issue, change in summary.items():
        listed = change["unresolved"] + change["nits"] + change["out_of_scope"] + change["closed"]
        issues[issue] = dict(
            reviews=minutes.get(issue, Counter()), failed=failed[issue], authors=authors[issue],
            findings={f["id"]: dict(rows=found.get((issue, f["id"]), []),
                                    counts=holds(f) and f["status"] != "dismissed") for f in listed})
    return issues, list(kept.values())


def outcomes(rows):
    """One recorded worker outcome per attempt, as the audit requires."""
    result = {}
    for number, row in rows:
        if row["kind"] == "outcome":
            key = row["issue"], row["attempt"]
            if key in result:
                raise RowError(f"Invalid audit row {number}.")
            result[key] = number, row
    return result

