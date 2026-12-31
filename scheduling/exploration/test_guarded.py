"""Local composition tests for repeat-guarded exploration planning."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
import json
from tempfile import TemporaryDirectory
import unittest

from experiments.repeat_guard.guard import Proposal, Trial
from scheduling.exploration.__main__ import CANDIDATE, ROUTE, fixture, observe
from scheduling.exploration.guarded import (
    ExperimentIdentity,
    ReplicationApproval,
    replay_guarded,
)
from scheduling.exploration.scheduler import Allocation, Scheduler
from scheduling.pressure.gate import Policy, Work
from scheduling.quota.planner import Pool
from scheduling.runway.replay import stamp


PROJECT, PROVIDER = ROUTE
BASE = Proposal(
    PROJECT, CANDIDATE, "duplicate-after-retry", "model-1",
    "store-1", {"report-a": "r1", "report-b": "r1"},
)


def make_candidate(key="retry-1", **fields):
    item = json.loads(CANDIDATE)
    item["request"]["id"] = key
    item["request"].update(fields)
    return json.dumps(item)


def make_proposal(key="retry-1", *, project=PROJECT, hypothesis_id="duplicate-after-retry",
                  model_version="model-1", fixture_revision="store-1",
                  evidence_revisions=None, **fields):
    revisions = ({"report-a": "r1", "report-b": "r1"}
                 if evidence_revisions is None else evidence_revisions)
    return Proposal(
        project=project,
        candidate=make_candidate(key, **fields),
        hypothesis_id=hypothesis_id,
        model_version=model_version,
        fixture_revision=fixture_revision,
        evidence_revisions=revisions,
    )


class GuardedExploration(unittest.TestCase):
    def make(self, **kwargs):
        home = TemporaryDirectory()
        self.addCleanup(home.cleanup)
        return fixture(home.name, **kwargs)

    def ready(self, short=12, weekly=30, **kwargs):
        trial = self.make(**kwargs)
        observe(trial, 296, short, weekly)
        observe(trial, 297, short, weekly)
        return trial

    def test_replay_guarded_scenarios(self):
        report = replay_guarded()
        for order in ("a_then_b", "b_then_a"):
            arm = report["opposite_orders"][order]
            self.assertEqual(arm["first"]["status"], "started")
            self.assertEqual(arm["first"]["disposition"], "new")
            self.assertEqual(arm["second_same_minute"]["status"], "review")
            self.assertEqual(arm["second_same_minute"]["disposition"], "missing_evidence")
            self.assertFalse(arm["second_same_minute"]["reserved"])
            self.assertEqual(arm["resume_first"]["status"], "started")
            self.assertEqual(arm["resume_first"]["disposition"], "resume")
            self.assertEqual(arm["second_after_measure"]["status"], "equivalent")
            self.assertEqual(arm["second_after_measure"]["disposition"], "equivalent")
            self.assertEqual(arm["unauth_replication"]["status"], "review")
            self.assertEqual(arm["unauth_replication"]["disposition"], "replication_review")
            self.assertEqual(arm["auth_replication"]["status"], "started")
            self.assertEqual(arm["auth_replication"]["disposition"], "independent_replication")
            self.assertEqual(arm["resume_replication"]["status"], "started")
            self.assertEqual(arm["resume_replication"]["disposition"], "resume")
            self.assertEqual(arm["resume_replication"]["commission_disposition"],
                             "independent_replication")
            self.assertEqual(arm["committed_tokens"], 6)
            self.assertEqual([row["outcome"] for row in arm["reservations"]],
                             ["checkpoint", "refuted", "checkpoint", "refuted"])

        two = report["two_projects"]
        self.assertEqual(two["blue_duplicate"]["status"], "equivalent")
        self.assertEqual(two["red_first"]["status"], "started")
        self.assertEqual(two["red_resume"]["status"], "started")
        self.assertEqual(two["committed_tokens"], 6)

        changed = report["interrupted_and_changed"]
        self.assertEqual(changed["predicted_wait"], 45)
        self.assertEqual(changed["priority_wait_seconds"], 45)
        self.assertTrue(changed["priority_admitted"])
        self.assertEqual(changed["during_priority"]["status"], "priority demand")
        self.assertEqual(changed["dup_while_checkpoint"]["disposition"], "missing_evidence")
        self.assertEqual(changed["resumed"]["disposition"], "resume")
        self.assertEqual(changed["dup_after_reset"]["disposition"], "equivalent")
        self.assertEqual(changed["changed_after_reset"]["status"], "started")
        self.assertEqual(changed["changed_after_reset"]["disposition"], "changed_condition")
        self.assertEqual(changed["resume_changed"]["disposition"], "resume")
        self.assertEqual(changed["committed_tokens"], 6)
        self.assertEqual(changed["paid_cents"], 0)

    def test_off_by_default_and_no_reservations(self):
        with TemporaryDirectory() as home:
            budget = {
                "version": 1,
                "grants": {"plan": {"kind": "allowance", "unit": "tokens", "amount": 24,
                                    "expires": stamp(10080), "routes": ["codex"]}},
                "routes": {"codex": {"access": "subscription", "funding": {"plan": 3}}},
            }
            pools = {"shared": Pool("tokens", 2, review_reserve=2, priority_reserve=1)}
            trial = Scheduler(
                f"{home}/trial.sqlite", json.dumps(budget), pools,
                {"codex": "shared"}, {"blue": 2}, Policy(cap=3),
            )
            observe(trial, 296)
            observe(trial, 297)
            decision = trial.plan(297, PROJECT, PROVIDER, BASE)
            self.assertEqual(decision.status, "off")
            self.assertEqual(decision.disposition, "off")
            self.assertFalse(decision.reserved)
            self.assertEqual(trial.ledger.summary()["grants"]["plan"]["committed"], 0)
            self.assertFalse(trial.active)
            self.assertFalse(trial.reservations)

    def test_unusable_identity_never_reserves_capacity(self):
        class Key(str):
            pass

        revisions = {Key(ref): rev for ref, rev in BASE.evidence_revisions.items()}
        for proposal, history in (
            (replace(BASE, evidence_revisions=revisions), []),
            (make_proposal("changed", model_version=Key("model-2")), [Trial(BASE, "refuted")]),
        ):
            with self.subTest(model=proposal.model_version):
                trial = self.ready(history={PROJECT: history})
                for _ in range(2):
                    decision = trial.plan(297, *ROUTE, proposal)
                    self.assertEqual(decision.status, "review")
                    self.assertFalse(decision.reserved)
                    self.assertIsNone(decision.identity)
                self.assertFalse(trial.jobs)
                self.assertFalse(trial.active)
                self.assertFalse(trial.active_reservations)
                self.assertEqual(trial.project_history(PROJECT), tuple(history))
                self.assertEqual(trial.ledger.summary()["grants"]["plan"]["committed"], 0)

    def test_record_trial_preserves_completed_measurement(self):
        trial = self.ready()
        for minute in (297, 298):
            self.assertTrue(trial.plan(minute, *ROUTE, BASE).reserved)
            observe(trial, minute + 1)
        history = trial.project_history(PROJECT)
        self.assertEqual(history[-1].outcome, "refuted")
        with self.assertRaisesRegex(ValueError, "conflicting outcome"):
            trial.record_trial(PROJECT, Trial(BASE, "supported"))
        self.assertEqual(trial.project_history(PROJECT), history)
        same = trial.plan(299, *ROUTE, BASE)
        self.assertEqual((same.status, same.prior_outcome), ("completed", "refuted"))
        fresh = trial.plan(299, *ROUTE, make_proposal("fresh-equivalent"))
        self.assertEqual(fresh.status, "equivalent")
        self.assertIn("refuted", fresh.reason)
        self.assertEqual(trial.ledger.summary()["grants"]["plan"]["committed"], 3)

    def test_record_trial_checks_raw_and_external_outcomes_by_request_id(self):
        trial = self.ready()
        for minute in (297, 298):
            self.assertEqual(trial.claim(minute, *ROUTE, BASE.candidate), "started")
            observe(trial, minute + 1)
        with self.subTest(source="raw"), self.assertRaisesRegex(ValueError, "conflicting outcome"):
            trial.record_trial(PROJECT, Trial(BASE, "supported"))
        trial.record_trial(PROJECT, Trial(BASE, "refuted"))

        external = make_proposal("independent")
        trial.record_trial(PROJECT, Trial(external, "supported"))
        trial.record_trial(PROJECT, Trial(external, "supported"))
        with self.assertRaisesRegex(ValueError, "conflicting outcome"):
            trial.record_trial(PROJECT, Trial(external, "refuted"))

    def test_opposite_orders_and_control_starvation(self):
        prop_a = make_proposal("prop-a", question="Does retry leave two copies?")
        prop_b = make_proposal("prop-b", question="Could a retried save duplicate?")
        rep = make_proposal("rep-1")
        approval = ReplicationApproval.for_proposal(rep)

        # Control: without the repeat guard, a duplicate consumes the tight grant
        # and starves the useful replication.
        control = self.ready(
            cap=4, grant=8,
            allocations={ROUTE: Allocation("spare-only", "plan", 2, 8, 240)},
        )
        self.assertEqual(control.claim(297, *ROUTE, prop_a.candidate), "started")
        observe(control, 298)
        self.assertEqual(control.claim(298, *ROUTE, prop_a.candidate), "started")
        observe(control, 299)
        self.assertEqual(control.claim(299, *ROUTE, prop_b.candidate), "started")
        self.assertEqual(control.claim(299, *ROUTE, rep.candidate), "allocation limit")

        # Guarded: opposite orders both block the duplicate before reserving capacity
        # and leave the allowance available for the operator-authorized replication.
        for first, second in ((prop_a, prop_b), (prop_b, prop_a)):
            with self.subTest(order=(first.candidate[:25], second.candidate[:25])):
                trial = self.ready(
                    cap=4, grant=8,
                    allocations={ROUTE: Allocation("spare-only", "plan", 2, 8, 240)},
                )
                d1 = trial.plan(297, PROJECT, PROVIDER, first)
                d2_same = trial.plan(297, PROJECT, PROVIDER, second)
                self.assertTrue(d1.reserved)
                self.assertEqual(d1.disposition, "new")
                self.assertFalse(d2_same.reserved)
                self.assertEqual(d2_same.disposition, "missing_evidence")
                observe(trial, 298)
                d1_resume = trial.plan(298, PROJECT, PROVIDER, first)
                self.assertTrue(d1_resume.reserved)
                self.assertEqual(d1_resume.disposition, "resume")
                observe(trial, 299)
                d2_after = trial.plan(299, PROJECT, PROVIDER, second)
                self.assertFalse(d2_after.reserved)
                self.assertEqual(d2_after.status, "equivalent")
                self.assertEqual(d2_after.disposition, "equivalent")
                self.assertIn("refuted", d2_after.reason)

                unauth = trial.plan(299, PROJECT, PROVIDER, rep, replication=True)
                self.assertFalse(unauth.reserved)
                self.assertEqual(unauth.disposition, "replication_review")

                auth = trial.plan(299, PROJECT, PROVIDER, rep,
                                  replication=True, approval=approval)
                self.assertTrue(auth.reserved)
                self.assertEqual(auth.disposition, "independent_replication")
                observe(trial, 300, short=12, weekly=29, reset=600)
                observe(trial, 596, short=12, weekly=29, reset=600)
                observe(trial, 597, short=12, weekly=29, reset=600)
                rep_resume = trial.plan(597, PROJECT, PROVIDER, rep,
                                        replication=True, approval=approval)
                self.assertTrue(rep_resume.reserved)
                self.assertEqual(rep_resume.disposition, "resume")
                self.assertEqual(rep_resume.commission_disposition,
                                 "independent_replication")
                observe(trial, 598, short=12, weekly=29, reset=600)
                self.assertEqual(trial.ledger.summary()["grants"]["plan"]["committed"], 6)
                self.assertEqual(len(trial.reservations), 4)

    def test_concurrent_equivalent_and_same_id_races(self):
        prop_a = make_proposal("race-a")
        prop_b = make_proposal("race-b", question="Different wording?")
        trial = self.ready(cap=4)
        with ThreadPoolExecutor(2) as pool:
            decisions = list(pool.map(
                lambda p: trial.plan(297, PROJECT, PROVIDER, p), (prop_a, prop_b),
            ))
        started = [d for d in decisions if d.reserved]
        blocked = [d for d in decisions if not d.reserved]
        self.assertEqual(len(started), 1)
        self.assertEqual(len(blocked), 1)
        self.assertEqual(blocked[0].disposition, "missing_evidence")
        self.assertEqual(len(trial.active), 1)

        same_trial = self.ready(cap=4)
        with ThreadPoolExecutor(2) as pool:
            same_decisions = list(pool.map(
                lambda _: same_trial.plan(297, PROJECT, PROVIDER, prop_a), range(2),
            ))
        self.assertEqual(sorted(d.status for d in same_decisions), ["running", "started"])
        self.assertEqual(len(same_trial.active), 1)

    def test_two_projects_isolation_and_access_boundaries(self):
        red_route = ("red", "gemini")
        allocs = {
            ROUTE: Allocation("spare-only", "plan", 1, 8, 240),
            red_route: Allocation("spare-only", "plan", 1, 8, 240),
        }
        trial = self.ready(cap=4, grant=8, allocations=allocs)
        blue_1 = make_proposal("blue-1", project="blue")
        blue_dup = make_proposal("blue-2", project="blue", question="Reworded?")
        red_1 = make_proposal("red-1", project="red")

        self.assertTrue(trial.plan(297, "blue", "codex", blue_1).reserved)
        observe(trial, 298)
        self.assertTrue(trial.plan(298, "blue", "codex", blue_1).reserved)
        observe(trial, 299)

        # Cross-project proposal is rejected before route/capacity checks.
        cross = trial.plan(299, "blue", "codex", red_1)
        self.assertFalse(cross.reserved)
        self.assertEqual(cross.status, "review")
        self.assertEqual(cross.reason, "project mismatch")

        # Blue duplicate is blocked; red runs on the same hypothesis without starvation.
        dup = trial.plan(299, "blue", "codex", blue_dup)
        self.assertFalse(dup.reserved)
        self.assertEqual(dup.disposition, "equivalent")
        red_start = trial.plan(299, "red", "gemini", red_1)
        self.assertTrue(red_start.reserved)
        self.assertEqual(red_start.disposition, "new")

        # Red cannot reuse blue's request_id or learn blue's commission disposition.
        reuse_id = make_proposal("blue-1", project="red")
        collision = trial.plan(299, "red", "gemini", reuse_id)
        self.assertFalse(collision.reserved)
        self.assertEqual(collision.status, "request changed")
        self.assertIsNone(collision.commission_disposition)

        # Cross-project approval is rejected with review (not replication_review).
        blue_rep = make_proposal("blue-rep", project="blue")
        red_approval = ReplicationApproval(
            "red", "blue-rep", blue_rep.hypothesis_id,
            blue_rep.model_version, blue_rep.fixture_revision,
            blue_rep.evidence_revisions, blue_rep.candidate,
        )
        bad_approval = trial.plan(299, "blue", "codex", blue_rep,
                                  replication=True, approval=red_approval)
        self.assertFalse(bad_approval.reserved)
        self.assertEqual(bad_approval.status, "review")
        self.assertEqual(bad_approval.disposition, "review")
        self.assertIn("approval", bad_approval.reason)

        # record_trial enforces project boundaries.
        with self.assertRaisesRegex(ValueError, "project mismatch"):
            trial.record_trial("blue", Trial(red_1, "outage"))

    def test_project_history_unavailability_is_isolated_and_fails_closed(self):
        red_route = ("red", "gemini")
        allocs = {
            ROUTE: Allocation("spare-only", "plan", 1, 8, 240),
            red_route: Allocation("spare-only", "plan", 1, 8, 240),
        }
        # Blue history is explicitly unavailable; red history is known empty.
        trial = self.ready(
            cap=4, allocations=allocs,
            history={"blue": None, "red": []},
        )
        blue_decision = trial.plan(297, "blue", "codex", make_proposal("b-1", project="blue"))
        self.assertFalse(blue_decision.reserved)
        self.assertEqual(blue_decision.disposition, "missing_evidence")
        self.assertEqual(blue_decision.reason, "history unavailable")
        self.assertIsNone(trial.project_history("blue"))

        red_decision = trial.plan(297, "red", "gemini", make_proposal("r-1", project="red"))
        self.assertTrue(red_decision.reserved)
        self.assertEqual(red_decision.disposition, "new")

        # Omitted project fails closed when an explicit history mapping is provided.
        omitted = self.ready(cap=4, allocations=allocs, history={"red": []})
        blocked = omitted.plan(297, "blue", "codex", make_proposal("b-2", project="blue"))
        self.assertFalse(blocked.reserved)
        self.assertEqual(blocked.disposition, "missing_evidence")
        self.assertEqual(blocked.reason, "history unavailable")

        # Foreign project entries are filtered on ingestion and never leak via project_history.
        foreign_trial = Trial(make_proposal("r-old", project="red"), "refuted")
        isolated = self.ready(cap=4, allocations=allocs, history={"blue": [foreign_trial]})
        self.assertEqual(isolated.project_history("blue"), ())
        admitted = isolated.plan(297, "blue", "codex", make_proposal("b-3", project="blue"))
        self.assertTrue(admitted.reserved)
        self.assertEqual(admitted.disposition, "new")

        # Malformed wrappers, subclasses, duplicate refs and nested foreign objects fail closed
        # without exposing raw entries or collapsing corrupt history to empty ().
        @dataclass(frozen=True)
        class AnnotatedTrial(Trial):
            related: Proposal

        @dataclass(frozen=True)
        class AnnotatedProposal(Proposal):
            related: Proposal

        foreign_obj = make_proposal("red-unwrapped", project="red")
        dup_refs = make_proposal("dup-refs", evidence_refs=["report-a", "report-a", "report-b"])
        annotated_trial = AnnotatedTrial(BASE, "refuted", foreign_obj)
        annotated_proposal = AnnotatedProposal(
            BASE.project, BASE.candidate, BASE.hypothesis_id, BASE.model_version,
            BASE.fixture_revision, BASE.evidence_revisions, foreign_obj,
        )
        for bad_entry in (
            foreign_obj,
            annotated_trial,
            Trial(annotated_proposal, "refuted"),
            Trial(dup_refs, "refuted"),
            Trial(replace(BASE, candidate=foreign_obj), "refuted"),
            Trial(BASE, foreign_obj),
            Trial(replace(BASE, hypothesis_id=foreign_obj), "refuted"),
            Trial(replace(BASE, model_version=foreign_obj), "refuted"),
            Trial(replace(BASE, fixture_revision=foreign_obj), "refuted"),
            Trial(replace(BASE, evidence_revisions={"report-a": foreign_obj}), "refuted"),
            Trial(replace(BASE, evidence_revisions={"extra-ref": "r1"}), "refuted"),
            Trial(replace(BASE, project=None), "refuted"),
            Trial(replace(BASE, project=""), "refuted"),
            None,
        ):
            corrupt = self.ready(cap=4, allocations=allocs, history={"blue": [bad_entry]})
            snapshot = corrupt.project_history("blue")
            self.assertIsNone(snapshot)
            denied = corrupt.plan(297, "blue", "codex", make_proposal("b-corrupt", project="blue"))
            self.assertFalse(denied.reserved)
            self.assertEqual(denied.status, "review")
            self.assertEqual(denied.disposition, "review")
            self.assertEqual(denied.reason, "invalid trial history")
            # Round-tripping the exported snapshot into a fresh scheduler fails closed.
            restored = self.ready(cap=4, allocations=allocs, history={"blue": snapshot})
            replayed = restored.plan(297, "blue", "codex", BASE)
            self.assertFalse(replayed.reserved)
            self.assertEqual(replayed.status, "review")
            self.assertEqual(replayed.disposition, "missing_evidence")
            with self.assertRaisesRegex(ValueError, "invalid project history"):
                corrupt.record_trial("blue", Trial(BASE, "outage"))

        # record_trial rejects subclasses, duplicate refs and all nested malformed fields.
        clean_trial = self.ready(cap=4, allocations=allocs)
        for bad_recorded in (
            annotated_trial,
            Trial(annotated_proposal, "refuted"),
        ):
            with self.assertRaisesRegex(ValueError, "expected a Trial"):
                clean_trial.record_trial("blue", bad_recorded)
        for bad_recorded in (
            Trial(dup_refs, "refuted"),
            Trial(replace(BASE, candidate=foreign_obj), "refuted"),
            Trial(BASE, foreign_obj),
            Trial(BASE, "bogus-outcome"),
            Trial(replace(BASE, hypothesis_id=foreign_obj), "refuted"),
            Trial(replace(BASE, model_version=foreign_obj), "refuted"),
            Trial(replace(BASE, fixture_revision=foreign_obj), "refuted"),
            Trial(replace(BASE, evidence_revisions={"report-a": foreign_obj}), "refuted"),
            Trial(replace(BASE, evidence_revisions={"extra-ref": "r1"}), "refuted"),
        ):
            with self.assertRaisesRegex(ValueError, "malformed trial entry"):
                clean_trial.record_trial("blue", bad_recorded)
        self.assertFalse(clean_trial.plan(297, "blue", "codex", annotated_proposal).reserved)

        # Incomplete evidence revisions with valid labels remain classified as missing_evidence.
        incomplete_hist = Trial(replace(BASE, evidence_revisions={"report-a": "r1"}), "refuted")
        incomplete_trial = self.ready(
            cap=4, allocations=allocs, history={"blue": [incomplete_hist]},
        )
        inc_decision = incomplete_trial.plan(297, "blue", "codex", make_proposal("b-inc"))
        self.assertFalse(inc_decision.reserved)
        self.assertEqual(inc_decision.status, "review")
        self.assertEqual(inc_decision.disposition, "missing_evidence")

        # Imported history and record_trial enforce global request-ID uniqueness across projects
        # and prevent raw claim from recommissioning externally registered requests.
        shared_hist = self.ready(
            cap=4, allocations=allocs,
            history={"blue": [Trial(BASE, "refuted")], "red": []},
        )
        red_collide = shared_hist.plan(297, "red", "gemini", make_proposal("retry-1", project="red"))
        self.assertFalse(red_collide.reserved)
        self.assertEqual(red_collide.status, "request changed")
        self.assertEqual(red_collide.disposition, "request_changed")
        self.assertIsNone(red_collide.commission_disposition)
        self.assertEqual(shared_hist.claim(297, "red", "gemini", make_candidate("retry-1")),
                         "request changed")
        self.assertEqual(shared_hist.claim(297, "blue", "codex", BASE.candidate),
                         "request changed")
        self.assertEqual(shared_hist.ledger.summary()["grants"]["plan"]["committed"], 0)

        imported_ckpt = self.ready(
            cap=4, allocations=allocs,
            history={"blue": [Trial(BASE, "checkpoint")], "red": []},
        )
        self.assertEqual(imported_ckpt.claim(297, "blue", "codex", BASE.candidate),
                         "request changed")
        self.assertEqual(imported_ckpt.ledger.summary()["grants"]["plan"]["committed"], 0)

        shared_hist.record_trial("blue", Trial(make_proposal("ext-only", project="blue"), "outage"))
        self.assertEqual(shared_hist.claim(297, "blue", "codex", make_candidate("ext-only")),
                         "request changed")
        self.assertEqual(shared_hist.ledger.summary()["grants"]["plan"]["committed"], 0)
        red_ext_collide = shared_hist.plan(
            297, "red", "gemini", make_proposal("ext-only", project="red"),
        )
        self.assertFalse(red_ext_collide.reserved)
        self.assertEqual(red_ext_collide.status, "request changed")
        self.assertIsNone(red_ext_collide.commission_disposition)
        with self.assertRaisesRegex(ValueError, "request ID already used"):
            shared_hist.record_trial("red", Trial(make_proposal("ext-only", project="red"), "outage"))
        with self.assertRaisesRegex(ValueError, "multiple projects"):
            self.make(
                allocations=allocs,
                history={
                    "blue": [Trial(BASE, "refuted")],
                    "red": [Trial(make_proposal("retry-1", project="red"), "refuted")],
                },
            )

        # Foreign record_trial collision yields the same error whether active or settled.
        active_check = self.ready(cap=4, allocations=allocs)
        self.assertTrue(active_check.plan(297, "blue", "codex", BASE).reserved)
        foreign_same_id = make_proposal("retry-1", project="red")
        with self.assertRaises(ValueError) as active_err:
            active_check.record_trial("red", Trial(foreign_same_id, "outage"))
        observe(active_check, 298)
        with self.assertRaises(ValueError) as settled_err:
            active_check.record_trial("red", Trial(foreign_same_id, "outage"))
        self.assertEqual(str(active_err.exception), "request ID already used")
        self.assertEqual(str(active_err.exception), str(settled_err.exception))

    def test_interrupted_resume_preserves_identity_and_rejects_tampering(self):
        trial = self.ready(cap=3)
        start = trial.plan(297, PROJECT, PROVIDER, BASE)
        self.assertTrue(start.reserved)
        self.assertEqual(start.disposition, "new")
        self.assertEqual(start.commission_disposition, "new")
        self.assertIn("retry-1", trial.active_reservations)
        active = trial.active_reservations["retry-1"]
        self.assertEqual(active.identity.hypothesis_id, "duplicate-after-retry")
        self.assertEqual(dict(active.identity.evidence_revisions),
                         {"report-a": "r1", "report-b": "r1"})
        self.assertEqual(active.outcome, "pending")

        # Priority arrival interrupts at 15 s into minute 297.
        arrival = 297 * 60 + 15
        self.assertEqual(trial.demand(arrival), 45)
        build = Work(PROJECT, "priority", PROVIDER, "build")
        self.assertFalse(trial.gate.poll(297, trial.host, (build,)).decisions[0].admitted)
        observe(trial, 298, priority=True, held=1)
        self.assertTrue(trial.gate.poll(298, trial.host, (build,)).decisions[0].admitted)

        # Priority demand blocks resume while still reporting resume disposition & identity.
        blocked = trial.plan(298, PROJECT, PROVIDER, BASE)
        self.assertFalse(blocked.reserved)
        self.assertEqual(blocked.status, "priority demand")
        self.assertEqual(blocked.disposition, "resume")
        self.assertEqual(blocked.commission_disposition, "new")
        self.assertEqual(blocked.prior_outcome, "checkpoint")
        self.assertEqual(blocked.identity.request_id, "retry-1")
        trial.gate.cancel(build)

        # Duplicate offered while checkpointed is held as missing_evidence, not equivalent.
        observe(trial, 299, short=11, weekly=29)
        dup = trial.plan(299, PROJECT, PROVIDER, make_proposal("retry-dup"))
        self.assertFalse(dup.reserved)
        self.assertEqual(dup.disposition, "missing_evidence")
        self.assertNotIn("refuted", dup.reason)

        # Reset and stabilize.
        observe(trial, 300, short=12, weekly=29, reset=600)
        observe(trial, 596, short=12, weekly=29, reset=600)
        observe(trial, 597, short=12, weekly=29, reset=600)

        # Tampered identity, evidence revision, candidate, or replication intent fails closed.
        for bad in (
            replace(BASE, model_version="model-2"),
            replace(BASE, fixture_revision="store-2"),
            replace(BASE, hypothesis_id="other-hypothesis"),
            replace(BASE, evidence_revisions={"report-a": "r2", "report-b": "r1"}),
            make_proposal("retry-1", question="Edited mid-flight?"),
        ):
            tampered = trial.plan(597, PROJECT, PROVIDER, bad)
            self.assertFalse(tampered.reserved)
            self.assertEqual(tampered.status, "request changed")
        missing_rev = replace(BASE, evidence_revisions={"report-a": "r1"})
        self.assertEqual(trial.plan(597, PROJECT, PROVIDER, missing_rev).disposition,
                         "missing_evidence")
        flipped_rep = trial.plan(597, PROJECT, PROVIDER, BASE, replication=True)
        self.assertFalse(flipped_rep.reserved)
        self.assertEqual(flipped_rep.status, "request changed")

        # Non-canonical JSON formatting with identical semantics resumes cleanly.
        reformatted = replace(
            BASE,
            candidate=json.dumps(json.loads(CANDIDATE), indent=4),
        )
        resumed = trial.plan(597, PROJECT, PROVIDER, reformatted)
        self.assertTrue(resumed.reserved)
        self.assertEqual(resumed.disposition, "resume")
        self.assertEqual(resumed.commission_disposition, "new")
        self.assertEqual(resumed.prior_outcome, "checkpoint")

        observe(trial, 598, short=12, weekly=29, reset=600)
        self.assertEqual(trial.ledger.summary()["grants"]["plan"]["committed"], 3)
        self.assertEqual([r.outcome for r in trial.reservations], ["checkpoint", "refuted"])
        self.assertEqual([r.disposition for r in trial.reservations], ["new", "resume"])
        self.assertEqual([r.commission_disposition for r in trial.reservations], ["new", "new"])
        self.assertEqual([dict(r.identity.evidence_revisions) for r in trial.reservations], [
            {"report-a": "r1", "report-b": "r1"},
            {"report-a": "r1", "report-b": "r1"},
        ])
        self.assertEqual(trial.history[-1]["hypothesis_id"], "duplicate-after-retry")
        self.assertEqual(trial.history[-1]["disposition"], "resume")

        # Re-offering completed request returns completed with zero debit.
        done = trial.plan(598, PROJECT, PROVIDER, BASE)
        self.assertFalse(done.reserved)
        self.assertEqual(done.status, "completed")
        self.assertEqual(done.prior_outcome, "refuted")

    def test_interrupted_resume_of_independent_replication(self):
        trial = self.ready(history={"blue": [Trial(BASE, "refuted")]})
        rep = make_proposal("rep-1")
        approval = ReplicationApproval.for_proposal(rep)

        started = trial.plan(297, PROJECT, PROVIDER, rep,
                             replication=True, approval=approval)
        self.assertTrue(started.reserved)
        self.assertEqual(started.disposition, "independent_replication")
        self.assertEqual(started.commission_disposition, "independent_replication")

        trial.demand(297 * 60 + 20)
        observe(trial, 298, priority=True, held=1)
        self.assertEqual(trial.reservations[-1].outcome, "checkpoint")
        self.assertEqual(trial.reservations[-1].commission_disposition,
                         "independent_replication")

        observe(trial, 299)
        # Missing approval on resume is rejected.
        no_approval = trial.plan(299, PROJECT, PROVIDER, rep, replication=True)
        self.assertFalse(no_approval.reserved)
        self.assertEqual(no_approval.status, "request changed")

        resumed = trial.plan(299, PROJECT, PROVIDER, rep,
                             replication=True, approval=approval)
        self.assertTrue(resumed.reserved)
        self.assertEqual(resumed.disposition, "resume")
        self.assertEqual(resumed.commission_disposition, "independent_replication")
        observe(trial, 300, short=12, weekly=29, reset=600)
        self.assertEqual(trial.ledger.summary()["grants"]["plan"]["committed"], 3)
        self.assertEqual([r.commission_disposition for r in trial.reservations],
                         ["independent_replication", "independent_replication"])
        self.assertEqual([r.outcome for r in trial.reservations],
                         ["checkpoint", "refuted"])

    def test_fresh_scheduler_with_prior_checkpoint_refuses_duplicate_debit(self):
        prior = [Trial(BASE, "pending"), Trial(BASE, "checkpoint")]
        trial = self.ready(history={"blue": prior})
        for proposal in (BASE, make_proposal("retry-2")):
            decision = trial.plan(297, PROJECT, PROVIDER, proposal)
            self.assertFalse(decision.reserved)
            self.assertEqual(decision.status, "review")
            self.assertEqual(decision.disposition, "missing_evidence")
        self.assertEqual(trial.ledger.summary()["grants"]["plan"]["committed"], 0)

    def test_changed_conditions_after_reset_and_repeat_cap(self):
        for field_name, value in (
            ("model_version", "model-2"),
            ("fixture_revision", "store-2"),
            ("evidence_revisions", {"report-a": "r2", "report-b": "r1"}),
        ):
            with self.subTest(changed=field_name):
                trial = self.ready()
                self.assertTrue(trial.plan(297, PROJECT, PROVIDER, BASE).reserved)
                observe(trial, 298)
                self.assertTrue(trial.plan(298, PROJECT, PROVIDER, BASE).reserved)
                observe(trial, 299)
                # Reset and stabilize.
                observe(trial, 300, short=12, weekly=27, reset=600)
                observe(trial, 596, short=12, weekly=27, reset=600)
                observe(trial, 597, short=12, weekly=27, reset=600)

                dup = trial.plan(597, PROJECT, PROVIDER, make_proposal("dup-after-reset"))
                self.assertFalse(dup.reserved)
                self.assertEqual(dup.disposition, "equivalent")

                changed = replace(make_proposal("changed-1"), **{field_name: value})
                repeat = trial.plan(597, PROJECT, PROVIDER, changed)
                self.assertTrue(repeat.reserved)
                self.assertEqual(repeat.disposition, "changed_condition")
                self.assertIn(field_name, repeat.reason)
                observe(trial, 598, short=12, weekly=27, reset=600)
                self.assertTrue(trial.plan(598, PROJECT, PROVIDER, changed).reserved)
                observe(trial, 599, short=12, weekly=27, reset=600)

                # Third commission for the same hypothesis is held for review.
                third = replace(make_proposal("changed-2"), model_version="model-3")
                capped = trial.plan(599, PROJECT, PROVIDER, third)
                self.assertFalse(capped.reserved)
                self.assertEqual(capped.status, "review")
                self.assertEqual(capped.disposition, "review")
                self.assertIn("one repeat", capped.reason)

    def test_missing_evidence_distinct_from_negative_result(self):
        # 1. Unavailable history blocks even with replication approval.
        rep = make_proposal("rep-missing")
        approval = ReplicationApproval.for_proposal(rep)
        unavail = self.ready(history={"blue": None})
        d = unavail.plan(297, PROJECT, PROVIDER, rep, replication=True, approval=approval)
        self.assertFalse(d.reserved)
        self.assertEqual(d.disposition, "missing_evidence")
        self.assertNotIn("refuted", d.reason)

        # 2. Incomplete evidence_revisions is missing_evidence.
        trial = self.ready()
        missing_rev = replace(BASE, evidence_revisions={"report-a": "r1"})
        d = trial.plan(297, PROJECT, PROVIDER, missing_rev)
        self.assertFalse(d.reserved)
        self.assertEqual(d.disposition, "missing_evidence")

        # 3. Prior outage / None result is missing_evidence, not a negative result.
        for outcome in ("outage", None):
            outage_trial = self.ready()
            outage_trial.record_trial(PROJECT, Trial(BASE, outcome))
            for candidate_prop in (
                make_proposal("after-outage"),
                replace(make_proposal("after-outage-changed"), model_version="model-2"),
            ):
                d = outage_trial.plan(297, PROJECT, PROVIDER, candidate_prop)
                self.assertFalse(d.reserved)
                self.assertEqual(d.disposition, "missing_evidence")
                self.assertNotIn("refuted", d.reason)
            d_rep = outage_trial.plan(297, PROJECT, PROVIDER, rep,
                                      replication=True, approval=approval)
            self.assertFalse(d_rep.reserved)
            self.assertEqual(d_rep.disposition, "missing_evidence")

        # 4. Exhausted max_attempts=1 leaves a checkpoint, not a negative result.
        limited = self.ready(mode="reserved")
        one_shot = make_proposal("one-shot", max_attempts=1)
        self.assertTrue(limited.plan(297, PROJECT, PROVIDER, one_shot).reserved)
        observe(limited, 298)
        self.assertEqual(limited.plan(298, PROJECT, PROVIDER, one_shot).status,
                         "request limit")
        follow = limited.plan(298, PROJECT, PROVIDER, make_proposal("follow-1"))
        self.assertFalse(follow.reserved)
        self.assertEqual(follow.disposition, "missing_evidence")
        self.assertNotIn("refuted", follow.reason)

        # 5. External outage recorded against a checkpoint blocks resume.
        ext = self.ready()
        self.assertTrue(ext.plan(297, PROJECT, PROVIDER, BASE).reserved)
        observe(ext, 298)
        ext.record_trial(PROJECT, Trial(BASE, "outage"))
        blocked = ext.plan(298, PROJECT, PROVIDER, BASE)
        self.assertFalse(blocked.reserved)
        self.assertEqual(blocked.disposition, "missing_evidence")

        # 5b. Unrelated incomplete trial does not strand an existing checkpoint,
        # while incomplete evidence for the checkpoint itself yields missing_evidence.
        unrelated = self.ready()
        self.assertTrue(unrelated.plan(297, PROJECT, PROVIDER, BASE).reserved)
        observe(unrelated, 298)
        other_inc = make_proposal(
            "unrelated", hypothesis_id="different", evidence_revisions={"report-a": "r1"},
        )
        unrelated.record_trial(PROJECT, Trial(other_inc, "outage"))
        still_resumes = unrelated.plan(298, PROJECT, PROVIDER, BASE)
        self.assertTrue(still_resumes.reserved)
        self.assertEqual(still_resumes.disposition, "resume")

        own_inc = self.ready()
        self.assertTrue(own_inc.plan(297, PROJECT, PROVIDER, BASE).reserved)
        observe(own_inc, 298)
        own_inc.record_trial(
            PROJECT, Trial(replace(BASE, evidence_revisions={"report-a": "r1"}), "checkpoint"),
        )
        blocked_own = own_inc.plan(298, PROJECT, PROVIDER, BASE)
        self.assertFalse(blocked_own.reserved)
        self.assertEqual(blocked_own.status, "review")
        self.assertEqual(blocked_own.disposition, "missing_evidence")

        # 6. Matching measurement takes precedence over an unmeasured trial for the same inputs.
        mixed_hist = self.ready(history={"blue": [
            Trial(BASE, "refuted"),
            Trial(make_proposal("prior-rep"), "checkpoint"),
        ]})
        equiv = mixed_hist.plan(297, PROJECT, PROVIDER, make_proposal("fresh"))
        self.assertFalse(equiv.reserved)
        self.assertEqual(equiv.status, "equivalent")
        self.assertEqual(equiv.disposition, "equivalent")

    def test_replication_over_conflicting_measurements_and_invalid_flags(self):
        conflict_history = [
            Trial(BASE, "refuted"),
            Trial(make_proposal("prior-2"), "supported"),
        ]
        trial = self.ready(history={"blue": conflict_history})
        rep = make_proposal("rep-resolve")
        approval = ReplicationApproval.for_proposal(rep)

        normal = trial.plan(297, PROJECT, PROVIDER, rep)
        self.assertFalse(normal.reserved)
        self.assertEqual(normal.disposition, "review")
        self.assertIn("conflicting", normal.reason)

        unauth = trial.plan(297, PROJECT, PROVIDER, rep, replication=True)
        self.assertFalse(unauth.reserved)
        self.assertEqual(unauth.disposition, "replication_review")

        auth = trial.plan(297, PROJECT, PROVIDER, rep,
                          replication=True, approval=approval)
        self.assertTrue(auth.reserved)
        self.assertEqual(auth.disposition, "independent_replication")

        # Reusing a request ID from external history for replication is rejected.
        reused_approval = ReplicationApproval.for_proposal(BASE)
        reused = trial.plan(297, PROJECT, PROVIDER, BASE,
                            replication=True, approval=reused_approval)
        self.assertFalse(reused.reserved)
        self.assertEqual(reused.status, "review")
        self.assertEqual(reused.disposition, "review")
        self.assertIn("fresh request ID", reused.reason)

        # Approval is bound to the exact canonical candidate (each field tested independently).
        bound_trial = self.ready(history={"blue": [Trial(BASE, "refuted")]})
        approved = make_proposal("rep-bound", max_attempts=1)
        bound_approval = ReplicationApproval.for_proposal(approved)
        for altered in (
            make_proposal("rep-bound", max_attempts=2),
            make_proposal("rep-bound", max_attempts=1,
                          question="Modified wording after approval?"),
            replace(
                approved,
                candidate=approved.candidate.replace('"seconds": 120', '"seconds": 180'),
            ),
            replace(
                approved,
                candidate=approved.candidate.replace('"tokens": 3', '"tokens": 2'),
            ),
        ):
            rejected = bound_trial.plan(
                297, PROJECT, PROVIDER, altered,
                replication=True, approval=bound_approval,
            )
            self.assertFalse(rejected.reserved)
            self.assertEqual(rejected.status, "review")
            self.assertEqual(rejected.disposition, "review")
            self.assertIn("approval", rejected.reason)

        # Identical canonical candidate with different JSON formatting matches the approval.
        reformatted = replace(
            approved,
            candidate=json.dumps(json.loads(approved.candidate), indent=2),
        )
        matched = bound_trial.plan(
            297, PROJECT, PROVIDER, reformatted,
            replication=True, approval=bound_approval,
        )
        self.assertTrue(matched.reserved)
        self.assertEqual(matched.disposition, "independent_replication")

        # Replication without approval on empty history yields replication_review;
        # with approval on empty history yields review; invalid flags fail closed.
        fresh = self.ready()
        unauth_empty = fresh.plan(297, PROJECT, PROVIDER, BASE, replication=True)
        self.assertFalse(unauth_empty.reserved)
        self.assertEqual(unauth_empty.status, "review")
        self.assertEqual(unauth_empty.disposition, "replication_review")
        empty_rep = fresh.plan(297, PROJECT, PROVIDER, rep,
                               replication=True, approval=approval)
        self.assertFalse(empty_rep.reserved)
        self.assertEqual(empty_rep.disposition, "review")
        self.assertFalse(fresh.plan(297, PROJECT, PROVIDER, rep,
                                    replication=False, approval=approval).reserved)
        self.assertFalse(fresh.plan(297, PROJECT, PROVIDER, rep,
                                    replication="yes").reserved)
        self.assertFalse(fresh.plan(297, PROJECT, PROVIDER, rep,
                                    replication=True, approval="approved").reserved)

    def test_mutation_isolation_paid_refusal_and_claim_mix_protection(self):
        # Caller dict mutations cannot alter frozen identities, approvals or history.
        revs = {"report-a": "r1", "report-b": "r1"}
        prop = make_proposal("mut-1", evidence_revisions=revs)
        approval = ReplicationApproval.for_proposal(prop)
        history_list = [Trial(BASE, "refuted")]
        trial = self.ready(history={"blue": history_list})
        revs["report-a"] = "tampered"
        history_list.clear()
        self.assertEqual(dict(approval.evidence_revisions),
                         {"report-a": "r1", "report-b": "r1"})
        self.assertEqual(len(trial.project_history(PROJECT)), 1)
        self.assertEqual(trial.plan(297, PROJECT, PROVIDER, prop).disposition, "equivalent")

        # Paid route remains refused with zero paid cents.
        paid = self.ready(paid=True)
        paid_decision = paid.plan(297, PROJECT, PROVIDER, BASE)
        self.assertFalse(paid_decision.reserved)
        self.assertEqual(paid_decision.status, "access_mismatch")
        totals = paid.ledger.summary()
        self.assertEqual(totals["cash"]["committed"] + totals["credit"]["committed"], 0)

        # Unguarded claim cannot hijack guarded request, and vice versa.
        mixed = self.ready(cap=4)
        self.assertTrue(mixed.plan(297, PROJECT, PROVIDER, BASE).reserved)
        observe(mixed, 298)
        self.assertEqual(mixed.claim(298, *ROUTE, CANDIDATE), "request changed")

        raw_first = self.ready(cap=4)
        self.assertEqual(raw_first.claim(297, *ROUTE, CANDIDATE), "started")
        observe(raw_first, 298)
        guarded_after_raw = raw_first.plan(298, PROJECT, PROVIDER, BASE)
        self.assertFalse(guarded_after_raw.reserved)
        self.assertEqual(guarded_after_raw.status, "request changed")

        # Switching from raw claim to guarded plan requires backfilling measured history.
        self.assertEqual(raw_first.claim(298, *ROUTE, CANDIDATE), "started")
        observe(raw_first, 299)
        for row in raw_first.history:
            raw_first.record_trial(PROJECT, Trial(BASE, row["outcome"]))
        renamed = make_proposal("renamed-after-raw", question="Reworded after raw claim?")
        blocked = raw_first.plan(299, PROJECT, PROVIDER, renamed)
        self.assertFalse(blocked.reserved)
        self.assertEqual(blocked.status, "equivalent")
        self.assertEqual(blocked.disposition, "equivalent")
        self.assertEqual(raw_first.ledger.summary()["grants"]["plan"]["committed"], 3)

        # Raw checkpoint continuation refuses externally recorded completions or outages
        # with zero additional reservation or debit, while preserving normal continuation.
        for ext_outcome in ("refuted", "outage", None):
            raw_ext = self.ready(cap=4)
            self.assertEqual(raw_ext.claim(297, *ROUTE, CANDIDATE), "started")
            observe(raw_ext, 298)
            raw_ext.record_trial(PROJECT, Trial(BASE, ext_outcome))
            self.assertEqual(raw_ext.claim(298, *ROUTE, CANDIDATE), "request changed")
            self.assertFalse(raw_ext.active)
            self.assertEqual(raw_ext.ledger.summary()["grants"]["plan"]["committed"], 2)

        raw_ok = self.ready(cap=4)
        self.assertEqual(raw_ok.claim(297, *ROUTE, CANDIDATE), "started")
        observe(raw_ok, 298)
        # Conflicting candidate for an existing raw checkpoint is rejected on record_trial.
        different = make_proposal("retry-1", max_attempts=1)
        with self.assertRaisesRegex(ValueError, "conflicting candidate"):
            raw_ok.record_trial(PROJECT, Trial(different, "checkpoint"))
        # Identical canonical checkpoint allows normal local continuation.
        raw_ok.record_trial(PROJECT, Trial(BASE, "checkpoint"))
        self.assertEqual(raw_ok.claim(298, *ROUTE, CANDIDATE), "started")

        self.assertIsInstance(ExperimentIdentity(
            PROJECT, "retry-1", "h1", "m1", "f1", {"report-a": "r1"},
        ), ExperimentIdentity)


if __name__ == "__main__":
    unittest.main()
