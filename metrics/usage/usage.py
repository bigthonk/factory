"""Normalize synthetic provider usage reports. No external actions."""
import argparse
import json
import math
import re
import sys
from datetime import datetime
from decimal import Decimal, localcontext
from itertools import combinations
from pathlib import Path

FIXTURES = Path(__file__).with_name("fixtures")
SCHEMA = "usage/0-draft"
FUNDING = ("allowance", "credits", "api")
TOKENS = ("input", "uncached_input", "cached_input", "cache_write", "cache_write_1h", "output")
RATES = TOKENS[1:]
TICKS_PER_USD = 10**10
MAX_COUNT = 10**15


# Validation. Messages name fields, never their values: a value may be private.

def text(row, name, required=True):
    value = row.get(name)
    if value is None and not required:
        return None
    if type(value) is not str or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,99}", value):
        raise ValueError(f"{name} must be a short label without spaces, slashes or @")
    return value


def instant(row, name, required=True):
    value = row.get(name)
    if value is None and not required:
        return None
    try:
        parsed = datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
        if parsed.strftime("%Y-%m-%dT%H:%M:%SZ") == value:
            return parsed
    except (TypeError, ValueError):
        pass
    raise ValueError(f"{name} must look like 2026-01-05T09:00:00Z")


def amount(row, name, required=True):
    value = row.get(name)
    if value is None and not required:
        return None
    if type(value) is not str or not re.fullmatch(r"[0-9]{1,15}(\.[0-9]{1,12})?", value):
        raise ValueError(f"{name} must be a nonnegative decimal string")
    return Decimal(value)


def whole(value, name):
    if value is not None and (type(value) is not int or not 0 <= value <= MAX_COUNT):
        raise ValueError(f"{name} must be a nonnegative integer up to 10**15")
    return value


def mapping(value, name):
    if type(value) is not dict:
        raise ValueError(f"{name} must be an object")
    return value


def show(value):
    """Print a Decimal without an exponent or trailing zeros."""
    shown = format(value, "f")
    return shown.rstrip("0").rstrip(".") if "." in shown else shown


# Provider formats. Every counter is a sum of separate parts, named by one letter:
#   o ordinary input   c cached input   s short cache write   l one-hour cache write
#   t tool-use prompt  v visible output (all output for Claude)  r reasoning
# "layouts" lists each way a client may add its parts up. "tokens" maps parts to the
# record. A token field missing there has no counter in that format, so it stays null.

CLIENTS = {
    "claude-messages": dict(
        provider="claude", parts="ocslv",
        layouts=[{"input_tokens": "o", "cache_read_input_tokens": "c",
                  "cache_creation_input_tokens": "sl",
                  "cache_creation.ephemeral_5m_input_tokens": "s",
                  "cache_creation.ephemeral_1h_input_tokens": "l", "output_tokens": "v"}],
        tokens=dict(input="ocsl", uncached_input="osl", cached_input="c", cache_write="sl",
                    cache_write_1h="l", output="v")),
    "codex-exec": dict(
        provider="codex", parts="ocsvr",
        layouts=[{"input_tokens": "ocs", "cached_input_tokens": "c",
                  "cache_write_input_tokens": "s", "output_tokens": "vr",
                  "reasoning_output_tokens": "r"}],
        tokens=dict(input="ocs", uncached_input="os", cached_input="c", cache_write="s",
                    output="vr")),
    "grok-chat": dict(
        provider="grok", parts="ocvr",
        layouts=[{"prompt_tokens": "oc", "prompt_tokens_details.cached_tokens": "c",
                  "completion_tokens": completion, "total_tokens": "ocvr",
                  "completion_tokens_details.reasoning_tokens": "r"}
                 for completion in ("vr", "v")],
        tokens=dict(input="oc", uncached_input="o", cached_input="c", output="vr")),
    "antigravity-cli": dict(
        provider="gemini", parts="ocvr",
        layouts=[{"input_tokens": "o", "cache_read_tokens": "c", "output_tokens": "vr",
                  "thinking_tokens": "r", "total_tokens": "ovr"}],
        tokens=dict(input="oc", uncached_input="o", cached_input="c", output="vr")),
    "gemini-api": dict(
        provider="gemini", parts="octvr",
        layouts=[{"promptTokenCount": "oc", "cachedContentTokenCount": "c",
                  "toolUsePromptTokenCount": "t", "candidatesTokenCount": "v",
                  "thoughtsTokenCount": "r", "totalTokenCount": "octvr"}],
        tokens=dict(input="oct", uncached_input="ot", cached_input="c", output="vr")),
}
TICKS = "cost_in_usd_ticks"


