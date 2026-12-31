"""Offline tests for #162 assignment-receipt reconciliation with scheduling.refill."""
import copy
from dataclasses import asdict, replace
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from integrations.exograph import delivery_receipts
from integrations.exograph.worker_read.snapshot import note_path
from integrations.queue_export.example import inputs
from integrations.queue_export.reconcile import (
    EntryRecord,
    LaunchRecord,
    ReleaseRecord,
    SpecRecord,
    demo_scenario,
    reconcile,
    source,
)
from scheduling.refill.report import preview
from workers.assignment_evidence import demo as evidence_demo, receiver


APPLE, BERRY = "demo/apple", "demo/berry"


def wire(request):
    return json.dumps(asdict(request), default=sorted).encode("ascii")


def make_spec(repo, issue, attempt, *, vault="secret-vault", now_sec=100, cached_at=95,
              checksum=None):
    location = replace(evidence_demo.DOCUMENT.location, note=note_path(repo), vault=vault)
    review = replace(evidence_demo.REVIEW, repository=repo, vault=vault)
    if checksum is not None:
        location = replace(location, checksum=checksum)
        review = replace(review, checksum=checksum)
    request = replace(evidence_demo.assignment(attempt, 9, "abstain"), issue=issue)
    prepared, spec = delivery_receipts.create_spec(
        request,
        replace(evidence_demo.QUERY, repository=repo, issue=issue),
        vault=vault,
        document=replace(evidence_demo.DOCUMENT, location=location),
        catalog=evidence_demo.CATALOG,
        review=review,
        cached_at=cached_at,
        now=now_sec,
        enabled=True,
    )
    return prepared, spec


def make_entry(repo, issue, attempt, request, origin, *, vault="secret-vault",
               now_sec=105, received_digest=None):
    digest = hashlib.sha256(wire(request)).hexdigest() if received_digest is None else received_digest
    return delivery_receipts.worker_entry(
        repo, vault, issue, attempt,
        received_digest=digest, origin=origin, now=now_sec,
    )


def empty_receipts(minute=60):
    return dict(
        specs=source(minute, []),
        launches=source(minute, []),
        entries=source(minute, []),
        releases=source(minute, []),
    )


