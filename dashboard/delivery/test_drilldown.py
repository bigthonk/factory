import contextlib
import copy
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

    def test_existing_throughput_dashboard_is_preserved(self):
        with tempfile.TemporaryDirectory() as folder:
            subprocess.run(
                [sys.executable, "-m", "dashboard.delivery.build", "--out", folder],
                cwd=ROOT, check=True, stdout=subprocess.DEVNULL,
            )
            self.assertEqual(
                (Path(folder) / "index.html").read_bytes(),
                (delivery_build.HERE / "fixtures" / "dashboard.html").read_bytes(),
            )


class ReconciliationAndScenariosTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.view = data.build(v_copy(), s_copy())

    def test_all_cohort_totals_reconcile_with_verified_and_scorecard(self):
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

        # Cross-report explanation: both report 9 accepted, but widgets#5 and gadgets#3 diverge.
        acc_recon = next(r for r in all_view["reconciliation"] if r["metric"] == "Verified accepted issues")
        self.assertEqual(acc_recon["verified"], "9")
        self.assertEqual(acc_recon["scorecard"], "9")
        self.assertEqual(acc_recon["status"], "explained_difference")
        self.assertIn("8 accepted in both", acc_recon["explanation"])
        self.assertIn("example/widgets#5", acc_recon["explanation"])
        self.assertIn("example/gadgets#3", acc_recon["explanation"])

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
        # Both PR #11 and PR #12 link to the exact same deduplicated issue row.
        p11 = next(p for p in all_view["merged_pulls"] if (p["repository"], p["pull"]) == ("example/gadgets", 11))
        p12 = next(p for p in all_view["merged_pulls"] if (p["repository"], p["pull"]) == ("example/gadgets", 12))
        self.assertEqual(p11["issue_keys"], ["example/gadgets#1"])
        self.assertEqual(p12["issue_keys"], ["example/gadgets#1"])
        # gadgets#1 appears once in the cohort's issues list and once in bucket-accepted.
        self.assertEqual(sum(1 for r in all_view["issues"] if r["key"] == "example/gadgets#1"), 1)
        self.assertEqual(all_view["buckets_by_id"]["bucket-accepted"]["issue_keys"].count("example/gadgets#1"), 1)

        # widgets#6 also has two landed PRs (16 and 17 across weeks) and stays deduplicated in 2025-12-29.
        w6 = all_view["issues_by_key"]["example/widgets#6"]
        self.assertEqual(w6["pulls"], [16, 17])
        w_jan5 = self.view["cohorts_by_id"]["cohort:2026-01-05/example/widgets"]
        self.assertNotIn("example/widgets#6", w_jan5["buckets_by_id"]["bucket-accepted"]["issue_keys"])
        self.assertIn("example/widgets#6", w_jan5["buckets_by_id"]["bucket-merged"]["issue_keys"])
        self.assertEqual(w_jan5["issues_by_key"]["example/widgets#6"]["role"], "cross_cohort_landing")

    def test_stack_parent_and_off_default_branch(self):
        all_view = self.view["cohorts_by_id"]["all"]
        # widgets#3 landed via stack parent PR #12 after acceptance was recorded.
        w3 = all_view["issues_by_key"]["example/widgets#3"]
        self.assertEqual(w3["state"], "accepted")
        self.assertEqual(w3["accepted_at"], "2026-01-06T00:00:00Z")
        self.assertEqual(w3["evidence_recorded_at"], "2026-01-05T09:00:00Z")
        self.assertTrue(any("before default-branch landing completed" in g for g in w3["missing_evidence"]))
        self.assertEqual(w3["scorecard"]["landed_minute"], 7200)
        self.assertEqual(w3["scorecard"]["accepted_minute"], 7200)

        # widgets#4 was merged only into stack-a, never landed on default.
        w4 = all_view["issues_by_key"]["example/widgets#4"]
        self.assertEqual(w4["state"], "not_landed")
        self.assertEqual(w4["github_status"], "merged_elsewhere")
        self.assertTrue(w4["scorecard"]["verified_off_default"])
        self.assertIn("example/widgets#4", all_view["buckets_by_id"]["bucket-not-landed"]["issue_keys"])
        self.assertNotIn("example/widgets#4", all_view["buckets_by_id"]["bucket-accepted"]["issue_keys"])
        self.assertNotIn("example/widgets#4", all_view["buckets_by_id"]["bucket-merged"]["issue_keys"])
        self.assertEqual(all_view["counts"]["off_default_pulls"], 1)

    def test_delayed_acceptance_late_evidence_and_cross_week_landing(self):
        all_view = self.view["cohorts_by_id"]["all"]
        w7 = all_view["issues_by_key"]["example/widgets#7"]
        self.assertTrue(w7["late_evidence"])
        self.assertIn("example/widgets#7", all_view["buckets_by_id"]["bucket-late"]["issue_keys"])
        self.assertTrue(any("Delayed acceptance evidence" in g for g in w7["missing_evidence"]))

        # Construct a cross-week delayed acceptance: PR lands in week 1, accepted in week 2.
        v_cross = verified.build(
            [dict(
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
            )],
            [
                dict(id="l1", repository="example/delayed", kind="passed", issue=1, pull=10,
                     at="2026-01-02T12:00:00Z", recorded_at="2026-01-02T12:00:00Z"),
                dict(id="l2", repository="example/delayed", kind="accepted", issue=1, pulls=[10],
                     evidence="ev/delayed-1", at="2026-01-07T00:00:00Z", recorded_at="2026-01-07T00:00:00Z"),
                dict(id="l3", repository="example/delayed", kind="watched",
                     at="2026-01-20T00:00:00Z", recorded_at="2026-01-20T00:00:00Z"),
            ],
            as_of="2026-01-20T00:00:00Z",
        )
        dv = data.build(v_cross)
        wk1 = dv["cohorts_by_id"]["cohort:2025-12-29/example/delayed"]
        wk2 = dv["cohorts_by_id"]["cohort:2026-01-05/example/delayed"]
        self.assertEqual((wk1["counts"]["landed_pulls"], wk1["counts"]["merged_issues"], wk1["counts"]["accepted"]),
                         (1, 1, 0))
        self.assertEqual((wk2["counts"]["landed_pulls"], wk2["counts"]["merged_issues"], wk2["counts"]["accepted"]),
                         (0, 0, 1))
        self.assertEqual(wk1["issues_by_key"]["example/delayed#1"]["role"], "cross_cohort_landing")

    def test_seven_day_regressions_and_observation_states(self):
        all_view = self.view["cohorts_by_id"]["all"]
        self.assertEqual(all_view["issues_by_key"]["example/widgets#1"]["observation"]["code"], "clean")
        self.assertEqual(all_view["issues_by_key"]["example/gadgets#2"]["observation"]["code"], "clean_later_regression")
        self.assertEqual(all_view["issues_by_key"]["example/widgets#3"]["observation"]["code"], "regressed")
        self.assertEqual(all_view["issues_by_key"]["example/widgets#5"]["observation"]["code"], "regressed")
        self.assertEqual(all_view["issues_by_key"]["example/widgets#6"]["observation"]["code"], "regressed")
        self.assertEqual(all_view["issues_by_key"]["example/gadgets#1"]["observation"]["code"], "pending_regressed")
        self.assertEqual(all_view["issues_by_key"]["example/gadgets#5"]["observation"]["code"], "pending_running")
        self.assertEqual(all_view["issues_by_key"]["example/gadgets#4"]["observation"]["code"], "unclear")

        # Unfinished observation (gadgets#5) is NEVER in clean.
        self.assertNotIn("example/gadgets#5", all_view["buckets_by_id"]["bucket-clean"]["issue_keys"])
        self.assertIn("example/gadgets#5", all_view["buckets_by_id"]["bucket-observing"]["issue_keys"])
        self.assertIn("example/gadgets#5", all_view["buckets_by_id"]["bucket-observing-running"]["issue_keys"])

        # Pending-with-regression (gadgets#1) appears in observing, pending-regressed, reverted, and regressed-all.
        self.assertIn("example/gadgets#1", all_view["buckets_by_id"]["bucket-observing"]["issue_keys"])
        self.assertIn("example/gadgets#1", all_view["buckets_by_id"]["bucket-pending-regressed"]["issue_keys"])
        self.assertIn("example/gadgets#1", all_view["buckets_by_id"]["bucket-reverted"]["issue_keys"])
        self.assertIn("example/gadgets#1", all_view["buckets_by_id"]["bucket-regressed"]["issue_keys"])
        self.assertNotIn("example/gadgets#1", all_view["buckets_by_id"]["bucket-regressed-complete"]["issue_keys"])

        # Reopened issues in 7-day window.
        self.assertEqual(
            all_view["buckets_by_id"]["bucket-reopened"]["issue_keys"],
            ["example/widgets#5", "example/widgets#6"],
        )

    def test_unwatched_observation_period_is_distinguished_from_running_and_clean(self):
        # Remove watched records from metrics/verified fixtures: windows whose ends_at <= as_of become unwatched!
        outcomes = scorecard.load(ROOT / "metrics" / "verified" / "fixtures" / "outcomes.jsonl")
        log = [r for r in scorecard.load(ROOT / "metrics" / "verified" / "fixtures" / "log.jsonl")
               if r["kind"] != "watched"]
        unwatched_verified = verified.build(outcomes, log)
        uv = data.build(unwatched_verified)
        all_view = uv["cohorts_by_id"]["all"]

        # Zero issues can be clean when observed_through is null!
        self.assertEqual(all_view["counts"]["clean"], 0)
        self.assertEqual(all_view["counts"]["observing"], 9)
        # widgets#1 ended Jan 10 (<= Jan 19 as_of), so it is pending_unwatched, NOT pending_running!
        self.assertEqual(all_view["issues_by_key"]["example/widgets#1"]["observation"]["code"], "pending_unwatched")
        self.assertIn("example/widgets#1", all_view["buckets_by_id"]["bucket-observing-unwatched"]["issue_keys"])
        # gadgets#5 ends Jan 24 (> Jan 19 as_of), so it is still pending_running.
        self.assertEqual(all_view["issues_by_key"]["example/gadgets#5"]["observation"]["code"], "pending_running")
        self.assertIn("example/gadgets#5", all_view["buckets_by_id"]["bucket-observing-running"]["issue_keys"])
        self.assertTrue(any("no regression watch record" in g for g in all_view["gaps"]))


