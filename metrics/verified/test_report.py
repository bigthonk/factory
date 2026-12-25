import contextlib
import io
import json
import random
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from metrics.scorecard import scorecard
from metrics.verified import report
from metrics.verified.report import FIXTURES, build, load, to_json, to_markdown

ROOT = Path(__file__).resolve().parents[2]
REPO = "example/tools"


def day(number, clock="00:00:00"):
    return "2026-03-%02dT%sZ" % (number, clock)


def pull(landed=None, state=None, via=None, checks="missing", not_before=None, older=()):
    state = state or ("landed" if landed else "not_merged")
    return dict(
        state="closed" if state == "not_merged" else "merged",
        landing=dict(state=state, at=landed, not_before=not_before or landed, via=via),
        checks=dict(verdict=checks, other_green_revisions=list(older)), unresolved_references=[])


def issue(firm=(), loose=(), status="landed", reopens=0, links=0):
    ties = [dict(pull=p, strength="stated") for p in firm] + [dict(pull=p, strength="uncertain") for p in loose]
    return dict(status=status, reopens=reopens, associations=ties, unidentified_links=links,
                unidentified_commits=[])


def outcomes(issues, pulls, read_at=day(28), repository=REPO):
    return dict(repository=repository, read_at=read_at, outcomes=dict(
        issues={str(n): row for n, row in issues.items()}, pulls={str(n): row for n, row in pulls.items()}))


def records(*rows, watched=day(28)):
    """Turn (kind, at, fields) rows into records with generated IDs."""
    rows += (("watched", watched, {}),) if watched else ()
    return [dict(dict(id="e%d" % n, repository=REPO, kind=kind, at=at, recorded_at=at), **fields)
            for n, (kind, at, fields) in enumerate(rows)]


def accepted(at, *pulls, number=1, **extra):
    return "accepted", at, dict(issue=number, pulls=list(pulls), evidence="acceptance/one", **extra)


ONE = outcomes({1: issue([10])}, {10: pull(day(3))})


def first(result):
    return result["issues"][0]


def window(result):
    return first(result)["window"]["status"]


class FixtureTests(unittest.TestCase):
    """Expected values are worked out by hand in README.md, not copied from the output."""

    def setUp(self):
        self.outcomes = load(FIXTURES / "outcomes.jsonl")
        self.log = load(FIXTURES / "log.jsonl")
        self.report = build(self.outcomes, self.log)

    def test_issue_states_and_merge_volume(self):
        total = self.report["summary"]
        self.assertEqual(total["issues"], dict(accepted=9, unverified=2, unclear=1, not_landed=3))
        self.assertEqual(total["merged_pulls"], dict(
            accepted=dict(merged=11, on_default=11), rework=dict(merged=3, on_default=3),
            unverified=dict(merged=3, on_default=2), uncertain_link=dict(merged=1, on_default=1),
            no_link=dict(merged=1, on_default=1)))

    def test_cohorts(self):
        rows = [(c["week"], c["repository"][8:], c["landed_pulls"], c["accepted_issues"],
                 *c["windows"].values(), c["pending_with_regression"], c["late_evidence"])
                for c in self.report["cohorts"]]
        self.assertEqual(rows, [  # pending, regressed, clean, unclear, pending but regressed, late
            ("2025-12-29", "widgets", 3, 3, 0, 2, 1, 0, 0, 0),
            ("2026-01-05", "gadgets", 4, 2, 0, 0, 1, 1, 0, 0),
            ("2026-01-05", "widgets", 5, 2, 0, 1, 1, 0, 0, 1),
            ("2026-01-12", "gadgets", 6, 2, 2, 0, 0, 0, 1, 0)])

    def test_first_pass_rate_and_intervention_minutes(self):
        total = self.report["summary"]
        self.assertEqual(total["first_check"], dict(passed=5, observed=7, missing=2))
        self.assertEqual(total["interventions"], dict(
            minutes=82, count=6, without_minutes=1, issues=dict(observed=4, incomplete=1, missing=4)))

    def test_regressions(self):
        total = self.report["summary"]
        self.assertEqual(total["issues_by_regression"], dict(reopened=2, reverted=1, follow_up=1))
        self.assertEqual(total["issues_regressed_later"], 1)

    def test_published_reports_match(self):
        self.assertEqual((FIXTURES / "report.json").read_text(encoding="utf-8"), to_json(self.report))
        self.assertEqual((FIXTURES / "report.md").read_text(encoding="utf-8"), to_markdown(self.report))

    def test_retries_and_arrival_order_change_nothing(self):
        for seed in range(20):
            shuffled = self.log + random.Random(seed).sample(self.log, 15)
            random.Random(seed).shuffle(shuffled)
            again = build(self.outcomes[::-1] + self.outcomes, shuffled)
            self.assertEqual(to_json(again), to_json(self.report))

    def test_late_evidence_restates_the_original_week(self):
        before = build(self.outcomes, self.log, "2026-01-19T08:00:00Z")
        row = next(r for r in before["issues"] if (r["repository"], r["issue"]) == ("example/widgets", 7))
        self.assertEqual((row["state"], row["reason"]), ("unverified", "no acceptance record"))
        self.assertEqual(before["recorded_later"], 1)
        self.assertEqual([c["accepted_issues"] for c in before["cohorts"]], [3, 2, 1, 2])
        self.assertEqual([c["accepted_issues"] for c in self.report["cohorts"]], [3, 2, 2, 2])


