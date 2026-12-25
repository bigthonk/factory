"""Build the dashboard as static HTML from local event files. No external actions."""
import argparse
import json
import os
import sys
import tempfile
from html import escape
from pathlib import Path

from model import DEFAULT_LIMIT, DEFAULT_STALE_AFTER, build_view

HERE = Path(__file__).resolve().parent
FIXTURES = HERE / "fixtures"
POLICY = "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'"

LANES = {
    "adjudication": ("Pending adjudications", "Reviews reached the limit. Each needs an "
                                              "independent decision."),
    "deferred": ("Deferred tasks", "Held back until something else changes."),
    "active": ("Active attempts", "Started and not finished, including work in review."),
    "completed": ("Completed issues", "Landed. The events do not show whether acceptance "
                                      "criteria were verified."),
    "unseen": ("No usable evidence", "Expected or named in the file, but in an unknown state."),
}
KINDS = {"started": "Started", "passed": "Checks passed", "review": "Review",
         "landed": "Landed", "deferred": "Deferred"}
STATUS = {"observed": ("✓", "Observed"), "missing": ("!", "Missing"),
          "delayed": ("◷", "Delayed"), "waiting": ("…", "Waiting"),
          "unknown": ("?", "Unknown"), "not yet": ("–", "Not yet")}
FLAGS = {"missing": ("!", "Missing evidence"), "delayed": ("◷", "Delayed evidence"),
         "unknown": ("?", "Delay unknown"), "late": ("↷", "Out-of-order event"),
         "set aside": ("×", "Record set aside")}


def count(number, noun):
    return f"{number} {noun}{'' if number == 1 else 's'}"


def mark(table, key):
    icon, label = table[key]
    return (f'<span class="mark {key.replace(" ", "-")}"><span class="icon" aria-hidden="true">'
            f'{icon}</span> {label}</span>')


def table(name, caption, headings, rows):
    head = "".join(f'<th scope="col">{escape(heading)}</th>' for heading in headings)
    body = "".join("<tr>" + "".join(f"<td>{cell}</td>" for cell in row) + "</tr>" for row in rows)
    return (f'<table class="{name}"><caption>{escape(caption)}</caption>'
            f"<thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>")


def position(issue):
    """One line on where the issue stands and how long it has been there."""
    lane, wait = issue["lane"], issue["wait"]
    if lane == "completed":
        took = "" if issue["elapsed"] is None else f", {issue['elapsed']} min after it started"
        return f"Landed at minute {issue['since']}{took}"
    if lane == "unseen":
        return "State unknown"
    if lane == "active":
        state = f"In review, {issue['reviews']} of {issue['limit']}" if issue["reviews"] \
            else "Working"
        tail = "" if wait is None else f" ({wait} min ago)"
        return f"{state}. Last event at minute {issue['since']}{tail}"
    lead = "Waiting for a decision" if lane == "adjudication" else "Deferred"
    if wait is None:
        return f"{lead} since minute {issue['since']}"
    return f"{lead} for {wait} min"


def render_issue(issue, anchor):
    flags = "".join(mark(FLAGS, flag) for flag in issue["flags"])
    parts = [f'<details class="issue"><summary id="{anchor}"><span class="name">Issue '
             f'{escape(issue["name"])}</span> <span class="position">{position(issue)}</span> '
             f"{flags}</summary>", '<div class="detail">']
    if issue["lane"] == "deferred":
        parts.append(f"<p>Reason: {escape(issue['reason'])}</p>")
    parts.append(table("evidence", f"Evidence for issue {issue['name']}",
                       ("Evidence", "Status", "Explanation"),
                       [(escape(name), mark(STATUS, status), escape(text))
                        for name, status, text in issue["evidence"]]))
    if issue["notes"]:
        notes = "".join(f"<li>{escape(note)}</li>" for note in issue["notes"])
        parts.append(f"<h4>Notes</h4><ul>{notes}</ul>")
    if issue["events"]:
        rows = []
        for event in issue["events"]:
            notes = list(event["notes"])
            if event["repeated_on"]:
                repeated = event["repeated_on"]
                notes.append(f"Repeated on line{'' if len(repeated) == 1 else 's'} "
                             f"{', '.join(map(str, repeated))} and counted once")
            rows.append((event["minute"], KINDS[event["kind"]], escape(event["id"]),
                         event["line"], escape(". ".join(notes)) or "–"))
        parts.append(table("events", f"Events for issue {issue['name']}, in minute order",
                           ("Minute", "Event", "ID", "File line", "Details"), rows))
    else:
        parts.append("<p>No usable events to show.</p>")
    if issue["set_aside"]:
        parts.append("<h4>Records set aside</h4>" + render_set_aside(issue["set_aside"]))
    parts.append("</div></details>")
    return "".join(parts)


