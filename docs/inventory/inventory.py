"""Check a filled inventory worksheet, or print its redacted export. Reads local files only."""
import argparse
import json
import re
import sys
from pathlib import Path

WORKSHEET = Path(__file__).with_name("worksheet.md")
EXAMPLE = Path(__file__).with_name("example.md")
VIEW_HEADER = ["View", "Owner", "Action", "Evidence"]
EVIDENCE_HEADER = ["ID", "Kind", "What it shows", "Kept at"]


class WorksheetError(ValueError):
    """Names a line and a rule. Never quotes the worksheet, which may be private."""

    def __init__(self, number, rule):
        super().__init__(f"line {number}: {rule}")


def sections(text):
    """Split into (heading, line number, [(line number, line), ...]), keyed by any heading."""
    found = [("", 1, [])]
    for number, line in enumerate(text.split("\n"), 1):
        line = line.rstrip()
        if re.search(r"<[A-Za-z/!?]", line) or re.match(r"\s*(```|~~~)", line):
            raise WorksheetError(number, "HTML, comments and code fences are not supported")
        if re.match(r"\s+[#|]", line):
            raise WorksheetError(number, "start headings and table rows at the first column")
        if re.match(r"#+ ", line):
            found.append((line, number, []))
        elif line:
            found[-1][2].append((number, line))
    return found


def table(lines, number, header):
    """Return the rows of the one table allowed in a section as (line number, cells)."""
    rows = []
    for n, line in lines:
        if "|" in line:
            if len(line) < 2 or line[0] != "|" or line[-1] != "|" or "\\|" in line:
                raise WorksheetError(n, "use | only in table rows, as the first and last character")
            rows.append((n, [cell.strip() for cell in line[1:-1].split("|")]))
    if (len(rows) < 2 or rows[0][1] != header or len(rows[1][1]) != len(header)
            or not all(re.fullmatch(r"-+", cell) for cell in rows[1][1])):
        raise WorksheetError(number, "section needs its original table header")
    first, last = rows[0][0], rows[-1][0]
    if last - first != len(rows) - 1 or any(n == last + 1 for n, _ in lines):
        raise WorksheetError(number, "keep table rows together and leave a blank line after them")
    for n, cells in rows:
        if len(cells) != len(header):
            raise WorksheetError(n, f"table row needs {len(header)} cells")
    return rows[2:]


def labelled(lines, number, label):
    values = [line[len(label) + 1:].strip() for _, line in lines if line.startswith(label + ":")]
    if len(values) != 1 or not values[0]:
        raise WorksheetError(number, f"section needs one '{label}:' line with a value")
    return values[0]


def codes(line):
    return re.findall(r"`([^`]+)`", line)


def fixed(lines):
    """The worksheet's own wording: every line of a transition above its table."""
    kept = []
    for _, line in lines:
        if line.startswith("|"):
            break
        kept.append(line)
    return kept


def template():
    """Read every allowed answer from the published worksheet, never from an operator's copy."""
    vocabulary, order, transitions = {}, [], []
    for heading, number, lines in sections(WORKSHEET.read_text(encoding="utf-8")):
        if heading == "## Answers":
            for label in ("Owners", "Records", "Statements"):
                vocabulary[label] = codes(labelled(lines, number, label))
        elif heading.startswith("### "):
            order.append(heading)
            choices = codes(labelled(lines, number, "Choices")) + ["other"]
            transitions.append((heading[4:], fixed(lines), choices))
        elif heading and not lines:
            order.append(heading)
    return vocabulary, order, transitions


def read_evidence(lines, number, vocabulary):
    kinds = {}
    for n, (key, kind, shows, kept) in table(lines, number, EVIDENCE_HEADER):
        if not re.fullmatch(r"E[1-9][0-9]*", key) or key in kinds:
            raise WorksheetError(n, "evidence needs a unique ID such as E1")
        if kind not in vocabulary["Records"] + vocabulary["Statements"]:
            raise WorksheetError(n, "evidence kind is not listed under Answers")
        if not shows or not kept:
            raise WorksheetError(n, "say what the evidence shows and where it is kept")
        kinds[key] = kind
    return kinds


def read_view(n, cells, choices, kinds, vocabulary):
    view, owner, action, cited = cells
    extra = ["unknown", "no policy"] if view == "Intended" else ["unknown"]
    if owner not in vocabulary["Owners"] + extra:
        raise WorksheetError(n, "owner is not an allowed answer")
    if action not in choices + extra:
        raise WorksheetError(n, "action is not an allowed answer")
    keys = [] if cited == "none" else [key.strip() for key in cited.split(",")]
    if any(key not in kinds for key in keys):
        raise WorksheetError(n, "cite listed evidence IDs separated by commas, or 'none'")
    found = {kinds[key] for key in keys}
    needed = "Statements" if view == "Intended" else "Records"
    if {owner, action} != {"unknown"} and not found & set(vocabulary[needed]):
        raise WorksheetError(n, "an intended answer must cite a statement" if view == "Intended"
                             else "an observed answer must cite a record; a statement is not enough")
    return {"owner": owner, "action": action, "evidence": sorted(found)}


