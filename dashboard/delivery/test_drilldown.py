import contextlib
import copy
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from html.parser import HTMLParser
from pathlib import Path

from dashboard.delivery import build as delivery_build
from dashboard.delivery import drilldown, drilldown_data as data
from metrics.scorecard import scorecard
from metrics.verified import report as verified

ROOT = Path(__file__).resolve().parents[2]
VOID = {"meta"}
VERIFIED_DATA = data.load_json_file(drilldown.DEFAULT_VERIFIED)
SCORECARD_DATA = data.load_json_file(drilldown.DEFAULT_SCORECARD)


def v_copy():
    return copy.deepcopy(VERIFIED_DATA)


def s_copy():
    return copy.deepcopy(SCORECARD_DATA)


def isolated_env(home_dir, **extra):
    """Build a subprocess environment isolated from the caller's HOME and tokens."""
    home = Path(home_dir)
    env = {
        k: v for k, v in os.environ.items()
        if k not in ("HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME",
                     "GH_TOKEN", "GITHUB_TOKEN", "OPENAI_API_KEY", "ANTHROPIC_API_KEY")
    }
    env.update(
        HOME=str(home),
        XDG_CONFIG_HOME=str(home / ".config"),
        XDG_DATA_HOME=str(home / ".local" / "share"),
        XDG_CACHE_HOME=str(home / ".cache"),
    )
    env.update(extra)
    return env


class ParsedHTML(HTMLParser):
    """Parse HTML strictly, collecting tags, IDs, links and visible text."""

    def __init__(self, page):
        super().__init__()
        self.tags = []
        self.open = []
        self.text = ""
        self.feed(page)
        self.close()
        assert not self.open, f"unclosed tags: {self.open}"

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))
        if tag not in VOID:
            self.open.append(tag)

    def handle_endtag(self, tag):
        assert self.open.pop() == tag, f"mismatched end tag: {tag}"

    def handle_data(self, chunk):
        self.text += chunk


class FixtureIntegrityTest(unittest.TestCase):
    def test_bundled_fixtures_match_upstream_generators(self):
        v_built = verified.build(
            scorecard.load(ROOT / "metrics" / "verified" / "fixtures" / "outcomes.jsonl"),
            scorecard.load(ROOT / "metrics" / "verified" / "fixtures" / "log.jsonl"),
        )
        self.assertEqual(VERIFIED_DATA, v_built)
        sc_built = scorecard.build(
            scorecard.load(drilldown.HERE / "fixtures" / "drilldown_events.jsonl"),
            as_of=26460,
        )
        self.assertEqual(SCORECARD_DATA, sc_built)

    def test_existing_throughput_dashboard_is_preserved_in_isolated_home(self):
        with tempfile.TemporaryDirectory() as folder, tempfile.TemporaryDirectory() as home:
            subprocess.run(
                [sys.executable, "-m", "dashboard.delivery.build", "--out", folder],
                cwd=ROOT, check=True, stdout=subprocess.DEVNULL, env=isolated_env(home),
            )
            self.assertEqual(
                (Path(folder) / "index.html").read_bytes(),
                (delivery_build.HERE / "fixtures" / "dashboard.html").read_bytes(),
            )


class ReconciliationAndScenariosTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.view = data.build(v_copy(), s_copy())

    def test_all_cohort_totals_coverage_and_set_membership_reconcile(self):
        all_view = self.view["cohorts_by_id"]["all"]
        c = all_view["counts"]
        v_sum = VERIFIED_DATA["summary"]
        s_out = SCORECARD_DATA["summary"]["outcomes"]

        self.assertEqual(c["landed_pulls"], v_sum["landed_pulls"])
        self.assertEqual(c["merged_pulls_total"], len(VERIFIED_DATA["merged_pulls"]))
        self.assertEqual(c["accepted"], v_sum["accepted_issues"])
        self.assertEqual(c["clean"], v_sum["windows"]["clean"])
        self.assertEqual(c["observing"], v_sum["windows"]["pending"])
        self.assertEqual(c["pending_regressed"], v_sum["pending_with_regression"])
        self.assertEqual(c["regressed_complete"], v_sum["windows"]["regressed"])
        self.assertEqual(c["unclear_window"], v_sum["windows"]["unclear"])
        self.assertEqual(
            c["clean"] + c["observing"] + c["regressed_complete"] + c["unclear_window"],
            c["accepted"],
        )
        self.assertEqual(
            c["pending_running"] + c["pending_unwatched"] + c["pending_regressed"],
            c["observing"],
        )
        self.assertEqual(c["reopened_7d"], v_sum["issues_by_regression"]["reopened"])
        self.assertEqual(c["reverted_7d"], v_sum["issues_by_regression"]["reverted"])
        self.assertEqual(c["follow_up_7d"], v_sum["issues_by_regression"]["follow_up"])
        self.assertEqual(c["regressed_later"], v_sum["issues_regressed_later"])
        self.assertEqual(c["late_evidence"], v_sum["late_evidence"])
        self.assertEqual(c["unverified"], v_sum["issues"]["unverified"])
        self.assertEqual(c["unclear_issues"], v_sum["issues"]["unclear"])
        self.assertEqual(c["not_landed"], v_sum["issues"]["not_landed"])
        self.assertEqual(c["merged_issues"], s_out["landed"])
        self.assertEqual(c["deduplicated_issues"], len(VERIFIED_DATA["issues"]))

        recon = {r["metric"]: r for r in all_view["reconciliation"]}
        # B1: Landed PRs vs Scorecard changes on default is incomparable.
        self.assertEqual(recon["Landed pull requests (on default)"]["status"], "incomparable_measure")
        # B1: On All cohorts, widgets#10 has no scorecard entry -> partial_coverage (never green reconciled!).
        self.assertEqual(recon["Landed issues (deduplicated)"]["status"], "partial_coverage")
        self.assertIn("example/widgets#10", recon["Landed issues (deduplicated)"]["explanation"])
        self.assertEqual(recon["Reopened issues (7-day window)"]["status"], "partial_coverage")
        # Accepted (widgets#5 vs gadgets#3) and Unverified (gadgets#3 vs widgets#5) are explained_difference!
        self.assertEqual(recon["Verified accepted issues"]["status"], "explained_difference")
        self.assertIn("8 matched in both", recon["Verified accepted issues"]["explanation"])
        self.assertIn("example/widgets#5", recon["Verified accepted issues"]["explanation"])
        self.assertIn("example/gadgets#3", recon["Verified accepted issues"]["explanation"])
        self.assertEqual(recon["Unverified landed issues"]["status"], "explained_difference")
        self.assertIn("1 matched in both", recon["Unverified landed issues"]["explanation"])
        self.assertIn("example/gadgets#3", recon["Unverified landed issues"]["explanation"])
        self.assertIn("example/widgets#5", recon["Unverified landed issues"]["explanation"])
        # S3: Confirmed off-default merges and scorecard verified_off_default are separate incomparable rows.
        self.assertEqual(recon["Confirmed off-default merges (verified)"]["status"], "incomparable_measure")
        self.assertEqual(recon["Scorecard accepted without default landing"]["status"], "incomparable_measure")
        self.assertEqual(recon["Clean (complete 7-day window)"]["status"], "verified_only")

        # On example/gadgets, all 5 verified issues ARE in scorecard (100% coverage) -> reconciled where sets match!
        g_recon = {r["metric"]: r for r in self.view["cohorts_by_id"]["repo:example/gadgets"]["reconciliation"]}
        self.assertEqual(g_recon["Landed issues (deduplicated)"]["status"], "reconciled")
        self.assertEqual(g_recon["Reopened issues (7-day window)"]["status"], "reconciled")
        self.assertEqual(g_recon["Deduplicated issues coverage"]["status"], "reconciled")
        self.assertEqual(g_recon["Verified accepted issues"]["status"], "explained_difference")

        # Weekly cohort -> cohort_scope_limit; verified-only -> missing_source.
        wk_recon = {
            r["metric"]: r
            for r in self.view["cohorts_by_id"]["cohort:2026-01-05/example/widgets"]["reconciliation"]
        }
        self.assertEqual(wk_recon["Verified accepted issues"]["status"], "cohort_scope_limit")
        no_sc_recon = {
            r["metric"]: r
            for r in data.build(v_copy(), None)["cohorts_by_id"]["all"]["reconciliation"]
        }
        self.assertEqual(no_sc_recon["Verified accepted issues"]["status"], "missing_source")

    def test_absent_and_partial_scorecard_coverage_never_mark_reconciled(self):
        # B1: Generic A..G scorecard has ZERO matching issues for example/gadgets!
        generic_sc = data.load_json_file(ROOT / "metrics" / "scorecard" / "fixtures" / "scorecard.json")
        view = data.build(v_copy(), generic_sc)
        g_recon = {r["metric"]: r for r in view["cohorts_by_id"]["repo:example/gadgets"]["reconciliation"]}
        for metric in ("Landed issues (deduplicated)", "Verified accepted issues",
                       "Reopened issues (7-day window)", "Unverified landed issues",
                       "Deduplicated issues coverage"):
            self.assertEqual(g_recon[metric]["status"], "missing_source", metric)
            self.assertNotEqual(g_recon[metric]["status"], "reconciled")

        # B1: Partial scorecard (only 1 of 5 example/gadgets issues present) -> partial_coverage, NEVER reconciled!
        events_partial = [
            e for e in scorecard.load(drilldown.HERE / "fixtures" / "drilldown_events.jsonl")
            if e["issue"] == "example/gadgets#2"
        ]
        sc_partial = scorecard.build(events_partial, as_of=26460)
        p_view = data.build(v_copy(), sc_partial)
        pg_recon = {r["metric"]: r for r in p_view["cohorts_by_id"]["repo:example/gadgets"]["reconciliation"]}
        self.assertEqual(pg_recon["Reopened issues (7-day window)"]["status"], "partial_coverage")
        self.assertEqual(pg_recon["Deduplicated issues coverage"]["status"], "partial_coverage")

    def test_reopened_set_mismatch_with_same_count_is_detected(self):
        s = s_copy()
        s["issues"]["example/widgets#5"]["reopened"] = 0
        s["issues"]["example/gadgets#1"]["reopened"] = 1
        view = data.build(v_copy(), s)
        recon = {r["metric"]: r for r in view["cohorts_by_id"]["all"]["reconciliation"]}
        self.assertEqual(recon["Reopened issues (7-day window)"]["status"], "explained_difference")
        self.assertIn("example/widgets#5", recon["Reopened issues (7-day window)"]["explanation"])
        self.assertIn("example/gadgets#1", recon["Reopened issues (7-day window)"]["explanation"])

    def test_repository_and_weekly_cohorts_reconcile_with_verified(self):
        for repo_name, repo_block in VERIFIED_DATA["repositories"].items():
            rv = self.view["cohorts_by_id"]["repo:" + repo_name]
            c = rv["counts"]
            self.assertEqual(c["landed_pulls"], repo_block["landed_pulls"])
            self.assertEqual(c["accepted"], repo_block["accepted_issues"])
            self.assertEqual(c["clean"], repo_block["windows"]["clean"])
            self.assertEqual(c["observing"], repo_block["windows"]["pending"])
            self.assertEqual(c["regressed_complete"], repo_block["windows"]["regressed"])
            self.assertEqual(c["unclear_window"], repo_block["windows"]["unclear"])
            self.assertEqual(c["reopened_7d"], repo_block["issues_by_regression"]["reopened"])
            self.assertEqual(c["late_evidence"], repo_block["late_evidence"])

        for cohort_block in VERIFIED_DATA["cohorts"]:
            cid = "cohort:%s/%s" % (cohort_block["week"] or "undated", cohort_block["repository"])
            wv = self.view["cohorts_by_id"][cid]
            c = wv["counts"]
            self.assertEqual(c["landed_pulls"], cohort_block["landed_pulls"])
            self.assertEqual(c["accepted"], cohort_block["accepted_issues"])
            self.assertEqual(c["clean"], cohort_block["windows"]["clean"])
            self.assertEqual(c["observing"], cohort_block["windows"]["pending"])
            self.assertEqual(c["pending_regressed"], cohort_block["pending_with_regression"])
            self.assertEqual(c["regressed_complete"], cohort_block["windows"]["regressed"])
            self.assertEqual(c["unclear_window"], cohort_block["windows"]["unclear"])
            self.assertEqual(c["reopened_7d"], cohort_block["issues_by_regression"]["reopened"])
            self.assertEqual(c["late_evidence"], cohort_block["late_evidence"])

    def test_two_prs_for_one_issue_are_deduplicated(self):
        all_view = self.view["cohorts_by_id"]["all"]
        g1 = all_view["issues_by_key"]["example/gadgets#1"]
        self.assertEqual(g1["pulls"], [11, 12])
        p11 = next(p for p in all_view["merged_pulls"] if (p["repository"], p["pull"]) == ("example/gadgets", 11))
        p12 = next(p for p in all_view["merged_pulls"] if (p["repository"], p["pull"]) == ("example/gadgets", 12))
        self.assertEqual(p11["issue_keys"], ["example/gadgets#1"])
        self.assertEqual(p12["issue_keys"], ["example/gadgets#1"])
        self.assertEqual(sum(1 for r in all_view["issues"] if r["key"] == "example/gadgets#1"), 1)
        self.assertEqual(all_view["buckets_by_id"]["bucket-accepted"]["issue_keys"].count("example/gadgets#1"), 1)

        w6 = all_view["issues_by_key"]["example/widgets#6"]
        self.assertEqual(w6["pulls"], [16, 17])
        w_jan5 = self.view["cohorts_by_id"]["cohort:2026-01-05/example/widgets"]
        self.assertNotIn("example/widgets#6", w_jan5["buckets_by_id"]["bucket-accepted"]["issue_keys"])
        self.assertIn("example/widgets#6", w_jan5["buckets_by_id"]["bucket-merged"]["issue_keys"])
        self.assertEqual(w_jan5["issues_by_key"]["example/widgets#6"]["role"], "cross_cohort_landing")

    def test_stack_parent_off_default_unknown_landing_and_scorecard_verified_off_default(self):
        all_view = self.view["cohorts_by_id"]["all"]
        w3 = all_view["issues_by_key"]["example/widgets#3"]
        self.assertEqual(w3["state"], "accepted")
        self.assertEqual(w3["accepted_at"], "2026-01-06T00:00:00Z")
        self.assertEqual(w3["evidence_recorded_at"], "2026-01-05T09:00:00Z")
        self.assertTrue(any("before default-branch landing completed" in g for g in w3["missing_evidence"]))
        self.assertEqual(w3["scorecard"]["landed_minute"], 7200)
        self.assertEqual(w3["scorecard"]["accepted_minute"], 7200)

        w4 = all_view["issues_by_key"]["example/widgets#4"]
        self.assertEqual(w4["state"], "not_landed")
        self.assertEqual(w4["github_status"], "merged_elsewhere")
        self.assertTrue(w4["scorecard"]["verified_off_default"])
        self.assertIn("example/widgets#4", all_view["buckets_by_id"]["bucket-merged-elsewhere"]["issue_keys"])
        self.assertIn("example/widgets#4", all_view["buckets_by_id"]["bucket-sc-off-default"]["issue_keys"])
        self.assertEqual(all_view["counts"]["off_default_pulls"], 1)
        self.assertEqual(all_view["counts"]["unknown_landing_pulls"], 0)

        # S3: Removing s77 leaves verified_off_default=True while changes.landed_elsewhere=0.
        # Dashboard must NOT label scorecard verified_off_default as "stack/feature branch" or mark reconciled!
        events_no_s77 = [
            e for e in scorecard.load(drilldown.HERE / "fixtures" / "drilldown_events.jsonl")
            if e["id"] != "s77"
        ]
        sc_no_s77 = scorecard.build(events_no_s77, as_of=26460)
        self.assertEqual(sc_no_s77["summary"]["changes"]["landed_elsewhere"], 0)
        self.assertEqual(sc_no_s77["summary"]["outcomes"]["verified_off_default"], 1)
        view_no_s77 = data.build(v_copy(), sc_no_s77)
        all_no_s77 = view_no_s77["cohorts_by_id"]["all"]
        recon = {r["metric"]: r for r in all_no_s77["reconciliation"]}
        self.assertEqual(recon["Confirmed off-default merges (verified)"]["status"], "incomparable_measure")
        self.assertEqual(recon["Scorecard accepted without default landing"]["status"], "incomparable_measure")
        html_no_s77 = drilldown.render_page(view_no_s77, all_no_s77, "No s77 test")
        self.assertNotIn("Yes (stack/feature branch)", html_no_s77)
        self.assertIn("Yes (verified_off_default)", html_no_s77)

        # B2: A merged PR with landing.state == "unknown" is NEVER counted as confirmed off-default!
        v_unk = verified.build(
            [dict(
                repository="example/uncertain", read_at="2026-01-20T00:00:00Z",
                outcomes=dict(
                    default_branch="main", summary=dict(unknown=1),
                    issues={"1": dict(
                        status="unknown", reason="merge commit could not be traced",
                        landed_at=None, github_state="closed", reopens=0, attempts=1,
                        associations=[dict(pull=5, strength="confirmed", basis="merge")],
                        unidentified_links=0, unidentified_commits=[],
                    )},
                    pulls={"5": dict(
                        state="merged", base="main",
                        landing=dict(state="unknown", at=None, not_before="2026-01-10T00:00:00Z",
                                     via=None, evidence=None),
                        checks=dict(verdict="passed", revision="r1", failing=[], other_green_revisions=[]),
                        replaced_by=None, unresolved_references=[],
                    )},
                ),
            )],
            [],
            as_of="2026-01-20T00:00:00Z",
        )
        uv = data.build(v_unk)
        u_all = uv["cohorts_by_id"]["all"]
        self.assertEqual(u_all["counts"]["off_default_pulls"], 0)
        self.assertEqual(u_all["counts"]["unknown_landing_pulls"], 1)
        html = drilldown.render_page(uv, u_all, "Unknown landing test")
        self.assertNotIn("Not on default branch (unknown)", html)
        self.assertIn("Landing status unknown (missing evidence", html)
        self.assertIn("1 PR with unknown landing status", html)

    def test_delayed_acceptance_cross_week_and_unwatched_incomplete_regressions(self):
        all_view = self.view["cohorts_by_id"]["all"]
        w7 = all_view["issues_by_key"]["example/widgets#7"]
        self.assertTrue(w7["late_evidence"])
        self.assertIn("example/widgets#7", all_view["buckets_by_id"]["bucket-late"]["issue_keys"])
        self.assertTrue(any("Delayed acceptance evidence" in g for g in w7["missing_evidence"]))

        # S1: Cross-week delayed acceptance (with watched).
        outcomes = [dict(
            repository="example/delayed", read_at="2026-01-20T00:00:00Z",
            outcomes=dict(
                default_branch="main", summary=dict(landed=1),
                issues={"1": dict(
                    status="landed", reason=None, landed_at="2026-01-03T00:00:00Z",
                    github_state="closed", reopens=0, attempts=1,
                    associations=[dict(pull=10, strength="confirmed", basis="merge")],
                    unidentified_links=0, unidentified_commits=[],
                )},
                pulls={"10": dict(
                    state="merged", base="main",
                    landing=dict(state="landed", at="2026-01-03T00:00:00Z",
                                 not_before="2026-01-03T00:00:00Z", via=10, evidence="merge"),
                    checks=dict(verdict="passed", revision="r1", failing=[], other_green_revisions=[]),
                    replaced_by=None, unresolved_references=[],
                )},
            ),
        )]
        base_log = [
            dict(id="l1", repository="example/delayed", kind="passed", issue=1, pull=10,
                 at="2026-01-02T12:00:00Z", recorded_at="2026-01-02T12:00:00Z"),
            dict(id="l2", repository="example/delayed", kind="accepted", issue=1, pulls=[10],
                 evidence="ev/delayed-1", at="2026-01-07T00:00:00Z", recorded_at="2026-01-07T00:00:00Z"),
        ]
        watched = [dict(id="l3", repository="example/delayed", kind="watched",
                        at="2026-01-20T00:00:00Z", recorded_at="2026-01-20T00:00:00Z")]

        dv = data.build(verified.build(outcomes, base_log + watched, as_of="2026-01-20T00:00:00Z"))
        wk1 = dv["cohorts_by_id"]["cohort:2025-12-29/example/delayed"]
        wk2 = dv["cohorts_by_id"]["cohort:2026-01-05/example/delayed"]
        self.assertEqual((wk1["counts"]["landed_pulls"], wk1["counts"]["merged_issues"], wk1["counts"]["accepted"]),
                         (1, 1, 0))
        self.assertEqual((wk2["counts"]["landed_pulls"], wk2["counts"]["merged_issues"], wk2["counts"]["accepted"]),
                         (0, 0, 1))
        html1 = drilldown.render_page(dv, wk1, "Week 1")
        html2 = drilldown.render_page(dv, wk2, "Week 2")
        self.assertNotIn("earlier week", html1)
        self.assertIn("another week (2026-01-05)", html1)
        self.assertIn("Accepted in cohort 2026-01-05; PR landed this week", html1)
        head2 = drilldown.headline(wk2)
        self.assertNotIn("produced", head2)
        self.assertIn("0 landed PRs", head2)
        self.assertIn("1 verified accepted issue", head2)
        self.assertIn(head2, html2)

        # S4: Same delayed-acceptance case WITHOUT watched -> incomplete observation must qualify zero regressions!
        dv_unw = data.build(verified.build(outcomes, base_log, as_of="2026-01-20T00:00:00Z"))
        wk2_unw = dv_unw["cohorts_by_id"]["cohort:2026-01-05/example/delayed"]
        self.assertTrue(wk2_unw["counts"]["incomplete_observation"])
        html_unw = drilldown.render_page(dv_unw, wk2_unw, "Unwatched delayed")
        text_unw = ParsedHTML(html_unw).text
        self.assertIn("0 reopened recorded so far", text_unw)
        self.assertIn("0 regressed recorded so far (all kinds)", text_unw)
        self.assertIn("Incomplete observation", text_unw)
        self.assertIn("Final 7-day outcome unknown", text_unw)

    def test_unwatched_elapsed_windows_preserve_regression_loose_ends_and_headline(self):
        # S2, S3, S4: Remove all watched records from upstream fixtures and rebuild verified report.
        outcomes = scorecard.load(ROOT / "metrics" / "verified" / "fixtures" / "outcomes.jsonl")
        log = [r for r in scorecard.load(ROOT / "metrics" / "verified" / "fixtures" / "log.jsonl")
               if r["kind"] != "watched"]
        unwatched_verified = verified.build(outcomes, log)
        uv = data.build(unwatched_verified)
        all_view = uv["cohorts_by_id"]["all"]

        self.assertEqual(all_view["counts"]["clean"], 0)
        self.assertEqual(all_view["counts"]["observing"], 9)
        self.assertEqual(all_view["issues_by_key"]["example/widgets#1"]["observation"]["code"], "pending_unwatched")
        self.assertEqual(all_view["issues_by_key"]["example/gadgets#5"]["observation"]["code"], "pending_running")

        # S2: widgets#5 ended Jan 10 (<= Jan 19 as_of) with regression -> pending_unwatched_regressed.
        w5 = all_view["issues_by_key"]["example/widgets#5"]
        self.assertEqual(w5["observation"]["code"], "pending_unwatched_regressed")
        self.assertIn("ended at 2026-01-10", w5["observation"]["detail"])
        self.assertNotIn("runs until", w5["observation"]["detail"])
        self.assertEqual(all_view["issues_by_key"]["example/gadgets#1"]["observation"]["code"], "pending_running_regressed")
        self.assertEqual(all_view["counts"]["pending_running_regressed"], 1)
        self.assertEqual(all_view["counts"]["pending_unwatched_regressed"], 3)

        # S3: gadgets#4 still surfaces its undated GitHub reopen while pending_unwatched!
        g4 = all_view["issues_by_key"]["example/gadgets#4"]
        self.assertEqual(g4["observation"]["code"], "pending_unwatched")
        self.assertTrue(any("GitHub shows a reopen that the log does not date" in g for g in g4["missing_evidence"]))

        # S4: Headline does NOT group 2 reopened under 0 complete regressed windows!
        head = drilldown.headline(all_view)
        self.assertNotIn("0 regressed in complete windows (<a href=\"#bucket-reopened\">2", head)
        self.assertIn("7-day regressions across all windows recorded so far (observation incomplete)", head)
        self.assertIn('<a href="#bucket-reopened">2 reopened</a>', head)