def groups(parts):
    """List every combination of parts, then every way to split one in two."""
    names = ["".join(chosen) for size in range(1, len(parts) + 1)
             for chosen in combinations(parts, size)]
    splits = [(name, left, "".join(part for part in name if part not in left))
              for name in names for left in names
              if len(left) < len(name) and set(left) < set(name) and left[0] == name[0]]
    return names, splits


for _client in CLIENTS.values():
    _client["names"], _client["splits"] = groups(_client["parts"])


def narrow(client, layout, raw, low):
    """Bound every combination of parts, given one snapshot and earlier lower bounds.

    Parts are never negative and never fall, so a combination known exactly has equal
    bounds. Crossed bounds mean that no real history could have produced the counts.
    """
    low, high = dict(low), dict.fromkeys(client["names"], math.inf)
    for counter, parts in layout.items():
        if raw[counter] is not None:
            low[parts] = max(low[parts], raw[counter])
            high[parts] = min(high[parts], raw[counter])
    for _ in range(20):  # settles in a few passes; stopping early only loosens a bound
        before = (dict(low), dict(high))
        for both, left, right in client["splits"]:
            low[both] = max(low[both], low[left] + low[right])
            high[both] = min(high[both], high[left] + high[right])
            for one, other in ((left, right), (right, left)):
                low[one] = max(low[one], low[both] - high[other])
                high[one] = min(high[one], high[both] - low[other])
        if any(low[name] > high[name] for name in low):
            return None
        if before == (low, high):
            break
    return low, high


def count_tokens(client, history):
    """Return the token fields that the last snapshot settles, or None for each other."""
    answers = []
    for layout in client["layouts"]:
        low = dict.fromkeys(client["names"], 0)
        for raw in history:
            bounds = narrow(client, layout, raw, low)
            if bounds is None:
                break
            low, high = bounds
        else:
            answers.append({field: low[parts] if low[parts] == high[parts] else None
                            for field, parts in client["tokens"].items()})
    if not answers:
        raise ValueError("counts contradict each other or an earlier snapshot")
    return {field: agreed(answer.get(field) for answer in answers) for field in TOKENS}


def agreed(values):
    """Return the value that every reading agrees on, or None."""
    values = set(values)
    return values.pop() if len(values) == 1 else None


def counters(usage, client):
    """Copy only the client's counters. Everything else is dropped here."""
    found = {}
    for name in (*CLIENTS[client]["layouts"][0], *((TICKS,) if client == "grok-chat" else ())):
        parent, _, child = name.rpartition(".")
        holder = usage
        if parent:
            holder = usage.get(parent)
            holder = {} if holder is None else mapping(holder, parent)
        found[name] = whole(holder.get(child), name)
    return found


# Reports and charges.

def parse(row):
    """Reduce one input row to its allowlisted fields."""
    mapping(row, "row")
    client = text(row, "client")
    if client not in CLIENTS:
        raise ValueError("client is not supported")
    parsed = dict(kind=row.get("kind"), provider=CLIENTS[client]["provider"], client=client,
                  report=text(row, "report"))
    if parsed["kind"] == "charge":
        unit = row.get("unit")
        if type(unit) is not str or not re.fullmatch(r"credits|[A-Z]{3}", unit):
            raise ValueError("unit must be credits or a three-letter currency")
        return dict(parsed, amount=amount(row, "amount"), unit=unit, source=text(row, "source"))
    if parsed["kind"] != "usage":
        raise ValueError("kind must be usage or charge")
    funding, state = row.get("funding"), row.get("state")
    if funding is not None and funding not in FUNDING:
        raise ValueError("funding must be allowance, credits, api or null")
    if state not in ("partial", "complete"):
        raise ValueError("state must be partial or complete")
    sequence = whole(row.get("sequence"), "sequence")
    if sequence is None:
        raise ValueError("sequence is required")
    return dict(parsed, attempt=text(row, "attempt"), model=text(row, "model", False),
                funding=funding, state=state, sequence=sequence,
                observed_at=instant(row, "observed_at"),
                raw=counters(mapping(row.get("usage"), "usage"), client))


def settle(values):
    """Return the one reported value, or None when absent or mixed."""
    known = {value for value in values if value is not None}
    return known.pop() if len(known) == 1 else None


def carry_claude_input(old, new):
    """Keep the message_start input counts when message_delta reports only output."""
    inputs = [name for name in new if name != "output_tokens"]
    if new["output_tokens"] is None or any(new[name] is not None for name in inputs):
        return new
    return dict(new, **{name: old[name] for name in inputs})


