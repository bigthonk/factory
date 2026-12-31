"""Hand-counted cases for the friction ranking. All data is invented."""
import copy
import json
import os
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from integrations.exograph.audit_export import opaque
from metrics.handoff_audit.inputs import load
from metrics.memory.report import InputError
from metrics.product_feedback import __main__ as cli
from metrics.product_feedback.friction import build
from metrics.product_feedback.render import to_markdown
from metrics.product_feedback.sources import read_lines

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = Path(__file__).with_name("fixtures")
ARGS = ["--project", "demo", "--export", str(FIXTURES / "export.json"),
        "--labels", str(FIXTURES / "labels.jsonl"), "--reviews", str(FIXTURES / "reviews.jsonl")]


def digest(value, field=None):
    """Replace names the way the exporter does."""
    if isinstance(value, dict):
        return {k: digest(v, k) for k, v in value.items()}
    if isinstance(value, list):
        return [digest(v, field) for v in value]
    fixed = field in ("kind", "memory", "task", "size", "risk", "status")
    return opaque("p1", value) if isinstance(value, str) and not fixed else value


class Log:
    """Build a small export. Each issue gets its own ten minutes."""

    def __init__(self):
        self.events, self.memory, self.audit, self.labels, self.reviews = [], [], [], [], []
        self.clock = 0

    def add(self, stream, kind, issue=None, **extra):
        rows = getattr(self, stream)
        row = dict(id=f"{stream}{len(rows) + 1}", minute=self.clock, kind=kind, **extra)
        if issue:
            row["issue"] = issue
        rows.append(row)
        return row

    def attempt(self, issue, number=1, failures=(), status="ok", model="m", memory="on"):
        name = f"{issue}-{number}"
        self.clock += 1
        self.add("events", "started", issue, attempt=name)
        self.add("memory", "assigned", issue, attempt=name, worker="worker-" + issue, memory=memory,
                 model=model, task="fix", size="small", risk="low")
        if status:
            self.add("memory", "lookup", issue, attempt=name, status=status, ms=None, tokens=None,
                     evidence=["note"] if status == "ok" else [])
        if failures is not None:
            self.add("memory", "failures", issue, attempt=name, failures=list(failures))
        self.clock += 1
        self.add("events", "stopped", issue, attempt=name)

    def accept(self, issue):
        self.clock += 1
        self.add("events", "landed", issue, change=issue + "-change")
        self.add("events", "accepted", issue, changes=[issue + "-change"])

    def simple(self, *issues, **extra):
        for issue in issues:
            self.attempt(issue, **extra)
            self.accept(issue)

    def group(self, failure="lost", stage="handoff", capability="write"):
        self.add("labels", "failure", failure=failure, stage=stage, capability=capability)

    def cause(self, issue, cause="product", failure="lost", basis="reproduced", evidence=("outside",), by="triager"):
        return self.add("labels", "cause", issue, failure=failure, cause=cause, basis=basis,
                        evidence=list(evidence), by=by)

    def use(self, *issues, stage="handoff", capability="write"):
        for issue in issues:
            self.add("labels", "used", issue, attempt=issue + "-1", stage=stage, capability=capability)

    def review(self, issue, status=None, **rating):
        finding = dict(dict(id="f1", severity="blocker", scope="in", claim="Private words"), **rating)
        self.add("reviews", "started", issue, author="worker-" + issue, revision="r1")
        self.add("reviews", "review", issue, reviewer="reviewer", revision="r1", findings=[finding])
        if status == "dismissed":
            self.add("reviews", "adjudication", issue, adjudicator="judge", revision="r1",
                     decisions=[dict(id="f1", decision="dismiss", reason="Private reason")])

    def report(self, **extra):
        project = dict(events=self.events, memory=self.memory, audit=self.audit)
        return build(project, self.labels, self.reviews, **extra)

    def find(self, stage="handoff", capability="write", **extra):
        return next(g for g in self.report(**extra)["ranking"]
                    if (g["stage"], g["capability"]) == (stage, capability))


