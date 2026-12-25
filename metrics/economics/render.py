"""Print a statement as Markdown. Every label was checked when it was read."""


def table(headings, rows):
    lines = [headings, ["---"] * len(headings), *rows]
    return ["| " + " | ".join(str(cell) for cell in line) + " |" for line in lines] + [""]


def sums(amounts, empty="none known"):
    return ", ".join(f"{amount} {name}" for name, amount in amounts.items()) or empty


def words(names, empty="-"):
    return ", ".join(name.replace("_", " ") for name in names) or empty


def markdown(result):
    statement, total = result["statement"], result["total_charged"]
    out = ["# Cost statement", "",
           f"{statement['start']} to {statement['end']}, {statement['days']} days. "
           "Definitions are in the run guide.", "",
           "## Charges", ""]
    out += table(["Category", "Known", "Allocated", "Bills", "Not received"], [
        [name, sums(row["known"]), sums(row["allocated"], "-"), row["bills"],
         row["bills_not_received"]] for name, row in result["charges"].items()])
    out += [f"Total known: {sums(total['known'])}. "
            f"May be incomplete: {words(total['may_be_incomplete'], 'no gaps found')}.", ""]
    out += ["## Bills", "", "Each amount is this statement's part of the bill.", ""]
    out += table(["Bill", "Category", "Provider", "Billed", "Basis", "Amount", "Divided by",
                  "Shares", "In reports", "Difference"], [
        [line["bill"] or "report charges", line["category"], line["provider"] or "-",
         f"{line['billed']} {line['currency']}", line["basis"],
         f"{line['amount']} {line['currency']}", divided(line),
         ", ".join(f"{name} {share}" for name, share in line["shares"].items()) or "-",
         reported(line), line["difference"] or "-"] for line in result["lines"]])
    out += ["## Attempts", "", "List value is not a charge. Do not add the two.", ""]
    out += table(["Attempt", "Charged", "List value", "Reports", "Without list value"], [
        [row["attempt"], "; ".join(f"{name} {sums(found)}" for name, found in
                                   row["charged"].items()) or "none allocated",
         sums(row["list_value"]), row["reports"], row["reports_without_list_value"]]
        for row in result["attempts"]])
    out += ["## Charges beside API list value", "",
            "The ratio appears only when both sides cover the same usage.", ""]
    out += table(["Provider", "Funding", "Charged", "List value", "At stale rates", "Reports",
                  "Without list value", "Ratio", "Why there is no ratio"], [
        [row["provider"], row["funding"] or "unknown", sums(row["charged"]),
         sums(row["list_value"]), sums(row["list_value_at_stale_rates"], "-"), row["reports"],
         row["reports_without_list_value"], row["list_value_per_unit_charged"] or "-",
         words(row["not_comparable"])] for row in result["comparisons"]])
    windows = result["windows"]
    out += ["## Measured and estimated time", ""]
    out += table(["Feed", "Measured", "Unmeasured"], [
        [row["feed"], row["measured"], row["unmeasured"]] for row in windows["feeds"]])
    out += table(["Session time", "Sessions", "Attempt minutes", "Clock minutes"], [
        [name, row["sessions"], row["attempt_minutes"], row["clock_minutes"]]
        for name, row in windows["sessions"].items() if name != "unknown_sessions"])
    out += [f"Sessions with no known end: {windows['sessions']['unknown_sessions']}.", ""]
    out += ["## Flags", ""]
    out += table(["Flag", "Where"], [[words([row["flag"]]), f"{row['kind']} {row['label']}"]
                                     for row in result["flags"]]) if result["flags"] else [
        "Nothing is flagged.", ""]
    if "scenario" in result:
        out += scenario(result["scenario"])
    return "\n".join(out).rstrip()


def scenario(plan):
    given = plan["assumptions"]
    out = [f"## Estimate for {plan['days']} days", "", plan["notice"], "", "Assumptions:", ""]
    out += [f"- {fee['provider']} subscription costs {fee['amount']} {fee['currency']}."
            for fee in given["subscriptions"]]
    out += [f"- {rate['provider'] or 'all'} {rate['category']} repeats {rate['amount']} "
            f"{rate['currency']} per {rate['time']} and "
            f"{'scales with volume' if rate['scales_with_volume'] else 'ignores volume'}."
            for rate in given["charge_rates"]]
    out += [f"- {rate['provider']} {rate['funding'] or 'unknown funding'} usage repeats a list "
            f"value of {rate['amount']} {rate['currency']} per measured {rate['time']} and "
            "scales with volume." for rate in given["list_value_rates"]]
    out += [f"- {row['provider'] or 'all'} {row['category']} cost is known only in part, so its "
            "estimate is a lower bound." for row in given["charges_known_only_in_part"]]
    out += [f"- {given['reports_without_list_value']} reports have no current list value and are "
            "left out.",
            "- Known charges may be incomplete: "
            f"{words(given['known_charges_may_be_incomplete'], 'no gaps found')}.", ""]
    names = list(plan["cases"][0]["charged"])
    out += table(["Case", "Volume", *names, "Total charged"], [
        [case["case"], case["volume"], *(sums(case["charged"][name], "-") for name in names),
         ("at least " if case["total_is_a_lower_bound"] else "") + sums(case["total_charged"])]
        for case in plan["cases"]])
    out += ["List value of the same usage, which is not a charge:", ""]
    if given["list_value_rates"]:
        out += table(["Case", *(f"{row['provider']} {row['funding'] or 'unknown funding'}"
                                for row in plan["cases"][0]["list_value"])], [
            [case["case"], *(sums(row["amount"]) for row in case["list_value"])]
            for case in plan["cases"]])
    else:
        out += ["No list value is known.", ""]
    return out


def reported(line):
    missing = line["reports_without_charge"]
    return sums(line["report_charges"] or {}, "-") + (
        f" ({missing} without a charge)" if missing else "")


def divided(line):
    if line["unallocated"]:
        return f"not divided: {words([line['unallocated']])}"
    if line["denominator"]:
        total = line["denominator"]
        guess = total.get("estimated", "0")
        return (f"{total['total']} {words([total['unit']])}"
                + (f", {guess} estimated" if guess != "0" else ""))
    return "charged directly" if line["shares"] else "-"