def render_set_aside(rows):
    return "<ul>" + "".join(f"<li>Line {row['line']}: {escape(row['reason'])}.</li>"
                            for row in rows) + "</ul>"


def headline(view, anchors):
    pending = view["lanes"]["adjudication"]
    if not view["used"]:
        return ("There are no usable events, so this page cannot show where work is waiting. "
                "Check how the event file is produced.")
    text = "No pending decision is visible in these events."
    if pending:
        first = pending[0]
        waited = "" if first["wait"] is None else f", waiting {first['wait']} min"
        verb = "needs" if len(pending) == 1 else "need"
        lead = "It is" if len(pending) == 1 else "The longest wait is"
        text = (f"{count(len(pending), 'issue')} {verb} a decision. {lead} "
                f'<a href="#{anchors[id(first)]}">issue {escape(first["name"])}</a>{waited}.')
    return text


def freshness(view):
    """Return (tile value, explanation, whether it deserves a warning)."""
    age, latest, as_of = view["age"], view["latest"], view["as_of"]
    built = "" if as_of is None else f" The page was built for minute {as_of}."
    return {
        "current": lambda: (f"{age} min", f"Newest event: minute {latest}.{built}", False),
        "stale": lambda: (f"{age} min", f"Stale. Newest event: minute {latest}.{built} States "
                          f"below are the last known, not the present. The threshold is "
                          f"{view['stale_after']} min.", True),
        "no events": lambda: ("Unknown", f"There is no usable event to date.{built}", True),
        "no clock": lambda: ("Unknown", f"Newest event: minute {latest}. No as-of minute was "
                             "given, so its age is unknown.", True),
        "clock behind": lambda: ("Unknown", f"Newest event: minute {latest}.{built} An event is "
                                 "later than that, so one of the clocks is wrong.", True),
    }[view["freshness"]]()


def coverage(view):
    records = (f"{view['used']} of {count(view['lines'], 'record')} accepted, {view['repeats']} "
               f"repeated, {len(view['set_aside'])} set aside.")
    if view["expected"] is None:
        return "Unknown", f"No list of expected issues was given. {records}", True
    return (f"{view['seen']} of {view['expected']}", f"Expected issues with a usable event. "
            f"{records}", view["seen"] < view["expected"] or bool(view["set_aside"]))