class InterfaceTests(unittest.TestCase):
    def test_the_widgets_outcomes_are_what_the_adapter_prints(self):
        printed = subprocess.run(
            [sys.executable, str(ROOT / "integrations/github/run.py")], check=True, capture_output=True)
        self.assertEqual(load(FIXTURES / "outcomes.jsonl")[0]["outcomes"], json.loads(printed.stdout))

    def test_agrees_with_the_scorecard_on_its_own_fixture(self):
        events = load(scorecard.SAMPLE)
        card = scorecard.build(events)
        raw, _, _, reached, _, _ = scorecard.collect(events)
        changes = set().union(*(row["changes"] for row in raw.values()))
        issues = {name: n for n, name in enumerate(sorted(raw), 1)}
        pulls = {name: n for n, name in enumerate(sorted(changes), 100)}

        def at(minute):
            return day(2, "00:%02d:00" % minute)

        snapshot = outcomes(
            {issues[k]: issue([pulls[c] for c in row["changes"]], reopens=row["reopened"])
             for k, row in raw.items()},
            {n: pull(at(reached[c]) if c in reached else None, checks="passed") for c, n in pulls.items()})
        rows = []
        for event in events:
            extra = {"issue": issues[event["issue"]]}
            if event["kind"] in ("passed", "failed"):
                extra["pull"] = pulls[event["change"]]
            elif event["kind"] == "accepted":
                extra.update(pulls=[pulls[c] for c in event["changes"]], evidence="acceptance/sample")
            elif event["kind"] not in ("reopened", "intervention"):
                continue
            rows.append((event["kind"], at(event["minute"]), extra))
        result = {r["issue"]: r for r in build([snapshot], records(*rows))["issues"]}
        for name, old in card["issues"].items():
            new = result[issues[name]]
            with self.subTest(issue=name):
                self.assertEqual(new["interventions"]["count"], old["interventions"])
                if old["accepted_minute"] is not None:
                    self.assertEqual(new["accepted_at"], at(old["accepted_minute"]))
                    self.assertEqual(new["first_check"], old["first_check"]["result"])
        # The scorecard drops F when it is reopened. Here it stays in its cohort as a regression.
        self.assertEqual([k for k, n in issues.items() if result[n]["state"] == "accepted"], ["A", "B", "C", "F"])
        self.assertEqual(result[issues["F"]]["regressions"][0]["kind"], "reopened")

    def test_command_line(self):
        def run(*arguments):
            with mock.patch.object(sys, "argv", ["report", *arguments]), \
                    contextlib.redirect_stdout(io.StringIO()) as out, \
                    contextlib.redirect_stderr(io.StringIO()) as err:
                try:
                    report.main()
                    return 0, out.getvalue(), err.getvalue()
                except SystemExit as stop:
                    return stop.code, out.getvalue(), err.getvalue()

        self.assertEqual(run(), (0, (FIXTURES / "report.md").read_text(encoding="utf-8"), ""))
        code, out, err = run("--as-of", "2026-01-01T00:00:00Z")
        self.assertEqual((code, out), (2, ""))
        self.assertIn("no outcomes were read by 2026-01-01T00:00:00Z", err)


