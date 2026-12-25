import contextlib
import io
import json
import socket
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from itertools import permutations
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from providers.budget import replay
from providers.budget.guard import BudgetedClient, attempt_key, budgeted
from providers.budget.ledger import Ledger, Proposal
from providers.budget.policy import parse_policy
from providers.budget.replay import api, ledger, policy, spend

from clients import fake_clients  # noqa: E402  (replay put providers/ on the path)
from config import parse_config  # noqa: E402
from contract import FALLBACK_CAUSES  # noqa: E402
from dry_run import available, fixture, implement  # noqa: E402
from selection import run  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]


def plan(key, run="run-1", maximum=1):
    return Proposal(key, run, "claude-plan", "subscription", "claude-window", maximum, 60)


class LedgerCase(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def book(self, **changes):
        return ledger(self.root, **changes)

    def start(self, book, proposal):
        self.assertEqual(book.reserve(proposal).reason, "reserved")
        self.assertEqual(book.start(proposal.key).reason, "started")

    def refused(self, decision, reason):
        self.assertFalse(decision)
        self.assertEqual(decision.reason, reason)

    def review(self, book, key):
        self.assertTrue(book.review(key, book.attempt(key)["version"]))

    def cash(self, book):
        return book.summary()["cash"]["committed"]

    def grant(self, book, name="launch-credit"):
        return book.summary()["grants"][name]["committed"]


class AuthorizationTests(LedgerCase):
    def test_paid_routes_default_to_disabled(self):
        row = json.loads(policy())
        del row["allow_paid_routes"]
        book = self.book()
        book.configure(json.dumps(row))
        self.refused(book.reserve(api("a")), "paid_routes_disabled")
        self.refused(book.reserve(api("a", "launch-credit")), "paid_routes_disabled")
        self.assertTrue(book.reserve(plan("b")))

    def test_nothing_is_allowed_before_a_policy_is_set(self):
        book = Ledger(self.root / "empty.sqlite")
        book.advance("2026-01-01T00:00:00Z")
        with self.assertRaises(ValueError):
            book.reserve(api("a"))

    def test_zero_budget(self):
        self.refused(self.book(limits={}).reserve(api("a", maximum=1)), "over_run_limit")
        book = self.book(limits={"cash": {"per_run_cents": 100}})
        self.refused(book.reserve(api("a", maximum=1)), "over_monthly_limit")
        # A zero cash budget says nothing about credits, which have their own limits.
        self.refused(book.reserve(api("a", "launch-credit", 1)), "over_run_limit")

    def test_route_and_funding_need_explicit_authorization(self):
        book = self.book()
        self.refused(book.reserve(replace(api("a"), route="grok-api")), "route_not_authorized")
        self.refused(book.reserve(replace(api("a"), access="subscription")), "access_mismatch")
        self.refused(book.reserve(replace(plan("a"), funding="cash")), "funding_not_authorized")
        self.refused(book.reserve(api("a", maximum=51)), "over_attempt_limit")

    def test_a_maximum_is_required(self):
        for maximum in (None, 0, -1, 1.5, True, "50", 10**13):
            with self.subTest(maximum=maximum), self.assertRaises(ValueError):
                api("a", maximum=maximum)

    def test_credit_must_be_eligible_for_the_route(self):
        row = json.loads(policy())
        row["grants"]["launch-credit"]["routes"] = ["codex-api"]
        book = self.book()
        book.configure(json.dumps(row))
        self.refused(book.reserve(api("a", "launch-credit")), "grant_not_eligible")

    def test_start_applies_the_current_policy(self):
        book = self.book()
        book.reserve(api("a"))
        Ledger(book.path).configure(policy(allow_paid_routes=False))
        self.refused(book.start("a"), "paid_routes_disabled")
        self.assertEqual(self.cash(book), 50)
        book.cancel("a")
        self.assertEqual(self.cash(book), 0)

    def test_unsafe_policies_are_errors(self):
        good = json.loads(policy())
        cases = [
            {"version": 2}, {"version": True}, {"allow_paid_routes": "yes"}, {"surprise": 1},
            {"limits": {"cash": {"per_run_cents": -1}}}, {"limits": {"allowance": {}}},
            {"grants": {}},  # the routes still name them
            {"grants": dict(good["grants"], cash=good["grants"]["launch-credit"])},
            {"routes": {"claude-plan": {"access": "subscription", "funding": {"cash": 5}}}},
            {"routes": {"claude-plan": {"access": "subscription", "funding": {"launch-credit": 5}}}},
            {"routes": {"claude-api": {"access": "metered_api", "funding": {"claude-window": 1}}}},
            {"routes": {"claude-api": {"access": "metered_api", "funding": {"cash": 0}}}},
        ]
        for change in cases:
            with self.subTest(change=change), self.assertRaises(ValueError):
                parse_policy(json.dumps(dict(good, **change)))
        with self.assertRaises(ValueError):
            parse_policy('{"version": 1, "routes": {}, "routes": {}}')

    def test_a_grant_keeps_its_meaning(self):
        book = self.book()
        row = json.loads(policy())
        row["grants"]["claude-window"]["unit"] = "requests"
        with self.assertRaises(ValueError):
            book.configure(json.dumps(row))


class GrantTests(LedgerCase):
    def test_exhausted_credit_does_not_become_cash(self):
        book = self.book()
        self.assertTrue(book.reserve(api("a", "launch-credit")))
        self.refused(book.reserve(api("b", "launch-credit")), "grant_exhausted")
        self.assertEqual((self.grant(book), self.cash(book)), (50, 0))
        # Cash was available all along. It takes a separate, explicit proposal.
        self.assertTrue(book.reserve(api("b")))

    def test_credit_must_outlast_the_attempt(self):
        book = self.book(now="2026-02-14T23:59:00Z")
        self.refused(book.reserve(api("a", "launch-credit", lasts=61)), "grant_expires_too_soon")
        self.assertTrue(book.reserve(api("a", "launch-credit", lasts=60)))
        book.advance("2026-02-14T23:59:01Z")
        self.refused(book.start("a"), "grant_expires_too_soon")
        book.advance("2026-02-15T00:00:00Z")
        self.refused(book.reserve(api("b", "launch-credit")), "grant_expired")

    def test_credit_limits_apply_across_grants(self):
        row = json.loads(policy())
        row["grants"]["second"] = dict(row["grants"]["launch-credit"])
        row["routes"]["claude-api"]["funding"]["second"] = 50
        row["limits"]["credit"] = {"per_run_cents": 60, "monthly_cents": 90}
        book = self.book()
        book.configure(json.dumps(row))
        self.assertTrue(book.reserve(api("a", "launch-credit")))
        self.refused(book.reserve(api("b", "second")), "over_run_limit")
        self.refused(book.reserve(api("b", "second", run="run-2")), "over_monthly_limit")

    def test_allowance_is_counted_in_its_own_unit_and_never_refills_itself(self):
        book = self.book()
        for key in "abc":
            self.start(book, plan(key))
        self.refused(book.reserve(plan("d")), "grant_exhausted")
        self.assertEqual((self.grant(book, "claude-window"), self.cash(book)), (3, 0))
        book.advance("2026-02-01T00:00:00Z")
        self.refused(book.reserve(plan("d")), "grant_expired")


class LimitTests(LedgerCase):
    def test_run_limit_covers_retries(self):
        book = self.book(limits={"cash": {"per_run_cents": 100, "monthly_cents": 1000}})
        self.start(book, api("try-1"))
        book.finish("try-1")
        self.start(book, api("try-2"))
        self.refused(book.reserve(api("try-3", maximum=1)), "over_run_limit")
        self.assertTrue(book.reserve(api("other", run="run-2")))

    def test_month_rolls_over_at_the_utc_boundary(self):
        book = self.book(limits={"cash": {"per_run_cents": 50, "monthly_cents": 50}})
        self.assertEqual(spend(book, api("a"), 50), "settled")
        book.advance("2026-01-31T23:59:59Z")
        self.refused(book.reserve(api("b", run="run-2")), "over_monthly_limit")
        book.advance("2026-02-01T00:00:00Z")
        self.assertEqual(self.cash(book), 0)
        self.assertTrue(book.reserve(api("b", run="run-2")))
        # A run keeps its own limit in the new month.
        self.refused(book.reserve(api("c", run="run-1")), "over_run_limit")

    def test_a_run_across_the_boundary_counts_in_both_months(self):
        book = self.book(limits={"cash": {"per_run_cents": 50, "monthly_cents": 60}})
        self.start(book, api("a", lasts=7200))
        book.advance("2026-02-01T00:30:00Z")
        self.assertEqual(self.cash(book), 50)
        self.refused(book.reserve(api("b", run="run-2")), "over_monthly_limit")
        book.finish("a")
        book.charge("bill-a", "a", "cash", 40)
        self.assertEqual(book.settle("a", {"cash": 40}), "settled")
        self.assertEqual(self.cash(book), 40)
        book.advance("2026-03-01T00:00:00Z")
        self.assertEqual(self.cash(book), 0)

    def test_settling_before_the_clock_moves_still_counts_in_the_next_month(self):
        book = self.book(now="2026-01-31T23:59:50Z")
        self.assertEqual(spend(book, api("a", lasts=60), 50), "settled")
        book.advance("2026-02-01T00:01:00Z")
        self.assertEqual(self.cash(book), 50)
        book.advance("2026-03-01T00:00:00Z")
        self.assertEqual(self.cash(book), 0)

    def test_request_limit_is_checked_again_at_start(self):
        book = self.book()
        first, second = (replace(api(key), request="r", request_cents=50) for key in "ab")
        spend(book, replace(first, maximum=10), 10)
        self.refused(book.reserve(second), "over_request_limit")
        second = replace(second, maximum=40)
        self.assertTrue(book.reserve(second))
        book.charge("late", "a", "cash", 5)
        self.review(book, "a")
        self.refused(book.start("b"), "over_request_limit")
        # Credits and cash count together here, and other requests do not.
        self.refused(book.reserve(replace(second, key="c", funding="launch-credit")), "over_request_limit")
        self.assertTrue(book.reserve(replace(second, key="d", request="other")))

    def test_a_later_proposal_cannot_raise_the_request_limit(self):
        book = self.book()
        first, second = (replace(api(key), request="r", request_cents=cents) for key, cents in (("a", 50), ("b", 100)))
        self.start(book, first)
        self.refused(book.reserve(second), "over_request_limit")
        self.start(book, replace(second, request="r2"))
        # A refused proposal lowers the limit too, even if its key was taken.
        self.refused(book.reserve(replace(second, request="r2", request_cents=50)), "key_names_another_attempt")
        self.refused(book.reserve(replace(second, key="c", request="r2")), "over_request_limit")
        self.refused(book.reserve(replace(second, key="c", request="r3", request_cents=0)), "over_request_limit")
        self.refused(book.reserve(replace(second, key="d", request="r3")), "over_request_limit")

    def test_clock_cannot_go_back_to_an_earlier_budget(self):
        book = self.book()
        book.advance("2026-02-01T00:00:00Z")
        with self.assertRaises(ValueError):
            Ledger(book.path).advance("2026-01-31T23:59:59Z")


class ReconciliationTests(LedgerCase):
    def test_repeating_a_request_holds_once_and_starts_once(self):
        book = self.book()
        self.assertTrue(book.reserve(api("a")))
        again = Ledger(book.path)
        self.assertEqual(again.reserve(api("a")).reason, "already_reserved")
        self.assertEqual(self.cash(book), 50)
        self.assertTrue(again.start("a"))
        self.refused(book.start("a"), "already_started")
        self.refused(book.reserve(api("a")), "already_started")
        self.refused(book.reserve(api("a", maximum=10)), "key_names_another_attempt")

    def test_a_crash_after_start_keeps_the_hold(self):
        book = self.book()
        code = ("import os, sys\n"
                "from providers.budget.ledger import Ledger\n"
                "from providers.budget.replay import api\n"
                "book = Ledger(sys.argv[1])\n"
                "for key in ('ran', 'waiting'):\n"
                "    book.reserve(api(key))\n"
                "os._exit(9 if book.start('ran') else 1)\n")
        process = subprocess.run([sys.executable, "-c", code, book.path], cwd=str(ROOT))
        self.assertEqual(process.returncode, 9)
        self.assertEqual(self.cash(book), 100)
        book.advance("2026-01-31T23:01:00Z")
        # The one that never started cannot have cost anything.
        self.assertEqual(book.attempt("waiting")["state"], "expired")
        self.refused(book.start("waiting"), "already_expired")
        self.assertEqual(book.attempt("ran")["state"], "uncertain")
        self.assertEqual(self.cash(book), 50)
        self.assertEqual(book.settle("ran", {}), "uncertain")
        # The operator checks that the process is gone, then a final statement releases the hold.
        self.assertEqual(book.finish("ran"), "uncertain")
        self.assertEqual(book.settle("ran", {}), "settled")
        self.assertEqual(self.cash(book), 0)

    def test_a_started_attempt_cannot_be_cancelled_or_settled_early(self):
        book = self.book()
        self.start(book, api("a"))
        with self.assertRaises(ValueError):
            book.cancel("a")
        self.assertEqual(book.settle("a", {}), "started")
        self.assertEqual(self.cash(book), 50)
        # An early statement still raises the hold.
        self.assertEqual(book.settle("a", {"cash": 70}), "started")
        self.assertEqual((self.cash(book), book.attempt("a")["flag"]), (70, "over_maximum"))

    def test_partial_charges_hold_the_maximum_until_the_statement_matches(self):
        book = self.book()
        self.start(book, api("a"))
        for _ in range(2):  # a repeated delivery counts once
            self.assertEqual(book.charge("bill-1", "a", "cash", 20), "started")
        self.assertEqual(book.finish("a", 20), "uncertain")
        self.assertEqual(self.cash(book), 50)
        self.assertEqual(book.settle("a", {"cash": 35}), "uncertain")
        self.assertEqual(self.cash(book), 50)
        book.charge("bill-2", "a", "cash", 15)
        self.assertEqual(book.settle("a", {"cash": 35}), "settled")
        self.assertEqual(self.cash(book), 35)
        self.assertEqual(book.settle("a", {"cash": 35}), "settled")
        self.assertEqual(book.summary()["flagged"], [])

    def test_unknown_cost_stays_held(self):
        book = self.book()
        self.start(book, api("a"))
        self.assertEqual(book.finish("a", None), "uncertain")
        book.advance("2026-06-01T00:00:00Z")
        self.assertEqual(self.cash(book), 50)

    def test_a_late_charge_reopens_the_attempt(self):
        book = self.book()
        spend(book, api("a"), 20)
        self.assertEqual(self.cash(book), 20)
        self.assertEqual(book.charge("late", "a", "cash", 5), "uncertain")
        self.assertEqual(self.cash(book), 50)
        self.refused(book.reserve(api("b", run="run-2")), "needs_review")
        self.assertEqual(book.settle("a", {"cash": 25}), "uncertain")
        self.refused(book.reserve(api("b", run="run-2")), "needs_review")
        self.review(book, "a")
        self.assertEqual(book.settle("a", {"cash": 25}), "settled")
        self.assertTrue(book.reserve(api("b", run="run-2")))

    def test_evidence_against_a_released_hold_restores_it(self):
        for name, evidence in (("charge", lambda book: book.charge("x", "a", "cash", 5)),
                               ("statement", lambda book: book.settle("a", {"cash": 5})),
                               ("client", lambda book: book.finish("a"))):
            with self.subTest(name), TemporaryDirectory() as root:
                book = ledger(root)
                book.reserve(api("a"))
                book.cancel("a")
                self.assertEqual(self.cash(book), 0)
                self.assertEqual(evidence(book), "uncertain")
                self.assertEqual(self.cash(book), 50)
                self.assertEqual(book.summary()["flagged"], ["a"])

    def test_an_overrun_is_counted_in_full_and_stops_paid_work(self):
        book = self.book()
        self.start(book, api("a"))
        book.charge("bill", "a", "cash", 130)
        self.assertEqual(self.cash(book), 130)
        self.refused(book.reserve(api("b", "launch-credit", run="run-2")), "needs_review")
        self.assertTrue(book.reserve(plan("c")))
        self.review(book, "a")
        self.refused(book.reserve(api("b", run="run-2")), "over_monthly_limit")

    def test_a_larger_claim_raises_the_hold_until_it_settles(self):
        book = self.book()
        self.start(book, api("a"))
        book.finish("a", 70)
        self.assertEqual(self.cash(book), 70)
        self.assertEqual(book.settle("a", {"cash": 90}), "uncertain")
        self.assertEqual(self.cash(book), 90)
        book.charge("bill", "a", "cash", 60)
        self.assertEqual(book.settle("a", {"cash": 60}), "uncertain")
        self.assertEqual(self.cash(book), 90)
        self.review(book, "a")
        self.assertEqual(book.settle("a", {"cash": 60}), "settled")
        self.assertEqual(self.cash(book), 60)

    def test_news_of_a_higher_cost_reopens_a_settled_attempt(self):
        for report in ({"reported_cents": 90}, {"reported_cents": 30}, {"unexpected_billing": True}):
            with self.subTest(report=report), TemporaryDirectory() as root:
                book = ledger(root)
                spend(book, api("a"), 20)
                self.assertEqual(book.finish("a", reported_cents=20), "settled")
                self.assertEqual(book.finish("a", **report), "uncertain")
                self.assertEqual(self.cash(book), max(50, report.get("reported_cents", 0)))
                self.refused(book.reserve(api("b", run="run-2")), "needs_review")
                self.review(book, "a")
                self.assertEqual(book.settle("a", {"cash": 20}), "settled")
                self.assertEqual(book.finish("a", **report), "settled")  # nothing new
                self.assertIsNone(book.attempt("a")["flag"])

    def test_a_report_that_the_bills_already_cover_is_not_news(self):
        book = self.book()
        self.start(book, api("a"))
        book.charge("bill", "a", "cash", 60)
        book.finish("a")
        self.review(book, "a")
        self.assertEqual(book.settle("a", {"cash": 60}), "settled")
        self.assertEqual(book.finish("a", 60), "settled")
        self.assertIsNone(book.attempt("a")["flag"])

    def test_a_client_report_is_not_hidden_by_an_earlier_statement(self):
        book = self.book()
        self.start(book, api("a"))
        book.finish("a")
        book.settle("a", {"cash": 45})
        book.charge("bill", "a", "cash", 20)
        book.settle("a", {"cash": 20})
        self.review(book, "a")
        self.assertEqual(book.settle("a", {"cash": 20}), "settled")
        self.assertEqual(book.finish("a", 35), "uncertain")
        self.assertEqual(self.cash(book), 50)
        self.assertEqual(book.attempt("a")["flag"], "reported_after_settlement")

    def test_a_review_covers_only_what_was_seen(self):
        book = self.book()
        self.start(book, api("a"))
        self.assertFalse(book.review("a", book.attempt("a")["version"]))  # nothing to review
        book.finish("a", unexpected_billing=True)
        seen = book.attempt("a")["version"]
        book.settle("a", {"cash": 35})
        self.assertFalse(book.review("a", seen))
        self.review(book, "a")
        book.settle("a", {"cash": 35})
        # Repeating a review does not clear the statement, so an older one still conflicts.
        for version in (seen, book.attempt("a")["version"]):
            self.assertFalse(book.review("a", version))
        self.assertEqual(book.settle("a", {}), "uncertain")
        self.assertEqual(book.attempt("a")["flag"], "statement_lowered")

    def test_a_charge_from_an_unknown_source_counts_as_cash_until_named(self):
        book = self.book()
        self.start(book, api("a", "launch-credit"))
        self.assertEqual(book.charge("bill", "a", "other-promotion", 30), "started")
        self.assertEqual((self.cash(book), book.attempt("a")["flag"]), (30, "unexpected_funding"))
        self.refused(book.reserve(api("b", run="run-2")), "needs_review")
        rules = json.loads(policy())
        rules["grants"]["other-promotion"] = dict(rules["grants"]["launch-credit"], amount=40)
        book.configure(json.dumps(rules))
        self.assertEqual((self.cash(book), self.grant(book, "other-promotion")), (0, 30))

    def test_a_reused_charge_id_holds_both_amounts(self):
        book = self.book()
        self.start(book, api("a"))
        book.charge("bill", "a", "cash", 45)
        book.charge("bill", "a", "cash", 30)
        self.assertEqual((self.cash(book), book.attempt("a")["flag"]), (75, "charge_id_conflict"))

    def test_disputed_charges_add_up_in_every_order(self):
        def play(order):
            """Everything a person or another run would see, for one order of delivery."""
            with TemporaryDirectory() as root:
                book, seen = ledger(root), []

                def look():
                    seen.append((self.cash(book), book.reserve(api("b", run="run-2")).reason))

                self.start(book, api("a"))
                for charge_id, amount in order:
                    book.charge(charge_id, "a", "cash", amount)
                    if book.attempt("a")["flag"]:
                        self.review(book, "a")  # a review between bills frees nothing either
                look()
                for charge_id, amount in order:  # a repeated delivery counts once
                    book.charge(charge_id, "a", "cash", amount)
                look()
                self.review(book, "a")
                look()
                return seen

        cases = [(order, held)
                 for bills, held in (((("x", 25), ("x", 35), ("y", 20)), 80),
                                     ((("x", 25), ("x", 35), ("x", 10), ("y", 20)), 90),
                                     ((("x", 25), ("x", 35), ("y", 5), ("y", 15)), 80))
                 for order in permutations(bills)]
        with ThreadPoolExecutor(8) as pool:  # they mostly wait for the disk
            results = list(pool.map(play, [order for order, _ in cases]))
        for (order, held), seen in zip(cases, results):
            with self.subTest(order=order):
                self.assertEqual(seen, [(held, "over_monthly_limit"), (held, "needs_review"),
                                        (held, "over_monthly_limit")])

    def test_a_charge_id_reused_elsewhere_adds_up_on_both_sides(self):
        book = self.book()
        self.start(book, api("a"))
        self.start(book, api("b", "launch-credit"))
        book.charge("x", "a", "cash", 45)
        for _ in range(2):
            book.charge("x", "b", "launch-credit", 45)
            book.charge("x", "b", "other-promotion", 45)
        book.charge("y", "b", "launch-credit", 20)
        self.review(book, "b")
        self.assertEqual(book.attempt("b")["committed"], {"launch-credit": 65, "other-promotion": 45})
        self.assertEqual((self.grant(book), self.cash(book)), (65, 95))

    def test_a_report_too_large_to_store_reopens_a_settled_attempt(self):
        most = 10**18
        for first, later in ((most, most + 1), (most + 1, most + 2), (10**30, 10**40)):
            with self.subTest(first=first), TemporaryDirectory() as root:
                book = ledger(root)
                self.start(book, api("a"))
                book.finish("a", first)
                self.review(book, "a")
                self.assertEqual(book.settle("a", {}), "settled")
                self.assertTrue(book.reserve(api("b", run="run-2")))
                self.assertEqual(book.finish("a", later), "uncertain")
                self.assertIsNotNone(book.attempt("a")["flag"])
                self.refused(book.start("b"), "needs_review")
                self.review(book, "a")
                self.refused(book.start("b"), "over_monthly_limit")

    def test_a_report_just_above_the_largest_settled_bills_reopens_them(self):
        most = 10**18
        book = self.book()
        self.start(book, api("a"))
        book.finish("a")
        book.charge("bill", "a", "cash", most)
        self.review(book, "a")
        self.assertEqual(book.settle("a", {"cash": most}), "settled")
        self.assertEqual(book.finish("a", most), "settled")
        self.assertEqual(book.finish("a", most + 1), "uncertain")
        self.assertIsNotNone(book.attempt("a")["flag"])

    def test_a_bill_of_any_size_is_held_in_full(self):
        # The last ones do not fit a database integer, or Python's limit for printing one.
        for amount in (10**12 + 1, 10**18 + 1, 2**63, 10**40, 16**5000):
            with self.subTest(bits=amount.bit_length()), TemporaryDirectory() as root:
                book = ledger(root)
                self.start(book, api("a"))
                self.assertTrue(book.reserve(api("b", run="run-2")))
                for _ in range(2):  # a repeated delivery counts once
                    self.assertEqual(book.charge("bill", "a", "cash", amount), "started")
                self.assertEqual(book.attempt("a")["flag"], "over_maximum")
                self.assertTrue(book.attempt("a")["committed"] == {"cash": amount})
                self.refused(book.start("b"), "needs_review")
                self.review(book, "a")
                book.finish("a")
                self.assertEqual(book.settle("a", {}), "uncertain")
                self.assertTrue(book.attempt("a")["committed"] == {"cash": amount})
                self.refused(book.start("b"), "over_monthly_limit")
                # More bills add up, also one that reuses the id.
                book.charge("bill-2", "a", "cash", amount)
                book.charge("bill", "a", "cash", amount + 1)
                self.review(book, "a")
                self.assertTrue(book.attempt("a")["committed"] == {"cash": 3 * amount + 1})
                self.refused(book.start("b"), "over_monthly_limit")

    def test_a_large_bill_reopens_and_can_settle(self):
        amount = 10**12 + 1
        book = self.book()
        spend(book, api("a"), 20)
        self.assertEqual(book.charge("late", "a", "cash", amount), "uncertain")
        self.refused(book.reserve(api("b", run="run-2")), "needs_review")
        self.review(book, "a")
        self.assertEqual(book.settle("a", {"cash": amount + 20}), "settled")
        self.assertEqual(self.cash(book), amount + 20)

    def test_a_charge_must_be_a_whole_positive_amount(self):
        book = self.book()
        self.start(book, api("a"))
        for amount in (None, 0, -1, 1.5, True, "50"):
            with self.subTest(amount=amount), self.assertRaises(ValueError):
                book.charge("bill", "a", "cash", amount)

    def test_huge_amounts_are_flagged_and_can_still_settle(self):
        most = 10**12
        rules = json.loads(policy(limits={"cash": {"per_run_cents": most, "monthly_cents": most}}))
        rules["routes"]["claude-api"]["funding"]["cash"] = most
        book = self.book()
        book.configure(json.dumps(rules))
        self.start(book, api("a", maximum=most))
        book.finish("a", most + 1)
        self.assertEqual(book.attempt("a")["flag"], "over_maximum")
        book.finish("a", 10**40)
        book.charge("bill-1", "a", "cash", most)
        book.charge("bill-2", "a", "cash", 1)
        self.review(book, "a")
        self.assertEqual(book.settle("a", {"cash": most + 1}), "settled")
        self.assertEqual(self.cash(book), most + 1)

    def test_cash_charged_to_a_credit_or_subscription_is_cash(self):
        for proposal in (api("a", "launch-credit"), plan("a")):
            with self.subTest(proposal.funding), TemporaryDirectory() as root:
                book = ledger(root)
                self.start(book, proposal)
                book.charge("bill", "a", "cash", 30)
                self.assertEqual(self.cash(book), 30)
                self.assertEqual(self.grant(book, proposal.funding), proposal.maximum)
                self.assertEqual(book.attempt("a")["flag"], "unexpected_funding")
                self.refused(book.reserve(replace(proposal, key="b")), "needs_review")

    def test_a_worker_past_its_deadline_keeps_its_hold(self):
        book = self.book(limits={"cash": {"per_run_cents": 50, "monthly_cents": 50}})
        self.start(book, api("a"))
        book.advance("2026-01-31T23:01:00Z")
        self.assertEqual(book.settle("a", {}), "uncertain")  # it may still be running
        self.refused(book.reserve(api("b", run="run-2")), "over_monthly_limit")
        book.finish("a")
        self.assertEqual(book.settle("a", {}), "settled")
        self.assertTrue(book.reserve(api("b", run="run-2")))

    def test_an_older_statement_does_not_settle_a_newer_one(self):
        book = self.book()
        self.start(book, api("a"))
        book.finish("a")
        for total in (20, 35, 35):  # a rising or repeated statement is not a dispute
            self.assertEqual(book.settle("a", {"cash": total}), "uncertain")
        self.assertIsNone(book.attempt("a")["flag"])
        book.charge("bill", "a", "cash", 20)
        self.assertEqual(book.settle("a", {"cash": 20}), "uncertain")
        self.assertEqual(book.attempt("a")["flag"], "statement_lowered")
        self.assertEqual(self.cash(book), 50)
        # Going back to the newest statement does not skip the review either.
        book.charge("bill-2", "a", "cash", 15)
        self.assertEqual(book.settle("a", {"cash": 35}), "uncertain")
        self.assertEqual(self.cash(book), 50)
        self.review(book, "a")
        self.assertEqual(book.settle("a", {"cash": 35}), "settled")

    def test_a_disputed_statement_still_adds_its_claims(self):
        book = self.book()
        self.start(book, api("a", "launch-credit"))
        book.finish("a")
        book.settle("a", {"launch-credit": 35})
        self.assertEqual(book.settle("a", {"cash": 90}), "uncertain")
        self.review(book, "a")
        self.assertEqual((self.grant(book), self.cash(book)), (50, 90))
        self.refused(book.reserve(api("b", run="run-2")), "over_monthly_limit")


class ConcurrencyTests(LedgerCase):
    def test_separate_clients_cannot_oversubscribe(self):
        book = self.book()
        cases = (("cash", 50, 2, self.cash), ("launch-credit", 20, 4, self.grant))
        for funding, maximum, winners, committed in cases:
            with self.subTest(funding):
                def attempt(n):
                    client = Ledger(book.path)
                    key = "%s-%d" % (funding, n)
                    return bool(client.reserve(api(key, funding, maximum, run=key)) and client.start(key))

                with ThreadPoolExecutor(12) as pool:
                    self.assertEqual(sum(pool.map(attempt, range(12))), winners)
                self.assertEqual(committed(book), winners * maximum)

    def test_separate_processes_cannot_oversubscribe(self):
        book = self.book()
        code = ("import sys\n"
                "from providers.budget.ledger import Ledger\n"
                "from providers.budget.replay import api\n"
                "sys.stdin.readline()\n"
                "print(int(bool(Ledger(sys.argv[1]).reserve(api(sys.argv[2], run=sys.argv[2])))))\n")
        workers = [subprocess.Popen([sys.executable, "-c", code, book.path, "p%d" % n], cwd=str(ROOT),
                                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, universal_newlines=True)
                   for n in range(6)]
        for worker in workers:  # release them together
            worker.stdin.write("go\n")
            worker.stdin.flush()
        self.assertEqual(sum(int(worker.communicate()[0]) for worker in workers), 2)
        self.assertEqual(self.cash(book), 100)

    def test_one_key_starts_once(self):
        book = self.book()
        book.reserve(api("a"))
        with ThreadPoolExecutor(8) as pool:
            starts = list(pool.map(lambda _: bool(Ledger(book.path).start("a")), range(8)))
        self.assertEqual(sum(starts), 1)


class SelectionTests(LedgerCase):
    """The real #10 selection loop with fake clients and this ledger between them."""

    def play(self, book, funding, api_response=None, plan_response=None, **changes):
        row = fixture("operator.json")
        row["allow_metered_api"] = True
        config = parse_config(row)
        request = implement("E")
        request = replace(request, budget=replace(request.budget, spend_cents=50))
        responses = fixture("responses.json")
        clients = fake_clients(config, {
            "claude-plan": [plan_response or responses["claude_quota_exhausted"]],
            "claude-api": [api_response or {"exit_code": 0, "seconds": 40, "stdout": replay.API_DONE}],
            "codex-plan": [responses["codex_done"]],
        })
        guarded = budgeted(config, clients, book, "run-E",
                           dict({"claude-plan": ("claude-window", 1)}, **funding))
        result = run(config, request, available(config), guarded)
        return result, {name: len(client.invocations) for name, client in clients.items()}

    def test_fallback_that_would_be_charged_needs_its_own_funding(self):
        book = self.book()
        result, calls = self.play(book, {})
        self.assertEqual((result.state, result.reason), ("paused", "approval_required"))
        self.assertEqual(result.outcome.output, {"budget": "funding_not_chosen"})
        self.assertEqual((calls["claude-api"], calls["codex-plan"]), (0, 0))
        self.assertEqual(self.cash(book), 0)
        self.assertNotIn("approval_required", FALLBACK_CAUSES)

    def test_fallback_with_chosen_but_exhausted_credit_does_not_use_cash(self):
        book = self.book()
        book.reserve(api("other", "launch-credit"))
        result, calls = self.play(book, {"claude-api": ("launch-credit", 50)})
        self.assertEqual(result.outcome.output, {"budget": "grant_exhausted"})
        self.assertEqual((calls["claude-api"], self.cash(book)), (0, 0))

    def test_chosen_cash_fallback_is_held_until_billed(self):
        book = self.book()
        result, calls = self.play(book, {"claude-api": ("cash", 50)})
        self.assertEqual((result.state, result.route, calls["claude-api"]), ("succeeded", "claude-api", 1))
        self.assertEqual(book.attempt(attempt_key("run-E", "implement-E", 2))["state"], "uncertain")
        self.assertEqual(self.cash(book), 50)  # the client reported 30, which is not a bill
        # Rerunning the same request cannot repeat an attempt.
        result, calls = self.play(book, {"claude-api": ("cash", 50)})
        self.assertEqual(result.outcome.output, {"budget": "already_uncertain"})
        self.assertEqual(sum(calls.values()), 0)

    def test_a_charge_on_a_subscription_is_flagged_even_if_unreadable(self):
        for cost, held in ((40, 40), ("lots", 0), (10**30, 10**18)):
            with self.subTest(cost=cost), TemporaryDirectory() as root:
                book = ledger(root)
                row = dict(json.loads(replay.API_DONE), cost_cents=cost)
                result, _ = self.play(book, {}, plan_response={
                    "exit_code": 0, "seconds": 40, "stdout": json.dumps(row)})
                self.assertEqual(result.reason, "unexpected_billing")
                self.assertEqual(self.cash(book), held)
                self.assertEqual(book.attempt(attempt_key("run-E", "implement-E", 1))["flag"], "unexpected_billing")
                self.refused(book.reserve(api("next")), "needs_review")

    def test_a_client_that_raises_leaves_its_hold(self):
        book = self.book()
        with mock.patch("clients.FakeClaude.invoke", side_effect=OSError), self.assertRaises(OSError):
            self.play(book, {})
        self.assertEqual(book.attempt(attempt_key("run-E", "implement-E", 1))["state"], "started")

    def two_metered(self, book, spend_cents, first_cost, limits, request_id="implement-E"):
        """Claude's API times out or fails, and the policy allows a second metered route."""
        row = fixture("operator.json")
        row["allow_metered_api"] = True
        row["routes"]["codex-api"] = dict(row["routes"]["claude-api"], provider="codex", model="codex-example")
        row["policies"]["implement"] = {
            "primary": "claude-api", "alternatives": ["codex-api"], "fallback_on": ["failed"]}
        config = parse_config(row)
        rules = json.loads(policy(limits=limits))
        rules["routes"]["codex-api"] = {"access": "metered_api", "funding": {"cash": 50}}
        book.configure(json.dumps(rules))
        failed = {"status": "error", "code": "failed", "cost_cents": first_cost}
        done = dict(json.loads(replay.API_DONE), model="codex-example")
        clients = fake_clients(config, {
            "claude-api": [{"exit_code": 1, "seconds": 5, "stdout": json.dumps(failed)}],
            "codex-api": [{"exit_code": 0, "seconds": 5, "stdout": json.dumps(done)}]})
        request = implement("E")
        request = replace(request, id=request_id, budget=replace(request.budget, spend_cents=spend_cents))
        guarded = budgeted(config, clients, book, "run-E", {"claude-api": ("cash", 50), "codex-api": ("cash", 50)})
        return run(config, request, available(config), guarded), len(clients["codex-api"].invocations)

    def test_fallbacks_share_the_spending_limit_of_their_request(self):
        limits = {"cash": {"per_run_cents": 100, "monthly_cents": 100}}
        for first_cost in (0, 10):
            with self.subTest(first_cost=first_cost), TemporaryDirectory() as root:
                book = ledger(root)
                # #10 alone sees at least 50 cents left after subtracting the reported cost.
                result, calls = self.two_metered(book, 50 + first_cost, first_cost, limits)
                self.assertEqual(result.outcome.output, {"budget": "over_request_limit"})
                self.assertEqual((calls, self.cash(book)), (0, 50))
        result, calls = self.two_metered(self.book(), 100, 0, limits)
        self.assertEqual((result.state, calls), ("succeeded", 1))

    def test_any_request_id_works(self):
        limits = {"cash": {"per_run_cents": 1000, "monthly_cents": 1000}}
        book = self.book()
        for name in ("review issue 48", "a/1", "\u00e9" * 500):
            with self.subTest(name=name):
                result, _ = self.two_metered(book, 100, 0, limits, request_id=name)
                self.assertEqual(result.state, "succeeded")
        self.assertNotEqual(attempt_key("a", "b/1", 1), attempt_key("a/b", "1", 1))

    def test_credit_must_outlast_the_whole_request(self):
        # The plan attempt uses a second that the ledger's clock does not see.
        book = self.book(now="2026-02-14T23:59:00Z")
        rules = json.loads(policy())
        rules["grants"]["claude-window"]["expires"] = "2026-03-01T00:00:00Z"
        book.configure(json.dumps(rules))
        result, calls = self.play(book, {"claude-api": ("launch-credit", 50)})
        self.assertEqual(result.outcome.output, {"budget": "grant_expires_too_soon"})
        self.assertEqual(calls["claude-api"], 0)

    def test_maximum_must_match_the_operator_file(self):
        with self.assertRaises(ValueError):
            self.play(self.book(), {"claude-api": ("cash", 40)})
        # The same check guards a wrapper built by hand or kept past a config change.
        route = parse_config(fixture("operator.json")).routes["claude-api"]
        client = mock.Mock()
        outcome = BudgetedClient(client, self.book(), "run-E", ("cash", 1)).invoke(route, implement("E"), 1)
        self.assertEqual(outcome.output, {"budget": "maximum_mismatch"})
        client.invoke.assert_not_called()


class ReplayTests(unittest.TestCase):
    def test_replay_is_offline_and_matches_the_guide(self):
        output = io.StringIO()
        with mock.patch.object(socket, "socket", side_effect=AssertionError("network")), \
                mock.patch.object(subprocess, "Popen", side_effect=AssertionError("process")), \
                contextlib.redirect_stdout(output):
            replay.main()
        guide = Path(__file__).with_name("README.md").read_text(encoding="utf-8")
        self.assertIn("```text\n" + output.getvalue() + "```", guide)


if __name__ == "__main__":
    unittest.main()