def compare(intended, seen):
    known = [value for value in seen if value != "unknown"]
    if not known:
        return "unknown" if intended == "unknown" else "not observed"
    if intended == "unknown":
        return "policy unknown"
    if intended == "no policy":
        return "unwritten"
    if intended == "other" and "other" in known:
        return "compare by hand"
    if intended not in known:
        return "differs"
    if set(known) != {intended}:
        return "mixed"
    return "matches" if len(known) == len(seen) else "partly observed"


def merge(rows):
    """Combine repeated behavior so an export does not reveal how often it was seen."""
    combined = {}
    for row in rows:
        combined.setdefault((row["owner"], row["action"]), set()).update(row["evidence"])
    return [{"owner": owner, "action": action, "evidence": sorted(kinds)}
            for (owner, action), kinds in sorted(combined.items())]


def export(text):
    """Validate a worksheet and return only listed answers. Free text is never copied."""
    vocabulary, order, expected = template()
    found = sections(text)
    singles = {}
    for name in ("## Scope", "## Evidence"):
        matches = [part for part in found if part[0] == name]
        if len(matches) != 1:
            raise WorksheetError(1, f"worksheet needs one '{name}' section")
        singles[name] = matches[0]
    _, number, lines = singles["## Scope"]
    basis = labelled(lines, number, "Basis")
    if basis not in ("real", "fictional"):
        raise WorksheetError(number, "basis must be 'real' or 'fictional'")
    _, number, lines = singles["## Evidence"]
    kinds = read_evidence(lines, number, vocabulary)

    start = next((i for i, part in enumerate(found) if part[0] == order[0]), len(found))
    for heading, number, lines in found[:start]:
        if any(name in heading for name, _, _ in expected):
            raise WorksheetError(number, "transitions belong under their stage headings")
        for n, line in lines:
            if re.match(r"\W*(intended|observed)\W*\|", line, re.I):
                raise WorksheetError(n, "transition tables belong under their own headings")
    for wanted, (heading, number, lines) in zip(order, found[start:]):
        if heading != wanted:
            raise WorksheetError(number, f"expected the heading '{wanted}' here")
        if lines and not heading.startswith("### "):
            raise WorksheetError(number, "add nothing between a stage and its first transition")
    if len(found) - start != len(order):
        raise WorksheetError(1, f"expected {len(order)} headings from '{order[0]}' onward, "
                                f"found {len(found) - start}")
    filled = [part for part in found[start:] if part[0].startswith("### ")]

    transitions = []
    for (name, wording, choices), (_, number, lines) in zip(expected, filled):
        if fixed(lines) != wording:
            raise WorksheetError(number, "text above the table must match worksheet.md")
        rows = table(lines, number, VIEW_HEADER)
        views = [cells[0] for _, cells in rows]
        if len(views) < 2 or views != ["Intended"] + ["Observed"] * (len(views) - 1):
            raise WorksheetError(number, "table needs one Intended row, then Observed rows")
        answers = [read_view(n, cells, choices, kinds, vocabulary) for n, cells in rows]
        used = {row[cell] for row in answers for cell in ("owner", "action")}
        notes = labelled(lines, number, "Notes")
        question = labelled(lines, number, "Open question")
        if "other" in used and notes == "none":
            raise WorksheetError(number, "explain 'other' in Notes")
        if "unknown" in used and question == "none":
            raise WorksheetError(number, "an unknown needs an open question")
        intended, observed = answers[0], answers[1:]
        transitions.append({
            "id": name,
            "intended": intended,
            "observed": merge(observed),
            "finding": {cell: compare(intended[cell], [row[cell] for row in observed])
                        for cell in ("owner", "action")},
        })
    return {"format": "factory-inventory-draft-1", "basis": basis, "transitions": transitions}


def summary(result):
    lines = [f"Basis: {result['basis']}", "",
             f"{'TRANSITION':<20} {'OWNER':<16} ACTION"]
    for row in result["transitions"]:
        lines.append(f"{row['id']:<20} {row['finding']['owner']:<16} {row['finding']['action']}")
    settled = sum(set(row["finding"].values()) == {"matches"} for row in result["transitions"])
    lines += ["", f"{settled} of {len(result['transitions'])} transitions "
                  "were observed to match policy on both owner and action."]
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("check", "export"))
    parser.add_argument("worksheet", nargs="?", type=Path, default=EXAMPLE)
    args = parser.parse_args(argv)
    try:
        result = export(args.worksheet.read_text(encoding="utf-8"))
    except WorksheetError as error:
        sys.exit(f"worksheet not accepted: {error}")
    except (OSError, UnicodeError):
        sys.exit("worksheet could not be read as UTF-8 text")
    print(summary(result) if args.command == "check" else json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
