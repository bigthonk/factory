import copy
import json
import random
import subprocess
import sys
import tempfile
import unittest
from fractions import Fraction
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from metrics.economics.inputs import split
from metrics.economics.reconcile import FIXTURES, load_json, reconcile
from metrics.economics.render import markdown
from metrics.usage import usage as usage_module
from metrics.usage.usage import normalize, read_rows

NAMES = ("ledger", "activity", "prices", "scenario")
DAYS = dict(start="2026-03-01T00:00:00Z", end="2026-03-31T00:00:00Z")
CODEX = dict(input_tokens=2000000, cached_input_tokens=1000000, cache_write_input_tokens=0,
             output_tokens=100000)  # 1M*1 + 1M*0.1 + 0.1M*5 = 1.6 at the rates below


def day(number, time="00:00"):
    return f"2026-03-{number:02}T{time}:00Z"


def report(name="r1", client="codex-exec", attempt="A-1", when=day(5, "09:30"), funding="allowance",
           usage=CODEX, **changes):
    return dict(dict(kind="usage", client=client, report=name, sequence=0, attempt=attempt,
                     model="example", funding=funding, state="complete", observed_at=when,
                     usage=usage), **changes)


def charge(amount, name="r1", unit="USD"):
    return dict(kind="charge", client="codex-exec", report=name, amount=amount, unit=unit,
                source=f"invented-{name}")


def bill(name, category, amount, start=DAYS["start"], end=DAYS["end"], **changes):
    row = dict(id=name, category=category, amount=amount, start=start, end=end, currency="USD",
               source=f"invented-{name}", denominator="attempts", credits_used_before="0")
    if category not in ("compute", "ci"):
        row["provider"] = "codex"
    return dict(row, **changes)


def session(attempt, start, end):
    return dict(attempt=attempt, start=start, end=end)


def price(**changes):
    return dict(dict(provider="codex", model="example", source="invented-list", currency="USD",
                     effective_from="2026-01-01T00:00:00Z", checked_at=day(1), context_tiers=[],
                     per_million=dict(uncached_input="1", cached_input="0.1", cache_write="1.25",
                                      output="5")), **changes)


def run(rows=(), bills=(), sessions=(), single=(), prices=None, measured=None, scenario=None,
        settled=True, **ledger):
    """Reconcile a small case. `settled` adds bills of zero so only the case itself is flagged."""
    bills = list(bills)
    if settled:
        bills += [bill(f"no-{name}", name, "0") for name in ("compute", "ci")
                  if not any(row["category"] == name for row in bills)]
    if measured is None:
        measured = [dict(DAYS, feed="codex"), dict(DAYS, feed="sessions")]
    return reconcile(list(rows), dict(dict(statement=DAYS, rate_max_age_days=60, bills=bills),
                                      **ledger),
                     dict(measured=measured, sessions=list(sessions), single_requests=[
                         dict(provider="codex", report=name) for name in single]),
                     dict(prices=[price()] if prices is None else prices), scenario)


def flags(result):
    return {(row["flag"], row["label"]) for row in result["flags"]}


def line(result, name):
    return next(row for row in result["lines"] if row["bill"] == name)


def comparison(result, funding="allowance"):
    return next(row for row in result["comparisons"] if row["funding"] == funding)


class FixtureTests(unittest.TestCase):
    def setUp(self):
        self.rows = read_rows(FIXTURES / "usage.jsonl")
        self.files = {name: load_json(FIXTURES / f"{name}.json") for name in NAMES}
        self.result = reconcile(self.rows, *self.files.values())

    def test_published_output(self):
        for options, name in (([], "statement.md"), (["--format", "json"], "statement.json")):
            done = subprocess.run([sys.executable, "metrics/economics/reconcile.py", *options],
                                  cwd=ROOT, capture_output=True, text=True)
            self.assertEqual((done.returncode, done.stderr), (0, ""))
            self.assertEqual(done.stdout, (FIXTURES / name).read_text(encoding="utf-8"))

    def test_hand_worked_charges(self):
        expected = dict(subscription="150", credits="3", overage="15", api="12.92", compute="45",
                        ci="10.5")
        self.assertEqual({name: row["known"]["USD"] for name, row in
                          self.result["charges"].items()}, expected)
        self.assertEqual(self.result["total_charged"]["known"], {"USD": "236.42"})
        self.assertEqual(sum(map(Fraction, expected.values())), Fraction("236.42"))

    def test_hand_worked_shares(self):
        for name, shares in {
            "claude-plan": {"A-1": "60", "B-1": "30"},  # 120 and 60 of 180 minutes
            "gemini-credits": {"D-1": "3"},  # 300 of 1000 credits that cost 10
            "claude-extra": {"A-2": "9", "B-2": "6"},  # list values 6 and 4
            "grok-api": {"E-1": "7.5", "E-2": "5"},  # list values 7.2 and 4.8
            "codex-plan-1": {},
        }.items():
            self.assertEqual(line(self.result, name)["shares"], shares)
        self.assertEqual(line(self.result, "machines")["denominator"],
                         dict(unit="attempt_minutes", total="540", seconds="32400", estimated="30"))
        api = line(self.result, "grok-api")
        self.assertEqual((api["report_charges"], api["difference"]), ({"USD": "12"}, "0.5"))

    def test_list_values_never_reach_a_charge(self):
        raised = copy.deepcopy(self.files)
        for entry in raised["prices"]["prices"]:
            for rates in (entry["per_million"], *(tier["per_million"]
                                                  for tier in entry["context_tiers"])):
                rates.update({name: str(int(float(rate) * 1000)) for name, rate in rates.items()})
        other = reconcile(self.rows, *raised.values())
        self.assertNotEqual(other["comparisons"], self.result["comparisons"])
        self.assertEqual(other["total_charged"], self.result["total_charged"])
        self.assertEqual([row["total_charged"] for row in other["scenario"]["cases"]],
                         [row["total_charged"] for row in self.result["scenario"]["cases"]])

    def test_input_order_and_repeats_do_not_matter(self):
        for seed in range(10):
            shuffle = random.Random(seed).shuffle
            rows, files = self.rows * 2, copy.deepcopy(self.files)
            files["ledger"]["bills"] *= 2
            files["activity"]["sessions"] *= 2
            files["activity"]["measured"] *= 2
            for part in (rows, files["ledger"]["bills"], files["activity"]["sessions"],
                         files["activity"]["measured"], files["prices"]["prices"]):
                shuffle(part)
            self.assertEqual(reconcile(rows, *files.values()), self.result)

    def test_scenario(self):
        plan = self.result["scenario"]
        self.assertEqual(plan["basis"], "estimate")
        self.assertIn("not a quota forecast or guarantee", plan["notice"])
        self.assertIn(plan["notice"], markdown(self.result))
        low, same, high = plan["cases"]
        # 150 + 3 + 15 + 12.5 + 0.42 + 45 + 10.5*30/20
        self.assertEqual(same["total_charged"], {"USD": "241.67"})
        self.assertEqual([case["charged"]["compute"] for case in (low, same, high)],
                         [{"USD": "45"}] * 3)
        self.assertEqual([case["charged"]["subscription"] for case in (low, same, high)],
                         [{"USD": "150"}] * 3)
        # Ten measured days of Codex usage are worth 0.73, so thirty would be worth 2.19.
        codex = next(row for row in same["list_value"] if row["provider"] == "codex")
        self.assertEqual(codex["amount"], {"USD": "2.19"})


