"""Turn a factory event file into what an operator needs to see.

The starter replay stops at the first event it cannot place. A dashboard has to
keep going and say what it left out, so every problem here becomes a note.
"""
import json

KINDS = ("started", "passed", "review", "landed", "deferred")
LANES = ("adjudication", "deferred", "active", "completed", "unseen")
DEFAULT_LIMIT = 5
DEFAULT_STALE_AFTER = 15


def usable_text(value):
    """True for text that can be shown safely: not blank, no control characters."""
    return isinstance(value, str) and value.isprintable() and bool(value.strip())


def usable_name(value):
    """True for text whose spacing survives HTML, so different names look different."""
    return usable_text(value) and value == " ".join(value.split())


def _reason(event):
    """Describe a deferral's reason on one line, without hiding one that cannot be shown."""
    value = event.get("reason")
    if value is None or value == "":
        return "none recorded"
    text = " ".join(value.split()) if isinstance(value, str) else ""
    return text if usable_text(text) else "recorded, but not readable text"


class RepeatedField(ValueError):
    pass


def _unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise RepeatedField
    return fields


def _reject_constant(name):
    raise ValueError(name)


def _parse(raw):
    """Return (event, None) or (whatever was readable, reason)."""
    try:
        event = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_fields,
                           parse_constant=_reject_constant)
    except RepeatedField:
        return {}, "names the same field twice"
    except (ValueError, RecursionError):
        return {}, "not a complete JSON object"
    if not isinstance(event, dict):
        return {}, "not a complete JSON object"
    for field in ("id", "issue"):
        if not usable_name(event.get(field)):
            return event, f"{field} is missing, unreadable or has extra spaces"
    if type(event.get("minute")) is not int or event["minute"] < 0:
        return event, "minute is missing or is not a whole number from 0"
    if not isinstance(event.get("kind"), str) or event["kind"] not in KINDS:
        return event, "kind is missing or not recognized"
    return event, None


def read_events(data):
    """Read JSON Lines bytes. Keep file order and account for every line."""
    accepted, by_id, set_aside = [], {}, []
    lines = repeats = 0
    latest = None
    for number, raw in enumerate(data.split(b"\n"), 1):
        if not raw.strip():
            continue
        lines += 1
        event, reason = _parse(raw)
        if reason:
            issue = event.get("issue")
            set_aside.append(dict(line=number, reason=reason,
                                  issues=[issue] if usable_name(issue) else []))
            continue
        content = json.dumps(event, sort_keys=True)
        first = by_id.get(event["id"])
        if first:
            if content == first["content"]:
                first["repeated_on"].append(number)
                repeats += 1
            else:
                set_aside.append(dict(
                    line=number, issues=list(dict.fromkeys([first["issue"], event["issue"]])),
                    reason=f"reuses the id of line {first['line']} with different content"))
            continue
        entry = dict(event, line=number, content=content, repeated_on=[], notes=[], late=False)
        if latest is not None and event["minute"] < latest:
            entry["late"] = True
            entry["notes"].append(
                f"Out of order: it follows an event from minute {latest} in the file, "
                "so it probably arrived late")
        latest = event["minute"] if latest is None else max(latest, event["minute"])
        by_id[event["id"]] = entry
        accepted.append(entry)
    return dict(lines=lines, accepted=accepted, repeats=repeats, set_aside=set_aside,
                latest=latest)


def _since(as_of, minute):
    """Minutes elapsed, or None when the clock cannot say."""
    if as_of is None or minute is None or as_of < minute:
        return None
    return as_of - minute


