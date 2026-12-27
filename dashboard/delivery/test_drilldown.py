import contextlib
import copy
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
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
    """Parse HTML strictly, collecting tags, IDs, links with inner text, and visible text."""

    def __init__(self, page):
        super().__init__()
        self.tags = []
        self.links = []
        self._link_stack = []
        self.open = []
        self.text = ""
        self.feed(page)
        self.close()
        assert not self.open, f"unclosed tags: {self.open}"

    def handle_starttag(self, tag, attrs):
        attr_dict = dict(attrs)
        self.tags.append((tag, attr_dict))
        if tag == "a":
            self._link_stack.append((attr_dict, []))
        if tag not in VOID:
            self.open.append(tag)

    def handle_endtag(self, tag):
        assert self.open.pop() == tag, f"mismatched end tag: {tag}"
        if tag == "a":
            attrs, chunks = self._link_stack.pop()
            self.links.append((attrs, "".join(chunks).strip()))

    def handle_data(self, chunk):
        self.text += chunk
        if self._link_stack:
            self._link_stack[-1][1].append(chunk)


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

    def test_all_cohort_totals_coverage_horizons_and_set_membership_reconcile(self):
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
        self.assertEqual(recon["Landed pull requests (on default)"]["status"], "incomparable_measure")
        self.assertEqual(recon["Landed issues (deduplicated)"]["status"], "partial_coverage")
        self.assertIn("example/widgets#10", recon["Landed issues (deduplicated)"]["explanation"])
        self.assertEqual(recon["Verified accepted issues"]["status"], "explained_difference")
        self.assertEqual(len(set(all_view["buckets_by_id"]["bucket-accepted"]["issue_keys"]) &
                             set(all_view["buckets_by_id"]["bucket-sc-accepted"]["issue_keys"])), 8)
        self.assertIn("example/widgets#5", recon["Verified accepted issues"]["explanation"])
        self.assertIn("example/gadgets#3", recon["Verified accepted issues"]["explanation"])
        self.assertEqual(recon["Unverified landed issues"]["status"], "explained_difference")
        self.assertIn("Matched on covered issues: example/widgets#2", recon["Unverified landed issues"]["explanation"])
        self.assertIn("example/gadgets#3", recon["Unverified landed issues"]["explanation"])
        self.assertIn("example/widgets#5", recon["Unverified landed issues"]["explanation"])
        self.assertEqual(recon["Confirmed off-default merges (verified)"]["status"], "incomparable_measure")
        self.assertEqual(recon["Scorecard accepted without default landing"]["status"], "incomparable_measure")
        self.assertEqual(recon["Clean (complete 7-day window)"]["status"], "verified_only")

        # On example/gadgets (2 pending + 1 unclear), Reopened MUST be incomplete_observation (NOT green reconciled!).
        g_recon = {r["metric"]: r for r in self.view["cohorts_by_id"]["repo:example/gadgets"]["reconciliation"]}
        self.assertEqual(g_recon["Landed issues (deduplicated)"]["status"], "reconciled")
        self.assertEqual(g_recon["Deduplicated issues coverage"]["status"], "reconciled")
        self.assertEqual(g_recon["Reopened issues (7-day window)"]["status"], "incomplete_observation")
        self.assertIn("Different horizons", g_recon["Reopened issues (7-day window)"]["explanation"])
        self.assertEqual(g_recon["Verified accepted issues"]["status"], "explained_difference")

        # When observation IS complete and coverage is 100%, reopened uses recorded_match (noting differing horizons).
        v_clean = verified.build(
            [dict(
                repository="example/cleanrepo", read_at="2026-01-20T00:00:00Z",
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
            )],
            [
                dict(id="c1", repository="example/cleanrepo", kind="passed", issue=1, pull=10,
                     at="2026-01-02T12:00:00Z", recorded_at="2026-01-02T12:00:00Z"),
                dict(id="c2", repository="example/cleanrepo", kind="intervention", issue=1, minutes=0,
                     at="2026-01-02T13:00:00Z", recorded_at="2026-01-02T13:00:00Z"),
                dict(id="c3", repository="example/cleanrepo", kind="accepted", issue=1, pulls=[10],
                     evidence="ev/c1", at="2026-01-03T01:00:00Z", recorded_at="2026-01-03T01:00:00Z"),
                dict(id="c4", repository="example/cleanrepo", kind="watched",
                     at="2026-01-20T00:00:00Z", recorded_at="2026-01-20T00:00:00Z"),
            ],
            as_of="2026-01-20T00:00:00Z",
        )
        sc_clean = scorecard.build([
            dict(id="e1", minute=10, issue="example/cleanrepo#1", kind="queued"),
            dict(id="e2", minute=20, issue="example/cleanrepo#1", kind="started", attempt="a1"),
            dict(id="e3", minute=30, issue="example/cleanrepo#1", kind="passed", change="p10"),
            dict(id="e4", minute=30, issue="example/cleanrepo#1", kind="stopped", attempt="a1"),
            dict(id="e5", minute=40, issue="example/cleanrepo#1", kind="landed", change="p10"),
            dict(id="e6", minute=50, issue="example/cleanrepo#1", kind="accepted", changes=["p10"]),
        ], as_of=60)
        clean_recon = {r["metric"]: r for r in data.build(v_clean, sc_clean)["cohorts_by_id"]["all"]["reconciliation"]}
        self.assertEqual(clean_recon["Reopened issues (7-day window)"]["status"], "recorded_match")
        self.assertIn("Different horizons", clean_recon["Reopened issues (7-day window)"]["explanation"])

    def test_disjoint_and_partial_scorecard_coverage_distinguished_from_disagreement(self):
        # Single disjoint scorecard issue in the SAME repository (example/gadgets#99) -> 0 joined -> missing_source!
        sc_disjoint = scorecard.build([
            dict(id="s1", minute=1, issue="example/gadgets#99", kind="queued"),
        ], as_of=10)
        d_view = data.build(v_copy(), sc_disjoint)
        dg_recon = {r["metric"]: r for r in d_view["cohorts_by_id"]["repo:example/gadgets"]["reconciliation"]}
        for metric in ("Landed issues (deduplicated)", "Verified accepted issues",
                       "Reopened issues (7-day window)", "Unverified landed issues",
                       "Deduplicated issues coverage"):
            self.assertEqual(dg_recon[metric]["status"], "missing_source", metric)
            self.assertIn("0 joined", dg_recon[metric]["scorecard"])

        # Partial coverage where ONLY example/gadgets#2 is covered: covered issue AGREES on accepted & landed,
        # so status MUST be partial_coverage (NOT explained_difference and NOT reconciled)!
        events_g2 = [
            e for e in scorecard.load(drilldown.HERE / "fixtures" / "drilldown_events.jsonl")
            if e["issue"] == "example/gadgets#2"
        ]
        sc_g2 = scorecard.build(events_g2, as_of=26460)
        p_view = data.build(v_copy(), sc_g2)
        pg_recon = {r["metric"]: r for r in p_view["cohorts_by_id"]["repo:example/gadgets"]["reconciliation"]}
        self.assertEqual(pg_recon["Verified accepted issues"]["status"], "partial_coverage")
        self.assertIn("Matched on covered issues: example/gadgets#2", pg_recon["Verified accepted issues"]["explanation"])
        self.assertIn("missing scorecard coverage in category", pg_recon["Verified accepted issues"]["explanation"])
        self.assertNotIn("disagreement", pg_recon["Verified accepted issues"]["explanation"])
        self.assertEqual(pg_recon["Landed issues (deduplicated)"]["status"], "partial_coverage")
        self.assertEqual(pg_recon["Deduplicated issues coverage"]["status"], "partial_coverage")

        # Generic A..G scorecard on example/gadgets also yields missing_source.
        generic_sc = data.load_json_file(ROOT / "metrics" / "scorecard" / "fixtures" / "scorecard.json")
        g_view = data.build(v_copy(), generic_sc)
        gg_recon = {r["metric"]: r for r in g_view["cohorts_by_id"]["repo:example/gadgets"]["reconciliation"]}
        self.assertEqual(gg_recon["Verified accepted issues"]["status"], "missing_source")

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

    def test_weekly_repository_context_excludes_off_default_and_unknown_from_totals(self):
        v = v_copy()
        v["merged_pulls"].append(dict(repository="example/widgets", pull=21, link="no_link",
                                      landing="unknown", week=None, unresolved_references=[]))
        v["summary"]["merged_pulls"]["no_link"]["merged"] += 1
        view = data.build(v, s_copy())
        for block in v["cohorts"]:
            cohort = view["cohorts_by_id"]["cohort:%s/%s" % (block["week"], block["repository"])]
            self.assertEqual(cohort["counts"]["merged_pulls_total"], block["landed_pulls"])
            self.assertEqual(cohort["counts"]["accepted"], block["accepted_issues"])
            self.assertTrue(all(p["landing"] == "landed" for p in cohort["merged_pulls"]))
            html = drilldown.render_page(view, cohort, "Repository scope")
            if block["repository"] != "example/widgets":
                self.assertNotIn("example/widgets#21", html)
                self.assertNotIn("example/widgets#14", html)
                continue
            self.assertEqual([p["pull"] for p in cohort["pull_groups"]["off_default"]], [14])
            self.assertEqual([p["pull"] for p in cohort["pull_groups"]["unknown"]], [21])
            self.assertIn("Repository context · Confirmed off default", html)
            self.assertIn("example/widgets#14", html)
            self.assertIn("example/widgets#21", html)
            self.assertIn('href="#pulls-off-default">1 PR', html)
            self.assertIn('href="#pulls-unknown-landing">1 PR', html)
            self.assertTrue(any("example/widgets#21 has unknown landing" in gap for gap in cohort["gaps"]))
            self.assertTrue(any("unclear landing" in gap and "example/widgets#10" in gap
                                for gap in cohort["gaps"]))

    def test_scorecard_only_acceptance_does_not_imply_a_reopen(self):
        events = [
            dict(id="a", issue="example/widgets#1", kind="landed", minute=1, change="one"),
            dict(id="b", issue="example/widgets#1", kind="accepted", minute=2, changes=["one"]),
            dict(id="c", issue="example/widgets#99", kind="landed", minute=3, change="extra"),
            dict(id="d", issue="example/widgets#99", kind="accepted", minute=4, changes=["extra"]),
        ]
        view = data.build(v_copy(), scorecard.build(events))
        row = next(r for r in view["cohorts"][0]["reconciliation"] if r["metric"] == "Verified accepted issues")
        self.assertEqual(row["status"], "explained_difference")
        self.assertIn("scorecard-only issues not in verified: example/widgets#99", row["explanation"])
        self.assertNotIn("reopen", row["explanation"].lower())

    def test_unlinked_weekly_pull_without_unverified_issue_rows(self):
        outcomes = scorecard.load(ROOT / "metrics" / "verified" / "fixtures" / "outcomes.jsonl")
        log = scorecard.load(ROOT / "metrics" / "verified" / "fixtures" / "log.jsonl")
        for snapshot in outcomes:
            if snapshot["repository"] == "example/gadgets":
                snapshot["outcomes"]["issues"].pop("3", None)
        view = data.build(verified.build(outcomes, log))
        week = view["cohorts_by_id"]["cohort:2026-01-05/example/gadgets"]
        self.assertEqual(week["counts"]["repo_unverified"], 0)
        self.assertGreater(week["counts"]["unverified_pulls"], 0)
        self.assertIsNone(week["counts"]["unverified"])
        self.assertIn("weekly unverified issue count unknown", drilldown.headline(week))
        self.assertIn('href="#pulls-unverified"', drilldown.headline(week))
        self.assertNotIn("0 undated", drilldown.summary_cards(week))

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

    def test_stack_parent_controls_default_landing_and_acceptance(self):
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

    def test_off_default_pr_attribution_and_unknown_landing(self):
        all_view = self.view["cohorts_by_id"]["all"]
        # Confirmed off-default PR example/widgets#14 must NOT claim "Linked to an unverified issue"!
        p14 = next(p for p in all_view["merged_pulls"] if (p["repository"], p["pull"]) == ("example/widgets", 14))
        self.assertNotIn("Linked to an unverified issue", p14["attribution_note"])
        self.assertIn("Issue association without standing acceptance", p14["attribution_note"])

        # Removing s77 leaves verified_off_default=True while changes.landed_elsewhere=0.
        events_no_s77 = [
            e for e in scorecard.load(drilldown.HERE / "fixtures" / "drilldown_events.jsonl")
            if e["id"] != "s77"
        ]
        sc_no_s77 = scorecard.build(events_no_s77, as_of=26460)
        view_no_s77 = data.build(v_copy(), sc_no_s77)
        all_no_s77 = view_no_s77["cohorts_by_id"]["all"]
        html_no_s77 = drilldown.render_page(view_no_s77, all_no_s77, "No s77 test")
        self.assertNotIn("Yes (stack/feature branch)", html_no_s77)
        self.assertIn("Yes (verified_off_default)", html_no_s77)

        # Unknown landing PR is never counted as confirmed off-default.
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

    def test_delayed_acceptance_cross_week_and_unwatched_incomplete_regressions(self):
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
        self.assertNotIn("produced", drilldown.headline(wk2))

        dv_unw = data.build(verified.build(outcomes, base_log, as_of="2026-01-20T00:00:00Z"))
        wk2_unw = dv_unw["cohorts_by_id"]["cohort:2026-01-05/example/delayed"]
        text_unw = ParsedHTML(drilldown.render_page(dv_unw, wk2_unw, "Unwatched delayed")).text
        self.assertIn("0 reopened recorded so far", text_unw)
        self.assertIn("0 regressed recorded so far (all kinds)", text_unw)
        self.assertIn("Incomplete observation", text_unw)
        self.assertIn("Final 7-day outcome unknown", text_unw)

    def test_unwatched_elapsed_windows_preserve_regression_loose_ends_and_headline(self):
        outcomes = scorecard.load(ROOT / "metrics" / "verified" / "fixtures" / "outcomes.jsonl")
        log = [r for r in scorecard.load(ROOT / "metrics" / "verified" / "fixtures" / "log.jsonl")
               if r["kind"] != "watched"]
        uv = data.build(verified.build(outcomes, log))
        all_view = uv["cohorts_by_id"]["all"]

        self.assertEqual(all_view["counts"]["clean"], 0)
        self.assertEqual(all_view["counts"]["observing"], 9)
        self.assertEqual(all_view["issues_by_key"]["example/widgets#5"]["observation"]["code"], "pending_unwatched_regressed")
        self.assertEqual(all_view["issues_by_key"]["example/gadgets#1"]["observation"]["code"], "pending_running_regressed")
        self.assertEqual(all_view["counts"]["pending_running_regressed"], 1)
        self.assertEqual(all_view["counts"]["pending_unwatched_regressed"], 3)
        g4 = all_view["issues_by_key"]["example/gadgets#4"]
        self.assertTrue(any("GitHub shows a reopen that the log does not date" in g for g in g4["missing_evidence"]))
        head = drilldown.headline(all_view)
        self.assertIn("7-day regressions across all windows recorded so far (observation incomplete)", head)