class ChargeTests(unittest.TestCase):
    def test_categories_stay_separate(self):
        bills = [bill("plan", "subscription", "30"), bill("extra", "overage", "4"),
                 bill("metered", "api", "5"), bill("machines", "compute", "6"),
                 bill("checks", "ci", "7")]
        charges = run(bills=bills)["charges"]
        self.assertEqual({name: row["known"] for name, row in charges.items()}, dict(
            subscription={"USD": "30"}, credits={}, overage={"USD": "4"}, api={"USD": "5"},
            compute={"USD": "6"}, ci={"USD": "7"}))

    def test_subscription_is_spread_over_adjacent_statements_once(self):
        for amount in ("100", "0.0000004", "7.123456789012"):
            self.assertEqual(sum(self.parts(amount)), Fraction(amount))
        # A bill inside the statement is never rounded.
        for name, changes in (("subscription", {}), ("credits", dict(credits="30"))):
            whole = [bill("plan", name, "0.0000004", **changes)]
            rows = [report(funding="credits"), charge("30", unit="credits")]
            self.assertEqual(run(rows, whole)["charges"][name]["known"], {"USD": "0.0000004"})

    def parts(self, amount):
        plan = [bill("plan", "subscription", amount, "2026-02-15T00:00:00Z",
                     "2026-05-15T00:00:00Z")]
        parts = []
        for start, end in (("2026-02-01", "2026-03-10"), ("2026-03-10", "2026-04-01"),
                           ("2026-04-01", "2026-06-01")):
            span = dict(start=f"{start}T00:00:00Z", end=f"{end}T00:00:00Z")
            parts.append(Fraction(run(bills=plan, settled=False, statement=span)
                                  ["charges"]["subscription"]["known"]["USD"]))
        return parts

    def test_an_invoice_replaces_the_charges_inside_it(self):
        rows = [report(funding="api"), charge("4"), report("r2", funding="api"), charge("5", "r2")]
        alone = run(rows)
        self.assertEqual(alone["total_charged"], dict(known={"USD": "9"}, may_be_incomplete=[]))
        invoiced = run(rows, [bill("metered", "api", "9.5")])
        self.assertEqual(invoiced["total_charged"]["known"], {"USD": "9.5"})
        self.assertEqual(line(invoiced, "metered")["difference"], "0.5")
        self.assertIn(("bill_difference", "metered"), flags(invoiced))
        less = run(rows, [bill("metered", "api", "8.5")])
        self.assertEqual(line(less, "metered")["difference"], "-0.5")
        exact = run(rows, [bill("metered", "api", "9")])
        self.assertEqual(flags(exact), set())
        self.assertEqual(comparison(exact, "api")["list_value_per_unit_charged"], "0.356")

    def test_some_charges_can_already_contradict_an_invoice(self):
        rows = [report(funding="api"), charge("12"), report("r2", funding="api")]
        result = run(rows, [bill("metered", "api", "10")])
        found = line(result, "metered")
        self.assertEqual((found["report_charges"], found["reports_without_charge"],
                          found["difference"]), ({"USD": "12"}, 1, "-2"))
        self.assertEqual(comparison(result, "api")["not_comparable"], ["bill_difference"])
        possible = run(rows, [bill("metered", "api", "20")])
        self.assertIsNone(line(possible, "metered")["difference"])
        self.assertEqual(flags(possible), set())

    def test_an_invoice_that_has_not_arrived_leaves_known_charges(self):
        rows = [report(funding="api"), charge("4")]
        result = run(rows, [bill("metered", "api", None, source=None)])
        self.assertEqual(result["total_charged"], dict(known={"USD": "4"},
                                                       may_be_incomplete=["missing_bill"]))
        self.assertIn(("missing_bill", "metered"), flags(result))

    def test_usage_near_two_invoices_is_not_guessed(self):
        halves = [bill("early", "api", "4", end=day(10)), bill("late", "api", "6", start=day(10))]
        first = report(funding="api", state="partial", when=day(9))
        crossing = [first, report(funding="api", sequence=1, when=day(11)), charge("5")]
        twice = [bill("one", "api", "4"), bill("two", "api", "6")]
        for rows, bills in ((crossing, halves), ([report(funding="api"), charge("5")], twice)):
            result = run(rows, bills)
            self.assertEqual(result["total_charged"], dict(known={"USD": "10"},
                                                           may_be_incomplete=["ambiguous_bill"]))
            self.assertNotIn("no_usage", {name for name, _ in flags(result)})
            self.assertEqual({row["unallocated"] for row in result["lines"] if row["bill"] in
                              ("early", "late", "one", "two")}, {"unclear_usage"})

    def test_a_bill_starts_at_its_first_instant_and_ends_before_its_last(self):
        halves = [bill("early", "api", "4", end=day(10)), bill("late", "api", "5", start=day(10))]
        result = run([report(funding="api", when=day(10)), charge("5")], halves)
        self.assertEqual(flags(result), {("no_usage", "early")})
        self.assertEqual((line(result, "early")["shares"], line(result, "late")["shares"]),
                         ({}, {"A-1": "5"}))

    def test_a_bill_that_has_not_arrived_can_still_be_the_one_that_pays(self):
        def two(category, **changes):
            return [bill("known", category, "10", **changes),
                    bill("pending", category, None, source=None, **changes)]
        rows = [report(funding="credits"), charge("50", unit="credits")]
        result = run(rows, two("credits", credits="100"))
        self.assertEqual(result["total_charged"]["known"], {"USD": "0"})
        self.assertIn(("ambiguous_bill", "codex r1"), flags(result))
        result = run([report(funding="api"), charge("5")], two("api"))
        self.assertEqual(result["total_charged"]["known"], {"USD": "10"})
        self.assertEqual(line(result, "known")["unallocated"], "unclear_usage")
        pending = [dict(row, amount=None, source=None) for row in two("api")]
        result = run([report(funding="api"), charge("5")], pending)
        self.assertEqual(result["total_charged"], dict(
            known={"USD": "5"}, may_be_incomplete=["ambiguous_bill", "missing_bill"]))

    def test_a_metered_bill_without_usage_has_no_ratio(self):
        rows = [report(funding="api", when=day(20)), charge("4")]
        result = run(rows, [bill("early", "api", "6", end=day(10))])
        self.assertIn(("no_usage", "early"), flags(result))
        row = comparison(result, "api")
        self.assertEqual((row["charged"], row["list_value_per_unit_charged"],
                          row["not_comparable"]), ({"USD": "10"}, None, ["no_usage"]))
        zero = run(rows, [bill("early", "api", "0", end=day(10))])
        self.assertEqual(comparison(zero, "api")["list_value_per_unit_charged"], "0.4")

    def test_missing_bills(self):
        cases = [
            ([report()], [], "codex r1"),
            ([report()], [bill("plan", "subscription", "1", end=day(5))], "codex r1"),
            ([report(funding="credits")], [], "codex r1"),
            ([report(funding="credits"), charge("3", unit="credits")], [], "codex r1"),
            ([report(funding="credits")], [bill("pack", "credits", "1", credits="9")], "codex r1"),
            ([report(funding="api")], [], "codex r1"),
            ([], [bill("plan", "subscription", None, source=None)], "plan"),
            ([], [bill("checks", "ci", "1", end=day(21))], "ci"),
        ]
        for rows, bills, label in cases:
            with self.subTest(label=label, bills=bills):
                result = run(rows, bills)
                self.assertIn(("missing_bill", label), flags(result))
                self.assertIn("missing_bill", result["total_charged"]["may_be_incomplete"])
        nothing = run(settled=False)
        self.assertEqual(flags(nothing), {("missing_bill", "compute"), ("missing_bill", "ci")})
        self.assertEqual(nothing["charges"]["ci"]["time_without_a_bill"], "30 days")

    def test_credits_cost_only_what_was_used(self):
        pack = bill("pack", "credits", "10", start="2026-02-01T00:00:00Z",
                    end="2027-02-01T00:00:00Z", credits="400")
        rows = [report(funding="credits"), charge("30", unit="credits"),
                report("r2", attempt="B-1", funding="credits"), charge("10", "r2", "credits")]
        result = run(rows, [pack])
        self.assertEqual(result["charges"]["credits"]["known"], {"USD": "1"})
        self.assertEqual(line(result, "pack")["shares"], {"A-1": "0.75", "B-1": "0.25"})
        self.assertEqual(run(bills=[pack])["total_charged"]["known"], {"USD": "0"})
        with self.assertRaisesRegex(ValueError, "more credits"):
            run(rows, [dict(pack, credits="39")])

    def test_unknown_funding(self):
        rows = [report(funding=None), charge("5")]
        self.assertEqual(run(rows)["total_charged"], dict(known={"USD": "5"},
                                                          may_be_incomplete=["unknown_funding"]))
        result = run(rows, [bill("metered", "api", "6"), bill("plan", "subscription", "9")])
        self.assertEqual(result["total_charged"]["known"], {"USD": "15"})
        self.assertEqual((line(result, "metered")["report_charges"],
                          line(result, "metered")["difference"]), ({"USD": "5"}, None))
        self.assertEqual({line(result, name)["unallocated"] for name in ("metered", "plan")},
                         {"unclear_usage"})
        self.assertIn("unknown_funding", comparison(result)["not_comparable"])
        # Its value stays visible, though no charge can be set beside it.
        unknown = comparison(result, None)
        self.assertEqual((unknown["charged"], unknown["list_value"]), ({}, {"USD": "1.6"}))
        self.assertIn("| codex | unknown | none known | 1.6 USD |", markdown(result))

    def test_credits_add_up_across_statements(self):
        for amount, size in (("1", 3), ("0.000001", 2), ("10", 7)):
            total = 0
            for before in range(size):
                pack = bill("pack", "credits", amount, credits=str(size),
                            credits_used_before=str(before))
                rows = [report(funding="credits"), charge("1", unit="credits")]
                total += Fraction(run(rows, [pack])["charges"]["credits"]["known"]["USD"])
            self.assertEqual(total, Fraction(amount))
        with self.assertRaisesRegex(ValueError, "more credits"):
            run(rows, [dict(pack, credits_used_before="7")])
        unknown = run(rows, [dict(pack, credits_used_before=None)])
        self.assertEqual(unknown["charges"]["credits"]["known"], {"USD": "1.428571"})
        self.assertEqual(flags(unknown), {("unknown_balance", "pack")})
        self.assertEqual(comparison(unknown, "credits")["not_comparable"], ["unknown_balance"])
        self.assertEqual(flags(run(bills=[dict(pack, credits_used_before=None)])), set())

    def test_reported_credits_count_even_when_funding_is_unknown(self):
        rows = [report(funding=None), charge("300", unit="credits")]
        pack = bill("pack", "credits", "10", credits="1000")
        result = run(rows, [pack, bill("plan", "subscription", "9")])
        self.assertEqual(result["charges"]["credits"]["known"], {"USD": "3"})
        self.assertEqual(line(result, "pack")["shares"], {"A-1": "3"})
        self.assertEqual(line(result, "plan")["unallocated"], "unclear_usage")
        self.assertIn(("unknown_funding", "codex r1"), flags(result))
        self.assertIn(("missing_bill", "codex r1"), flags(run(rows)))
        # The purchase was used, so its comparison does not say otherwise.
        self.assertEqual(comparison(result, "credits")["not_comparable"],
                         ["nothing_to_compare", "unknown_funding"])

    def test_currencies_are_not_mixed(self):
        rows = [report(), report("r2", funding="api"), charge("5", "r2", "EUR")]
        result = run(rows, [bill("plan", "subscription", "4", currency="EUR"),
                            bill("metered", "api", "7")])
        self.assertEqual(result["total_charged"]["known"], {"EUR": "4", "USD": "7"})
        self.assertIsNone(line(result, "metered")["difference"])
        self.assertIn("different_currencies", comparison(result)["not_comparable"])
        # The charge stays visible beside the invoice, and nobody converts it.
        self.assertEqual(line(result, "metered")["report_charges"], {"EUR": "5"})
        both = run([*rows, report("r3", funding="api"), charge("3", "r3")],
                   [bill("metered", "api", "7")])
        self.assertEqual((line(both, "metered")["report_charges"],
                          line(both, "metered")["difference"]), ({"EUR": "5", "USD": "3"}, None))
        self.assertIn(("bill_difference", "metered"), flags(result))
        self.assertEqual(comparison(result, "api")["not_comparable"], ["bill_difference"])