def _fold(name, events, limit, as_of, stale_after):
    """Work out one issue's position from its events in minute order."""
    start = landed = deferred_since = reason = last = None
    start_is_first = True
    passes, reviews, notes = [], [], []
    for event in events:
        minute, kind = event["minute"], event["kind"]
        if kind == "deferred":
            event["notes"].append(f"Reason: {_reason(event)}")
        if landed is not None:
            event["notes"].append("Does not change the state: it comes after the issue landed")
            notes.append(f"A {kind} event at minute {minute} comes after landing. "
                         "It is shown but does not reopen the issue.")
            continue
        last = minute
        if kind == "started":
            if start is None:
                start = minute
                start_is_first = not (passes or reviews)
            elif deferred_since is None:
                notes.append(f"A second start at minute {minute} has no deferral before it. "
                             "Events do not name attempts, so both starts share one history.")
            deferred_since = reason = None
        elif kind == "deferred":
            if deferred_since is None:
                deferred_since = minute
            reason = _reason(event)
        else:
            if deferred_since is not None:
                notes.append(f"A {kind} event at minute {minute} arrived while the issue was "
                             "deferred. A start event may be missing.")
            if kind == "passed":
                passes.append(minute)
            elif kind == "review":
                reviews.append(minute)
            else:
                landed = minute

    at_limit = len(reviews) >= limit
    if landed is not None:
        lane, since = "completed", landed
    elif at_limit:
        lane, since = "adjudication", reviews[limit - 1]
        if deferred_since is not None:
            notes.append(f"Also deferred since minute {deferred_since}. "
                         "The decision is still pending.")
    elif deferred_since is not None:
        lane, since = "deferred", deferred_since
    else:
        lane, since = "active", last

    quiet = _since(as_of, last)
    known_start = start is not None and start_is_first
    issue = dict(name=name, lane=lane, since=since, wait=_since(as_of, since), last=last,
                 reviews=len(reviews), limit=limit, reason=reason, notes=notes, events=events,
                 elapsed=landed - start if landed is not None and known_start else None)
    issue["evidence"] = _evidence(lane, start, start_is_first, passes, reviews, landed,
                                  at_limit, quiet, stale_after)
    return issue


def _evidence(lane, start, start_is_first, passes, reviews, landed, at_limit, quiet, stale_after):
    """Explain each expected piece of evidence as (name, status, explanation)."""
    def awaited(what):
        if lane == "deferred":
            return "not yet", "The issue is deferred, so nothing is due."
        if quiet is None:
            return "unknown", (f"No {what} yet. Without a usable as-of minute this page "
                               "cannot say whether it is overdue.")
        if quiet > stale_after:
            return "delayed", (f"No {what}, and nothing else for {quiet} min (threshold "
                               f"{stale_after}). The worker may be busy or stopped, or its "
                               "events may not have been delivered.")
        return "waiting", f"No {what} yet. The last event was {quiet} min ago."

    rows = []
    if start is None and not (passes or reviews or landed is not None):
        rows.append(("Start", "not yet", "Deferred before any attempt started."))
    elif start is None:
        rows.append(("Start", "missing", "Later work is recorded but its start is not. "
                                         "Time since start is unknown."))
    elif not start_is_first:
        rows.append(("Start", "missing", f"The first recorded start is at minute {start}, "
                                         "after other work. An earlier start may be missing."))
    else:
        rows.append(("Start", "observed", f"Minute {start}."))

    if passes:
        rows.append(("Passing checks", "observed", f"Minute {passes[-1]}. A pass is evidence, "
                                                   "not permission to land."))
    elif reviews or landed is not None:
        rows.append(("Passing checks", "missing", "The issue moved on without a recorded pass. "
                                                  "The checks may not have run, or their event "
                                                  "was lost."))
    else:
        rows.append(("Passing checks", *awaited("passing check")))

    if reviews:
        rows.append(("Review", "observed", f"{len(reviews)} recorded, the latest at minute "
                                           f"{reviews[-1]}."))
    elif landed is not None:
        rows.append(("Review", "missing", "None recorded before landing. The events cannot show "
                                          "whether a review took place."))
    elif passes:
        rows.append(("Review", *awaited("review")))
    else:
        rows.append(("Review", "not yet", "Follows passing checks."))

    if at_limit and landed is None:
        rows.append(("Decision", "waiting", "The review limit is reached. An independent "
                                            "adjudicator needs to decide."))
    elif at_limit:
        rows.append(("Decision", "missing", "The issue landed after reaching its review limit. "
                                            "The event format cannot record who decided."))

    if landed is not None:
        rows.append(("Landing", "observed", f"Minute {landed}."))
    elif at_limit:
        rows.append(("Landing", "not yet", "Follows the decision."))
    elif reviews:
        rows.append(("Landing", *awaited("landing or further review")))
    else:
        rows.append(("Landing", "not yet", "Follows review."))
    return rows