class Recurrence(unittest.TestCase):
    def setUp(self):
        self.log = Log()
        self.log.group()

    def test_retries_on_one_issue_count_once(self):
        for number in range(1, 6):
            self.log.attempt("a", number, ["lost"])
        self.log.accept("a")
        group = self.log.find()
        self.assertEqual((group["evidence"], group["issues"]["affected"]), ("not_recurring", 1))
        self.assertEqual(group["failures"][0]["attempts"], 5)
        self.assertEqual(group["failures"][0]["rework"]["retries"]["total"], 4)

    def test_redelivered_rows_change_nothing(self):
        self.log.simple("a", "b", failures=["lost"])
        before = self.log.report()["ranking"]
        self.log.memory += copy.deepcopy(self.log.memory)
        self.log.labels += copy.deepcopy(self.log.labels)
        self.assertEqual(self.log.report()["ranking"], before)

    def test_same_failure_across_clients_is_recurring_without_a_cause(self):
        self.log.simple("a", failures=["lost"], model="m1")
        self.log.simple("b", failures=["lost"], model="m2")
        self.log.simple("c", failures=["lost"], model="m2")
        for issue, client in (("a", "one"), ("b", "two")):
            self.log.add("labels", "client", issue, attempt=issue + "-1", client=client)
        group = self.log.find()
        failure = group["failures"][0]
        self.assertEqual(group["evidence"], "recurring_open")
        self.assertEqual(failure["clients"], dict(distinct=2, missing_attempts=1))
        self.assertEqual(failure["models"], dict(distinct=2, missing_attempts=0))
        self.assertEqual(failure["causes"], dict(product=0, setup=0, orchestration=0, unknown=3))

    def test_two_clients_on_one_issue_are_still_one_issue(self):
        self.log.attempt("a", 1, ["lost"], model="m1")
        self.log.attempt("a", 2, ["lost"], model="m2")
        self.log.accept("a")
        for number, client in ((1, "one"), (2, "two")):
            self.log.add("labels", "client", "a", attempt=f"a-{number}", client=client)
        group = self.log.find()
        self.assertEqual((group["evidence"], group["issues"]["affected"]), ("not_recurring", 1))
        self.assertEqual(group["failures"][0]["clients"], dict(distinct=2, missing_attempts=0))

    def test_different_failures_never_add_up(self):
        self.log.group("garbled")
        self.log.simple("a", failures=["lost"])
        self.log.simple("b", failures=["garbled"])
        group = self.log.find()
        self.assertEqual((group["evidence"], group["issues"]["affected"]), ("not_recurring", 2))
        self.assertIn("| handoff / write | Not recurring | 2 |", to_markdown(self.log.report()))

    def test_worker_and_review_exports_join(self):
        self.log.simple("a", failures=["lost"])
        self.log.simple("b")
        self.log.review("b")
        self.log.add("labels", "finding", "b", finding="f1", failure="lost")
        group = self.log.find()
        self.assertEqual(group["evidence"], "recurring_open")
        self.assertEqual(group["failures"][0]["references"][1]["rows"], {"reviews": [2], "labels": [2]})
        self.assertEqual(group["failures"][0]["rework"]["reviews"], 1)
        # The worker log now has the same review. It is still one.
        self.log.add("events", "review", "b", change="b-change")
        self.assertEqual(self.log.find()["failures"][0]["rework"]["reviews"], 1)

    def test_only_qualifying_reports_support_a_finding(self):
        self.log.simple("a")
        self.log.review("a", severity="nit")
        for _ in range(5):
            self.log.reviews.append(dict(self.log.reviews[-1], id=f"again{len(self.log.reviews)}"))
        self.log.reviews[-1]["findings"] = [dict(self.log.reviews[-1]["findings"][0], severity="blocker")]
        self.log.add("labels", "finding", "a", finding="f1", failure="lost")
        self.assertEqual(self.log.find()["failures"][0]["references"][0]["rows"], {"reviews": [7], "labels": [2]})

    def test_open_issues_count_by_group(self):
        self.log.group("garbled")
        self.log.simple("a", failures=["lost"])
        self.log.attempt("b", failures=["garbled"])
        self.log.attempt("c", failures=["mystery"])
        self.assertEqual(self.log.find()["open_issues"], 1)

    def test_dismissed_and_minor_findings_do_not_count(self):
        for rating in (dict(status="dismissed"), dict(severity="nit"), dict(scope="out")):
            with self.subTest(rating):
                log = Log()
                log.group()
                log.simple("a")
                log.review("a", **rating)
                log.add("labels", "finding", "a", finding="f1", failure="lost")
                report = log.report(review_limit=1)
                self.assertEqual((report["ranking"], report["gaps"]["unlabelled_findings"]), ([], 0))


class Outcomes(unittest.TestCase):
    def setUp(self):
        self.log = Log()
        self.log.group()
        self.log.attempt("a", 1, ["lost"])

    def test_open_abandoned_resumed_and_accepted(self):
        self.assertEqual(self.log.report()["issues"], dict(accepted=0, abandoned=0, open=1))
        self.assertEqual((self.log.report()["ranking"], self.log.report()["open_with_a_named_failure"]), ([], 1))
        self.log.add("labels", "abandoned", "a")
        self.assertEqual(self.log.find()["failures"][0]["references"][0]["outcome"], "abandoned")
        self.log.attempt("a", 2)
        self.assertEqual(self.log.report()["issues"]["open"], 1)
        self.log.accept("a")
        self.assertEqual(self.log.report()["issues"]["accepted"], 1)

    def test_reopened_stays_closed_and_is_shown(self):
        self.log.accept("a")
        self.log.add("events", "reopened", "a")
        failure = self.log.find()["failures"][0]
        self.assertEqual((failure["references"][0]["outcome"], failure["rework"]["reopened"]), ("accepted", 1))
        self.log.add("labels", "abandoned", "a")
        self.assertEqual(self.log.report()["issues"]["abandoned"], 1)

    def test_abandoning_a_standing_acceptance_is_refused(self):
        self.log.accept("a")
        self.log.add("labels", "abandoned", "a")
        with self.assertRaisesRegex(ValueError, "labels row 2"):
            self.log.report()

    def test_a_later_delivery_outlives_an_earlier_abandonment(self):
        self.log.add("labels", "abandoned", "a")
        self.log.accept("a")
        self.assertEqual(self.log.report()["issues"]["accepted"], 1)
        self.log.clock += 1
        self.log.add("events", "reopened", "a")
        self.assertEqual(self.log.report()["issues"]["accepted"], 1)
        # Given up again after the reopen, then delivered and reopened once more.
        self.log.clock += 1
        self.log.labels[-1] = dict(self.log.labels[-1], minute=self.log.clock)
        self.assertEqual(self.log.report()["issues"]["abandoned"], 1)
        self.log.clock += 1
        self.log.add("events", "accepted", "a", changes=["a-change"])
        self.log.add("events", "reopened", "a")
        self.assertEqual(self.log.report()["issues"]["accepted"], 1)

    def test_abandoning_an_acceptance_that_stood_then_is_refused(self):
        self.log.accept("a")
        self.log.add("labels", "abandoned", "a")
        self.log.clock += 1
        self.log.add("events", "reopened", "a")
        with self.assertRaisesRegex(ValueError, "labels row 2"):
            self.log.report()

    def test_capture_cutoff(self):
        self.log.accept("a")
        self.log.memory[-1]["captured"] = 50
        self.assertEqual(self.log.report(as_of=49)["ranking"], [])
        self.assertEqual(self.log.report(as_of=49)["closed"]["incomplete_without_failure"], 1)
        self.assertEqual(len(self.log.report(as_of=50)["ranking"]), 1)


