"""Reconcile synthetic subscriptions, charges and list values. No external actions."""
import json
import sys
from fractions import Fraction
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:  # so that the documented command works as a script
    sys.path.insert(0, str(ROOT))

from metrics.economics.inputs import (CATEGORIES, DAY, PAYS_FOR, SESSIONS, contains, covers,
                                      duration, length, load_activity, load_ledger, load_rates,
                                      load_scenario, money, number, overlap, places, plain,
                                      rounded, split, touches)
from metrics.economics.render import markdown
from metrics.economics.scenario import project
from metrics.economics.value import read_reports
from metrics.usage.usage import command_line, mapping, parse_json, read_rows

SCHEMA = "economics/0-draft"
FIXTURES = Path(__file__).with_name("fixtures")
STAMP = "%Y-%m-%dT%H:%M:%SZ"


def significant(value):
    """Print a ratio to three significant digits, so that a small one is never zero."""
    digits = 2
    while value and value * 10**digits < 100:
        digits += 1
    return plain(rounded(value, digits))


class Flags:
    """What is missing or uncertain, once each, with the comparison it affects."""

    def __init__(self):
        self.rows = {}

    def add(self, name, kind, label, provider=None, funding=None):
        self.rows[name, kind, label] = provider, funding

    def names(self, provider, funding):
        """Name the flags that weaken one provider's comparison."""
        return {name for (name, _, _), (where, paid) in self.rows.items()
                if where == provider and (paid in (None, funding))}

    def shown(self):
        return [dict(flag=name, kind=kind, label=label) for name, kind, label in sorted(self.rows)]


# Sessions.

class Sessions:
    """Session time by attempt. An attempt's own overlapping sessions count once."""

    def __init__(self, activity, reports, statement, flags):
        self.windows = activity["feeds"].get(SESSIONS, [])
        self.measured, self.all, self.unknown = {}, {}, {}
        self.counts = dict(measured=0, estimated=0, unknown=0)
        for attempt, start, end in sorted(activity["sessions"], key=lambda row: row[:2]):
            kind = "measured"
            if end is None:
                # The last usage seen before the attempt's next session is the earliest
                # possible end, so an estimated session is never too long.
                later = min((other for name, other, _ in activity["sessions"]
                             if name == attempt and other > start), default=statement[1])
                if start >= statement[1] or later <= statement[0]:
                    continue
                times = [when for report in reports if report["attempt"] == attempt
                         for when in report["times"] if start <= when < later]
                kind, end = ("estimated", max(times)) if times else ("unknown", None)
            if end and not (overlap([(start, end)], self.windows)
                            or start == end and contains(self.windows, start, end)):
                continue  # outside the time that this statement measured
            if kind != "measured":
                flags.add(f"{kind}_session", "attempt", attempt)
            self.counts[kind] += 1
            if end is None:
                self.unknown.setdefault(attempt, []).append(start)
                continue
            self.all.setdefault(attempt, []).append((start, end))
            if kind == "measured":
                self.measured.setdefault(attempt, []).append((start, end))

    def seconds(self, attempt, span):
        """Return session seconds within a span, or None when a session has no known end."""
        if any(start < span[1] for start in self.unknown.get(attempt, [])):
            return None
        return length(overlap(overlap(self.all.get(attempt, []), self.windows), [span]))

    def estimated(self, attempts, span):
        """Return how many of those seconds rest on an estimated end."""
        return sum(self.seconds(name, span) - length(overlap(overlap(
            self.measured.get(name, []), self.windows), [span])) for name in attempts)

    def active(self, span):
        return {name for name in {*self.all, *self.unknown} if self.seconds(name, span) != 0}

    def summary(self):
        def attempts(sessions):
            return sum(length(overlap(spans, self.windows)) for spans in sessions.values())

        def clock(sessions):
            return length(overlap([span for spans in sessions.values() for span in spans],
                                  self.windows))
        measured = attempts(self.measured), clock(self.measured)
        # Estimated time is only what measured sessions do not already cover.
        extra = attempts(self.all) - measured[0], clock(self.all) - measured[1]
        return dict(
            measured=dict(sessions=self.counts["measured"],
                          attempt_minutes=number(measured[0] / 60),
                          clock_minutes=number(measured[1] / 60)),
            estimated=dict(sessions=self.counts["estimated"],
                           attempt_minutes=number(extra[0] / 60),
                           clock_minutes=number(extra[1] / 60)),
            unknown_sessions=self.counts["unknown"])