def render(view, title, about, source, nav=()):
    shown = [lane for lane in LANES if lane != "unseen" or view["lanes"]["unseen"]]
    ordered = [issue for lane in shown for issue in view["lanes"][lane]]
    anchors = {id(issue): f"issue-{number}" for number, issue in enumerate(ordered, 1)}

    tiles = "".join(f'<li><a href="#{lane}"><span class="label">{LANES[lane][0]}</span> '
                    f'<span class="value">{len(view["lanes"][lane])}</span></a></li>'
                    for lane in shown)
    health = ""
    for label, (value, text, warn) in (("Data age", freshness(view)), ("Coverage", coverage(view))):
        flag = '<span class="mark warn"><span class="icon" aria-hidden="true">!</span> ' \
               'Check</span>' if warn else ""
        health += (f'<div class="tile"><dt>{label}</dt><dd><span class="value">{value}</span> '
                   f"{flag}<p>{text}</p></dd></div>")
    sections = ""
    for lane in shown:
        heading, text = LANES[lane]
        rows = "".join(f"<li>{render_issue(issue, anchors[id(issue)])}</li>"
                       for issue in view["lanes"][lane])
        body = f'<ul class="issues">{rows}</ul>' if rows else "<p>None observed.</p>"
        sections += (f'<section aria-labelledby="{lane}"><h3 id="{lane}" tabindex="-1">{heading}'
                     f' ({len(view["lanes"][lane])})</h3><p class="about">{text}</p>{body}'
                     "</section>")
    if view["set_aside"]:
        sections += ('<section aria-labelledby="records"><h3 id="records" tabindex="-1">Records '
                     f'set aside ({len(view["set_aside"])})</h3><p class="about">These lines do '
                     f'not change the state of any issue.</p>{render_set_aside(view["set_aside"])}'
                     '</section>')
    links = "".join(f'<li><a href="{page}.html"{current}>{escape(name)}</a></li>'
                    for page, name, current in
                    ((page, name, ' aria-current="page"' if name == title else "")
                     for page, name in nav))
    menu = f'<nav aria-label="Example inputs"><ul>{links}</ul></nav>' if nav else ""
    style = (HERE / "style.css").read_text(encoding="utf-8")
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="{POLICY}">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{escape(title)} · Factory dashboard</title>
<style>
{style}</style>
</head>
<body>
<a class="skip" href="#main">Skip to content</a>
<header>
<h1>Factory dashboard</h1>
<p class="about">{escape(source)}</p>
{menu}
</header>
<main id="main" tabindex="-1">
<h2>{escape(title)}</h2>
<p class="about">{escape(about)}</p>
<p class="headline">{headline(view, anchors)}</p>
<ul class="tiles">{tiles}</ul>
<dl class="tiles health">{health}</dl>
{sections}
</main>
</body>
</html>
"""


def write_page(path, text):
    """Swap in a finished page. A link at the path is replaced, never written through."""
    with tempfile.TemporaryDirectory(prefix=".page-", dir=path.parent) as folder:
        draft = Path(folder) / path.name
        draft.write_text(text, encoding="utf-8")
        os.replace(draft, path)


def build_examples(out):
    """Write one page per bundled scenario and return the paths."""
    scenarios = json.loads((FIXTURES / "scenarios.json").read_text(encoding="utf-8"))
    nav = [(row["page"], row["name"]) for row in scenarios]
    out.mkdir(parents=True, exist_ok=True)
    paths = []
    for row in scenarios:
        view = build_view((FIXTURES / row["events"]).read_bytes(), as_of=row["as_of"],
                          expected=row["expected"])
        paths.append(out / f"{row['page']}.html")
        write_page(paths[-1], render(view, row["name"], row["about"],
                                     "Synthetic example. All issues and times are invented.", nav))
    return paths


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=HERE / ".local",
                        help="folder for the pages (default: dashboard/.local, ignored by git)")
    parser.add_argument("--events", type=Path,
                        help="build view.html from this JSON Lines file instead of the examples")
    parser.add_argument("--as-of", type=int, help="minute the page describes, for data age")
    parser.add_argument("--expected", nargs="+", metavar="ISSUE",
                        help="issues that should appear, for coverage")
    parser.add_argument("--stale-after", type=int, default=DEFAULT_STALE_AFTER, metavar="MINUTES")
    parser.add_argument("--limit", type=int, default=DEFAULT_LIMIT,
                        help="reviews before an issue needs a decision")
    args = parser.parse_args(argv)
    if not args.events:
        given = [name for name, value, default in (
            ("--as-of", args.as_of, None), ("--expected", args.expected, None),
            ("--stale-after", args.stale_after, DEFAULT_STALE_AFTER),
            ("--limit", args.limit, DEFAULT_LIMIT)) if value != default]
        if given:
            parser.error(f"{', '.join(given)} needs --events")
        print(f"Open {build_examples(args.out)[0]}")
        return 0
    page = args.out / "view.html"
    try:
        # Also catches links, so building a page can never replace the events.
        if page.exists() and page.samefile(args.events):
            parser.error(f"{page} is the event file; choose another --out")
        view = build_view(args.events.read_bytes(), limit=args.limit, as_of=args.as_of,
                          expected=args.expected, stale_after=args.stale_after)
    except (OSError, ValueError) as error:
        parser.error(str(error))
    args.out.mkdir(parents=True, exist_ok=True)
    write_page(page, render(view, "Local events", "Built from a file you supplied.",
                            "Static snapshot. It does not update or contact any service."))
    print(f"Open {page}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