class Causes(unittest.TestCase):
    def setUp(self):
        self.log = Log()
        self.log.group()
        self.log.attempt("a", 1, ["lost"])
        self.log.attempt("a", 2, ["lost"])
        self.log.accept("a")
        self.log.simple("b", failures=["lost"])
        self.log.add("events", "failed", "b", change="b-change")
        self.log.review("b")

    def reasons(self):
        group = self.log.find()
        return group["evidence"], [(r["cause"], r["reason"]) for r in group["failures"][0]["references"]]

    def test_nothing_is_inferred(self):
        self.assertEqual(self.reasons(), ("recurring_open", [("unknown", "not_assessed")] * 2))

    def test_symptoms_cannot_support_a_cause(self):
        # A retry, its start, a failure row, a failed check, a review and another label.
        self.log.cause("a", evidence=["a-2", "events3", "memory3"])
        self.log.cause("b", evidence=[self.log.events[-1]["id"], "reviews2", "labels1"])
        self.assertEqual(self.reasons(), ("recurring_open", [("unknown", "symptoms_only")] * 2))
        self.log.cause("a", evidence=["a-2", "controlled-run"])
        self.assertEqual(self.reasons()[1][0], ("product", None))

    def test_names_from_the_inputs_are_not_outside_evidence(self):
        # Issue, worker, landed change, finding, failure and memory note.
        for name in ("b", "worker-b", "b-change", "f1", "lost", "note"):
            with self.subTest(name):
                self.setUp()
                self.log.cause("b", evidence=[name])
                self.assertEqual(self.reasons()[1][1], ("unknown", "symptoms_only"))

    def test_either_form_of_a_digested_name_is_a_symptom(self):
        self.log.labels, plain = [], self.log.labels
        project = digest(dict(events=self.log.events, memory=self.log.memory, audit=[]))
        for evidence, cause in (("a-2", "unknown"), (opaque("p1", "a-2"), "unknown"), ("outside", "product")):
            self.log.labels = plain[:]
            self.log.cause("a", evidence=[evidence])
            group = build(project, self.log.labels, digest="p1")["ranking"][0]
            self.assertEqual(group["failures"][0]["references"][0]["cause"], cause)

    def test_case_does_not_make_a_worker_or_event_external(self):
        self.log.memory[0]["worker"] = "Worker-B"
        self.log.memory[6]["worker"] = "another"
        self.log.events[0]["id"] = "EvEnT-One"
        plain = dict(events=self.log.events, memory=self.log.memory, audit=[])
        for label, reason in ((dict(by="worker-b"), "self_assessed"),
                              (dict(evidence=["worker-b"]), "symptoms_only"),
                              (dict(evidence=["event-ONE"]), "symptoms_only")):
            with self.subTest(label):
                self.log.labels = self.log.labels[:1]
                self.log.cause("a", **label)
                for bundle, project in ((plain, None), (digest(plain), "p1")):
                    report = build(bundle, self.log.labels, digest=project)
                    ref = report["ranking"][0]["failures"][0]["references"][0]
                    self.assertEqual((ref["cause"], ref["reason"]), ("unknown", reason))

    def test_unverifiable_digest_comparisons_cannot_support_a_cause(self):
        self.log.memory[0]["worker"] = "LongMixedCaseWorker"
        self.log.events[0]["id"] = "LongMixedCaseEvent"
        project = digest(dict(events=self.log.events, memory=self.log.memory, audit=[]))
        for digested in (False, True):
            with self.subTest(digested=digested):
                self.log.labels = self.log.labels[:1]
                worker, event = "longmixedcaseworker", "longmixedcaseevent"
                self.log.cause("a", by=opaque("p1", worker) if digested else worker)
                self.log.cause("b", evidence=[opaque("p1", event) if digested else event])
                group = build(project, self.log.labels, digest="p1")["ranking"][0]
                self.assertEqual(group["evidence"], "recurring_open")
                self.assertEqual([r["reason"] for r in group["failures"][0]["references"]],
                                 ["name_unverified", "name_unverified"])

    def test_a_worker_named_like_a_lookup_failure_gets_no_exception(self):
        for row in self.log.memory:
            if row.get("worker") == "worker-a":
                row["worker"] = "lookup-denied"
        project, plain = digest(dict(events=self.log.events, memory=self.log.memory, audit=[])), self.log.labels
        for by in ("lookup-denied", opaque("p1", "lookup-denied")):
            self.log.labels = plain[:]
            self.log.cause("a", by=by)
            group = build(project, self.log.labels, digest="p1")["ranking"][0]
            self.assertEqual(group["failures"][0]["references"][0]["reason"], "self_assessed")

    def test_either_form_of_a_review_or_label_name_is_a_symptom(self):
        project, plain = digest(dict(events=self.log.events, memory=self.log.memory, audit=[])), self.log.labels
        # The last is a lookup status, which the exporter leaves as it is.
        for value in ("f1", "reviews2", "labels1", "reviewer", "ok"):
            for evidence in (value, value.upper(), opaque("p1", value)):
                with self.subTest(value, digested=evidence != value):
                    self.log.labels = plain[:]
                    self.log.cause("a", evidence=[evidence])
                    group = build(project, self.log.labels, self.log.reviews, "p1")["ranking"][0]
                    self.assertEqual(group["failures"][0]["references"][0]["reason"], "symptoms_only")

    def test_a_later_review_author_cannot_assess_in_either_form(self):
        self.log.add("reviews", "revised", "b", author="Second", revision="r2")
        project, plain = digest(dict(events=self.log.events, memory=self.log.memory, audit=[])), self.log.labels
        for by in ("Second", "second", opaque("p1", "Second"), opaque("p1", "second")):
            self.log.labels = plain[:]
            self.log.cause("b", by=by)
            group = build(project, self.log.labels, self.log.reviews, "p1")["ranking"][0]
            self.assertEqual(group["failures"][0]["references"][1]["reason"], "self_assessed")

    def test_later_rows_do_not_change_an_earlier_report(self):
        self.log.cause("a")
        now = self.log.clock
        before = self.log.report(as_of=now)
        self.log.clock += 1
        self.log.add("labels", "client", "a", attempt="a-1", client="outside")
        self.log.add("events", "started", "outside", attempt="outside")
        self.log.add("reviews", "started", "outside", author="outside", revision="r1")
        self.assertEqual(self.log.report(as_of=now), before)
        self.assertEqual(self.reasons()[1][0], ("unknown", "symptoms_only"))

    def test_a_worker_cannot_assess_its_own_issue(self):
        self.log.cause("a", by="worker-a")
        self.assertEqual(self.reasons()[1][0], ("unknown", "self_assessed"))

    def test_an_unrecorded_worker_leaves_independence_unknown(self):
        self.log.memory = [r for r in self.log.memory if r["kind"] != "assigned"]
        self.log.cause("a")
        # The review export still names the author of b.
        self.log.cause("b", by="Worker-B")
        self.assertEqual(self.reasons()[1], [("unknown", "worker_unknown"), ("unknown", "self_assessed")])

    def test_one_known_worker_does_not_vouch_for_the_others(self):
        self.log.review("a")
        self.log.cause("a", by="second-worker")
        self.assertEqual(self.reasons()[1][0], ("product", None))
        # The second attempt loses its assignment. The review export names the first worker only.
        self.log.memory = [r for r in self.log.memory if (r["kind"], r["attempt"]) != ("assigned", "a-2")]
        self.assertEqual(self.reasons()[1][0], ("unknown", "worker_unknown"))

    def test_disagreement_stays_unknown(self):
        self.log.cause("a")
        self.log.cause("a", "setup", by="second")
        self.assertEqual(self.reasons()[1][0], ("unknown", "contested"))
        rows = self.log.find()["failures"][0]["references"][0]["rows"]
        self.assertEqual(rows, {"memory": [3, 6], "set_aside_labels": [2, 3]})

    def test_cause_references_survive_five_set_aside_assessments(self):
        for _ in range(4):
            self.log.cause("a", evidence=["a-2"])
        self.log.cause("a", by="worker-a")
        self.log.cause("a", evidence=["repro-1"])
        report = self.log.report()
        ref = report["ranking"][0]["failures"][0]["references"][0]
        self.assertEqual((ref["cause"], ref["basis"]), ("product", ["reproduced"]))
        self.assertEqual(ref["rows"], {"memory": [3, 6], "cause_labels": [7],
                                       "set_aside_labels": [2, 3, 4, 5, 6]})
        self.assertIn("cause labels 7; set aside labels 2, 3, 4, 5, 6", to_markdown(report))

    def test_product_evidence_needs_two_issues(self):
        self.log.cause("a")
        self.assertEqual(self.reasons()[0], "recurring_open")
        self.log.cause("b", basis="compared")
        self.assertEqual(self.reasons()[0], "recurring_product")

    def test_setup_and_orchestration_stay_apart_from_product(self):
        self.log.cause("a", "setup")
        self.log.cause("b", "orchestration")
        group = self.log.find()
        self.assertEqual(group["evidence"], "recurring_other")
        self.assertEqual(group["failures"][0]["causes"], dict(product=0, setup=1, orchestration=1, unknown=0))

    def test_a_cause_needs_evidence(self):
        self.log.cause("a", evidence=[])
        with self.assertRaises(ValueError):
            self.log.report()