class SparseDataTest(unittest.TestCase):
    def test_verified_only_without_scorecard_marks_missing_not_zero(self):
        view = data.build(v_copy(), None)
        self.assertFalse(view["has_scorecard"])
        all_view = view["cohorts_by_id"]["all"]
        self.assertIsNone(all_view["counts"]["scorecard_only"])
        html = drilldown.render_page(view, all_view, "Sparse test")
        self.assertIn("No scorecard report provided", html)
        self.assertIn("no scorecard supplied", html)
        self.assertTrue(any("No scorecard report was provided" in g for g in all_view["gaps"]))

    def test_mismatched_scorecard_names_reconcile_without_dropping_issues(self):
        # Join metrics/verified fixture with metrics/scorecard fixture (generic A..G names).
        generic_sc = data.load_json_file(ROOT / "metrics" / "scorecard" / "fixtures" / "scorecard.json")
        view = data.build(v_copy(), generic_sc)
        all_view = view["cohorts_by_id"]["all"]
        self.assertEqual(all_view["counts"]["scorecard_only"], 7)
        self.assertEqual(all_view["counts"]["deduplicated_issues"], 15 + 7)
        sc_bucket = all_view["buckets_by_id"]["bucket-scorecard-only"]
        self.assertEqual(sc_bucket["issue_keys"], ["A", "B", "C", "D", "E", "F", "G"])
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
        self.assertEqual(len(view["cohorts"]), 2)  # all + repo:example/empty
        all_view = view["cohorts_by_id"]["all"]
        self.assertEqual(all_view["counts"]["accepted"], 0)
        self.assertEqual(all_view["counts"]["landed_pulls"], 0)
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
    def test_all_pages_are_static_accessible_keyboard_navigable_and_deduplicated(self):
        view = data.build(v_copy(), s_copy())
        with tempfile.TemporaryDirectory() as folder:
            paths = drilldown.write_site(view, folder, drilldown.DEFAULT_SYNTHETIC_NOTE)
            filenames = set(paths.keys())
            self.assertEqual(len(filenames), len(view["cohorts"]))
            self.assertIn("index.html", filenames)

            for cohort in view["cohorts"]:
                html = paths[cohort["filename"]].read_text(encoding="utf-8")
                parsed = ParsedHTML(html)
                tag_names = {tag for tag, _ in parsed.tags}
                # Strictly offline, no scripts, no external fetches, no forms.
                self.assertFalse(tag_names & {"script", "link", "img", "iframe", "form"})
                self.assertNotIn("http://", html)
                self.assertNotIn("https://", html)
                self.assertIn(drilldown.POLICY, html)

                # First link is skip-to-content pointing to #main.
                links = [(tag, attrs) for tag, attrs in parsed.tags if tag == "a"]
                self.assertEqual(links[0][1].get("class"), "skip")
                self.assertEqual(links[0][1].get("href"), "#main")

                # Unique IDs across the whole page, and every fragment link target is focusable.
                id_map = {}
                for tag, attrs in parsed.tags:
                    if "id" in attrs:
                        self.assertNotIn(attrs["id"], id_map, f"duplicate id {attrs['id']} in {cohort['filename']}")
                        id_map[attrs["id"]] = (tag, attrs)
                    if tag == "th":
                        self.assertIn("scope", attrs)
                    if tag == "div" and attrs.get("class") == "scroll":
                        self.assertEqual(attrs.get("role"), "region")
                        self.assertEqual(attrs.get("tabindex"), "0")
                        self.assertTrue(attrs.get("aria-label"))

                # Exactly one aria-current="page" matching this page's filename.
                current_links = [
                    attrs for _, attrs in links if attrs.get("aria-current") == "page"
                ]
                self.assertEqual(len(current_links), 1)
                self.assertEqual(current_links[0]["href"], cohort["filename"])

                # Every link resolves either to a focusable ID on this page or a generated sibling page.
                for _, attrs in links:
                    href = attrs["href"]
                    if href.startswith("#"):
                        target_id = href[1:]
                        self.assertIn(target_id, id_map, f"broken anchor {href} in {cohort['filename']}")
                        target_tag, target_attrs = id_map[target_id]
                        self.assertTrue(
                            target_tag == "summary" or target_attrs.get("tabindex") == "-1",
                            f"non-focusable target {href} ({target_tag}) in {cohort['filename']}",
                        )
                    else:
                        self.assertIn(href, filenames, f"broken page link {href} in {cohort['filename']}")

                # Deduplicated issue anchors: each unique issue appears exactly once as a <summary id="issue-...">.
                issue_anchors = [
                    ident for ident, (tag, _) in id_map.items() if ident.startswith("issue-")
                ]
                self.assertEqual(len(issue_anchors), len(cohort["issues"]))
                for ident in issue_anchors:
                    self.assertEqual(id_map[ident][0], "summary")

                # Every observed bucket's issue count matches its deduplicated issue keys.
                for bucket in cohort["buckets"]:
                    self.assertEqual(len(bucket["issue_keys"]), len(set(bucket["issue_keys"])))
                    if bucket["status"] == "observed":
                        self.assertEqual(bucket["count"], len(bucket["issue_keys"]))
                    for key in bucket["issue_keys"]:
                        self.assertIn(cohort["issues_by_key"][key]["anchor_id"], issue_anchors)

    def test_escaping_and_determinism(self):
        v = v_copy()
        v["issues"][0]["reason"] = "<script>alert(1)</script> & more"
        view = data.build(v, s_copy())
        html = drilldown.render_page(view, view["cohorts_by_id"]["all"], "<b>Note</b> & check")
        self.assertIn("&lt;b&gt;Note&lt;/b&gt; &amp; check", html)
        self.assertNotIn("<b>Note</b>", html)
        self.assertNotIn("<script>alert(1)</script>", html)

        # Deterministic across input ordering, PYTHONHASHSEED, and TZ.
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

        outputs = []
        for seed, tz in (("0", "UTC"), ("42", "Pacific/Auckland")):
            with tempfile.TemporaryDirectory() as folder:
                subprocess.run(
                    [sys.executable, "-m", "dashboard.delivery.drilldown", "--out", folder],
                    cwd=ROOT, check=True, stdout=subprocess.DEVNULL,
                    env=dict(os.environ, PYTHONHASHSEED=seed, TZ=tz),
                )
                outputs.append({
                    p.name: p.read_bytes() for p in sorted(Path(folder).glob("*.html"))
                })
        self.assertEqual(outputs[0], outputs[1])


