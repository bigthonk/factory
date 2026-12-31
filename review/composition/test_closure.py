"""Offline tests joining #461 reconciliation results with landing checks."""

from copy import deepcopy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from review.composition.closure import READINESS_STATES, summarize
from review.disposition_state.state import AccessDenied
from review.held_case_check.check import read_history
from review.held_case_check.reconcile import reconcile
from review.test_receipts.receipt import read_object, receipt


ROOT = Path(__file__).resolve().parents[2]
FIXTURES = Path(__file__).resolve().with_name("fixtures")
HELD_FIXTURES = ROOT / "review" / "held_case_check" / "fixtures"
POLICY_PATH = ROOT / "review" / "disposition_state" / "policy.json"


class ClosureReadinessTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.base_history = read_history(HELD_FIXTURES / "history.jsonl")
        self.base_meta = read_object(HELD_FIXTURES / "metadata.json")
        self.base_inv = read_object(HELD_FIXTURES / "inventory.json")
        self.base_receipts = [receipt(HELD_FIXTURES / "inventory.json", [HELD_FIXTURES / "report.json"])]
        self.base_policy = read_object(POLICY_PATH)
        self.base_decision, = read_history(HELD_FIXTURES / "clear.jsonl")

    def make_reconciliation(self, issue, head, *, history=None, meta=None, inv=None,
                            recs=None, policy=None, follow_up=None, candidate="arbiter",
                            eligible=("arbiter",), humans=()):
        h = deepcopy(self.base_history if history is None else history)
        m = deepcopy(self.base_meta if meta is None else meta)
        i = deepcopy(self.base_inv if inv is None else inv)
        r = deepcopy(self.base_receipts if recs is None else recs)
        p = deepcopy(self.base_policy if policy is None else policy) if policy != "NONE" else None
        for ev in h:
            ev["issue"] = issue
            if ev["revision"] == "g1":
                ev["revision"] = head
            elif ev["revision"] == "g0":
                ev["revision"] = head + "-base"
        m["issue"] = issue
        if m.get("head") == "g1":
            m["head"] = head
        for rev in m["revisions"]:
            rev["revision"] = head if rev["revision"] == "g1" else head + "-base"
        for rr in m["reviewers"]:
            rr["revision"] = head if rr["revision"] == "g1" else head + "-base"
        i["revision"] = head
        for rec in r:
            rec["revision"] = head
        if p is not None:
            p["issue"] = issue
            if p.get("head") == "g1":
                p["head"] = head
        tail = []
        if follow_up is None:
            dd = deepcopy(self.base_decision)
            dd["issue"] = issue
            if dd.get("revision") == "g1":
                dd["revision"] = head
            tail = [dd]
        else:
            for item in follow_up:
                dd = deepcopy(item)
                dd["issue"] = issue
                if dd.get("revision") == "g1":
                    dd["revision"] = head
                tail.append(dd)
        return reconcile(h, m, i, r, follow_up=tail, candidate=candidate,
                         decision_id="decision", eligible=list(eligible),
                         humans=list(humans), policy=p)

    def head_row(self, branch, rev, *, results=None, base="m1", mergeable=True,
                 req_met=True, review_rev=None, checks_rev=None,
                 required_checks=("integration", "lint"), depends_on=(), paths=None):
        if results is None:
            results = {"integration": "passed", "lint": "passed"}
        return {
            "branch": branch,
            "mergeable": mergeable,
            "review": {"revision": rev if review_rev is None else review_rev,
                       "requirements_met": req_met},
            "required_checks": list(required_checks),
            "checks": {"base": base, "revision": rev if checks_rev is None else checks_rev,
                       "results": dict(results)},
            "depends_on": list(depends_on),
            "paths": [f"grid/{branch}.py"] if paths is None else paths,
        }

    def bundle(self, cases, heads, *, revisions=None, reports=(), base="m1",
               boundary=None, snapshot_overrides=None):
        if revisions is None:
            revisions = {"main": base}
            for row in heads:
                revisions[row["branch"]] = row["checks"]["revision"]
        current = {"repo": "demo", "base": "main", "generation": "gen-1", "revisions": dict(revisions)}
        snapshot = deepcopy(current)
        if snapshot_overrides:
            snapshot.update(snapshot_overrides)
        if boundary is None:
            boundary = {"source": "public-synthetic", "target": "public-synthetic", "redacted": False}
        return {
            "access_boundary": boundary,
            "cases": cases,
            "landing": {"snapshot": snapshot, "current": current, "heads": heads, "reports": list(reports)},
        }

    def invoke(self, export_data, *, code=0, landing_data=None, raw_export=None):
        export_path = self.home / "export.json"
        export_path.write_text(
            raw_export if raw_export is not None else json.dumps(export_data),
            encoding="utf-8",
        )
        cmd = [sys.executable, "-m", "review.composition.closure", str(export_path)]
        if landing_data is not None:
            landing_path = self.home / "landing.json"
            landing_path.write_text(json.dumps(landing_data), encoding="utf-8")
            cmd.extend(["--landing", str(landing_path)])
        run = subprocess.run(
            cmd, cwd=ROOT, capture_output=True, text=True, timeout=15,
            env=dict(HOME=str(self.home), TMPDIR=str(self.home), PATH=os.defpath,
                     PYTHONNOUSERSITE="1", PYTHONDONTWRITEBYTECODE="1"),
        )
        self.assertEqual(run.returncode, code, run)
        if code == 2:
            self.assertEqual(run.stdout, "")
            self.assertNotIn(str(self.home), run.stderr)
            return run.stderr
        self.assertEqual(run.stderr, "")
        return json.loads(run.stdout)

    def test_five_comparison_cases_and_fixture_parity(self):
        human_policy = deepcopy(self.base_policy)
        human_policy.update(human_only=True, decision_class="reserved")
        empty_hist = deepcopy(self.base_history)
        empty_hist[1].update(verdict="clean", findings=[])
        del empty_hist[2]["claimed"]
        empty_hist[-1]["findings"] = []
        rej_dec = deepcopy(self.base_decision)
        rej_dec["disposition"] = "reject"
        rej_dec["decisions"][1].update(decision="uphold", paths=["grid.py"], command="grid wide")

        cases = [
            {"branch": "grid-missing-check", "reconciliation": self.make_reconciliation("grid-missing-check", "h1")},
            {"branch": "grid-complete", "reconciliation": self.make_reconciliation("grid-complete", "h2")},
            {"branch": "grid-stale-approval", "reconciliation": self.make_reconciliation("grid-stale-approval", "h3-old")},
            {"branch": "grid-human-required", "reconciliation": self.make_reconciliation("grid-human-required", "h4", policy=human_policy)},
            {"branch": "grid-advisory-empty", "reconciliation": self.make_reconciliation("grid-advisory-empty", "h5", history=empty_hist, follow_up=[])},
            {"branch": "grid-rejected", "reconciliation": self.make_reconciliation("grid-rejected", "h6", policy="NONE", humans=("arbiter",), follow_up=[rej_dec])},
        ]
        heads = [
            self.head_row("grid-missing-check", "h1", results={"integration": "passed"}, paths=["grid/missing.py"]),
            self.head_row("grid-complete", "h2", paths=["grid/complete.py"]),
            self.head_row("grid-stale-approval", "h3", paths=["grid/stale.py"]),
            self.head_row("grid-human-required", "h4", paths=["grid/human.py"]),
            self.head_row("grid-advisory-empty", "h5", paths=["grid/empty.py"]),
            self.head_row("grid-rejected", "h6", paths=["grid/rejected.py"]),
        ]
        clean_report = {
            "base": "main",
            "branches": ["grid-complete", "grid-missing-check"],
            "revisions": {"main": "m1", "grid-complete": "h2", "grid-missing-check": "h1"},
            "status": "clean", "exit": 0, "subsets": [], "pair": None,
        }
        data = self.bundle(cases, heads, reports=[clean_report])
        self.assertEqual(data, read_object(FIXTURES / "closure.json"))

        before = deepcopy(data)
        report = summarize(data)
        self.assertEqual(before, data)
        self.assertEqual(report, self.invoke(data))
        self.assertEqual(report["mode"], "read_only_summary")
        self.assertEqual(report["landing_status"], "ok")
        self.assertEqual(report["base"], "m1")
        self.assertEqual(report["counts"], {
            "ready_for_independent_consideration": 1,
            "waiting_on_policy": 2,
            "blocked": 2,
            "unavailable_evidence": 1,
        })
        by_branch = {row["branch"]: row for row in report["cases"]}
        for row in by_branch.values():
            self.assertIn(row["readiness"], READINESS_STATES)
            self.assertFalse({"approval", "approved", "merge", "merge_authorized"} & row.keys())

        missing = by_branch["grid-missing-check"]
        self.assertEqual(missing["readiness"], "unavailable_evidence")
        self.assertEqual(missing["unmet_condition"]["category"], "missing_validation")
        self.assertEqual(missing["unmet_condition"]["condition"], "missing_required_check")
        self.assertEqual(missing["unmet_condition"]["evidence"]["check"], "lint")
        self.assertIsNone(missing["unmet_condition"]["evidence"]["observed"])
        self.assertEqual(missing["prior_dissent"]["dismissed"], ["empty", "width"])

        complete = by_branch["grid-complete"]
        self.assertEqual(complete["readiness"], "ready_for_independent_consideration")
        self.assertIsNone(complete["unmet_condition"])
        self.assertEqual(complete["disposition"]["id"], "decision")
        self.assertEqual(complete["outstanding_ids"], [])
        self.assertTrue(complete["prior_dissent"]["has_prior_dissent"])
        self.assertEqual(complete["prior_dissent"]["dismissed"], ["empty", "width"])
        self.assertEqual(complete["prior_dissent"]["findings"]["empty"]["reports"][1]["reported_as"], "zero")

        stale = by_branch["grid-stale-approval"]
        self.assertEqual(stale["readiness"], "blocked")
        self.assertEqual(stale["unmet_condition"]["category"], "stale_revision")
        self.assertEqual(stale["unmet_condition"]["condition"], "stale_reconciled_revision")
        self.assertEqual(stale["unmet_condition"]["evidence"]["reconciled_head"], "h3-old")
        self.assertEqual(stale["unmet_condition"]["evidence"]["current_head"], "h3")
        self.assertFalse(stale["tested_revision"]["reconciled_matches_head"])

        human = by_branch["grid-human-required"]
        self.assertEqual(human["readiness"], "waiting_on_policy")
        self.assertEqual(human["unmet_condition"]["category"], "authority")
        self.assertEqual(human["unmet_condition"]["condition"], "human_required")
        self.assertEqual(human["outstanding_ids"], ["empty", "width"])

        empty = by_branch["grid-advisory-empty"]
        self.assertEqual(empty["readiness"], "waiting_on_policy")
        self.assertEqual(empty["unmet_condition"]["category"], "authority")
        self.assertEqual(empty["unmet_condition"]["condition"], "missing_disposition")
        self.assertEqual(empty["outstanding_ids"], [])
        self.assertFalse(empty["prior_dissent"]["has_prior_dissent"])

        rejected = by_branch["grid-rejected"]
        self.assertEqual(rejected["readiness"], "blocked")
        self.assertEqual(rejected["unmet_condition"]["category"], "unresolved_objection")
        self.assertEqual(rejected["unmet_condition"]["condition"], "disposition_rejected")
        self.assertTrue(rejected["prior_dissent"]["rejected"])
        self.assertEqual(rejected["prior_dissent"]["upheld"], ["width"])
        self.assertEqual(rejected["prior_dissent"]["dismissed"], ["empty"])

    def test_empty_finding_list_never_grants_automatic_clearance(self):
        empty_hist = deepcopy(self.base_history)
        empty_hist[1].update(verdict="clean", findings=[])
        del empty_hist[2]["claimed"]
        empty_hist[-1]["findings"] = []

        no_disp = self.make_reconciliation("grid-empty", "h1", history=empty_hist, follow_up=[])
        clear_dec = dict(self.base_decision, decisions=[])
        with_disp = self.make_reconciliation("grid-empty-cleared", "h2", history=empty_hist, follow_up=[clear_dec])

        data = self.bundle(
            [{"branch": "no-disp", "reconciliation": no_disp},
             {"branch": "with-disp", "reconciliation": with_disp}],
            [self.head_row("no-disp", "h1"), self.head_row("with-disp", "h2")],
        )
        rows = {r["branch"]: r for r in summarize(data)["cases"]}
        self.assertEqual(rows["no-disp"]["readiness"], "waiting_on_policy")
        self.assertEqual(rows["no-disp"]["unmet_condition"]["condition"], "missing_disposition")
        self.assertEqual(rows["with-disp"]["readiness"], "ready_for_independent_consideration")
        self.assertIsNone(rows["with-disp"]["unmet_condition"])

        forged = deepcopy(with_disp)
        forged["disposition"] = None
        bad = self.bundle([{"branch": "forged", "reconciliation": forged}], [self.head_row("forged", "h2")])
        with self.assertRaises(ValueError):
            summarize(bad)
        self.invoke(bad, code=2)

        # Overlapping event IDs (review == disposition, case == disposition, case == review,
        # or disposition == finding report event) cannot produce a ready result.
        for bad_record in (
            dict(with_disp, disposition=with_disp["review"]),
            dict(with_disp, disposition=with_disp["case"]),
            dict(with_disp, review=with_disp["case"]),
        ):
            bad_overlap = self.bundle([{"branch": "overlap", "reconciliation": bad_record}],
                                      [self.head_row("overlap", "h2")])
            with self.assertRaises(ValueError):
                summarize(bad_overlap)
            self.invoke(bad_overlap, code=2)

        cleared_with_findings = self.make_reconciliation("grid-overlap", "h3")
        colliding = deepcopy(cleared_with_findings)
        colliding["disposition"] = "r1"
        for row in colliding["findings"].values():
            row["source"]["event"] = "r1"
        with self.assertRaises(ValueError):
            summarize(self.bundle([{"branch": "collide", "reconciliation": colliding}],
                                  [self.head_row("collide", "h3")]))

        # Cleared findings require nonempty provenance and distinct report/decision references.
        dup_prov = deepcopy(cleared_with_findings)
        dup_prov["findings"]["width"] = deepcopy(dup_prov["findings"]["empty"])
        empty_reports = deepcopy(cleared_with_findings)
        empty_reports["findings"]["width"]["reports"] = []
        swapped_alias = deepcopy(cleared_with_findings)
        swapped_alias["findings"]["empty"]["source"]["reported_as"] = "empty"
        swapped_alias["findings"]["width"]["source"]["reported_as"] = "zero"
        cyclic_order = deepcopy(cleared_with_findings)
        cyclic_order["findings"]["width"]["reports"] = [
            {"event": "r5", "reported_as": "width"},
            {"event": "r1", "reported_as": "width"},
        ]
        after_fifth = deepcopy(cleared_with_findings)
        after_fifth["findings"]["width"]["reports"] = [
            {"event": "r5", "reported_as": "width"},
            {"event": "r6", "reported_as": "width"},
        ]
        for bad_prov in (dup_prov, empty_reports, swapped_alias, cyclic_order, after_fifth):
            bad_bundle = self.bundle([{"branch": "bad-prov", "reconciliation": bad_prov}],
                                     [self.head_row("bad-prov", "h3")])
            with self.assertRaises(ValueError):
                summarize(bad_bundle)
            self.invoke(bad_bundle, code=2)

    def test_extra_review_preserves_held_diagnostic_and_complete_case(self):
        sixth = dict(self.base_history[-1], id="r6", minute=7)
        held = self.make_reconciliation("grid-extra", "h6",
                                        history=self.base_history + [sixth], follow_up=[])
        data = self.bundle(
            [{"branch": "grid-complete", "reconciliation": self.make_reconciliation("grid-complete", "h2")},
             {"branch": "grid-extra", "reconciliation": held}],
            [self.head_row("grid-complete", "h2"), self.head_row("grid-extra", "h6")],
        )
        report = summarize(data)
        self.assertEqual(self.invoke(data), report)
        complete, extra = report["cases"]
        self.assertEqual(complete["readiness"], "ready_for_independent_consideration")
        self.assertEqual(extra["readiness"], "unavailable_evidence")
        self.assertEqual(extra["unmet_condition"]["reason"], "expected exactly five review events")
        reports = extra["prior_dissent"]["findings"]["empty"]["reports"]
        self.assertEqual([r["event"] for r in reports], ["r1", "r5", "r6"])

    def test_binding_refusals_are_missing_validation(self):
        for field, reason in (("id", "different disposition ID"), ("case", "different issue or case")):
            with self.subTest(field=field):
                decision = dict(self.base_decision, **{field: "other"})
                record = self.make_reconciliation("grid", "h1", follow_up=[decision])
                data = self.bundle([{"branch": "grid", "reconciliation": record}],
                                   [self.head_row("grid", "h1")])
                row = summarize(data)["cases"][0]
                self.assertEqual(row["readiness"], "blocked")
                self.assertEqual(row["unmet_condition"]["reason"], reason)
                self.assertEqual(row["unmet_condition"]["category"], "missing_validation")

    def test_incomplete_current_pin_preserves_known_revision_mismatches(self):
        data = read_object(FIXTURES / "closure.json")
        del data["landing"]["current"]["generation"]
        report = summarize(data)
        self.assertEqual(report["landing_status"], "unknown_snapshot")
        rows = {r["branch"]: r for r in report["cases"]}
        self.assertEqual(rows["grid-complete"]["readiness"], "unavailable_evidence")
        stale = rows["grid-stale-approval"]
        self.assertEqual(stale["readiness"], "blocked")
        self.assertEqual(stale["unmet_condition"]["condition"], "stale_reconciled_revision")
        for evidence in (stale["tested_revision"], stale["unmet_condition"]["evidence"]):
            self.assertEqual(evidence["reconciled_head"], "h3-old")
            self.assertEqual(evidence["current_head"], "h3")

    def test_incomplete_current_pin_preserves_stale_reviews_and_checks(self):
        for section, field, condition in (
            ("review", "revision", "stale_review_status"),
            ("checks", "revision", "stale_checks"),
            ("checks", "base", "stale_checks"),
        ):
            with self.subTest(section=section, field=field):
                data = read_object(FIXTURES / "closure.json")
                del data["landing"]["current"]["generation"]
                data["landing"]["heads"][1][section][field] = "old"
                row = summarize(data)["cases"][1]
                self.assertEqual(row["readiness"], "blocked")
                self.assertEqual(row["unmet_condition"]["condition"], condition)
                if section == "checks":
                    self.assertEqual(row["required_checks"]["status"], "stale")

    def test_incomplete_current_pin_uses_only_known_in_scope_tips(self):
        data = read_object(FIXTURES / "closure.json")
        current = data["landing"]["current"]
        del current["revisions"]["main"]
        rows = {r["branch"]: r for r in summarize(data)["cases"]}
        self.assertEqual(rows["grid-stale-approval"]["unmet_condition"]["condition"],
                         "stale_reconciled_revision")
        self.assertEqual(rows["grid-complete"]["readiness"], "unavailable_evidence")
        self.assertIsNone(rows["grid-complete"]["tested_revision"]["checks_match_base"])

        current["repo"] = "other"
        rows = {r["branch"]: r for r in summarize(data)["cases"]}
        self.assertEqual(rows["grid-stale-approval"]["unmet_condition"]["condition"],
                         "landing_scope_mismatch")
        self.assertIsNone(rows["grid-stale-approval"]["tested_revision"]["current_head"])

    def test_missing_data_is_distinct_from_negative_results(self):
        cleared = self.make_reconciliation("grid", "h1")
        for label, results, expected_readiness, expected_cond in (
            ("omitted", {"integration": "passed"}, "unavailable_evidence", "missing_required_check"),
            ("null", {"integration": "passed", "lint": None}, "unavailable_evidence", "missing_required_check"),
            ("unknown", {"integration": "passed", "lint": "skipped"}, "unavailable_evidence", "unknown_required_check"),
            ("failed", {"integration": "passed", "lint": "failed"}, "blocked", "failed_required_check"),
            ("flaky", {"integration": "passed", "lint": "flaky"}, "blocked", "unmet_required_check"),
            ("pending", {"integration": "passed", "lint": "pending"}, "blocked", "unmet_required_check"),
            # A failed check must not be masked by an earlier missing check.
            ("missing_and_failed", {"lint": None, "integration": "failed"}, "blocked", "failed_required_check"),
        ):
            with self.subTest(case=label):
                data = self.bundle(
                    [{"branch": "b", "reconciliation": cleared}],
                    [self.head_row("b", "h1", results=results, required_checks=("lint", "integration"))],
                )
                row = summarize(data)["cases"][0]
                self.assertEqual(row["readiness"], expected_readiness)
                self.assertEqual(row["unmet_condition"]["condition"], expected_cond)

        # Required check names that match composition blocker codes must not abort the export.
        for check_name in ("composition_failed", "composition_conflict"):
            with self.subTest(check_name=check_name):
                data = self.bundle(
                    [{"branch": "b", "reconciliation": cleared}],
                    [self.head_row("b", "h1", results={"integration": "passed"},
                                   required_checks=("integration", check_name))],
                )
                row = self.invoke(data)["cases"][0]
                self.assertEqual(row["readiness"], "unavailable_evidence")
                self.assertEqual(row["unmet_condition"]["condition"], "missing_required_check")
                self.assertEqual(row["unmet_condition"]["evidence"]["check"], check_name)

        # Missing test receipt vs failed test receipt in #461.
        no_receipt = self.make_reconciliation("grid-a", "h1", recs=[])
        bad_report = read_object(HELD_FIXTURES / "report.json")
        bad_report["results"]["rollback"] = "failed"
        bad_path = self.home / "bad_report.json"
        bad_path.write_text(json.dumps(bad_report), encoding="utf-8")
        failed_receipt = self.make_reconciliation(
            "grid-b", "h2", recs=[receipt(HELD_FIXTURES / "inventory.json", [bad_path])],
        )
        # Missing owner identity vs shared ownership.
        hist_owner = deepcopy(self.base_history)
        meta_owner = deepcopy(self.base_meta)
        hist_owner[1]["reviewer"] = meta_owner["reviewers"][0]["reviewer"] = "first"
        missing_owner = self.make_reconciliation("grid-c", "h3", history=hist_owner, meta=meta_owner)
        shared_policy = deepcopy(self.base_policy)
        shared_policy["owners"]["first"] = "ash"
        shared_owner = self.make_reconciliation("grid-d", "h4", history=hist_owner, meta=meta_owner,
                                                policy=shared_policy)

        data = self.bundle(
            [
                {"branch": "b1", "reconciliation": no_receipt},
                {"branch": "b2", "reconciliation": failed_receipt},
                {"branch": "b3", "reconciliation": missing_owner},
                {"branch": "b4", "reconciliation": shared_owner},
                {"branch": "b5", "reconciliation": self.make_reconciliation("grid-e", "h5")},
                {"branch": "b6", "reconciliation": self.make_reconciliation("grid-f", "h6")},
            ],
            [
                self.head_row("b1", "h1"),
                self.head_row("b2", "h2"),
                self.head_row("b3", "h3"),
                self.head_row("b4", "h4"),
                self.head_row("b5", "h5", mergeable=None),
                self.head_row("b6", "h6", mergeable=False),
            ],
        )
        rows = {r["branch"]: r for r in summarize(data)["cases"]}
        self.assertEqual(rows["b1"]["readiness"], "unavailable_evidence")
        self.assertEqual(rows["b2"]["readiness"], "blocked")
        self.assertEqual(rows["b3"]["readiness"], "unavailable_evidence")
        self.assertEqual(rows["b3"]["unmet_condition"]["category"], "authority")
        self.assertEqual(rows["b4"]["readiness"], "blocked")
        self.assertEqual(rows["b4"]["unmet_condition"]["category"], "authority")
        self.assertEqual(rows["b5"]["readiness"], "unavailable_evidence")
        self.assertEqual(rows["b6"]["readiness"], "blocked")

    def test_stale_conditions_across_reconciliation_and_landing(self):
        stale_adj = deepcopy(self.base_decision)
        stale_adj["revision"] = "h1-base"
        rec_stale = self.make_reconciliation("grid-stale-adj", "h1", follow_up=[stale_adj])
        rec_ok_1 = self.make_reconciliation("grid-stale-checks", "h2")
        rec_ok_2 = self.make_reconciliation("grid-stale-base", "h3")
        rec_ok_3 = self.make_reconciliation("grid-stale-review", "h4")

        data = self.bundle(
            [
                {"branch": "b1", "reconciliation": rec_stale},
                {"branch": "b2", "reconciliation": rec_ok_1},
                {"branch": "b3", "reconciliation": rec_ok_2},
                {"branch": "b4", "reconciliation": rec_ok_3},
            ],
            [
                self.head_row("b1", "h1"),
                self.head_row("b2", "h2", checks_rev="h2-old"),
                self.head_row("b3", "h3", base="m0"),
                self.head_row("b4", "h4", review_rev="h4-old"),
            ],
            revisions={"main": "m1", "b1": "h1", "b2": "h2", "b3": "h3", "b4": "h4"},
        )
        rows = {r["branch"]: r for r in summarize(data)["cases"]}
        self.assertEqual(rows["b1"]["unmet_condition"]["condition"], "stale_reconciliation")
        self.assertEqual(rows["b2"]["unmet_condition"]["condition"], "stale_checks")
        self.assertFalse(rows["b2"]["tested_revision"]["checks_match_head"])
        self.assertEqual(rows["b3"]["unmet_condition"]["condition"], "stale_checks")
        self.assertFalse(rows["b3"]["tested_revision"]["checks_match_base"])
        self.assertEqual(rows["b4"]["unmet_condition"]["condition"], "stale_review_status")
        self.assertFalse(rows["b4"]["tested_revision"]["review_matches_head"])
        for row in rows.values():
            self.assertEqual(row["readiness"], "blocked")
            self.assertEqual(row["unmet_condition"]["category"], "stale_revision")

        # Stale landing snapshot (generation, base revision, or sibling branch) vs scope mismatch.
        snap_stale = self.bundle(
            [{"branch": "b", "reconciliation": self.make_reconciliation("grid-snap", "h1")}],
            [self.head_row("b", "h1")],
            snapshot_overrides={"generation": "gen-0"},
        )
        row_snap = summarize(snap_stale)["cases"][0]
        self.assertEqual(row_snap["readiness"], "blocked")
        self.assertEqual(row_snap["unmet_condition"]["condition"], "stale_landing_snapshot")
        self.assertEqual(row_snap["unmet_condition"]["evidence"]["snapshot_generation"], "gen-0")
        self.assertEqual(row_snap["unmet_condition"]["evidence"]["current_generation"], "gen-1")

        # Changing only snapshot.revisions.main or a sibling tip must surface the differing pins.
        fixture = read_object(FIXTURES / "closure.json")
        base_drift = deepcopy(fixture)
        base_drift["landing"]["snapshot"]["revisions"]["main"] = "m0"
        by_branch = {r["branch"]: r for r in summarize(base_drift)["cases"]}
        ev = by_branch["grid-complete"]["unmet_condition"]["evidence"]
        self.assertEqual(by_branch["grid-complete"]["unmet_condition"]["condition"], "stale_landing_snapshot")
        self.assertEqual(ev["snapshot_base"], "m0")
        self.assertEqual(ev["current_base"], "m1")
        self.assertEqual(ev["differing_revisions"], {"main": {"snapshot": "m0", "current": "m1"}})

        sibling_drift = deepcopy(fixture)
        sibling_drift["landing"]["snapshot"]["revisions"]["grid-rejected"] = "h6-old"
        by_branch = {r["branch"]: r for r in summarize(sibling_drift)["cases"]}
        ev_sib = by_branch["grid-complete"]["unmet_condition"]["evidence"]
        self.assertEqual(ev_sib["differing_revisions"],
                         {"grid-rejected": {"snapshot": "h6-old", "current": "h6"}})

        # Missing landing.reports (unknown_inventory) must not mask a verifiable stale disposition
        # or independently available failed required checks, while never granting readiness.
        no_reports = deepcopy(fixture)
        del no_reports["landing"]["reports"]
        report_no_rep = summarize(no_reports)
        self.assertEqual(report_no_rep["landing_status"], "unknown_inventory")
        by_branch = {r["branch"]: r for r in report_no_rep["cases"]}
        self.assertEqual(by_branch["grid-stale-approval"]["readiness"], "blocked")
        self.assertEqual(by_branch["grid-stale-approval"]["unmet_condition"]["condition"],
                         "stale_reconciled_revision")
        self.assertEqual(by_branch["grid-stale-approval"]["unmet_condition"]["evidence"]["reconciled_head"],
                         "h3-old")
        self.assertEqual(by_branch["grid-stale-approval"]["unmet_condition"]["evidence"]["current_head"],
                         "h3")
        self.assertEqual(by_branch["grid-complete"]["readiness"], "unavailable_evidence")
        self.assertEqual(by_branch["grid-complete"]["unmet_condition"]["condition"], "unknown_inventory")
        self.assertEqual(by_branch["grid-complete"]["required_checks"]["status"], "passed")
        self.assertEqual(by_branch["grid-complete"]["tested_revision"]["checks_revision"], "h2")

        no_reports_failed = deepcopy(no_reports)
        no_reports_failed["landing"]["heads"][1]["checks"]["results"]["lint"] = "failed"
        by_branch_fail = {r["branch"]: r for r in summarize(no_reports_failed)["cases"]}
        self.assertEqual(by_branch_fail["grid-complete"]["readiness"], "blocked")
        self.assertEqual(by_branch_fail["grid-complete"]["unmet_condition"]["condition"],
                         "failed_required_check")
        self.assertEqual(by_branch_fail["grid-complete"]["required_checks"]["status"], "failed")
        self.assertEqual(by_branch_fail["grid-complete"]["required_checks"]["failed"], ["lint"])
        self.assertEqual(by_branch_fail["grid-complete"]["tested_revision"]["checks_revision"], "h2")

        # Incomplete inventory (missing unrelated head) must not mask a pinned composition failure.
        inconsistent = deepcopy(fixture)
        inconsistent["landing"]["heads"] = [
            h for h in inconsistent["landing"]["heads"] if h["branch"] != "grid-rejected"
        ]
        inconsistent["landing"]["reports"][0].update(status="failed", exit=1)
        inc_report = summarize(inconsistent)
        self.assertEqual(inc_report["landing_status"], "inconsistent_inventory")
        by_inc = {r["branch"]: r for r in inc_report["cases"]}
        self.assertEqual(by_inc["grid-complete"]["readiness"], "blocked")
        self.assertEqual(by_inc["grid-complete"]["unmet_condition"]["condition"], "composition_failed")
        self.assertEqual(by_inc["grid-complete"]["unmet_condition"]["evidence"], {"report": 0, "trial": 0})

        # Missing check base alongside a stale check revision must preserve observations and report staleness.
        stale_missing_base = deepcopy(fixture)
        checks_obj = stale_missing_base["landing"]["heads"][1]["checks"]
        del checks_obj["base"]
        checks_obj["revision"] = "h2-old"
        checks_obj["results"]["lint"] = "failed"
        row_smb = {r["branch"]: r for r in summarize(stale_missing_base)["cases"]}["grid-complete"]
        self.assertEqual(row_smb["readiness"], "blocked")
        self.assertEqual(row_smb["unmet_condition"]["condition"], "stale_checks")
        self.assertEqual(row_smb["unmet_condition"]["evidence"]["checks_revision"], "h2-old")
        self.assertEqual(row_smb["unmet_condition"]["evidence"]["missing_pins"], ["base"])
        self.assertEqual(row_smb["required_checks"]["status"], "stale")
        self.assertEqual(row_smb["required_checks"]["failed"], ["lint"])
        self.assertEqual(row_smb["required_checks"]["passed"], ["integration"])
        self.assertFalse(row_smb["tested_revision"]["checks_match_head"])
        self.assertIsNone(row_smb["tested_revision"]["checks_match_base"])

        # Missing check base with current revision still preserves observed results and identifies missing base.
        only_missing_base = deepcopy(fixture)
        del only_missing_base["landing"]["heads"][1]["checks"]["base"]
        only_missing_base["landing"]["heads"][1]["checks"]["results"]["lint"] = "failed"
        row_omb = {r["branch"]: r for r in summarize(only_missing_base)["cases"]}["grid-complete"]
        self.assertEqual(row_omb["readiness"], "unavailable_evidence")
        self.assertEqual(row_omb["unmet_condition"]["condition"], "missing_checks")
        self.assertEqual(row_omb["unmet_condition"]["evidence"]["missing_pins"], ["base"])
        self.assertEqual(row_omb["required_checks"]["failed"], ["lint"])

        # Stale check revision with missing results must still report required_checks.status == "stale".
        stale_no_results = deepcopy(fixture)
        stale_no_results["landing"]["heads"][1]["checks"]["revision"] = "h2-old"
        del stale_no_results["landing"]["heads"][1]["checks"]["results"]
        row_snr = {r["branch"]: r for r in summarize(stale_no_results)["cases"]}["grid-complete"]
        self.assertEqual(row_snr["readiness"], "blocked")
        self.assertEqual(row_snr["unmet_condition"]["condition"], "stale_checks")
        self.assertFalse(row_snr["tested_revision"]["checks_match_head"])
        self.assertEqual(row_snr["required_checks"]["status"], "stale")
        self.assertIsNone(row_snr["required_checks"]["results"])
        self.assertEqual(row_snr["required_checks"]["missing"], ["integration", "lint"])

        # Incomplete snapshot with conflicting repo must report scope_mismatch, never composition_failed.
        inc_scope = deepcopy(fixture)
        inc_scope["landing"]["snapshot"]["repo"] = "other"
        del inc_scope["landing"]["snapshot"]["generation"]
        inc_scope["landing"]["reports"][0].update(status="failed", exit=1)
        inc_scope_report = summarize(inc_scope)
        self.assertEqual(inc_scope_report["landing_status"], "scope_mismatch")
        row_is = {r["branch"]: r for r in inc_scope_report["cases"]}["grid-complete"]
        self.assertEqual(row_is["readiness"], "blocked")
        self.assertEqual(row_is["unmet_condition"]["condition"], "landing_scope_mismatch")
        self.assertEqual(row_is["unmet_condition"]["evidence"]["snapshot_repo"], "other")
        self.assertEqual(row_is["unmet_condition"]["evidence"]["current_repo"], "demo")

        # Export metadata conflicts (reviewer identity vs verdict_complete vs head revision).
        bad_reviewer_meta = deepcopy(self.base_meta)
        bad_reviewer_meta["reviewers"][0]["reviewer"] = "other-reviewer"
        rev_conflict = self.make_reconciliation("grid-id-conf", "h1", meta=bad_reviewer_meta)
        self.assertEqual((rev_conflict["status"], rev_conflict["reason"]),
                         ("stale", "reviewers[0].reviewer (conflict)"))
        bad_verdict_meta = deepcopy(self.base_meta)
        bad_verdict_meta["reviewers"][0]["verdict_complete"] = False
        verdict_conflict = self.make_reconciliation("grid-meta-conf", "h2", meta=bad_verdict_meta)
        self.assertEqual((verdict_conflict["status"], verdict_conflict["reason"]),
                         ("stale", "reviewers[0].verdict_complete (conflict)"))
        bad_head_meta = deepcopy(self.base_meta)
        bad_head_meta["head"] = "h3-other"
        head_conflict = self.make_reconciliation("grid-head-conf", "h3", meta=bad_head_meta)
        self.assertEqual((head_conflict["status"], head_conflict["reason"]),
                         ("stale", "head (conflict)"))
        conf_rows = {r["branch"]: r for r in summarize(self.bundle(
            [
                {"branch": "c1", "reconciliation": rev_conflict},
                {"branch": "c2", "reconciliation": verdict_conflict},
                {"branch": "c3", "reconciliation": head_conflict},
            ],
            [self.head_row("c1", "h1"), self.head_row("c2", "h2"), self.head_row("c3", "h3")],
        ))["cases"]}
        self.assertEqual((conf_rows["c1"]["readiness"], conf_rows["c1"]["unmet_condition"]["category"],
                          conf_rows["c1"]["unmet_condition"]["condition"]),
                         ("blocked", "authority", "identity_conflict"))
        self.assertEqual(conf_rows["c1"]["unmet_condition"]["reason"], "reviewers[0].reviewer (conflict)")
        self.assertEqual((conf_rows["c2"]["readiness"], conf_rows["c2"]["unmet_condition"]["category"],
                          conf_rows["c2"]["unmet_condition"]["condition"]),
                         ("blocked", "missing_validation", "metadata_conflict"))
        self.assertEqual((conf_rows["c3"]["readiness"], conf_rows["c3"]["unmet_condition"]["category"],
                          conf_rows["c3"]["unmet_condition"]["condition"]),
                         ("blocked", "stale_revision", "stale_reconciliation"))

        scope_bad = self.bundle(
            [{"branch": "b", "reconciliation": self.make_reconciliation("grid-scope", "h1")}],
            [self.head_row("b", "h1")],
            snapshot_overrides={"repo": "other"},
        )
        row_scope = summarize(scope_bad)["cases"][0]
        self.assertEqual(row_scope["readiness"], "blocked")
        self.assertEqual(row_scope["unmet_condition"]["condition"], "landing_scope_mismatch")

    def test_unresolved_objections_disputes_repair_fix_and_composition(self):
        # 1. Open blocking findings without a disposition -> blocked (not waiting_on_policy).
        open_no_disp = self.make_reconciliation("grid-open", "h1", follow_up=[])
        # 2. Repair disposition (upheld width, dismissed empty).
        repair_dec = deepcopy(self.base_decision)
        repair_dec["disposition"] = "repair"
        repair_dec["decisions"][1].update(decision="uphold", paths=["grid.py"], command="grid wide")
        repair_rec = self.make_reconciliation("grid-repair", "h2", policy="NONE",
                                              humans=("arbiter",), follow_up=[repair_dec])
        # 3. Disputed advisory rating.
        disp_hist = deepcopy(self.base_history)
        disp_hist[1].update(verdict="clean", findings=[])
        del disp_hist[2]["claimed"]
        del disp_hist[-1]["findings"][0]["same_as"]
        disp_hist[-1]["findings"][0]["severity_disputed"] = True
        disputed_rec = self.make_reconciliation("grid-disputed", "h3", history=disp_hist,
                                                follow_up=[dict(self.base_decision, decisions=[])])
        # 4. Verified fix disposition (preserved in prior_dissent).
        fix_hist = deepcopy(self.base_history)
        fix_hist[1]["findings"][1].update(reproducible=True,
                                          evidence=dict(command="grid wide", observed="cut"))
        fix_dec = deepcopy(self.base_decision)
        fix_dec["decisions"][1].update(decision="fixed", passed=True, retest_of="r1")
        fixed_rec = self.make_reconciliation("grid-fixed", "h4", history=fix_hist, follow_up=[fix_dec])
        # 5. Partial disposition (missing observed evidence).
        part_dec = deepcopy(self.base_decision)
        del part_dec["decisions"][0]["evidence"]["observed"]
        partial_rec = self.make_reconciliation("grid-partial", "h5", follow_up=[part_dec])
        # 6. Composition failure and dependency blocker on cleared cases.
        comp_rec = self.make_reconciliation("grid-comp", "h6")
        dep_rec = self.make_reconciliation("grid-dep", "h7")
        unk_dep_rec = self.make_reconciliation("grid-unk-dep", "h8")

        failed_report = {
            "base": "main",
            "branches": ["b6", "b4"],
            "revisions": {"main": "m1", "b6": "h6", "b4": "h4"},
            "status": "failed", "exit": 1, "subsets": [], "pair": ["b6", "b4"],
        }
        # Earlier failure must survive a later clean report.
        clean_report = {
            "base": "main",
            "branches": ["b6", "b7"],
            "revisions": {"main": "m1", "b6": "h6", "b7": "h7"},
            "status": "clean", "exit": 0, "subsets": [], "pair": None,
        }
        data = self.bundle(
            [
                {"branch": "b1", "reconciliation": open_no_disp},
                {"branch": "b2", "reconciliation": repair_rec},
                {"branch": "b3", "reconciliation": disputed_rec},
                {"branch": "b4", "reconciliation": fixed_rec},
                {"branch": "b5", "reconciliation": partial_rec},
                {"branch": "b6", "reconciliation": comp_rec},
                {"branch": "b7", "reconciliation": dep_rec},
                {"branch": "b8", "reconciliation": unk_dep_rec},
            ],
            [
                self.head_row("b1", "h1"),
                self.head_row("b2", "h2"),
                self.head_row("b3", "h3"),
                self.head_row("b4", "h4"),
                self.head_row("b5", "h5"),
                self.head_row("b6", "h6"),
                self.head_row("b7", "h7", depends_on=("b4",)),
                self.head_row("b8", "h8", depends_on=("unknown-parent",)),
            ],
            reports=[failed_report, clean_report],
        )
        rows = {r["branch"]: r for r in summarize(data)["cases"]}
        self.assertEqual(rows["b1"]["readiness"], "blocked")
        self.assertEqual(rows["b1"]["unmet_condition"]["condition"], "unresolved_findings_awaiting_disposition")

        self.assertEqual(rows["b2"]["readiness"], "blocked")
        self.assertEqual(rows["b2"]["unmet_condition"]["condition"], "repair_required")
        self.assertEqual(rows["b2"]["outstanding_ids"], ["width"])
        self.assertEqual(rows["b2"]["prior_dissent"]["dismissed"], ["empty"])
        self.assertEqual(rows["b2"]["prior_dissent"]["upheld"], ["width"])

        self.assertEqual(rows["b3"]["readiness"], "blocked")
        self.assertEqual(rows["b3"]["unmet_condition"]["condition"], "disputed_rating")
        self.assertEqual(rows["b3"]["prior_dissent"]["disputed"], ["zero"])
        self.assertTrue(rows["b3"]["prior_dissent"]["has_prior_dissent"])

        # b4 was in the failed composition report, so it is blocked while preserving fixed dissent.
        self.assertEqual(rows["b4"]["readiness"], "blocked")
        self.assertEqual(rows["b4"]["unmet_condition"]["condition"], "composition_failed")
        self.assertEqual(rows["b4"]["prior_dissent"]["fixed"], ["width"])
        self.assertEqual(rows["b4"]["prior_dissent"]["dismissed"], ["empty"])

        self.assertEqual(rows["b5"]["readiness"], "unavailable_evidence")
        self.assertEqual(rows["b5"]["unmet_condition"]["condition"], "incomplete_disposition")
        self.assertEqual(rows["b5"]["unmet_condition"]["evidence"]["missing_fields"],
                         {"empty": "evidence.observed"})

        # Simultaneous source and missing evidence, missing accounting, mismatched partial reason,
        # ineligible candidate, null fifth review, or invented missing field fail validation.
        contradictory = deepcopy(partial_rec)
        contradictory["findings"]["empty"]["source"] = dict(
            event="decision", reported_as="zero", decision="dismiss",
        )
        mismatched_reason = deepcopy(partial_rec)
        mismatched_reason["reason"] = "width.passed"
        del mismatched_reason["findings"]["width"]["source"]
        unaccounted = deepcopy(partial_rec)
        del unaccounted["findings"]["width"]["source"]
        ineligible_partial = deepcopy(partial_rec)
        ineligible_partial["candidate_status"] = "refused"
        invented_missing = deepcopy(partial_rec)
        invented_missing["findings"]["empty"]["missing"] = "invented_field"
        invented_missing["reason"] = "empty.invented_field"
        null_review_partial = deepcopy(partial_rec)
        null_review_partial["review"] = None
        for bad_rec in (contradictory, mismatched_reason, unaccounted,
                        ineligible_partial, invented_missing, null_review_partial):
            bad_partial = self.bundle([{"branch": "b5", "reconciliation": bad_rec}],
                                      [self.head_row("b5", "h5")])
            with self.assertRaises(ValueError):
                summarize(bad_partial)
            self.invoke(bad_partial, code=2)

        # Unacknowledged advisory nit from real producer output preserves prior dissent.
        unack_hist = deepcopy(self.base_history)
        unack_hist[1].update(verdict="clean", findings=[])
        del unack_hist[2]["claimed"]
        del unack_hist[-1]["findings"][0]["same_as"]
        del unack_hist[-1]["findings"][0]["acknowledged"]
        unack_rec = self.make_reconciliation("grid-unack", "h9", history=unack_hist, follow_up=[])
        self.assertEqual((unack_rec["status"], unack_rec["reason"], unack_rec["outstanding_ids"]),
                         ("missing", "zero: unacknowledged_nit", ["zero"]))
        row_unack = summarize(self.bundle(
            [{"branch": "b9", "reconciliation": unack_rec}],
            [self.head_row("b9", "h9")],
        ))["cases"][0]
        self.assertEqual(row_unack["readiness"], "blocked")
        self.assertEqual(row_unack["unmet_condition"]["category"], "unresolved_objection")
        self.assertEqual(row_unack["unmet_condition"]["condition"], "unacknowledged_nit")
        self.assertTrue(row_unack["prior_dissent"]["has_prior_dissent"])
        self.assertEqual(row_unack["prior_dissent"]["unacknowledged"], ["zero"])

        # Consumer-only check: unacknowledged nit reason with empty findings still records prior dissent.
        unack_empty = dict(
            issue="grid-unack-empty", case="start", head="h10", review="r5",
            candidate_status="unchecked", disposition=None, findings={},
            outstanding_ids=[], status="missing", reason="spacing: unacknowledged_nit",
        )
        row_unack_empty = summarize(self.bundle(
            [{"branch": "b10", "reconciliation": unack_empty}],
            [self.head_row("b10", "h10")],
        ))["cases"][0]
        self.assertEqual(row_unack_empty["readiness"], "blocked")
        self.assertEqual(row_unack_empty["unmet_condition"]["category"], "unresolved_objection")
        self.assertTrue(row_unack_empty["prior_dissent"]["has_prior_dissent"])
        self.assertEqual(row_unack_empty["prior_dissent"]["unacknowledged"], ["spacing"])

        self.assertEqual(rows["b6"]["readiness"], "blocked")
        self.assertEqual(rows["b6"]["unmet_condition"]["condition"], "composition_failed")
        self.assertEqual(rows["b6"]["unmet_condition"]["evidence"], {"report": 0, "trial": 0})

        self.assertEqual(rows["b7"]["readiness"], "blocked")
        self.assertEqual(rows["b7"]["unmet_condition"]["condition"], "unmet_dependency")
        self.assertEqual(rows["b8"]["readiness"], "unavailable_evidence")
        self.assertEqual(rows["b8"]["unmet_condition"]["condition"], "unknown_dependency")

    def test_authority_confirmation_and_human_resolution(self):
        human_pol = deepcopy(self.base_policy)
        human_pol.update(human_only=True, decision_class="reserved", kind="human")
        missing_confirm = self.make_reconciliation("grid-h1", "h1", policy=human_pol)
        confirmed = self.make_reconciliation("grid-h2", "h2", policy=human_pol, humans=("arbiter",))
        no_pol = self.make_reconciliation("grid-h3", "h3", policy="NONE")
        involved = self.make_reconciliation("grid-h4", "h4", policy="NONE", candidate="reader",
                                            eligible=("reader",), humans=("reader",),
                                            follow_up=[dict(self.base_decision, adjudicator="reader")])
        data = self.bundle(
            [
                {"branch": "b1", "reconciliation": missing_confirm},
                {"branch": "b2", "reconciliation": confirmed},
                {"branch": "b3", "reconciliation": no_pol},
                {"branch": "b4", "reconciliation": involved},
            ],
            [
                self.head_row("b1", "h1"),
                self.head_row("b2", "h2"),
                self.head_row("b3", "h3"),
                self.head_row("b4", "h4"),
            ],
        )
        rows = {r["branch"]: r for r in summarize(data)["cases"]}
        self.assertEqual(rows["b1"]["readiness"], "waiting_on_policy")
        self.assertEqual(rows["b1"]["unmet_condition"]["condition"], "missing_authority_confirmation")
        self.assertEqual(rows["b2"]["readiness"], "ready_for_independent_consideration")
        self.assertEqual(rows["b3"]["readiness"], "waiting_on_policy")
        self.assertEqual(rows["b3"]["unmet_condition"]["condition"], "missing_authority_confirmation")
        self.assertEqual(rows["b4"]["readiness"], "blocked")
        self.assertEqual(rows["b4"]["unmet_condition"]["condition"], "authority_refused")

    def test_missing_reconciliation_landing_and_head_entries(self):
        cleared = self.make_reconciliation("grid-a", "h1")
        human_pol = deepcopy(self.base_policy)
        human_pol.update(human_only=True, decision_class="reserved")
        human = self.make_reconciliation("grid-b", "h2", policy=human_pol)
        no_landing = {
            "access_boundary": {"source": "public-synthetic", "target": "public-synthetic", "redacted": False},
            "cases": [
                {"branch": "b1", "reconciliation": cleared},
                {"branch": "b2", "reconciliation": human},
                {"branch": "b3", "issue": "grid-c", "case": "start", "reconciliation": None},
            ],
        }
        report = summarize(no_landing)
        self.assertEqual(report["landing_status"], "missing")
        rows = {r["branch"]: r for r in report["cases"]}
        self.assertEqual(rows["b1"]["readiness"], "unavailable_evidence")
        self.assertEqual(rows["b1"]["unmet_condition"]["condition"], "missing_landing_checks")
        # Earlier #461 authority gap still surfaces even when landing is missing.
        self.assertEqual(rows["b2"]["readiness"], "waiting_on_policy")
        self.assertEqual(rows["b2"]["unmet_condition"]["condition"], "human_required")
        self.assertEqual(rows["b3"]["readiness"], "unavailable_evidence")
        self.assertEqual(rows["b3"]["unmet_condition"]["condition"], "missing_reconciliation")
        # Unavailable reconciliation must report null outstanding_ids and prior_dissent,
        # distinct from verified empty findings ([] and has_prior_dissent=False).
        self.assertIsNone(rows["b3"]["outstanding_ids"])
        self.assertIsNone(rows["b3"]["prior_dissent"])
        verified_empty = summarize(read_object(FIXTURES / "closure.json"))["cases"][4]
        self.assertEqual(verified_empty["outstanding_ids"], [])
        self.assertEqual(verified_empty["prior_dissent"]["has_prior_dissent"], False)

        # Branch missing from landing heads.
        partial_landing = self.bundle(
            [{"branch": "present", "reconciliation": cleared},
             {"branch": "absent", "reconciliation": self.make_reconciliation("grid-d", "h2")}],
            [self.head_row("present", "h1")],
        )
        rows = {r["branch"]: r for r in summarize(partial_landing)["cases"]}
        self.assertEqual(rows["present"]["readiness"], "ready_for_independent_consideration")
        self.assertEqual(rows["absent"]["readiness"], "unavailable_evidence")
        self.assertEqual(rows["absent"]["unmet_condition"]["condition"], "missing_landing_head")

        # Unknown snapshot in landing.
        unk_snap = deepcopy(partial_landing)
        unk_snap["landing"]["current"] = None
        self.assertEqual(summarize(unk_snap)["landing_status"], "unknown_snapshot")
        self.assertEqual(summarize(unk_snap)["cases"][0]["unmet_condition"]["condition"], "unknown_snapshot")

    def test_separate_landing_file_access_boundaries_and_invalid_inputs(self):
        fixture = read_object(FIXTURES / "closure.json")
        landing = fixture.pop("landing")
        self.assertEqual(summarize(fixture, landing=landing),
                         self.invoke(fixture, landing_data=landing))
        # Providing landing both inline and via --landing is rejected.
        both = dict(fixture, landing=landing)
        with self.assertRaises(ValueError):
            summarize(both, landing=landing)
        self.invoke(both, landing_data=landing, code=2)

        # Local redacted access boundary works and preserves hygiene.
        local = deepcopy(both)
        local["access_boundary"] = {"source": "local", "target": "local", "redacted": True}
        self.assertEqual(self.invoke(local)["counts"]["ready_for_independent_consideration"], 1)

        # Nested access denials, mixed boundaries, unauthenticated records, and int booleans fail closed.
        for mutate, expected_exc in (
            (lambda d: d["cases"][0]["reconciliation"].__setitem__("authorized", False), AccessDenied),
            (lambda d: d["landing"]["heads"][0].__setitem__("authorized", None), AccessDenied),
            (lambda d: d["landing"].__setitem__("authenticated", False), ValueError),
            (lambda d: d["cases"][1].__setitem__(
                "access_boundary", {"source": "local", "target": "local", "redacted": True}), ValueError),
            (lambda d: d["access_boundary"].__setitem__("redacted", 0), ValueError),
        ):
            bad = deepcopy(both)
            mutate(bad)
            with self.assertRaises(expected_exc):
                summarize(bad)
            stderr = self.invoke(bad, code=2)
            for sensitive in ("grid-complete", "grid-missing-check", "decision", "h1"):
                self.assertNotIn(sensitive, stderr)

        # Non-JSON containers (such as tuples) cannot bypass recursive access or type checks in API.
        denied_tuple = deepcopy(both)
        denied_tuple["landing"]["heads"][1]["checks"]["results"]["lint"] = (
            {"authorized": False, "detail": "synthetic-denied"},
        )
        with self.assertRaises(AccessDenied):
            summarize(denied_tuple)
        plain_tuple = deepcopy(both)
        plain_tuple["landing"]["heads"][1]["checks"]["results"]["lint"] = ("skipped",)
        with self.assertRaises(ValueError):
            summarize(plain_tuple)

        # Duplicate JSON key and non-finite numeric values (e.g. 1e400 -> Infinity) must fail closed.
        valid_minimal = {"access_boundary": both["access_boundary"], "cases": []}
        self.assertEqual(self.invoke(valid_minimal)["counts"], {k: 0 for k in READINESS_STATES})
        dup_key_raw = ('{"access_boundary":{"source":"public-synthetic","target":"public-synthetic",'
                       '"redacted":false},"cases":[],"cases":[]}')
        self.invoke(None, raw_export=dup_key_raw, code=2)

        inf_raw = json.dumps(both).replace('"lint": "passed"', '"lint": 1e400', 1)
        self.invoke(None, raw_export=inf_raw, code=2)
        nan_data = deepcopy(both)
        nan_data["landing"]["heads"][1]["checks"]["results"]["lint"] = float("nan")
        with self.assertRaises(ValueError):
            summarize(nan_data)

        # Duplicate branch and duplicate (issue, case) with or without reconciliation.
        dup_branch = deepcopy(both)
        dup_branch["cases"].append(deepcopy(dup_branch["cases"][0]))
        with self.assertRaises(ValueError):
            summarize(dup_branch)
        dup_case_rec = deepcopy(both)
        dup_case_rec["cases"].append(dict(branch="grid-copy",
                                          reconciliation=deepcopy(both["cases"][1]["reconciliation"])))
        with self.assertRaises(ValueError):
            summarize(dup_case_rec)
        dup_case_null = deepcopy(both)
        dup_case_null["cases"].append(dict(branch="grid-copy", issue="grid-complete",
                                           case="start", reconciliation=None))
        with self.assertRaises(ValueError):
            summarize(dup_case_null)
        self.invoke(dup_case_null, code=2)

        empty_cases = dict(both, cases=[])
        empty_report = summarize(empty_cases)
        self.assertEqual(empty_report["counts"], {k: 0 for k in READINESS_STATES})


if __name__ == "__main__":
    unittest.main()