class AssignmentReconciliation(unittest.TestCase):
    def setUp(self):
        self.bundle = dict(projects={APPLE: inputs(), BERRY: inputs()})
        self.receipts = {APPLE: empty_receipts(), BERRY: empty_receipts()}

    def by_attempt(self, audit, repo=APPLE):
        return {(row["issue"], row["attempt"]): row for row in audit["projects"][repo]["attempts"]}

    def assert_inventory_partition(self, stock):
        total = (stock["claimed"] + stock["blocked"] + stock["ambiguous"]
                 + stock["decision_only"] + stock["incompatible"] + stock["independent"])
        self.assertEqual(total, stock["open"])

    def assert_unknown_with_claims(self, planned, audit, *issues):
        project = planned["projects"][APPLE]
        self.assertEqual(project["status"], "unknown")
        self.assertIsNone(project["inventory"])
        self.assertIsNone(project["deficit"])
        evidence = audit["projects"][APPLE]
        self.assertCountEqual(evidence["claims"], issues)
        self.assertEqual(evidence["counts"]["issues"]["held_in_queue"], len(issues))

    def test_demo_scenario_classifies_all_five_states_and_preserves_holds(self):
        bundle, receipts, minute = demo_scenario()
        original_bundle = copy.deepcopy(bundle)
        refill_input, planned, audit = reconcile(bundle, receipts, minute, max_age=20)
        self.assertEqual(bundle, original_bundle)
        self.assertEqual(planned, preview(refill_input, minute))

        attempts = self.by_attempt(audit, APPLE)
        self.assertEqual(attempts[("work-00", "attempt-0")]["classification"], "confirmed_entry")
        self.assertFalse(attempts[("work-00", "attempt-0")]["has_open_pr"])
        self.assertEqual(attempts[("work-00", "attempt-0")]["receipt"],
                         dict(state="confirmed", matches=True, cache_age_seconds=10))
        self.assertEqual(attempts[("work-01", "attempt-1")]["classification"], "awaiting_entry")
        self.assertEqual(attempts[("work-02", "attempt-2")]["classification"], "failed_launch")
        self.assertTrue(attempts[("work-02", "attempt-2")]["hold_preserved"])
        self.assertEqual(attempts[("work-03", "attempt-3")]["classification"], "insufficient_evidence")
        self.assertEqual(attempts[("work-03", "attempt-3")]["missing_records"], ["worker_entry"])
        self.assertTrue(attempts[("work-03", "attempt-3")]["hold_preserved"])
        self.assertEqual(attempts[("work-04", "attempt-4a")]["classification"], "replaced_attempt")
        self.assertEqual(attempts[("work-04", "attempt-4a")]["replaced_by"], "attempt-4b")
        self.assertEqual(attempts[("work-04", "attempt-4b")]["classification"], "confirmed_entry")
        self.assertEqual(attempts[("work-05", "attempt-5")]["classification"], "failed_launch")
        self.assertTrue(attempts[("work-05", "attempt-5")]["released"])
        self.assertFalse(attempts[("work-05", "attempt-5")]["hold_preserved"])
        self.assertEqual(attempts[("work-06", "attempt-6")]["classification"], "failed_launch")
        self.assertEqual(attempts[("work-06", "attempt-6")]["reasons"], ["no_launch_observed"])
        self.assertTrue(attempts[("work-06", "attempt-6")]["hold_preserved"])

        # Each issue is counted once; work-05 was authoritatively released while work-06 stays held.
        apple_stock = planned["projects"][APPLE]["inventory"]
        self.assert_inventory_partition(apple_stock)
        self.assertEqual((apple_stock["open"], apple_stock["claimed"], apple_stock["ready"],
                          apple_stock["independent"]), (30, 6, 24, 24))
        self.assertEqual(planned["projects"][APPLE]["deficit"], 6)
        self.assertIn("work-05", apple_stock["ready_issues"])
        for held in ("work-00", "work-01", "work-02", "work-03", "work-04", "work-06"):
            self.assertEqual(apple_stock["excluded"][held]["category"], "claimed")

        apple_counts = audit["projects"][APPLE]["counts"]
        self.assertEqual(apple_counts["issues"], dict(
            total=7, held=6, held_in_queue=6, held_external=0,
            awaiting_entry=1, confirmed_entry=2,
            replaced_attempt=0, failed_launch=3, insufficient_evidence=1,
        ))
        self.assertEqual(apple_counts["attempts"], dict(
            total=8, awaiting_entry=1, confirmed_entry=2,
            replaced_attempt=1, failed_launch=3, insufficient_evidence=1,
        ))

        # Berry uses the same work-00 / attempt-0 independently.
        berry_attempts = self.by_attempt(audit, BERRY)
        self.assertEqual(berry_attempts[("work-00", "attempt-0")]["classification"], "failed_launch")
        berry_stock = planned["projects"][BERRY]["inventory"]
        self.assert_inventory_partition(berry_stock)
        self.assertEqual((berry_stock["claimed"], berry_stock["ready"]), (1, 29))

    def test_entry_before_first_pr_with_real_receiver_process(self):
        prepared, spec = make_spec(APPLE, "work-00", "attempt-0")
        with TemporaryDirectory() as home:
            output = subprocess.check_output(
                [sys.executable, "-I", "-S", str(Path(receiver.__file__).resolve())],
                input=wire(prepared.request), cwd=home, env={"HOME": home}, timeout=5,
            )
        response = json.loads(output)
        entry = make_entry(APPLE, "work-00", "attempt-0", prepared.request, spec,
                           received_digest=response["receipt"])
        self.bundle["projects"][APPLE]["assignments"]["data"] = [
            dict(id="attempt-0", issue="work-00", reads=[], writes=["parts/0"], expires=65),
        ]
        self.receipts[APPLE]["specs"]["data"] = [
            SpecRecord(APPLE, "secret-vault", "work-00", "attempt-0", spec),
        ]
        self.receipts[APPLE]["launches"]["data"] = [
            LaunchRecord(APPLE, "work-00", "attempt-0", "started", "launch-0"),
        ]
        self.receipts[APPLE]["entries"]["data"] = [
            EntryRecord(APPLE, "secret-vault", "work-00", "attempt-0", "launch-0", entry),
        ]

        refill_input, planned, audit = reconcile(self.bundle, self.receipts, 60, max_age=20)
        row = self.by_attempt(audit)[("work-00", "attempt-0")]
        self.assertEqual(row["classification"], "confirmed_entry")
        self.assertFalse(row["has_open_pr"])
        self.assertTrue(row["hold_preserved"])
        self.assertEqual(audit["projects"][APPLE]["assigned_without_open_pr"], ["work-00"])
        self.assertEqual(planned["projects"][APPLE]["inventory"]["claimed"], 1)
        self.assertEqual(planned["projects"][APPLE]["inventory"]["ready"], 29)
        self.assertEqual(planned, preview(refill_input, 60))

    def test_stale_spec_after_retry_implicit_explicit_and_wrong_origin(self):
        # Attempt 4a expired without launch; attempt 4b retried without explicit replaces.
        _, spec_a = make_spec(APPLE, "work-04", "attempt-4a", now_sec=100)
        prep_b, spec_b = make_spec(APPLE, "work-04", "attempt-4b", now_sec=104)
        entry_b = make_entry(APPLE, "work-04", "attempt-4b", prep_b.request, spec_b, now_sec=106)
        self.bundle["projects"][APPLE]["assignments"]["data"] = [
            dict(id="attempt-4a", issue="work-04", reads=[], writes=["parts/4"], expires=60),
            dict(id="attempt-4b", issue="work-04", reads=[], writes=["parts/4"], expires=65),
        ]
        self.receipts[APPLE]["specs"]["data"] = [
            SpecRecord(APPLE, "secret-vault", "work-04", "attempt-4a", spec_a),
            SpecRecord(APPLE, "secret-vault", "work-04", "attempt-4b", spec_b),
        ]
        self.receipts[APPLE]["launches"]["data"] = [
            LaunchRecord(APPLE, "work-04", "attempt-4b", "started", "launch-4b"),
        ]
        self.receipts[APPLE]["entries"]["data"] = [
            EntryRecord(APPLE, "secret-vault", "work-04", "attempt-4b", "launch-4b", entry_b),
        ]

        _, planned, audit = reconcile(self.bundle, self.receipts, 60, max_age=20)
        attempts = self.by_attempt(audit)
        self.assertEqual(attempts[("work-04", "attempt-4a")]["classification"], "replaced_attempt")
        self.assertEqual(attempts[("work-04", "attempt-4a")]["replaced_by"], "attempt-4b")
        self.assertFalse(attempts[("work-04", "attempt-4a")]["hold_preserved"])
        self.assertEqual(attempts[("work-04", "attempt-4b")]["classification"], "confirmed_entry")
        self.assertEqual(planned["projects"][APPLE]["inventory"]["claimed"], 1)

        # If attempt 4b accidentally receives attempt 4a's stale spec as origin, #162 rejects it.
        bad_entry_b = make_entry(APPLE, "work-04", "attempt-4b", prep_b.request, spec_a, now_sec=106)
        self.receipts[APPLE]["entries"]["data"] = [
            EntryRecord(APPLE, "secret-vault", "work-04", "attempt-4b", "launch-4b", bad_entry_b),
        ]
        _, planned_bad, audit_bad = reconcile(self.bundle, self.receipts, 60, max_age=20)
        row_b = self.by_attempt(audit_bad)[("work-04", "attempt-4b")]
        self.assertEqual(row_b["classification"], "insufficient_evidence")
        self.assertEqual(row_b["receipt"]["state"], "missing")
        self.assertTrue(row_b["hold_preserved"])
        self.assertEqual(planned_bad["projects"][APPLE]["inventory"]["claimed"], 1)

        # Without an explicit `replaces` edge, expiring and releasing attempt-4b cannot discharge
        # attempt-4a's hold; with explicit authoritative `replaces="attempt-4a"`, work-04 is ready.
        self.bundle["projects"][APPLE]["assignments"]["data"][1]["expires"] = 60
        self.receipts[APPLE]["releases"]["data"] = [
            ReleaseRecord(APPLE, "work-04", "attempt-4b", "dispatcher", 60),
        ]
        _, planned_no_edge, audit_no_edge = reconcile(self.bundle, self.receipts, 60, max_age=20)
        self.assertEqual(planned_no_edge["projects"][APPLE]["inventory"]["claimed"], 1)
        self.assertTrue(audit_no_edge["projects"][APPLE]["issues"]["work-04"]["held"])

        self.receipts[APPLE]["specs"]["data"][1] = SpecRecord(
            APPLE, "secret-vault", "work-04", "attempt-4b", spec_b, replaces="attempt-4a",
        )
        _, planned_rel, audit_rel = reconcile(self.bundle, self.receipts, 60, max_age=20)
        self.assertEqual(planned_rel["projects"][APPLE]["inventory"]["claimed"], 0)
        self.assertIn("work-04", planned_rel["projects"][APPLE]["inventory"]["ready_issues"])
        self.assertFalse(audit_rel["projects"][APPLE]["issues"]["work-04"]["held"])

    def test_replaced_attempt_with_live_worker_entry_preserves_hold_until_released(self):
        prep_a, spec_a = make_spec(APPLE, "work-04", "attempt-4a", now_sec=100)
        entry_a = make_entry(APPLE, "work-04", "attempt-4a", prep_a.request, spec_a, now_sec=105)
        _, spec_b = make_spec(APPLE, "work-04", "attempt-4b", now_sec=104)
        self.bundle["projects"][APPLE]["assignments"]["data"] = [
            dict(id="attempt-4a", issue="work-04", reads=[], writes=["parts/4"], expires=60),
            dict(id="attempt-4b", issue="work-04", reads=[], writes=["parts/4"], expires=60),
        ]
        self.receipts[APPLE]["specs"]["data"] = [
            SpecRecord(APPLE, "secret-vault", "work-04", "attempt-4a", spec_a),
            SpecRecord(APPLE, "secret-vault", "work-04", "attempt-4b", spec_b, replaces="attempt-4a"),
        ]
        self.receipts[APPLE]["launches"]["data"] = [
            LaunchRecord(APPLE, "work-04", "attempt-4a", "started", "launch-4a"),
            LaunchRecord(APPLE, "work-04", "attempt-4b", "failed", None),
        ]
        self.receipts[APPLE]["entries"]["data"] = [
            EntryRecord(APPLE, "secret-vault", "work-04", "attempt-4a", "launch-4a", entry_a),
        ]
        self.receipts[APPLE]["releases"]["data"] = [
            ReleaseRecord(APPLE, "work-04", "attempt-4b", "dispatcher", 60),
        ]

        _, planned, audit = reconcile(self.bundle, self.receipts, 60, max_age=20)
        attempts = self.by_attempt(audit)
        self.assertEqual(attempts[("work-04", "attempt-4a")]["classification"], "replaced_attempt")
        self.assertTrue(attempts[("work-04", "attempt-4a")]["hold_preserved"])
        self.assertEqual(planned["projects"][APPLE]["inventory"]["claimed"], 1)
        # Issue summary surfaces the still-held replaced worker rather than the released retry.
        issue_row = audit["projects"][APPLE]["issues"]["work-04"]
        self.assertTrue(issue_row["held"])
        self.assertEqual(issue_row["classification"], "replaced_attempt")
        self.assertEqual(issue_row["current_attempt"], "attempt-4a")
        self.assertEqual(issue_row["held_attempts"], ["attempt-4a"])
        self.assertEqual(issue_row["replaced_attempts"], ["attempt-4a"])

    def test_unavailable_worker_receipt_distinguishes_missing_data_from_negative_result(self):
        prep0, spec0 = make_spec(APPLE, "work-00", "attempt-0")
        entry0 = make_entry(APPLE, "work-00", "attempt-0", prep0.request, spec0)
        _, spec1 = make_spec(APPLE, "work-01", "attempt-1")
        self.bundle["projects"][APPLE]["assignments"]["data"] = [
            dict(id="attempt-0", issue="work-00", reads=[], writes=["parts/0"], expires=65),
            dict(id="attempt-1", issue="work-01", reads=[], writes=["parts/1"], expires=65),
        ]
        self.receipts[APPLE]["specs"]["data"] = [
            SpecRecord(APPLE, "secret-vault", "work-00", "attempt-0", spec0),
            SpecRecord(APPLE, "secret-vault", "work-01", "attempt-1", spec1),
        ]
        self.receipts[APPLE]["launches"]["data"] = [
            LaunchRecord(APPLE, "work-00", "attempt-0", "started", "launch-0"),
            LaunchRecord(APPLE, "work-01", "attempt-1", "started", "launch-1"),
        ]
        self.receipts[APPLE]["entries"]["data"] = [
            EntryRecord(APPLE, "secret-vault", "work-00", "attempt-0", "launch-0", entry0),
        ]

        # Complete, fresh entries -> absence for work-01 is a negative result (awaiting_entry).
        _, planned, audit = reconcile(self.bundle, self.receipts, 60, max_age=20)
        self.assertEqual(self.by_attempt(audit)[("work-01", "attempt-1")]["classification"],
                         "awaiting_entry")
        self.assertEqual(planned["projects"][APPLE]["inventory"]["ready"], 28)

        # Missing, partial, stale, future, or older-than-launch entries -> insufficient_evidence,
        # while preserving holds. Only the older-but-fresh complete feed permits a count.
        variants = [
            ("omitted", None),
            ("null_data", source(60, None, complete=True)),
            ("partial", source(60, [EntryRecord(APPLE, "secret-vault", "work-00", "attempt-0",
                                                "launch-0", entry0)], complete=False)),
            ("stale", source(56, [EntryRecord(APPLE, "secret-vault", "work-00", "attempt-0",
                                              "launch-0", entry0)], complete=True)),
            ("future", source(61, [EntryRecord(APPLE, "secret-vault", "work-00", "attempt-0",
                                               "launch-0", entry0)], complete=True)),
            ("older_than_launch", source(59, [EntryRecord(APPLE, "secret-vault", "work-00",
                                                          "attempt-0", "launch-0", entry0)],
                                         complete=True)),
        ]
        for label, feed in variants:
            with self.subTest(label=label):
                receipts = copy.deepcopy(self.receipts)
                if feed is None:
                    receipts[APPLE].pop("entries")
                else:
                    receipts[APPLE]["entries"] = feed
                _, planned_v, audit_v = reconcile(self.bundle, receipts, 60, max_age=20)
                attempts_v = self.by_attempt(audit_v)
                row1 = attempts_v[("work-01", "attempt-1")]
                self.assertEqual(row1["classification"], "insufficient_evidence")
                self.assertIn("worker_entry", row1["missing_records"])
                self.assertTrue(row1["hold_preserved"])
                if label == "older_than_launch":
                    self.assertEqual(planned_v["projects"][APPLE]["inventory"]["claimed"], 2)
                    self.assertEqual(planned_v["projects"][APPLE]["inventory"]["ready"], 28)
                else:
                    self.assert_unknown_with_claims(planned_v, audit_v, "work-00", "work-01")
                # Positive confirmed entry on work-00 survives partial/stale/older feeds,
                # but NOT a future feed or missing/null feed.
                if label in ("partial", "stale", "older_than_launch"):
                    self.assertEqual(attempts_v[("work-00", "attempt-0")]["classification"],
                                     "confirmed_entry")
                else:
                    self.assertEqual(attempts_v[("work-00", "attempt-0")]["classification"],
                                     "insufficient_evidence")

    def test_failed_start_and_unlaunched_spec_preserve_hold_and_block_conflicts(self):
        # Spec created for work-06 without any assignment lease or dispatcher claim;
        # scope falls back to dispatcher.tasks and blocks work-07 if paths overlap.
        _, spec6 = make_spec(APPLE, "work-06", "attempt-6")
        self.bundle["projects"][APPLE]["dispatcher"]["data"]["tasks"][7]["reads"] = ["parts/6"]
        self.receipts[APPLE]["specs"]["data"] = [
            SpecRecord(APPLE, "secret-vault", "work-06", "attempt-6", spec6),
        ]

        # Complete launches >= specs -> failed_launch (no_launch_observed), hold preserved.
        _, planned, audit = reconcile(self.bundle, self.receipts, 60, max_age=20)
        row6 = self.by_attempt(audit)[("work-06", "attempt-6")]
        self.assertEqual(row6["classification"], "failed_launch")
        self.assertEqual(row6["reasons"], ["no_launch_observed"])
        self.assertTrue(row6["hold_preserved"])
        stock = planned["projects"][APPLE]["inventory"]
        self.assertEqual(stock["excluded"]["work-06"]["category"], "claimed")
        self.assertEqual(stock["excluded"]["work-07"]["reasons"], ["conflicts_with_claim"])
        self.assertEqual(stock["ready"], 28)

        # Older or partial launches -> cannot infer failed_launch -> insufficient_evidence.
        for bad_launches in (source(59, [], complete=True), source(60, [], complete=False)):
            receipts = copy.deepcopy(self.receipts)
            receipts[APPLE]["launches"] = bad_launches
            _, planned_i, audit_i = reconcile(self.bundle, receipts, 60, max_age=20)
            row = self.by_attempt(audit_i)[("work-06", "attempt-6")]
            self.assertEqual(row["classification"], "insufficient_evidence")
            self.assertIn("launch", row["missing_records"])
            self.assertTrue(row["hold_preserved"])
            if bad_launches["complete"]:
                self.assertEqual(planned_i["projects"][APPLE]["inventory"]["claimed"], 1)
            else:
                self.assert_unknown_with_claims(planned_i, audit_i, "work-06")

        # Authoritative release frees work-06 and unblocks work-07.
        self.receipts[APPLE]["releases"]["data"] = [
            ReleaseRecord(APPLE, "work-06", "attempt-6", "dispatcher", 60),
        ]
        _, planned_rel, audit_rel = reconcile(self.bundle, self.receipts, 60, max_age=20)
        self.assertEqual(planned_rel["projects"][APPLE]["inventory"]["claimed"], 0)
        self.assertEqual(planned_rel["projects"][APPLE]["inventory"]["ready"], 30)
        self.assertFalse(audit_rel["projects"][APPLE]["issues"]["work-06"]["held"])

    def test_failed_launch_contradicted_by_worker_entry_is_insufficient_evidence(self):
        prep, spec = make_spec(APPLE, "work-02", "attempt-2")
        entry = make_entry(APPLE, "work-02", "attempt-2", prep.request, spec)
        self.receipts[APPLE]["specs"]["data"] = [
            SpecRecord(APPLE, "secret-vault", "work-02", "attempt-2", spec),
        ]
        self.receipts[APPLE]["launches"]["data"] = [
            LaunchRecord(APPLE, "work-02", "attempt-2", "failed", "launch-2"),
        ]
        self.receipts[APPLE]["entries"]["data"] = [
            EntryRecord(APPLE, "secret-vault", "work-02", "attempt-2", "launch-2", entry),
        ]
        _, planned, audit = reconcile(self.bundle, self.receipts, 60, max_age=20)
        row = self.by_attempt(audit)[("work-02", "attempt-2")]
        self.assertEqual(row["classification"], "insufficient_evidence")
        self.assertIn("conflicting_launch_and_entry", row["reasons"])
        self.assertTrue(row["hold_preserved"])
        self.assertEqual(planned["projects"][APPLE]["inventory"]["claimed"], 1)

    def test_same_issue_across_two_repos_isolated_and_cross_repo_receipt_rejected(self):
        prep_a, spec_a = make_spec(APPLE, "work-01", "attempt-1")
        entry_a = make_entry(APPLE, "work-01", "attempt-1", prep_a.request, spec_a)
        prep_b, spec_b = make_spec(BERRY, "work-01", "attempt-1")
        entry_b = make_entry(BERRY, "work-01", "attempt-1", prep_b.request, spec_b)

        for repo in (APPLE, BERRY):
            self.bundle["projects"][repo]["assignments"]["data"] = [
                dict(id="attempt-1", issue="work-01", reads=[], writes=["parts/1"], expires=65),
            ]
        self.receipts[APPLE]["specs"]["data"] = [
            SpecRecord(APPLE, "secret-vault", "work-01", "attempt-1", spec_a),
        ]
        self.receipts[APPLE]["launches"]["data"] = [
            LaunchRecord(APPLE, "work-01", "attempt-1", "started", "launch-apple-1"),
        ]
        self.receipts[APPLE]["entries"]["data"] = [
            EntryRecord(APPLE, "secret-vault", "work-01", "attempt-1", "launch-apple-1", entry_a),
        ]
        # Attach Apple's #162 Entry under Berry's same issue & attempt -> must fail scope check!
        self.receipts[BERRY]["specs"]["data"] = [
            SpecRecord(BERRY, "secret-vault", "work-01", "attempt-1", spec_b),
        ]
        self.receipts[BERRY]["launches"]["data"] = [
            LaunchRecord(BERRY, "work-01", "attempt-1", "started", "launch-berry-1"),
        ]
        self.receipts[BERRY]["entries"]["data"] = [
            EntryRecord(BERRY, "secret-vault", "work-01", "attempt-1", "launch-berry-1", entry_a),
        ]

        _, planned, audit = reconcile(self.bundle, self.receipts, 60, max_age=20)
        self.assertEqual(self.by_attempt(audit, APPLE)[("work-01", "attempt-1")]["classification"],
                         "confirmed_entry")
        berry_row = self.by_attempt(audit, BERRY)[("work-01", "attempt-1")]
        self.assertEqual(berry_row["classification"], "insufficient_evidence")
        self.assertIn("invalid_entry_receipt", berry_row["reasons"])
        self.assertTrue(berry_row["hold_preserved"])

        # Independent launchers can reuse the same launch_id across repositories.
        self.receipts[BERRY]["launches"]["data"] = [
            LaunchRecord(BERRY, "work-01", "attempt-1", "started", "launch-apple-1"),
        ]
        self.receipts[BERRY]["entries"]["data"] = [
            EntryRecord(BERRY, "secret-vault", "work-01", "attempt-1", "launch-apple-1", entry_b),
        ]
        _, _, audit_shared = reconcile(self.bundle, self.receipts, 60, max_age=20)
        for repo in (APPLE, BERRY):
            row = self.by_attempt(audit_shared, repo)[("work-01", "attempt-1")]
            self.assertEqual(row["classification"], "confirmed_entry")
            self.assertNotIn("launch_identity_collision", row["reasons"])

        # A second owner within Apple invalidates both local attempts only.
        self.receipts[APPLE]["launches"]["data"].append(
            LaunchRecord(APPLE, "work-01", "attempt-2", "started", "launch-apple-1"),
        )
        _, _, audit_col = reconcile(self.bundle, self.receipts, 60, max_age=20)
        for attempt in ("attempt-1", "attempt-2"):
            row = self.by_attempt(audit_col, APPLE)[("work-01", attempt)]
            self.assertEqual(row["classification"], "insufficient_evidence")
            self.assertIn("launch_identity_collision", row["reasons"])
        self.assertEqual(self.by_attempt(audit_col, BERRY)[("work-01", "attempt-1")],
                         self.by_attempt(audit_shared, BERRY)[("work-01", "attempt-1")])

    def test_launch_identity_and_receipt_state_checks(self):
        prep, spec = make_spec(APPLE, "work-00", "attempt-0", now_sec=100, cached_at=95)
        entry = make_entry(APPLE, "work-00", "attempt-0", prep.request, spec, now_sec=105)
        self.receipts[APPLE]["specs"]["data"] = [
            SpecRecord(APPLE, "secret-vault", "work-00", "attempt-0", spec),
        ]
        self.receipts[APPLE]["launches"]["data"] = [
            LaunchRecord(APPLE, "work-00", "attempt-0", "started", "launch-expected"),
        ]
        # Launch identity mismatch prevents confirmed_entry even though #162 receipt matches.
        self.receipts[APPLE]["entries"]["data"] = [
            EntryRecord(APPLE, "secret-vault", "work-00", "attempt-0", "launch-other", entry),
        ]
        _, _, audit = reconcile(self.bundle, self.receipts, 60, max_age=20)
        row = self.by_attempt(audit)[("work-00", "attempt-0")]
        self.assertEqual(row["classification"], "insufficient_evidence")
        self.assertIn("launch_identity_mismatch", row["reasons"])
        self.assertEqual(row["receipt"]["state"], "confirmed")

        # Matching launch_id with stale #162 receipt (max_age=10 at age 10) -> insufficient_evidence.
        self.receipts[APPLE]["entries"]["data"] = [
            EntryRecord(APPLE, "secret-vault", "work-00", "attempt-0", "launch-expected", entry),
        ]
        _, _, audit_stale = reconcile(self.bundle, self.receipts, 60, max_age=10)
        row_stale = self.by_attempt(audit_stale)[("work-00", "attempt-0")]
        self.assertEqual(row_stale["classification"], "insufficient_evidence")
        self.assertIn("receipt_stale", row_stale["reasons"])
        self.assertEqual(row_stale["receipt"], dict(state="stale", matches=True, cache_age_seconds=10))

        # Changed #162 receipt (different snapshot checksum, identical bytes) -> insufficient_evidence.
        prep_other, spec_other = make_spec(APPLE, "work-00", "attempt-0", checksum="other-snap")
        changed_entry = make_entry(APPLE, "work-00", "attempt-0", prep_other.request, spec_other)
        self.receipts[APPLE]["entries"]["data"] = [
            EntryRecord(APPLE, "secret-vault", "work-00", "attempt-0", "launch-expected", changed_entry),
        ]
        _, _, audit_changed = reconcile(self.bundle, self.receipts, 60, max_age=20)
        row_changed = self.by_attempt(audit_changed)[("work-00", "attempt-0")]
        self.assertEqual(row_changed["classification"], "insufficient_evidence")
        self.assertIn("receipt_changed", row_changed["reasons"])
        self.assertEqual(row_changed["receipt"]["state"], "changed")

        # Missing launch_id on started launch -> insufficient_evidence with missing launch_identity.
        self.receipts[APPLE]["launches"]["data"] = [
            LaunchRecord(APPLE, "work-00", "attempt-0", "started", None),
        ]
        self.receipts[APPLE]["entries"]["data"] = []
        _, _, audit_no_lid = reconcile(self.bundle, self.receipts, 60, max_age=20)
        row_no_lid = self.by_attempt(audit_no_lid)[("work-00", "attempt-0")]
        self.assertEqual(row_no_lid["classification"], "insufficient_evidence")
        self.assertIn("launch_identity", row_no_lid["missing_records"])

    def test_no_issue_counted_twice_and_release_cannot_cancel_active_witnesses(self):
        prep, spec = make_spec(APPLE, "work-00", "attempt-0")
        entry = make_entry(APPLE, "work-00", "attempt-0", prep.request, spec)
        self.bundle["projects"][APPLE]["dispatcher"]["data"]["claims"] = [
            dict(issue="work-00", reads=["parts/10"], writes=[]),
            dict(issue="work-09", reads=[], writes=["parts/9"]),
        ]
        self.bundle["projects"][APPLE]["assignments"]["data"] = [
            dict(id="attempt-0", issue="work-00", reads=[], writes=["parts/0"], expires=65),
        ]
        self.bundle["projects"][APPLE]["prs"]["data"] = [
            dict(id="pr-1", issue="work-00", reads=[], writes=["parts/11"]),
        ]
        self.receipts[APPLE]["specs"]["data"] = [
            SpecRecord(APPLE, "secret-vault", "work-00", "attempt-0", spec,
                       reads=("parts/12",), writes=()),
        ]
        self.receipts[APPLE]["launches"]["data"] = [
            LaunchRecord(APPLE, "work-00", "attempt-0", "started", "launch-0"),
        ]
        self.receipts[APPLE]["entries"]["data"] = [
            EntryRecord(APPLE, "secret-vault", "work-00", "attempt-0", "launch-0", entry),
        ]
        # Authoritative release of attempt-0 cannot cancel active assignment, dispatcher claim, or PR.
        self.receipts[APPLE]["releases"]["data"] = [
            ReleaseRecord(APPLE, "work-00", "attempt-0", "dispatcher", 60),
        ]

        refill_input, planned, audit = reconcile(self.bundle, self.receipts, 60, max_age=20)
        claims = refill_input["projects"][APPLE]["dispatcher"]["claims"]
        self.assertEqual([c["issue"] for c in claims], ["work-00", "work-09"])
        self.assertEqual(claims[0], dict(issue="work-00", reads=["parts/10", "parts/12"],
                                         writes=["parts/0", "parts/11"]))
        stock = planned["projects"][APPLE]["inventory"]
        self.assert_inventory_partition(stock)
        self.assertEqual(stock["claimed"], 2)
        for conflicted in ("work-10", "work-11", "work-12"):
            self.assertEqual(stock["excluded"][conflicted]["reasons"], ["conflicts_with_claim"])
        self.assertEqual(stock["ready"], 25)
        self.assertEqual(audit["projects"][APPLE]["issues"]["work-09"]["classification"],
                         "insufficient_evidence")
        self.assertEqual(audit["projects"][APPLE]["issues"]["work-09"]["missing_records"],
                         ["attempt", "spec", "launch", "worker_entry"])
        self.assertEqual(audit["projects"][APPLE]["counts"]["issues"]["total"], 2)

    def test_release_and_spec_source_gaps_fail_closed(self):
        _, spec = make_spec(APPLE, "work-02", "attempt-2")
        self.receipts[APPLE]["specs"]["data"] = [
            SpecRecord(APPLE, "secret-vault", "work-02", "attempt-2", spec),
        ]
        self.receipts[APPLE]["launches"]["data"] = [
            LaunchRecord(APPLE, "work-02", "attempt-2", "failed", None),
        ]
        # Future release timestamp or stale releases feed cannot release the hold.
        for bad_releases in (
            source(60, [ReleaseRecord(APPLE, "work-02", "attempt-2", "dispatcher", 61)]),
            source(56, [ReleaseRecord(APPLE, "work-02", "attempt-2", "dispatcher", 56)]),
            source(60, [ReleaseRecord(APPLE, "work-02", "attempt-2", "dispatcher", 60)], complete=False),
        ):
            receipts = copy.deepcopy(self.receipts)
            receipts[APPLE]["releases"] = bad_releases
            _, planned, audit = reconcile(self.bundle, receipts, 60, max_age=20)
            self.assertTrue(self.by_attempt(audit)[("work-02", "attempt-2")]["hold_preserved"])
            self.assertEqual(planned["projects"][APPLE]["inventory"]["claimed"], 1)

        # Incomplete/missing/stale specs feed makes that repo's refill inventory unknown,
        # without affecting Berry.
        for bad_specs in (None, source(60, None), source(60, [], complete=False), source(56, [])):
            receipts = copy.deepcopy(self.receipts)
            if bad_specs is None:
                receipts[APPLE].pop("specs")
            else:
                receipts[APPLE]["specs"] = bad_specs
            _, planned, audit = reconcile(self.bundle, receipts, 60, max_age=20)
            self.assertEqual(planned["projects"][APPLE]["status"], "unknown")
            self.assertIsNone(planned["projects"][APPLE]["inventory"])
            self.assertIsNone(audit["projects"][APPLE]["assigned_without_open_pr"])
            self.assertEqual(planned["projects"][BERRY]["inventory"]["ready"], 30)

        # Unscoped external spec hold fails closed with missing_scope.
        _, ext_spec = make_spec(APPLE, "external-99", "attempt-ext")
        self.receipts[APPLE]["specs"]["data"] = [
            SpecRecord(APPLE, "secret-vault", "external-99", "attempt-ext", ext_spec),
        ]
        self.receipts[APPLE]["launches"]["data"] = [
            LaunchRecord(APPLE, "external-99", "attempt-ext", "failed", None),
        ]
        _, planned_ext, audit_ext = reconcile(self.bundle, self.receipts, 60, max_age=20)
        self.assertEqual(planned_ext["projects"][APPLE]["status"], "unknown")
        self.assertIn("missing_scope", audit_ext["projects"][APPLE]["problems"]["specs"])

        # Spec hold on a completed issue fails closed with claimed_and_completed.
        self.bundle["projects"][APPLE]["dispatcher"]["data"]["completed"].append("done-1")
        _, done_spec = make_spec(APPLE, "done-1", "attempt-done")
        self.receipts[APPLE]["specs"]["data"] = [
            SpecRecord(APPLE, "secret-vault", "done-1", "attempt-done", done_spec,
                       writes=("parts/done",)),
        ]
        self.receipts[APPLE]["launches"]["data"] = []
        _, planned_done, audit_done = reconcile(self.bundle, self.receipts, 60, max_age=20)
        self.assertEqual(planned_done["projects"][APPLE]["status"], "unknown")
        self.assertIn("claimed_and_completed", audit_done["projects"][APPLE]["problems"]["dispatcher"])

    def test_spec_age_propagates_to_refill_and_entry_stub_blocks_failed_launch_inference(self):
        _, spec = make_spec(APPLE, "work-06", "attempt-6")
        self.receipts[APPLE]["specs"] = source(
            57, [SpecRecord(APPLE, "secret-vault", "work-06", "attempt-6", spec)],
        )
        # Explicit unavailable worker-entry stub prevents inferring failed_launch from absence.
        self.receipts[APPLE]["entries"]["data"] = [
            EntryRecord(APPLE, "secret-vault", "work-06", "attempt-6", None, None),
        ]
        refill_input, planned, audit = reconcile(self.bundle, self.receipts, 60, max_age=20)
        row = self.by_attempt(audit)[("work-06", "attempt-6")]
        self.assertEqual(row["classification"], "insufficient_evidence")
        self.assertEqual(row["missing_records"], ["worker_entry"])
        # Oldest observation (specs at 57) propagates to scheduling.refill so minute 61 goes unknown.
        self.assertEqual(refill_input["projects"][APPLE]["observed"]["dispatcher"], 57)
        self.assertEqual(planned["projects"][APPLE]["status"], "refill")
        self.assertEqual(preview(refill_input, 61)["projects"][APPLE]["status"], "unknown")

    def test_b1_replaced_attempt_keeps_hold_when_launch_or_entry_feeds_unavailable(self):
        bundle, receipts, minute = demo_scenario()
        for row in bundle["projects"][APPLE]["assignments"]["data"]:
            if row["issue"] == "work-04":
                row["expires"] = 60
        receipts[APPLE]["releases"]["data"].append(
            ReleaseRecord(APPLE, "work-04", "attempt-4b", "dispatcher", 60),
        )
        receipts[APPLE].pop("launches")
        receipts[APPLE].pop("entries")

        _, planned, audit = reconcile(bundle, receipts, minute, max_age=20)
        attempts = self.by_attempt(audit, APPLE)
        self.assertEqual(attempts[("work-04", "attempt-4a")]["classification"], "replaced_attempt")
        self.assertTrue(attempts[("work-04", "attempt-4a")]["hold_preserved"])
        self.assertEqual(attempts[("work-04", "attempt-4a")]["missing_records"],
                         ["launch", "worker_entry"])
        self.assertTrue(audit["projects"][APPLE]["issues"]["work-04"]["held"])
        self.assert_unknown_with_claims(
            planned, audit, "work-00", "work-01", "work-02", "work-03", "work-04", "work-06",
        )

    def test_b2_combined_explicit_and_implicit_replacements_cannot_cycle_or_drop_all_holds(self):
        _, spec_a = make_spec(APPLE, "work-04", "attempt-a", now_sec=104)
        _, spec_b = make_spec(APPLE, "work-04", "attempt-b", now_sec=100)
        self.receipts[APPLE]["specs"]["data"] = [
            SpecRecord(APPLE, "secret-vault", "work-04", "attempt-a", spec_a),
            SpecRecord(APPLE, "secret-vault", "work-04", "attempt-b", spec_b, replaces="attempt-a"),
        ]
        _, planned, audit = reconcile(self.bundle, self.receipts, 60, max_age=20)
        attempts = self.by_attempt(audit)
        self.assertEqual(attempts[("work-04", "attempt-a")]["classification"], "replaced_attempt")
        self.assertEqual(attempts[("work-04", "attempt-a")]["replaced_by"], "attempt-b")
        self.assertEqual(attempts[("work-04", "attempt-b")]["classification"], "failed_launch")
        self.assertIsNone(attempts[("work-04", "attempt-b")]["replaced_by"])
        self.assertTrue(attempts[("work-04", "attempt-b")]["hold_preserved"])
        self.assertEqual(planned["projects"][APPLE]["inventory"]["claimed"], 1)

    def test_b3_expired_assignment_remains_held_when_launch_or_entry_feeds_unavailable(self):
        self.bundle["projects"][APPLE]["assignments"]["data"] = [
            dict(id="attempt-6", issue="work-06", reads=[], writes=["parts/6"], expires=60),
        ]
        self.receipts[APPLE].pop("launches")
        self.receipts[APPLE].pop("entries")

        _, planned, audit = reconcile(self.bundle, self.receipts, 60, max_age=20)
        attempts = self.by_attempt(audit)
        self.assertIn(("work-06", "attempt-6"), attempts)
        row = attempts[("work-06", "attempt-6")]
        self.assertEqual(row["classification"], "insufficient_evidence")
        self.assertTrue(row["hold_preserved"])
        self.assertEqual(row["missing_records"], ["launch", "spec", "worker_entry"])
        self.assert_unknown_with_claims(planned, audit, "work-06")

    def test_s1_failed_launch_requires_trustworthy_entry_absence(self):
        prep, spec = make_spec(APPLE, "work-02", "attempt-2")
        entry = make_entry(APPLE, "work-02", "attempt-2", prep.request, spec)
        self.receipts[APPLE]["specs"]["data"] = [
            SpecRecord(APPLE, "secret-vault", "work-02", "attempt-2", spec),
        ]
        self.receipts[APPLE]["launches"]["data"] = [
            LaunchRecord(APPLE, "work-02", "attempt-2", "failed", None),
        ]
        for label, feed in (
            ("omitted", None),
            ("null_data", source(60, None, complete=True)),
            ("partial", source(60, [], complete=False)),
            ("future_with_entry", source(61, [EntryRecord(
                APPLE, "secret-vault", "work-02", "attempt-2", "launch-2", entry,
            )], complete=True)),
        ):
            with self.subTest(label=label):
                receipts = copy.deepcopy(self.receipts)
                if feed is None:
                    receipts[APPLE].pop("entries")
                else:
                    receipts[APPLE]["entries"] = feed
                _, planned, audit = reconcile(self.bundle, receipts, 60, max_age=20)
                row = self.by_attempt(audit)[("work-02", "attempt-2")]
                self.assertEqual(row["classification"], "insufficient_evidence")
                self.assertIn("worker_entry", row["missing_records"])
                self.assertIn("failed_start", row["reasons"])
                self.assertTrue(row["hold_preserved"])
                self.assert_unknown_with_claims(planned, audit, "work-02")

    def test_s2_future_specs_cannot_confirm_entry_or_drive_replacement(self):
        bundle, receipts, minute = demo_scenario()
        receipts[APPLE]["specs"]["observed"] = 61
        _, planned, audit = reconcile(bundle, receipts, minute, max_age=20)
        attempts = self.by_attempt(audit, APPLE)
        self.assertEqual(attempts[("work-00", "attempt-0")]["classification"], "insufficient_evidence")
        self.assertIn("future_specs", attempts[("work-00", "attempt-0")]["reasons"])
        self.assertIn("spec", attempts[("work-00", "attempt-0")]["missing_records"])
        self.assertEqual(planned["projects"][APPLE]["status"], "unknown")

        # Future specs alone (without an active lease in assignments) cannot drive replacement.
        _, spec_a = make_spec(APPLE, "work-04", "attempt-4a", now_sec=100)
        _, spec_b = make_spec(APPLE, "work-04", "attempt-4b", now_sec=104)
        self.receipts[APPLE]["specs"] = source(61, [
            SpecRecord(APPLE, "secret-vault", "work-04", "attempt-4a", spec_a),
            SpecRecord(APPLE, "secret-vault", "work-04", "attempt-4b", spec_b, replaces="attempt-4a"),
        ])
        _, planned_r, audit_r = reconcile(self.bundle, self.receipts, 60, max_age=20)
        attempts_r = self.by_attempt(audit_r)
        self.assertEqual(attempts_r[("work-04", "attempt-4a")]["classification"],
                         "insufficient_evidence")
        self.assertIsNone(attempts_r[("work-04", "attempt-4a")]["replaced_by"])
        self.assertTrue(attempts_r[("work-04", "attempt-4a")]["hold_preserved"])
        self.assertEqual(planned_r["projects"][APPLE]["status"], "unknown")

    def test_s3_equivalent_spec_redeliveries_are_order_independent(self):
        prep100, spec100 = make_spec(APPLE, "work-00", "attempt-0", now_sec=100, cached_at=95)
        _, spec106 = make_spec(APPLE, "work-00", "attempt-0", now_sec=106, cached_at=95)
        self.assertEqual(spec100, spec106)
        entry = make_entry(APPLE, "work-00", "attempt-0", prep100.request, spec100, now_sec=105)
        self.receipts[APPLE]["launches"]["data"] = [
            LaunchRecord(APPLE, "work-00", "attempt-0", "started", "launch-0"),
        ]
        self.receipts[APPLE]["entries"]["data"] = [
            EntryRecord(APPLE, "secret-vault", "work-00", "attempt-0", "launch-0", entry),
        ]
        rec100 = SpecRecord(APPLE, "secret-vault", "work-00", "attempt-0", spec100)
        rec106 = SpecRecord(APPLE, "secret-vault", "work-00", "attempt-0", spec106)

        results = []
        for ordered in ([rec100, rec106], [rec106, rec100]):
            receipts = copy.deepcopy(self.receipts)
            receipts[APPLE]["specs"]["data"] = ordered
            _, _, audit = reconcile(self.bundle, receipts, 60, max_age=20)
            results.append(self.by_attempt(audit)[("work-00", "attempt-0")])
        self.assertEqual(results[0]["classification"], "confirmed_entry")
        self.assertEqual(results[0], results[1])

    def test_s4_missing_record_diagnostics_identify_only_the_deficient_feed(self):
        _, spec = make_spec(APPLE, "work-06", "attempt-6")
        self.receipts[APPLE]["specs"] = source(
            60, [SpecRecord(APPLE, "secret-vault", "work-06", "attempt-6", spec)],
        )
        self.receipts[APPLE]["launches"] = source(60, [])
        self.receipts[APPLE]["entries"] = source(59, [])

        _, _, audit = reconcile(self.bundle, self.receipts, 60, max_age=20)
        row = self.by_attempt(audit)[("work-06", "attempt-6")]
        self.assertEqual(row["classification"], "insufficient_evidence")
        self.assertEqual(row["missing_records"], ["worker_entry"])

    def test_s5_unrelated_pr_cannot_hide_missing_receipt_scope(self):
        _, ext_spec = make_spec(APPLE, "external-99", "attempt-ext")
        self.bundle["projects"][APPLE]["prs"]["data"] = [
            dict(id="pr-99", issue="external-99", reads=[], writes=["parts/20"]),
        ]
        self.receipts[APPLE]["specs"]["data"] = [
            SpecRecord(APPLE, "secret-vault", "external-99", "attempt-ext", ext_spec),
        ]
        self.receipts[APPLE]["launches"]["data"] = [
            LaunchRecord(APPLE, "external-99", "attempt-ext", "failed", None),
        ]
        _, planned, audit = reconcile(self.bundle, self.receipts, 60, max_age=20)
        self.assertEqual(planned["projects"][APPLE]["status"], "unknown")
        self.assertIn("missing_scope", audit["projects"][APPLE]["problems"]["specs"])

    def test_s6_release_freshness_propagates_to_exported_refill_input(self):
        _, spec = make_spec(APPLE, "work-05", "attempt-5")
        for key in ("dispatcher", "assignments", "prs"):
            self.bundle["projects"][APPLE][key]["observed"] = 60
        self.receipts[APPLE]["specs"] = source(
            60, [SpecRecord(APPLE, "secret-vault", "work-05", "attempt-5", spec)],
        )
        self.receipts[APPLE]["launches"] = source(
            60, [LaunchRecord(APPLE, "work-05", "attempt-5", "failed", None)],
        )
        self.receipts[APPLE]["entries"] = source(60, [])
        self.receipts[APPLE]["releases"] = source(
            57, [ReleaseRecord(APPLE, "work-05", "attempt-5", "dispatcher", 57)],
        )

        refill_input, planned_60, _ = reconcile(self.bundle, self.receipts, 60, max_age=20)
        self.assertEqual(planned_60["projects"][APPLE]["inventory"]["ready"], 30)
        self.assertEqual(refill_input["projects"][APPLE]["observed"]["dispatcher"], 57)
        # Replaying exported refill_input at minute 61 rejects the now-stale release feed.
        self.assertEqual(preview(refill_input, 61)["projects"][APPLE]["status"], "unknown")

    def test_s7_pr_only_claims_appear_in_issue_level_audit_counts(self):
        self.bundle["projects"][APPLE]["prs"]["data"] = [
            dict(id="pr-1", issue="work-00", reads=[], writes=["parts/0"]),
        ]
        _, planned, audit = reconcile(self.bundle, self.receipts, 60, max_age=20)
        self.assertEqual(planned["projects"][APPLE]["inventory"]["claimed"], 1)
        counts = audit["projects"][APPLE]["counts"]["issues"]
        self.assertEqual(counts["total"], 1)
        self.assertEqual(counts["held"], 1)
        self.assertEqual(counts["insufficient_evidence"], 1)
        issue_row = audit["projects"][APPLE]["issues"]["work-00"]
        self.assertTrue(issue_row["held"])
        self.assertTrue(issue_row["has_open_pr"])
        self.assertEqual(issue_row["hold_sources"], ["prs"])
        self.assertEqual(issue_row["missing_records"],
                         ["attempt", "spec", "launch", "worker_entry"])

    def test_r2_b1_partial_or_colliding_launch_cannot_discharge_replaced_attempt(self):
        _, spec_a = make_spec(APPLE, "work-04", "attempt-a", now_sec=100)
        _, spec_b = make_spec(APPLE, "work-04", "attempt-b", now_sec=104)
        self.receipts[APPLE]["specs"]["data"] = [
            SpecRecord(APPLE, "secret-vault", "work-04", "attempt-a", spec_a),
            SpecRecord(APPLE, "secret-vault", "work-04", "attempt-b", spec_b, replaces="attempt-a"),
        ]
        self.receipts[APPLE]["releases"]["data"] = [
            ReleaseRecord(APPLE, "work-04", "attempt-b", "dispatcher", 60),
        ]
        # Partial launches feed with failed launch on attempt-a must preserve hold.
        self.receipts[APPLE]["launches"] = source(
            60, [LaunchRecord(APPLE, "work-04", "attempt-a", "failed", None)], complete=False,
        )
        _, planned_p, audit_p = reconcile(self.bundle, self.receipts, 60, max_age=20)
        self.assertTrue(self.by_attempt(audit_p)[("work-04", "attempt-a")]["hold_preserved"])
        self.assert_unknown_with_claims(planned_p, audit_p, "work-04")

        # Colliding launch_id on failed launch of attempt-a must also preserve hold.
        self.receipts[APPLE]["launches"] = source(
            60, [
                LaunchRecord(APPLE, "work-04", "attempt-a", "failed", "shared-lid"),
                LaunchRecord(APPLE, "work-05", "attempt-5", "started", "shared-lid"),
            ], complete=True,
        )
        _, planned_c, audit_c = reconcile(self.bundle, self.receipts, 60, max_age=20)
        self.assertTrue(self.by_attempt(audit_c)[("work-04", "attempt-a")]["hold_preserved"])
        self.assertNotIn("work-04", planned_c["projects"][APPLE]["inventory"]["ready_issues"])

    def test_r2_b2_invalid_replacement_or_ambiguous_spec_cannot_discharge_hold(self):
        # Apple attempt-a has valid spec; Apple attempt-b wraps a Berry spec with replaces="attempt-a".
        _, spec_a = make_spec(APPLE, "work-04", "attempt-a", now_sec=100)
        _, berry_spec_b = make_spec(BERRY, "work-04", "attempt-b", now_sec=104)
        self.receipts[APPLE]["specs"]["data"] = [
            SpecRecord(APPLE, "secret-vault", "work-04", "attempt-a", spec_a),
            SpecRecord(APPLE, "secret-vault", "work-04", "attempt-b", berry_spec_b,
                       replaces="attempt-a"),
        ]
        self.receipts[APPLE]["releases"]["data"] = [
            ReleaseRecord(APPLE, "work-04", "attempt-b", "dispatcher", 60),
        ]
        _, planned, audit = reconcile(self.bundle, self.receipts, 60, max_age=20)
        attempts = self.by_attempt(audit)
        self.assertNotEqual(attempts[("work-04", "attempt-a")]["classification"], "replaced_attempt")
        self.assertTrue(attempts[("work-04", "attempt-a")]["hold_preserved"])
        self.assertNotIn("work-04", planned["projects"][APPLE]["inventory"]["ready_issues"])
        self.assertEqual(planned["projects"][APPLE]["inventory"]["claimed"], 1)

        # Ambiguous duplicate specs on attempt-a must NOT weaken observation-time requirements.
        _, spec_a_alt = make_spec(APPLE, "work-04", "attempt-a", now_sec=100, checksum="snap-other")
        self.receipts[APPLE]["specs"] = source(60, [
            SpecRecord(APPLE, "secret-vault", "work-04", "attempt-a", spec_a),
            SpecRecord(APPLE, "secret-vault", "work-04", "attempt-a", spec_a_alt),
        ])
        self.receipts[APPLE]["launches"] = source(59, [])
        self.receipts[APPLE]["entries"] = source(59, [])
        self.receipts[APPLE]["releases"] = source(60, [])
        _, planned_amb, audit_amb = reconcile(self.bundle, self.receipts, 60, max_age=20)
        row_amb = self.by_attempt(audit_amb)[("work-04", "attempt-a")]
        self.assertEqual(row_amb["classification"], "insufficient_evidence")
        self.assertIn("ambiguous_spec", row_amb["reasons"])
        self.assertEqual(row_amb["missing_records"], ["launch", "worker_entry"])
        self.assertTrue(row_amb["hold_preserved"])
        self.assertEqual(planned_amb["projects"][APPLE]["inventory"]["claimed"], 1)

    def test_r2_b3_receipt_feeds_predating_expired_assignment_cannot_discard_hold(self):
        self.bundle["projects"][APPLE]["assignments"] = source(
            59, [dict(id="attempt-6", issue="work-06", reads=[], writes=["parts/6"], expires=60)],
        )
        # Complete, fresh feeds observed at 57 (or 59 < expires=60) predate lease expiry -> keep hold!
        for feed_min in (57, 59):
            with self.subTest(feed_min=feed_min):
                receipts = {
                    APPLE: dict(
                        specs=source(feed_min, []),
                        launches=source(feed_min, []),
                        entries=source(feed_min, []),
                        releases=source(60, []),
                    ),
                    BERRY: empty_receipts(),
                }
                _, planned, audit = reconcile(self.bundle, receipts, 60, max_age=20)
                attempts = self.by_attempt(audit)
                self.assertIn(("work-06", "attempt-6"), attempts)
                self.assertTrue(attempts[("work-06", "attempt-6")]["hold_preserved"])
                self.assertEqual(attempts[("work-06", "attempt-6")]["missing_records"],
                                 ["launch", "spec", "worker_entry"])
                self.assertNotIn("work-06", planned["projects"][APPLE]["inventory"]["ready_issues"])
                self.assertEqual(planned["projects"][APPLE]["inventory"]["claimed"], 1)

        # Complete feeds observed at minute 60 (>= max(59, expires=60)) verify absence -> ready!
        _, planned_ok, audit_ok = reconcile(self.bundle, self.receipts, 60, max_age=20)
        self.assertNotIn(("work-06", "attempt-6"), self.by_attempt(audit_ok))
        self.assertIn("work-06", planned_ok["projects"][APPLE]["inventory"]["ready_issues"])

    def test_r2_s1_equivalent_entry_redeliveries_are_order_independent(self):
        prep100, spec100 = make_spec(APPLE, "work-00", "attempt-0", now_sec=100, cached_at=95)
        _, spec102 = make_spec(APPLE, "work-00", "attempt-0", now_sec=102, cached_at=95)
        _, spec106 = make_spec(APPLE, "work-00", "attempt-0", now_sec=106, cached_at=95)
        entry100 = make_entry(APPLE, "work-00", "attempt-0", prep100.request, spec100, now_sec=105)
        entry102 = make_entry(APPLE, "work-00", "attempt-0", prep100.request, spec102, now_sec=105)
        entry106 = make_entry(APPLE, "work-00", "attempt-0", prep100.request, spec106, now_sec=105)
        self.receipts[APPLE]["specs"]["data"] = [
            SpecRecord(APPLE, "secret-vault", "work-00", "attempt-0", spec100),
        ]
        self.receipts[APPLE]["launches"]["data"] = [
            LaunchRecord(APPLE, "work-00", "attempt-0", "started", "launch-0"),
        ]
        rec100 = EntryRecord(APPLE, "secret-vault", "work-00", "attempt-0", "launch-0", entry100)
        rec102 = EntryRecord(APPLE, "secret-vault", "work-00", "attempt-0", "launch-0", entry102)
        rec106 = EntryRecord(APPLE, "secret-vault", "work-00", "attempt-0", "launch-0", entry106)

        # Contradictory origin validity (100 valid vs 106 invalid for entered_at=105) -> ambiguous in both orders.
        contradictory = []
        for ordered in ([rec100, rec106], [rec106, rec100]):
            receipts = copy.deepcopy(self.receipts)
            receipts[APPLE]["entries"]["data"] = ordered
            _, _, audit = reconcile(self.bundle, receipts, 60, max_age=20)
            contradictory.append(self.by_attempt(audit)[("work-00", "attempt-0")])
        self.assertEqual(contradictory[0]["classification"], "insufficient_evidence")
        self.assertIn("ambiguous_entry", contradictory[0]["reasons"])
        self.assertEqual(contradictory[0], contradictory[1])

        # Equivalent valid origins (100 and 102, both <= entered_at=105) -> confirmed_entry in both orders.
        equivalent = []
        for ordered in ([rec100, rec102], [rec102, rec100]):
            receipts = copy.deepcopy(self.receipts)
            receipts[APPLE]["entries"]["data"] = ordered
            _, _, audit = reconcile(self.bundle, receipts, 60, max_age=20)
            equivalent.append(self.by_attempt(audit)[("work-00", "attempt-0")])
        self.assertEqual(equivalent[0]["classification"], "confirmed_entry")
        self.assertEqual(equivalent[0], equivalent[1])

    def test_r2_s2_future_feed_in_other_repo_cannot_invalidate_current_confirmation(self):
        prep_a, spec_a = make_spec(APPLE, "work-00", "attempt-0")
        entry_a = make_entry(APPLE, "work-00", "attempt-0", prep_a.request, spec_a)
        prep_b, spec_b = make_spec(BERRY, "work-00", "attempt-0")
        entry_b = make_entry(BERRY, "work-00", "attempt-0", prep_b.request, spec_b)
        self.receipts[APPLE]["specs"]["data"] = [
            SpecRecord(APPLE, "secret-vault", "work-00", "attempt-0", spec_a),
        ]
        self.receipts[APPLE]["launches"]["data"] = [
            LaunchRecord(APPLE, "work-00", "attempt-0", "started", "launch-0"),
        ]
        self.receipts[APPLE]["entries"]["data"] = [
            EntryRecord(APPLE, "secret-vault", "work-00", "attempt-0", "launch-0", entry_a),
        ]
        # Berry has the same launch_id in future launches and future entries (minute 61 at now=60).
        self.receipts[BERRY]["launches"] = source(
            61, [LaunchRecord(BERRY, "work-00", "attempt-0", "started", "launch-0")],
        )
        self.receipts[BERRY]["entries"] = source(
            61, [EntryRecord(BERRY, "secret-vault", "work-00", "attempt-0", "launch-0", entry_b)],
        )

        _, _, audit = reconcile(self.bundle, self.receipts, 60, max_age=20)
        apple_row = self.by_attempt(audit, APPLE)[("work-00", "attempt-0")]
        self.assertEqual(apple_row["classification"], "confirmed_entry")
        self.assertNotIn("launch_identity_collision", apple_row["reasons"])

    def test_r2_s3_external_claims_separated_from_open_queue_held_counts(self):
        self.bundle["projects"][APPLE]["prs"]["data"] = [
            dict(id="pr-ext", issue="external-99", reads=[], writes=["parts/20"]),
        ]
        _, planned, audit = reconcile(self.bundle, self.receipts, 60, max_age=20)
        stock = planned["projects"][APPLE]["inventory"]
        counts = audit["projects"][APPLE]["counts"]["issues"]
        self.assertEqual(stock["claimed"], 0)
        self.assertEqual(counts["held"], 1)
        self.assertEqual(counts["held_in_queue"], 0)
        self.assertEqual(counts["held_external"], 1)
        self.assertEqual(counts["held_in_queue"], stock["claimed"])
        self.assertFalse(audit["projects"][APPLE]["issues"]["external-99"]["in_queue"])
        self.assertEqual(stock["excluded"]["work-20"]["reasons"], ["conflicts_with_claim"])

    def test_r3_b1_explicit_replacement_enforces_expired_assignment_cutoff(self):
        _, spec_b = make_spec(APPLE, "work-04", "attempt-b", now_sec=104)
        self.bundle["projects"][APPLE]["assignments"] = source(
            59, [dict(id="attempt-a", issue="work-04", reads=[], writes=["parts/4"], expires=60)],
        )
        self.receipts[APPLE]["specs"] = source(
            60, [SpecRecord(APPLE, "secret-vault", "work-04", "attempt-b", spec_b,
                            replaces="attempt-a")],
        )
        # Complete, empty launch/entry feeds at minute 59 predate attempt-a's expiry at 60.
        self.receipts[APPLE]["launches"] = source(59, [])
        self.receipts[APPLE]["entries"] = source(59, [])
        self.receipts[APPLE]["releases"] = source(
            60, [ReleaseRecord(APPLE, "work-04", "attempt-b", "dispatcher", 60)],
        )

        _, planned, audit = reconcile(self.bundle, self.receipts, 60, max_age=20)
        row_a = self.by_attempt(audit)[("work-04", "attempt-a")]
        self.assertEqual(row_a["classification"], "replaced_attempt")
        self.assertTrue(row_a["hold_preserved"])
        self.assertEqual(row_a["missing_records"], ["launch", "spec", "worker_entry"])
        self.assertNotIn("work-04", planned["projects"][APPLE]["inventory"]["ready_issues"])
        self.assertEqual(planned["projects"][APPLE]["inventory"]["claimed"], 1)

    def test_r3_b2_historical_spec_rerender_cannot_discharge_newer_unreleased_attempt(self):
        # Historical attempt A was released; re-rendering A at second 106 cannot supersede B (104).
        _, spec_a_rerender = make_spec(APPLE, "work-04", "attempt-a", now_sec=106, cached_at=95)
        _, spec_b = make_spec(APPLE, "work-04", "attempt-b", now_sec=104, cached_at=95)
        self.receipts[APPLE]["specs"]["data"] = [
            SpecRecord(APPLE, "secret-vault", "work-04", "attempt-a", spec_a_rerender),
            SpecRecord(APPLE, "secret-vault", "work-04", "attempt-b", spec_b),
        ]
        self.receipts[APPLE]["releases"]["data"] = [
            ReleaseRecord(APPLE, "work-04", "attempt-a", "dispatcher", 60),
        ]

        _, planned, audit = reconcile(self.bundle, self.receipts, 60, max_age=20)
        attempts = self.by_attempt(audit)
        self.assertEqual(attempts[("work-04", "attempt-b")]["classification"], "failed_launch")
        self.assertIsNone(attempts[("work-04", "attempt-b")]["replaced_by"])
        self.assertTrue(attempts[("work-04", "attempt-b")]["hold_preserved"])
        self.assertNotIn("work-04", planned["projects"][APPLE]["inventory"]["ready_issues"])
        self.assertEqual(planned["projects"][APPLE]["inventory"]["claimed"], 1)

    def test_r3_s2_unavailable_prs_feed_yields_unknown_has_open_pr(self):
        bundle, receipts, minute = demo_scenario()
        # Positive PR on work-01 alongside partial/stale prs feed stays True, while absent
        # work-00 reports None; future/omitted/null prs report None for all issues.
        variants = [
            ("omitted", None, False),
            ("null_data", source(60, None, complete=True), False),
            ("partial", source(60, [dict(id="pr-1", issue="work-01", reads=[], writes=["parts/1"])],
                               complete=False), True),
            ("stale", source(56, [dict(id="pr-1", issue="work-01", reads=[], writes=["parts/1"])],
                             complete=True), True),
            ("future", source(61, [dict(id="pr-1", issue="work-01", reads=[], writes=["parts/1"])],
                              complete=True), False),
        ]
        for label, feed, positive_work01 in variants:
            with self.subTest(label=label):
                b = copy.deepcopy(bundle)
                if feed is None:
                    b["projects"][APPLE].pop("prs")
                else:
                    b["projects"][APPLE]["prs"] = feed
                _, _, audit = reconcile(b, receipts, minute, max_age=20)
                attempts = self.by_attempt(audit, APPLE)
                issues = audit["projects"][APPLE]["issues"]
                self.assertIsNone(attempts[("work-00", "attempt-0")]["has_open_pr"])
                self.assertIsNone(issues["work-00"]["has_open_pr"])
                expected_w1 = True if positive_work01 else None
                self.assertEqual(attempts[("work-01", "attempt-1")]["has_open_pr"], expected_w1)
                self.assertEqual(issues["work-01"]["has_open_pr"], expected_w1)

    def test_r3_s3_missing_spec_observed_time_blocks_failed_launch_classification(self):
        _, spec = make_spec(APPLE, "work-06", "attempt-6")
        self.receipts[APPLE]["specs"] = source(
            None, [SpecRecord(APPLE, "secret-vault", "work-06", "attempt-6", spec)],
        )
        self.receipts[APPLE]["launches"] = source(60, [])
        self.receipts[APPLE]["entries"] = source(60, [])

        _, planned, audit = reconcile(self.bundle, self.receipts, 60, max_age=20)
        row = self.by_attempt(audit)[("work-06", "attempt-6")]
        self.assertEqual(row["classification"], "insufficient_evidence")
        self.assertEqual(row["missing_records"], ["launch", "worker_entry"])
        self.assertTrue(row["hold_preserved"])
        self.assertEqual(planned["projects"][APPLE]["status"], "unknown")

    def test_r3_s4_conflicting_entry_redeliveries_produce_identical_audit_in_both_orders(self):
        prep, spec = make_spec(APPLE, "work-00", "attempt-0")
        entry = make_entry(APPLE, "work-00", "attempt-0", prep.request, spec)
        self.receipts[APPLE]["specs"]["data"] = [
            SpecRecord(APPLE, "secret-vault", "work-00", "attempt-0", spec),
        ]
        # Another Apple issue holds launch-b so one of the two conflicting entries collides.
        self.receipts[APPLE]["launches"]["data"] = [
            LaunchRecord(APPLE, "work-09", "attempt-9", "started", "launch-b"),
        ]
        rec_a = EntryRecord(APPLE, "secret-vault", "work-00", "attempt-0", "launch-a", entry)
        rec_b = EntryRecord(APPLE, "secret-vault", "work-00", "attempt-0", "launch-b", entry)

        audits = []
        for ordered in ([rec_a, rec_b], [rec_b, rec_a]):
            receipts = copy.deepcopy(self.receipts)
            receipts[APPLE]["entries"]["data"] = ordered
            _, _, audit = reconcile(self.bundle, receipts, 60, max_age=20)
            audits.append(audit)
        self.assertEqual(audits[0], audits[1])
        row = self.by_attempt(audits[0])[("work-00", "attempt-0")]
        self.assertEqual(row["classification"], "insufficient_evidence")
        self.assertIsNone(row["launch_id"])
        self.assertIn("ambiguous_entry", row["reasons"])
        self.assertIn("launch_identity_collision", row["reasons"])

    def test_r4_b1_explicit_replacement_enforces_expiry_cutoff_on_each_feed_independently(self):
        _, spec_b = make_spec(APPLE, "work-04", "attempt-b", now_sec=104)
        self.bundle["projects"][APPLE]["assignments"] = source(
            59, [dict(id="attempt-a", issue="work-04", reads=[], writes=["parts/4"], expires=60)],
        )
        # Vary each feed (specs, launches, entries) independently at minute 59 (< expires=60)
        # while the other two are at minute 60 -> attempt-a must stay held in all three cases.
        for lag_feed, expected_missing in (
            ("specs", "spec"),
            ("launches", "launch"),
            ("entries", "worker_entry"),
        ):
            with self.subTest(lag_feed=lag_feed):
                obs = dict(specs=60, launches=60, entries=60)
                obs[lag_feed] = 59
                receipts = {
                    APPLE: dict(
                        specs=source(obs["specs"], [
                            SpecRecord(APPLE, "secret-vault", "work-04", "attempt-b", spec_b,
                                       replaces="attempt-a"),
                        ]),
                        launches=source(obs["launches"], []),
                        entries=source(obs["entries"], []),
                        releases=source(60, [
                            ReleaseRecord(APPLE, "work-04", "attempt-b", "dispatcher", 60),
                        ]),
                    ),
                    BERRY: empty_receipts(),
                }
                _, planned, audit = reconcile(self.bundle, receipts, 60, max_age=20)
                row_a = self.by_attempt(audit)[("work-04", "attempt-a")]
                self.assertEqual(row_a["classification"], "replaced_attempt")
                self.assertTrue(row_a["hold_preserved"])
                self.assertIn(expected_missing, row_a["missing_records"])
                self.assertNotIn("work-04", planned["projects"][APPLE]["inventory"]["ready_issues"])
                self.assertEqual(planned["projects"][APPLE]["inventory"]["claimed"], 1)

        # Once all three feeds reach minute 60 (>= cutoff 60), handoff succeeds and work-04 is ready.
        receipts_ok = {
            APPLE: dict(
                specs=source(60, [
                    SpecRecord(APPLE, "secret-vault", "work-04", "attempt-b", spec_b,
                               replaces="attempt-a"),
                ]),
                launches=source(60, []),
                entries=source(60, []),
                releases=source(60, [ReleaseRecord(APPLE, "work-04", "attempt-b", "dispatcher", 60)]),
            ),
            BERRY: empty_receipts(),
        }
        _, planned_ok, audit_ok = reconcile(self.bundle, receipts_ok, 60, max_age=20)
        self.assertFalse(self.by_attempt(audit_ok)[("work-04", "attempt-a")]["hold_preserved"])
        self.assertIn("work-04", planned_ok["projects"][APPLE]["inventory"]["ready_issues"])

        # A failed launch recorded before the expiry cutoff (minute 59 < 60) also keeps the hold.
        receipts_early_fail = copy.deepcopy(receipts_ok)
        receipts_early_fail[APPLE]["launches"] = source(
            59, [LaunchRecord(APPLE, "work-04", "attempt-a", "failed", None)],
        )
        _, planned_ef, audit_ef = reconcile(self.bundle, receipts_early_fail, 60, max_age=20)
        row_ef = self.by_attempt(audit_ef)[("work-04", "attempt-a")]
        self.assertTrue(row_ef["hold_preserved"])
        self.assertIn("launch", row_ef["missing_records"])
        self.assertNotIn("work-04", planned_ef["projects"][APPLE]["inventory"]["ready_issues"])

    def test_r4_b2_older_active_lease_cannot_supersede_newer_unreleased_spec_or_drop_scope(self):
        _, spec_b = make_spec(APPLE, "work-04", "attempt-b", now_sec=104)
        self.bundle["projects"][APPLE]["assignments"] = source(
            59, [dict(id="attempt-a", issue="work-04", reads=[], writes=["parts/4"], expires=65)],
        )
        self.receipts[APPLE]["specs"] = source(
            60, [SpecRecord(APPLE, "secret-vault", "work-04", "attempt-b", spec_b,
                            writes=("parts/7",))],
        )
        self.receipts[APPLE]["launches"] = source(60, [])
        self.receipts[APPLE]["entries"] = source(60, [])

        _, planned, audit = reconcile(self.bundle, self.receipts, 60, max_age=20)
        row_b = self.by_attempt(audit)[("work-04", "attempt-b")]
        self.assertEqual(row_b["classification"], "failed_launch")
        self.assertIsNone(row_b["replaced_by"])
        self.assertTrue(row_b["hold_preserved"])
        stock = planned["projects"][APPLE]["inventory"]
        self.assertEqual(stock["claimed"], 1)
        self.assertEqual(stock["excluded"]["work-07"]["reasons"], ["conflicts_with_claim"])
        self.assertNotIn("work-07", stock["ready_issues"])

    def test_r4_b3_predecessor_referenced_only_via_replaces_is_audited_and_held_when_unverified(self):
        _, spec_b = make_spec(APPLE, "work-04", "attempt-b", now_sec=104)
        self.receipts[APPLE] = dict(
            specs=source(60, [
                SpecRecord(APPLE, "secret-vault", "work-04", "attempt-b", spec_b,
                           replaces="attempt-a"),
            ]),
            launches=None,
            entries=None,
            releases=source(60, [ReleaseRecord(APPLE, "work-04", "attempt-b", "dispatcher", 60)]),
        )

        _, planned, audit = reconcile(self.bundle, self.receipts, 60, max_age=20)
        attempts = self.by_attempt(audit)
        self.assertIn(("work-04", "attempt-a"), attempts)
        row_a = attempts[("work-04", "attempt-a")]
        self.assertEqual(row_a["classification"], "replaced_attempt")
        self.assertEqual(row_a["replaced_by"], "attempt-b")
        self.assertTrue(row_a["hold_preserved"])
        self.assertEqual(row_a["missing_records"], ["launch", "spec", "worker_entry"])
        self.assert_unknown_with_claims(planned, audit, "work-04")

    def test_r4_s1_ambiguous_launches_on_replaced_attempt_produce_identical_audit_in_both_orders(self):
        _, spec_a = make_spec(APPLE, "work-04", "attempt-a", now_sec=100)
        _, spec_b = make_spec(APPLE, "work-04", "attempt-b", now_sec=104)
        self.receipts[APPLE]["specs"]["data"] = [
            SpecRecord(APPLE, "secret-vault", "work-04", "attempt-a", spec_a),
            SpecRecord(APPLE, "secret-vault", "work-04", "attempt-b", spec_b, replaces="attempt-a"),
        ]
        started = LaunchRecord(APPLE, "work-04", "attempt-a", "started", "launch-a")
        failed = LaunchRecord(APPLE, "work-04", "attempt-a", "failed", "launch-a")

        audits = []
        for ordered in ([started, failed], [failed, started]):
            receipts = copy.deepcopy(self.receipts)
            receipts[APPLE]["launches"] = source(60, ordered, complete=False)
            _, _, audit = reconcile(self.bundle, receipts, 60, max_age=20)
            audits.append(audit)
        self.assertEqual(audits[0], audits[1])
        row_a = self.by_attempt(audits[0])[("work-04", "attempt-a")]
        self.assertEqual(row_a["classification"], "replaced_attempt")
        self.assertTrue(row_a["hold_preserved"])
        self.assertIn("ambiguous_launch", row_a["reasons"])
        self.assertIsNone(row_a["launch_id"])

    def test_r4_s2_missing_launch_identity_still_reports_unavailable_worker_entry(self):
        _, spec = make_spec(APPLE, "work-00", "attempt-0")
        self.receipts[APPLE]["specs"]["data"] = [
            SpecRecord(APPLE, "secret-vault", "work-00", "attempt-0", spec),
        ]
        self.receipts[APPLE]["launches"]["data"] = [
            LaunchRecord(APPLE, "work-00", "attempt-0", "started", None),
        ]
        self.receipts[APPLE].pop("entries")

        _, _, audit = reconcile(self.bundle, self.receipts, 60, max_age=20)
        row = self.by_attempt(audit)[("work-00", "attempt-0")]
        self.assertEqual(row["classification"], "insufficient_evidence")
        self.assertEqual(row["missing_records"], ["launch_identity", "worker_entry"])

    def test_untrusted_successor_preserves_every_named_predecessor_until_release(self):
        _, spec = make_spec(APPLE, "work-04", "attempt-b")
        _, foreign = make_spec(BERRY, "work-04", "attempt-b")
        retry = SpecRecord(APPLE, "secret-vault", "work-04", "attempt-b", spec,
                           replaces="attempt-a")
        for case, records, predecessors in (
            ("invalid", [replace(retry, spec=foreign)], ["attempt-a"]),
            ("ambiguous", [retry, replace(retry, writes=("parts/4",))], ["attempt-a"]),
            ("different edges", [retry, replace(retry, replaces="attempt-c")],
             ["attempt-a", "attempt-c"]),
        ):
            with self.subTest(case=case):
                feeds = self.receipts[APPLE]
                feeds["specs"] = source(60, records)
                feeds["releases"] = source(60, [
                    ReleaseRecord(APPLE, "work-04", "attempt-b", "dispatcher", 60),
                ])
                _, planned, audit = reconcile(self.bundle, self.receipts, 60)
                issue = audit["projects"][APPLE]["issues"]["work-04"]
                self.assertEqual(issue["held_attempts"], predecessors)
                self.assertEqual(issue["replaced_attempts"], [])
                stock = planned["projects"][APPLE]["inventory"]
                self.assertEqual(stock["excluded"]["work-04"]["category"], "claimed")
                self.assertEqual(stock["claimed"], 1)

                feeds["releases"]["data"].extend(
                    ReleaseRecord(APPLE, "work-04", attempt, "dispatcher", 60)
                    for attempt in predecessors
                )
                _, released, _ = reconcile(self.bundle, self.receipts, 60)
                self.assertIn("work-04", released["projects"][APPLE]["inventory"]["ready_issues"])

    def test_launch_or_entry_alone_requires_complete_fresh_inventory(self):
        prep, spec = make_spec(APPLE, "work-06", "attempt-6")
        entry = make_entry(APPLE, "work-06", "attempt-6", prep.request, spec)
        for name, record in (
            ("launches", LaunchRecord(APPLE, "work-06", "attempt-6", "started", "launch-6")),
            ("entries", EntryRecord(APPLE, "secret-vault", "work-06", "attempt-6", "launch-6", entry)),
        ):
            feeds = self.receipts[APPLE] = empty_receipts()
            feeds[name] = source(60, [record])
            _, planned, audit = reconcile(self.bundle, self.receipts, 60)
            self.assertTrue(self.by_attempt(audit)[("work-06", "attempt-6")]["hold_preserved"])
            stock = planned["projects"][APPLE]["inventory"]
            self.assertEqual(stock["excluded"]["work-06"]["category"], "claimed")

            for reason, feed in (
                ("missing", None), ("missing", source(60, None)),
                ("partial", source(60, [], complete=False)),
                ("stale", source(56, [])), ("future", source(61, [])),
            ):
                with self.subTest(name=name, feed=feed):
                    if feed is None:
                        del feeds[name]
                    else:
                        feeds[name] = feed
                    exported, planned, audit = reconcile(self.bundle, self.receipts, 60)
                    self.assertEqual(audit["projects"][APPLE]["problems"][name], [reason])
                    self.assert_unknown_with_claims(planned, audit)
                    self.assertIsNone(exported["projects"][APPLE]["dispatcher"])
                    self.assertEqual(planned["projects"][BERRY]["inventory"]["ready"], 30)

            # Even a verified empty feed must expire on replay.
            with self.subTest(name=name, replay=True):
                feeds[name] = source(57, [])
                exported, planned, _ = reconcile(self.bundle, self.receipts, 60)
                self.assertIn("work-06", planned["projects"][APPLE]["inventory"]["ready_issues"])
                self.assertEqual(exported["projects"][APPLE]["observed"]["dispatcher"], 57)
                self.assertEqual(preview(exported, 61)["projects"][APPLE]["status"], "unknown")

    def test_unscoped_hold_cannot_change_another_issues_handoff_by_sort_order(self):
        _, spec = make_spec(APPLE, "work-04", "attempt-b")
        self.receipts[APPLE]["specs"]["data"] = [
            SpecRecord(APPLE, "secret-vault", "work-04", "attempt-b", spec, replaces="attempt-a"),
        ]
        _, _, baseline = reconcile(self.bundle, self.receipts, 60)
        expected = self.by_attempt(baseline)[("work-04", "attempt-a")]
        self.assertFalse(expected["hold_preserved"])
        for issue in ("aaa-unscoped", "zzz-unscoped"):
            with self.subTest(issue=issue):
                self.receipts[APPLE]["launches"]["data"] = [
                    LaunchRecord(APPLE, issue, "attempt-x", "started", "launch-x"),
                ]
                _, planned, audit = reconcile(self.bundle, self.receipts, 60)
                self.assertEqual(planned["projects"][APPLE]["status"], "unknown")
                self.assertEqual(audit["projects"][APPLE]["problems"]["specs"], ["missing_scope"])
                self.assertEqual(self.by_attempt(audit)[("work-04", "attempt-a")], expected)

    def test_privacy_boundaries_omit_digests_vaults_and_brief_text(self):
        prep, spec = make_spec(APPLE, "work-00", "attempt-0", vault="private-vault-marker")
        entry = make_entry(APPLE, "work-00", "attempt-0", prep.request, spec,
                           vault="private-vault-marker")
        self.bundle["projects"][APPLE]["assignments"]["data"] = [
            dict(id="attempt-0", issue="work-00", reads=[], writes=["parts/0"], expires=65),
        ]
        self.receipts[APPLE]["specs"]["data"] = [
            SpecRecord(APPLE, "private-vault-marker", "work-00", "attempt-0", spec),
        ]
        self.receipts[APPLE]["launches"]["data"] = [
            LaunchRecord(APPLE, "work-00", "attempt-0", "started", "launch-0"),
        ]
        self.receipts[APPLE]["entries"]["data"] = [
            EntryRecord(APPLE, "private-vault-marker", "work-00", "attempt-0", "launch-0", entry),
        ]

        refill_input, planned, audit = reconcile(self.bundle, self.receipts, 60, max_age=20)
        serialized = json.dumps(dict(refill=refill_input, planned=planned, audit=audit))
        for secret in (
            "private-vault-marker",
            spec.scope,
            spec.evidence,
            spec.assignment,
            entry.scope,
            entry.assignment,
            evidence_demo.REVIEW.checksum,
            evidence_demo.TABLE,
            prep.brief.text,
        ):
            self.assertNotIn(secret, serialized)
            self.assertNotIn(secret, repr((refill_input, planned, audit)))

    def test_duplicate_redelivery_vs_conflicting_duplicates_and_validation_errors(self):
        prep, spec = make_spec(APPLE, "work-00", "attempt-0")
        entry = make_entry(APPLE, "work-00", "attempt-0", prep.request, spec)
        rec_s = SpecRecord(APPLE, "secret-vault", "work-00", "attempt-0", spec)
        rec_l = LaunchRecord(APPLE, "work-00", "attempt-0", "started", "launch-0")
        rec_e = EntryRecord(APPLE, "secret-vault", "work-00", "attempt-0", "launch-0", entry)

        # Identical redeliveries are idempotent.
        self.receipts[APPLE]["specs"]["data"] = [rec_s, rec_s]
        self.receipts[APPLE]["launches"]["data"] = [rec_l, rec_l]
        self.receipts[APPLE]["entries"]["data"] = [rec_e, rec_e]
        _, _, audit_dup = reconcile(self.bundle, self.receipts, 60, max_age=20)
        self.assertEqual(self.by_attempt(audit_dup)[("work-00", "attempt-0")]["classification"],
                         "confirmed_entry")

        # Conflicting duplicate launch records force insufficient_evidence.
        self.receipts[APPLE]["launches"]["data"] = [
            rec_l, LaunchRecord(APPLE, "work-00", "attempt-0", "failed", "launch-0"),
        ]
        _, _, audit_conflict = reconcile(self.bundle, self.receipts, 60, max_age=20)
        row = self.by_attempt(audit_conflict)[("work-00", "attempt-0")]
        self.assertEqual(row["classification"], "insufficient_evidence")
        self.assertIn("ambiguous_launch", row["reasons"])

        # Malformed inputs fail closed with ValueError.
        with self.assertRaises(ValueError):
            reconcile(self.bundle, self.receipts, 60, max_age=-1)
        with self.assertRaises(ValueError):
            reconcile(self.bundle, self.receipts, 60, max_age=True)
        with self.assertRaises(ValueError):
            reconcile(self.bundle, {**self.receipts, "demo/unknown": empty_receipts()}, 60)

        bad_repo = copy.deepcopy(self.receipts)
        bad_repo[BERRY]["specs"]["data"] = [rec_s]
        with self.assertRaises(ValueError):
            reconcile(self.bundle, bad_repo, 60)

        bad_status = copy.deepcopy(self.receipts)
        bad_status[APPLE]["launches"]["data"] = [LaunchRecord(APPLE, "work-00", "attempt-0", "running", "l")]
        with self.assertRaises(ValueError):
            reconcile(self.bundle, bad_status, 60)

        bad_path = copy.deepcopy(self.receipts)
        bad_path[APPLE]["specs"]["data"] = [
            SpecRecord(APPLE, "secret-vault", "work-00", "attempt-0", spec, writes=("../escape",)),
        ]
        with self.assertRaises(ValueError):
            reconcile(self.bundle, bad_path, 60)

        # Replacement cycle rejected.
        _, spec_x = make_spec(APPLE, "work-00", "attempt-x")
        _, spec_y = make_spec(APPLE, "work-00", "attempt-y")
        cyclic = copy.deepcopy(self.receipts)
        cyclic[APPLE]["specs"]["data"] = [
            SpecRecord(APPLE, "secret-vault", "work-00", "attempt-x", spec_x, replaces="attempt-y"),
            SpecRecord(APPLE, "secret-vault", "work-00", "attempt-y", spec_y, replaces="attempt-x"),
        ]
        with self.assertRaises(ValueError):
            reconcile(self.bundle, cyclic, 60)