class AccessBoundaryAndValidationTest(unittest.TestCase):
    def test_cli_cohort_selection_and_verified_only_mode(self):
        with tempfile.TemporaryDirectory() as folder:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = drilldown.main(["--cohort", "2026-01-12/example/gadgets", "--out", folder])
            self.assertEqual(rc, 0)
            self.assertIn("view-cohort-2026-01-12-example-gadgets.html", out.getvalue())

        with tempfile.TemporaryDirectory() as folder:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = drilldown.main(["--no-scorecard", "--out", folder])
            self.assertEqual(rc, 0)
            self.assertIn("No scorecard report provided", (Path(folder) / "index.html").read_text(encoding="utf-8"))

    def test_invalid_inputs_refused_with_exit_2_and_no_files_written(self):
        def bad_cases():
            # Missing required field
            yield lambda v, s: v.pop("summary"), "missing fields"
            # Private URL in evidence
            yield lambda v, s: v["issues"][0].update(evidence="https://private.example/item"), "without URLs"
            # Private URL in repository
            yield lambda v, s: v.update(repositories={"https://private.example": v["repositories"]["example/gadgets"]}), "invalid repository"
            # Duplicate issue row
            yield lambda v, s: v["issues"].append(copy.deepcopy(v["issues"][0])), "duplicate issue"
            # Summary mismatch against rows
            yield lambda v, s: v["summary"].update(accepted_issues=99), "does not reconcile"
            # Clean window with loose ends
            def dirty_clean(v, s):
                row = next(r for r in v["issues"] if r["window"] and r["window"]["status"] == "clean")
                row["window"]["loose_ends"] = ["unexplained"]
            yield dirty_clean, "clean window cannot have"
            # Scorecard summary mismatch
            yield lambda v, s: s["summary"]["outcomes"].update(reopened=99), "does not reconcile"
            # Scorecard URL issue name
            def url_sc(v, s):
                s["issues"]["https://private.example#1"] = next(iter(s["issues"].values()))
            yield url_sc, "invalid scorecard issue name"

        for mutate, pattern in bad_cases():
            v, s = v_copy(), s_copy()
            mutate(v, s)
            with self.assertRaisesRegex(ValueError, pattern):
                data.build(v, s)

        # CLI exits 2 and creates no output directory on unknown cohort or bad JSON.
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "out"
            with self.assertRaises(SystemExit) as stop, contextlib.redirect_stderr(io.StringIO()):
                drilldown.main(["--cohort", "nonexistent", "--out", str(target)])
            self.assertEqual(stop.exception.code, 2)
            self.assertFalse(target.exists())

            bad_json = Path(folder) / "bad.json"
            bad_json.write_text("{not-json", encoding="utf-8")
            with self.assertRaises(SystemExit) as stop, contextlib.redirect_stderr(io.StringIO()):
                drilldown.main(["--verified", str(bad_json), "--out", str(target)])
            self.assertEqual(stop.exception.code, 2)
            self.assertFalse(target.exists())

    def test_refuses_to_overwrite_input_file_and_does_not_write_through_symlink(self):
        with tempfile.TemporaryDirectory() as folder:
            folder_path = Path(folder)
            # An input file named index.html inside --out must be refused.
            fake_in = folder_path / "index.html"
            fake_in.write_text(drilldown.DEFAULT_VERIFIED.read_text(encoding="utf-8"), encoding="utf-8")
            with self.assertRaises(SystemExit) as stop, contextlib.redirect_stderr(io.StringIO()):
                drilldown.main(["--verified", str(fake_in), "--out", str(folder_path)])
            self.assertEqual(stop.exception.code, 2)

            # A symlink at output path is atomically replaced, never written through.
            out_dir = folder_path / "site"
            out_dir.mkdir()
            sentinel = folder_path / "sentinel.txt"
            sentinel.write_text("do-not-touch", encoding="utf-8")
            link = out_dir / "index.html"
            link.symlink_to(sentinel)
            drilldown.write_site(data.build(v_copy(), s_copy()), out_dir, "Symlink test")
            self.assertEqual(sentinel.read_text(encoding="utf-8"), "do-not-touch")
            self.assertFalse(link.is_symlink())


if __name__ == "__main__":
    unittest.main()
