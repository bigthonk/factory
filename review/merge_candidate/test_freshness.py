"""Freshness of recorded results in disposable local histories."""

import json
import subprocess
import sys

from review.merge_candidate.test_check import CandidateFixture, FIX, PATH, PLAN, ROOT


class FreshnessTests(CandidateFixture):
    inputs = {"client.lock": b"client=1\n", "store.lock": b"store=1\n", "suite.py": b"test\n",
              "pkg/client.lock": b"client=3\n"}

    def blob(self, revision, path):
        return self.git("rev-parse", revision + ":" + path)

    def setUp(self):
        super().setUp()
        self.records = {}
        for name, lock in (("journal-zero", "client.lock"), ("journal-one", "store.lock"),
                           ("integration", "store.lock")):
            self.records[name] = dict(
                revision=self.repaired, result="passed",
                inputs={path: self.blob(self.reviewed, path) for path in (PATH, "suite.py")},
                lockfiles={lock: self.blob(self.reviewed, lock)})
        self.plan = dict(PLAN, test_inputs=self.records)

    def check(self, candidate, **options):
        return self.report(candidate, plan=self.plan, input_paths=list(self.inputs),
                           **options)["freshness"]

    def test_only_users_of_changed_lock_lose_matching_pass(self):
        (self.repo / "client.lock").write_bytes(b"client=2\n")
        candidate = self.merge(FIX)
        report = self.report(candidate, plan=self.plan, input_paths=list(self.inputs))
        evidence = report.pop("freshness")
        old = self.report(candidate)
        old.pop("freshness")
        self.assertEqual(report, old)
        self.assertEqual(report["locations"][0]["status"], "preserved")
        self.assertEqual(evidence["rerun"], ["journal-zero"])
        self.assertEqual(evidence["matching_passes"], ["integration", "journal-one"])
        row = evidence["checks"]["journal-zero"]
        self.assertEqual((row["result"], row["state"]), ("passed", "changed"))
        previous = self.blob(self.reviewed, "client.lock")
        self.assertEqual(row["changed"], [dict(
            group="lockfiles", path="client.lock", recorded=previous,
            reviewed=dict(blob=previous, mode="100644"),
            candidate=dict(blob=self.blob(candidate, "client.lock"), mode="100644"))])

    def test_matching_inputs_with_and_without_documentation_edit(self):
        identical = self.save("same tree", FIX, *self.parents)
        self.records["integration"]["revision"] = self.reviewed
        for candidate in (identical, self.clean):
            evidence = self.check(candidate)
            self.assertEqual(evidence["rerun"], [])
            self.assertEqual(evidence["matching_passes"], sorted(self.records))

    def test_exact_nested_lock_matches_then_changes_independently_of_root_lock(self):
        path = "pkg/client.lock"
        blob = self.blob(self.reviewed, path)
        self.records["journal-zero"]["lockfiles"] = {path: blob}
        matching = self.check(self.clean)
        self.assertEqual(matching["rerun"], [])
        entry = dict(blob=blob, mode="100644")
        self.assertIn(dict(group="lockfiles", path=path, recorded=blob,
                           reviewed=entry, candidate=entry),
                      matching["checks"]["journal-zero"]["matched"])
        (self.repo / path).write_bytes(b"client=4\n")
        changed = self.check(self.merge(FIX))
        self.assertEqual(changed["rerun"], ["journal-zero"])
        self.assertEqual(changed["checks"]["journal-zero"]["changed"][0]["path"], path)

    def test_wrong_recorded_lock_even_with_matching_trees(self):
        row = self.records["journal-zero"]
        row["lockfiles"]["client.lock"] = self.blob(self.reviewed, "store.lock")
        evidence = self.check(self.clean)
        self.assertEqual(evidence["rerun"], ["journal-zero"])
        change, = evidence["checks"]["journal-zero"]["changed"]
        self.assertEqual(change["reviewed"], change["candidate"])
        self.assertNotEqual(change["reviewed"]["blob"], change["recorded"])

    def test_shared_input_and_mode_changes_preserve_repair_findings(self):
        (self.repo / "suite.py").write_bytes(b"revised test\n")
        candidate = self.merge(FIX, executable=True)
        report = self.report(candidate, plan=self.plan, input_paths=list(self.inputs))
        self.assertEqual(report["locations"][0]["status"], "altered")
        self.assertEqual(report["freshness"]["rerun"], sorted(self.records))
        for row in report["freshness"]["checks"].values():
            self.assertEqual([item["path"] for item in row["changed"]], [PATH, "suite.py"])

    def test_incomplete_declarations_and_explicit_failure(self):
        legacy = self.report(self.clean)["freshness"]
        self.assertEqual(legacy["rerun"], sorted(self.records))
        self.assertEqual(legacy["matching_passes"], [])
        del self.records["integration"]
        self.records["journal-zero"]["lockfiles"] = {}
        self.records["journal-one"]["result"] = "failed"
        evidence = self.check(self.clean)
        rows = evidence["checks"]
        self.assertEqual((rows["integration"]["state"], rows["integration"]["result"]),
                         ("unknown", None))
        self.assertEqual(rows["journal-zero"]["gaps"], ["missing_lockfiles"])
        self.assertEqual(rows["journal-zero"]["state"], "unknown")
        self.assertEqual(rows["journal-one"]["state"], "matching")
        self.assertEqual(rows["journal-one"]["result"], "failed")
        self.assertEqual(evidence["matching_passes"], [])
        self.assertEqual(evidence["rerun"], sorted(rows))

    def test_missing_blobs_and_wrong_run_revision(self):
        self.records["journal-one"]["inputs"][PATH] = None
        self.records["integration"]["revision"] = self.held
        self.records["journal-zero"]["inputs"]["absent"] = self.blob(self.held, PATH)
        report = self.report(self.clean, plan=self.plan, input_paths=[*self.inputs, "absent"])
        rows = report["freshness"]["checks"]
        self.assertEqual(rows["integration"]["gaps"], ["wrong_revision"])
        self.assertIsNone(rows["journal-one"]["missing"][0]["recorded"])
        self.assertIsNone(rows["journal-zero"]["missing"][0]["reviewed"])
        self.assertTrue(all(row["state"] == "unknown" for row in rows.values()))

    def test_deleted_or_unsupported_lock_is_local_to_its_consumers(self):
        lock = self.repo / "store.lock"
        lock.unlink()
        absent = self.merge(FIX)
        lock.write_bytes(b"\0")
        binary = self.merge(FIX)
        lock.unlink()
        lock.symlink_to("client.lock")
        link = self.merge(FIX)
        for candidate in (absent, binary, link):
            evidence = self.check(candidate)
            self.assertEqual(evidence["rerun"], ["integration", "journal-one"])
            row = evidence["checks"]["integration"]
            self.assertEqual(row["state"], "unknown")
            self.assertIsNone(row["missing"][0]["candidate"])

    def test_unbound_candidate_or_missing_pin_never_matches(self):
        for candidate in (None, self.repaired):
            evidence = self.check(candidate)
            self.assertEqual(evidence["matching_passes"], [])
            self.assertEqual(evidence["rerun"], sorted(self.records))

    def test_duplicate_path_across_groups_is_invalid_but_null_blob_is_missing(self):
        record = self.records["journal-one"]
        record["lockfiles"] = {PATH: None}
        with self.assertRaises(ValueError):
            self.check(self.clean)
        del record["inputs"][PATH]
        row = self.check(self.clean)["checks"]["journal-one"]
        self.assertEqual(row["state"], "unknown")
        self.assertIsNone(row["missing"][0]["recorded"])

    def test_reject_unplanned_and_malformed_inputs(self):
        for entries in ({"notes": None}, {"../suite.py": None},
                        {"store.lock": "short"}, ["store.lock"]):
            self.records["journal-one"]["lockfiles"] = entries
            with self.assertRaises(ValueError):
                self.check(self.clean)
        del self.records["journal-one"]
        self.records["extra"] = {}
        with self.assertRaises(ValueError):
            self.check(self.clean)

    def test_cli_requires_independent_access_and_ignores_dirty_lock(self):
        plan = self.home / "plan.json"
        plan.write_text(json.dumps(self.plan), encoding="utf-8")
        lock = self.repo / "client.lock"
        lock.write_bytes(b"dirty\n")
        index = self.repo / ".git/index"
        original = index.read_bytes()
        command = [sys.executable, "-m", "review.merge_candidate.check", "--repo", str(self.repo),
                   "--held", self.held, "--reviewed", self.reviewed, "--repaired", self.repaired,
                   "--reviewed-base", self.held, "--current-base", self.base,
                   "--candidate", self.clean, "--path", PATH, str(plan)]
        denied = subprocess.run(command, cwd=ROOT, env=self.env, capture_output=True, text=True)
        self.assertEqual(denied.returncode, 2)
        self.assertFalse(denied.stdout)
        self.assertNotIn("client.lock", denied.stderr)
        for path in self.inputs:
            command.extend(["--input-path", path])
        run = subprocess.run(command, cwd=ROOT, env=self.env, capture_output=True, text=True)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(json.loads(run.stdout)["freshness"]["rerun"], [])
        for value in ("client=1", "store=1", "dirty"):
            self.assertNotIn(value, run.stdout)
        self.assertEqual(self.git("for-each-ref"), "")
        self.assertEqual(index.read_bytes(), original)
        self.assertEqual(lock.read_bytes(), b"dirty\n")