def fold(snapshots, charge, prices):
    """Turn every snapshot of one cumulative counter into one record."""
    snapshots = sorted(snapshots, key=lambda row: row["sequence"])
    first, last = snapshots[0], snapshots[-1]
    history, ticks = [], None
    for old, row in zip([first] + snapshots, snapshots):
        if (old["attempt"], old["client"]) != (row["attempt"], row["client"]):
            raise ValueError("one report spans different attempts or clients")
        if row["observed_at"] < old["observed_at"]:
            raise ValueError("observed_at goes backwards within a report")
        raw = row["raw"]
        if history and row["client"] == "claude-messages":
            raw = carry_claude_input(history[-1], raw)
        history.append(raw)
        if raw.get(TICKS) is not None:
            if ticks is not None and raw[TICKS] < ticks:
                raise ValueError(f"{TICKS} decreases within a report")
            ticks = raw[TICKS]
    if last["client"] == "claude-messages":
        # A partial output count may be a placeholder, so it does not limit later ones.
        history[:-1] = [dict(raw, output_tokens=None) if row["state"] == "partial" else raw
                        for raw, row in zip(history[:-1], snapshots)]
    client = CLIENTS[last["client"]]
    tokens = count_tokens(client, history)
    # A counter that ran under two models or two kinds of funding cannot be split.
    model = settle(row["model"] for row in snapshots)
    fundings = {row["funding"] for row in snapshots} - {None}
    funding = settle(fundings)
    record = dict(schema=SCHEMA, provider=last["provider"], client=last["client"], model=model,
                  attempt=last["attempt"], report=last["report"], state=last["state"],
                  observed_at=last["observed_at"].strftime("%Y-%m-%dT%H:%M:%SZ"),
                  funding=funding, tokens=tokens, list_price_estimate=None, billed=None,
                  credits=None)
    if last["state"] == "complete":
        price = find_price(prices, last["provider"], model, last["observed_at"])
        if price and price is find_price(prices, last["provider"], model, first["observed_at"]):
            cost = estimate(tokens, price["rates"], set(TOKENS) - set(client["tokens"]))
            if cost is not None:
                record["list_price_estimate"] = dict(
                    amount=show(cost), currency=price["currency"], price_source=price["source"])
        ticks = history[-1].get(TICKS)
        if ticks is not None and funding == "api":
            record["billed"] = dict(amount=ticks_to_usd(ticks), currency="USD",
                                    source="response:cost_in_usd_ticks")
    if charge:
        in_credits = charge["unit"] == "credits"
        if fundings and ("credits" if in_credits else "api") not in fundings:
            raise ValueError("charge unit does not match the funding of its report")
        if in_credits:
            record["credits"] = dict(amount=show(charge["amount"]), source=charge["source"])
        else:
            record["billed"] = dict(amount=show(charge["amount"]), currency=charge["unit"],
                                    source=charge["source"])
    return record


def ticks_to_usd(ticks):
    with localcontext() as context:
        context.prec = 60
        return show(Decimal(ticks) / TICKS_PER_USD)


def normalize(rows, prices=()):
    """Return one record per report, whatever order or however often rows arrive."""
    usage, charges, prices = {}, {}, load_prices(prices)
    for number, row in enumerate(rows, 1):
        try:
            row = parse(row)
            key = (row["provider"], row["report"])
            if row["kind"] == "charge":
                if charges.setdefault(key, (number, row))[1] != row:
                    raise ValueError("conflicting charge for a report")
            elif usage.setdefault(key, {}).setdefault(row["sequence"], row) != row:
                raise ValueError("conflicting usage for a report and sequence")
        except ValueError as error:
            raise ValueError(f"row {number}: {error}") from None
    for key, (number, row) in charges.items():
        if key not in usage or row["client"] != next(iter(usage[key].values()))["client"]:
            raise ValueError(f"row {number}: charge has no matching usage report")
    records = []
    for position, (key, snapshots) in enumerate(usage.items(), 1):
        try:
            records.append(fold(snapshots.values(), charges.get(key, (0, None))[1], prices))
        except ValueError as error:
            raise ValueError(f"usage report {position}: {error}") from None
    return sorted(records, key=lambda row: (row["observed_at"], row["provider"], row["report"]))


# List prices.

