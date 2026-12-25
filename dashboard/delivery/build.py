"""Write the delivery dashboard as one static HTML page. No external actions."""
import argparse
import sys
from datetime import datetime, timedelta
from fractions import Fraction
from html import escape
from pathlib import Path

from dashboard.delivery import report
from metrics.economics.inputs import number
from metrics.verified.report import STAMP

HERE = Path(__file__).resolve().parent
SETTINGS = HERE / "fixtures" / "delivery.json"
POLICY = "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'"
CARDS = 3
STAGES = {"quota_wait": "Quota", "ci_queue": "CI queue", "review": "Review", "merge": "Merge",
          "human_intervention": "A person"}
ESTIMATED = "split with an estimated session end"
KINDS = {"reopened": "reopened", "reverted": "reverted", "follow_up": "follow-up fix"}


# Small pieces ---------------------------------------------------------------------

def count(total, noun, plural=None):
    return "%d %s" % (total, noun if total == 1 else plural or noun + "s")


def cell(value, *notes):
    return escape(value) + "".join("<small>%s</small>" % escape(note) for note in notes if note)


def mark(icon, text):
    return ('<span class="mark"><span class="icon" aria-hidden="true">%s</span> %s</span>'
            % (icon, escape(text)))


def unknown(*reasons):
    return mark("?", "Unknown") + cell("", *reasons)


def none(reason):
    """Something that has no value, as opposed to one that nobody knows."""
    return cell("–", reason)


def money(amounts):
    return " + ".join("%s %s" % (value, name) for name, value in amounts.items()) or "none recorded"


def hours(ms):
    minutes = Fraction(ms) / 60_000
    if minutes < 60:
        return number(minutes) + " min"
    return "%.1f h" % (minutes / 60)


def day(stamp, year=False):
    date = datetime.strptime(stamp, STAMP)
    return "%d %s" % (date.day, date.strftime("%b %Y" if year else "%b"))


def clock(stamp):
    return "never" if stamp is None else stamp.replace("T", " ").replace(":00Z", " UTC")


def period_name(period):
    last = datetime.strptime(period["end"], STAMP) - timedelta(days=1)
    return "%s to %s" % (day(period["start"]), day(last.strftime(STAMP), True))


def partial(period):
    if not period["partial"]:
        return ""
    return " " + mark("!", "Partial, %s of %d days observed" % (period["days"], period["whole_days"]))


def table(name, headings, groups):
    """Groups are (heading HTML or None, rows of cell HTML). The first cell names its row."""
    head = "".join('<th scope="col">%s</th>' % escape(h) for h in headings)
    body = ""
    for heading, rows in groups:
        body += "<tbody>"
        if heading:
            body += ('<tr class="period"><th scope="rowgroup" colspan="%d">%s</th></tr>\n'
                     % (len(headings), heading))
        for first, *rest in rows:
            body += '<tr><th scope="row">%s</th>%s</tr>\n' % (
                first, "".join("<td>%s</td>" % text for text in rest))
        body += "</tbody>\n"
    return ('<div class="scroll" role="region" tabindex="0" aria-label="%s"><table>'
            "<caption>%s</caption>\n<thead><tr>%s</tr></thead>\n%s</table></div>"
            % (escape(name), escape(name), head, body))


def by_period(view, name, headings, row):
    """One row for all repositories and one for each, under every period."""
    return table(name, ["Repository"] + headings, [
        (escape(period_name(period)) + partial(period),
         [[escape(s["repository"] or "All repositories")] + row(period, s)
          for s in period["segments"]]) for period in view["periods"]])


# Cells ----------------------------------------------------------------------------

def show_rate(segment):
    cost = segment["cost"]
    if cost["problems"]:
        return unknown(*cost["problems"])
    return cell(cost["per_usd"], "%s USD each" % cost["usd_each"] if cost["usd_each"]
                else "no verified issue to divide by", cost["estimated"] and ESTIMATED)


def show_billed(cost, gaps):
    """Show charges with whatever could still change them."""
    if cost["billed"] is None:
        return unknown(*gaps)
    marked = cost["estimated"] and ESTIMATED
    if not gaps:
        return cell(money(cost["billed"]), marked)
    # The rest could change this either way. An invoice can replace the charges it covers.
    return cell(money(cost["billed"]) + " known", *gaps, marked) if cost["billed"] else (
        unknown(*gaps))


def billing_gaps(segment, costs):
    shared = segment["repository"] and report.has_unattributed(costs)
    return costs["problems"] + ["some charges have no known repository"] * bool(shared)


