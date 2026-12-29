"""Offline upgrade guidance over real candidate-report rows for synthetic builds."""
from copy import deepcopy
import json
import os
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from metrics.release_coverage import upgrade
from metrics.release_coverage.candidate_demo import ACCESS, REVISION, digest, scenario
from metrics.release_coverage.upgrade_demo import (
    ARM, BUILDS, MAC, SCOPE, WORKFLOWS, X86, build, candidates, demo, receipts, request)


def cite(item):
    return item["role"], item["build"], item["capability"], item["state"], item["reasons"]


def gap(item):
    return item["role"], item["build"], item["capability"], item["reasons"]


def role(row, name):
    return row[name]["build"], row[name]["state"]


def needs(name):
    return dict(WORKFLOWS)[name]


class UpgradeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        home = TemporaryDirectory()
        cls.addClassCleanup(home.cleanup)
        env = patch.dict(os.environ, HOME=home.name, TMPDIR=home.name, PYTHONNOUSERSITE="1")
        env.start()
        cls.addClassCleanup(env.stop)
        cls.inputs = scenario()
        cls.retained = candidates(cls.inputs)
        cls.demo = demo()

    def setUp(self):
        self.inputs = deepcopy(type(self).inputs)
        self.builds = deepcopy(self.retained)
        self.release, self.rebuild, self.source = self.builds

    def rows(self, asked, held, builds=None):
        builds = self.builds if builds is None else builds
        return upgrade.report(asked, builds, held, access=ACCESS)

    def one(self, selected, running, builds=None, platform=X86):
        return self.rows(request(platform), receipts(platform, selected, running), builds)

    def test_same_version_builds_split_one_installation_by_workflow(self):
        self.assertEqual(len({b["spec"]["tag"] for b in self.builds}), 1)
        self.assertEqual(len({b["releases"][0]["assets"][0]["sha256"] for b in self.builds}), 3)
        read, restore = self.demo["same_version"]
        self.assertEqual((read["status"], read["reason"]),
                         ("verified_usable", "running_selected_build"))
        self.assertEqual(read["alternatives"], [])
        self.assertEqual((restore["status"], restore["reason"]),
                         ("needs_different_build", "selected_build_negative"))
        deciding, = restore["deciding"]
        self.assertEqual(cite(deciding), ("selected", "release", "batch-recovery", "negative",
                                          ["probe_failed"]))
        self.assertEqual(deciding["checks"], [dict(required_index=0, job_id=15, run_attempt=2,
                                                   status="failed", reason="probe_failed",
                                                   gaps=[])])
        self.assertEqual(restore["missing_checks"], [])
        option, = restore["alternatives"]
        self.assertEqual((option["build"], option["regresses"]), ("rebuild", []))
        self.assertEqual([cite(i) for i in option["evidence"]],
                         [("alternative", "rebuild", name, "verified", [])
                          for name in ("lookup", "batch-recovery")])

    def test_stale_running_image_needs_reconnect_only_for_the_affected_workflow(self):
        read, restore = self.demo["stale_image"]
        self.assertEqual((read["status"], read["reason"]),
                         ("verified_usable", "running_other_verified_build"))
        self.assertEqual([cite(i)[:4] for i in read["deciding"]],
                         [("selected", "rebuild", "lookup", "verified"),
                          ("running", "release", "lookup", "verified")])
        self.assertEqual((restore["status"], restore["reason"]),
                         ("needs_reconnect", "running_image_negative"))
        self.assertEqual(role(restore, "selected"), ("rebuild", "verified"))
        self.assertEqual(role(restore, "running"), ("release", "negative"))
        self.assertEqual([cite(i) for i in restore["deciding"]],
                         [("selected", "rebuild", "lookup", "verified", []),
                          ("selected", "rebuild", "batch-recovery", "verified", []),
                          ("running", "release", "batch-recovery", "negative",
                           ["probe_failed"])])
        self.assertEqual(restore["missing_checks"] + restore["alternatives"], [])
        self.assertEqual(restore["regresses"], [])

    def test_reconnect_names_the_running_workflows_the_selection_would_lose(self):
        common = {(X86, "lookup"): "passed"}
        live = build(self.inputs, "live", {**common, (X86, "export"): "passed",
                                           (X86, "batch-recovery"): "failed"})
        chosen = build(self.inputs, "chosen", {**common, (X86, "export"): "failed",
                                               (X86, "batch-recovery"): "passed"})
        asked = request(X86)
        asked["workflows"].append(dict(name="export-notes", platforms=[X86, ARM],
                                       requires=["export"]))
        rows = self.rows(asked, receipts(X86, "chosen", "live"), [live, chosen])
        read, restore, export, _ = rows
        self.assertEqual((read["status"], read["regresses"]), ("verified_usable", []))
        self.assertEqual((restore["status"], restore["reason"]),
                         ("needs_reconnect", "running_image_negative"))
        self.assertEqual(restore["regresses"], [dict(workflow="export-notes", state="negative",
                                                     verified_on=["running"])])
        # The workflow at stake gets its own row, and its alternative costs the other one.
        self.assertEqual((export["status"], export["regresses"]), ("needs_different_build", []))
        option, = export["alternatives"]
        self.assertEqual((option["build"], option["regresses"]),
                         ("live", [dict(workflow="restore-batch", state="negative",
                                        verified_on=["selected"])]))

    def test_unreconciled_running_image_is_missing_data_not_a_reconnect(self):
        # A different digest shows another image. It does not show what that image supports.
        held = receipts(X86, "rebuild", "release")
        held[1]["sha256"] = digest("unlisted")
        for row in self.rows(request(X86), held):
            self.assertEqual((row["status"], row["reason"]),
                             ("insufficient_evidence", "running_image_unverified"))
            self.assertEqual(role(row, "selected"), ("rebuild", "verified"))
            # The unexplained image is still cited once per required capability.
            self.assertEqual([cite(i) for i in row["deciding"]],
                             [("running", None, name, "unknown", ["candidate_missing"])
                              for name in needs(row["workflow"])])
            self.assertEqual([gap(i) for i in row["missing_checks"]],
                             [("running", None, name, ["candidate_missing"])
                              for name in needs(row["workflow"])])
        # The same holds for a reconciled image whose own probe receipt is missing.
        asked, held = request(ARM), receipts(ARM, "wide", "release")
        wide = build(self.inputs, "wide", {(ARM, "lookup"): "passed",
                                           (ARM, "batch-recovery"): "passed"})
        read, restore = self.rows(asked, held, [self.release, wide])
        self.assertEqual(read["reason"], "running_other_verified_build")
        self.assertEqual((restore["status"], restore["reason"]),
                         ("insufficient_evidence", "running_image_unverified"))
        self.assertEqual([cite(i) for i in restore["deciding"]],
                         [("running", "release", "batch-recovery", "unknown",
                           ["attempt_missing"])])

    def test_missing_target_receipt_stays_unknown_per_platform(self):
        read_arm, read_mac, restore_arm, restore_mac = self.demo["missing_target"]
        self.assertEqual(read_arm["status"], "verified_usable")
        self.assertEqual((restore_arm["status"], restore_arm["reason"]),
                         ("insufficient_evidence", "selected_build_unverified"))
        self.assertEqual([cite(i) for i in restore_arm["deciding"]],
                         [("selected", "release", "batch-recovery", "unknown",
                           ["attempt_missing"])])
        self.assertEqual(restore_arm["deciding"][0]["status"], "unresolved_provenance")
        self.assertEqual(restore_arm["alternatives"], [])
        # The Linux bytes and their verified Linux rows say nothing about macOS.
        for row in (read_mac, restore_mac):
            self.assertEqual((row["platform"], row["status"]), (MAC, "insufficient_evidence"))
            self.assertEqual([gap(i) for i in row["missing_checks"]],
                             [(role, None, name, ["candidate_missing"])
                              for role in ("selected", "running")
                              for name in needs(row["workflow"])])
        # What is known about the running image survives a missing selection.
        _, restore = self.one(None, "release")
        self.assertEqual((restore["reason"], role(restore, "running")),
                         ("selected_receipt_missing", ("release", "negative")))
        self.assertEqual([gap(i) for i in restore["missing_checks"]],
                         [("selected", None, name, ["receipt_missing"])
                          for name in ("lookup", "batch-recovery")])
        self.assertEqual([cite(i) for i in restore["selected"]["capabilities"]],
                         [("selected", None, name, "unknown", ["receipt_missing"])
                          for name in ("lookup", "batch-recovery")])
        known = restore["running"]["capabilities"]
        self.assertEqual([cite(i) for i in known],
                         [("running", "release", "lookup", "verified", []),
                          ("running", "release", "batch-recovery", "negative", ["probe_failed"])])
        self.assertEqual([(c["job_id"], c["run_attempt"], c["reason"]) for c in known[1]["checks"]],
                         [(15, 2, "probe_failed")])
        self.assertEqual(restore["selected"]["capabilities"], restore["deciding"])
        for selected, running, reason in (
                (None, "rebuild", "selected_receipt_missing"),
                (None, None, "selected_receipt_missing"),
                ("rebuild", None, "running_receipt_missing")):
            for row in self.one(selected, running):
                self.assertEqual((row["status"], row["reason"]),
                                 ("insufficient_evidence", reason))
                self.assertEqual(row["deciding"][0]["reasons"], ["receipt_missing"])
                self.assertIn(gap(row["deciding"][0]), map(gap, row["missing_checks"]))
                # Matched or not, each role names every required capability in order.
                for name in ("selected", "running"):
                    self.assertEqual([i["capability"] for i in row[name]["capabilities"]],
                                     needs(row["workflow"]))

    def test_macos_claim_needs_its_own_probe_and_asset(self):
        probes = {(MAC, "lookup"): "passed", (X86, "lookup"): "passed"}
        mac = build(self.inputs, "universal", probes)
        self.assertEqual([r["status"] for r in mac["rows"]], ["wrong_artifact", "verified"])
        asked = request(MAC, X86)
        asked["workflows"].pop()
        held = receipts(MAC, "universal", "universal") + receipts(X86, "universal", "universal")
        on_mac, on_linux = self.rows(asked, held, [mac])
        self.assertEqual(on_linux["status"], "verified_usable")
        self.assertEqual(on_mac["status"], "insufficient_evidence")
        self.assertEqual(cite(on_mac["deciding"][0]),
                         ("selected", "universal", "lookup", "unknown", ["platform_mismatch"]))
        # A Linux-only manifest with a macOS receipt for the same bytes has no macOS row.
        held = receipts(MAC, "rebuild", "rebuild", built_for=X86)
        self.assertEqual(self.rows(request(MAC), held)[0]["reason"], "selected_build_unverified")

    def test_complete_installation_cites_every_required_check(self):
        for row in self.demo["complete"]:
            self.assertEqual((row["status"], row["reason"]),
                             ("verified_usable", "running_selected_build"))
            self.assertEqual(row["missing_checks"] + row["alternatives"], [])
        _, restore = self.demo["complete"]
        self.assertEqual([cite(i)[:4] for i in restore["deciding"]],
                         [(role, "rebuild", name, "verified") for role in ("selected", "running")
                          for name in ("lookup", "batch-recovery")])
        for item in restore["deciding"]:
            self.assertEqual([(c["job_id"], c["reason"]) for c in item["checks"]],
                             [(15, "probe_passed")])

    def test_unverified_source_build_is_never_offered_or_credited(self):
        self.assertEqual([r["reasons"] for r in self.source["rows"]],
                         [["verification_missing"]] * 2)
        self.assertTrue(all(c["status"] == "verified"
                            for r in self.source["rows"] for c in r["checks"]))
        _, restore = self.one("release", "release", [self.release, self.source])
        self.assertEqual((restore["status"], restore["alternatives"]),
                         ("needs_different_build", []))
        for row in self.one("source", "source"):
            self.assertEqual((row["status"], row["reason"]),
                             ("insufficient_evidence", "selected_build_unverified"))
            self.assertEqual({i["status"] for i in row["deciding"]}, {"unresolved_provenance"})
        # Its rows contradict a measured manifest, and a measured build's rows contradict it.
        for manifest, rows in ((self.rebuild, self.source["rows"]),
                               (self.source, self.rebuild["rows"])):
            with self.assertRaises(ValueError):
                self.one("release", "release", [self.release, dict(manifest, rows=rows)])
        # So does pairing verified rows with a manifest that was later withdrawn.
        self.rebuild["releases"][0]["assets"][0]["withdrawn"] = True
        with self.assertRaises(ValueError):
            self.one("release", "release", [self.release, self.rebuild])

    def test_alternative_names_the_verified_workflows_it_would_regress(self):
        probes = {**BUILDS["release"], (X86, "export"): "passed"}
        release = build(self.inputs, "release", probes)
        narrow = build(self.inputs, "narrow", {(X86, "batch-recovery"): "passed",
                                               (X86, "lookup"): "passed",
                                               (X86, "export"): "failed"})
        asked = request(X86)
        asked["workflows"].append(dict(name="export-notes", platforms=[X86, ARM],
                                       requires=["export"]))
        # Unverified on the selection already, or never requested on this platform.
        asked["workflows"].append(dict(name="archive-notes", platforms=[X86],
                                       requires=["archive"]))
        asked["workflows"].append(dict(name="export-arm", platforms=[ARM],
                                       requires=["export"]))
        rows = self.rows(asked, receipts(X86, "release", "release"),
                         [release, narrow, self.rebuild])
        self.assertEqual([r["status"] for r in rows],
                         ["verified_usable", "needs_different_build", "verified_usable",
                          "insufficient_evidence", "insufficient_evidence",
                          "insufficient_evidence"])
        both = dict(workflow="export-notes", verified_on=["selected", "running"])
        self.assertEqual([(a["build"], a["regresses"]) for a in rows[1]["alternatives"]],
                         [("narrow", [dict(both, state="negative")]),
                          ("rebuild", [dict(both, state="unknown")])])
        # A workflow only the running image serves is still at stake.
        live = build(self.inputs, "live", {(X86, "lookup"): "passed", (X86, "export"): "passed",
                                           (X86, "batch-recovery"): "failed"})
        rows = self.rows(asked, receipts(X86, "release", "live"),
                         [self.release, live, self.rebuild])
        self.assertEqual([(r["status"], r["running"]["state"]) for r in rows[1:3]],
                         [("needs_different_build", "negative"),
                          ("insufficient_evidence", "verified")])
        option, = rows[1]["alternatives"]
        self.assertEqual((option["build"], option["regresses"]),
                         ("rebuild", [dict(workflow="export-notes", state="unknown",
                                           verified_on=["running"])]))

    def test_ci_failure_and_missing_probe_are_not_negative_results(self):
        _, _, _, _, workflows = self.inputs
        job = next(j for j in workflows[0]["jobs"] if j["job_id"] == 15)
        job["conclusion"] = "failure"
        failed = build(self.inputs, "release", BUILDS["release"])
        self.assertEqual(failed["rows"][0]["reasons"], ["required_failure"])
        for row in self.one("release", "release", [failed, self.rebuild]):
            self.assertEqual((row["status"], row["alternatives"]), ("insufficient_evidence", []))
            self.assertEqual(row["deciding"][0]["status"], "failed")
            self.assertEqual(row["deciding"][0]["state"], "unknown")
        # An unexplained newer cancellation beside the failure stays visible.
        workflows[0]["cancellations"].append(dict(
            workflows[0]["cancellations"][-1], run_attempt=3, cancelled_at="2026-01-03T00:04:00Z"))
        unexplained = build(self.inputs, "release", BUILDS["release"])
        plain = self.one("release", "release", [failed])[0]["missing_checks"][0]["checks"]
        gapped = self.one("release", "release", [unexplained])[0]["missing_checks"][0]["checks"]
        self.assertEqual([(c["reason"], c["gaps"]) for c in plain], [("required_failure", [])])
        self.assertEqual([(c["reason"], c["gaps"]) for c in gapped],
                         [("required_failure", ["cancellation_without_inventory_attempt"])])
        # A claim with no required job passed nothing on these bytes.
        for row in self.rebuild["rows"]:
            row["checks"] = []
        for row in self.one("rebuild", "rebuild"):
            self.assertEqual(row["status"], "insufficient_evidence")
            self.assertEqual(row["deciding"][0]["reasons"], ["probe_missing"])
        # A capability the manifest never claimed is missing rather than refused.
        asked = request(X86)
        asked["workflows"][0]["requires"] = ["export"]
        row = self.rows(asked, receipts(X86, "release", "release"))[0]
        self.assertEqual((row["status"], row["deciding"][0]["reasons"]),
                         ("insufficient_evidence", ["claim_missing"]))

    def test_every_candidate_summary_is_accepted_and_none_is_credited(self):
        def issue(selection, _):
            return next(c for c in selection["claims"] if c["issue"] == 3)

        def asset(releases):
            return releases[0]["assets"][0]

        variants = [
            ("missing_check", None, lambda s, w: w.update(complete=False), None),
            ("unresolved_provenance", "missing_validation",
             lambda s, w: s.update(validations=[]), None),
            ("unresolved_provenance", "landing_unknown", lambda s, w: s.update(claims=[]), None),
            ("missing_check", "requirements_unknown",
             lambda s, w: issue(s, w).update(complete=False), None),
            ("missing_check", "cancelled_job", lambda s, w: w.update(
                jobs=[j for j in w["jobs"] if j["job_id"] != 15]), None),
            ("failed", "required_failure", lambda s, w: next(
                j for j in w["jobs"] if j["job_id"] == 15).update(conclusion="failure"), None),
            # A failed job keeps its verdict even with an unexplained newer cancellation.
            ("failed", "required_failure", lambda s, w: (
                next(j for j in w["jobs"] if j["job_id"] == 15).update(conclusion="failure"),
                w["cancellations"].append(dict(w["cancellations"][-1], run_attempt=3,
                                               cancelled_at="2026-01-03T00:04:00Z"))), None),
            ("missing_check", None, lambda s, w: w["cancellations"].append(dict(
                w["cancellations"][-1], run_attempt=3, cancelled_at="2026-01-03T00:04:00Z")),
             None),
            ("unresolved_provenance", "release_missing", None, lambda r: r.clear()),
            ("unresolved_provenance", "asset_missing", None, lambda r: r[0]["assets"].clear()),
            ("unresolved_provenance", "platform_mismatch", None,
             lambda r: asset(r).update(platform=ARM)),
            ("wrong_artifact", "candidate_revision_mismatch", None,
             lambda r: (r[0].update(revision="c" * 40), asset(r).update(revision="c" * 40))),
            ("wrong_artifact", "build_revision_mismatch", None,
             lambda r: asset(r).update(revision="c" * 40)),
            ("wrong_artifact", "digest_mismatch", None,
             lambda r: asset(r).update(observed_sha256=digest("other"))),
        ]
        held = receipts(X86, "rebuild", "rebuild")
        for status, reason, change, edit in variants:
            with self.subTest(reason=reason or status):
                inputs = deepcopy(type(self).inputs)
                if change:
                    change(inputs[3], inputs[4][0])
                item = build(inputs, "rebuild", BUILDS["rebuild"], edit=edit)
                self.assertEqual({r["status"] for r in item["rows"]}, {status})
                if reason:
                    self.assertIn(reason, item["rows"][0]["reasons"])
                for row in self.rows(request(X86), held, [item]):
                    self.assertEqual(row["status"], "insufficient_evidence")
                    self.assertEqual(row["alternatives"], [])
                    self.assertTrue(row["missing_checks"])
        # A receipt for the measured digest alone does not match the published one.
        item = build(self.inputs, "rebuild", BUILDS["rebuild"],
                     edit=lambda r: asset(r).update(observed_sha256=digest("other")))
        held = [dict(h, sha256=digest("other")) for h in held]
        self.assertEqual(self.rows(request(X86), held, [item])[0]["deciding"][0]["reasons"],
                         ["candidate_missing"])

    def test_withdrawn_build_is_negative_for_every_workflow(self):
        withdrawn = build(self.inputs, "rebuild", BUILDS["rebuild"], withdrawn=True)
        for row in self.one("rebuild", "rebuild", [self.release, withdrawn]):
            self.assertEqual(row["status"], "needs_different_build")
            self.assertEqual({tuple(i["reasons"]) for i in row["deciding"]}, {("withdrawn",)})
        read, restore = self.one("rebuild", "rebuild", [self.release, withdrawn])
        self.assertEqual([a["build"] for a in read["alternatives"]], ["release"])
        self.assertEqual(restore["alternatives"], [])
        # The image still running an approved build keeps serving the unrelated workflow.
        read, restore = self.one("rebuild", "release", [self.release, withdrawn])
        self.assertEqual(role(read, "running"), ("release", "verified"))
        self.assertEqual(role(restore, "running"), ("release", "negative"))
        # Withdrawal belongs to the executable, even for a capability it never claimed.
        partial = build(self.inputs, "rebuild", {(X86, "lookup"): "passed"}, withdrawn=True)
        _, restore = self.one("rebuild", "rebuild", [partial])
        self.assertEqual(restore["status"], "needs_different_build")
        self.assertEqual(cite(restore["deciding"][1]), (
            "selected", "rebuild", "batch-recovery", "negative", ["withdrawn", "claim_missing"]))
        self.assertEqual([gap(i) for i in restore["missing_checks"]],
                         [(role, "rebuild", "batch-recovery", ["claim_missing"])
                          for role in ("selected", "running")])
        partial = build(self.inputs, "rebuild", {(X86, "lookup"): "passed"})
        self.assertEqual(self.one("rebuild", "rebuild", [partial])[1]["reason"],
                         "selected_build_unverified")

    def test_negative_result_does_not_hide_an_outstanding_check(self):
        withdrawn = build(self.inputs, "release", BUILDS["release"], withdrawn=True)
        batch = next(r for r in withdrawn["rows"]
                     if (r["capability"], r["platform"]) == ("batch-recovery", ARM))
        self.assertEqual(batch["reasons"], ["withdrawn", "attempt_missing"])
        _, restore = self.one("release", "release", [withdrawn], platform=ARM)
        self.assertEqual(restore["status"], "needs_different_build")
        self.assertEqual([cite(i)[2:] for i in restore["deciding"]],
                         [("lookup", "negative", ["withdrawn"]),
                          ("batch-recovery", "negative", ["withdrawn", "attempt_missing"])])
        self.assertEqual([gap(i) for i in restore["missing_checks"]],
                         [(role, "release", "batch-recovery", ["attempt_missing"])
                          for role in ("selected", "running")])
        for item in restore["missing_checks"]:
            self.assertEqual([c["reason"] for c in item["checks"]], ["attempt_missing"])
        # A failed probe beside a passed one is cited without inventing a gap.
        _, restore = self.demo["same_version"]
        self.assertEqual(restore["missing_checks"], [])
        # With a second required job, only the unobserved job is outstanding.
        _, _, _, selection, workflows = self.inputs
        claim = next(c for c in selection["claims"] if c["issue"] == 3)
        claim["required"].append(dict(claim["required"][0], name="second"))
        first = next(j for j in workflows[0]["jobs"] if j["job_id"] == 15)
        workflows[0]["jobs"].append(dict(first, name="second", job_id=16))
        twice = build(self.inputs, "release", BUILDS["release"])
        _, restore = self.one("release", "release", [twice])
        self.assertEqual(restore["status"], "needs_different_build")
        self.assertEqual([(c["job_id"], c["reason"]) for c in restore["deciding"][0]["checks"]],
                         [(15, "probe_failed"), (16, "attempt_missing")])
        self.assertEqual([(gap(i), [(c["job_id"], c["reason"]) for c in i["checks"]])
                          for i in restore["missing_checks"] if i["role"] == "selected"],
                         [(("selected", "release", name, ["attempt_missing"]),
                           [(16, "attempt_missing")]) for name in ("lookup", "batch-recovery")])
        # Claims of one landing share its jobs, so a one-job row cannot join two-job rows.
        mixed = dict(twice, rows=self.release["rows"][:1] + twice["rows"][1:])
        self.assertEqual((len(mixed["rows"][0]["checks"]), len(mixed["rows"][1]["checks"])), (1, 2))
        with self.assertRaises(ValueError):
            self.one("release", "release", [mixed])
        swapped = deepcopy(twice)
        swapped["rows"][0]["checks"][1]["job_id"] = 17
        with self.assertRaises(ValueError):
            self.one("release", "release", [swapped])
        # One job cannot be cancelled for one claim and failed for the next.
        fresh = deepcopy(type(self).inputs)
        fresh[4][0]["jobs"] = [j for j in fresh[4][0]["jobs"] if j["job_id"] != 15]
        cancelled = build(fresh, "rebuild", BUILDS["rebuild"])
        self.assertEqual([r["reasons"] for r in cancelled["rows"]], [["cancelled_job"]] * 2)
        self.assertEqual(self.one("rebuild", "rebuild", [cancelled])[0]["reason"],
                         "selected_build_unverified")
        first = cancelled["rows"][0]
        first.update(status="failed", reasons=["required_failure"], checks=[
            dict(first["checks"][0], status="failed", reason="required_failure")])
        with self.assertRaises(ValueError):
            self.one("rebuild", "rebuild", [cancelled])

    def test_scope_access_ambiguity_and_output(self):
        asked, held = request(X86), receipts(X86, "release", "release")
        with self.assertRaises(PermissionError):
            upgrade.report(None, None, None, access="denied")
        for item in (asked, held[0], self.release["spec"]):
            for key in ("project", "repository"):
                with patch.dict(item, {key: "other"}), self.assertRaises(ValueError):
                    self.rows(asked, held)
        # A manifest that is consistent within another project is still out of scope.
        for key in ("project", "repository"):
            foreign = deepcopy(self.release)
            foreign["spec"][key] = foreign["releases"][0][key] = "other"
            with self.subTest(foreign=key), self.assertRaises(ValueError):
                self.rows(asked, held, [foreign])
        invalid = [
            (asked, held * 2, self.builds),
            (asked, held + receipts(ARM, "release", "release"), self.builds),
            (asked, [dict(held[0], role="installed")], self.builds),
            (asked, [dict(held[0], sha256=held[0]["sha256"].upper())], self.builds),
            (asked, held, [self.release, self.release]),
            (asked, held, [self.release, dict(self.release, label="copy")]),
            (asked, held, [dict(self.release, rows=self.release["rows"][::-1])]),
            (asked, held, [dict(self.release, rows=self.release["rows"][:-1])]),
            (asked, held, [dict(self.release, rows=self.rebuild["rows"])]),
            (asked, held, [dict(self.release, extra=1)]),
            (dict(asked, workflows=asked["workflows"] * 2), held, self.builds),
            (dict(asked, workflows=[]), held, self.builds),
            (request("Linux-x86_64"), [], self.builds),
            (request(X86, X86), held, self.builds),
        ]
        for case in invalid:
            with self.subTest(case=invalid.index(case)), self.assertRaises(ValueError):
                self.rows(*case)
        # Verified rows cannot follow a manifest built from another revision.
        moved = self.rebuild["releases"][0]
        moved["revision"] = moved["assets"][0]["revision"] = "c" * 40
        with self.assertRaises(ValueError):
            self.rows(asked, held, [self.release, self.rebuild])
        # No evidence at all is a valid question with an unknown answer.
        for row in self.rows(asked, [], []):
            self.assertEqual(row["reason"], "selected_receipt_missing")
        output = json.dumps(self.demo)
        for value in [SCOPE["repository"], REVISION, "v0.2.0", "found", "restored",
                      *(a["sha256"] for b in self.builds for a in b["releases"][0]["assets"])]:
            self.assertNotIn(value, output)

    def test_rows_the_candidate_report_cannot_produce_are_refused(self):
        # One claim each, so every edit below breaks exactly one rule.
        good = build(self.inputs, "good", {(X86, "lookup"): "passed"})
        bad = build(self.inputs, "bad", {(X86, "batch-recovery"): "failed"})
        passed, failed = good["rows"][0]["checks"][0], bad["rows"][0]["checks"][0]
        self.assertEqual((passed["reason"], failed["reason"]), ("probe_passed", "probe_failed"))
        asked = request(X86)

        def report(item, **change):
            edited = dict(item, rows=[dict(item["rows"][0], **change)])
            return self.rows(asked, receipts(X86, item["label"], item["label"]), [edited])

        gaps = ["cancellation_without_inventory_attempt"]
        probe, later = ["probe_failed"], dict(failed, required_index=1)
        waiting = dict(failed, status="missing_check")

        def renamed(reason, **extra):
            return dict(status="missing_check", reasons=[reason],
                        checks=[dict(waiting, reason=reason, evidence=reason, **extra)])

        def broken(evidence):
            return dict(status="failed", reasons=["required_failure"],
                        checks=[dict(failed, reason="required_failure", evidence=evidence)])

        refused = [
            # A verified summary cannot sit on a failed, unexplained or relabelled check.
            (good, dict(status="passed")), (good, dict(extra=1)),
            (good, dict(reasons=["probe_failed"])), (good, dict(checks=[failed])),
            (good, dict(status="missing_check")), (good, dict(reasons=["landing_unknown"])),
            (good, dict(checks=[dict(passed, reason="probe_failed")])),
            (good, dict(checks=[dict(passed, reason="cancelled_job")])),
            (good, dict(checks=[dict(passed, status="missing_check")])),
            # A probe result needs an identified job without gaps.
            (good, dict(checks=[dict(passed, gaps=gaps)])),
            (bad, dict(checks=[dict(failed, gaps=gaps)])),
            (bad, dict(checks=[dict(failed, gaps=None)])),
            (bad, dict(checks=[dict(failed, job_id=None)])),
            (bad, dict(checks=[dict(failed, job_id="15")])),
            (bad, dict(checks=[dict(failed, required_index=-1)])),
            (bad, dict(checks=[dict(failed, evidence="cancelled_job")])),
            (good, dict(checks=[dict(passed, evidence="unknown")])),
            # A probe is unresolved exactly for its own reasons, and only with a build.
            (bad, dict(status="unresolved_provenance", reasons=["build_unknown"], checks=[
                dict(failed, status="unresolved_provenance", reason="build_unknown")])),
            (bad, dict(status="unresolved_provenance", reasons=["claim_mismatch"], checks=[
                dict(failed, status="unresolved_provenance", reason="claim_mismatch")])),
            (bad, dict(status="wrong_artifact", reasons=["attempt_missing"], checks=[
                dict(failed, status="wrong_artifact", reason="attempt_missing")])),
            (bad, dict(status="wrong_artifact", reasons=["mismatch"], checks=[
                dict(failed, status="wrong_artifact", reason="mismatch")])),
            (bad, dict(checks=[dict(failed, reason="required_failure", status="missing_check")],
                       reasons=["required_failure"], status="missing_check")),
            (bad, dict(checks=[dict(failed, reason="required_failure", status="wrong_artifact")],
                       reasons=["required_failure"], status="wrong_artifact")),
            (good, dict(checks=[dict(passed, reason="required_failure")])),
            # A failed job's own evidence cannot borrow another reason or carry free text.
            *((bad, broken(evidence)) for evidence in (
                "probe_passed", "withdrawn", "landing_unknown", "required_failure",
                "Failed job", None)),
            # A job's own evidence cannot borrow a probe result.
            (bad, renamed("probe_failed")), (bad, renamed("attempt_missing")),
            # Withdrawal and landing reasons never come from a check.
            (bad, renamed("withdrawn")), (bad, renamed("landing_unknown")),
            (bad, dict(renamed("cancelled_job"), checks=[dict(waiting, reason="cancelled_job")])),
            # The summary is manifest reasons, at most one landing reason, then open checks.
            (bad, dict(reasons=[])), (bad, dict(reasons=probe * 2)),
            (bad, dict(status="unresolved_provenance")),
            (bad, dict(reasons=["landing_unknown"] + probe)),
            (bad, dict(reasons=["missing_validation"] * 2 + probe)),
            (bad, dict(reasons=["missing_validation", "landing_unknown"], checks=[],
                       status="unresolved_provenance")),
            (bad, dict(reasons=["verification_missing"] + probe)),
            (bad, dict(reasons=probe * 2, checks=[failed, failed])),
            (bad, dict(reasons=probe * 2, checks=[later, failed])),
            (bad, dict(checks=[dict(failed, status="missing_check")])),
            # Only short lowercase words may reach the output as reasons or gaps.
            (bad, dict(reasons=["Probe failed"])),
            (bad, dict(checks=[dict(failed, reason="see example/site")])),
            *((bad, renamed(secret)) for secret in (digest("bad " + X86), REVISION)),
            (bad, renamed("cancelled_job", gaps=[REVISION])),
        ]
        for number, (item, change) in enumerate(refused):
            with self.subTest(case=number, change=change), self.assertRaises(ValueError):
                report(item, **change)
        # The nearest shapes the candidate report does produce are ordinary evidence.
        for change in (dict(reasons=["missing_validation"] + probe),
                       dict(reasons=probe * 2, checks=[failed, later])):
            self.assertEqual(report(bad, **change)[1]["status"], "needs_different_build")
        # A failed job with its own evidence stays unknown, as from the candidate report.
        _, restore = report(bad, **broken("failed"))
        self.assertEqual((restore["status"], restore["reason"]),
                         ("insufficient_evidence", "selected_build_unverified"))
        self.assertEqual(cite(restore["deciding"][1]), (
            "selected", "bad", "batch-recovery", "unknown", ["required_failure"]))
        _, restore = report(bad, **renamed("cancelled_job", gaps=["unmatched_cancellation"]))
        self.assertEqual(restore["reason"], "selected_build_unverified")
        self.assertEqual(restore["missing_checks"][-1]["checks"][0]["gaps"],
                         ["unmatched_cancellation"])

    def test_report_reads_inputs_without_starting_anything(self):
        asked, held = request(X86), receipts(X86, "release", "rebuild")
        before = deepcopy((asked, self.builds, held))
        with patch("subprocess.Popen", side_effect=AssertionError), \
                patch("os.system", side_effect=AssertionError), \
                patch("builtins.open", side_effect=AssertionError):
            first = self.rows(asked, held)
        self.assertEqual((asked, self.builds, held), before)
        self.assertEqual(first, self.rows(asked, held))
        self.assertEqual([r["status"] for r in first],
                         ["verified_usable", "needs_different_build"])
        self.assertEqual(role(first[1], "running"), ("rebuild", "verified"))
        self.assertEqual([a["build"] for a in first[1]["alternatives"]], ["rebuild"])


if __name__ == "__main__":
    unittest.main()
