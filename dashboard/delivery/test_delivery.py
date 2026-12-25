import contextlib
import copy
import io
import os
import subprocess
import sys
import tempfile
import unittest
from html.parser import HTMLParser
from pathlib import Path

from dashboard.delivery import build, report
from metrics.economics.reconcile import reconcile
from metrics.verified import report as verified

ROOT = Path(__file__).resolve().parents[2]
PAGE = build.HERE / "fixtures" / "dashboard.html"
INPUTS = report.load(build.SETTINGS)
API, WEB = "example/api", "example/web"
HOUR = 3_600_000
VOID = {"meta"}


def inputs():
    return copy.deepcopy(INPUTS)


def find(view, period, repository=None):
    return next(s for s in view["periods"][period]["segments"] if s["repository"] == repository)


def issue(view, repository, number):
    return next(i for i in view["issues"] if (i["repository"], i["issue"]) == (repository, number))


def bill(data, period, name):
    return next(b for b in data["periods"][period]["ledger"]["bills"] if b["id"] == name)


class Text(HTMLParser):
    """Collect tags and text, and check that tags nest."""

    def __init__(self, page):
        super().__init__()
        self.tags, self.open, self.text = [], [], ""
        self.feed(page)
        self.close()
        assert not self.open, self.open

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))
        if tag not in VOID:
            self.open.append(tag)

    def handle_endtag(self, tag):
        assert self.open.pop() == tag, tag

    def handle_data(self, data):
        self.text += data


class PageTest(unittest.TestCase):
    def test_page_matches_the_published_one_in_any_process(self):
        for seed in ("0", "7"):
            with tempfile.TemporaryDirectory() as folder:
                subprocess.run(
                    [sys.executable, "-m", "dashboard.delivery.build", "--out", folder], cwd=ROOT,
                    check=True, stdout=subprocess.DEVNULL,
                    env=dict(os.environ, PYTHONHASHSEED=seed, TZ="Pacific/Auckland"))
                self.assertEqual((Path(folder) / "index.html").read_bytes(), PAGE.read_bytes())

    def test_input_order_does_not_matter(self):
        data = inputs()
        for name in ("outcomes", "log", "spans"):
            data[name].reverse()
        for period in data["periods"]:
            period["usage"].reverse()
        self.assertEqual(build.render(report.build(data)), PAGE.read_text(encoding="utf-8"))

    def test_page_is_static_and_well_formed(self):
        page = Text(PAGE.read_text(encoding="utf-8"))
        names = {tag for tag, _ in page.tags}
        self.assertFalse(names & {"script", "link", "img", "iframe", "form"})
        ids = [attrs["id"] for _, attrs in page.tags if "id" in attrs]
        self.assertEqual(len(ids), len(set(ids)))
        for tag, attrs in page.tags:
            if tag == "a":
                self.assertIn(attrs["href"][1:], ids)
            if tag == "th":
                self.assertIn("scope", attrs)

    def test_names_and_notes_are_escaped(self):
        data = inputs()
        data["note"] = "<b>note</b> & more"
        page = build.render(report.build(data))
        self.assertIn("&lt;b&gt;note&lt;/b&gt; &amp; more", page)
        self.assertNotIn("<b>note", page)


class WorkedFixtureTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.view = report.build(inputs())

    def test_throughput_and_cost(self):
        expected = {
            (0, None): (3, "0.429", "39", "0.0769", "13"),
            (0, API): (2, "0.286", "20", "0.1", "10"),
            (0, WEB): (1, "0.143", "19", "0.0526", "19"),
            (1, None): (2, "0.286", "33", None, None),
            (1, API): (1, "0.143", "18", None, None),
            (1, WEB): (1, "0.143", "15", None, None),
            (2, None): (1, "0.333", "16", "0.0625", "16"),
            (2, API): (1, "0.333", "4.5", None, None),
            (2, WEB): (0, "0", "4.5", None, None),
        }
        for (period, repository), figures in expected.items():
            row = find(self.view, period, repository)
            cost = row["cost"]
            self.assertEqual((row["accepted"], row["per_day"], cost["billed"]["USD"],
                              cost["per_usd"], cost["usd_each"]), figures, (period, repository))

    def test_waits(self):
        first = find(self.view, 0)["waits"]
        self.assertEqual(first["elapsed"], dict(issues=3, unknown=0, median_ms=6.75 * HOUR,
                                                p90_ms=11 * HOUR))
        self.assertEqual(first["wait"], dict(issues=3, unknown=0, partly=0,
                                             median_ms=265 * 60_000, p90_ms=8 * HOUR))
        second = find(self.view, 1)["waits"]
        self.assertEqual(second["wait"], dict(issues=2, unknown=0, partly=1,
                                              median_ms=847.5 * 60_000, p90_ms=24 * HOUR))
        self.assertEqual(second["stages"]["merge"]["unknown"], 1)

    def test_unresolved_reviews(self):
        ages = [find(self.view, n, WEB)["reviews"]["oldest_ms"] for n in range(3)]
        self.assertEqual(ages, [None, 38 * HOUR, 110 * HOUR])

    def test_quality(self):
        first, second, third = (find(self.view, n) for n in range(3))
        self.assertEqual(first["first_check"], dict(passed=2, observed=3, missing=0))
        self.assertEqual(first["windows"], dict(pending=0, regressed=1, clean=2, unclear=0))
        self.assertEqual((first["rework"]["retried"], first["rework"]["after"]), (1, 1))
        self.assertEqual(first["people"]["minutes"], 50)
        self.assertEqual(second["people"]["issues"], dict(observed=1, incomplete=0, missing=1))
        self.assertEqual(third["windows"]["pending"], 1)

    def test_figures_agree_with_the_upstream_reports(self):
        cohorts = verified.build(INPUTS["outcomes"], INPUTS["log"], INPUTS["as_of"])["cohorts"]
        for cohort in cohorts:
            period = next(n for n, p in enumerate(self.view["periods"])
                          if p["start"][:10] == cohort["week"])
            row = find(self.view, period, cohort["repository"])
            self.assertEqual(
                (row["accepted"], row["windows"], row["first_check"], row["people"]),
                (cohort["accepted_issues"], cohort["windows"], cohort["first_check"],
                 cohort["interventions"]))
        for number, period in enumerate(INPUTS["periods"]):
            statement = reconcile(period["usage"], period["ledger"], period["activity"],
                                  INPUTS["prices"])
            self.assertEqual(find(self.view, number)["cost"]["billed"],
                             statement["total_charged"]["known"])


