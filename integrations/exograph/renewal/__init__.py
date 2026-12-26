"""Advisory coverage for one preflight reader scope. No secret or file inputs."""
from providers.memory.settings import MAX_SECRET_SECONDS, MIN_SECRET_SECONDS


def _seconds(value):
    return type(value) is int and 0 <= value < 2**53


def _require(condition):
    if not condition:
        raise ValueError("invalid renewal snapshot")


def _inventory(snapshot, now):
    _require(type(snapshot) is dict and set(snapshot) == {"skew", "credentials", "receipts"})
    _require(snapshot["skew"] is None or _seconds(snapshot["skew"]))
    _require(type(snapshot["credentials"]) is list and type(snapshot["receipts"]) is list)
    history = {}
    for row in snapshot["credentials"]:
        _require(type(row) is dict and set(row) == {"id", "starts", "expires", "revoked"})
        _require(_seconds(row["id"]) and row["id"] not in history)
        _require(_seconds(row["starts"]) and _seconds(row["expires"])
                 and row["starts"] < row["expires"])
        _require(row["revoked"] is None or _seconds(row["revoked"]))
        history[row["id"]] = []
    for event in snapshot["receipts"]:
        _require(type(event) is dict and set(event) == {"id", "at", "result", "expires"})
        _require(_seconds(event["id"]) and event["id"] in history)
        _require(_seconds(event["at"]) and event["at"] <= now)
        _require(event["result"] in ("issued", "cached", "refused", "unavailable"))
        if event["result"] == "issued":
            _require(_seconds(event["expires"]))
        else:
            _require(event["expires"] is None)
        history[event["id"]].append(event)
    return history


def _window(row, events, now, skew, max_age):
    """Return a reason and the guaranteed half-open window, if known."""
    start = row["starts"]
    end = row["expires"] - MIN_SECRET_SECONDS
    reason = "expiry"
    if row["revoked"] is not None and row["revoked"] <= end:
        end, reason = row["revoked"], "revocation"
    if end + skew <= now:
        return reason, None
    if not events:
        return "missing_receipt", None
    newest = max(e["at"] for e in events)
    latest = [e for e in events if e["at"] == newest]
    if len(latest) != 1:
        return "ambiguous_receipt", None
    if newest + max_age <= now:
        return "stale_receipt", None
    event = latest[0]
    if event["result"] != "issued":
        return event["result"], None

    # The broker checks the actual grant lifetime, independently of the
    # lifecycle ceiling. An early refresh can be too long-lived to use yet.
    start = max(start, event["expires"] - MAX_SECRET_SECONDS)
    if event["expires"] < row["expires"] and event["expires"] - MIN_SECRET_SECONDS < end:
        end, reason = event["expires"] - MIN_SECRET_SECONDS, "early_expiry"
    if end + skew <= now or end <= start:
        return reason, None
    if end - skew <= now:
        return "skew_uncertain", None
    # Receipt time and age use the launcher's own clock.
    start = max(newest, start + skew)
    end -= skew
    if newest + max_age < end:
        end, reason = newest + max_age, "receipt_age"
    if start >= end:
        return "no_verified_window", None
    return reason, (start, end)


def report(snapshot, *, now, leads=(900, 300), max_age=3600):
    """Project confirmed coverage from a sanitized, single-scope inventory."""
    _require(_seconds(now) and _seconds(max_age) and max_age > 0)
    _require(type(leads) in (tuple, list) and leads and all(map(_seconds, leads)))
    history = _inventory(snapshot, now)
    output = dict(role="reader_custodian", state="unknown", loss_at=None,
                  remaining=None, warnings=[], readers=[])
    skew = snapshot["skew"]
    if skew is None or not history:
        output["reason"] = "unknown_skew" if skew is None else "missing_inventory"
        return output

    windows = []
    uncertain = False
    for index, row in enumerate(snapshot["credentials"], 1):
        reason, window = _window(row, history[row["id"]], now, skew, max_age)
        if window:
            windows.append(window)
            # The earliest possible activation is one skew bound before
            # nominal, the guaranteed activation one bound after it.
            if window[0] - 2 * skew <= now < window[0]:
                uncertain = True
        elif reason not in ("expiry", "early_expiry", "revocation", "refused"):
            uncertain = True
        output["readers"].append(dict(reader=index, reason=reason,
                                      start=window[0] if window else None,
                                      end=window[1] if window else None))

    # Only an unbroken chain from now counts. A later grant cannot fill a gap.
    through = now
    for start, end in sorted(windows):
        if start > through:
            break
        through = max(through, end)
    if through == now and uncertain:
        output["reason"] = "unverified"
        return output
    remaining = through - now
    warnings = sorted({lead for lead in leads if remaining <= lead}, reverse=True)
    state = "uncovered" if not remaining else "warning" if warnings else "covered"
    output.update(state=state, loss_at=through, remaining=remaining, warnings=warnings)
    return output