class AllocationTests(unittest.TestCase):
    rows = [report(), report("r2", attempt="B-1", usage=dict(CODEX, output_tokens=420000))]
    sessions = [session("A-1", day(5, "09:00"), day(5, "10:00")),
                session("B-1", day(5, "09:30"), day(5, "11:30"))]

    def test_each_denominator(self):
        for unit, total, shares in (("attempts", "2", ("5", "5")),
                                    ("attempt_minutes", "180", ("3.333333", "6.666667")),
                                    ("list_value", "4.8", ("3.333333", "6.666667"))):
            result = run(self.rows, [bill("plan", "subscription", "10", denominator=unit)],
                         self.sessions)
            found = line(result, "plan")
            self.assertEqual((found["denominator"]["unit"], found["denominator"]["total"]),
                             (unit, total))
            self.assertEqual(tuple(found["shares"].values()), shares)

    def test_shares_always_add_up(self):
        source = random.Random(4)
        for _ in range(500):
            total = Fraction(source.randrange(10**9), 10**source.choice((0, 2, 6, 12)))
            weights = {f"A-{index}": Fraction(source.randrange(1, 10**6), source.randrange(1, 99))
                       for index in range(source.randrange(1, 12))}
            shares = split(total, weights)
            self.assertEqual(sum(shares.values()), total)
            for name, share in shares.items():
                exact = total * weights[name] / sum(weights.values())
                self.assertLess(abs(share - exact), Fraction(1, 10**6))

    def test_every_charge_is_allocated_once_or_explained(self):
        files = (load_json(FIXTURES / f"{name}.json") for name in NAMES)
        result = reconcile(read_rows(FIXTURES / "usage.jsonl"), *files)
        for row in result["lines"]:
            shared = sum(map(Fraction, row["shares"].values()))
            self.assertEqual(shared, 0 if row["unallocated"] else Fraction(row["amount"]))
        by_attempt = sum(Fraction(amounts["USD"]) for row in result["attempts"]
                         for amounts in row["charged"].values())
        kept = sum(Fraction(row["amount"]) for row in result["lines"] if row["unallocated"])
        self.assertEqual(by_attempt + kept, Fraction(result["total_charged"]["known"]["USD"]))

    def test_unfair_divisions_are_refused(self):
        plan = [bill("plan", "subscription", "10", denominator="attempt_minutes")]
        short = [dict(DAYS, feed="codex", end=day(20)), dict(DAYS, feed="sessions")]
        cases = [
            (dict(measured=short), "unmeasured_time"),
            (dict(measured=[dict(DAYS, feed="codex")]), "unmeasured_time"),
            (dict(sessions=self.sessions[:1]), "unknown_denominator"),
            (dict(sessions=self.sessions + [session("A-1", day(6), None)]), "unknown_denominator"),
            (dict(rows=[]), "no_usage"),
        ]
        for changes, reason in cases:
            with self.subTest(reason=reason):
                result = run(**dict(dict(rows=self.rows, bills=plan, sessions=self.sessions),
                                    **changes))
                self.assertEqual(line(result, "plan")["unallocated"], reason)
        by_value = [bill("plan", "subscription", "10", denominator="list_value")]
        for changes in (dict(usage={}), dict(when=day(30), model="unpriced")):
            result = run([*self.rows, report("r3", **changes)], by_value)
            self.assertEqual(line(result, "plan")["unallocated"], "unknown_denominator")

        stale = run(self.rows, by_value, prices=[price(checked_at="2026-01-01T00:00:00Z")])
        self.assertEqual(line(stale, "plan")["unallocated"], "unknown_denominator")
        crossing = [report(state="partial", when=day(9)), report(sequence=1, when=day(11))]
        halves = [bill("early", "compute", "4", end=day(10), denominator="list_value"),
                  bill("late", "compute", "4", start=day(10), denominator="list_value")]
        result = run(crossing, halves, [session("A-1", day(9), day(11))])
        self.assertEqual({line(result, name)["unallocated"] for name in ("early", "late")},
                         {"unknown_denominator"})

    def test_every_known_provider_must_be_measured_for_a_shared_value(self):
        machines = [bill("machines", "compute", "10", denominator="list_value"),
                    bill("plan", "subscription", "1", provider="claude")]
        for extra in ([], [dict(feed="claude", start=day(1), end=day(2))]):
            measured = [dict(DAYS, feed="codex"), dict(DAYS, feed="sessions"), *extra]
            result = run(self.rows, machines, measured=measured)
            self.assertEqual(line(result, "machines")["unallocated"], "unmeasured_time")

    def test_an_unknown_session_is_not_proof_of_activity(self):
        late = [bill("machines", "compute", "10", start=day(21)),
                bill("before", "compute", "0", end=day(21))]
        sessions = [session("A-1", day(2), None), session("B-1", day(25), day(26))]
        result = run(sessions=sessions, bills=late)
        self.assertEqual(line(result, "machines")["unallocated"], "unknown_denominator")
        sessions.append(session("A-1", day(24), None))
        result = run(sessions=sessions, bills=late)
        self.assertEqual(line(result, "machines")["unallocated"], "unknown_denominator")
        # A later session of its own does prove it, though its minutes stay unknown.
        sessions.append(session("A-1", day(22), day(23)))
        for unit, shares in (("attempts", {"A-1": "5", "B-1": "5"}), ("attempt_minutes", {})):
            result = run(sessions=sessions, bills=[dict(late[0], denominator=unit), late[1]])
            self.assertEqual(line(result, "machines")["shares"], shares)

    def test_an_estimated_end_is_not_proof_of_absence(self):
        bills = [bill("machines", "compute", "10", start=day(21)),
                 bill("before", "compute", "0", end=day(21))]
        sessions = [session("A-1", day(2), None), session("B-1", day(25), day(26))]
        rows = [report(when=day(3))]
        result = run(rows, bills, sessions)
        self.assertEqual(line(result, "machines")["unallocated"], "unknown_denominator")
        # The attempt's next session shows that the first one had ended.
        result = run(rows, bills, [*sessions, session("A-1", day(4), day(5))])
        self.assertEqual(line(result, "machines")["shares"], {"B-1": "10"})

    def test_a_session_of_no_length_still_shows_who_was_active(self):
        moment = session("A-1", day(5), day(5))
        for unit, shares in (("attempts", {"A-1": "10"}), ("attempt_minutes", {})):
            result = run(bills=[bill("machines", "compute", "10", denominator=unit)],
                         sessions=[moment])
            self.assertEqual(line(result, "machines")["shares"], shares)

    def test_sessions_decide_who_used_shared_machines(self):
        bills = [bill("machines", "compute", "10", start=day(11), end=day(21))]
        measured = [dict(DAYS, feed="codex", end=day(11)), dict(DAYS, feed="sessions")]
        sessions = [session("A-1", day(15), day(16))]
        # The sessions feed is complete, so a provider that was not measured changes nothing.
        result = run(bills=bills, sessions=sessions, measured=measured)
        self.assertEqual(line(result, "machines")["shares"], {"A-1": "10"})
        # Usage outside its attempt's sessions shows that the feed was not complete after all.
        for unit in ("attempts", "attempt_minutes", "list_value"):
            shared = [dict(bills[0], denominator=unit)]
            for rows in ([report(attempt="B-1", when=day(15))], [report(when=day(18))]):
                result = run(rows, shared, sessions)
                self.assertEqual(line(result, "machines")["unallocated"], "unknown_denominator")
            result = run([report(when=day(16))], shared, sessions)
            self.assertEqual(line(result, "machines")["shares"], {"A-1": "10"})
        plan = [bill("plan", "subscription", "1", denominator="attempt_minutes")]
        result = run([report(when=day(18))], plan, sessions)
        self.assertEqual(line(result, "plan")["unallocated"], "unknown_denominator")

    def test_any_usage_outside_sessions_stops_a_plan_split_by_minutes(self):
        plan = [bill("plan", "subscription", "10", denominator="attempt_minutes",
                     start=day(5), end=day(6))]
        sessions = [session(name, day(5, "09:00"), day(5, "10:00")) for name in ("A-1", "B-1")]
        measured = [dict(DAYS, feed=name) for name in ("codex", "grok", "sessions")]
        grok = dict(client="grok-chat", usage={})
        whole, halves = ({}, "unknown_denominator"), ({"A-1": "5", "B-1": "5"}, None)
        for other, when, expected in (
                (dict(funding="api"), day(5, "13:00"), whole),  # the same provider
                (dict(funding="credits"), day(5, "13:00"), whole),
                (grok, day(5, "13:00"), whole),  # another provider
                (dict(funding="api"), day(5, "09:45"), halves),  # inside its session
                (grok, day(5, "09:45"), halves),
                (dict(funding="api"), day(7), halves)):  # after the bill's period
            with self.subTest(other=other, when=when):
                rows = [*self.rows, report("r3", when=when, **other)]
                found = line(run(rows, plan, sessions, measured=measured), "plan")
                self.assertEqual((found["shares"], found["unallocated"]), expected)
        # Equal shares do not rest on session time.
        rows = [*self.rows, report("r3", funding="api", when=day(5, "13:00"))]
        equal = run(rows, [dict(plan[0], denominator="attempts")], sessions, measured=measured)
        self.assertEqual(line(equal, "plan")["shares"], halves[0])

    def test_shared_value_also_needs_sessions(self):
        for category in ("compute", "ci"):
            shared = [bill("shared", category, "10", denominator="list_value")]
            result = run([report()], shared, measured=[dict(DAYS, feed="codex")])
            self.assertEqual(line(result, "shared")["unallocated"], "unmeasured_time")
            result = run([report()], shared)
            self.assertEqual(line(result, "shared")["unallocated"], "unknown_denominator")
            result = run(self.rows, shared, self.sessions)
            self.assertEqual(line(result, "shared")["shares"],
                             {"A-1": "3.333333", "B-1": "6.666667"})

    def test_snapshots_around_a_bill_do_not_prove_activity_inside_it(self):
        rows = [report(state="partial", when=day(5)), report(sequence=1, when=day(25))]
        for unit in ("attempts", "attempt_minutes"):
            bills = [bill("machines", "compute", "10", start=day(10), end=day(20),
                          denominator=unit)]
            sessions = [session("B-1", day(15), day(16))]
            result = run(rows, bills, sessions)
            self.assertEqual(line(result, "machines")["unallocated"], "unknown_denominator")
            sessions.append(session("A-1", day(15), day(16)))
            result = run(rows, bills, sessions)
            self.assertEqual(line(result, "machines")["shares"], {"A-1": "5", "B-1": "5"})

    def test_shared_machines_count_attempts_without_usage(self):
        machines = bill("machines", "compute", "9", denominator="attempt_minutes")
        result = run(self.rows[:1], [machines], self.sessions)
        self.assertEqual(line(result, "machines")["shares"], {"A-1": "3", "B-1": "6"})