class CostTest(unittest.TestCase):
    def test_missing_bill_is_unknown_until_it_arrives(self):
        data = inputs()
        view = report.build(data)
        self.assertEqual(find(view, 1)["cost"]["problems"], ["missing bill"])
        self.assertIn("<td>33 USD known<small>missing bill</small></td>", build.render(view))
        bill(data, 1, "ci-2").update(amount="7", source="invented-invoice-9")
        cost = find(report.build(data), 1)["cost"]
        self.assertEqual((cost["billed"], cost["per_usd"], cost["usd_each"]),
                         ({"USD": "40"}, "0.05", "20"))

    def test_no_statement_is_not_zero_spend(self):
        data = inputs()
        data["periods"][0].update(ledger=None, usage=None, activity=None)
        view = report.build(data)
        for repository in (None, API):
            row = find(view, 0, repository)
            self.assertIsNone(row["cost"]["billed"])
            self.assertEqual(row["cost"]["problems"], ["there is no cost statement"])
            self.assertIn("Unknown", build.show_billed(row["cost"], row["cost"]["problems"]))
        self.assertEqual(find(view, 0)["accepted"], 3)
        build.render(view)

    def test_replacement_value_never_changes_spend_or_rates(self):
        data = inputs()
        for price in data["prices"]["prices"]:
            price["per_million"] = {name: "999" for name in price["per_million"]}
        view, usual = report.build(data), report.build(inputs())
        for period in range(3):
            for repository in (None, API, WEB):
                new, old = (find(v, period, repository)["cost"] for v in (view, usual))
                self.assertNotEqual(new["list_value"], old["list_value"])
                for field in ("billed", "per_usd", "usd_each", "problems"):
                    self.assertEqual(new[field], old[field])

    def test_list_prices_split_a_bill_only_when_the_ledger_says_so(self):
        data = inputs()
        bill(data, 0, "machines-1")["denominator"] = "list_value"
        before = report.build(data)
        for price in data["prices"]["prices"]:
            if price["provider"] == "grok":
                price["per_million"] = dict(uncached_input="30", cached_input="7.5", output="150")
        after = report.build(data)
        self.assertEqual(find(before, 0)["cost"]["per_usd"], find(after, 0)["cost"]["per_usd"])
        self.assertNotEqual(find(before, 0, API)["cost"]["billed"],
                            find(after, 0, API)["cost"]["billed"])

    def test_shares_with_an_estimated_session_are_marked(self):
        data = inputs()
        bill(data, 0, "machines-1")["denominator"] = "attempt_minutes"
        sessions = data["periods"][0]["activity"]["sessions"]
        next(s for s in sessions if s["attempt"] == "api-1-a")["end"] = None
        view = report.build(data)
        for repository, marked in ((None, False), (API, True), (WEB, True)):
            row = find(view, 0, repository)
            self.assertIsNotNone(row["cost"]["per_usd"])
            for text in (build.show_rate(row), build.show_billed(row["cost"], [])):
                self.assertEqual(build.ESTIMATED in text, marked)

        for event in data["events"]:
            if event.get("attempt") == "api-1-a":
                event["attempt"] = "renamed"
        page = build.render(report.build(data))
        row = page[page.index("No known repository"):].split("</tr>")[0]
        self.assertIn(build.ESTIMATED, row)

    def test_zero_charge_gives_no_ratio(self):
        data = inputs()
        for item in data["periods"][0]["ledger"]["bills"]:
            item["amount"] = "0"
        view = report.build(data)
        for repository in (None, API):
            cost = find(view, 0, repository)["cost"]
            self.assertIsNone(cost["per_usd"])
            self.assertIn("no USD was charged", cost["problems"])
        build.render(view)

    def test_another_currency_gives_no_ratio(self):
        data = inputs()
        bill(data, 0, "ci-1")["currency"] = "EUR"
        cost = find(report.build(data), 0)["cost"]
        self.assertEqual(cost["billed"], {"EUR": "4", "USD": "35"})
        self.assertEqual(cost["problems"], ["some charges are not in USD"])

    def test_charges_without_a_repository_block_only_repository_rates(self):
        data = inputs()
        for event in data["events"]:
            if event.get("attempt") == "web-1-b":
                event["attempt"] = "renamed"
        view = report.build(data)
        self.assertEqual(find(view, 0)["cost"]["per_usd"], "0.0769")
        for repository in (API, WEB):
            self.assertEqual(find(view, 0, repository)["cost"]["problems"],
                             ["some charges have no known repository"])
        self.assertEqual(view["periods"][0]["costs"]["unattributed"], dict(
            billed={"USD": "9"}, list_value={"USD": "7.5"}, reports=1, without_list_value=0,
            estimated=False))
        self.assertIn("<td>9 USD</td><td>7.5 USD<small>covers 1 of 1 usage report</small></td>",
                      build.render(view))
        self.assertTrue(any("Attempt web-1-b" in note for note in view["notes"]))

    def test_unattributed_spend_keeps_its_billing_gaps(self):
        data = inputs()
        for event in data["events"]:
            if event.get("attempt") == "web-3-a":
                event["attempt"] = "renamed"
        self.assertIn('<th scope="row">No known repository</th>'
                      "<td>6 USD known<small>missing bill</small></td>",
                      build.render(report.build(data)))

    def test_replacement_value_is_partial_when_usage_was_not_measured(self):
        data = inputs()
        for period in data["periods"]:
            for feed in period["activity"]["measured"]:
                if feed["feed"] == "claude":
                    feed["start"] = "2026-02-02T09:00:00Z"
        self.assertIn("51.5 USD known<small>covers 4 of 4 usage reports</small>"
                      "<small>unmeasured time</small>", build.render(report.build(data)))

    def test_an_attempt_name_shared_by_two_issues_has_no_repository(self):
        data = inputs()
        for event in data["events"]:
            if event.get("attempt") in ("api-1-a", "web-1-a"):
                event["attempt"] = "a"
        for span in data["spans"]:
            if span.get("attempt") in ("api-1-a", "web-1-a"):
                span["attempt"] = "a"
        self.assertIsNone(report.owners(data["events"])["a"])

    def test_no_verified_issue_gives_no_cost_each(self):
        data = inputs()
        data["log"] = [r for r in data["log"] if r["kind"] != "accepted"]
        view = report.build(data)
        cost = find(view, 0)["cost"]
        self.assertEqual((cost["per_usd"], cost["usd_each"]), ("0", None))
        self.assertIn("no verified issue to divide by", build.render(view))


