"""Exercise the real result gate with a charged, synthetic file control."""

from dataclasses import replace
import json
from unittest.mock import patch

from examples.proposal_roundtrip import roundtrip
from experiments.proposal_intake.__main__ import OFFER, POLICY, PREMISE, SOURCES
from experiments.proposal_intake.release import Access, Approval, Result, release
from workers.checkpoints.brief import ReleaseEvidence, resume
from workers.checkpoints.test_resume import ResumeFixture
from workers.checkpoints.tree import observe
from workers.leases import LEASE_MINUTES


REF = "evidence-921"


class AccessFixture(ResumeFixture):
    def setUp(self):
        super().setUp()
        self.history = []
        self.inputs = dict(offer=OFFER, premise=PREMISE, current=SOURCES, policy=POLICY,
                           executor=roundtrip.FIXTURE, history=self.history)
        self.assertEqual(roundtrip.run(**self.inputs)["status"], "measured")
        trial, = self.history
        self.assertEqual(trial.outcome, "refuted")
        approval = Approval("permit", "reader", trial.proposal, PREMISE, POLICY, REF, 20)
        result = Result("permit", REF, SOURCES, trial)
        access = Access("permit", "reader", "Quill", POLICY, SOURCES, 0, 10)
        self.assertEqual(release(result, approval=approval, current=access, now=0),
                         {"status": "released", "result_ref": REF})
        self.checks = {
            "probe": self.checks["parse"],
            "experiment": dict(kind="observation", inputs=["rules"], evidence=REF, result="fail"),
            "legacy": dict(result="fail", evidence=REF),
            "land": dict(kind="approval", result="pass", evidence=REF),
        }
        self.replace()
        self.proof = ReleaseEvidence(self.attempt, "fixture", approval, result,
                                     replace(access, observed_at=LEASE_MINUTES))

    def read_brief(self, **changes):
        args = dict(current=self.base, recipient="reader", destination="Quill",
                    grants={REF: self.proof})
        return resume(self.root, self.attempt, **dict(args, **changes))