class SessionTests(unittest.TestCase):
    def windows(self, sessions, rows=()):
        return run(rows, sessions=sessions)["windows"]["sessions"]

    def test_overlapping_sessions(self):
        both = [session("A-1", day(5, "09:00"), day(5, "11:00")),
                session("B-1", day(5, "10:00"), day(5, "12:00"))]
        self.assertEqual(self.windows(both)["measured"],
                         dict(sessions=2, attempt_minutes="240", clock_minutes="180"))
        inside = [both[0], session("B-1", day(5, "09:30"), day(5, "10:00"))]
        self.assertEqual(self.windows(inside)["measured"],
                         dict(sessions=2, attempt_minutes="150", clock_minutes="120"))
        touching = [both[0], session("B-1", day(5, "11:00"), day(5, "12:00"))]
        self.assertEqual(self.windows(touching)["measured"],
                         dict(sessions=2, attempt_minutes="180", clock_minutes="180"))

    def test_an_attempt_does_not_overlap_itself(self):
        same = [session("A-1", day(5, "09:00"), day(5, "11:00")),
                session("A-1", day(5, "10:00"), day(5, "12:00"))]
        self.assertEqual(self.windows(same)["measured"],
                         dict(sessions=2, attempt_minutes="180", clock_minutes="180"))

    def test_usage_seen_by_two_overlapping_sessions_counts_once(self):
        sessions = [session("A-1", day(5, "09:00"), day(5, "11:00")),
                    session("A-1", day(5, "09:15"), day(5, "10:00"))]
        plan = [bill("plan", "subscription", "1")]
        self.assertEqual(comparison(run([report(), report()], plan, sessions)),
                         comparison(run([report()], plan, sessions)))
        with self.assertRaisesRegex(ValueError, "conflicting usage"):
            run([report(), report(attempt="B-1")], plan)

    def test_an_open_session_is_estimated_apart(self):
        rows = [report(when=day(5, "10:30")), report("r2", when=day(6, "09:00"))]
        closed = session("B-1", day(5, "09:00"), day(5, "10:00"))
        again = session("A-1", day(6, "08:00"), day(6, "10:00"))
        found = self.windows([closed, session("A-1", day(5, "09:00"), None), again], rows)
        # Usage on the next day belongs to the later session.
        self.assertEqual(found["measured"], dict(sessions=2, attempt_minutes="180",
                                                 clock_minutes="180"))
        self.assertEqual(found["estimated"], dict(sessions=1, attempt_minutes="90",
                                                  clock_minutes="30"))

    def test_an_open_session_without_usage_is_unknown(self):
        result = run(sessions=[session("A-1", day(5, "09:00"), None)])
        self.assertEqual(result["windows"]["sessions"]["unknown_sessions"], 1)
        self.assertEqual(result["windows"]["sessions"]["estimated"],
                         dict(sessions=0, attempt_minutes="0", clock_minutes="0"))
        self.assertIn(("unknown_session", "A-1"), flags(result))

    def test_overlapping_measured_windows(self):
        windows = [dict(feed="codex", start=day(1), end=day(12)),
                   dict(feed="codex", start=day(8), end=day(16)),
                   dict(DAYS, feed="sessions", start="2026-01-01T00:00:00Z")]
        feeds = run(measured=windows)["windows"]["feeds"]
        self.assertEqual(feeds, [
            dict(feed="codex", measured="15 days", unmeasured="15 days"),
            dict(feed="sessions", measured="30 days", unmeasured="0 days")])
        minute = [dict(feed="codex", start=day(1), end=day(1, "00:01"))]
        self.assertEqual(run(measured=minute)["windows"]["feeds"][0]["measured"], "60 seconds")

    def test_only_sessions_in_measured_time_are_counted(self):
        outside = [session("B-1", "2026-04-01T00:00:00Z", "2026-04-02T00:00:00Z"),
                   session("B-1", "2026-04-03T00:00:00Z", None),
                   session("B-1", "2026-02-01T00:00:00Z", "2026-02-02T00:00:00Z"),
                   session("C-1", "2026-02-01T00:00:00Z", None),
                   session("C-1", "2026-02-03T00:00:00Z", "2026-02-04T00:00:00Z"),
                   session("D-1", day(20), day(21)), session("E-1", day(20), None)]
        across = session("A-1", "2026-02-28T23:00:00Z", day(1, "01:00"))
        measured = [dict(DAYS, feed="codex"), dict(DAYS, feed="sessions", end=day(15))]
        result = run(sessions=[across, *outside], measured=measured)
        self.assertEqual(result["windows"]["sessions"], dict(
            measured=dict(sessions=1, attempt_minutes="60", clock_minutes="60"),
            estimated=dict(sessions=0, attempt_minutes="0", clock_minutes="0"),
            unknown_sessions=0))
        self.assertEqual([row["attempt"] for row in result["attempts"]], ["A-1"])
        self.assertEqual(flags(result), {("unmeasured_time", "sessions")})


