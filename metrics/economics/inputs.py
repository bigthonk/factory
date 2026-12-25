"""Check the ledger, activity, rate and scenario files. No external actions."""
import re
from datetime import timedelta
from decimal import Decimal, localcontext
from fractions import Fraction

from metrics.usage.usage import (CLIENTS, amount, instant, load_prices, mapping, show, text,
                                 whole)

PROVIDERS = {client["provider"] for client in CLIENTS.values()}
# Which kind of usage each provider bill pays for. Compute and CI have no provider.
PAYS_FOR = {"subscription": "allowance", "credits": "credits", "overage": "credits",
            "api": "api"}
CATEGORIES = (*PAYS_FOR, "compute", "ci")
DENOMINATORS = ("attempt_minutes", "attempts", "list_value")
SESSIONS = "sessions"
DAY = 86400


# Exact amounts. Fractions keep every step exact until a stated rounding.

def rounded(value, digits):
    return Fraction(round(value * 10**digits), 10**digits)


def places(value):
    """Count the decimal places of an amount, and use at least six."""
    digits = 6
    while (value * 10**digits).denominator != 1:
        digits += 1
    return digits


def significant(value, digits=0):
    """Round to some places, or to more when three significant digits need them."""
    while value and abs(value) * 10**digits < 100:
        digits += 1
    return rounded(value, digits)


def plain(value):
    """Print an exact decimal value."""
    with localcontext() as context:
        context.prec = 60
        return show(Decimal(value.numerator) / Decimal(value.denominator))


def money(pairs):
    """Add (currency, amount) pairs without mixing currencies."""
    sums = {}
    for name, value in pairs:
        sums[name] = sums.get(name, Fraction(0)) + value
    return {name: plain(sums[name]) for name in sorted(sums)}


def number(value):
    """Print a measure, such as minutes or days, to two places."""
    return plain(rounded(value, 2))


def duration(seconds):
    """Print a time exactly, in days when two places are enough."""
    days = Fraction(seconds) / DAY
    return f"{number(days)} days" if rounded(days, 2) == days else f"{plain(seconds)} seconds"


def split(total, weights):
    """Divide a total by weight so that the shares add up to it exactly."""
    digits = places(total)
    units, whole_weight = int(total * 10**digits), sum(weights.values())
    exact = {name: units * weight / whole_weight for name, weight in weights.items()}
    shares = {name: int(value) for name, value in exact.items()}
    by_remainder = sorted(exact, key=lambda name: (shares[name] - exact[name], name))
    for name in by_remainder[:units - sum(shares.values())]:
        shares[name] += 1
    return {name: Fraction(shares[name], 10**digits) for name in sorted(shares)}


# Time spans are (start, end) pairs that include their start and exclude their end.

def union(spans):
    merged = []
    for start, end in sorted(spans):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        elif start < end:
            merged.append((start, end))
    return merged


def overlap(some, others):
    return union((max(a, c), min(b, d)) for a, b in some for c, d in others
                 if max(a, c) < min(b, d))


def without(spans, holes):
    for start, end in union(holes):
        spans = [piece for a, b in spans for piece in ((a, min(b, start)), (max(a, end), b))
                 if piece[0] < piece[1]]
    return union(spans)


def length(spans):
    return Fraction(sum(int((end - start).total_seconds()) for start, end in union(spans)))


def covers(spans, span):
    return any(start <= span[0] and span[1] <= end for start, end in union(spans))


def contains(spans, first, last):
    """Say whether one unbroken stretch holds both observations."""
    return any(start <= first and last < end for start, end in union(spans))


def touches(span, first, last):
    return span[0] <= last and first < span[1]


# Files.

def rows_of(data, name):
    rows = mapping(data, "file").get(name)
    if type(rows) is not list:
        raise ValueError(f"{name} must be a list")
    return rows


def each(data, name, load):
    """Load every row, naming the position of a bad one."""
    loaded = []
    for number, row in enumerate(rows_of(data, name), 1):
        try:
            loaded.append(load(mapping(row, "row")))
        except ValueError as error:
            raise ValueError(f"{name} {number}: {error}") from None
    return loaded


def choice(row, name, allowed):
    if type(row.get(name)) is not str or row[name] not in allowed:
        raise ValueError(f"{name} is missing or not supported")
    return row[name]


def currency(row):
    if type(row.get("currency")) is not str or not re.fullmatch("[A-Z]{3}", row["currency"]):
        raise ValueError("currency must be three capital letters")
    return row["currency"]


def period(row):
    span = instant(row, "start"), instant(row, "end")
    if span[1] <= span[0]:
        raise ValueError("end must follow start")
    return span