class PeriodTest(unittest.TestCase):
    def test_partial_period_divides_by_observed_days(self):
        view = report.build(inputs())
        self.assertEqual([p["partial"] for p in view["periods"]], [False, False, True])
        self.assertEqual((view["periods"][2]["days"], view["periods"][2]["whole_days"]), ("3", 7))
        self.assertIn("Partial, 3 of 7 days observed", build.render(view))

    def test_statement_must_cover_the_observed_time(self):
        data = inputs()
        for snapshot in data["outcomes"]:
            snapshot["read_at"] = "2026-02-18T12:00:00Z"
        view = report.build(data)
        self.assertEqual(view["periods"][2]["days"], "2.5")
        self.assertIn("not the observed time", find(view, 2)["cost"]["problems"][0])
        for repository in (None, API):
            cost = find(view, 2, repository)["cost"]
            # Three days of charges say nothing exact about two and a half.
            self.assertEqual((cost["billed"], cost["list_value"], cost["per_usd"]), (None,) * 3)
        self.assertNotIn("16 USD", build.render(view))

    def test_oldest_read_limits_every_repository(self):
        data = inputs()
        web = data["outcomes"][1]
        web["read_at"] = "2026-02-17T00:00:00Z"
        web["outcomes"]["issues"]["4"].update(status="in_progress")
        web["outcomes"]["pulls"]["24"].update(state="open", landing=dict(
            state="not_merged", at=None, not_before=None, via=None))
        view = report.build(data)
        self.assertEqual(find(view, 2)["accepted"], 0)
        self.assertTrue(any("example/api#4 was accepted" in n and "after the oldest GitHub read" in n
                            for n in view["notes"]))

    def test_period_that_has_not_started_has_no_rates(self):
        data = inputs()
        data["periods"].append(dict(start="2026-02-23T00:00:00Z", end="2026-03-02T00:00:00Z",
                                    ledger=None, usage=None, activity=None))
        view = report.build(data)
        row = find(view, 3)
        self.assertIsNone(row["per_day"])
        self.assertIsNone(row["reviews"])
        self.assertIn("not observed yet", build.render(view))

    def test_issue_outside_every_period_is_listed(self):
        data = inputs()
        del data["periods"][1]
        view = report.build(data)
        self.assertEqual(sum("outside every period" in n for n in view["notes"]), 2)
        self.assertIn("outside the counted periods", build.render(view))