class ValueTests(unittest.TestCase):
    tier = dict(above_input=1000, per_million=dict(uncached_input="2", cached_input="0.2",
                                                   cache_write="2.5", output="10"))
    plan = [bill("plan", "subscription", "1")]

    def value(self, *rows, **changes):
        """Return the list value, or the value at a stale rate, with this report's flags."""
        result = run(rows, self.plan, **changes)
        row = comparison(result)
        return (row["list_value"].get("USD") or row["list_value_at_stale_rates"].get("USD"),
                {name for name, _ in flags(result)})

    def test_matches_the_usage_module_for_flat_rates(self):
        prices = json.loads((usage_module.FIXTURES / "prices.json").read_text())["prices"]
        rows = read_rows(usage_module.FIXTURES / "reports.jsonl")
        expected = {}
        for record in normalize(rows, prices):
            found = record["list_price_estimate"]
            if found:
                key = record["provider"], record["funding"]
                expected[key] = expected.get(key, 0) + Fraction(found["amount"])
        span = dict(start="2026-01-01T00:00:00Z", end="2026-03-01T00:00:00Z")
        result = reconcile(rows, dict(statement=span, rate_max_age_days=60, bills=[]), dict(
            measured=[dict(span, feed=name) for name in ("claude", "codex", "gemini", "grok")],
            sessions=[], single_requests=[]), dict(prices=[
                dict(entry, checked_at=span["start"], context_tiers=[]) for entry in prices]))
        self.assertEqual({(row["provider"], row["funding"]): Fraction(row["list_value"]["USD"])
                          for row in result["comparisons"] if row["list_value"]}, expected)

    def test_cache_reads_and_writes_have_their_own_rates(self):
        usage = dict(input_tokens=1000000, cached_input_tokens=500000,
                     cache_write_input_tokens=200000, output_tokens=100000)
        # 0.3*1 + 0.5*0.1 + 0.2*1.25 + 0.1*5
        self.assertEqual(self.value(report(usage=usage)), ("1.1", set()))

    def test_context_tiers(self):
        def cost(sent, single):
            usage = dict(CODEX, input_tokens=sent, cached_input_tokens=0, output_tokens=0)
            higher = dict(self.tier, above_input=5000, per_million=dict(
                self.tier["per_million"], uncached_input="3"))
            return self.value(report(usage=usage), single=("r1",) if single else (),
                              prices=[price(context_tiers=[self.tier, higher])])
        self.assertEqual(cost(1000, False), ("0.001", set()))  # no request can be larger
        self.assertEqual(cost(1000, True), ("0.001", set()))
        self.assertEqual(cost(1001, False), (None, {"unknown_tier"}))
        self.assertEqual(cost(1001, True), ("0.002002", set()))
        self.assertEqual(cost(5001, True), ("0.015003", set()))

    def test_unknown_splits(self):
        for name in ("cached_input_tokens", "cache_write_input_tokens", "output_tokens"):
            self.assertEqual(self.value(report(usage=dict(CODEX, **{name: None}))),
                             (None, {"unknown_split"}))
        self.assertEqual(self.value(report(usage=dict(CODEX, input_tokens=None)),
                                    prices=[price(context_tiers=[self.tier])]),
                         (None, {"unknown_split", "unknown_tier"}))

    def test_stale_and_missing_rates(self):
        def checked(date):
            return dict(prices=[price(checked_at=f"{date}T09:30:00Z")])
        self.assertEqual(self.value(report(), **checked("2026-01-04")), ("1.6", set()))
        self.assertEqual(self.value(report(), **checked("2026-01-03")), ("1.6", {"stale_rate"}))
        stale = comparison(run([report()], self.plan, **checked("2026-01-03")))
        self.assertEqual((stale["list_value"], stale["list_value_at_stale_rates"]),
                         ({}, {"USD": "1.6"}))
        for row, changes, flag in (
                (report(usage=dict(CODEX, cached_input_tokens=None)), {}, "unknown_split"),
                (report(), dict(context_tiers=[self.tier]), "unknown_tier"),
                (report(state="partial"), {}, "partial"),
                (report(), dict(per_million=dict(output="5")), "no_rate")):
            old = [price(checked_at="2026-01-01T00:00:00Z", **changes)]
            self.assertEqual(self.value(row, prices=old), (None, {flag, "stale_rate"}))
        self.assertEqual(self.value(report(usage=dict(CODEX, cached_input_tokens=None)),
                                    prices=[price(context_tiers=[self.tier])]),
                         (None, {"unknown_split", "unknown_tier"}))
        self.assertEqual(self.value(report(usage=dict(CODEX, cached_input_tokens=None)),
                                    prices=[]), (None, {"unknown_split", "no_rate"}))
        self.assertEqual(self.value(report(), prices=[]), (None, {"no_rate"}))
        self.assertEqual(self.value(report(), prices=[price(per_million=dict(output="5"))]),
                         (None, {"no_rate"}))
        change = [price(effective_to=day(5)), price(effective_from=day(5))]
        self.assertEqual(self.value(report(when=day(4), state="partial"), report(sequence=1),
                                    prices=change), (None, {"rate_change"}))

    def test_only_counts_that_occur_need_a_rate(self):
        # Nothing was written to the cache, so the missing lifetime split does not matter.
        usage = dict(input_tokens=1000000, cache_read_input_tokens=0,
                     cache_creation_input_tokens=0, output_tokens=0)
        claude = dict(measured=[dict(DAYS, feed="claude"), dict(DAYS, feed="sessions")])
        result = run([report(client="claude-messages", usage=usage)],
                     [dict(self.plan[0], provider="claude")], prices=[price(provider="claude")],
                     **claude)
        self.assertEqual((flags(result), comparison(result)["list_value"]), (set(), {"USD": "1"}))
        hourly = price(per_million=dict(price()["per_million"], cache_write_1h="2"))
        self.assertEqual(self.value(report(), prices=[hourly]), ("1.6", set()))
        # All of the input was written to the cache, so no ordinary rate is needed.
        written = dict(input_tokens=1000000, cached_input_tokens=0,
                       cache_write_input_tokens=1000000, output_tokens=0)
        self.assertEqual(self.value(report(usage=written), prices=[price(
            per_million=dict(cache_write="1.25"))]), ("1.25", set()))

    def test_a_priced_count_that_a_client_does_not_report_is_unknown(self):
        usage = dict(prompt_tokens=10, prompt_tokens_details=dict(cached_tokens=0),
                     completion_tokens=0, completion_tokens_details=dict(reasoning_tokens=0),
                     total_tokens=10)
        result = run([report(client="grok-chat", usage=usage)],
                     [dict(self.plan[0], provider="grok")], prices=[price(provider="grok")],
                     measured=[dict(DAYS, feed="grok"), dict(DAYS, feed="sessions")])
        self.assertEqual(flags(result), {("unknown_split", "grok r1")})

    def test_every_pricing_problem_is_reported(self):
        no_output = price(per_million=dict(uncached_input="1", cached_input="0.1",
                                           cache_write="1.25"))
        hidden = report(usage=dict(CODEX, cached_input_tokens=None))
        self.assertEqual(self.value(hidden, prices=[no_output]),
                         (None, {"unknown_split", "no_rate"}))
        first = report(when=day(4), state="partial")
        old = price(effective_to=day(5), checked_at="2026-01-01T00:00:00Z")
        self.assertEqual(self.value(first, report(sequence=1), prices=[
            old, price(effective_from=day(5))]), (None, {"rate_change", "stale_rate"}))
        self.assertEqual(self.value(first, report(sequence=1), prices=[
            price(effective_from=day(5))]), (None, {"no_rate"}))
        low = report(sequence=1, state="partial", usage=dict(CODEX, input_tokens=1500000))
        self.assertEqual(self.value(first, low), (None, {"counter_reset", "partial"}))

    def test_counter_resets(self):
        low = dict(CODEX, input_tokens=1500000)
        rows = [report(), report(usage=low, sequence=1), report("r2")]
        for order in (rows, rows[::-1], rows * 2):
            self.assertEqual(self.value(*order), ("1.6", {"counter_reset"}))
        result = run([dict(row, funding="api") for row in rows[:2]] + [charge("3")])
        self.assertEqual(result["total_charged"]["known"], {"USD": "3"})
        self.assertEqual(comparison(result, "api")["not_comparable"],
                         ["counter_reset", "nothing_to_compare"])
        with self.assertRaisesRegex(ValueError, "changes"):
            run([rows[0], dict(rows[1], attempt="B-1")])
        with self.assertRaisesRegex(ValueError, "contradict"):
            run([report(usage=dict(CODEX, cached_input_tokens=9000000)), rows[1]])

    def test_funding_from_before_a_reset_still_counts(self):
        low = dict(CODEX, input_tokens=1500000)
        rows = [report(funding="api"), report(funding="allowance", sequence=1, usage=low)]
        result = run(rows + rows, self.plan)
        self.assertEqual(flags(result), {("counter_reset", "codex r1"),
                                         ("unknown_funding", "codex r1")})
        self.assertEqual(result["total_charged"]["may_be_incomplete"], ["unknown_funding"])
        self.assertEqual(run([*rows, charge("3")])["total_charged"]["known"], {"USD": "3"})
        with self.assertRaisesRegex(ValueError, "does not match its funding"):
            run([*rows, charge("3", unit="credits")])
        lower = dict(low, input_tokens=1400000)
        silent = [rows[1], dict(rows[1], sequence=2, funding=None, usage=lower)]
        self.assertEqual(comparison(run(silent, self.plan))["reports"], 1)

    def test_a_restarted_cost_counter_is_not_a_bill(self):
        def grok(sequence, ticks):
            return report(client="grok-chat", funding="api", sequence=sequence,
                          usage=dict(cost_in_usd_ticks=ticks))
        result = run([grok(0, 5 * 10**10), grok(1, 10**10)],
                     measured=[dict(DAYS, feed=name) for name in ("grok", "sessions")])
        self.assertEqual({name for name, _ in flags(result)},
                         {"counter_reset", "missing_bill", "no_rate", "unknown_split"})
        self.assertEqual(result["total_charged"]["known"], {"USD": "0"})

    def test_a_lower_final_claude_count_is_not_a_reset(self):
        start = dict(input_tokens=7, cache_read_input_tokens=0, cache_creation_input_tokens=0,
                     output_tokens=9)
        rows = [report(client="claude-messages", usage=start, state="partial"),
                report(client="claude-messages", usage=dict(output_tokens=2), sequence=1)]
        result = run(rows, measured=[dict(DAYS, feed="claude")], prices=[price(provider="claude")])
        self.assertEqual(comparison(result)["list_value"], {"USD": "0.000017"})

    def test_partial_reports_have_no_value(self):
        self.assertEqual(self.value(report(state="partial")), (None, {"partial"}))

    def test_ratios_keep_three_digits(self):
        for amount, ratio in (("0.13", "12.3"), ("1.2", "1.33"), ("1000000", "0.0000016"),
                              ("0.001", "1600")):
            plan = [bill("plan", "subscription", amount)]
            self.assertEqual(comparison(run([report()], plan))["list_value_per_unit_charged"],
                             ratio)

    def test_a_ratio_needs_complete_evidence(self):
        self.assertEqual(comparison(run([report()], self.plan))["list_value_per_unit_charged"],
                         "1.6")
        short = [dict(DAYS, feed="codex", end=day(20))]
        for changes, reason in ((dict(measured=short), "unmeasured_time"),
                                (dict(prices=[]), "no_rate"), (dict(bills=[]), "missing_bill"),
                                (dict(bills=[bill("plan", "subscription", "0")]),
                                 "nothing_to_compare")):
            row = comparison(run(**dict(dict(rows=[report()], bills=self.plan), **changes)))
            self.assertIsNone(row["list_value_per_unit_charged"])
            self.assertIn(reason, row["not_comparable"])


