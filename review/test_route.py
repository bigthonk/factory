import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from route import SAMPLE, load, route

RAN = {"command": "tool --check", "observed": "exit 1"}
FIXED = {"command": "tool --check", "observed": "exit 0"}


def finding(key="F", severity="blocker", scope="in", evidence=RAN):
    item = {"id": key, "severity": severity, "scope": scope, "claim": "It breaks"}
    return dict(item, evidence=evidence) if evidence else item


def decision(key="F", verdict="uphold", **extra):
    return dict(id=key, decision=verdict, reason="Checked against the acceptance criteria", **extra)


class Stream:
    """Builds one issue's events, starting with worker-a on revision r1."""

    def __init__(self):
        self.events = []
        self.add("started", author="worker-a", revision="r1")

    def add(self, kind, **fields):
        number = len(self.events)
        self.events.append(dict(id=f"e{number}", issue="A", minute=number, kind=kind, **fields))
        return self

    def review(self, *findings, by="reviewer", revision="r1", fixed=()):
        closed = [{"id": key, "evidence": FIXED} for key in fixed]
        return self.add("review", reviewer=by, revision=revision, findings=list(findings), fixed=closed)

    def decide(self, *decisions, by="adjudicator", revision="r1"):
        return self.add("adjudication", adjudicator=by, revision=revision, decisions=list(decisions))

    def revise(self, revision="r2", author="worker-a"):
        return self.add("revised", author=author, revision=revision)

    def row(self, limit=5):
        return route(self.events, limit)["issues"]["A"]


def ids(findings):
    return [item["id"] for item in findings]


class SampleTests(unittest.TestCase):
    def setUp(self):
        self.events = load(SAMPLE)
        self.result = route(self.events)
        self.rows = self.result["issues"]

    def test_late_blocker_is_separated_and_survives_self_adjudication(self):
        row = self.rows["late-blocker"]
        last = row["reviews"][-1]
        self.assertEqual(last["newly_reproduced_blockers"], ["empty-input"])
        self.assertEqual(last["duplicates"], ["rename-helper"])
        self.assertEqual(row["reviews"][1]["out_of_scope"], ["color-theme"])
        self.assertEqual(row["recommendation"], "adjudicate")
        self.assertEqual(ids(row["unresolved"]), ["empty-input"])
        self.assertEqual(ids(row["closed"]), ["wide-names"])
        self.assertIn("authored or reviewed", row["rejected"][0]["reason"])

    def test_limit_is_configurable(self):
        row = route(self.events, 6)["issues"]["late-blocker"]
        self.assertEqual(row["recommendation"], "fix")
        self.assertEqual(ids(row["unresolved"]), ["empty-input"])
        for limit in (0, -1, True, 2.5):
            with self.assertRaises(ValueError):
                route(self.events, limit)

    def test_repeated_nits_stop_at_the_limit(self):
        events = [e for e in self.events if e["issue"] == "repeated-nits"]
        waiting = route(events[:-1])["issues"]["repeated-nits"]
        self.assertEqual(waiting["recommendation"], "adjudicate")
        self.assertEqual(waiting["unresolved"], [])
        self.assertEqual(waiting["nits"][0]["repeats"], 4)
        self.assertEqual(self.rows["repeated-nits"]["recommendation"], "operator decision")

    def test_changed_revision_keeps_the_blocker_and_drops_the_check(self):
        row = self.rows["changed-revision"]
        self.assertEqual(ids(row["unresolved"]), ["lost-update"])
        self.assertEqual(row["checks"], "missing")
        self.assertEqual(row["recommendation"], "review")

    def test_passing_check_is_not_approval(self):
        row = self.rows["passing-test"]
        self.assertEqual((row["checks"], row["recommendation"]), ("passed", "review"))
        self.assertEqual(self.result["mode"], "recommendation only")

    def test_retried_events_change_nothing(self):
        self.assertEqual(route(self.events + self.events), self.result)
        with self.assertRaises(ValueError):
            route(self.events + [dict(self.events[0], minute=99)])

    def test_command_line(self):
        script = Path(__file__).with_name("route.py")
        done = subprocess.run([sys.executable, str(script)], capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(done.stdout), self.result)
        bad = subprocess.run([sys.executable, str(script), "--limit", "0"], capture_output=True, text=True)
        self.assertEqual(bad.returncode, 2)