# Matching usage to bills.

def match(reports, bills, flags):
    """Tie each report to the bill that pays for it. Return charges no bill includes."""
    direct = []
    for bill in bills:
        bill.update(reports=[], unclear=False)
        if bill["amount"] is None:
            flags.add("missing_bill", "bill", bill["id"], bill["provider"],
                      PAYS_FOR.get(bill["category"]))
    for report in reports:
        provider, funding = report["provider"], report["funding"]

        def flag(name, funding=funding):
            flags.add(name, "report", " ".join(report["key"]), provider, funding)
            report["uncosted"] |= name in ("missing_bill", "ambiguous_bill", "unknown_funding")
        for name in report["flags"]:
            flag(name)
        # A reported charge shows what paid, even when the usage row does not.
        paid = funding or ("credits" if report["credits"] else "api" if report["billed"] else None)
        # A bill that has not arrived could still be the one that pays.
        near = [bill for bill in bills if bill["provider"] == provider
                and touches(bill["span"], *seen(report))
                and funding in (None, PAYS_FOR[bill["category"]])]
        if funding is None:
            flag("unknown_funding", None)
            for bill in near:
                bill["unclear"] = True
            near = [bill for bill in near if PAYS_FOR[bill["category"]] == paid]
        held = [bill for bill in near if contains([bill["span"]], *seen(report))]
        arrived = [bill for bill in near if bill["amount"] is not None]
        if paid is None:
            continue
        if paid == "allowance":
            # Several plans can run at once, and each is a fixed cost of the same usage.
            for bill in near:
                bill["reports"].append(report)
                bill["unclear"] |= bill not in held
            if not contains([bill["span"] for bill in arrived], *seen(report)):
                flag("missing_bill")
        elif len(near) == len(held) == len(arrived) == 1:
            bill = near[0]
            bill["reports"].append(report)
            if bill["category"] == "credits" and not report["credits"]:
                bill["unclear"] = True
                flag("missing_bill")
        else:
            for bill in near:
                bill["unclear"] = True
            if arrived or len(near) > 1:
                flag("ambiguous_bill")
            elif not report["billed"]:
                flag("missing_bill")
            # An invoice may already include this charge, so add it only when none is near.
            if report["billed"] and not any(bill["category"] == "api" for bill in arrived):
                direct.append(report)
    return direct


def seen(report):
    return report["first"], report["last"]


# Charges.