class ScenarioTests(unittest.TestCase):
    plan = dict(days=30, volume=dict(same="1", double="2"), subscriptions=[
        dict(provider="codex", amount="20", currency="USD")],
        scales_with_volume=["api"], steady=["credits", "overage", "compute", "ci"])

    def test_rates_use_the_days_that_were_observed(self):
        rows = [report(funding="api"), charge("4")]
        bills = [bill("machines", "compute", "6", end=day(16))]
        measured = [dict(DAYS, feed="codex", end=day(11)), dict(DAYS, feed="sessions")]
        same, double = run(rows, bills, measured=measured, scenario=self.plan)["scenario"]["cases"]
        # 4 over 10 measured days, 6 over 15 billed days and a list value of 1.6 over 10 days.
        self.assertEqual((same["charged"]["api"], same["charged"]["compute"],
                          same["total_charged"]), ({"USD": "12"}, {"USD": "12"}, {"USD": "44"}))
        self.assertEqual((double["charged"]["api"], double["charged"]["compute"],
                          double["total_charged"]), ({"USD": "24"}, {"USD": "12"}, {"USD": "56"}))
        self.assertEqual([case["list_value"][0]["amount"] for case in (same, double)],
                         [{"USD": "4.8"}, {"USD": "9.6"}])

    def test_credits_are_known_only_for_measured_days(self):
        rows = [report(funding="credits"), charge("40", unit="credits")]
        measured = [dict(DAYS, feed="codex", end=day(11)), dict(DAYS, feed="sessions")]
        result = run(rows, [bill("pack", "credits", "10", credits="400")], measured=measured,
                     scenario=self.plan)
        self.assertEqual(result["charges"]["credits"]["known"], {"USD": "1"})
        self.assertEqual(result["scenario"]["cases"][0]["charged"]["credits"], {"USD": "3"})

    def test_published_assumptions_reproduce_the_estimate(self):
        rows = [report(funding="api", when=day(5)), charge("100")]
        measured = [dict(DAYS, feed="sessions"), dict(feed="codex", start=day(5),
                                                      end=day(5, "00:01"))]
        result = run(rows, measured=measured,
                     scenario=dict(self.plan, volume=dict(tiny="0.004")))
        plan, text = result["scenario"], markdown(result)
        case, rate = plan["cases"][0], next(row for row in plan["assumptions"]["charge_rates"]
                                            if row["category"] == "api")
        self.assertEqual((case["volume"], rate["seconds"]), ("0.004", "60"))
        self.assertEqual(Fraction(case["charged"]["api"]["USD"]), Fraction(rate["amount"])
                         * 30 * 86400 / int(rate["seconds"]) * Fraction(case["volume"]))
        self.assertIn("100 USD per 60 seconds", text)

    def test_time_with_a_missing_invoice_does_not_dilute_a_rate(self):
        rows = [report(funding="api", when=day(5)), report("r2", funding="api", when=day(20))]
        bills = [bill("early", "api", "10", end=day(11)),
                 bill("late", "api", None, start=day(11), source=None)]
        plan = run(rows, bills, scenario=self.plan)["scenario"]
        rate = plan["assumptions"]["charge_rates"][0]
        self.assertEqual((rate["amount"], rate["time"]), ("10", "10 days"))
        self.assertEqual(plan["cases"][0]["charged"]["api"], {"USD": "30"})
        self.assertEqual(plan["assumptions"]["charges_known_only_in_part"], [])
        # A charge reported while its invoice is missing belongs to the time left out.
        plan = run([*rows, charge("7", "r2")], bills, scenario=self.plan)["scenario"]
        self.assertEqual(plan["cases"][0]["charged"]["api"], {"USD": "30"})
        # A charge that reaches into that time cannot be cut, so the rest is a lower bound.
        crossing = [report(funding="api", when=day(5), state="partial"),
                    report(funding="api", when=day(20), sequence=1), charge("4")]
        result = run(crossing, bills[1:], scenario=self.plan)
        self.assertEqual(result["total_charged"]["known"], {"USD": "4"})
        self.assertTrue(result["scenario"]["cases"][0]["total_is_a_lower_bound"])

    def test_unknown_costs_make_a_lower_bound(self):
        api = [dict(category="api", provider="codex")]
        usage = [report(funding="api")]
        for rows, bills, partial in (
                (usage, [], api), (usage, [bill("all", "api", None, source=None)], api),
                (usage, [bill("one", "api", "1"), bill("two", "api", None, source=None)], api),
                ([], [bill("one", "api", "1"), bill("two", "api", None, source=None)], api),
                ([], [bill("machines", "compute", None, source=None)],
                 [dict(category="compute", provider=None)]),
                (usage, [bill("one", "api", "1")], [])):
            result = run(rows, bills, scenario=self.plan)
            plan = result["scenario"]
            self.assertEqual(plan["assumptions"]["charges_known_only_in_part"], partial)
            self.assertEqual(plan["cases"][0]["total_is_a_lower_bound"], bool(partial))
            self.assertEqual("at least" in markdown(result), bool(partial))
        # The charge shows what paid, so no other category becomes uncertain.
        plan = run([report(funding=None), charge("5")], scenario=self.plan)["scenario"]
        self.assertEqual(plan["assumptions"]["charges_known_only_in_part"], [])
        rows = [report(funding=None), charge("5", unit="credits")]
        plan = run(rows, scenario=self.plan)["scenario"]
        self.assertEqual([row["category"] for row in
                          plan["assumptions"]["charges_known_only_in_part"]],
                         ["credits", "overage"])
        plan = run([report(funding=None)], scenario=self.plan)["scenario"]
        self.assertEqual(len(plan["assumptions"]["charges_known_only_in_part"]), 3)
        pack = [bill("pack", "credits", "10", credits="100")]
        plan = run(bills=pack, measured=[dict(DAYS, feed="sessions")],
                   scenario=self.plan)["scenario"]
        self.assertEqual([row["category"] for row in
                          plan["assumptions"]["charges_known_only_in_part"]],
                         ["credits", "overage", "api"])

    def test_small_charges_do_not_vanish(self):
        rows = [report(funding="api"), charge("0.0000004")]
        cases = run(rows, scenario=self.plan)["scenario"]["cases"]
        self.assertEqual([case["charged"]["api"]["USD"] for case in cases],
                         ["0.0000004", "0.0000008"])

    def test_no_usage_and_no_bills(self):
        old = dict(feed="sessions", start="2026-02-01T00:00:00Z", end=day(1))
        plan = run(measured=[dict(DAYS, feed="codex"), old], scenario=self.plan)["scenario"]
        self.assertEqual(plan["assumptions"]["charges_known_only_in_part"], [])
        result = run(scenario=self.plan)
        self.assertIn("Nothing is flagged.", markdown(result))
        self.assertEqual(result["scenario"]["cases"][0]["total_charged"], {"USD": "20"})
        self.assertIn("No list value is known.", markdown(result))

    def test_assumptions_must_be_complete(self):
        for changes in (dict(days=0), dict(volume={}), dict(volume=None), dict(steady=["ci"]),
                        dict(scales_with_volume=["api", "ci"]), dict(subscriptions=None),
                        dict(volume=dict(same=1))):
            with self.assertRaises(ValueError):
                run(scenario=dict(self.plan, **changes))


