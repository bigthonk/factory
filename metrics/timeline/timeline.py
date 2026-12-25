"""Show where each issue spends time between its claim and its acceptance. No external actions."""
import argparse
import json
from pathlib import Path

from metrics.scorecard import scorecard

FIXTURES = Path(__file__).with_name("fixtures")
MINUTE = 60_000
# A wait is time in which the issue needs someone or something else to act.
STAGES = {
    "quota_wait": "wait",
    "inference": "work",
    "local_build": "work",
    "ci_queue": "wait",
    "ci_execution": "work",
    "review": "wait",
    "merge": "wait",
    "human_intervention": "wait",
}
FROM_EVENTS = "(events)"  # Not a valid span id, so it cannot clash with one.
FIELDS = {
    "span": {"id", "issue", "stage", "attempt", "clock", "start_ms", "end_ms"},
    "clock": {"clock", "offset_ms"},
}
REQUIRED = {"span": ("id", "issue", "stage"), "clock": ("clock", "offset_ms")}


def read_spans(rows):
    """Validate span and clock rows. Return unique spans and the offset of each measured clock."""
    spans, offsets = {}, {}
    for number, row in enumerate(rows, 1):
        where = "span row %d: " % number
        if not isinstance(row, dict) or row.get("kind") not in ("span", "clock"):
            raise ValueError(where + "expected an object of kind span or clock")
        kind = row["kind"]
        unknown = set(row) - {"kind"} - FIELDS[kind]
        if unknown:
            raise ValueError(where + "unexpected fields " + ", ".join(sorted(unknown)))
        for field in REQUIRED[kind]:
            if field not in row:
                raise ValueError(where + "missing " + field)
        for field, value in row.items():
            if field.endswith("_ms"):
                if type(value) is not int:
                    raise ValueError(where + field + " must be an integer. Leave it out if unknown")
            elif field == "stage":
                if not isinstance(value, str) or value not in STAGES:
                    raise ValueError(where + "unexpected stage")
            elif not scorecard.is_name(value):
                raise ValueError(where + "expected a plain string " + field)
        if kind == "clock":
            if offsets.setdefault(row["clock"], row["offset_ms"]) != row["offset_ms"]:
                raise ValueError(where + "conflicting offset for one clock")
        elif spans.setdefault(row["id"], row) != row:
            raise ValueError(where + "conflicting span ID")
    return list(spans.values()), offsets


def review_spans(name, row):
    """Review requests and their answers are the only stage that events time at both ends."""
    waits = row["waits"] + [(start, None) for start in row["requests"].values()]
    for start, end in waits:
        span = dict(id=FROM_EVENTS, issue=name, stage="review", start_ms=start * MINUTE)
        if end is not None:
            span["end_ms"] = end * MINUTE
        yield span


def place(span, offsets, window, still_open, stopped):
    """Put a span on the event clock. Return a placed span, or the reason it cannot be used."""
    offset = offsets.get(span["clock"]) if "clock" in span else 0
    if offset is None:
        return "unaligned"
    claim, close = window
    start, end = (span[key] - offset if key in span else None for key in ("start_ms", "end_ms"))
    if start is not None and end is not None and end < start:
        return "reversed"
    # Touching the edge from outside is still outside. An instant on the edge is inside.
    before = end is not None and (end < claim or (end == claim and start != claim))
    after = start is not None and (
        start > close or (start == close and end != close and not still_open))
    if before or after:
        return "outside"
    if start is None:
        return "missing_start"
    running = end is None
    if running and (not still_open or span.get("attempt") in stopped):
        return "missing_end"
    if still_open and (running or end > close):
        running, end = True, close
    return dict(id=span["id"], stage=span["stage"], start=max(start, claim), end=end, running=running)


