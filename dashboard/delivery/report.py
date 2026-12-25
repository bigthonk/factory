"""Join accepted issues, waits and cost statements by period and repository. No external actions."""
from datetime import datetime
from fractions import Fraction
from pathlib import Path

from metrics.economics.inputs import DAY, money, plain, significant
from metrics.economics.reconcile import load_json, reconcile
from metrics.scorecard import scorecard
from metrics.timeline import timeline
from metrics.usage.usage import read_rows
from metrics.verified import report as verified

# What integrations/github says about an issue.
STATUSES = ("landed", "reopened", "merged_elsewhere", "in_progress", "open",
            "closed_without_landing", "unknown")
NO_MATCH = "the event log does not accept it at the same minute"
WAITS = [stage for stage, kind in timeline.STAGES.items() if kind == "wait"]
FILES = ("outcomes", "log", "events", "spans", "prices")
TOP = {"note", "as_of", "minute_zero", "events_through", "periods", *FILES}
COSTS = ("ledger", "usage", "activity")
PERIOD = {"start", "end", *COSTS}


# Input ----------------------------------------------------------------------------

def seconds(start, end):
    """Whole seconds from one UTC time to another."""
    first, last = (datetime.strptime(stamp, verified.STAMP) for stamp in (start, end))
    return int((last - first).total_seconds())


def is_file(value):
    return isinstance(value, str) and bool(value.strip())


def check(config):
    """Check the settings that this page adds. Each upstream tool checks its own files."""
    if not isinstance(config, dict) or set(config) != TOP:
        raise ValueError("settings need exactly these fields: " + ", ".join(sorted(TOP)))
    if not isinstance(config["note"], str) or not config["note"].strip():
        raise ValueError("note must say where the data comes from")
    for field in ("as_of", "minute_zero", "events_through"):
        if not verified.is_time(config[field]):
            raise ValueError(field + " must be a UTC time such as 2026-01-20T00:00:00Z")
    if not all(is_file(config[field]) for field in FILES):
        raise ValueError("outcomes, log, events, spans and prices must be file names")
    periods = config["periods"]
    if not isinstance(periods, list) or not periods:
        raise ValueError("periods must be a list with at least one period")
    last = config["minute_zero"]
    for number, period in enumerate(periods, 1):
        where = "period %d: " % number
        if not isinstance(period, dict) or set(period) != PERIOD:
            raise ValueError(where + "needs exactly these fields: " + ", ".join(sorted(PERIOD)))
        start, end = period["start"], period["end"]
        if not all(verified.is_time(t) and t.endswith("T00:00:00Z") for t in (start, end)):
            raise ValueError(where + "start and end must be UTC midnights")
        if not last <= start < end:
            raise ValueError(where + "periods must follow minute_zero in order without overlaps")
        names = [period[name] for name in COSTS]
        if names != [None] * len(COSTS) and not all(map(is_file, names)):
            raise ValueError(where + "name all of ledger, usage and activity, or set all to null")
        last = end


def load(path):
    """Read the settings and every file they name. Paths are relative to the settings."""
    config = load_json(path)
    check(config)
    folder = Path(path).parent
    inputs = dict(config, prices=load_json(folder / config["prices"]))
    for name in ("outcomes", "log", "events", "spans"):
        inputs[name] = scorecard.load(folder / config[name])
    inputs["periods"] = [period if period["ledger"] is None else dict(
        period, ledger=load_json(folder / period["ledger"]),
        usage=read_rows(folder / period["usage"]),
        activity=load_json(folder / period["activity"])) for period in config["periods"]]
    return inputs


# Waits ----------------------------------------------------------------------------

def issue_key(name):
    """Split an event log's issue name, such as example/api#1, or return None."""
    repository, mark, number = name.rpartition("#")
    if not mark or not number.isdecimal() or str(int(number)) != number:
        return None
    return repository, int(number)