class AcceptanceTests(unittest.TestCase):
    def test_a_landing_is_not_an_acceptance(self):
        result = build([ONE], records())
        self.assertEqual((first(result)["state"], first(result)["reason"]), ("unverified", "no acceptance record"))
        self.assertEqual(result["summary"]["merged_pulls"]["unverified"], dict(merged=1, on_default=1))

    def test_acceptance_needs_evidence_which_may_come_later(self):
        bare = ("accepted", day(3), dict(issue=1, pulls=[10]))
        self.assertEqual(first(build([ONE], records(bare)))["reason"], "acceptance has no evidence")
        self.assertEqual(first(build([ONE], records(bare, accepted(day(4), 10))))["accepted_at"], day(4))

    def test_several_pulls_deliver_once_when_the_last_one_lands(self):
        snapshot = outcomes({1: issue([10, 11, 12])},
                            {10: pull(day(3)), 11: pull(day(5)), 12: pull(state="not_merged")})
        result = build([snapshot], records(accepted(day(4), 10, 11), accepted(day(6), 10, 11)))
        self.assertEqual((first(result)["accepted_at"], result["summary"]["accepted_issues"]), (day(5), 1))
        blocked = build([snapshot], records(accepted(day(4), 10, 12)))
        self.assertEqual(first(blocked)["state"], "unverified")

    def test_the_same_number_in_two_repositories_is_two_issues(self):
        other = outcomes({1: issue([10])}, {10: pull(day(3))}, repository="example/other")
        log = records(accepted(day(3), 10), accepted(day(3), 10, repository="example/other"))
        result = build([ONE, other], log)
        self.assertEqual(result["summary"]["accepted_issues"], 2)
        self.assertEqual([r["window"]["status"] for r in result["issues"]], ["pending", "clean"])

    def test_one_pull_can_deliver_two_issues(self):
        snapshot = outcomes({1: issue([10]), 2: issue([10])}, {10: pull(day(3))})
        total = build([snapshot], records(accepted(day(3), 10), accepted(day(3), 10, number=2)))["summary"]
        self.assertEqual((total["accepted_issues"], total["landed_pulls"]), (2, 1))

    def test_acceptance_record_can_supply_a_missing_link(self):
        snapshot = outcomes({1: issue(status="unknown")}, {10: pull(day(3))})
        self.assertEqual(build([snapshot], [])["merged_pulls"][0]["link"], "no_link")
        result = build([snapshot], records(accepted(day(3), 10)))
        self.assertEqual((first(result)["state"], result["merged_pulls"][0]["link"]), ("accepted", "accepted"))

    def test_reopen_or_revert_before_delivery_voids_the_acceptance(self):
        snapshot = outcomes({1: issue([10], reopens=1)}, {10: pull(day(5))})
        result = build([snapshot], records(accepted(day(3), 10), ("reopened", day(4), dict(issue=1))))
        self.assertEqual(first(result)["reason"], "reopened before the accepted change landed")
        result = build([ONE], records(("reverted", day(4), dict(pull=10)), accepted(day(5), 10)))
        self.assertEqual(first(result)["reason"], "acceptance names a reverted pull request")

    def test_an_acceptance_that_does_not_stand_is_still_a_link(self):
        snapshot = outcomes({1: issue(status="open")}, {10: pull(day(3))})
        result = build([snapshot], records(("reverted", day(4), dict(pull=10)), accepted(day(5), 10)))
        self.assertEqual((first(result)["state"], result["merged_pulls"][0]["link"]), ("unverified", "unverified"))

    def test_unknown_landing_time_gives_no_cohort(self):
        snapshot = outcomes({1: issue([10])}, {10: pull(state="landed", not_before=day(2))})
        result = build([snapshot], records(accepted(day(3), 10)))
        self.assertEqual((first(result)["state"], first(result)["week"]), ("unclear", None))
        self.assertEqual([(c["week"], c["landed_pulls"], c["accepted_issues"]) for c in result["cohorts"]],
                         [(None, 1, 0)])
        self.assertIn("| undated |", to_markdown(result))
        # A weaker record that follows does not hide the acceptance.
        again = build([snapshot], records(accepted(day(3), 10), ("accepted", day(4), dict(issue=1, pulls=[10]))))
        self.assertEqual(first(again)["reason"], "accepted, but the landing time is unknown")


