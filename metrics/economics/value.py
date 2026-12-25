"""Value #7 usage reports at dated list prices. A list value is never spend."""
from decimal import Decimal
from fractions import Fraction

from metrics.usage.usage import (CLIENTS, RATES, TOKENS, estimate, find_price, normalize, parse)


def segments(snapshots):
    """Cut ordered snapshots wherever a cumulative counter falls."""
    parts, known = [[]], {}
    for row in snapshots:
        raw = row["raw"]
        if any(value is not None and value < known.get(name, 0) for name, value in raw.items()):
            parts.append([])
            known = {}
        parts[-1].append(row)
        # A partial Claude output count is a placeholder, so a lower final one is no reset.
        known.update({name: value for name, value in raw.items() if value is not None and not (
            name == "output_tokens" and row["client"] == "claude-messages"
            and row["state"] == "partial")})
    return parts


def read_reports(rows, rates, activity, max_age):
    """Return one record per usage report, with its times, list value and flags."""
    histories, charged = {}, {}
    for number, row in enumerate(rows, 1):
        try:
            parsed = parse(row)
            key = parsed["provider"], parsed["report"]
            if parsed["kind"] == "charge":
                charged[key] = "credits" if parsed["unit"] == "credits" else "api"
            elif histories.setdefault(key, {}).setdefault(
                    parsed["sequence"], (parsed, number))[0] != parsed:
                raise ValueError("conflicting usage for a report and sequence")
        except ValueError as error:
            raise ValueError(f"row {number}: {error}") from None
    if activity["single"] - set(histories):
        raise ValueError("single_requests names a report without usage")
    rows, resets, times = list(rows), set(), {}
    for position, (key, history) in enumerate(histories.items(), 1):
        ordered = [history[sequence] for sequence in sorted(history)]
        times[key] = [parsed["observed_at"] for parsed, _ in ordered]
        parts = segments([parsed for parsed, _ in ordered])
        if len(parts) == 1:
            continue
        resets.add(key)
        if (len({(parsed["attempt"], parsed["client"]) for parsed, _ in ordered}) > 1
                or times[key] != sorted(times[key])):
            raise ValueError(f"usage report {position}: attempt, client or time order changes")
        # Check each stretch by itself. Only the last one stays, to carry its charge.
        done = 0
        for part in parts[:-1]:
            stretch = ordered[done:done + len(part)]
            normalize([rows[number - 1] for _, number in stretch])
            done += len(part)
        # Funding that changed anywhere in the report is unknown for all of it.
        funding = {parsed["funding"] for parsed, _ in ordered} - {None}
        if key in charged and funding and charged[key] not in funding:
            raise ValueError(f"usage report {position}: charge does not match its funding")
        settled = funding.pop() if len(funding) == 1 else None
        last = dict(rows[ordered[-1][1] - 1], funding=settled)
        dropped = {parsed["sequence"] for parsed, _ in ordered[:done]}
        for index, row in enumerate(rows):
            if row["kind"] == "usage":
                parsed = parse(row)
                if (parsed["provider"], parsed["report"]) == key:
                    # An earlier row becomes a repeat, so that row numbers stay right.
                    rows[index] = last if parsed["sequence"] in dropped else dict(
                        row, funding=settled)
    reports = []
    for record in normalize(rows):
        key = record["provider"], record["report"]
        report = dict(key=key, provider=key[0], attempt=record["attempt"],
                      funding=record["funding"], first=times[key][0], last=times[key][-1],
                      times=times[key], value=None, currency=None, stale=False, flags=set(),
                      uncosted=False,
                      billed=record["billed"], credits=record["credits"])
        rate = rate_at(rates, record, report["last"])
        if rate and report["last"] - rate["checked"] > max_age:
            report["stale"] = True
            report["flags"].add("stale_rate")
        if key in resets:
            report["flags"].add("counter_reset")
            if key not in charged:
                report["billed"] = None  # a cost counter that restarted is not a full bill
        elif record["state"] == "partial":
            report["flags"].add("partial")
        else:
            first = rate_at(rates, record, report["first"])
            flag, cost = price(record, rate, first, key in activity["single"])
            if flag:
                report["flags"].add(flag)
            else:
                report.update(value=Fraction(cost), currency=rate["price"]["currency"])
        reports.append(report)
    return reports


def rate_at(rates, record, when):
    found = find_price([rate["price"] for rate in rates], record["provider"], record["model"], when)
    return next((rate for rate in rates if rate["price"] is found), None)


def price(record, rate, first, single):
    """Return a flag that stops pricing, or None and the cost of one complete report."""
    if not rate:
        return "no_rate", None
    if rate is not first:
        return "rate_change", None
    tokens, chosen = record["tokens"], rate["price"]["rates"]
    if rate["tiers"]:
        if tokens["input"] is None:
            return "unknown_split", None
        if tokens["input"] > rate["tiers"][0][0]:
            # A counter over many requests does not show how large each one was.
            if not single:
                return "unknown_tier", None
            chosen = [level for above, level in rate["tiers"] if tokens["input"] > above][-1]
    absent = set(TOKENS) - set(CLIENTS[record["client"]]["tokens"])
    cost = estimate(tokens, chosen, absent)
    if cost is None:
        # Fill in absent rates. If the counts still do not settle, the split is unknown.
        filled = {name: Decimal(0) for name in RATES if name in chosen or name not in absent}
        unsettled = estimate(tokens, filled, absent) is None
        return "unknown_split" if unsettled else "no_rate", None
    return None, cost