class FindingTests(unittest.TestCase):
    def test_silence_does_not_close_a_blocker(self):
        self.assertEqual(ids(Stream().review(finding()).review().row()["unresolved"]), ["F"])

    def test_reports_raise_but_never_lower(self):
        row = Stream().review(finding()).review(finding(severity="nit", scope="out")).row()
        self.assertEqual(ids(row["unresolved"]), ["F"])
        self.assertEqual(row["reviews"][1]["duplicates"], ["F"])
        row = Stream().review(finding(severity="nit", scope="out")).review(finding()).row()
        self.assertEqual(row["reviews"][1]["newly_reproduced_blockers"], ["F"])

    def test_harmless_reports_do_not_combine_into_a_blocker(self):
        nit, outside = finding(severity="nit", evidence=None), finding(scope="out")
        for first, second in ((nit, outside), (outside, nit)):
            row = Stream().review(first).review(second).row()
            self.assertEqual((row["unresolved"], row["recommendation"]), ([], "check"))
            self.assertEqual([c["severity"] for c in row["nits"][0]["reports"]],
                             [first["severity"], second["severity"]])
        row = Stream().review(nit).review(outside).row()
        self.assertEqual(row["reviews"][1]["out_of_scope"], ["F"])

    def test_unproven_blocker_stays_visible_until_reproduced(self):
        stream = Stream().review(finding(evidence=None))
        row = stream.row()
        self.assertEqual(row["reviews"][0]["other_new"], ["F"])
        self.assertEqual(ids(row["unresolved"]), ["F"])
        row = stream.review(finding()).review(finding()).row()
        self.assertEqual(row["reviews"][1]["newly_reproduced_blockers"], ["F"])
        self.assertEqual(row["reviews"][2]["duplicates"], ["F"])

    def test_evidence_for_a_lesser_finding_does_not_hide_a_reproduced_blocker(self):
        for lesser in (finding(severity="should-fix"), finding(scope="out")):
            stream = Stream().review(lesser).review(finding(evidence=None))
            stream.review(finding(evidence=dict(RAN, observed="crash"))).review(finding())
            reviews = stream.row()["reviews"]
            self.assertEqual(reviews[1]["other_new"], ["F"])
            self.assertEqual(reviews[2]["newly_reproduced_blockers"], ["F"])
            self.assertEqual(reviews[3]["duplicates"], ["F"])

    def test_raising_a_closed_finding_reopens_it(self):
        for lesser in (finding(severity="nit"), finding(scope="out")):
            stream = Stream().review(lesser).revise().review(revision="r2", fixed=["F"])
            self.assertEqual(ids(stream.row()["closed"]), ["F"])
            fixed = stream.review(finding(evidence=None), revision="r2").row()
            self.assertEqual(ids(fixed["unresolved"]), ["F"])
            dismissed = Stream().review(lesser).decide(decision("F", "dismiss"))
            row = dismissed.review(finding(evidence=None)).row(1)
            self.assertEqual(ids(row["unresolved"]), ["F"])
            self.assertEqual(row["recommendation"], "adjudicate")

    def test_a_reviewer_cannot_clear_a_finding_on_the_revision_that_shows_it(self):
        stream = Stream().review(finding()).review(by="reviewer-2", fixed=["F"]).add("passed", revision="r1")
        row = stream.row()
        self.assertEqual((ids(row["unresolved"]), row["recommendation"]), (["F"], "fix"))
        self.assertIn("newer revision", row["rejected"][0]["reason"])
        self.assertEqual(stream.decide(decision("F", "dismiss")).row(2)["recommendation"], "operator decision")

    def test_lesser_evidence_is_not_a_reproduced_blocker(self):
        stream = Stream().review(finding(evidence=None)).review(finding(severity="nit")).review(finding())
        reviews = stream.row()["reviews"]
        self.assertEqual(reviews[1]["other_new"], ["F"])
        self.assertEqual(reviews[2]["newly_reproduced_blockers"], ["F"])

    def test_unproven_repeat_of_a_fixed_blocker_is_listed_separately(self):
        stream = Stream().review(finding()).revise().review(revision="r2", fixed=["F"]).revise("r3")
        row = stream.review(finding(evidence=None), revision="r3").row()
        self.assertEqual(row["reviews"][-1]["already_closed"], ["F"])
        self.assertEqual(row["reviews"][-1]["duplicates"], [])
        self.assertEqual(ids(row["closed"]), ["F"])

    def test_fix_needs_evidence_on_the_head_from_someone_else(self):
        stream = Stream().review(finding()).revise()
        cleared = stream.review(revision="r2", fixed=["F"]).add("passed", revision="r2").row()
        self.assertEqual(cleared["recommendation"], "operator decision")
        for by, revision in (("Worker-A ", "r2"), ("reviewer", "r1")):
            row = Stream().review(finding()).revise().review(by=by, revision=revision, fixed=["F"]).row()
            self.assertEqual(ids(row["unresolved"]), ["F"])
            self.assertEqual(len(row["rejected"]), 1)
            self.assertEqual(row["recommendation"], "review")
        with self.assertRaises(ValueError):
            Stream().review(finding()).add(
                "review", reviewer="reviewer", revision="r1", fixed=[{"id": "F"}]).row()

    def test_fixed_finding_reopens_only_on_the_fixed_revision_or_later(self):
        def after_fix(revision):
            stream = Stream().review(finding(evidence=None)).revise().review(revision="r2", fixed=["F"])
            return stream.review(finding(), revision=revision).row()
        self.assertEqual(after_fix("r1")["unresolved"], [])
        self.assertEqual(after_fix("r1")["reviews"][-1]["already_closed"], ["F"])
        self.assertEqual(ids(after_fix("r2")["unresolved"]), ["F"])
        self.assertEqual(after_fix("r2")["reviews"][-1]["newly_reproduced_blockers"], ["F"])