class SparseDataTest(unittest.TestCase):
    def test_issue_level_missing_evidence_is_aggregated_into_cohort_gaps(self):
        # One accepted, fully watched clean issue with missing first_check & missing interventions
        # + matching scorecard issue -> final gaps section MUST NOT claim "No missing evidence"!
        v = verified.build(
            [dict(
                repository="example/missingev", read_at="2026-01-20T00:00:00Z",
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
                        checks=dict(verdict="missing", revision="r1", failing=[], other_green_revisions=[]),
                        replaced_by=None, unresolved_references=[],
                    )},
                ),
            )],
            [
                dict(id="m1", repository="example/missingev", kind="accepted", issue=1, pulls=[10],
                     evidence="ev/m1", at="2026-01-03T01:00:00Z", recorded_at="2026-01-03T01:00:00Z"),
                dict(id="m2", repository="example/missingev", kind="watched",
                     at="2026-01-20T00:00:00Z", recorded_at="2026-01-20T00:00:00Z"),
            ],
            as_of="2026-01-20T00:00:00Z",
        )
        sc = scorecard.build([
            dict(id="e1", minute=10, issue="example/missingev#1", kind="queued"),
            dict(id="e2", minute=20, issue="example/missingev#1", kind="started", attempt="a1"),
            dict(id="e3", minute=30, issue="example/missingev#1", kind="stopped", attempt="a1"),
            dict(id="e4", minute=40, issue="example/missingev#1", kind="landed", change="p10"),
            dict(id="e5", minute=50, issue="example/missingev#1", kind="accepted", changes=["p10"]),
        ], as_of=60)
        view = data.build(v, sc)
        all_view = view["cohorts_by_id"]["all"]
        self.assertTrue(any("missing first-check evidence" in g for g in all_view["gaps"]))
        self.assertTrue(any("no human intervention record" in g for g in all_view["gaps"]))
        html = drilldown.render_page(view, all_view, "Missing evidence test")
        self.assertNotIn("No missing evidence or unresolved gaps detected", html)

    def test_verified_only_mismatched_empty_and_weekly_sparse_cases(self):
        # Verified-only
        v_only = data.build(v_copy(), None)
        self.assertFalse(v_only["has_scorecard"])
        self.assertTrue(any("No scorecard report was provided" in g for g in v_only["cohorts_by_id"]["all"]["gaps"]))

        # Mismatched generic A..G scorecard
        generic_sc = data.load_json_file(ROOT / "metrics" / "scorecard" / "fixtures" / "scorecard.json")
        m_view = data.build(v_copy(), generic_sc)
        m_all = m_view["cohorts_by_id"]["all"]
        self.assertEqual(m_all["buckets_by_id"]["bucket-scorecard-only"]["issue_keys"],
                         ["A", "B", "C", "D", "E", "F", "G"])
        self.assertEqual(m_all["buckets_by_id"]["bucket-sc-joined"]["issue_keys"], [])
        self.assertEqual(len(m_all["buckets_by_id"]["bucket-sc-issues"]["issue_keys"]), 7)

        # Empty repository
        empty_v = verified.build(
            [dict(repository="example/empty", read_at="2026-02-01T00:00:00Z",
                  outcomes=dict(default_branch="main", summary={}, issues={}, pulls={}))],
            [], as_of="2026-02-01T00:00:00Z",
        )
        e_view = data.build(empty_v, None)
        ParsedHTML(drilldown.render_page(e_view, e_view["cohorts_by_id"]["all"], "Empty"))

        # Weekly undated unverified
        wk = data.build(v_copy(), s_copy())["cohorts_by_id"]["cohort:2026-01-05/example/widgets"]
        self.assertEqual(wk["counts"]["unverified_status"], "unknown")
        self.assertIsNone(wk["counts"]["unverified"])
        self.assertEqual(wk["buckets_by_id"]["bucket-unverified"]["issue_keys"], ["example/widgets#2"])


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
    def _assert_link_count_invariants(self, parsed_by_file, filename):
        """Check numeric links against contributing rows on the destination page."""
        _, parsed, current = parsed_by_file[filename]
        groups = {
            "pulls-landed": "landed",
            "pulls-unverified": "unverified",
            "pulls-off-default": "off_default",
            "pulls-unknown-landing": "unknown",
            "pulls-not-merged": "not_merged",
        }
        local, cross_page = 0, 0
        for attrs, text in parsed.links:
            href = attrs["href"]
            page, _, target = href.partition("#")
            match = re.match(r"^(\d+)\b", text)
            if not target or not match or target.startswith("issue-"):
                continue
            dest = parsed_by_file[page or filename][2]
            if target in dest["buckets_by_id"]:
                keys = dest["buckets_by_id"][target]["issue_keys"]
                self.assertEqual(len(keys), len(set(keys)))
                expected = len(keys)
            elif target in groups:
                expected = len(dest["pull_groups"][groups[target]])
            else:
                self.assertEqual(target, "issues")
                expected = len(dest["issues"])
            self.assertEqual(int(match.group(1)), expected, f"{filename}: {text!r} -> {href}")
            if page:
                cross_page += 1
            else:
                local += 1
        self.assertGreater(local, 10)
        if current["kind"] == "all":
            self.assertGreater(cross_page, 10)

    def test_all_pages_links_exact_counts_anchors_and_keyboard_navigation(self):
        # Also test a mixed scorecard (14 joined + 1 scorecard-only) to verify mixed coverage links.
        events_plus = scorecard.load(drilldown.HERE / "fixtures" / "drilldown_events.jsonl") + [
            dict(id="s999", minute=26400, issue="example/widgets#99", kind="queued")
        ]
        sc_plus = scorecard.build(events_plus, as_of=26460)
        for label, sc_input in (("bundled", s_copy()), ("mixed_sc_only", sc_plus), ("verified_only", None)):
            view = data.build(v_copy(), sc_input)
            with tempfile.TemporaryDirectory() as folder:
                paths = drilldown.write_site(view, folder, drilldown.DEFAULT_SYNTHETIC_NOTE)
                filenames = set(paths.keys())
                parsed_by_file, ids_by_file = {}, {}
                for cohort in view["cohorts"]:
                    html = paths[cohort["filename"]].read_text(encoding="utf-8")
                    parsed = ParsedHTML(html)
                    parsed_by_file[cohort["filename"]] = (html, parsed, cohort)
                    id_map = {}
                    for tag, attrs in parsed.tags:
                        if "id" in attrs:
                            self.assertNotIn(attrs["id"], id_map)
                            id_map[attrs["id"]] = (tag, attrs)
                    ids_by_file[cohort["filename"]] = id_map

                for filename, (html, parsed, cohort) in parsed_by_file.items():
                    id_map = ids_by_file[filename]
                    tag_names = {tag for tag, _ in parsed.tags}
                    self.assertFalse(tag_names & {"script", "link", "img", "iframe", "form"})
                    self.assertNotIn("http://", html)
                    self.assertNotIn("https://", html)
                    self.assertIn(drilldown.POLICY, html)
                    self.assertEqual(parsed.links[0][0].get("class"), "skip")
                    self.assertEqual(parsed.links[0][0].get("href"), "#main")
                    current_links = [a for a, _ in parsed.links if a.get("aria-current") == "page"]
                    self.assertEqual(len(current_links), 1)
                    self.assertEqual(current_links[0]["href"], filename)

                    for attrs, _ in parsed.links:
                        href = attrs["href"]
                        if href.startswith("#"):
                            tid = href[1:]
                            self.assertIn(tid, id_map)
                            t_tag, t_attrs = id_map[tid]
                            self.assertTrue(t_tag == "summary" or t_attrs.get("tabindex") == "-1")
                        else:
                            t_file, _, frag = href.partition("#")
                            self.assertIn(t_file, filenames)
                            if frag:
                                self.assertIn(frag, ids_by_file[t_file])
                                t_tag, t_attrs = ids_by_file[t_file][frag]
                                self.assertTrue(t_tag == "summary" or t_attrs.get("tabindex") == "-1")

                    # Verify EVERY numeric link on EVERY page leads to its EXACT contributing count!
                    self._assert_link_count_invariants(parsed_by_file, filename)

                    issue_anchors = [ident for ident in id_map if ident.startswith("issue-")]
                    self.assertEqual(len(issue_anchors), len(cohort["issues"]))
                    for ident in issue_anchors:
                        self.assertEqual(id_map[ident][0], "summary")

    def test_escaping_and_determinism_in_isolated_homes(self):
        v = v_copy()
        v["issues"][0]["reason"] = "<script>alert(1)</script> & more"
        view = data.build(v, s_copy())
        html = drilldown.render_page(view, view["cohorts_by_id"]["all"], "<b>Note</b> & check")
        self.assertIn("&lt;b&gt;Note&lt;/b&gt; &amp; check", html)
        self.assertNotIn("<b>Note</b>", html)
        self.assertNotIn("<script>alert(1)</script>", html)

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
    def test_relative_fixture_paths_and_nonzero_seconds(self):
        self.assertEqual(drilldown.clock("2026-01-15T08:00:30Z"), "2026-01-15 08:00:30 UTC")
        with tempfile.TemporaryDirectory() as folder:
            args = ["--scorecard", os.path.relpath(drilldown.DEFAULT_SCORECARD), "--out", folder]
            for extra in ([], ["--verified", os.path.relpath(drilldown.DEFAULT_VERIFIED)]):
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(drilldown.main(args + extra), 0)
                html = (Path(folder) / "index.html").read_text(encoding="utf-8")
                self.assertIn(drilldown.DEFAULT_SYNTHETIC_NOTE, html)
                self.assertNotIn("Mixed-source offline snapshot", html)

    def test_cli_cohort_selection_and_source_banners(self):
        with tempfile.TemporaryDirectory() as folder:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = drilldown.main(["--cohort", "2026-01-12/example/gadgets", "--out", folder])
            self.assertEqual(rc, 0)
            self.assertIn("view-cohort-2026-01-12-example-gadgets.html", out.getvalue())

        with tempfile.TemporaryDirectory() as folder:
            with contextlib.redirect_stdout(io.StringIO()):
                rc = drilldown.main(["--no-scorecard", "--out", folder])
            self.assertEqual(rc, 0)
            html = (Path(folder) / "index.html").read_text(encoding="utf-8")
            self.assertIn("bundled metrics/verified fixture only (no scorecard report supplied)", html)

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

    def test_validation_rejects_contradictory_nonaccepted_offdefault_cost_and_unhashable_inputs(self):
        def off_default_pr(v, s):
            next(r for r in v["issues"] if (r["repository"], r["issue"]) == ("example/widgets", 1))["pulls"] = [14]

        def bad_cases():
            yield lambda v, s: v["repositories"]["example/widgets"].update(observed_through=None), "contradicts observation coverage"
            yield off_default_pr, "must have landing='landed' and link='accepted'"
            def missing_pr(v, s):
                next(r for r in v["issues"] if (r["repository"], r["issue"]) == ("example/widgets", 1))["pulls"] = [999]
            yield missing_pr, "not found in merged_pulls"
            # future regression, future scorecard minute, non-7-day window_days
            def future_reg(v, s):
                next(r for r in v["issues"] if (r["repository"], r["issue"]) == ("example/gadgets", 1))["regressions"][0]["at"] = "2026-01-20T08:00:00Z"
            yield future_reg, "cannot be after as_of"
            yield lambda v, s: s["issues"]["example/widgets#1"].update(accepted_minute=30000), "cannot exceed as_of_minute"
            yield lambda v, s: v.update(window_days=8), "window_days must equal 7"
            # non-accepted issue carrying contradictory acceptance evidence/timestamps
            def nonaccepted_ev(v, s):
                row = next(r for r in v["issues"] if (r["repository"], r["issue"]) == ("example/widgets", 2))
                row.update(
                    accepted_at="2026-02-01T00:00:00Z",
                    evidence="acceptance/synthetic",
                    evidence_recorded_at="2026-02-01T00:00:00Z",
                )
            yield nonaccepted_ev, "non-accepted issue must have null"
            # verified_off_default=true with non-null accepted_minute (preserving summary count=1!)
            def mutually_excl_sc(v, s):
                s["issues"]["example/widgets#4"]["verified_off_default"] = False
                s["issues"]["example/widgets#1"]["verified_off_default"] = True
            yield mutually_excl_sc, "verified_off_default cannot be true when accepted_minute is set"
            # unhashable unnamed_links repository
            yield lambda v, s: v.update(unnamed_links=[{"repository": [], "issue": 1, "count": 1}]), "unnamed_links"
            # scorecard summary.interventions, first_check, and cost mismatches
            yield lambda v, s: s["summary"]["interventions"].update(count=70), "summary.interventions"
            yield lambda v, s: s["summary"]["first_check"].update(passed=80), "summary.first_check"
            yield lambda v, s: s["summary"]["cost"]["actual"].update(attempts=999), "summary.cost"
            yield lambda v, s: v["repositories"]["example/widgets"].pop("observed_through"), "missing observed_through"
            yield lambda v, s: s["issues"]["example/widgets#1"]["first_check"].pop("result"), "invalid first_check"
            yield lambda v, s: s["issues"]["example/widgets#1"]["retries"].update(count=None), "observed retries require"
            yield lambda v, s: v["issues"][0].update(github_status=[]), "invalid github_status"
            yield lambda v, s: s["issues"].update({"https://example.invalid#1": next(iter(s["issues"].values()))}), "invalid scorecard issue name"
            # Private URLs
            yield lambda v, s: v["issues"][0].update(evidence="https://example.invalid/item"), "without URLs"

        for mutate, pattern in bad_cases():
            v, s = v_copy(), s_copy()
            mutate(v, s)
            with self.assertRaisesRegex(ValueError, pattern):
                data.build(v, s)

        # Verify through CLI: exit status 2, no traceback, no files written.
        cli_cases = [
            lambda v, s: v.update(window_days=8),
            lambda v, s: s["issues"]["example/widgets#1"].update(accepted_minute=30000),
            lambda v, s: s["summary"]["interventions"].update(count=70),
            lambda v, s: s["summary"]["first_check"].update(passed=80),
            off_default_pr,
            lambda v, s: next(r for r in v["issues"] if (r["repository"], r["issue"]) == ("example/widgets", 2)).update(
                accepted_at="2026-02-01T00:00:00Z", evidence="acceptance/synthetic", evidence_recorded_at="2026-02-01T00:00:00Z"
            ),
            lambda v, s: (
                s["issues"]["example/widgets#4"].update(verified_off_default=False),
                s["issues"]["example/widgets#1"].update(verified_off_default=True),
            ),
            lambda v, s: s["summary"]["cost"]["actual"].update(attempts=999),
            lambda v, s: v.update(unnamed_links=[{"repository": [], "issue": 1, "count": 1}]),
        ]
        for index, mutate in enumerate(cli_cases):
            with tempfile.TemporaryDirectory() as folder:
                v, s = v_copy(), s_copy()
                mutate(v, s)
                vp, sp = Path(folder) / "v.json", Path(folder) / "s.json"
                vp.write_text(json.dumps(v), encoding="utf-8")
                sp.write_text(json.dumps(s), encoding="utf-8")
                out_dir = Path(folder) / "out"
                err = io.StringIO()
                with self.assertRaises(SystemExit) as stop, contextlib.redirect_stderr(err):
                    drilldown.main(["--verified", str(vp), "--scorecard", str(sp), "--out", str(out_dir)])
                self.assertEqual(stop.exception.code, 2, f"cli case {index}")
                if mutate is off_default_pr:
                    self.assertIn("accepted pull #14 must have landing='landed'", err.getvalue())
                self.assertNotIn("Traceback", err.getvalue())
                self.assertFalse(out_dir.exists())

    def test_invalid_manifest_and_temp_directory_symlinks_are_refused(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            manifest = base / drilldown.MANIFEST_NAME
            view = data.build(v_copy(), None)
            for invalid in ("unrelated", "{}", '{"version": 1, "files": {}}'):
                manifest.write_text(invalid, encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "manifest"):
                    drilldown.write_site(view, base, "Test")
                self.assertEqual(manifest.read_text(encoding="utf-8"), invalid)
                self.assertFalse((base / "index.html").exists())
            link = base / "alias"
            link.symlink_to(base, target_is_directory=True)
            with mock.patch.object(tempfile, "tempdir", str(link)):
                with self.assertRaisesRegex(ValueError, "symlink"):
                    drilldown.write_site(view, link / "new", "Test")
            self.assertFalse((base / "new").exists())

    def test_existing_report_collision_symlinks_and_safe_manifest_ownership(self):
        with tempfile.TemporaryDirectory() as folder, tempfile.TemporaryDirectory() as home:
            base = Path(folder)

            # Building existing throughput dashboard into dir, then targeting drilldown at SAME dir
            # MUST fail with exit 2 and preserve the existing throughput index.html byte-for-byte!
            shared_dir = base / "shared_local"
            subprocess.run(
                [sys.executable, "-m", "dashboard.delivery.build", "--out", str(shared_dir)],
                cwd=ROOT, check=True, stdout=subprocess.DEVNULL, env=isolated_env(home),
            )
            before_bytes = (shared_dir / "index.html").read_bytes()
            with self.assertRaises(SystemExit) as stop, contextlib.redirect_stderr(io.StringIO()):
                drilldown.main(["--out", str(shared_dir)])
            self.assertEqual(stop.exception.code, 2)
            self.assertEqual((shared_dir / "index.html").read_bytes(), before_bytes)
            self.assertEqual(sorted(p.name for p in shared_dir.iterdir()), ["index.html"])

            # Refuse directory symlink at --out, nonexistent nested, AND EXISTING nested destination!
            real_target = base / "real_target"
            existing_nested = real_target / "nested_existing"
            existing_nested.mkdir(parents=True)
            sentinel_idx = real_target / "index.html"
            sentinel_idx.write_text("keep-me", encoding="utf-8")
            dir_link = base / "site_link"
            dir_link.symlink_to(real_target)
            for out_arg in (dir_link, dir_link / "nested_new", dir_link / "nested_existing"):
                with self.assertRaises(SystemExit) as stop, contextlib.redirect_stderr(io.StringIO()):
                    drilldown.main(["--out", str(out_arg)])
                self.assertEqual(stop.exception.code, 2, f"failed to refuse {out_arg}")
            self.assertEqual(sentinel_idx.read_text(encoding="utf-8"), "keep-me")
            self.assertEqual(list(existing_nested.iterdir()), [])

            # File symlink at destination is refused (never written through or silently replaced).
            sym_dir = base / "sym_dir"
            sym_dir.mkdir()
            sentinel = base / "sentinel.txt"
            sentinel.write_text("do-not-touch", encoding="utf-8")
            (sym_dir / "index.html").symlink_to(sentinel)
            with self.assertRaises(SystemExit) as stop, contextlib.redirect_stderr(io.StringIO()):
                drilldown.main(["--out", str(sym_dir)])
            self.assertEqual(stop.exception.code, 2)
            self.assertEqual(sentinel.read_text(encoding="utf-8"), "do-not-touch")

            # Clean build into dedicated dir, then test edited-current-page refusal and safe stale cleanup.
            out_dir = base / "site"
            drilldown.write_site(data.build(v_copy(), s_copy()), out_dir, "Initial build")
            self.assertEqual(len(list(out_dir.glob("*.html"))), 7)

            # User edits index.html (which stays in next build) -> rebuild MUST refuse and keep user edit!
            (out_dir / "index.html").write_text("<html>user custom index</html>", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "not an unmodified drill-down output"):
                drilldown.write_site(data.build(v_copy(), s_copy()), out_dir, "Should fail")
            self.assertEqual((out_dir / "index.html").read_text(encoding="utf-8"), "<html>user custom index</html>")

            # Restore fresh directory for stale-page cleanup tests (preserving notes.html and edited stale page).
            out_dir2 = base / "site2"
            drilldown.write_site(data.build(v_copy(), s_copy()), out_dir2, "Fresh build")
            user_html = out_dir2 / "notes.html"
            user_html.write_text("<html>user notes</html>", encoding="utf-8")
            manifest_path = out_dir2 / drilldown.MANIFEST_NAME
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest["files"]["notes.html"] = hashlib.sha256(user_html.read_bytes()).hexdigest()
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

            edited_stale = out_dir2 / "view-repo-example-gadgets.html"
            edited_stale.write_text("<html>custom user override</html>", encoding="utf-8")

            empty_verified = verified.build(
                [dict(repository="example/empty", read_at="2026-02-01T00:00:00Z",
                      outcomes=dict(default_branch="main", summary={}, issues={}, pulls={}))],
                [], as_of="2026-02-01T00:00:00Z",
            )
            drilldown.write_site(data.build(empty_verified, None), out_dir2, "Small site")
            self.assertEqual(sorted(p.name for p in out_dir2.glob("*.html")), [
                "index.html",
                "notes.html",
                "view-repo-example-empty.html",
                "view-repo-example-gadgets.html",
            ])
            self.assertEqual(user_html.read_text(encoding="utf-8"), "<html>user notes</html>")
            self.assertEqual(edited_stale.read_text(encoding="utf-8"), "<html>custom user override</html>")


if __name__ == "__main__":
    unittest.main()