def load_prices(entries):
    """Validate dated prices. Ranges include their start and exclude their end."""
    if type(entries) not in (list, tuple):
        raise ValueError("prices must be a list")
    prices = []
    for number, entry in enumerate(entries, 1):
        try:
            rates = mapping(mapping(entry, "price").get("per_million"), "per_million")
            if not rates or set(rates) - set(RATES):
                raise ValueError("per_million has no rates or an unknown rate name")
            if "cache_write_1h" in rates and "cache_write" not in rates:
                raise ValueError("cache_write_1h needs a cache_write rate")
            currency = entry.get("currency")
            if type(currency) is not str or not re.fullmatch(r"[A-Z]{3}", currency):
                raise ValueError("currency must be three capital letters")
            price = dict(provider=text(entry, "provider"), model=text(entry, "model"),
                         source=text(entry, "source"), currency=currency,
                         start=instant(entry, "effective_from"),
                         end=instant(entry, "effective_to", False),
                         rates={name: amount(rates, name) for name in rates})
            if price["end"] and price["end"] <= price["start"]:
                raise ValueError("effective_to must follow effective_from")
            for other in prices:
                if ((other["provider"], other["model"]) == (price["provider"], price["model"])
                        and (not other["end"] or price["start"] < other["end"])
                        and (not price["end"] or other["start"] < price["end"])):
                    raise ValueError("overlaps another price for the same model")
        except ValueError as error:
            raise ValueError(f"price {number}: {error}") from None
        prices.append(price)
    return prices


def find_price(prices, provider, model, when):
    for price in prices:
        if ((price["provider"], price["model"]) == (provider, model) and price["start"] <= when
                and (not price["end"] or when < price["end"])):
            return price
    return None


def estimate(tokens, rates, no_field=()):
    """Price a complete count, or return None if any needed count or rate is missing."""
    def special(name):
        unmetered = tokens[name] is None and name in no_field and name not in rates
        return 0 if unmetered else tokens[name]

    fresh, cached, output = tokens["uncached_input"], tokens["cached_input"], tokens["output"]
    write = special("cache_write")
    long = 0 if write == 0 else special("cache_write_1h")
    if None in (fresh, cached, output, write, long):
        return None
    counts = dict(uncached_input=fresh - write, cached_input=cached, cache_write=write - long,
                  cache_write_1h=long, output=output)
    if any(count and name not in rates for name, count in counts.items()):
        return None
    with localcontext() as context:
        context.prec = 60
        return sum((count * rates[name] for name, count in counts.items() if count),
                   Decimal(0)) / 10**6


# Summary. Every sum travels with the number of reports it leaves out.

def money(charges):
    sums = {}
    with localcontext() as context:
        context.prec = 60
        for charge in filter(None, charges):
            currency = charge.get("currency", "credits")
            sums[currency] = sums.get(currency, Decimal(0)) + Decimal(charge["amount"])
    return dict(known={name: show(sums[name]) for name in sorted(sums)},
                reports_without=sum(charge is None for charge in charges))


def summarize(records):
    """Group by provider, client and funding. Partial token counts are never summed."""
    groups = {}
    for record in records:
        key = (record["provider"], record["client"], record["funding"])
        groups.setdefault(key, []).append(record)
    rows = []
    for key in sorted(groups, key=lambda key: (key[0], key[1], key[2] or "")):
        group, tokens = groups[key], {}
        for name in TOKENS:
            known = [row["tokens"][name] for row in group
                     if row["state"] == "complete" and row["tokens"][name] is not None]
            tokens[name] = dict(known=sum(known) if known else None,
                                reports_without=len(group) - len(known))
        rows.append(dict(zip(("provider", "client", "funding"), key), reports=len(group),
                         partial_reports=sum(row["state"] == "partial" for row in group),
                         tokens=tokens,
                         **{name: money([row[name] for row in group])
                            for name in ("list_price_estimate", "billed", "credits")}))
    return rows


def unique_keys(pairs):
    if len(dict(pairs)) != len(pairs):
        raise ValueError
    return dict(pairs)


def parse_json(data):
    try:
        return json.loads(data, object_pairs_hook=unique_keys)
    except (ValueError, RecursionError):
        raise ValueError("invalid JSON or a repeated key") from None


def read_rows(path):
    rows = []
    with Path(path).open("rb") as stream:
        for number, line in enumerate(stream, 1):
            try:
                rows.append(parse_json(line))
            except ValueError as error:
                raise ValueError(f"line {number}: {error}") from None
    return rows


def command_line(description):
    """Build a parser whose errors do not repeat what was typed."""
    parser = argparse.ArgumentParser(description=description)
    parser.error = lambda message: sys.exit("error: invalid arguments, see --help")
    return parser


def main():
    parser = command_line(__doc__)
    parser.add_argument("reports", nargs="?", default=FIXTURES / "reports.jsonl")
    parser.add_argument("--prices", default=FIXTURES / "prices.json")
    parser.add_argument("--summary", action="store_true", help="print grouped totals only")
    args = parser.parse_args()
    try:
        prices = mapping(parse_json(Path(args.prices).read_bytes()), "price file").get("prices")
        records = normalize(read_rows(args.reports), prices)
    except OSError:
        sys.exit("error: cannot read an input file")
    except ValueError as error:
        sys.exit(f"error: {error}")
    print(json.dumps(summarize(records) if args.summary else records, indent=2))


if __name__ == "__main__":
    main()