class Outage(unittest.TestCase):
    def test_product_assessments_do_not_promote_the_outage(self):
        log = Log()
        log.simple("a", "b", status="unavailable")
        log.simple("c", status="timeout")
        for issue in "ab":
            log.cause(issue, failure="lookup-outage")
        group = log.find("lookup", "search")
        failure = group["failures"][0]
        self.assertEqual(failure["causes"]["product"], 2)
        self.assertEqual((group["evidence"], failure["evidence"]), ("recurring_other", "recurring_other"))

    def test_an_outage_is_not_product_friction(self):
        log = Log()
        log.simple("a", "b", status="unavailable")
        log.simple("c", status="timeout")
        log.simple("d")
        log.simple("e", status="no_hits")
        group = log.find("lookup", "search")
        self.assertEqual((group["evidence"], group["failures"][0]["during_outage"]), ("recurring_other", 3))
        # An empty result is an answer, not a failure.
        self.assertEqual(group["issues"], dict(affected=3, clear=2, incomplete=0, use_unknown=0))
        self.assertEqual(group["failures"][0]["causes"]["unknown"], 3)

    def test_a_denied_lookup_is_not_an_outage(self):
        log = Log()
        log.simple("a", "b", status="denied")
        self.assertEqual(log.find("lookup", "search")["evidence"], "recurring_open")

    def test_a_failed_connection_counts_as_an_outage(self):
        log = Log()
        for issue in "ab":
            log.simple(issue, status=None)
            log.add("audit", "outcome", issue, attempt=issue + "-1", connected=False)
        group = log.find("lookup", "search")
        self.assertEqual((group["evidence"], group["failures"][0]["references"][0]["rows"]),
                         ("recurring_other", {"audit": [1]}))

    def test_an_outage_does_not_excuse_other_failures(self):
        log = Log()
        log.group()
        log.simple("a", "b", failures=["lost"], status="timeout")
        group = log.find()
        self.assertEqual((group["evidence"], group["failures"][0]["during_outage"]), ("recurring_open", 2))

    def test_only_the_outage_itself_ranks_as_an_outage(self):
        log = Log()
        log.group("wrong-results", "lookup", "search")
        log.simple("a", "b", failures=["wrong-results"], status="timeout")
        group = log.find("lookup", "search")
        self.assertEqual([f["evidence"] for f in group["failures"]], ["recurring_open", "recurring_other"])