class WindowTests(unittest.TestCase):
    def test_a_window_is_pending_until_both_sources_cover_all_of_it(self):
        log = accepted(day(3), 10)
        self.assertEqual(window(build([ONE], records(log, watched=day(10)))), "clean")
        self.assertEqual(window(build([ONE], records(log, watched=day(9, "23:59:59")))), "pending")
        self.assertEqual(window(build([ONE], records(log, watched=None))), "pending")
        early = dict(ONE, read_at=day(9))
        self.assertEqual(window(build([early], records(log))), "pending")
        # Time passing does not complete a window that nobody watched.
        self.assertEqual(window(build([early], records(log), day(30))), "pending")

    def test_the_window_is_half_open(self):
        def reopened(at):
            snapshot = outcomes({1: issue([10], reopens=1)}, {10: pull(day(3))})
            return build([snapshot], records(accepted(day(3), 10), ("reopened", at, dict(issue=1))))

        for at, status, later in ((day(3), "regressed", 0), (day(9, "23:59:59"), "regressed", 0),
                                  (day(10), "clean", 1)):
            result = reopened(at)
            self.assertEqual((window(result), result["summary"]["issues_regressed_later"]), (status, later))

    def test_a_second_acceptance_does_not_move_the_cohort(self):
        snapshot = outcomes({1: issue([10, 11], reopens=1)}, {10: pull(day(3)), 11: pull(day(18))})
        result = build([snapshot], records(
            accepted(day(3), 10), ("reopened", day(5), dict(issue=1)), accepted(day(18), 11)))
        self.assertEqual((first(result)["week"], window(result)), ("2026-03-02", "regressed"))
        self.assertEqual(result["summary"]["accepted_issues"], 1)

    def test_reverting_a_carrier_regresses_every_issue_it_carried(self):
        snapshot = outcomes({1: issue([10]), 2: issue([11])},
                            {10: pull(day(3), via=11), 11: pull(day(3), via=11), 12: pull(day(6))})
        result = build([snapshot], records(
            accepted(day(3), 10), accepted(day(3), 11, number=2), ("reverted", day(20), dict(pull=11, by=12))))
        self.assertEqual([r["window"]["status"] for r in result["issues"]], ["regressed", "regressed"])
        # The merge time on GitHub wins over the time in the log.
        self.assertEqual(first(result)["regressions"], [dict(kind="reverted", at=day(6), pull=11, in_window=True)])
        self.assertEqual(result["merged_pulls"][2]["link"], "rework")

    def test_the_same_regression_recorded_twice_counts_once(self):
        fix = ("follow_up", day(6), dict(issue=1, pull=11))
        result = build([outcomes({1: issue([10])}, {10: pull(day(3)), 11: pull(day(5))})],
                       records(accepted(day(3), 10), fix, fix))
        self.assertEqual(first(result)["regressions"], [dict(kind="follow_up", at=day(5), pull=11, in_window=True)])

    def test_a_fix_named_in_the_first_acceptance_is_part_of_the_delivery(self):
        snapshot = outcomes({1: issue([10, 11])}, {10: pull(day(3)), 11: pull(day(5))})
        rework = [("follow_up", day(5), dict(issue=1, pull=11)), ("reverted", day(5), dict(pull=10, by=11))]
        result = build([snapshot], records(accepted(day(4), 11), *rework))
        self.assertEqual((window(result), first(result)["regressions"]), ("clean", []))
        result = build([snapshot], records(accepted(day(4), 10), *rework))
        self.assertEqual([r["kind"] for r in first(result)["regressions"]], ["follow_up", "reverted"])

    def test_an_undated_reopen_leaves_the_result_unclear(self):
        snapshot = outcomes({1: issue([10], reopens=1)}, {10: pull(day(3))})
        self.assertEqual(window(build([snapshot], records(accepted(day(3), 10)))), "unclear")
        with self.assertRaisesRegex(ValueError, "more reopens than GitHub"):
            build([ONE], records(("reopened", day(4), dict(issue=1))))

    def test_an_unexplained_later_landing_leaves_the_result_unclear(self):
        log = accepted(day(3), 10)
        for later in (pull(day(5)), pull(state="landed", not_before=day(1)), pull(state="unknown", not_before=day(4))):
            snapshot = outcomes({1: issue([10, 11])}, {10: pull(day(3)), 11: later})
            self.assertEqual(window(build([snapshot], records(log))), "unclear")
        snapshot = outcomes({1: issue([10, 11])}, {10: pull(day(3)), 11: pull(day(5))})
        fix = ("follow_up", day(5), dict(issue=1, pull=11))
        self.assertEqual(window(build([snapshot], records(log, fix))), "regressed")
        self.assertEqual(window(build([snapshot], records(log, accepted(day(5), 10, 11)))), "clean")

    def test_a_logged_revert_and_a_landing_in_the_same_stack_are_explained(self):
        snapshot = outcomes({1: issue([10, 11])}, {10: pull(day(3)), 11: pull(state="landed", not_before=day(5))})
        result = build([snapshot], records(accepted(day(3), 10), ("reverted", day(20), dict(pull=10, by=11))))
        self.assertEqual((window(result), first(result)["window"]["loose_ends"]), ("clean", []))
        snapshot = outcomes({1: issue([10, 11])}, {10: pull(day(3), via=11), 11: pull(day(3))})
        self.assertEqual(window(build([snapshot], records(accepted(day(2), 10)))), "clean")