def show_list_value(cost, problems):
    if cost["list_value"] is None:
        return unknown(*problems)
    unmeasured = [problem for problem in problems if problem == "unmeasured time"]
    if not cost["reports"]:
        return unknown(*unmeasured) if unmeasured else none("no usage reports")
    missing = cost["without_list_value"]
    notes = ["covers %d of %s" % (cost["reports"] - missing, count(cost["reports"], "usage report")),
             *unmeasured]
    if not cost["list_value"]:
        return unknown(*notes)
    return cell(money(cost["list_value"]) + (" known" if missing or unmeasured else ""), *notes)


def show_spread(values, segment, empty="no verified issues"):
    """Show a median and p90 with the number of issues behind them."""
    if not segment["accepted"]:
        return none("no verified issues")
    if not values["issues"]:
        return unknown("not timed for " + count(values["unknown"], "issue")) if (
            values["unknown"]) else none(empty)
    return cell("%s / %s" % (hours(values["median_ms"]), hours(values["p90_ms"])),
                count(values["issues"], "issue"),
                values.get("partly") and "%d timed only in part" % values["partly"],
                values["unknown"] and "%d more not timed" % values["unknown"])


def show_reviews(segment, view):
    reviews = segment["reviews"]
    if segment["per_day"] is None:
        return none("not observed yet")
    if reviews is None:
        return unknown("the event log is complete only to " + clock(view["events_through"]))
    blind = reviews["without_events"] and "no events for " + ", ".join(reviews["without_events"])
    if not reviews["open"] and blind:
        return unknown(blind)
    return cell(str(reviews["open"]),
                reviews["open"] and "oldest open for " + hours(reviews["oldest_ms"]), blind,
                reviews["unmatched"] and "%s with no request in the log"
                % count(reviews["unmatched"], "answer"))


def show_first_check(segment):
    checks = segment["first_check"]
    if not segment["accepted"]:
        return none("no verified issues")
    lost = checks["missing"] and "%d more unknown" % checks["missing"]
    if not checks["observed"]:
        return unknown("no first check is known")
    return cell("%d of %d" % (checks["passed"], checks["observed"]), lost)


def show_regressed(segment):
    windows = segment["windows"]
    if not segment["accepted"]:
        return none("no verified issues")
    known = windows["regressed"] + windows["clean"]
    notes = [windows["pending"] and "%d pending" % windows["pending"],
             segment["pending_with_regression"] and "%d of those already regressed"
             % segment["pending_with_regression"],
             windows["unclear"] and "%d unclear" % windows["unclear"]]
    if not known:
        return unknown("no window has a known result", *notes)
    return cell("%d of %d" % (windows["regressed"], known), *notes)


def show_rework(segment):
    rework = segment["rework"]
    if not segment["accepted"]:
        return [none("no verified issues")] * 2
    lost = segment["accepted"] - rework["known"]
    before = (cell("%d of %d" % (rework["retried"], rework["known"]),
                   rework["retries"] and count(rework["retries"], "retry", "retries"),
                   lost and "%d more unknown" % lost)
              if rework["known"] else unknown("no usable events"))
    after = cell("%d of %d" % (rework["after"], segment["accepted"]), ", ".join(
        "%d %s" % (total, KINDS[kind]) for kind, total in rework["kinds"].items() if total),
        rework["unclear"] and "%d more unclear" % rework["unclear"])
    return [before, after]


def show_people(segment):
    people = segment["people"]
    if not segment["accepted"]:
        return none("no verified issues")
    full = people["issues"]["observed"]
    note = "complete for %d of %s" % (full, count(segment["accepted"], "issue"))
    if full == segment["accepted"]:
        return cell("%d min" % people["minutes"], note)
    if not people["minutes"]:
        return unknown(note)
    return cell("at least %d min" % people["minutes"], note)


# Page -----------------------------------------------------------------------------

def cards(view):
    parts = []
    for period in view["periods"][-CARDS:]:
        total = period["segments"][0]
        rows = [
            ("Per day", escape(total["per_day"]) if total["per_day"] else none("not observed yet")),
            ("Per USD billed", show_rate(total)),
            ("Waiting, median / p90", show_spread(total["waits"]["wait"], total)),
            ("Regressed in 7 days", show_regressed(total)),
        ]
        parts.append(
            "<li><h2>%s</h2>%s<p class=\"hero\"><b>%d</b> verified %s</p><dl>%s</dl></li>" % (
                escape(period_name(period)), partial(period), total["accepted"],
                "issue" if total["accepted"] == 1 else "issues",
                "".join("<dt>%s</dt><dd>%s</dd>" % row for row in rows)))
    return '<ul class="cards">%s</ul>' % "\n".join(parts)