class ReopenTest(unittest.TestCase):
    def test_reopened_issue_stays_in_its_period_with_its_first_waits(self):
        data = inputs()
        view = report.build(data)
        row = issue(view, API, 2)
        self.assertEqual((row["period"], row["window"]["status"]), (0, "regressed"))
        self.assertEqual(row["waits"]["elapsed_ms"], 6.75 * HOUR)
        self.assertEqual(row["waits"]["retries"], 0)
        # Remove everything after the reopen, so that the issue is still open again.
        reopen = next(e["minute"] for e in data["events"] if e["kind"] == "reopened")
        data["events"] = [e for e in data["events"] if e["issue"] != "example/api#2"
                          or e["minute"] <= reopen]
        self.assertEqual(issue(report.build(data), API, 2)["waits"], row["waits"])

    def test_reopen_in_the_minute_of_acceptance_keeps_the_first_waits(self):
        data = inputs()
        usual = issue(report.build(data), API, 2)["waits"]
        reopen = next(e for e in data["events"] if e["kind"] == "reopened")
        data["events"].remove(reopen)
        place = 1 + next(n for n, e in enumerate(data["events"])
                         if e["issue"] == "example/api#2" and e["kind"] == "accepted")
        reopen["minute"] = data["events"][place - 1]["minute"]
        data["events"].insert(place, reopen)
        for record in data["log"]:
            if record["kind"] == "reopened":
                record["at"] = record["recorded_at"] = "2026-02-05T15:45:30Z"
        self.assertEqual(issue(report.build(data), API, 2)["waits"], usual)

    def test_work_started_in_the_minute_of_acceptance_is_not_a_retry(self):
        data = inputs()
        place = 1 + next(n for n, e in enumerate(data["events"]) if e["kind"] == "accepted")
        first = data["events"][place - 1]
        data["events"].insert(place, dict(id="x1", issue=first["issue"], minute=first["minute"],
                                          kind="started", attempt="api-1-b"))
        self.assertEqual(issue(report.build(data), API, 1)["waits"]["retries"], 0)
        # Late copies of old events change nothing.
        data["events"] += data["events"][:2]
        self.assertEqual(issue(report.build(data), API, 1)["waits"]["retries"], 0)

    def test_a_broken_span_of_later_rework_changes_nothing(self):
        data = inputs()
        span = next(s for s in data["spans"] if s.get("attempt") == "api-2-b"
                    and s["stage"] == "ci_queue")
        del span["start_ms"]
        self.assertTrue(issue(report.build(data), API, 2)["waits"]["fully_timed"])
        # An estimate made earlier is a plan. It does not mean that the attempt had begun.
        place = next(n for n, e in enumerate(data["events"]) if e["minute"] > 5000)
        data["events"].insert(place, dict(id="x1", minute=5000, issue="example/api#2", kind="cost",
                                          attempt="api-2-b", basis="estimated", usd="1"))
        self.assertTrue(issue(report.build(data), API, 2)["waits"]["fully_timed"])

    def test_an_unexplained_landing_after_the_window_is_unclear_rework(self):
        data = inputs()
        data["outcomes"][1]["outcomes"]["issues"]["1"]["associations"].append(
            dict(pull=24, strength="confirmed", basis="invented"))
        view = report.build(data)
        row = find(view, 0, WEB)
        self.assertEqual((row["windows"]["clean"], row["rework"]["unclear"]), (1, 1))
        self.assertTrue(any("web#1: pull request 24 landed after" in n for n in view["notes"]))
        landing = data["outcomes"][1]["outcomes"]["pulls"]["24"]["landing"]
        usual = dict(landing)
        landing.update(state="unknown", at=None)
        view = report.build(data)
        self.assertEqual(find(view, 0, WEB)["rework"]["unclear"], 1)
        self.assertTrue(any("pull request 24 may have landed" in n for n in view["notes"]))
        landing.update(state="not_on_default")
        self.assertEqual(find(report.build(data), 0, WEB)["rework"]["unclear"], 0)
        landing.update(usual)
        data["log"].append(dict(id="x1", repository=WEB, kind="follow_up", issue=1, pull=24,
                                at="2026-02-17T18:00:00Z", recorded_at="2026-02-17T18:00:00Z"))
        rework = find(report.build(data), 0, WEB)["rework"]
        self.assertEqual((rework["after"], rework["unclear"]), (1, 0))

    def accept_twice_in_one_minute(self, first_has_evidence):
        """Accept api#1 at minute 750, reopen it, retry it and accept it again, all at once."""
        data = inputs()
        place = 1 + next(n for n, e in enumerate(data["events"]) if e["kind"] == "accepted")
        data["events"][place:place] = [
            dict(id="x1", kind="reopened", minute=750, issue="example/api#1"),
            dict(id="x2", kind="started", minute=750, issue="example/api#1", attempt="api-1-b"),
            dict(id="x3", kind="accepted", minute=750, issue="example/api#1",
                 changes=["api-pull-11"])]
        if not first_has_evidence:
            record = next(r for r in data["log"] if r["kind"] == "accepted")
            self.assertEqual(record.pop("evidence"), "acceptance/api-1")
        for name, second, fields in (
                ("y1", 10, dict(kind="reopened")),
                ("y2", 40, dict(kind="accepted", pulls=[11], evidence="acceptance/api-1-again"))):
            at = "2026-02-02T12:30:%dZ" % second
            data["log"].append(dict(fields, id=name, repository=API, issue=1, at=at, recorded_at=at))
        data["outcomes"][0]["outcomes"]["issues"]["1"]["reopens"] = 1
        return data

    def test_retry_before_the_evidenced_acceptance_counts_within_one_minute(self):
        view = report.build(self.accept_twice_in_one_minute(first_has_evidence=False))
        row = issue(view, API, 1)
        self.assertEqual(row["accepted_at"], "2026-02-02T12:30:40Z")
        self.assertEqual((row["waits"]["problem"], row["waits"]["retries"]), (None, 1))
        self.assertEqual(find(view, 0, API)["rework"]["retried"], 1)

    def test_retry_after_the_evidenced_acceptance_does_not_count(self):
        row = issue(report.build(self.accept_twice_in_one_minute(first_has_evidence=True)), API, 1)
        self.assertEqual(row["accepted_at"], "2026-02-02T12:30:00Z")
        self.assertEqual((row["waits"]["problem"], row["waits"]["retries"]), (None, 0))
        self.assertEqual(row["window"]["status"], "regressed")

    def test_acceptances_that_cannot_be_told_apart_give_unknown_retries(self):
        data = self.accept_twice_in_one_minute(first_has_evidence=False)
        # Without the first record, nothing says which event had the evidence.
        data["log"].remove(next(r for r in data["log"] if r["kind"] == "accepted"))
        view = report.build(data)
        self.assertIn("cannot be matched", issue(view, API, 1)["waits"]["problem"])
        row = find(view, 0, API)
        self.assertEqual((row["rework"]["known"], row["waits"]["wait"]["unknown"]), (1, 1))
        self.assertIn("1 more unknown", build.show_rework(row)[0])

    def test_a_missing_acceptance_event_cannot_hide_a_retry(self):
        def late(data):
            next(e for e in data["events"] if e["id"] == "x3")["minute"] = 751

        def lost(data):
            data["events"] = [e for e in data["events"] if e["id"] != "x3"]
        for change in (late, lost):
            data = self.accept_twice_in_one_minute(first_has_evidence=False)
            change(data)
            view = report.build(data)
            self.assertIn("cannot be matched", issue(view, API, 1)["waits"]["problem"])
            rework = find(view, 0, API)["rework"]
            self.assertEqual((rework["known"], rework["retries"]), (1, 0))
            self.assertIn("1 more unknown", build.show_rework(find(view, 0, API))[0])

    def test_an_unrecorded_acceptance_beside_a_late_event_cannot_hide_a_retry(self):
        # One record and one event share the minute, but they are different acceptances.
        data = self.accept_twice_in_one_minute(first_has_evidence=False)
        data["log"].remove(next(r for r in data["log"] if r["kind"] == "accepted"))
        next(e for e in data["events"] if e["id"] == "x3")["minute"] = 751
        self.assertIn("cannot be matched", issue(report.build(data), API, 1)["waits"]["problem"])

    def test_an_acceptance_on_the_wrong_side_of_a_reopen_is_not_matched(self):
        # Each log has one acceptance in the minute. The event comes before the reopen and the
        # record after it, so they are different acceptances.
        data = self.accept_twice_in_one_minute(first_has_evidence=False)
        data["log"].remove(next(r for r in data["log"] if r["kind"] == "accepted"))
        data["events"] = [e for e in data["events"] if e["id"] != "x3"]
        view = report.build(data)
        waits = issue(view, API, 1)["waits"]
        self.assertIn("cannot be matched", waits["problem"])
        self.assertNotIn("retries", waits)
        row = find(view, 0, API)
        self.assertEqual((row["rework"]["known"], row["waits"]["wait"]["unknown"]), (1, 1))

    def test_records_of_the_same_second_have_no_order(self):
        data = self.accept_twice_in_one_minute(first_has_evidence=True)
        for record in data["log"]:
            if record["id"] == "y1":
                record["at"] = record["recorded_at"] = "2026-02-02T12:30:40Z"
        self.assertIn("cannot be matched", issue(report.build(data), API, 1)["waits"]["problem"])

    def test_a_landing_named_only_by_a_failed_acceptance_is_unclear_rework(self):
        data = inputs()
        usual = issue(report.build(data), WEB, 1)["accepted_at"]
        data["log"].append(dict(id="x1", repository=WEB, kind="accepted", issue=1, pulls=[23, 24],
                                evidence="acceptance/web-1-again", at="2026-02-17T19:00:00Z",
                                recorded_at="2026-02-17T19:00:00Z"))
        view = report.build(data)
        row = find(view, 0, WEB)
        self.assertEqual(issue(view, WEB, 1)["accepted_at"], usual)
        self.assertEqual((row["windows"]["clean"], row["windows"]["unclear"]), (1, 0))
        self.assertEqual((row["rework"]["after"], row["rework"]["unclear"]), (0, 1))
        self.assertTrue(any("web#1: pull request 24 landed after" in n for n in view["notes"]))

    def test_verified_once_however_often_it_is_accepted(self):
        view = report.build(inputs())
        self.assertEqual(sum(find(view, n, API)["accepted"] for n in range(3)), 4)