def matches(row, repository, events, zero):
    """Return the accepted events that could be the acceptance which the verified report counts.

    Events do not say which acceptance had evidence, so pair them with the records of that
    minute in order. This is safe only if both logs agree on that minute and the ones beside it,
    where a badly rounded event would be. Otherwise return every event found there, and None if
    the right one may be missing.
    """
    def minute_of(record):
        return seconds(zero, record["at"]) // 60

    claims = sorted(repository.of("accepted", issue=row["issue"]),
                    key=lambda r: (r["at"], r["recorded_at"], r["id"]))
    reopens = {r["at"] for r in repository.of("reopened", issue=row["issue"])}
    standing = [(repository.judge(r, reopens)[0], r["recorded_at"], r["id"], r) for r in claims]
    chosen = min((s for s in standing if s[0]), key=lambda s: s[:3])[3]
    minute, name = minute_of(chosen), "%s#%d" % (row["repository"], row["issue"])
    records = [r for r in claims if abs(minute_of(r) - minute) <= 1]
    found = [e for e in events if e["issue"] == name and e["kind"] == "accepted"
             and abs(e["minute"] - minute) <= 1]
    same = [r for r in records if minute_of(r) == minute]
    if [e["minute"] for e in found] == [minute_of(r) for r in records] and (
            len(same) == len({r["at"] for r in same})):
        return [found[records.index(chosen)]]
    return found + [None] * (len(found) < len(records))


def trace(row, repository, events, spans, zero, through):
    """Time one issue from its claim to its first verified acceptance, whatever happened later."""
    if through < row["accepted_at"]:
        return dict(problem="the event log is complete only to " + through)
    results = [replay(row, accepted, events, spans, zero) if accepted else dict(problem=NO_MATCH)
               for accepted in matches(row, repository, events, zero)]
    if any(result != results[0] for result in results):
        return dict(problem="its acceptances cannot be matched to their records")
    return results[0]


def replay(row, accepted, events, spans, zero):
    """Time one issue up to the moment when the given accepted event takes effect."""
    name = "%s#%d" % (row["repository"], row["issue"])
    # Its other acceptances are not the verified one, so they must not end the replay.
    events = [e for e in events if e is accepted or (e["issue"], e["kind"]) != (name, "accepted")]
    minute = seconds(zero, row["accepted_at"]) // 60
    # Another issue's landing in this repository can carry this issue's change with it.
    known = [e for e in events if e["minute"] <= minute and (
        e["issue"] == name or
        e["kind"] == "landed" and issue_key(e["issue"])[0] == row["repository"])]
    # Stop at the event that completes the acceptance. The rest of that minute is later work.
    for end in range(1 + sum(e["minute"] < minute for e in known), len(known) + 1):
        card = scorecard.build(known[:end], minute)["issues"].get(name)
        if card and card["accepted_minute"] == minute:
            break
    else:
        return dict(problem=NO_MATCH)
    before, ever = ({e["attempt"] for e in group if e["issue"] == name
                     and e["kind"] == "started" and "attempt" in e}
                    for group in (known[:end], events))
    own = [s for s in spans if s["kind"] == "clock" or
           s["issue"] == name and s.get("attempt") not in ever - before]
    found = timeline.build(known[:end], own, minute)["issues"][name]
    if found["state"] != "accepted":
        return dict(problem="its claim is missing from the event log")
    # With nothing recorded, the timeline's zero says only that no wait was seen.
    blank = found["unrecorded_ms"] == found["elapsed_ms"] and (
        found["elapsed_ms"] or all(s["elapsed_ms"] is None for s in found["stages"].values()))
    return dict(
        problem=None, elapsed_ms=found["elapsed_ms"],
        wait_ms=None if blank else found["critical_wait_ms"],
        # Otherwise a span that is lost or incomplete could move the critical path either way.
        fully_timed=not found["ambiguous_ms"] and not found["unrecorded_ms"] and all(
            stage["status"] != "missing" for stage in found["stages"].values()),
        stages={stage: {key: found["stages"][stage][key] for key in ("status", "elapsed_ms")}
                for stage in WAITS},
        retries=card["retries"]["count"])