class CoverageTests(unittest.TestCase):
    def check(self, *checks, pulls=None):
        pulls = pulls or {10: pull(day(3))}
        rows = [(kind, at, dict(issue=1, pull=number)) for kind, at, number in checks]
        return first(build([outcomes({1: issue(pulls)}, pulls)], records(accepted(day(4), 10), *rows)))["first_check"]

    def test_first_check(self):
        self.assertEqual(self.check(), "missing")
        self.assertEqual(self.check(("failed", day(2), 10), ("passed", day(1), 10)), "passed")
        self.assertEqual(self.check(("failed", day(1), 10), ("passed", day(1), 10)), "missing")
        self.assertEqual(self.check(("passed", day(4), 10)), "missing")  # It landed before this check.

    def test_a_replaced_pull_with_unlogged_checks_hides_the_first_one(self):
        for verdict, expected in (("failed", "missing"), ("missing", "passed")):
            pulls = {9: pull(checks=verdict), 10: pull(day(3))}
            self.assertEqual(self.check(("passed", day(2), 10), pulls=pulls), expected)
        self.assertEqual(self.check(("failed", day(1), 9), ("passed", day(2), 10), pulls=pulls), "failed")
        pulls[9] = pull(older=["old-head"])
        self.assertEqual(self.check(("passed", day(2), 10), pulls=pulls), "missing")

    def test_intervention_minutes_keep_zero_unknown_and_missing_apart(self):
        for minutes, expected in (((), ("missing", 0, 0, 0)), ((0,), ("observed", 0, 0, 0)),
                                  ((5, 7), ("observed", 2, 12, 0)), ((5, None), ("incomplete", 2, 5, 1)),
                                  ((None,), ("incomplete", 1, 0, 1))):
            rows = [("intervention", day(4), dict(issue=1, **({} if m is None else {"minutes": m}))) for m in minutes]
            people = first(build([ONE], records(*rows)))["interventions"]
            self.assertEqual(tuple(people[k] for k in ("status", "count", "minutes", "without_minutes")), expected)