def headline(view):
    counted = sum(p["segments"][0]["accepted"] for p in view["periods"])
    unverified = sum(i["state"] == "unverified" for i in view["issues"])
    unpriced = sum(bool(p["segments"][0]["cost"]["problems"]) for p in view["periods"])
    return "%s in %s. In the whole GitHub read, %s landed without verification. Periods without a cost rate: %d of %d." % (
        count(counted, "verified issue"), count(len(view["periods"]), "period"),
        count(unverified, "issue"), unpriced, len(view["periods"]))


def throughput(view):
    most = max([Fraction(s["per_day"] or 0) for p in view["periods"] for s in p["segments"]])

    def row(period, segment):
        if segment["per_day"] is None:
            daily = none("not observed yet")
        else:
            width = float(100 * Fraction(segment["per_day"]) / most) if most else 0
            daily = escape(segment["per_day"]) + (
                '<span class="bar" aria-hidden="true"><span style="width:%.1f%%"></span></span>'
                % width if width else "")
        return [str(segment["accepted"]), daily, show_billed(segment["cost"], billing_gaps(segment, period["costs"])),
                show_rate(segment)]
    return by_period(view, "Verified issues per day and per USD",
                     ["Verified issues", "Per day", "Billed spend", "Verified issues per USD"], row)


def waits(view):
    return by_period(
        view, "Waits before acceptance, and unresolved reviews",
        ["Claim to acceptance, median / p90", "Waiting, median / p90", "Unresolved reviews at close"],
        lambda period, s: [show_spread(s["waits"]["elapsed"], s),
                           show_spread(s["waits"]["wait"], s),
                           show_reviews(s, view)])


def stages(view):
    return by_period(view, "Waits by cause, median / p90", list(STAGES.values()),
                     lambda period, s: [show_spread(s["waits"]["stages"][stage], s, "none recorded")
                                       for stage in STAGES])


def quality(view):
    return by_period(
        view, "First pass, rework, regressions and human time",
        ["First check passed", "Regressed in 7 days", "Retried before acceptance",
         "Recorded rework after acceptance", "Human time"],
        lambda period, s: [show_first_check(s), show_regressed(s), *show_rework(s),
                           show_people(s)])


def costs(view):
    groups = []
    for period in view["periods"]:
        cost, rows = period["costs"], []
        for segment in period["segments"]:
            gaps = none("listed for all repositories")
            if segment["repository"] is None:
                if not cost["known"]:
                    gaps = unknown(*cost["problems"])
                else:
                    gaps = cell("%d of %s received" % (
                        cost["bills"], count(cost["bills"] + cost["bills_missing"], "bill")),
                        *cost["flags"])
            rows.append([escape(segment["repository"] or "All repositories"),
                         show_billed(segment["cost"], billing_gaps(segment, cost)),
                         show_list_value(segment["cost"], cost["problems"]), gaps])
        if cost["unowned"] or report.has_unattributed(cost):
            rows.append(["No known repository", show_billed(cost["unattributed"], cost["problems"]),
                         show_list_value(cost["unattributed"], cost["problems"]),
                         none("listed for all repositories")])
        groups.append((escape(period_name(period)) + partial(period), rows))
    return table("Billed spend and replacement value",
                 ["Repository", "Billed spend", "Replacement value", "Coverage and unknowns"], groups)


def issue_name(row):
    return escape("%s#%d" % (row["repository"], row["issue"]))


def show_window(window, as_of):
    if window["status"] != "pending":
        return window["status"]
    # The seven days may be over while nobody has looked at all of them.
    return ("pending until " if window["ends_at"] > as_of else "not watched to ") + day(
        window["ends_at"])


def show_issue(row, as_of):
    found, people = row["waits"], row["interventions"]
    if found["problem"]:
        times = [unknown(found["problem"])] * 2
    else:
        times = [hours(found["elapsed_ms"]),
                 unknown("no time recorded") if found["wait_ms"] is None else cell(
                     hours(found["wait_ms"]), not found["fully_timed"] and "timed only in part")]
    after = ", ".join("%s %s%s" % (KINDS[r["kind"]], day(r["at"]), "" if r["in_window"] else
                                   " (after 7 days)") for r in row["regressions"])
    person = {"observed": "%d min" % people["minutes"], "missing": None,
              "incomplete": "at least %d min" % people["minutes"] if people["minutes"] else None}[
                  people["status"]]
    return [issue_name(row), clock(row["accepted_at"]), *times,
            unknown() if row["first_check"] == "missing" else row["first_check"],
            show_window(row["window"], as_of), escape(after) or (
                unknown("see below") if row["unexplained"] else none("none recorded")),
            unknown() if person is None else person,
            escape(row["github_status"].replace("_", " "))]