def charge_line(bill, statement, flags):
    """State what one bill adds to this statement."""
    line = dict(bill=bill["id"], category=bill["category"], provider=bill["provider"],
                currency=bill["currency"], span=overlap([bill["span"]], [statement])[0],
                billed=bill["amount"], amount=bill["amount"], basis="billed", shares={},
                unallocated=None, denominator=None, report_charges=None,
                reports_without_charge=None, difference=None)
    if bill["category"] == "subscription":
        # Round the running total at each edge, so that adjacent statements add up to the bill.
        start, whole = bill["span"][0], length([bill["span"]])
        before, after = (rounded(bill["amount"] * length([(start, edge)]) / whole,
                                 places(bill["amount"])) for edge in line["span"])
        line.update(amount=after - before,
                    basis=f"{duration(length([line['span']]))} of {duration(whole)}")
    if bill["category"] == "credits":
        used = sum((Fraction(report["credits"]["amount"]) for report in bill["reports"]
                    if report["credits"]), Fraction(0))
        if used > bill["size"]:
            raise ValueError("reports use more credits than their purchase holds")
        line.update(amount=rounded(bill["amount"] * used / bill["size"], places(bill["amount"])),
                    basis=f"{plain(used)} of {plain(bill['size'])} credits")
    if bill["category"] in ("overage", "api") and bill["amount"] and not bill["reports"]:
        flags.add("no_usage", "bill", bill["id"], bill["provider"], PAYS_FOR[bill["category"]])
    if bill["category"] == "api":
        charges = [Fraction(report["billed"]["amount"]) for report in bill["reports"]
                   if report["billed"] and report["billed"]["currency"] == bill["currency"]]
        line["reports_without_charge"] = len(bill["reports"]) - len(charges)
        if charges:
            line["report_charges"] = sum(charges)
            difference = bill["amount"] - line["report_charges"]
            # Some charges are enough to contradict an invoice that is smaller than their sum.
            if difference < 0 or not (line["reports_without_charge"] or bill["unclear"]):
                line["difference"] = difference
                if difference:
                    flags.add("bill_difference", "bill", bill["id"], bill["provider"], "api")
    return line


def allocate(line, bill, reports, sessions, feeds, providers):
    """Divide one bill among attempts once, or say why it stays whole."""
    if bill["category"] == "credits":
        weights = {}
        for report in bill["reports"]:
            if report["credits"]:
                weights[report["attempt"]] = (weights.get(report["attempt"], Fraction(0))
                                              + Fraction(report["credits"]["amount"]))
        unit, reason = "credits", None
    else:
        unit = bill["denominator"]
        weights, reason = weigh(line, bill, unit, reports, sessions, feeds, providers)
    total = sum(weights.values()) if reason is None else 0
    if reason is None and not total:
        reason = "no_usage"
    if reason:
        # Credits that nobody is known to have used cost nothing yet.
        line["unallocated"] = reason if line["amount"] else None
        return
    line["denominator"] = dict(unit=unit, total=plain(total))
    if unit == "attempt_minutes":
        line["denominator"].update(
            total=number(total / 60), seconds=plain(total),
            estimated=number(sessions.estimated(weights, line["span"]) / 60))
    line["shares"] = split(line["amount"], weights)


def weigh(line, bill, unit, reports, sessions, feeds, providers):
    """Return each attempt's weight, or the reason that no fair weight exists."""
    span, provider = line["span"], bill["provider"]
    if bill["unclear"]:
        return {}, "unclear_usage"
    # Dividing a bill over part of its usage would overcharge the attempts that were seen.
    needed = {provider} if provider else {SESSIONS} | (
        set(providers) if unit == "list_value" else set())
    needed |= {SESSIONS} if unit == "attempt_minutes" else set()
    if not all(covers(feeds.get(feed, []), span) for feed in needed):
        return {}, "unmeasured_time"
    if not provider:
        reports = [report for report in reports if touches(span, *seen(report))]
    else:
        reports = bill["reports"]
    attempts = {report["attempt"] for report in reports}
    if not provider:
        # Only a snapshot or a session inside the period proves that an attempt was active.
        possible = attempts | sessions.active(span)
        attempts = {report["attempt"] for report in reports
                    if any(span[0] <= when < span[1] for when in report["times"])}
        attempts |= {name for name in possible if sessions.seconds(name, span)}
        if attempts != possible:
            return {}, "unknown_denominator"
    if unit == "attempts":
        return dict.fromkeys(sorted(attempts), Fraction(1)), None
    if unit == "attempt_minutes":
        weights = {attempt: sessions.seconds(attempt, span) for attempt in attempts}
        # Usage without session time would make an attempt look free.
        return weights, None if all(weights.values()) else "unknown_denominator"
    if (any(report["value"] is None or report["stale"] or not contains([span], *seen(report))
            for report in reports) or len({report["currency"] for report in reports}) > 1):
        return {}, "unknown_denominator"
    weights = dict.fromkeys(attempts, Fraction(0))
    for report in reports:
        weights[report["attempt"]] += report["value"]
    return weights, None