def spread(values, rows):
    """Return the median, and the nearest-rank p90, which is a value that occurred."""
    values = [value for value in values if value is not None]
    return dict(issues=len(values), unknown=rows - len(values), median_ms=scorecard.median(values),
                p90_ms=timeline.percentile(values, 90))


def summarize_waits(rows):
    known = [row["waits"] for row in rows if not row["waits"]["problem"]]
    stages = {}
    for stage in WAITS:
        found = [w["stages"][stage] for w in known]
        used = [s for s in found if s["status"] != "not_recorded"]
        # An issue without usable events may have waited here too.
        stages[stage] = spread([s["elapsed_ms"] for s in used if s["status"] == "observed"],
                               len(used) + len(rows) - len(known))
    waited = [w for w in known if w["wait_ms"] is not None]
    return dict(
        elapsed=spread([w["elapsed_ms"] for w in known], len(rows)),
        wait=dict(spread([w["wait_ms"] for w in waited], len(rows)),
                  partly=sum(not w["fully_timed"] for w in waited)),
        stages=stages)


def open_reviews(events, close, zero, repositories):
    """Find review requests with no answer at the close of a period."""
    now = seconds(zero, close)
    # A minute that the close cuts in two may hold events from after it, so leave it out.
    past = [e for e in events if (e["minute"] + 1) * 60 <= now]
    issues = scorecard.collect(past)[0]
    seen = {issue_key(name)[0] for name in issues}
    ages, unmatched = [], 0
    for name, row in issues.items():
        if issue_key(name)[0] in repositories:
            ages += [now - minute * 60 for minute in row["requests"].values()]
            unmatched += row["unmatched_reviews"]
    return dict(open=len(ages), oldest_ms=max(ages) * 1000 if ages else None,
                unmatched=unmatched, without_events=sorted(set(repositories) - seen))


# Cost -----------------------------------------------------------------------------

def owners(events):
    """Map each attempt to its repository, or None if two issues use one name."""
    found = {}
    for event in events:
        if "attempt" in event:
            found.setdefault(event["attempt"], set()).add(issue_key(event["issue"]))
    return {name: min(keys)[0] if len(keys) == 1 else None for name, keys in found.items()}


def add_up(amounts):
    """Add {currency: decimal string} records without mixing currencies."""
    return money((name, Fraction(value)) for amount in amounts for name, value in amount.items())


def read_costs(period, close, prices, owner):
    """Return what one statement knows about all repositories, and about each."""
    def nothing(problem):
        return dict(known=False, problems=[problem], unowned=[])

    if period["ledger"] is None:
        return nothing("there is no cost statement")
    result = reconcile(period["usage"], period["ledger"], period["activity"], prices)
    span = [result["statement"][key] for key in ("start", "end")]
    if span != [period["start"], close]:
        # Its amounts belong to other days, so none of them describe this period.
        return nothing("the statement covers %s to %s and not the observed time" % tuple(span))

    # A bill divided by time that includes a guessed session end has estimated shares.
    guessed = {name for line in result["lines"] for name in line["shares"]
               if Fraction((line["denominator"] or {}).get("estimated", "0"))}

    def part(attempts, billed=None):
        return dict(
            estimated=any(a["attempt"] in guessed for a in attempts),
            billed=add_up(c for a in attempts for c in a["charged"].values())
            if billed is None else billed,
            list_value=add_up(a["list_value"] for a in attempts),
            reports=sum(a["reports"] for a in attempts),
            without_list_value=sum(a["reports_without_list_value"] for a in attempts))

    attempts = result["attempts"]
    groups = {}
    for attempt in attempts:
        groups.setdefault(owner.get(attempt["attempt"]), []).append(attempt)
    unowned = groups.pop(None, [])
    whole = [{line["currency"]: line["amount"]} for line in result["lines"]
             if line["unallocated"]]
    return dict(
        known=True,
        problems=[flag.replace("_", " ") for flag in result["total_charged"]["may_be_incomplete"]],
        flags=[" ".join((f["flag"].replace("_", " "), "for", f["kind"], f["label"]))
               for f in result["flags"]],
        bills=sum(c["bills"] for c in result["charges"].values()),
        bills_missing=sum(c["bills_not_received"] for c in result["charges"].values()),
        unattributed=part(unowned, add_up(whole + [part(unowned)["billed"]])),
        unowned=[a["attempt"] for a in unowned],
        # Dividing a bill does not change the total.
        total=dict(part(attempts, result["total_charged"]["known"]), estimated=False),
        repositories={name: part(group) for name, group in groups.items()})