def issue_tables(view):
    counted = [(period_name(period), [
        show_issue(r, view["as_of"]) for r in view["issues"] if r["period"] == place])
               for place, period in enumerate(view["periods"])]
    others = [[issue_name(r), escape(r["state"].replace("_", " ")), escape(r["reason"] or
               "outside the counted periods"), escape(r["github_status"].replace("_", " "))]
              for r in view["issues"] if r["period"] is None]
    parts = [table("Verified issues", [
        "Issue", "Accepted", "Claim to acceptance", "Waiting", "First check", "7-day window",
        "Rework after acceptance", "Human time", "On GitHub now"],
        [(escape(name), rows) for name, rows in counted if rows])]
    if others:
        parts.append(table("Other issues", ["Issue", "State", "Reason", "On GitHub now"],
                           [("Not counted as verified", others)]))
    return "\n".join(parts)


SECTIONS = [
    ("throughput", "Throughput and cost", throughput,
     "An issue counts once, when evidence shows that its accepted change reached the default "
     "branch. Spend covers all work in the period, including work that was not verified."),
    ("waits", "Waits", waits,
     "Time from the first claim to the first acceptance, and the part of it that was held up by a "
     "wait. Later rework is not included."),
    ("causes", "Waits by cause", stages,
     "All waiting time of each kind. Causes can overlap, so do not add them."),
    ("quality", "Quality and human time", quality,
     "Each figure follows the issues verified in the period, wherever they are now."),
    ("costs", "Billed spend and replacement value", costs,
     "Billed spend is what was charged. Replacement value is what the same tokens would cost at "
     "API list prices. It was never paid, so do not add or subtract the two."),
    ("issues", "Issues", issue_tables, "The evidence behind the counts."),
]


def render(view):
    links = "".join('<li><a href="#%s">%s</a></li>' % (key, title) for key, title, _, _ in SECTIONS)
    sections = "\n".join(
        '<section aria-labelledby="%s"><h2 id="%s" tabindex="-1">%s</h2><p class="about">%s</p>\n%s'
        "</section>" % (key, key, title, about, body(view)) for key, title, body, about in SECTIONS)
    notes = "".join("<li>%s</li>" % escape(note) for note in view["notes"])
    reads = [[escape(name), clock(r["read_at"]), clock(r["observed_through"])]
             for name, r in view["repositories"].items()]
    return """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="%s">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Verified throughput and cost · Factory</title>
<style>
%s</style>
</head>
<body>
<a class="skip" href="#main">Skip to content</a>
<header>
<h1>Verified throughput and cost</h1>
<p class="about">%s</p>
<nav aria-label="Sections"><ul>%s</ul></nav>
</header>
<main id="main" tabindex="-1">
<p class="headline">%s</p>
%s
%s
<section aria-labelledby="observed"><h2 id="observed" tabindex="-1">What was observed</h2>
<p class="about">Log records up to %s. Periods are counted up to %s, the oldest GitHub read.
The event log is complete to %s.</p>
%s
<h3>Left out or unresolved</h3>
%s
</section>
</main>
</body>
</html>
""" % (POLICY, (HERE / "style.css").read_text(encoding="utf-8"), escape(view["note"]), links,
       escape(headline(view)), cards(view), sections, clock(view["as_of"]), clock(view["cut"]),
       clock(view["events_through"]),
       table("Observation by repository", ["Repository", "GitHub read", "Regressions watched to"],
             [(None, reads)]),
       '<ul class="notes">%s</ul>' % notes if notes else "<p>Nothing.</p>")


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python3 -m dashboard.delivery.build", description=__doc__)
    parser.add_argument("--settings", type=Path, default=SETTINGS,
                        help="JSON file that names the inputs (default: the synthetic fixture)")
    parser.add_argument("--out", type=Path, default=HERE / ".local",
                        help="folder for index.html (default: dashboard/delivery/.local, ignored by git)")
    args = parser.parse_args(argv)
    try:
        page = render(report.build(report.load(args.settings)))
        args.out.mkdir(parents=True, exist_ok=True)
        (args.out / "index.html").write_text(page, encoding="utf-8")
    except (OSError, ValueError) as error:
        parser.error(str(error))
    print("Open %s" % (args.out / "index.html"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
