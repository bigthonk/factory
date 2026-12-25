"""Repeat measured daily rates over a stated number of days. This is an estimate only."""
from fractions import Fraction

from metrics.economics.inputs import (CATEGORIES, DAY, length, money, number, plain,
                                      rounded)

NOTICE = ("This multiplies past usage by stated assumptions. It does not show that any plan will "
          "allow that much usage. It is not a quota forecast or guarantee.")


def charge_rates(lines, feeds):
    """Pair each variable charge with the days it was observed over."""
    groups = {}
    for line in lines:
        if line["category"] != "subscription":
            groups.setdefault((line["category"], line["provider"]), []).append(line)
    rates = []
    for (category, provider), group in groups.items():
        # An invoice covers its own period. Other provider charges are known for measured time.
        spans = [line["span"] for line in group if line["bill"] and category != "credits"]
        seconds = length(spans + feeds.get(provider, []))
        for currency in sorted({line["currency"] for line in group}) if seconds else ():
            rates.append(dict(
                category=category, provider=provider, currency=currency, seconds=seconds,
                amount=sum((line["amount"] for line in group if line["currency"] == currency),
                           Fraction(0))))
    return rates


def value_rates(reports, feeds):
    """Pair each provider's list value, by funding, with its measured days."""
    sums = {}
    for report in reports:
        if report["value"] is not None and not report["stale"]:
            key = report["provider"], report["funding"], report["currency"]
            sums[key] = sums.get(key, Fraction(0)) + report["value"]
    return [dict(provider=provider, funding=funding, currency=currency, amount=amount,
                 seconds=length(feeds[provider]))
            for (provider, funding, currency), amount in sorted(
                sums.items(), key=lambda item: (item[0][0], item[0][1] or "", item[0][2]))]


def project(plan, lines, reports, feeds, gaps):
    charges, values = charge_rates(lines, feeds), value_rates(reports, feeds)
    for rate in charges:
        rate["scales_with_volume"] = rate["category"] in plan["scales"]

    def over(rate, volume):
        return rounded(rate["amount"] * plan["days"] * DAY / rate["seconds"] * volume, 2)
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
            list_value=[dict(provider=rate["provider"], funding=rate["funding"],
                             amount=money([(rate["currency"], over(rate, volume))]))
                        for rate in values]))

    def shown(rate):
        return dict(rate, amount=money([(rate["currency"], rate["amount"])])[rate["currency"]],
                    days=number(rate["seconds"] / DAY), seconds=plain(rate["seconds"]))
    reports_left_out = sum(report["value"] is None or report["stale"] for report in reports)
    return dict(
        basis="estimate", days=plan["days"], notice=NOTICE,
        assumptions=dict(
            subscriptions=[dict(fee, amount=money([(fee["currency"], fee["amount"])])[
                fee["currency"]]) for fee in plan["subscriptions"]],
            charge_rates=[shown(rate) for rate in charges],
            list_value_rates=[shown(rate) for rate in values],
            reports_without_list_value=reports_left_out,
            known_charges_may_be_incomplete=gaps),
        cases=cases)