class InputTests(unittest.TestCase):
    def test_bad_bills(self):
        good = bill("plan", "subscription", "1")
        absent = {name: value for name, value in good.items() if name != "amount"}
        for bills in ([absent], [dict(good, amount=1)], [dict(good, amount="-1")],
                      [dict(good, category="other")], [dict(good, provider=None)],
                      [dict(good, denominator=None)], [dict(good, denominator="tokens")],
                      [dict(good, currency="usd")], [dict(good, end=good["start"])],
                      [dict(good, source=None)], [good, dict(good, amount="2")],
                      [good, dict(good, id="copy")],  # the same invoice line entered twice
                      [dict(good, start="2026-04-01T00:00:00Z", end="2026-05-01T00:00:00Z")],
                      [bill("metered", "api", "1", end="2026-04-01T00:00:00Z")],
                      [bill("pack", "credits", "1")],
                      [bill("pack", "credits", "1", credits="9", credits_used_before=1)],
                      [bill("pack", "credits", "1", credits="0")],
                      [bill("machines", "compute", "1", provider="codex")], [None]):
            with self.subTest(bills=bills), self.assertRaises(ValueError):
                run(settled=False, bills=bills)
        with self.assertRaises(ValueError):
            run(rate_max_age_days=0)

    def test_bad_activity_and_rates(self):
        for changes in (
            dict(sessions=[session("A-1", day(5), day(4))]), dict(single=["missing"]),
            dict(sessions=[dict(attempt="A-1", start=day(5))]),
            dict(measured=[dict(DAYS, feed="other")]), dict(prices=[price(checked_at=None)]),
            dict(prices=[price(context_tiers=None)]),
            dict(prices=[price(context_tiers=[ValueTests.tier] * 2)]),
            dict(prices=[price(context_tiers=[dict(ValueTests.tier,
                                                   per_million=dict(output="1"))])]),
            dict(rows=[report(when=DAYS["end"])]),
            dict(rows=[report()], measured=[dict(DAYS, feed="codex", end=day(3))]),
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                run(**changes)

    def test_failures_repeat_no_input(self):
        command = [sys.executable, str(Path(__file__).with_name("reconcile.py"))]
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder, "CANARY.json")
            for content in ('{"statement": "CANARY"}', '["CANARY"]', "CANARY", "null", "{}"):
                path.write_text(content, encoding="utf-8")
                for name in (*NAMES, "usage"):
                    self.check_failure([*command, f"--{name}", str(path)])
            path.write_text('{"days": 30, "volume": {"CANARY": 1}}', encoding="utf-8")
            self.check_failure([*command, "--scenario", str(path)])
            self.check_failure([*command, "--usage", str(Path(folder, "CANARY-absent"))])
        self.check_failure([*command, "--CANARY"])

    def check_failure(self, command):
        done = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual((done.returncode, done.stdout), (1, ""))
        self.assertRegex(done.stderr, r"\Aerror: [^\n]+\n\Z")
        self.assertNotIn("CANARY", done.stderr)


if __name__ == "__main__":
    unittest.main()