class Missing(unittest.TestCase):
    def setUp(self):
        self.log = Log()
        self.log.group()
        self.log.simple("a", failures=["lost"])

    def counts(self):
        return list(self.log.find()["issues"].values())

    def test_each_closed_issue_lands_in_one_column(self):
        self.log.simple("clear", "idle")
        self.log.simple("silent", failures=None)
        self.log.use("clear", "silent")
        self.assertEqual(self.counts(), [1, 1, 1, 1])
        closed = self.log.report()["closed"]
        self.assertEqual((closed["recorded_without_failure"], closed["incomplete_without_failure"]), (2, 1))

    def test_one_silent_retry_is_enough_to_leave_it_incomplete(self):
        self.log.attempt("b", 1)
        self.log.attempt("b", 2, failures=None)
        self.log.accept("b")
        self.log.use("b")
        self.assertEqual(self.counts(), [1, 0, 1, 0])

    def test_no_recorded_start_is_not_a_negative_result(self):
        self.log.accept("b")
        self.log.add("events", "passed", "c", change="c-change")
        self.log.simple("c")
        self.log.use("c")
        self.assertEqual(self.counts(), [1, 0, 1, 1])
        closed = self.log.report()["closed"]
        self.assertEqual((closed["recorded_without_failure"], closed["incomplete_without_failure"]), (0, 2))

    def test_unnamed_failures_and_unseen_reviews_are_not_clear(self):
        self.log.simple("check", "outcome", "finding", "review")
        self.log.use("check", "outcome", "finding", "review")
        self.assertEqual(self.counts(), [1, 4, 0, 0])
        self.log.add("events", "failed", "check", change="check-change")
        self.log.add("audit", "outcome", "outcome", attempt="outcome-1", failed=True)
        self.log.review("finding")
        self.log.add("events", "review", "review", change="review-change")
        self.assertEqual(self.counts(), [1, 0, 4, 0])
        report = self.log.report()
        self.assertEqual((report["closed"]["unnamed_failure"], report["gaps"]["unlabelled_findings"]), (3, 1))

    def test_an_outage_does_not_explain_a_failed_check(self):
        self.log.simple("b", status="timeout")
        self.log.use("b")
        self.assertEqual(self.counts(), [1, 1, 0, 0])
        self.log.add("events", "failed", "b", change="b-change")
        self.assertEqual(self.counts(), [1, 0, 1, 0])

    def test_a_named_failure_does_not_explain_a_failed_check(self):
        self.log.group("expired", "prepare", "access")
        self.log.attempt("b", 1, ["expired"])
        self.log.attempt("b", 2)
        self.log.accept("b")
        self.log.use("b")
        self.assertEqual(self.counts(), [1, 1, 0, 0])
        self.log.add("events", "failed", "b", change="b-change")
        self.assertEqual(self.counts(), [1, 0, 1, 0])

    def test_a_check_that_failed_only_in_the_review_export(self):
        self.log.simple("b")
        self.log.use("b")
        self.log.add("reviews", "started", "b", author="worker-b", revision="r1")
        self.assertEqual(self.counts(), [1, 1, 0, 0])
        self.log.add("reviews", "failed", "b", revision="r1")
        self.assertEqual(self.counts(), [1, 0, 1, 0])

    def test_a_missing_lookup_leaves_every_group_incomplete(self):
        self.log.simple("b", status=None)
        self.log.use("b")
        self.assertEqual(self.counts(), [1, 0, 1, 0])
        self.assertEqual(self.log.find()["failures"][0]["counterexamples"], [])

    def test_a_requested_revision_or_reopen_is_not_a_clear_result(self):
        self.log.simple("b")
        self.log.use("b")
        self.log.add("audit", "outcome", "b", attempt="b-1", review_rework=0)
        self.assertEqual(self.counts(), [1, 1, 0, 0])
        self.log.audit[-1]["review_rework"] = 1
        self.assertEqual(self.counts(), [1, 0, 1, 0])
        self.log.audit.clear()
        self.assertEqual(self.counts(), [1, 1, 0, 0])
        self.log.add("events", "reopened", "b")
        self.assertEqual(self.counts(), [1, 0, 1, 0])

    def test_reviews_match_by_minute_and_not_by_number(self):
        self.log.simple("b")
        self.log.use("b")
        self.log.add("reviews", "started", "b", author="worker-b", revision="r1")
        self.log.add("reviews", "review", "b", reviewer="reviewer", revision="r1", findings=[])
        self.log.add("events", "review", "b", change="b-change")
        self.assertEqual(self.counts(), [1, 1, 0, 0])
        self.log.events[-1]["minute"] += 1
        self.assertEqual(self.counts(), [1, 0, 1, 0])

    def test_an_attempt_the_job_log_lacks_is_not_clear(self):
        self.log.attempt("b", 1)
        self.log.attempt("b", 2, ["lost"])
        self.log.accept("b")
        self.log.use("b")
        self.log.cause("a")
        for event in self.log.events:
            if event.get("attempt") == "b-2":
                event["captured"] = 50
        self.assertEqual(list(self.log.find(as_of=49)["issues"].values()), [2, 0, 0, 0])
        self.assertEqual(self.counts(), [2, 0, 0, 0])
        self.log.memory[-1]["captured"] = 50
        self.assertEqual(list(self.log.find(as_of=49)["issues"].values()), [1, 0, 1, 0])

    def test_unmatched_failure_rows_count_on_known_issues_without_proving_a_cause(self):
        self.log.simple("b")
        self.log.add("memory", "failures", "b", attempt="b-2", failures=["lost", "lost"])
        self.log.add("memory", "failures", "absent", attempt="c-1", failures=["lost"])
        self.log.cause("b")
        report = self.log.report()
        self.assertEqual(report["gaps"]["memory_rows_without_an_attempt"], 2)
        self.assertEqual(report["closed"]["with_a_named_failure"], 2)
        failure = report["ranking"][0]["failures"][0]
        self.assertEqual((failure["evidence"], failure["issues"]["affected"]), ("recurring_open", 2))
        ref = failure["references"][1]
        self.assertEqual((ref["issue"], ref["rows"]["memory"], ref["reason"]), ("issue-2", [7], "worker_unknown"))

    def test_lookup_failures_also_count_when_the_attempt_is_missing(self):
        self.log.simple("b")
        self.log.add("memory", "lookup", "a", attempt="a-2", status="timeout", ms=None, tokens=None, evidence=[])
        self.log.add("audit", "outcome", "b", attempt="b-2", connected=False)
        failure = self.log.find("lookup", "search")["failures"][0]
        self.assertEqual((failure["issues"]["affected"], failure["during_outage"]), (2, 2))
        self.assertEqual([r["rows"] for r in failure["references"]], [{"memory": [7]}, {"audit": [1]}])

    def test_a_label_about_something_missing_is_not_clear(self):
        self.log.simple("b")
        self.log.use("b")
        rows = [
            ("client", dict(attempt="b-2", client="two")),
            ("used", dict(attempt="b-2", stage="work", capability="build")),
            ("finding", dict(finding="f9", failure="lost")),
            ("cause", dict(failure="lost", cause="setup", basis="fixed", evidence=["outside"], by="triager")),
        ]
        for kind, extra in rows:
            with self.subTest(kind):
                self.assertEqual(self.counts(), [1, 1, 0, 0])
                self.log.add("labels", kind, "b", **extra)
                self.assertEqual(self.counts(), [1, 0, 1, 0])
                self.log.labels.pop()

    def test_an_unrecorded_attempt_leaves_independence_unknown(self):
        self.log.cause("a")
        self.assertEqual(self.log.find()["failures"][0]["causes"]["product"], 1)
        self.log.add("labels", "client", "a", attempt="a-2", client="two")
        self.assertEqual(self.log.find()["failures"][0]["references"][0]["reason"], "worker_unknown")

    def test_a_review_author_without_an_assignment_is_not_clear(self):
        self.log.simple("b")
        self.log.use("b")
        self.log.add("reviews", "started", "b", author="Worker-B", revision="r1")
        self.assertEqual(self.counts(), [1, 1, 0, 0])
        self.log.add("reviews", "revised", "b", author="someone-else", revision="r2")
        self.assertEqual(self.counts(), [1, 0, 1, 0])

    def test_an_unfinished_attempt_is_not_clear(self):
        self.log.simple("b")
        self.log.use("b")
        self.log.events = [e for e in self.log.events if (e["kind"], e["issue"]) != ("stopped", "b")]
        self.assertEqual(self.counts(), [1, 0, 1, 0])

    def test_a_missing_assignment_leaves_a_control_incomplete(self):
        self.log.simple("b")
        self.log.use("b")
        self.log.memory = [r for r in self.log.memory if (r["kind"], r["issue"]) != ("assigned", "b")]
        self.assertEqual(self.counts(), [1, 0, 1, 0])

    def test_counterexamples_are_named(self):
        self.log.group("garbled")
        self.log.simple("b")
        self.log.simple("c", failures=["garbled"])
        self.log.simple("d", failures=None)
        self.log.use("b", "c", "d")
        group = self.log.find()
        self.assertEqual({f["failure"]: f["counterexamples"] for f in group["failures"]},
                         {"failure-1": ["issue-2", "issue-3"], "failure-2": ["issue-1", "issue-2"]})
        self.assertIn("clear of this failure: issue-2, issue-3.", to_markdown(self.log.report()))

    def test_sources_count_unique_rows_within_the_cutoff(self):
        self.log.review("a")
        self.log.reviews += copy.deepcopy(self.log.reviews)
        self.assertEqual(self.log.report()["sources"]["reviews"], 2)
        early = self.log.report(as_of=0)
        self.assertEqual((early["sources"]["reviews"], "reviews" in early["missing_sources"]), (0, True))

    def test_missing_lookups_are_not_healthy_lookups(self):
        self.log.simple("down", status="timeout")
        self.log.attempt("b", 1)
        self.log.attempt("b", 2, status=None)
        self.log.accept("b")
        self.log.simple("off", status=None, memory="off")
        self.assertEqual(list(self.log.find("lookup", "search")["issues"].values()), [1, 1, 1, 1])

    def test_unlabelled_failures_are_kept_without_a_denominator(self):
        self.log.simple("b", "c", failures=["mystery"])
        self.log.simple("d", failures=["other"])
        group = self.log.find(None, None)
        self.assertEqual((group["evidence"], self.log.report()["gaps"]["failures_without_a_group"]),
                         ("recurring_open", 2))
        self.assertEqual(group["failures"][0]["issues"], dict(affected=2, clear=0, incomplete=0, use_unknown=2))

    def test_failure_without_an_assignment_still_counts(self):
        self.log.memory = [r for r in self.log.memory if r["kind"] != "assigned"]
        self.assertEqual(self.counts()[0], 1)

    def test_rows_that_match_nothing_are_reported(self):
        self.log.use("nobody")
        self.log.cause("a", failure="unseen")
        self.log.add("labels", "finding", "a", finding="none", failure="lost")
        self.log.add("labels", "client", "a", attempt="a-9", client="one")
        self.log.review("elsewhere")
        gaps = self.log.report()["gaps"]
        self.assertEqual((gaps["labels_without_a_match"], gaps["reviewed_issues_without_events"]), (4, 1))

    def test_an_empty_report_is_not_a_clean_one(self):
        log = Log()
        log.simple("a", failures=None, status=None)
        text = to_markdown(log.report())
        self.assertIn("No named failure is recorded on a closed issue.", text)
        self.assertIn("0 with complete records, 1 without", text)