class EvidenceTest(unittest.TestCase):
    def test_waits_need_logs_that_agree(self):
        data = inputs()
        for event in data["events"]:
            if event["issue"] == "example/web#2" and event["kind"] == "accepted":
                event["minute"] += 1
        view = report.build(data)
        self.assertEqual(issue(view, WEB, 2)["waits"]["problem"],
                         "its acceptance cannot be matched to the event log")
        self.assertEqual(find(view, 1)["waits"]["elapsed"]["unknown"], 1)
        self.assertIn("1 more not timed", build.render(view))

    def test_missing_spans_can_move_critical_waits_either_way(self):
        data = inputs()
        view = report.build(data)
        self.assertEqual(issue(view, WEB, 2)["waits"]["wait_ms"], 24 * HOUR)
        page = build.render(view)
        self.assertIn("1 timed only in part", page)
        self.assertNotIn("at least 24", page)
        data["spans"].append(dict(id="x1", kind="span", issue="example/web#2", stage="local_build",
                                  start_ms=909_000_000, end_ms=997_200_000))
        self.assertEqual(issue(report.build(data), WEB, 2)["waits"]["wait_ms"], 0)

    def test_untimed_issue_has_unknown_waits_and_a_known_duration(self):
        data = inputs()
        data["spans"] = [s for s in data["spans"] if s["issue"] != "example/api#1"]
        data["events"] = [e for e in data["events"] if e["issue"] != "example/api#1"
                          or not e["kind"].startswith("review")]
        view = report.build(data)
        self.assertEqual((issue(view, API, 1)["waits"]["wait_ms"],
                          issue(view, API, 1)["waits"]["elapsed_ms"]), (None, 3.5 * HOUR))
        waits = find(view, 0, API)["waits"]
        self.assertEqual((waits["wait"]["issues"], waits["wait"]["unknown"]), (1, 1))
        self.assertEqual(waits["elapsed"]["issues"], 2)
        self.assertIn("no time recorded", build.render(view))

    def test_untimed_delivery_within_one_minute_is_not_zero_waiting(self):
        data = inputs()
        kept = [dict(e, minute=750) for e in data["events"] if e["issue"] == "example/api#1"
                and e["kind"] in ("started", "landed", "accepted")]
        data["events"] = sorted(kept + [e for e in data["events"] if e["issue"] != "example/api#1"],
                                key=lambda e: e["minute"])
        data["spans"] = [s for s in data["spans"] if s["issue"] != "example/api#1"]
        waits = issue(report.build(data), API, 1)["waits"]
        self.assertEqual((waits["elapsed_ms"], waits["wait_ms"]), (0, None))

    def test_an_answer_in_the_minute_of_the_read_does_not_resolve_a_review(self):
        data = inputs()
        for snapshot in data["outcomes"]:
            snapshot["read_at"] = "2026-02-18T23:59:30Z"
        data["events"].append(dict(id="x1", issue="example/web#3", minute=24479, kind="review",
                                   change="web-pull-23"))
        self.assertEqual(find(report.build(data), 2)["reviews"]["open"], 1)

    def test_an_unusable_span_makes_timing_partial(self):
        data = inputs()
        data["spans"].append(dict(id="x1", kind="span", issue="example/api#1", stage="local_build",
                                  start_ms=36_000_000))
        self.assertFalse(issue(report.build(data), API, 1)["waits"]["fully_timed"])

    def test_an_incomplete_event_log_gives_no_waits_or_retries(self):
        data = inputs()
        data["events_through"] = "2026-02-03T08:00:00Z"
        row = find(report.build(data), 0, WEB)
        self.assertEqual((row["waits"]["wait"]["unknown"], row["rework"]["known"]), (1, 0))
        self.assertIn("Unknown", build.show_rework(row)[0])

    def test_another_repository_cannot_land_the_change(self):
        data = inputs()
        event = next(e for e in data["events"]
                     if e["issue"] == "example/web#2" and e["kind"] == "landed")
        event["issue"] = "example/api#3"
        self.assertIn("does not accept", issue(report.build(data), WEB, 2)["waits"]["problem"])

    def test_a_repository_without_outcomes_stops_the_page(self):
        data = inputs()
        data["outcomes"][1]["read_at"] = "2026-02-20T00:00:00Z"
        with self.assertRaisesRegex(ValueError, "no GitHub outcomes by as_of for example/web"):
            report.build(data)
        data["events"][0]["issue"] = "A"
        with self.assertRaisesRegex(ValueError, "must name issues"):
            report.build(data)

    def test_unclear_window_is_not_called_incomplete(self):
        data = inputs()
        data["outcomes"][1]["outcomes"]["issues"]["1"]["reopens"] = 1
        cell = build.show_regressed(find(report.build(data), 0, WEB))
        self.assertIn("no window has a known result", cell)
        self.assertIn("1 unclear", cell)
        self.assertIn("1 more unclear", build.show_rework(find(report.build(data), 0, WEB))[1])

    def test_unwatched_window_is_not_shown_as_running(self):
        data = inputs()
        data["log"] = [r for r in data["log"] if r["kind"] != "watched"]
        page = build.render(report.build(data))
        self.assertIn("not watched to 9 Feb", page)
        self.assertNotIn("pending until 9 Feb", page)
        self.assertIn("pending until 24 Feb", page)

    def test_no_events_means_unknown_waits_and_reviews(self):
        data = inputs()
        data["events"] = [e for e in data["events"] if e["issue"].startswith(API)]
        view = report.build(data)
        row = find(view, 0, WEB)
        self.assertEqual(row["waits"]["wait"]["issues"], 0)
        self.assertIn("Unknown", build.show_spread(row["waits"]["wait"], row))
        self.assertIn("Unknown", build.show_reviews(row, view))
        self.assertIn("no events for example/web", build.show_reviews(find(view, 0), view))

    def test_reviews_are_unknown_after_the_event_log_ends(self):
        data = inputs()
        data["events_through"] = "2026-02-12T00:00:00Z"
        view = report.build(data)
        self.assertIsNotNone(find(view, 0)["reviews"])
        self.assertIsNone(find(view, 1)["reviews"])
        self.assertIn("complete only to 2026-02-12", build.render(view))

    def test_unmatched_records_are_listed(self):
        data = inputs()
        data["events"].append(dict(id="x1", issue="example/web#99", minute=24480, kind="queued"))
        data["spans"].append(dict(kind="span", id="x2", issue="example/web#98", stage="merge"))
        notes = report.build(data)["notes"]
        self.assertTrue(any("example/web#99" in note for note in notes))
        self.assertTrue(any("Span x2" in note for note in notes))

    def test_landing_of_another_issue_can_complete_an_acceptance(self):
        data = inputs()
        # web#2 now lands inside a parent change that belongs to web#4.
        for event in data["events"]:
            if event["issue"] == "example/web#2" and event["kind"] == "landed":
                event["into"] = "web-parent"
                at = event["minute"]
        place = 1 + max(n for n, e in enumerate(data["events"]) if e["minute"] <= at)
        data["events"].insert(place, dict(id="x1", issue="example/web#4", minute=at, kind="landed",
                                          change="web-parent"))
        self.assertIsNone(issue(report.build(data), WEB, 2)["waits"]["problem"])