def rate(accepted, billed, problems):
    """Divide only when the charge is complete, in USD and above zero."""
    problems = list(problems)
    if billed is not None:
        amount = Fraction(billed.get("USD", "0"))
        if set(billed) - {"USD"}:
            problems.append("some charges are not in USD")
        if not problems and not amount:
            problems.append("no USD was charged")
    if problems:
        return dict(per_usd=None, usd_each=None, problems=problems)
    return dict(per_usd=plain(significant(accepted / amount)),
                usd_each=plain(significant(amount / accepted, 2)) if accepted else None,
                problems=[])


def has_unattributed(costs):
    return costs["known"] and any(map(Fraction, costs["unattributed"]["billed"].values()))


def segment_cost(costs, repository, accepted):
    if repository is None:
        part, problems = costs.get("total"), costs["problems"]
    else:
        nothing = dict(billed={}, list_value={}, reports=0, without_list_value=0,
                       estimated=False)
        part = costs["repositories"].get(repository, nothing) if costs["known"] else None
        problems = list(costs["problems"])
        if has_unattributed(costs):
            problems.append("some charges have no known repository")
    return dict(part or dict(billed=None, list_value=None, reports=None, without_list_value=None,
                             estimated=False),
                **rate(accepted, part and part["billed"], problems))


# Report ---------------------------------------------------------------------------

def unexplained(row, repository):
    """List what GitHub shows after the acceptance and no record explains.

    The window lists what falls inside seven days. Later landings are added here.
    """
    number, window = row["issue"], row["window"]
    # As in the verified report, an acceptance with evidence links its pull requests even if it
    # does not stand.
    linked = repository.issues[number]["firm"].union(*(
        r["pulls"] for r in repository.of("accepted", issue=number) if "evidence" in r))
    known = set(row["pulls"]) | {e["pull"] for e in repository.of("follow_up", issue=number)}
    known |= {by for pull in linked for _, _, by in repository.reverts.get(pull, ())}
    words = {"landed": "landed", "unknown": "may have landed"}
    late = []
    for pull in sorted((linked - known) & set(repository.pulls)):
        found = repository.pulls[pull]
        if found["landing"] in words and (
                found["at"] or found["not_before"] or "") >= window["ends_at"]:
            late.append("pull request %d %s after the seven days and is not classified"
                        % (pull, words[found["landing"]]))
    return window["loose_ends"] + late


def segment(rows, observed, repository, reviews, costs):
    total = verified.summarize(rows, [])
    known = [r["waits"]["retries"] for r in rows if not r["waits"]["problem"]]
    kinds = [{r["kind"] for r in row["regressions"]} for row in rows]
    return dict(
        repository=repository, accepted=len(rows),
        per_day=plain(significant(Fraction(len(rows) * DAY, observed))) if observed else None,
        first_check=total["first_check"], windows=total["windows"],
        pending_with_regression=total["pending_with_regression"],
        rework=dict(retried=sum(n > 0 for n in known), retries=sum(known), known=len(known),
                    after=sum(bool(k) for k in kinds),
                    unclear=sum(not row["regressions"] and bool(row["unexplained"])
                                for row in rows),
                    kinds={kind: sum(kind in k for k in kinds) for kind in verified.REGRESSIONS}),
        people=total["interventions"], waits=summarize_waits(rows), reviews=reviews,
        cost=segment_cost(costs, repository, len(rows)))