class AdjudicationTests(unittest.TestCase):
    def test_only_an_uninvolved_adjudicator_counts(self):
        for by in ("worker-a", "WORKER-A", "worker-b", "reviewer", "reviewer-2"):
            stream = Stream().review(finding()).revise(author="worker-b")
            stream.review(by="reviewer-2", revision="r2").decide(decision("F", "dismiss"), by=by, revision="r2")
            row = stream.row(2)
            self.assertEqual(row["recommendation"], "adjudicate", by)
            self.assertEqual(ids(row["unresolved"]), ["F"])

    def test_early_and_outdated_decisions_are_rejected(self):
        early = Stream().review(finding()).decide(decision("F", "dismiss")).row()
        self.assertEqual((early["recommendation"], len(early["rejected"])), ("fix", 1))
        late = Stream().review(finding()).revise().decide(decision("F", "dismiss")).row(1)
        self.assertEqual((late["recommendation"], len(late["rejected"])), ("adjudicate", 1))

    def test_every_unresolved_finding_needs_a_decision(self):
        stream = Stream().review(finding("F"), finding("G")).decide(decision("F"))
        self.assertEqual(stream.row(1)["recommendation"], "adjudicate")
        self.assertEqual(stream.decide(decision("G")).row(1)["recommendation"], "fix")

    def test_raising_an_upheld_finding_needs_another_decision(self):
        stream = Stream().review(finding(severity="should-fix")).decide(decision())
        self.assertEqual(stream.row(1)["recommendation"], "fix")
        self.assertEqual(stream.review(finding()).row(1)["recommendation"], "adjudicate")

    def test_new_revision_after_the_limit_returns_to_adjudication(self):
        stream = Stream().review(finding()).decide(decision()).revise()
        self.assertEqual(stream.row(1)["recommendation"], "adjudicate")
        row = stream.review(by="reviewer-2", revision="r2", fixed=["F"]).row(1)
        self.assertEqual(ids(row["unresolved"]), ["F"])
        stream.decide(decision("F", "fixed", evidence=FIXED), revision="r2")
        self.assertEqual(stream.row(1)["recommendation"], "check")
        self.assertEqual(stream.add("passed", revision="r2").row(1)["recommendation"], "operator decision")
        self.assertEqual(stream.add("failed", revision="r2").row(1)["recommendation"], "fix")

    def test_dismissed_finding_reopens_only_with_new_evidence(self):
        stream = Stream().review(finding()).decide(decision("F", "dismiss")).add("passed", revision="r1")
        stream.review(finding()).review(finding(evidence=None))
        self.assertEqual(stream.row(1)["recommendation"], "operator decision")
        row = stream.review(finding(evidence=dict(RAN, command="tool --other"))).row(1)
        self.assertEqual(row["recommendation"], "adjudicate")
        self.assertEqual(ids(row["unresolved"]), ["F"])

    def test_known_reports_never_reopen_a_decided_finding(self):
        stream = Stream().review(finding()).decide(decision("F", "fixed", evidence=FIXED))
        row = stream.add("passed", revision="r1").review(finding()).row(1)
        self.assertEqual(row["recommendation"], "operator decision")
        self.assertEqual(row["reviews"][-1]["already_closed"], ["F"])
        self.assertEqual(ids(stream.revise().review(finding(), revision="r2").row(1)["unresolved"]), ["F"])

        claim, lesser = finding(evidence=None), finding(severity="should-fix")
        stream = Stream().review(claim).decide(decision("F", "dismiss"))
        stream.review(lesser).decide(decision("F", "dismiss"))
        self.assertEqual(stream.review(claim).row(1)["unresolved"], [])

    def test_known_reports_change_nothing_after_a_finding_reopens(self):
        lesser = finding(severity="should-fix", evidence=dict(RAN, observed="misaligned"))
        stream = Stream().review(finding()).revise().review(revision="r2", fixed=["F"])
        stream.review(lesser, revision="r2")
        for stale in (finding(), finding(evidence=dict(RAN, observed="never seen before"))):
            row = stream.review(stale).row()
            self.assertEqual(row["reviews"][-1]["duplicates"], ["F"])
            self.assertEqual(row["unresolved"][0]["severity"], "should-fix")

        for report in (finding(), finding(evidence=None)):
            stream = Stream().review(report).decide(decision("F", "dismiss"))
            stream.review(lesser).decide(decision())
            row = stream.review(report).row(1)
            self.assertEqual(row["recommendation"], "fix")
            self.assertEqual(row["reviews"][-1]["duplicates"], ["F"])

        stream = Stream().review(finding()).decide(decision("F", "dismiss")).decide(decision())
        self.assertTrue(stream.row(1)["unresolved"][0]["reproduced"])
        row = stream.review(finding()).row(1)
        self.assertEqual(row["recommendation"], "fix")
        self.assertEqual(row["reviews"][-1]["duplicates"], ["F"])

    def test_minor_advice_does_not_reopen_a_dismissed_blocker(self):
        other = dict(RAN, observed="label slightly off")
        stream = Stream().review(finding()).decide(decision("F", "dismiss")).add("passed", revision="r1")
        for minor in (finding(severity="nit", evidence=other), finding(scope="out", evidence=other)):
            row = stream.review(minor).row(1)
            self.assertEqual(row["recommendation"], "operator decision")
            self.assertEqual(row["reviews"][-1]["already_closed"], ["F"])
        # The adjudicator never weighed that evidence, so a report that would hold the change reopens it.
        row = stream.review(finding(severity="should-fix", evidence=other)).row(1)
        self.assertEqual(row["recommendation"], "adjudicate")
        self.assertEqual(row["unresolved"][0]["severity"], "should-fix")
        self.assertEqual(row["reviews"][-1]["other_new"], ["F"])

    def test_upholding_a_fixed_finding_reopens_it(self):
        stream = Stream().review(finding()).revise().review(revision="r2", fixed=["F"])
        row = stream.decide(decision(evidence=RAN), revision="r2").row(2)
        self.assertEqual(ids(row["unresolved"]), ["F"])
        self.assertEqual(row["adjudications"][0]["decisions"][0]["evidence"], RAN)
        row = stream.review(finding(), revision="r2").row(2)
        self.assertEqual(row["reviews"][-1]["newly_reproduced_blockers"], ["F"])

    def test_late_blocker_after_a_decision_needs_another(self):
        stream = Stream().review().decide().add("passed", revision="r1")
        self.assertEqual(stream.row(1)["recommendation"], "operator decision")
        self.assertEqual(stream.review(finding()).row(1)["recommendation"], "adjudicate")

    def test_landing_does_not_hide_a_blocker(self):
        row = Stream().review(finding()).add("landed").row()
        self.assertEqual(row["recommendation"], "none")
        self.assertEqual(ids(row["unresolved"]), ["F"])