class Recovery(AccessFixture):
    def assert_withheld(self, brief):
        self.assertEqual(brief, dict(
            current=self.base, status="assessed",
            observations={"probe": {"result": "pass", "evidence": "local-1"}},
            rerun={}, renew_approvals=["land"], renew_access=["experiment", "legacy"],
        ))
        for private in (REF, "fail", "refuted", "permit", "Loft", "rules", "private-"):
            self.assertNotIn(private, json.dumps(brief))

    def test_revoke_renew_and_restore_old_checkpoint(self):
        database = self.root / "leases.sqlite"
        snapshot = self.root / (self.old + ".json")
        before = database.read_bytes(), snapshot.read_bytes()
        policy = replace(POLICY, granted_projects=POLICY.granted_projects - {"Loft"})
        revoked = replace(self.proof, access=replace(self.proof.access, policy=policy))
        self.assertEqual(release(revoked.result, approval=revoked.approval,
                                 current=revoked.access, now=LEASE_MINUTES), {"status": "withheld"})
        self.assert_withheld(self.read_brief(grants={REF: revoked}))
        self.assert_withheld(self.read_brief(grants=None))
        self.assert_withheld(self.brief())  # CLI has no private authority reader.
        raw = self.cli("handoff")
        self.assertEqual(raw.returncode, 0)
        self.assertIsNone(json.loads(raw.stdout)["checkpoint"])
        self.assertNotIn(REF.encode(), raw.stdout + raw.stderr)

        renewed = self.read_brief()
        self.assertEqual(renewed["released"], {"experiment": REF})
        self.assertEqual(renewed["renew_approvals"], ["land"])
        self.assertEqual(renewed["rerun"], {"legacy": "inputs_unknown"})
        self.assertNotIn("fail", json.dumps(renewed))
        self.assert_withheld(self.read_brief(grants={REF: revoked}))
        self.assertEqual((database.read_bytes(), snapshot.read_bytes()), before)
        self.assertEqual(roundtrip.run(**self.inputs), {"status": "equivalent"})
        self.assertEqual(self.history, [self.proof.result.trial])

    def test_scope_freshness_and_missing_records(self):
        for changes in (dict(recipient="other"), dict(destination="other"),
                        dict(recipient=None), dict(destination=None), dict(grants={})):
            self.assert_withheld(self.read_brief(**changes))
        proof = self.proof
        for changes in (dict(attempt=self.old), dict(repository="fork"), dict(approval=None),
                        dict(result=None), dict(access=None),
                        dict(approval=replace(proof.approval, expires_at=LEASE_MINUTES)),
                        dict(approval=replace(proof.approval, result_ref="evidence-1"),
                             result=replace(proof.result, result_ref="evidence-1"))):
            self.assert_withheld(self.read_brief(grants={REF: replace(proof, **changes)}))
        for changes in (dict(observed_at=0), dict(observed_at=LEASE_MINUTES + 1),
                        dict(policy=None), dict(approval_id="other"), dict(readable=SOURCES[:2]),
                        dict(expires_at=LEASE_MINUTES)):
            access = replace(proof.access, **changes)
            self.assert_withheld(self.read_brief(grants={REF: replace(proof, access=access)}))

    def test_one_grant_never_releases_another_reference_or_raw_history(self):
        del self.checks["land"]
        self.checks["other"] = dict(self.checks["experiment"], evidence="evidence-922")
        self.publish()
        report = self.read()
        self.assertEqual(report["version"], 1)
        self.assertEqual(report["reasons"], ["requires_resume"])
        self.assertIsNone(report["checkpoint"])
        brief = self.read_brief()
        self.assertEqual(brief["released"], {"experiment": REF})
        self.assertEqual(brief["renew_access"], ["other"])
        self.assertNotIn("evidence-922", json.dumps(brief))
        self.publish()
        self.assertEqual(self.read()["version"], 2)

    def test_new_tick_during_git_fences_release_even_with_active_lease(self):
        def advance(workspace, branch):
            self.leases.advance(1)
            return observe(workspace, branch)

        with patch("workers.checkpoints.brief.observe", advance):
            with self.assertRaisesRegex(ValueError, "release tick"):
                self.read_brief()
        self.assert_withheld(self.read_brief())
        self.leases.advance(LEASE_MINUTES - 1)
        with self.assertRaises(PermissionError):
            self.read_brief()

    def test_renewed_grant_does_not_override_changed_input(self):
        self.commit("rules", "changed")
        brief = self.read_brief(current=self.git("rev-parse", "HEAD"))
        self.assertEqual(brief["rerun"]["experiment"], "input_changed")
        self.assertNotIn(REF, json.dumps(brief))
        self.assertIn("probe", brief["observations"])

    def test_reserved_citation_in_label_cannot_escape_through_renewal(self):
        self.checks["check-" + REF] = self.checks["land"]
        request = self.request()
        request["progress"]["checks"] = self.checks
        result = self.cli("save", json.dumps(request).encode())
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn(REF.encode(), result.stdout + result.stderr)

    def test_legacy_labels_are_redacted_without_losing_independent_work(self):
        # Recreate labels accepted by the previous writer on a private copy.
        path = self.root / (self.old + ".json")
        record = json.loads(path.read_text())
        progress = record["progress"]
        progress["next"] = "evidence-8"
        progress["completed"] = ["done-evidence-9"]
        progress["checks"][REF] = progress["checks"].pop("experiment")
        progress["checks"]["approve-" + REF] = progress["checks"].pop("land")
        path.write_text(json.dumps(record))
        self.assertIsNone(self.read()["checkpoint"])
        brief = self.brief()
        self.assertNotIn("evidence-", json.dumps(brief))
        self.assertEqual(brief["renew_access"], ["legacy", "<redacted>"])
        self.assertEqual(brief["renew_approvals"], ["<redacted>"])
        self.assertEqual(brief["observations"]["probe"]["evidence"], "local-1")
        self.assertNotIn("released", self.read_brief())

    def test_labelled_legacy_checkpoint_has_no_cli_verdict(self):
        self.checks = {"old": dict(result="pass", evidence="evidence-8")}
        self.publish()
        brief = self.brief()
        self.assertEqual(brief, dict(
            status="assessed", current=self.base, observations={}, rerun={},
            renew_approvals=[], renew_access=["old"],
        ))
        for hidden in ("evidence-8", "pass", "fail"):
            self.assertNotIn(hidden, json.dumps(brief))

    def test_missing_clock_rejects_before_reading_release_tick(self):
        with self.leases._transaction() as db:
            db.execute("DELETE FROM clock")
        result = self.cli("resume", options=("--current", self.base))
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, b"")
        self.assertEqual(result.stderr, b"Checkpoint unavailable or request rejected.\n")