class Ranking(unittest.TestCase):
    def test_product_evidence_then_open_then_other_then_single(self):
        log = Log()
        for name, stage in (("few", "land"), ("many", "work"), ("proven", "claim"), ("local", "check")):
            log.group(name, stage, "other")
        log.simple("a", "b", "c", "d", failures=["many", "local"])
        log.simple("e", "f", failures=["proven"])
        log.simple("g", failures=["few"])
        for issue in "ef":
            log.cause(issue, failure="proven")
        for issue in "abcd":
            log.cause(issue, "setup", failure="local")
        self.assertEqual([(g["stage"], g["evidence"]) for g in log.report()["ranking"]], [
            ("claim", "recurring_product"), ("work", "recurring_open"),
            ("check", "recurring_other"), ("land", "not_recurring")])

    def test_long_sections_are_cut_and_say_so(self):
        log = Log()
        log.group()
        log.simple(*"abcdefg", failures=["lost"])
        log.simple(*"hijklmn")
        log.use(*"hijklmn")
        text = to_markdown(log.report())
        self.assertIn("2 more affected issues in the JSON output.", text)
        self.assertIn("issue-12 and 2 more.", text)
        self.assertNotIn("| issue-6 |", text)

    def test_long_row_lists_are_cut_and_say_so(self):
        log = Log()
        log.group()
        for number in range(1, 9):
            log.attempt("a", number, ["lost"])
        log.accept("a")
        self.assertIn("| memory 3, 6, 9, 12, 15 and 3 more |", to_markdown(log.report()))
        self.assertEqual(len(log.find()["failures"][0]["references"][0]["rows"]["memory"]), 8)

    def test_ties_do_not_depend_on_input_order(self):
        orders = []
        for names in (("x", "y"), ("y", "x")):
            log = Log()
            log.group("x", "work", "build")
            log.group("y", "check", "build")
            log.simple("a", "b", failures=names)
            orders.append([g["stage"] for g in log.report()["ranking"]])
        self.assertEqual(orders, [["check", "work"]] * 2)