class ReconcileCommand(unittest.TestCase):
    def test_cli_feeds_stock_refill_and_refuses_audit_overwrite(self):
        with TemporaryDirectory() as home:
            def run(module, *args):
                return subprocess.run(
                    [sys.executable, "-m", module, *args],
                    text=True, capture_output=True, env=dict(os.environ, HOME=home),
                )

            audit_path, refill_path = Path(home) / "audit.json", Path(home) / "refill.json"
            reconciled = run("integrations.queue_export.reconcile", "--audit", str(audit_path))
            self.assertEqual(reconciled.returncode, 0, reconciled.stderr)
            self.assertEqual(audit_path.stat().st_mode & 0o077, 0)
            audit = json.loads(audit_path.read_text(encoding="utf-8"))
            self.assertEqual(audit["minute"], 60)
            self.assertEqual(audit["projects"][APPLE]["counts"]["issues"]["held"], 6)

            refill_path.write_text(reconciled.stdout, encoding="utf-8")
            planned = run("scheduling.refill", str(refill_path), "--minute", "60", "--json")
            self.assertEqual(planned.returncode, 0, planned.stderr)
            report = json.loads(planned.stdout)
            self.assertEqual(report["projects"][APPLE]["inventory"]["claimed"], 6)
            self.assertEqual(report["projects"][APPLE]["inventory"]["ready"], 24)
            self.assertEqual(report["projects"][APPLE]["deficit"], 6)
            self.assertEqual(report["projects"][BERRY]["inventory"]["claimed"], 1)
            self.assertEqual(report["projects"][BERRY]["inventory"]["ready"], 29)

            # At minute 62 the synthetic PR snapshot (minute 58) is four minutes old -> unknown.
            stale = run("scheduling.refill", str(refill_path), "--minute", "62", "--json")
            self.assertEqual(stale.returncode, 0, stale.stderr)
            stale_report = json.loads(stale.stdout)
            for repo in (APPLE, BERRY):
                self.assertEqual(stale_report["projects"][repo]["status"], "unknown")
                self.assertIsNone(stale_report["projects"][repo]["deficit"])
                self.assertEqual(stale_report["projects"][repo]["unknown"],
                                 dict(dispatcher="stale"))

            # Refuses to overwrite an existing audit file.
            again = run("integrations.queue_export.reconcile", "--audit", str(audit_path))
            self.assertEqual((again.returncode, again.stdout), (2, ""))

            # Rejects invalid max-age without creating the audit file.
            audit_path.unlink()
            bad = run("integrations.queue_export.reconcile", "--audit", str(audit_path),
                      "--max-age", "-1")
            self.assertEqual((bad.returncode, bad.stdout), (2, ""))
            self.assertFalse(audit_path.exists())