def _unseen(name, expected):
    if expected:
        text = "This issue is on the expected list, but no usable event names it."
    else:
        text = "Every record that names this issue was set aside."
    return dict(name=name, lane="unseen", since=None, wait=None, last=None, reviews=0,
                limit=None, reason=None, notes=[], events=[], elapsed=None,
                evidence=[("Any event", "missing", text + " Its state is unknown.")])


def _flags(issue):
    flags = []
    statuses = [status for _, status, _ in issue["evidence"]]
    for status in ("missing", "delayed", "unknown"):
        if status in statuses:
            flags.append(status)
    if any(event["late"] for event in issue["events"]):
        flags.append("late")
    if issue["set_aside"]:
        flags.append("set aside")
    return flags


def build_view(data, limit=DEFAULT_LIMIT, as_of=None, expected=None,
               stale_after=DEFAULT_STALE_AFTER):
    """Summarize event bytes. `as_of` and `expected` may be None, meaning unknown."""
    if limit < 1 or stale_after < 0 or (as_of is not None and as_of < 0):
        raise ValueError("limit must be positive; times must not be negative")
    if expected is not None:
        expected = list(dict.fromkeys(expected))
        if not all(map(usable_name, expected)):
            raise ValueError("expected issues must be readable, without extra spaces")
    reading = read_events(data)

    grouped = {}
    for event in reading["accepted"]:
        grouped.setdefault(event["issue"], []).append(event)
    # Sorting is stable, so file order still breaks ties within a minute.
    issues = [_fold(name, sorted(events, key=lambda event: event["minute"]),
                    limit, as_of, stale_after) for name, events in grouped.items()]
    named = list(expected or []) + [name for row in reading["set_aside"] for name in row["issues"]]
    issues += [_unseen(name, name in (expected or [])) for name in dict.fromkeys(named)
               if name not in grouped]
    for issue in issues:
        issue["set_aside"] = [row for row in reading["set_aside"] if issue["name"] in row["issues"]]
        issue["flags"] = _flags(issue)
        if expected is not None and issue["name"] not in expected:
            issue["notes"].append("Not on the expected list, so coverage does not count it.")

    lanes = {lane: [issue for issue in issues if issue["lane"] == lane] for lane in LANES}
    for lane, rows in lanes.items():
        # Longest waiting first. Completed work reads better newest first.
        rows.sort(key=lambda row: row["name"])
        if lane != "unseen":
            rows.sort(key=lambda row: row["since"], reverse=lane == "completed")

    age, latest = _since(as_of, reading["latest"]), reading["latest"]
    if latest is None:
        freshness = "no events"
    elif as_of is None:
        freshness = "no clock"
    elif age is None:
        freshness = "clock behind"
    else:
        freshness = "stale" if age > stale_after else "current"
    return dict(
        lanes=lanes, lines=reading["lines"], used=len(reading["accepted"]),
        repeats=reading["repeats"], set_aside=reading["set_aside"], latest=latest, as_of=as_of,
        age=age, freshness=freshness, stale_after=stale_after, limit=limit,
        expected=None if expected is None else len(expected),
        seen=None if expected is None else sum(name in grouped for name in expected))