class SparseDataTest(unittest.TestCase):
    def test_verified_only_without_scorecard_marks_missing_not_zero(self):
        view = data.build(v_copy(), None)
        self.assertFalse(view["has_scorecard"])
        all_view = view["cohorts_by_id"]["all"]
        self.assertIsNone(all_view["counts"]["scorecard_only"])
        html = drilldown.render_page(view, all_view, drilldown.DEFAULT_SYNTHETIC_VERIFIED_ONLY_NOTE)
        self.assertIn("No scorecard report provided", html)
        self.assertIn("no scorecard supplied", html)
        self.assertTrue(any("No scorecard report was provided" in g for g in all_view["gaps"]))

    def test_mismatched_scorecard_names_reconcile_without_dropping_issues(self):
        generic_sc = data.load_json_file(ROOT / "metrics" / "scorecard" / "fixtures" / "scorecard.json")
        view = data.build(v_copy(), generic_sc)
        all_view = view["cohorts_by_id"]["all"]
        self.assertEqual(all_view["counts"]["scorecard_only"], 7)
        self.assertEqual(all_view["counts"]["deduplicated_issues"], 15 + 7)
        self.assertEqual(all_view["buckets_by_id"]["bucket-scorecard-only"]["issue_keys"],
                         ["A", "B", "C", "D", "E", "F", "G"])
        cov = next(r for r in all_view["reconciliation"] if r["metric"] == "Deduplicated issues coverage")
        self.assertEqual(cov["scorecard"], "7 (0 joined, 7 scorecard-only)")

    def test_empty_repository_renders_cleanly(self):
        empty_verified = verified.build(
            [dict(
                repository="example/empty", read_at="2026-02-01T00:00:00Z",
                outcomes=dict(default_branch="main", summary={}, issues={}, pulls={}),
            )],
            [],
            as_of="2026-02-01T00:00:00Z",
        )
        view = data.build(empty_verified, None)
        self.assertEqual(len(view["cohorts"]), 2)
        all_view = view["cohorts_by_id"]["all"]
        self.assertEqual(all_view["counts"]["accepted"], 0)
        html = drilldown.render_page(view, all_view, "Empty repo test")
        ParsedHTML(html)
        self.assertIn("No issues recorded in this cohort", html)
        self.assertIn("no regression watch record", html)

    def test_weekly_cohort_distinguishes_undated_unverified_from_zero(self):
        view = data.build(v_copy(), s_copy())
        wk = view["cohorts_by_id"]["cohort:2026-01-05/example/widgets"]
        self.assertEqual(wk["counts"]["unverified_status"], "unknown")
        self.assertIsNone(wk["counts"]["unverified"])
        self.assertEqual(wk["counts"]["repo_unverified"], 1)
        self.assertEqual(wk["buckets_by_id"]["bucket-unverified"]["issue_keys"], ["example/widgets#2"])
        html = drilldown.render_page(view, wk, "Weekly test")
        self.assertIn("Unknown for week", html)
        self.assertIn("does not assign a week to unverified issues", html)

    def test_recorded_later_unnamed_links_and_unresolved_refs_are_surfaced(self):
        v = verified.build(
            [dict(
                repository="example/sparse", read_at="2026-01-10T00:00:00Z",
                outcomes=dict(
                    default_branch="main", summary=dict(landed=1),
                    issues={"1": dict(
                        status="landed", reason=None, landed_at="2026-01-02T00:00:00Z",
                        github_state="closed", reopens=0, attempts=1,
                        associations=[dict(pull=5, strength="confirmed", basis="merge")],
                        unidentified_links=1, unidentified_commits=["abc123"],
                    )},
                    pulls={"5": dict(
                        state="merged", base="main",
                        landing=dict(state="landed", at="2026-01-02T00:00:00Z",
                                     not_before="2026-01-02T00:00:00Z", via=5, evidence="merge"),
                        checks=dict(verdict="missing", revision="r1", failing=[], other_green_revisions=[]),
                        replaced_by=None, unresolved_references=[99],
                    )},
                ),
            )],
            [
                dict(id="e1", repository="example/sparse", kind="accepted", issue=1, pulls=[5],
                     evidence="ev/s1", at="2026-01-02T01:00:00Z", recorded_at="2026-01-02T01:00:00Z"),
                dict(id="e2", repository="example/sparse", kind="watched",
                     at="2026-01-10T00:00:00Z", recorded_at="2026-01-12T00:00:00Z"),
            ],
            as_of="2026-01-10T00:00:00Z",
        )
        view = data.build(v, None)
        all_view = view["cohorts_by_id"]["all"]
        self.assertTrue(any("recorded after as_of" in g for g in all_view["gaps"]))
        self.assertTrue(any("unnamed closing link" in g for g in all_view["gaps"]))
        self.assertTrue(any("unresolved issue(s): #99" in g for g in all_view["gaps"]))
        issue1 = all_view["issues_by_key"]["example/sparse#1"]
        self.assertTrue(any("unnamed link" in g for g in issue1["missing_evidence"]))