def critical_path(spans, window, tolerance):
    """Walk back from the close. Each step was held up by the span that ended nearest before it."""
    claim, now = window
    steps = []
    while True:
        # A span still running when the next step began did not hold that step up. The
        # tolerance forgives small clock errors and events rounded to whole minutes.
        # An instant holds nothing up.
        ended = [s for s in spans
                 if s["start"] < min(now, s["end"]) and s["end"] <= now + tolerance]
        if not ended:
            return steps[::-1]
        span = min(ended, key=lambda s: (
            abs(s["end"] - now), s["start"], s["id"] == FROM_EVENTS, s["id"], s["stage"]))
        steps.append(dict(id=span["id"], stage=span["stage"], start_ms=span["start"],
                          end_ms=min(span["end"], now)))
        now = span["start"]


def length(steps):
    return sum(s["end_ms"] - s["start_ms"] for s in steps)


def share(part, whole):
    return round(part / whole, 4) if whole else None


def implied_stages(row, landed, recorded):
    """Stages that events show took place, whether or not a span timed them."""
    stages = {"inference"}
    if row["checks"]:
        stages |= {"ci_queue", "ci_execution"}
    if row["changes"] & set(landed):
        stages.add("merge")
    if row["interventions"]:
        stages.add("human_intervention")
    if row["unmatched_reviews"] and "review" not in recorded:
        stages.add("review")
    return stages


def trace_issue(name, row, card, landed, spans, offsets, as_of, tolerance):
    lost_claim = card["active_time"]["status"] in ("missing", "not_applicable")
    if lost_claim:
        state = "not_claimed" if card["active_time"]["status"] == "not_applicable" else "claim_missing"
        return dict(state=state), [(s, state) for s in spans]
    accepted = card["accepted_minute"]
    claim = min(a["start"] for a in row["attempts"].values() if a["start"] is not None)
    window = claim * MINUTE, (as_of if accepted is None else accepted) * MINUTE
    stopped = {key for key, a in row["attempts"].items() if a["stop"] is not None}

    placed, excluded = [], []
    for span in spans + list(review_spans(name, row)):
        result = place(span, offsets, window, accepted is None, stopped)
        if isinstance(result, str):
            excluded.append((span, result))
        else:
            placed.append(result)
    path = critical_path(placed, window, tolerance)

    # A span outside the window says nothing about time inside it. Any other excluded span
    # means that some of its stage is unaccounted for.
    lost = {span["stage"] for span, reason in excluded if reason != "outside"}
    recorded = {s["stage"] for s in placed if s["id"] != FROM_EVENTS}
    timed = {s["stage"] for s in placed}
    implied = implied_stages(row, landed, recorded)
    if "review" in implied:
        lost.add("review")
    lost |= implied - timed
    stages = {}
    for stage in STAGES:
        own = [s for s in placed if s["stage"] == stage]
        if stage in lost:
            status = "missing"
        elif any(s["running"] for s in own):
            status = "open"
        else:
            status = "observed" if own else "not_recorded"
        stages[stage] = dict(
            status=status,
            elapsed_ms=union(own, window) if own else None,
            critical_ms=length([s for s in path if s["stage"] == stage]),
        )

    elapsed = window[1] - window[0]
    covered = union(placed, window)
    totals = {kind: length([s for s in path if STAGES[s["stage"]] == kind]) for kind in ("wait", "work")}
    return dict(
        state="open" if accepted is None else "accepted",
        claim_ms=window[0],
        close_ms=window[1],
        **breakdown(elapsed, totals["wait"], totals["work"], covered),
        stages=stages,
        critical_path=path,
    ), excluded


def union(spans, window):
    """Wall time inside the window with at least one of these spans running."""
    # Measure from the claim, since covered_minutes expects nonnegative times.
    claim, close = window
    return scorecard.covered_minutes([(s["start"] - claim, min(s["end"], close) - claim) for s in spans])


def breakdown(elapsed, wait, work, covered):
    return dict(
        elapsed_ms=elapsed,
        critical_wait_ms=wait,
        critical_work_ms=work,
        # Recorded, but still running when the next step on the path had already begun.
        ambiguous_ms=covered - wait - work,
        unrecorded_ms=elapsed - covered,
        wait_share=share(wait, elapsed),
        coverage=share(covered, elapsed),
    )