def build(inputs):
    """Return everything the page shows. The same inputs always give the same result."""
    zero, events = inputs["minute_zero"], inputs["events"]
    outcome = verified.build(inputs["outcomes"], inputs["log"], inputs["as_of"])
    repositories = list(outcome["repositories"])
    # One pass checks both files, including rows that no accepted issue uses.
    whole = timeline.build(events, inputs["spans"])
    events = list({e["id"]: e for e in events}.values())  # Exact repeats, as checked above.
    if not all(issue_key(e["issue"]) for e in events):
        raise ValueError("the event log must name issues like example/api#1")
    named = {issue_key(e["issue"])[0] for e in events} | {
        r["repository"] for r in inputs["log"] if r["recorded_at"] <= outcome["as_of"]}
    if named - set(repositories):
        # Its work would be missing from every total, and nothing would show that.
        raise ValueError("no GitHub outcomes by as_of for " + ", ".join(
            sorted(named - set(repositories))))
    # Nothing after the oldest GitHub read is known for every repository.
    cut = min(r["read_at"] for r in outcome["repositories"].values())
    if any(row["github_status"] not in STATUSES for row in outcome["issues"]):
        raise ValueError("an issue in the GitHub outcomes has no valid status")
    log = [r for r in verified.read_log(inputs["log"]) if r["recorded_at"] <= outcome["as_of"]]
    joined = {name: verified.Repository(name, snapshot, [
        r for r in log if r["repository"] == name]) for name, snapshot in
        verified.latest_snapshots(inputs["outcomes"], outcome["as_of"]).items()}
    issues = [dict(row, period=None, waits=None, unexplained=unexplained(
        row, joined[row["repository"]]) if row["window"] else []) for row in outcome["issues"]]
    owner = owners(events)
    periods, notes = [], []
    for number, given in enumerate(inputs["periods"]):
        start, end = given["start"], given["end"]
        close = max(start, min(end, cut))
        observed = seconds(start, close)
        rows = [r for r in issues if r["accepted_at"] and start <= r["accepted_at"] < close]
        for row in rows:
            row.update(period=number, waits=trace(
                row, joined[row["repository"]], events, inputs["spans"], zero,
                inputs["events_through"]))
        costs = read_costs(given, close, inputs["prices"], owner)
        segments = []
        for repository in [None] + repositories:
            names = repositories if repository is None else [repository]
            reviews = (open_reviews(events, close, zero, names)
                       if observed and close <= inputs["events_through"] else None)
            segments.append(segment([r for r in rows if r["repository"] in names], observed,
                                    repository, reviews, costs))
        periods.append(dict(
            start=start, end=end, close=close, partial=close < end,
            days=plain(significant(Fraction(observed, DAY), 2)),
            whole_days=seconds(start, end) // DAY, segments=segments, costs=costs))
        notes += ["Attempt %s has charges or usage from %s but no single issue in the event log."
                  % (name, start[:10]) for name in costs["unowned"]]
    names = {(r["repository"], r["issue"]) for r in issues}
    for row in issues:
        name = "%s#%d" % (row["repository"], row["issue"])
        if row["accepted_at"] and row["period"] is None:
            notes.append("%s was accepted at %s, which is %s. It is not counted." % (
                name, row["accepted_at"], "after the oldest GitHub read"
                if row["accepted_at"] >= cut else "outside every period"))
        if row["waits"] and row["waits"]["problem"]:
            notes.append("%s has no known waits: %s." % (name, row["waits"]["problem"]))
        notes += ["%s: %s." % (name, text) for text in row["unexplained"]]
    notes += ["The event log names %s, which the GitHub outcomes do not have." % name
              for name in sorted({e["issue"] for e in events}) if issue_key(name) not in names]
    notes += ["Span %s names %s, which has no events." % (s["id"], s["issue"])
              for s in whole["excluded_spans"] if s["reason"] == "no_events"]
    notes += ["Log record %s for %s: %s." % (u["id"], u["repository"], u["reason"])
              for u in outcome["unmatched_records"]]
    return dict(
        note=inputs["note"], as_of=outcome["as_of"], cut=cut,
        events_through=inputs["events_through"], repositories=outcome["repositories"],
        periods=periods, issues=issues, notes=notes)