class Files(unittest.TestCase):
    def run_cli(self, *args):
        with tempfile.TemporaryDirectory() as home:
            result = subprocess.run([sys.executable, "-m", "metrics.product_feedback", *args], cwd=ROOT,
                                    env=dict(os.environ, HOME=home), capture_output=True, encoding="utf-8")
            self.assertEqual(os.listdir(home), [])
        return result

    def inputs(self):
        return (load(FIXTURES / "export.json", "demo"), read_lines(FIXTURES / "labels.jsonl", "labels"),
                read_lines(FIXTURES / "reviews.jsonl", "reviews"))

    def test_published_report(self):
        result = self.run_cli(*ARGS)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(result.stdout, (FIXTURES / "report.md").read_text(encoding="utf-8"))
        ranking = json.loads(self.run_cli(*ARGS, "--format", "json").stdout)["ranking"]
        self.assertEqual([(g["capability"], g["issues"]["affected"]) for g in ranking],
                         [("write", 3), ("build", 2), ("search", 3), ("access", 2), ("other", 1)])

    def test_no_name_or_prose_leaves_the_inputs(self):
        project, labels, reviews = self.inputs()
        names = set()

        def walk(value, field=None):
            if isinstance(value, dict):
                for k, v in value.items():
                    walk(v, k)
            elif isinstance(value, list):
                for v in value:
                    walk(v, field)
            elif isinstance(value, str) and field not in (
                    "kind", "stage", "capability", "cause", "basis", "status", "memory", "task", "size",
                    "risk", "severity", "scope"):
                names.add(value)

        walk([project, labels, reviews])
        self.assertIn("rename-tool", names)
        report = build(project, labels, reviews)
        for text in (json.dumps(report), to_markdown(report, 99)):
            self.assertEqual([n for n in names if n in text], [])

    def test_digested_bundle_gives_the_same_ranking(self):
        plain, labels, reviews = self.inputs()
        self.assertEqual(build(digest(plain), labels, reviews, "p1"), build(plain, labels, reviews))

    def test_reserved_failure_names_are_refused_in_either_form(self):
        log = Log()
        log.simple("a", failures=["lookup-outage"])
        project = dict(events=log.events, memory=log.memory, audit=[])
        for bundle, label in ((project, None), (digest(project), "p1")):
            with self.assertRaisesRegex(ValueError, "memory row 3"):
                build(bundle, digest=label)

    def test_any_text_the_router_accepts_as_an_id(self):
        project, labels, reviews = self.inputs()
        renamed = [dict(r, id="event " + r["id"]) for r in reviews]
        extra = [dict(r, id="x" + r["id"], issue="not a plain name") for r in reviews]
        for label in (None, "p1"):
            bundle = digest(project) if label else project
            report = build(bundle, labels, renamed, label)
            self.assertEqual(report, build(bundle, labels, reviews, label))
            mixed = build(bundle, labels, sorted(reviews + extra, key=lambda r: r["minute"]), label)
            self.assertEqual(mixed["gaps"]["reviewed_issues_without_events"], 1)

    def test_existing_exporter_output_is_accepted(self):
        with tempfile.TemporaryDirectory() as folder:
            bundle = os.path.join(folder, "bundle.json")
            subprocess.run([sys.executable, "-m", "integrations.exograph.audit_export", "--fixture", "--project",
                            "p0", "--start", "0", "--end", "61", "--export", bundle],
                           cwd=ROOT, env=dict(os.environ, HOME=folder), capture_output=True, check=True)
            note = dict(id="n", minute=61, kind="failure", failure="nested-values", stage="work", capability="other")
            report = build(load(bundle, "p0"), [note], digest="p0")
        self.assertEqual((report["ranking"][0]["stage"], report["ranking"][0]["evidence"]), ("work", "recurring_open"))
        self.assertEqual(report["ranking"][0]["issues"]["affected"], 2)

    def test_bad_input_fails_without_repeating_it(self):
        project, labels, reviews = self.inputs()
        secret = "PRIVATE-VALUE"
        bad = [
            (project, labels + [dict(labels[0], id="x", transcript=secret)], reviews),
            (project, labels + [dict(labels[1], id="x", capability=secret)], reviews),
            (project, labels + [dict(labels[1], id="x", stage="land")], reviews),
            (project, labels, [dict(reviews[0], transcript=secret)] + reviews[1:]),
            (project, labels, reviews[:2] + [dict(reviews[2], findings=[
                dict(reviews[2]["findings"][0], transcript=secret)])] + reviews[3:]),
            (project, labels, reviews + [dict(reviews[-1], id=secret)]),
            (dict(project, memory=project["memory"] + [dict(project["memory"][0], id=secret)]), labels, reviews),
            (dict(project, memory=[dict(project["memory"][0], prompt=secret)]), labels, reviews),
        ]
        for number, case in enumerate(bad):
            with self.subTest(number), self.assertRaises(ValueError) as caught:
                build(*case)
            self.assertNotIn(secret, str(caught.exception))
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / secret
            path.write_text('{"transcript": "%s"' % secret, encoding="utf-8")
            with self.assertRaises(InputError):
                read_lines(path, "labels")
            for option in ("--labels", "--export"):
                result = self.run_cli(*ARGS, option, str(path))
                self.assertEqual((result.returncode, result.stdout), (2, ""))
                self.assertNotIn(secret, result.stderr)

    def test_opens_no_connection(self):
        with mock.patch.object(socket, "socket", side_effect=AssertionError), \
                mock.patch.object(sys, "argv", ["feedback", *ARGS]), mock.patch("builtins.print") as printed:
            cli.main()
        printed.assert_called_once()


if __name__ == "__main__":
    unittest.main()