def load_bill(row):
    category = choice(row, "category", CATEGORIES)
    if "amount" not in row:
        raise ValueError("amount is required, and null means the bill has not arrived")
    if category not in PAYS_FOR and row.get("provider") is not None:
        raise ValueError("compute and ci take no provider")
    value = amount(row, "amount", False)
    bill = dict(id=text(row, "id"), category=category, span=period(row), currency=currency(row),
                provider=choice(row, "provider", PROVIDERS) if category in PAYS_FOR else None,
                amount=None if value is None else Fraction(value),
                source=text(row, "source", value is not None), denominator=None, size=None,
                used_before=None)
    if category == "credits":
        bill["size"] = Fraction(amount(row, "credits"))
        if not bill["size"]:
            raise ValueError("credits must be positive")
        if "credits_used_before" not in row:
            raise ValueError("credits_used_before is required, and null means it is not known")
        opening = amount(row, "credits_used_before", False)
        bill["used_before"] = None if opening is None else Fraction(opening)
    else:
        bill["denominator"] = choice(row, "denominator", DENOMINATORS)
    return bill


def load_ledger(data):
    statement = period(mapping(mapping(data, "file").get("statement"), "statement"))
    days = whole(data.get("rate_max_age_days"), "rate_max_age_days")
    if not days or days > 3660:
        raise ValueError("rate_max_age_days must be from 1 to 3660")
    bills, sources = {}, {}
    for number, bill in enumerate(each(data, "bills", load_bill), 1):
        where = f"bills {number}: "
        if bills.setdefault(bill["id"], bill) != bill:
            raise ValueError(where + "another bill has the same id and different content")
        line = (bill["source"], bill["category"], bill["provider"], bill["span"])
        if bill["source"] and sources.setdefault(line, bill["id"]) != bill["id"]:
            raise ValueError(where + "the same charge is listed under another id")
        if not overlap([bill["span"]], [statement]):
            raise ValueError(where + "outside the statement")
        if bill["category"] not in ("subscription", "credits") and not covers(
                [statement], bill["span"]):
            raise ValueError(where + "only subscriptions and credits may cross the statement")
    return dict(statement=statement, max_age=timedelta(days=days), bills=list(bills.values()))


def load_session(row):
    if "end" not in row:
        raise ValueError("end is required, and null means it was not recorded")
    start, end = instant(row, "start"), instant(row, "end", False)
    if end and end < start:
        raise ValueError("end comes before start")
    return text(row, "attempt"), start, end


def load_activity(data, statement):
    """Return measured time by feed, sessions, and reports known to be one request."""
    feeds = {}
    for feed, span in each(data, "measured", lambda row: (
            choice(row, "feed", PROVIDERS | {SESSIONS}), period(row))):
        feeds.setdefault(feed, []).append(span)
    return dict(feeds={feed: overlap(spans, [statement]) for feed, spans in feeds.items()},
                sessions=set(each(data, "sessions", load_session)),
                single=set(each(data, "single_requests", lambda row: (
                    choice(row, "provider", PROVIDERS), text(row, "report")))))


def load_rates(data):
    """Extend each dated #7 price with the time it was checked and its context tiers."""
    entries, rates = rows_of(data, "prices"), []
    for number, (entry, price) in enumerate(zip(entries, load_prices(entries)), 1):
        try:
            tiers = []
            for tier in rows_of(entry, "context_tiers"):
                above = whole(mapping(tier, "context tier").get("above_input"), "above_input")
                if not above or tiers and above <= tiers[-1][0]:
                    raise ValueError("above_input must be positive and increase")
                rate = load_prices([dict(entry, per_million=tier.get("per_million"))])[0]["rates"]
                if set(rate) != set(price["rates"]):
                    raise ValueError("a context tier must have the same rates as its price")
                tiers.append((above, rate))
            rates.append(dict(price=price, tiers=tiers, checked=instant(entry, "checked_at")))
        except ValueError as error:
            raise ValueError(f"prices {number}: {error}") from None
    return rates


def load_scenario(data):
    days = whole(mapping(data, "file").get("days"), "days")
    if not days or days > 366:
        raise ValueError("days must be from 1 to 366")
    volume = {text({"case": name}, "case"): Fraction(amount({"volume": value}, "volume"))
              for name, value in mapping(data.get("volume"), "volume").items()}
    if not volume:
        raise ValueError("volume needs at least one case")
    variable = [name for name in CATEGORIES if name != "subscription"]
    scales = [choice({"scales": name}, "scales", variable)
              for name in rows_of(data, "scales_with_volume")]
    steady = [choice({"steady": name}, "steady", variable) for name in rows_of(data, "steady")]
    if sorted(scales + steady) != sorted(variable):
        raise ValueError("list each category except subscription once, as scaling or steady")
    fees = each(data, "subscriptions", lambda row: dict(
        provider=choice(row, "provider", PROVIDERS), currency=currency(row),
        amount=Fraction(amount(row, "amount"))))
    return dict(days=days, volume=volume, scales=scales, steady=steady, subscriptions=fees)
