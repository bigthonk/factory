"""Normalize synthetic provider usage reports. No external actions."""
import argparse
import json
import re
import sys
from datetime import datetime
from decimal import Decimal, localcontext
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


# Provider formats. Each reader takes known counters, where None means "not
# reported", and returns token fields. Anything it cannot establish stays None.

def total(*parts):
    return None if None in parts else sum(parts)


def remainder(whole_count, part, name):
    if whole_count is None or part is None:
        return None
    if part > whole_count:
        raise ValueError(f"{name} exceeds the count that contains it")
    return whole_count - part


def check_total(every, name, *parts):
    """Reject a total below its parts. Each part lists counts where one contains the rest."""
    floor = sum(max((count for count in part if count is not None), default=0) for part in parts)
    if every is not None and every < floor:
        raise ValueError(f"{name} is below its parts")


def read_claude(raw):
    fresh, cached, write = (raw["input_tokens"], raw["cache_read_input_tokens"],
                            raw["cache_creation_input_tokens"])
    short, long = (raw["cache_creation.ephemeral_5m_input_tokens"],
                   raw["cache_creation.ephemeral_1h_input_tokens"])
    if None not in (write, short, long) and short + long != write:
        raise ValueError("cache_creation does not add up to cache_creation_input_tokens")
    rest = remainder(write, short, "ephemeral_5m_input_tokens")
    remainder(write, long, "ephemeral_1h_input_tokens")
    return dict(input=total(fresh, cached, write), uncached_input=total(fresh, write),
                cached_input=cached, cache_write=write,
                cache_write_1h=0 if write == 0 else rest if long is None else long,
                output=raw["output_tokens"])


def read_codex(raw):
    sent, cached, write = (raw["input_tokens"], raw["cached_input_tokens"],
                           raw["cache_write_input_tokens"])
    remainder(raw["output_tokens"], raw["reasoning_output_tokens"], "reasoning_output_tokens")
    fresh = remainder(sent, cached, "cached_input_tokens")
    remainder(sent if fresh is None else fresh, write, "cache_write_input_tokens")
    return dict(input=sent, uncached_input=fresh, cached_input=cached, cache_write=write,
                output=raw["output_tokens"])


def read_grok(raw):
    sent, reply, every = raw["prompt_tokens"], raw["completion_tokens"], raw["total_tokens"]
    cached = raw["prompt_tokens_details.cached_tokens"]
    reasoning = raw["completion_tokens_details.reasoning_tokens"]
    # Reasoning is either inside completion_tokens or beside it. The total decides,
    # unless reasoning is zero or too large to be inside.
    output = None
    if None not in (reply, reasoning):
        choices = {reply + reasoning} | ({reply} if reasoning <= reply else set())
        output = choices.pop() if len(choices) == 1 else None
        if None not in (sent, every):
            if every - sent not in choices | {output}:
                raise ValueError("total_tokens does not match its parts")
            output = every - sent
    elif None not in (sent, reply, every) and every == sent + reply:
        output = reply
    check_total(every, "total_tokens", (sent, cached), (output, reply, reasoning))
    return dict(input=sent, uncached_input=remainder(sent, cached, "cached_tokens"),
                cached_input=cached, output=output)


def read_antigravity(raw):
    fresh, cached, output = raw["input_tokens"], raw["cache_read_tokens"], raw["output_tokens"]
    thinking, every = raw["thinking_tokens"], raw["total_tokens"]
    remainder(output, thinking, "thinking_tokens")
    check_total(every, "total_tokens", (fresh,), (output, thinking))
    if None in (fresh, output, every) or every != fresh + output:
        return {}  # not the published shape, so this reading may not apply
    return dict(input=total(fresh, cached), uncached_input=fresh, cached_input=cached,
                output=output)


def read_gemini(raw):
    names = ("promptTokenCount", "toolUsePromptTokenCount", "candidatesTokenCount",
             "thoughtsTokenCount")
    parts, every = [raw[name] for name in names], raw["totalTokenCount"]
    cached = raw["cachedContentTokenCount"]
    check_total(every, "totalTokenCount", (parts[0], cached), *((part,) for part in parts[1:]))
    known = sum(part or 0 for part in parts)
    if None not in (every, *parts) and known != every:
        raise ValueError("totalTokenCount does not match its parts")
    if known == every and parts[0] is not None:
        # The documented sum leaves no room for the omitted parts.
        parts = [part or 0 for part in parts]
    prompt, tool, reply, thoughts = parts
    remainder(prompt, cached, "cachedContentTokenCount")
    sent = total(prompt, tool)
    return dict(input=sent, uncached_input=remainder(sent, cached, "cachedContentTokenCount"),
                cached_input=cached, output=total(reply, thoughts))