class InputTests(unittest.TestCase):
    def test_records_without_a_match_are_listed(self):
        result = build([ONE], records(accepted(day(3), 10, number=7), accepted(day(3), 99),
                                      accepted(day(3), 10, repository="example/other")))
        self.assertEqual([u["reason"] for u in result["unmatched_records"]], [
            "issue not in the outcomes", "pull request not in the outcomes", "repository has no outcomes"])
        self.assertEqual(result["summary"]["accepted_issues"], 0)

    def test_rework_on_an_unknown_issue_or_pull_is_not_a_link(self):
        snapshot = outcomes({}, {18: pull(day(3))})
        for row in (("follow_up", day(5), dict(issue=999, pull=18)), ("reverted", day(5), dict(pull=999, by=18))):
            result = build([snapshot], records(row))
            self.assertEqual((result["merged_pulls"][0]["link"], len(result["unmatched_records"])), ("no_link", 1))

    def test_links_that_github_does_not_name_are_listed(self):
        result = build([outcomes({1: issue(status="unknown", links=2)}, {})], [])
        self.assertEqual(result["unnamed_links"], [dict(repository=REPO, issue=1, count=2)])
        self.assertIn("GitHub does not name", to_markdown(result))

    def test_the_latest_read_wins_and_contradictions_stop_the_run(self):
        old = outcomes({1: issue(status="open")}, {}, read_at=day(2))
        self.assertEqual(first(build([ONE, old], []))["state"], "unverified")
        self.assertEqual(first(build([ONE, old], [], day(27)))["state"], "not_landed")
        with self.assertRaisesRegex(ValueError, "two different outcomes"):
            build([ONE, dict(old, read_at=day(28))], [])
        log = records(accepted(day(3), 10))
        with self.assertRaisesRegex(ValueError, "conflicting event ID"):
            build([ONE], log + [dict(log[0], pulls=[11])])

    def test_bad_input_is_refused(self):
        good = records(accepted(day(3), 10))[0]
        changes = [("kind", "merged"), ("kind", []), ("at", "2026-02-30T00:00:00Z"), ("at", 5), ("issue", True),
                   ("issue", 0), ("pulls", []), ("pulls", 10), ("evidence", ""), ("evidence", None),
                   ("evidence", "https://example.com/private"), ("recorded_at", day(2)), ("note", "x"),
                   ("repository", "a|b"), ("id", None)]
        for field, value in changes:
            with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                build([ONE], [dict(good, **{field: value})])
        for minutes in (-1, 1.5, 0.0, True, False, "5", None):
            with self.assertRaises(ValueError):
                build([ONE], records(("intervention", day(3), dict(issue=1, minutes=minutes))))
        for record in (None, {}, dict(ONE, read_at="today"), dict(ONE, outcomes={}),
                       outcomes({1: issue([99])}, {}), outcomes({}, {1: pull(state="lost")})):
            with self.subTest(record=record), self.assertRaises(ValueError):
                build([record], [])
        for as_of in ("today", 5):
            with self.assertRaises(ValueError):
                build([ONE], [], as_of)
        with self.assertRaises(ValueError):
            build([], [])


if __name__ == "__main__":
    unittest.main()