def direct_lines(reports, statement):
    """Turn charges that no invoice includes into one line per provider and currency."""
    lines = {}
    for report in reports:
        name, value = report["billed"]["currency"], Fraction(report["billed"]["amount"])
        line = lines.setdefault((report["provider"], name), dict(
            bill=None, category="api", provider=report["provider"], currency=name,
            span=statement, billed=Fraction(0), amount=Fraction(0), basis="billed", shares={},
            unallocated=None, denominator=None, report_charges=None,
            reports_without_charge=None, difference=None))
        line["billed"] += value
        line["amount"] += value
        line["shares"][report["attempt"]] = line["shares"].get(report["attempt"], 0) + value
    return [lines[key] for key in sorted(lines)]


# Comparison.

def compare(provider, funding, reports, lines, flags):
    """Set one provider's charge beside the list value of the usage it paid for."""
    reports = [report for report in reports
               if (report["provider"], report["funding"]) == (provider, funding)]
    lines = [line for line in lines
             if line["provider"] == provider and PAYS_FOR[line["category"]] == funding]
    if not reports and not lines:
        return None
    charge = money((line["currency"], line["amount"]) for line in lines)
    fresh = [report for report in reports if report["value"] is not None and not report["stale"]]
    value = money((report["currency"], report["value"]) for report in fresh)
    reasons = flags.names(provider, funding)
    if not reports:
        reasons.add("no_usage")
    if set(charge) != set(value) or len(charge) > 1:
        reasons.add("different_currencies" if charge and value else "nothing_to_compare")
    elif not any(Fraction(amount) for amount in charge.values()):
        reasons.add("nothing_to_compare")
    ratio = None
    if not reasons:
        ratio = significant(Fraction(*value.values()) / Fraction(*charge.values()))
    return dict(provider=provider, funding=funding, reports=len(reports), charged=charge,
                list_value=value, list_value_at_stale_rates=money(
                    (report["currency"], report["value"]) for report in reports
                    if report["stale"] and report["value"] is not None),
                reports_without_list_value=len(reports) - len(fresh),
                list_value_per_unit_charged=ratio, not_comparable=sorted(reasons))