class KeyboardAndHTMLHygieneTest(unittest.TestCase):
    def test_all_pages_links_counts_contributing_issues_and_keyboard_navigation(self):
        view = data.build(v_copy(), s_copy())
        with tempfile.TemporaryDirectory() as folder:
            paths = drilldown.write_site(view, folder, drilldown.DEFAULT_SYNTHETIC_NOTE)
            filenames = set(paths.keys())
            self.assertEqual(len(filenames), len(view["cohorts"]))
            self.assertIn("index.html", filenames)

            parsed_by_file = {}
            ids_by_file = {}
            for cohort in view["cohorts"]:
                html = paths[cohort["filename"]].read_text(encoding="utf-8")
                parsed = ParsedHTML(html)
                parsed_by_file[cohort["filename"]] = (html, parsed, cohort)
                id_map = {}
                for tag, attrs in parsed.tags:
                    if "id" in attrs:
                        self.assertNotIn(attrs["id"], id_map, f"duplicate id {attrs['id']} in {cohort['filename']}")
                        id_map[attrs["id"]] = (tag, attrs)
                ids_by_file[cohort["filename"]] = id_map

            for filename, (html, parsed, cohort) in parsed_by_file.items():
                id_map = ids_by_file[filename]
                tag_names = {tag for tag, _ in parsed.tags}
                self.assertFalse(tag_names & {"script", "link", "img", "iframe", "form"})
                self.assertNotIn("http://", html)
                self.assertNotIn("https://", html)
                self.assertIn(drilldown.POLICY, html)

                links = [(tag, attrs) for tag, attrs in parsed.tags if tag == "a"]
                self.assertEqual(links[0][1].get("class"), "skip")
                self.assertEqual(links[0][1].get("href"), "#main")

                for tag, attrs in parsed.tags:
                    if tag == "th":
                        self.assertIn("scope", attrs)
                    if tag == "div" and attrs.get("class") == "scroll":
                        self.assertEqual(attrs.get("role"), "region")
                        self.assertEqual(attrs.get("tabindex"), "0")
                        self.assertTrue(attrs.get("aria-label"))

                current_links = [attrs for _, attrs in links if attrs.get("aria-current") == "page"]
                self.assertEqual(len(current_links), 1)
                self.assertEqual(current_links[0]["href"], filename)

                hrefs = set()
                for _, attrs in links:
                    href = attrs["href"]
                    hrefs.add(href)
                    if href.startswith("#"):
                        target_id = href[1:]
                        self.assertIn(target_id, id_map, f"broken anchor {href} in {filename}")
                        target_tag, target_attrs = id_map[target_id]
                        self.assertTrue(
                            target_tag == "summary" or target_attrs.get("tabindex") == "-1",
                            f"non-focusable target {href} ({target_tag}) in {filename}",
                        )
                    else:
                        target_file, _, frag = href.partition("#")
                        self.assertIn(target_file, filenames, f"broken page link {href} in {filename}")
                        if frag:
                            self.assertIn(frag, ids_by_file[target_file], f"broken cross-page anchor {href}")
                            t_tag, t_attrs = ids_by_file[target_file][frag]
                            self.assertTrue(t_tag == "summary" or t_attrs.get("tabindex") == "-1")

                # B2: Verify all promised metric links (including first-check, interventions, off-default,
                # and scorecard reconciliation buckets) exist and lead to exact contributing issue sets!
                for required_href in (
                    "#pulls-landed", "#bucket-merged", "#bucket-accepted", "#bucket-clean",
                    "#bucket-observing", "#bucket-observing-running", "#bucket-observing-unwatched",
                    "#bucket-pending-regressed", "#bucket-reopened", "#bucket-reverted",
                    "#bucket-follow-up", "#bucket-regressed", "#bucket-regressed-complete",
                    "#bucket-unclear-window", "#bucket-late", "#bucket-regressed-later",
                    "#bucket-unverified",
                ):
                    self.assertIn(required_href, hrefs, f"missing metric link {required_href} in {filename}")

                if cohort["counts"]["accepted"]:
                    for q_href in ("#bucket-first-check-passed", "#bucket-first-check-observed",
                                   "#bucket-interventions-observed", "#bucket-interventions-incomplete",
                                   "#bucket-interventions-missing"):
                        self.assertIn(q_href, hrefs, f"missing quality link {q_href} in {filename}")

                if cohort["kind"] == "all":
                    # B2: Confirmed off-default issue (widgets#4), first-check missing, and scorecard
                    # accepted (including gadgets#3, excluding widgets#5) are all directly reachable!
                    for sc_href in ("#bucket-merged-elsewhere", "#bucket-first-check-missing",
                                    "#bucket-sc-landed", "#bucket-sc-accepted", "#bucket-sc-reopened",
                                    "#bucket-sc-landed-not-accepted", "#bucket-sc-off-default"):
                        self.assertIn(sc_href, hrefs, f"missing bucket link {sc_href}")
                    self.assertEqual(
                        cohort["buckets_by_id"]["bucket-merged-elsewhere"]["issue_keys"],
                        ["example/widgets#4"],
                    )
                    self.assertEqual(
                        cohort["buckets_by_id"]["bucket-first-check-missing"]["issue_keys"],
                        ["example/gadgets#4", "example/gadgets#5"],
                    )
                    self.assertIn("example/gadgets#3", cohort["buckets_by_id"]["bucket-sc-accepted"]["issue_keys"])
                    self.assertNotIn("example/widgets#5", cohort["buckets_by_id"]["bucket-sc-accepted"]["issue_keys"])
                    self.assertEqual(
                        cohort["buckets_by_id"]["bucket-sc-landed-not-accepted"]["issue_keys"],
                        ["example/widgets#2", "example/widgets#5"],
                    )
                    self.assertEqual(
                        cohort["buckets_by_id"]["bucket-unverified"]["issue_keys"],
                        ["example/gadgets#3", "example/widgets#2"],
                    )
                    for wk in [c for c in view["cohorts"] if c["kind"] == "weekly"]:
                        for frag in ("#pulls-landed", "#bucket-accepted", "#bucket-clean",
                                     "#bucket-observing", "#bucket-regressed", "#bucket-reopened",
                                     "#bucket-unclear-window", "#bucket-late", "#bucket-unverified"):
                            self.assertIn(f"{wk['filename']}{frag}", hrefs)

                issue_anchors = [ident for ident in id_map if ident.startswith("issue-")]
                self.assertEqual(len(issue_anchors), len(cohort["issues"]))
                for ident in issue_anchors:
                    self.assertEqual(id_map[ident][0], "summary")

                for bucket in cohort["buckets"]:
                    self.assertEqual(len(bucket["issue_keys"]), len(set(bucket["issue_keys"])))
                    if bucket["status"] == "observed":
                        self.assertEqual(bucket["count"], len(bucket["issue_keys"]))
                    for key in bucket["issue_keys"]:
                        self.assertIn(cohort["issues_by_key"][key]["anchor_id"], issue_anchors)

    def test_escaping_and_determinism_in_isolated_homes(self):
        v = v_copy()
        v["issues"][0]["reason"] = "<script>alert(1)</script> & more"
        view = data.build(v, s_copy())
        html = drilldown.render_page(view, view["cohorts_by_id"]["all"], "<b>Note</b> & check")
        self.assertIn("&lt;b&gt;Note&lt;/b&gt; &amp; check", html)
        self.assertNotIn("<b>Note</b>", html)
        self.assertNotIn("<script>alert(1)</script>", html)

        v_rev = v_copy()
        v_rev["issues"].reverse()
        v_rev["merged_pulls"].reverse()
        v_rev["cohorts"].reverse()
        s_rev = s_copy()
        s_rev["issues"] = dict(reversed(list(s_rev["issues"].items())))
        self.assertEqual(
            drilldown.render_page(data.build(v_copy(), s_copy()),
                                  data.build(v_copy(), s_copy())["cohorts_by_id"]["all"], "Note"),
            drilldown.render_page(data.build(v_rev, s_rev),
                                  data.build(v_rev, s_rev)["cohorts_by_id"]["all"], "Note"),
        )

        # S7: Subprocess runs use isolated temporary HOME directories (never inheriting caller HOME).
        outputs = []
        for seed, tz in (("0", "UTC"), ("42", "Pacific/Auckland")):
            with tempfile.TemporaryDirectory() as folder, tempfile.TemporaryDirectory() as home:
                subprocess.run(
                    [sys.executable, "-m", "dashboard.delivery.drilldown", "--out", folder],
                    cwd=ROOT, check=True, stdout=subprocess.DEVNULL,
                    env=isolated_env(home, PYTHONHASHSEED=seed, TZ=tz),
                )
                outputs.append({
                    p.name: p.read_bytes() for p in sorted(Path(folder).glob("*.html"))
                })
        self.assertEqual(outputs[0], outputs[1])