CLAUDE_INPUT = ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens",
                "cache_creation.ephemeral_5m_input_tokens",
                "cache_creation.ephemeral_1h_input_tokens")
# client: (provider, reader, counters read from "usage")
CLIENTS = {
    "claude-messages": ("claude", read_claude, CLAUDE_INPUT + ("output_tokens",)),
    "codex-exec": ("codex", read_codex, (
        "input_tokens", "cached_input_tokens", "cache_write_input_tokens", "output_tokens",
        "reasoning_output_tokens")),
    "grok-chat": ("grok", read_grok, (
        "prompt_tokens", "completion_tokens", "total_tokens",
        "prompt_tokens_details.cached_tokens", "completion_tokens_details.reasoning_tokens",
        "cost_in_usd_ticks")),
    "antigravity-cli": ("gemini", read_antigravity, (
        "input_tokens", "cache_read_tokens", "output_tokens", "thinking_tokens",
        "total_tokens")),
    "gemini-api": ("gemini", read_gemini, (
        "promptTokenCount", "cachedContentTokenCount", "toolUsePromptTokenCount",
        "candidatesTokenCount", "thoughtsTokenCount", "totalTokenCount")),
}
# Counts a report format has no field for. They are always null, and a price table
# without a matching rate charges those tokens at the rate of the count around them.
NO_FIELD = {
    "claude-messages": (),
    "codex-exec": ("cache_write_1h",),
    "grok-chat": ("cache_write", "cache_write_1h"),
    "antigravity-cli": ("cache_write", "cache_write_1h"),
    "gemini-api": ("cache_write", "cache_write_1h"),
}


def counters(usage, names):
    """Copy only the named counters. Everything else is dropped here."""
    found = {}
    for name in names:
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
    provider, _, names = CLIENTS[client]
    parsed = dict(kind=row.get("kind"), provider=provider, client=client,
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
                raw=counters(mapping(row.get("usage"), "usage"), names))


def settle(values):
    """Return the one reported value, or None when absent or mixed."""
    known = {value for value in values if value is not None}
    return known.pop() if len(known) == 1 else None


def check_growth(old, new):
    """A cumulative count may appear or grow. It never falls."""
    for name, value in new.items():
        if None not in (value, old.get(name)) and value < old[name]:
            raise ValueError(f"{name} decreases within a report")
    return {**old, **{name: value for name, value in new.items() if value is not None}}


def carry_claude_input(old, new):
    """Fill the input side from message_start, but only where it still applies."""
    main, lifetimes = CLAUDE_INPUT[:3], CLAUDE_INPUT[3:]
    if all(new[name] is None for name in CLAUDE_INPUT):  # message_delta with only output
        return dict(new, **{name: old[name] for name in CLAUDE_INPUT})
    if (None not in [new[name] for name in main] and new[main[2]] == old[main[2]]
            and new[lifetimes[0]] is None and new[lifetimes[1]] is None):
        return dict(new, **{name: old[name] for name in lifetimes})
    return new


def components(raw, tokens):
    """Return separate counts that must each grow on their own."""
    write, long = tokens["cache_write"], tokens["cache_write_1h"]
    short = raw.get("cache_creation.ephemeral_5m_input_tokens")
    return dict(ordinary_input=remainder(tokens["uncached_input"], write, "cache_write"),
                cache_write_short=remainder(write, long, "cache_write_1h")
                if short is None else short)


def fold(snapshots, charge, prices):
    """Turn every snapshot of one cumulative counter into one record."""
    snapshots = sorted(snapshots, key=lambda row: row["sequence"])
    first, last = snapshots[0], snapshots[-1]
    raw, highest_raw, highest = None, {}, {}
    for old, row in zip([first] + snapshots, snapshots):
        if (old["attempt"], old["client"]) != (row["attempt"], row["client"]):
            raise ValueError("one report spans different attempts or clients")
        if row["observed_at"] < old["observed_at"]:
            raise ValueError("observed_at goes backwards within a report")
        highest_raw = check_growth(highest_raw, row["raw"])
        carry = raw is not None and row["client"] == "claude-messages"
        raw = carry_claude_input(raw, row["raw"]) if carry else row["raw"]
        tokens = dict(dict.fromkeys(TOKENS), **CLIENTS[row["client"]][1](raw))
        highest = check_growth(highest, {**tokens, **components(raw, tokens)})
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
            cost = estimate(tokens, price["rates"], NO_FIELD[last["client"]])
            if cost is not None:
                record["list_price_estimate"] = dict(
                    amount=show(cost), currency=price["currency"], price_source=price["source"])
        ticks = raw.get("cost_in_usd_ticks")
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


def parse_json(data):
    try:
        return json.loads(data)
    except (ValueError, RecursionError):
        raise ValueError("invalid JSON") from None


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
