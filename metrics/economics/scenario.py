"""Repeat observed daily rates over a stated number of days. This is an estimate only."""
from fractions import Fraction

from metrics.economics.inputs import (CATEGORIES, DAY, PAYS_FOR, SESSIONS, duration, length, money,
                                      overlap, plain, significant, touches, union, without)

NOTICE = ("This multiplies past usage by stated assumptions. It does not show that any plan will "
          "allow that much usage. It is not a quota forecast or guarantee.")


def reaches(report, spans):
    return any(touches(span, report["first"], report["last"]) for span in spans)


def charge_rates(bills, lines, direct, reports, feeds):
    """Pair each variable charge with the time whose cost is known.

    That time is every period with a bill, plus measured time that no missing bill covers.
    Also return each category and provider whose cost is known only in part.
    """
    rates, partial = [], []
    providers = sorted({report["provider"] for report in reports} | set(feeds) - {SESSIONS}
                       | {bill["provider"] for bill in bills if bill["provider"]})
    for category in CATEGORIES[1:]:
        for provider in (providers if category in PAYS_FOR else [None]):
            own = [bill for bill in bills
                   if (bill["category"], bill["provider"]) == (category, provider)]
            pending = [bill["span"] for bill in own if bill["amount"] is None]
            known = without(feeds.get(provider, []), pending)
            if category != "credits":  # a purchase does not show when its credits were used
                known = union(known + [bill["span"] for bill in own if bill["amount"] is not None])
            amounts = [(line["currency"], line["amount"]) for line in lines if line["bill"]
                       and (line["category"], line["provider"]) == (category, provider)]
            if category == "api":
                amounts += [(report["billed"]["currency"], Fraction(report["billed"]["amount"]))
                            for report in direct if report["provider"] == provider
                            and not reaches(report, pending)]
            # Usage in known time leaves a gap when it has no cost, or when it also reaches
            # time whose bill is missing, because its charge cannot be cut in two.
            unpriced = any(
                report["provider"] == provider and report["paid"] in (None, PAYS_FOR.get(category))
                and reaches(report, known) and (report["uncosted"] or reaches(report, pending))
                for report in reports)
            if unpriced or overlap(pending, known) or not known:
                partial.append(dict(category=category, provider=provider))
            for currency in sorted({name for name, _ in amounts}) if known else ():
                rates.append(dict(
                    category=category, provider=provider, currency=currency,
                    seconds=length(known), amount=sum(
                        (amount for name, amount in amounts if name == currency), Fraction(0))))
    return rates, partial


def value_rates(reports, feeds):
    """Pair each provider's list value, by funding, with its measured time."""
    sums = {}
    for report in reports:
        if report["value"] is not None and not report["stale"]:
            key = report["provider"], report["funding"], report["currency"]
            sums[key] = sums.get(key, Fraction(0)) + report["value"]
    return [dict(provider=provider, funding=funding, currency=currency, amount=amount,
                 seconds=length(feeds[provider]))
            for (provider, funding, currency), amount in sorted(
                sums.items(), key=lambda item: (item[0][0], item[0][1] or "", item[0][2]))]


def project(plan, bills, lines, direct, reports, feeds, gaps):
    charges, partial = charge_rates(bills, lines, direct, reports, feeds)
    values = value_rates(reports, feeds)
    for rate in charges:
        rate["scales_with_volume"] = rate["category"] in plan["scales"]

    def over(rate, volume):
        return significant(rate["amount"] * plan["days"] * DAY / rate["seconds"] * volume, 6)
    cases = []
    for name, volume in plan["volume"].items():
        rows = [("subscription", fee["currency"], fee["amount"]) for fee in plan["subscriptions"]]
        rows += [(rate["category"], rate["currency"],
                  over(rate, volume if rate["scales_with_volume"] else 1)) for rate in charges]
        cases.append(dict(
            case=name, volume=plain(volume),
            charged={category: money((currency, amount) for kind, currency, amount in rows
                                     if kind == category) for category in CATEGORIES},
            total_charged=money((currency, amount) for _, currency, amount in rows),
            total_is_a_lower_bound=bool(partial),
            list_value=[dict(provider=rate["provider"], funding=rate["funding"],
                             amount=money([(rate["currency"], over(rate, volume))]))
                        for rate in values]))

    def shown(rate):
        return dict(rate, amount=plain(rate["amount"]), seconds=plain(rate["seconds"]),
                    time=duration(rate["seconds"]))
    return dict(
        basis="estimate", days=plan["days"], notice=NOTICE,
        assumptions=dict(
            subscriptions=[dict(fee, amount=plain(fee["amount"]))
                           for fee in plan["subscriptions"]],
            charge_rates=[shown(rate) for rate in charges],
            charges_known_only_in_part=partial,
            list_value_rates=[shown(rate) for rate in values],
            reports_without_list_value=sum(
                report["value"] is None or report["stale"] for report in reports),
            known_charges_may_be_incomplete=gaps),
        cases=cases)