def journal():
    """Replay the published example itself, including its event references."""
    guide = Path(__file__).with_name("README.md").read_text(encoding="utf-8")
    sample = guide.split("```jsonl\n", 1)[1].split("```", 1)[0]
    return [json.loads(line) for line in sample.splitlines()]


class HeldTests(unittest.TestCase):
    def row(self, events, head="b"):
        result = route(events, held_head=head)
        self.assertEqual(result["mode"], "recommendation only")
        row = result["issues"]["journal"]
        self.assertEqual(row["review_rounds_remaining"], 0)
        self.assertEqual(row["escalation_owner"], "operator")
        return row

    def test_journal_handoff_at_each_step(self):
        events = journal()
        for end, head, expected in ((6, "a", "adjudicate"), (7, "a", "repair"),
                                    (8, "b", "verify"), (9, "b", "check"),
                                    (10, "b", "operator decision")):
            row = self.row(events[:end], head)
            self.assertEqual(row["recommendation"], expected)
            self.assertEqual(row["review_rounds"], 5)
            self.assertEqual(ids(row["unresolved"]), ["lost"] if end < 10 else [])
            if end >= 7:
                self.assertEqual(len(row["adjudications"]), 1)
                self.assertEqual(row["required_verification"]["repair"]["lost"],
                                 {"command": "journal check", "paths": ["journal.py"]})
        self.assertEqual(row["closed"][0]["closed"]["revision"], "b")
        self.assertEqual(row, self.row(events + events))

    def test_incomplete_fifth_verdict_keeps_partial_findings(self):
        for verdict in (None, "incomplete", "failed"):
            events = journal()
            events[5]["verdict"] = verdict
            row = self.row(events)
            self.assertEqual(row["recommendation"], "escalate")
            self.assertIn("incomplete final verdict", row["reason"])
            self.assertEqual(ids(row["unresolved"]), ["lost"])
            self.assertFalse(row["adjudications"])
        self.assertIn("missing final review", self.row(journal()[:5], "a")["reason"])
        events = journal()[:6]
        del events[5]["findings"]
        self.assertEqual(self.row(events, "a")["recommendation"], "escalate")

    def test_partial_fifth_report_cannot_clear_an_earlier_blocker(self):
        events = journal()[:6]
        events[1]["findings"] = [finding("prior")]
        events.insert(5, dict(events[0], kind="revised", id="update", minute=4, revision="b"))
        events[-1].update(revision="b", fixed=[{"id": "prior", "evidence": FIXED}])
        del events[-1]["verdict"]
        row = self.row(events)
        self.assertEqual(row["recommendation"], "escalate")
        self.assertEqual(ids(row["unresolved"]), ["prior", "lost"])

    def test_decision_requires_independence_and_exact_coverage(self):
        for who in (" WRITER ", "Reader-1", "reader-5"):
            events = journal()
            events[6]["adjudicator"] = who
            row = self.row(events)
            self.assertIn("authored or reviewed", row["reason"])
            self.assertEqual(ids(row["unresolved"]), ["lost"])
        events = journal()
        events[1]["findings"].append(finding("ordering", "should-fix"))
        row = self.row(events)
        self.assertEqual(ids(row["unresolved"]), ["lost", "ordering"])
        self.assertEqual(row["recommendation"], "escalate")
        events[6]["decisions"].append(decision("ordering", "dismiss", evidence=FIXED))
        row = self.row(events)
        self.assertEqual(row["recommendation"], "operator decision")
        self.assertEqual(set(ids(row["closed"])), {"lost", "ordering"})

    def test_disposition_without_repair(self):
        events = journal()[:7]
        events[6]["disposition"] = "reject"
        self.assertIn("rejects", self.row(events, "a")["reason"])
        events[6]["disposition"] = "clear"
        self.assertEqual(self.row(events, "a")["recommendation"], "escalate")
        events[6]["decisions"] = [decision("lost", "dismiss", evidence=FIXED)]
        self.assertEqual(self.row(events, "a")["recommendation"], "check")
        events.append(dict(journal()[-1], revision="a"))
        self.assertEqual(self.row(events, "a")["recommendation"], "operator decision")

    def test_regressions_survive_passing_checks_and_bad_verification(self):
        for who in ("checker", "writer"):
            events = journal()
            events[8].update(verifier=who, findings=[finding("reuse"), finding("order", "should-fix")])
            row = self.row(events)
            self.assertEqual(row["recommendation"], "escalate")
            self.assertEqual(ids(row["unresolved"]), ["lost", "reuse", "order"])
            self.assertIn("reuse", row["reason"])
            self.assertEqual(row["checks"], "passed")

    def test_unrelated_changes_and_stale_bindings(self):
        edits = [(6, {"review": "r4"}), (6, {"revision": "old"}),
                 (7, {"base": "other"}), (7, {"decision": "other"}),
                 (7, {"changes": [{"id": "lost", "paths": ["journal.py", "other.py"]}]}),
                 (7, {"changes": [{"id": "other", "paths": ["journal.py"]}]}),
                 (7, {"author": "Arbiter"}), (8, {"verifier": "WRITER"}),
                 (8, {"revision": "a"}), (8, {"repair": "other"}), (8, {"scope_only": False})]
        for index, edit in edits:
            with self.subTest(edit):
                events = journal()
                events[index].update(edit)
                row = self.row(events)
                self.assertEqual(row["recommendation"], "escalate")
                self.assertEqual(ids(row["unresolved"]), ["lost"])
        self.assertIn("requested head", self.row(journal(), "a")["reason"])

    def test_scope_mismatch_does_not_hide_failed_verification(self):
        events = journal()
        events[7]["changes"][0]["paths"].append("extra.py")
        events[8]["results"][0]["result"] = "failed"
        row = self.row(events)
        self.assertEqual(row["recommendation"], "escalate")
        self.assertIn("differ from the repair plan", row["reason"])
        self.assertIn("verification failed for lost", row["reason"])
        self.assertEqual(ids(row["unresolved"]), ["lost"])

    def journal_with_retry(self):
        events = journal()
        events[1]["findings"].append(finding("retry"))
        events[6]["decisions"].append(decision("retry", evidence=RAN, paths=["retry.py"],
                                               command=FIXED["command"]))
        events[7]["changes"].append({"id": "retry", "paths": ["retry.py"]})
        return events

    def test_multiple_verification_problems_are_reported_together(self):
        events = self.journal_with_retry()
        events[8]["scope_only"] = False
        events[8]["results"][0]["evidence"]["command"] = "other"
        events[8]["results"].append({"id": "retry", "result": "failed"})
        row = self.row(events)
        self.assertEqual(row["recommendation"], "escalate")
        for message in ("confirmation of scope", "wrong verification command for lost",
                        "verification failed for retry", "retry: expected nonempty text"):
            self.assertIn(message, row["reason"])

    def test_missing_evidence_is_distinct_from_failure(self):
        for index, key in ((6, "decisions"), (8, "results")):
            events = journal()
            del events[index][key][0]["evidence"]["observed"]
            self.assertIn("observed", self.row(events)["reason"])
        for key in ("scope_only", "findings", "results"):
            events = journal()
            del events[8][key]
            self.assertEqual(self.row(events)["recommendation"], "escalate")
        events = journal()
        item = events[8]["results"][0]
        item["evidence"]["command"] = "different check"
        self.assertIn("wrong verification command", self.row(events)["reason"])
        item["evidence"]["command"] = "journal check"
        item["result"] = "failed"
        self.assertIn("verification failed", self.row(events)["reason"])
        del item["result"]
        self.assertIn("expected nonempty text", self.row(events)["reason"])
        events = journal()
        events[-1]["revision"] = "a"
        self.assertEqual(self.row(events)["checks"], "missing")
        events[-1].update(revision="b", kind="failed")
        self.assertIn("failed checks", self.row(events)["reason"])

    def test_exact_paths_for_each_upheld_id(self):
        events = self.journal_with_retry()
        self.assertIn("expected a result", self.row(events)["reason"])
        events[8]["results"].append({"id": "retry", "result": "passed", "evidence": FIXED})
        self.assertEqual(self.row(events)["recommendation"], "operator decision")
        left, right = events[7]["changes"]
        left["paths"], right["paths"] = right["paths"], left["paths"]
        self.assertIn("differ", self.row(events)["reason"])
        for bad in ([], ["../other"], ["retry.py", "retry.py"], ["dir//file"]):
            events[6]["decisions"][1]["paths"] = bad
            self.assertEqual(self.row(events)["recommendation"], "escalate")

    def test_no_second_pass(self):
        for index in (5, 6, 7, 8):
            events = journal()
            events.append(dict(events[index], id="extra", minute=10,
                               revision="c" if index == 7 else "b"))
            row = self.row(events, "c" if index == 7 else "b")
            self.assertEqual(row["recommendation"], "escalate")
            self.assertEqual(len(row["adjudications"]), 1)
            self.assertEqual(ids(row["unresolved"]), ["lost"])
            if index != 5:
                self.assertEqual(row["extra_events"], [events[-1]])
                self.assertEqual(row["repair"], events[7])
                self.assertEqual(row["verification"], events[8])
        with self.assertRaises(ValueError):
            route(journal(), limit=6, held_head="b")
        with self.assertRaises(ValueError):
            route(load(SAMPLE), held_head="a2")

    def test_extra_verification_retains_original_failure_and_new_reports(self):
        events = journal()
        events.append(dict(journal()[8], id="extra", minute=10, findings=[finding("retry")]))
        events[8]["results"][0]["result"] = "failed"
        row = self.row(events)
        self.assertEqual(row["recommendation"], "escalate")
        self.assertIn("verification failed for lost", row["reason"])
        self.assertEqual(row["verification"], events[8])
        self.assertEqual(ids(row["unresolved"]), ["lost", "retry"])

    def test_command_line_in_disposable_home(self):
        with tempfile.TemporaryDirectory() as home:
            path = Path(home, "held.jsonl")
            path.write_text("".join(json.dumps(e) + "\n" for e in journal()), encoding="utf-8")
            script = Path(__file__).resolve().with_name("route.py")

            def run(*options):
                command = [sys.executable, str(script), *options, str(path)]
                return subprocess.run(command, cwd=home, env=dict(os.environ, HOME=home),
                                      capture_output=True, text=True)

            done = run("--held", "b")
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual(json.loads(done.stdout)["issues"]["journal"], self.row(journal()))
            for options, message in [
                (("--held", ""), "expected nonempty text in 'head'"),
                (("--held", "   "), "expected nonempty text in 'head'"),
                (("--held", "b", "--brief"), "--held requires JSON output"),
                (("--held", "b", "--limit", "6"), "held mode requires the five-round limit"),
            ]:
                bad = run(*options)
                self.assertEqual(bad.returncode, 2)
                self.assertIn(message, bad.stderr)
            self.assertEqual(list(Path(home).iterdir()), [path])


class InputTests(unittest.TestCase):
    def test_malformed_streams_fail(self):
        bad = [
            Stream().add("approved"),
            Stream().revise("r1"),
            Stream().review(revision="r9"),
            Stream().review(fixed=["unknown"]),
            Stream().review(finding(), finding()),
            Stream().review(finding(), fixed=["F"]),
            Stream().review(finding(severity="urgent")),
            Stream().review(finding(evidence={"command": "tool"})),
            Stream().review(finding()).decide(decision("F", "fixed")),
            Stream().review().add("adjudication", adjudicator="adjudicator", revision="r1"),
            Stream().add("landed").review(),
            Stream().add("started", author="worker-a", revision="r1"),
        ]
        for stream in bad:
            with self.subTest(stream.events[-1]), self.assertRaises(ValueError):
                stream.row(1)
        events = Stream().review().events
        with self.assertRaises(ValueError):
            route(events[1:])
        with self.assertRaises(ValueError):
            route([dict(events[0], minute=5), events[1]])


if __name__ == "__main__":
    unittest.main()