class SettingsTest(unittest.TestCase):
    def test_bad_settings_are_refused(self):
        def change(**fields):
            return lambda s: s.update(fields)

        def period(**fields):
            return lambda s: s["periods"][1].update(fields)
        cases = [
            (change(extra=1), "exactly these fields"), (change(note=" "), "note"),
            (change(as_of="today"), "as_of"), (change(log=3), "file names"),
            (change(periods=[]), "at least one"),
            (change(minute_zero="2026-02-03T00:00:00Z"), "follow minute_zero"),
            (period(start="2026-02-08T00:00:00Z"), "without overlaps"),
            (period(end="2026-02-16T01:00:00Z"), "midnights"),
            (period(ledger=None), "or set all to null"), (period(more=1), "exactly these fields"),
            (period(ledger=False, usage=None, activity=None), "or set all to null"),
            (period(ledger=None, usage="", activity=None), "or set all to null"),
        ]
        for edit, message in cases:
            settings = report.load_json(build.SETTINGS)
            edit(settings)
            with self.assertRaisesRegex(ValueError, message):
                report.check(settings)

    def test_malformed_github_status_is_refused(self):
        data = inputs()
        for status in (None, "landde"):
            data["outcomes"][0]["outcomes"]["issues"]["1"]["status"] = status
            with self.assertRaisesRegex(ValueError, "no valid status"):
                report.build(data)

    def test_a_bad_file_writes_no_page(self):
        with tempfile.TemporaryDirectory() as folder:
            settings = Path(folder) / "settings.json"
            settings.write_text("{}", encoding="utf-8")
            with self.assertRaises(SystemExit) as stop, contextlib.redirect_stderr(io.StringIO()):
                build.main(["--settings", str(settings), "--out", folder + "/out"])
            self.assertEqual(stop.exception.code, 2)
            self.assertFalse((Path(folder) / "out").exists())


if __name__ == "__main__":
    unittest.main()