def percentile(values, percent):
    """Nearest rank, so every answer is a value that was observed."""
    return sorted(values)[(len(values) * percent + 99) // 100 - 1] if values else None


def spread(values):
    return dict(p50_ms=percentile(values, 50), p90_ms=percentile(values, 90))


def summarize(issues):
    accepted = [i for i in issues.values() if i["state"] == "accepted"]

    def total(field):
        return sum(i[field] for i in accepted)

    elapsed = total("elapsed_ms")
    stages = {}
    for stage, kind in STAGES.items():
        rows = [i["stages"][stage] for i in accepted]
        counts = {s: sum(r["status"] == s for r in rows) for s in ("observed", "missing", "not_recorded")}
        critical = sum(r["critical_ms"] for r in rows)
        stages[stage] = dict(
            type=kind,
            **spread([r["elapsed_ms"] for r in rows if r["status"] == "observed"]),
            critical_ms=critical,
            critical_share=share(critical, elapsed),
            **counts,
        )
    states = ("accepted", "open", "claim_missing", "not_claimed")
    return dict(
        issues={s: sum(i["state"] == s for i in issues.values()) for s in states},
        claim_to_acceptance=spread([i["elapsed_ms"] for i in accepted]),
        **breakdown(elapsed, total("critical_wait_ms"), total("critical_work_ms"),
                    elapsed - total("unrecorded_ms")),
        stages=stages,
    )


def build(events, span_rows=(), as_of=None, tolerance_ms=MINUTE):
    """Return the timeline. as_of is a minute and closes open issues, by default the last event."""
    if type(tolerance_ms) is not int or tolerance_ms < 0:
        raise ValueError("tolerance must be a nonnegative integer")
    card = scorecard.build(events, as_of)
    rows, _, landed, *_ = scorecard.collect(events)
    spans, offsets = read_spans(span_rows)
    by_issue = {name: [] for name in rows}
    excluded = []
    for span in spans:
        if span["issue"] in rows:
            by_issue[span["issue"]].append(span)
        else:
            excluded.append((span, "no_events"))
    issues = {}
    for name in sorted(rows):
        issues[name], unused = trace_issue(
            name, rows[name], card["issues"][name], landed, by_issue[name], offsets,
            card["as_of_minute"], tolerance_ms)
        excluded += unused
    problems = [dict(id=s["id"], issue=s["issue"], stage=s["stage"], reason=r) for s, r in excluded]
    problems.sort(key=lambda p: (p["issue"], p["id"], p["stage"], p["reason"]))
    return dict(
        as_of_ms=card["as_of_minute"] * MINUTE,
        tolerance_ms=tolerance_ms,
        spans=len(spans),
        summary=summarize(issues),
        issues=issues,
        excluded_spans=problems,
    )


def to_json(result):
    return json.dumps(result, indent=2, sort_keys=True) + "\n"


def minutes(ms):
    if ms is None:
        return "-"
    text = "%.2f" % (ms / MINUTE)
    return text.rstrip("0").rstrip(".")


def percent(value):
    return "-" if value is None else "%.1f%%" % (value * 100)


def label(text):
    return text.replace("_", " ").replace("ci ", "CI ")


def heading(stage):
    text = label(stage)
    return text[0].upper() + text[1:]


def table_or_none(header, rows):
    return scorecard.table(header, rows) if rows else ["None.", ""]


def show_stage(row):
    if row["status"] == "not_recorded":
        return "-"
    if row["elapsed_ms"] is None:
        return "?"
    prefix = ">=" if row["status"] == "missing" else ""
    suffix = " so far" if row["status"] == "open" else ""
    return prefix + minutes(row["elapsed_ms"]) + suffix + " / " + minutes(row["critical_ms"])


def to_markdown(result):
    summary, issues = result["summary"], result["issues"]
    counts, whole = summary["issues"], summary["claim_to_acceptance"]
    traced = {name: i for name, i in issues.items() if "stages" in i}
    lines = [
        "# Stage timeline", "",
        "Observed through minute %s. All times are in minutes. Definitions are in the timeline README."
        % minutes(result["as_of_ms"]), "",
        "Issues accepted: %d. Open: %d. Claim missing: %d. Not claimed: %d."
        % tuple(counts[s] for s in ("accepted", "open", "claim_missing", "not_claimed")), "",
        "## Accepted issues", "",
        "Claim to acceptance: p50 %s, p90 %s." % (minutes(whole["p50_ms"]), minutes(whole["p90_ms"])), "",
        "Of %s minutes in total, critical-path waits took %s (%s) and critical-path work took %s."
        % (minutes(summary["elapsed_ms"]), minutes(summary["critical_wait_ms"]),
           percent(summary["wait_share"]), minutes(summary["critical_work_ms"])),
        "Another %s were recorded but ambiguous, and %s were not recorded. Coverage is %s."
        % (minutes(summary["ambiguous_ms"]), minutes(summary["unrecorded_ms"]),
           percent(summary["coverage"])), "",
    ]
    lines += scorecard.table(
        ["Stage", "Type", "p50", "p90", "On critical path", "Share of elapsed", "Observed", "Missing",
         "Not recorded"],
        [[heading(stage), r["type"], minutes(r["p50_ms"]), minutes(r["p90_ms"]),
          minutes(r["critical_ms"]), percent(r["critical_share"]), r["observed"], r["missing"],
          r["not_recorded"]] for stage, r in summary["stages"].items()],
    )
    lines += ["## Issues", ""]
    lines += scorecard.table(
        ["Issue", "State", "Elapsed", "Critical waits", "Critical work", "Ambiguous", "Unrecorded",
         "Wait share", "Coverage"],
        [["`%s`" % name, label(i["state"])] + (
            [minutes(i[key]) for key in ("elapsed_ms", "critical_wait_ms", "critical_work_ms",
                                         "ambiguous_ms", "unrecorded_ms")]
            + [percent(i["wait_share"]), percent(i["coverage"])] if "stages" in i else ["-"] * 7)
         for name, i in issues.items()],
    )
    lines += ["## Stages by issue", "", "Each cell is elapsed / on the critical path.", ""]
    lines += table_or_none(
        ["Issue"] + [heading(s) for s in STAGES],
        [["`%s`" % name] + [show_stage(i["stages"][s]) for s in STAGES] for name, i in traced.items()],
    )
    waits = [(s["start_ms"] - s["end_ms"], name, s["start_ms"], s, i) for name, i in traced.items()
             for s in i["critical_path"] if STAGES[s["stage"]] == "wait"]
    waits.sort(key=lambda w: w[:3])
    lines += ["## Waits that delayed delivery", "", "Longest first. An open issue is still being delayed.", ""]
    lines += table_or_none(
        ["Issue", "State", "Wait", "Minutes", "From", "To", "Span"],
        [["`%s`" % name, label(i["state"]), label(s["stage"]), minutes(-size), minutes(s["start_ms"]),
          minutes(s["end_ms"]), "`%s`" % s["id"]] for size, name, _, s, i in waits],
    )
    lines += ["## Spans left out", ""]
    lines += table_or_none(
        ["Issue", "Span", "Stage", "Reason"],
        [["`%s`" % p["issue"], "`%s`" % p["id"], label(p["stage"]), label(p["reason"])]
         for p in result["excluded_spans"]],
    )
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("events", nargs="?", type=Path, help="event log (default: the fixture and its spans)")
    parser.add_argument("--spans", type=Path, help="optional span file")
    parser.add_argument("--format", choices=("json", "markdown"), default="markdown")
    parser.add_argument("--as-of", type=int, help="last observed minute (default: the last event)")
    parser.add_argument("--tolerance-ms", type=int, default=MINUTE,
                        help="clock error to forgive on the critical path (default: %(default)s)")
    args = parser.parse_args()
    if args.events is None:
        args.events, args.spans = FIXTURES / "events.jsonl", args.spans or FIXTURES / "spans.jsonl"
    try:
        result = build(scorecard.load(args.events), scorecard.load(args.spans) if args.spans else (),
                       args.as_of, args.tolerance_ms)
    except (OSError, ValueError) as error:
        parser.error(str(error))
    print({"json": to_json, "markdown": to_markdown}[args.format](result), end="")


if __name__ == "__main__":
    main()