def reconcile(usage_rows, ledger, activity, prices, scenario=None):
    """Return one statement from parsed input files. All amounts are decimal strings."""
    ledger = load_ledger(ledger)
    statement, bills = ledger["statement"], ledger["bills"]
    activity = load_activity(activity, statement)
    feeds, flags = activity["feeds"], Flags()
    reports = read_reports(usage_rows, load_rates(prices), activity, ledger["max_age"])
    for position, report in enumerate(reports, 1):
        if not contains([statement], *seen(report)):
            raise ValueError(f"usage report {position} is not inside the statement")
        if not contains(feeds.get(report["provider"], []), *seen(report)):
            raise ValueError(f"usage report {position} is outside its provider's measured time")
    providers = sorted({report["provider"] for report in reports}
                       | {bill["provider"] for bill in bills if bill["provider"]}
                       | set(feeds) - {SESSIONS})
    for feed in (*providers, SESSIONS):
        if not covers(feeds.get(feed, []), statement):
            flags.add("unmeasured_time", "feed", feed, feed)
    sessions = Sessions(activity, reports, statement, flags)
    direct = match(reports, bills, flags)
    lines = []
    for bill in sorted(bills, key=lambda bill: (
            CATEGORIES.index(bill["category"]), bill["provider"] or "", bill["span"], bill["id"])):
        if bill["amount"] is not None:
            line = charge_line(bill, statement, flags)
            allocate(line, bill, reports, sessions, feeds, providers)
            lines.append(line)
    lines += direct_lines(direct, statement)
    gaps = {}
    for category in ("compute", "ci"):
        spans = [bill["span"] for bill in bills if bill["category"] == category]
        gaps[category] = length([statement]) - length(spans)
        if gaps[category]:
            flags.add("missing_bill", "category", category)

    charges = {}
    for category in CATEGORIES:
        found = [line for line in lines if line["category"] == category]
        charges[category] = dict(
            known=money((line["currency"], line["amount"]) for line in found),
            bills=sum(line["bill"] is not None for line in found),
            bills_not_received=sum(bill["amount"] is None and bill["category"] == category
                                   for bill in bills),
            allocated=money((line["currency"], sum(line["shares"].values(), Fraction(0)))
                            for line in found))
        if category in gaps:
            charges[category]["time_without_a_bill"] = duration(gaps[category])
    attempts = {report["attempt"] for report in reports} | set(sessions.all) | set(
        sessions.unknown)
    affects_total = {"missing_bill", "ambiguous_bill", "unknown_funding", "unmeasured_time"}
    result = dict(
        schema=SCHEMA,
        statement=dict(start=statement[0].strftime(STAMP), end=statement[1].strftime(STAMP),
                       days=number(length([statement]) / DAY)),
        charges=charges,
        total_charged=dict(
            known=money((line["currency"], line["amount"]) for line in lines),
            may_be_incomplete=sorted({name for name, kind, label in flags.rows
                                      if name in affects_total
                                      and (kind, label) != ("feed", SESSIONS)})),
        lines=[show_line(line) for line in lines],
        attempts=[show_attempt(name, reports, lines) for name in sorted(attempts)],
        comparisons=[row for provider in providers
                     for funding in ("allowance", "credits", "api", None)
                     for row in [compare(provider, funding, reports, lines, flags)] if row],
        windows=dict(
            feeds=[dict(feed=feed, measured=duration(length(feeds.get(feed, []))),
                        unmeasured=duration(length([statement]) - length(feeds.get(feed, []))))
                   for feed in (*providers, SESSIONS)],
            sessions=sessions.summary()),
        flags=flags.shown())
    if scenario is not None:
        result["scenario"] = project(load_scenario(scenario), bills, lines, direct, reports,
                                     feeds, result["total_charged"]["may_be_incomplete"])
    return result


def show_line(line):
    shown = {name: line[name] for name in ("bill", "category", "provider", "currency", "basis",
                                           "denominator", "reports_without_charge")}
    for name in ("billed", "amount", "report_charges", "difference"):
        shown[name] = None if line[name] is None else plain(line[name])
    shown.update(shares={name: plain(share) for name, share in line["shares"].items()},
                 unallocated=line["unallocated"])
    return shown


def show_attempt(name, reports, lines):
    own = [report for report in reports if report["attempt"] == name]
    fresh = [report for report in own if report["value"] is not None and not report["stale"]]
    return dict(
        attempt=name,
        charged={category: found for category in CATEGORIES for found in [money(
            (line["currency"], line["shares"][name]) for line in lines
            if line["category"] == category and name in line["shares"])] if found},
        list_value=money((report["currency"], report["value"]) for report in fresh),
        reports=len(own), reports_without_list_value=len(own) - len(fresh))


def load_json(path):
    return mapping(parse_json(Path(path).read_bytes()), "file")


def main():
    parser = command_line(__doc__)
    parser.add_argument("--usage", default=FIXTURES / "usage.jsonl")
    for name in ("ledger", "activity", "prices", "scenario"):
        parser.add_argument(f"--{name}", default=FIXTURES / f"{name}.json")
    parser.add_argument("--format", choices=("markdown", "json"), default="markdown")
    args = parser.parse_args()
    try:
        result = reconcile(read_rows(args.usage), *(load_json(getattr(args, name)) for name in (
            "ledger", "activity", "prices", "scenario")))
    except OSError:
        sys.exit("error: cannot read an input file")
    except ValueError as error:
        sys.exit(f"error: {error}")
    print(json.dumps(result, indent=2) if args.format == "json" else markdown(result))


if __name__ == "__main__":
    main()