class AccessBoundaryAndValidationTest(unittest.TestCase):
    def test_cli_cohort_selection_banners_for_all_source_modes(self):
        with tempfile.TemporaryDirectory() as folder:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = drilldown.main(["--cohort", "2026-01-12/example/gadgets", "--out", folder])
            self.assertEqual(rc, 0)
            self.assertIn("view-cohort-2026-01-12-example-gadgets.html", out.getvalue())

        # N1: --no-scorecard banner must NOT claim a scorecard fixture was used!
        with tempfile.TemporaryDirectory() as folder:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = drilldown.main(["--no-scorecard", "--out", folder])
            self.assertEqual(rc, 0)
            html = (Path(folder) / "index.html").read_text(encoding="utf-8")
            self.assertIn("bundled metrics/verified fixture only (no scorecard report supplied)", html)
            self.assertNotIn("bundled metrics/verified and metrics/scorecard fixtures", html)

        # N1: Custom --verified without --scorecard banner must NOT claim scorecard was used!
        with tempfile.TemporaryDirectory() as folder:
            vp = Path(folder) / "custom_v.json"
            vp.write_text(drilldown.DEFAULT_VERIFIED.read_text(encoding="utf-8"), encoding="utf-8")
            site = Path(folder) / "site"
            with contextlib.redirect_stdout(io.StringIO()):
                rc = drilldown.main(["--verified", str(vp), "--out", str(site)])
            self.assertEqual(rc, 0)
            html = (site / "index.html").read_text(encoding="utf-8")
            self.assertIn("local metrics/verified output only (no scorecard report supplied)", html)
            self.assertNotIn("local metrics/verified and metrics/scorecard outputs", html)

        # S5: Supplying custom --scorecard without --verified warns about mixed sources!
        with tempfile.TemporaryDirectory() as folder:
            sc_path = Path(folder) / "custom_sc.json"
            sc_path.write_text(drilldown.DEFAULT_SCORECARD.read_text(encoding="utf-8"), encoding="utf-8")
            site = Path(folder) / "site"
            with contextlib.redirect_stdout(io.StringIO()):
                rc = drilldown.main(["--scorecard", str(sc_path), "--out", str(site)])
            self.assertEqual(rc, 0)
            html = (site / "index.html").read_text(encoding="utf-8")
            self.assertIn("Mixed-source offline snapshot", html)
            self.assertNotIn("All repositories, issues, pull requests and times are invented", html)

    def test_contradictory_observation_pr_refs_cutoffs_scorecard_and_unhashable_inputs_exit_2(self):
        def bad_cases():
            # Missing required field
            yield lambda v, s: v.pop("summary"), "missing fields"
            # B3: observed_through set to null while clean windows remain
            yield lambda v, s: v["repositories"]["example/widgets"].update(observed_through=None), "contradicts observation coverage"
            # S1: accepted issue names off-default PR #14
            def off_default_pr(v, s):
                row = next(r for r in v["issues"] if (r["repository"], r["issue"]) == ("example/widgets", 1))
                row["pulls"] = [14]
            yield off_default_pr, "must have landing='landed' and link='accepted'"
            # S1: accepted issue names nonexistent PR #999
            def missing_pr(v, s):
                row = next(r for r in v["issues"] if (r["repository"], r["issue"]) == ("example/widgets", 1))
                row["pulls"] = [999]
            yield missing_pr, "not found in merged_pulls"
            # S2: regression timestamp after as_of
            def future_reg(v, s):
                row = next(r for r in v["issues"] if (r["repository"], r["issue"]) == ("example/gadgets", 1))
                row["regressions"][0]["at"] = "2026-01-20T08:00:00Z"
            yield future_reg, "cannot be after as_of"
            # S2: scorecard accepted_minute exceeds as_of_minute
            yield lambda v, s: s["issues"]["example/widgets#1"].update(accepted_minute=30000), "cannot exceed as_of_minute"
            # S2: window_days != 7
            yield lambda v, s: v.update(window_days=8), "window_days must equal 7"
            # S4/S5: missing observed_through, missing result, null retries, unhashable unnamed_links repository
            yield lambda v, s: v["repositories"]["example/widgets"].pop("observed_through"), "missing observed_through"
            yield lambda v, s: s["issues"]["example/widgets#1"]["first_check"].pop("result"), "invalid first_check"
            yield lambda v, s: s["issues"]["example/widgets#1"]["retries"].update(count=None), "observed retries require"
            yield lambda v, s: v.update(unnamed_links=[{"repository": [], "issue": 1, "count": 1}]), "unnamed_links"
            yield lambda v, s: v["issues"][0].update(github_status=[]), "invalid github_status"
            # S6: scorecard summary.interventions and summary.first_check mismatch
            yield lambda v, s: s["summary"]["interventions"].update(count=70), "summary.interventions"
            yield lambda v, s: s["summary"]["first_check"].update(passed=80), "summary.first_check"
            # Private URLs
            yield lambda v, s: v["issues"][0].update(evidence="https://private.example/item"), "without URLs"
            yield lambda v, s: s["issues"].update({"https://private.example#1": next(iter(s["issues"].values()))}), "invalid scorecard issue name"

        for mutate, pattern in bad_cases():
            v, s = v_copy(), s_copy()
            mutate(v, s)
            with self.assertRaisesRegex(ValueError, pattern):
                data.build(v, s)

        # Exercise key malformed/contradictory cases through drilldown.main() CLI: must exit 2, no traceback, no files!
        cli_cases = [
            lambda v, s: v.update(unnamed_links=[{"repository": [], "issue": 1, "count": 1}]),
            lambda v, s: v["issues"][0].update(pulls=[14]),
            lambda v, s: next(r for r in v["issues"] if (r["repository"], r["issue"]) == ("example/gadgets", 1))["regressions"][0].update(at="2026-01-20T08:00:00Z"),
            lambda v, s: s["issues"]["example/widgets#1"].update(accepted_minute=30000),
            lambda v, s: v.update(window_days=8),
            lambda v, s: s["summary"]["interventions"].update(count=70),
            lambda v, s: s["summary"]["first_check"].update(passed=80),
        ]
        for index, mutate in enumerate(cli_cases):
            with tempfile.TemporaryDirectory() as folder:
                v, s = v_copy(), s_copy()
                mutate(v, s)
                vp = Path(folder) / "v.json"
                sp = Path(folder) / "s.json"
                vp.write_text(json.dumps(v), encoding="utf-8")
                sp.write_text(json.dumps(s), encoding="utf-8")
                out_dir = Path(folder) / "out"
                err = io.StringIO()
                with self.assertRaises(SystemExit) as stop, contextlib.redirect_stderr(err):
                    drilldown.main(["--verified", str(vp), "--scorecard", str(sp), "--out", str(out_dir)])
                self.assertEqual(stop.exception.code, 2, f"cli case {index}")
                self.assertNotIn("Traceback", err.getvalue())
                self.assertFalse(out_dir.exists())

    def test_symlink_boundaries_and_safe_manifest_cleanup(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)

            # Input-file overwrite check.
            fake_in = base / "index.html"
            fake_in.write_text(drilldown.DEFAULT_VERIFIED.read_text(encoding="utf-8"), encoding="utf-8")
            with self.assertRaises(SystemExit) as stop, contextlib.redirect_stderr(io.StringIO()):
                drilldown.main(["--verified", str(fake_in), "--out", str(base)])
            self.assertEqual(stop.exception.code, 2)

            # Directory symlink at --out and nested under directory symlink are refused.
            real_target = base / "real_target"
            real_target.mkdir()
            sentinel_idx = real_target / "index.html"
            sentinel_idx.write_text("keep-me", encoding="utf-8")
            dir_link = base / "site_link"
            dir_link.symlink_to(real_target)
            for out_arg in (dir_link, dir_link / "nested"):
                with self.assertRaises(SystemExit) as stop, contextlib.redirect_stderr(io.StringIO()):
                    drilldown.main(["--out", str(out_arg)])
                self.assertEqual(stop.exception.code, 2)
            self.assertEqual(sentinel_idx.read_text(encoding="utf-8"), "keep-me")
            self.assertFalse((real_target / "nested").exists())

            # File symlink inside a real directory is atomically replaced, never written through.
            out_dir = base / "site"
            out_dir.mkdir()
            sentinel = base / "sentinel.txt"
            sentinel.write_text("do-not-touch", encoding="utf-8")
            file_link = out_dir / "index.html"
            file_link.symlink_to(sentinel)
            drilldown.write_site(data.build(v_copy(), s_copy()), out_dir, "Symlink test")
            self.assertEqual(sentinel.read_text(encoding="utf-8"), "do-not-touch")
            self.assertFalse(file_link.is_symlink())
            self.assertEqual(len(list(out_dir.glob("*.html"))), 7)

            # B3: Unrelated user HTML injected into manifest MUST NOT be deleted!
            user_html = out_dir / "notes.html"
            user_html.write_text("<html>user notes</html>", encoding="utf-8")
            manifest_path = out_dir / drilldown.MANIFEST_NAME
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest["files"]["notes.html"] = hashlib.sha256(user_html.read_bytes()).hexdigest()
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

            # B3: A previously generated page modified by the user MUST NOT be deleted!
            edited_old = out_dir / "view-repo-example-gadgets.html"
            edited_old.write_text("<html>custom user override</html>", encoding="utf-8")

            # Rebuild a smaller site: unmodified stale generated pages ARE removed,
            # while notes.html and user-edited view-repo-example-gadgets.html are preserved!
            empty_verified = verified.build(
                [dict(
                    repository="example/empty", read_at="2026-02-01T00:00:00Z",
                    outcomes=dict(default_branch="main", summary={}, issues={}, pulls={}),
                )],
                [],
                as_of="2026-02-01T00:00:00Z",
            )
            drilldown.write_site(data.build(empty_verified, None), out_dir, "Small site")
            remaining = sorted(p.name for p in out_dir.glob("*.html"))
            self.assertEqual(remaining, [
                "index.html",
                "notes.html",
                "view-repo-example-empty.html",
                "view-repo-example-gadgets.html",
            ])
            self.assertEqual(user_html.read_text(encoding="utf-8"), "<html>user notes</html>")
            self.assertEqual(edited_old.read_text(encoding="utf-8"), "<html>custom user override</html>")


if __name__ == "__main__":
    unittest.main()
