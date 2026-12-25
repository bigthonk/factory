import contextlib
import copy
import io
import itertools
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path

from experiments.review_quality import evaluate as ev
from review.route import route

# These load from providers/, which evaluate.py puts on the path.
from clients import fake_clients
from config import load_config
from contract import Outcome
from selection import Result, run

FIXTURES = ev.HERE / "fixtures"
PROVIDERS = ev.HERE.parents[1] / "providers" / "fixtures"
# Runs the module and exits with 77 at the first write, network connection or child process.
GUARD = """
import os, runpy, sys
def guard(event, args):
    writes = event == "open" and (set(str(args[1] or "r")) & set("wax+") or args[2] & 3)
    blocked = ("socket.", "subprocess.", "os.", "shutil.", "ctypes.")
    if writes or (event.startswith(blocked) and event not in ("os.listdir", "os.scandir")):
        os._exit(77)
sys.addaudithook(guard)
runpy.run_module("experiments.review_quality.evaluate", run_name="__main__")
"""

DEFECT = dict(id="bug", severity="blocker", revisions=["r1"], anchor="bad()", claim="It calls the wrong thing")


def small(revisions=(("r1", "author", "bad()"),), defects=(DEFECT,), **identities):
    """One case on one arm. The author is from family claude and the reviewer from gemini."""
    people = {"author": {"provider": "claude", "model": "claude-example"},
              "gem": {"provider": "gemini", "model": "gemini-example"},
              "judge": {"person": True}, **identities}
    return ev.Study(
        {"data": "synthetic", "cases": [dict(
            id="c", language="python", risk="high", criteria="It works",
            revisions=[dict(id=r, author=a, diff=["+++ b/x.py", "@@ -0,0 +1 @@", "+" + line])
                       for r, a, line in revisions])]},
        {"c": list(defects)},
        {"arms": {"g": "gem"}, "identities": people,
         "models": {"claude-example": "claude", "gemini-example": "gemini", "codex-example": "codex"}})


def finding(key="f1", severity="blocker", scope="in"):
    return dict(id=key, severity=severity, scope=scope, claim="Something is wrong")


def review(*findings, **changes):
    return dict(dict(kind="review", reviewer="gem", revision="r1", minutes=5, findings=list(findings)), **changes)


def graded(*rulings, **changes):
    rows = [dict(zip(("finding", "ruling", "defect" if r[1] == "defect" else "of"), r)) for r in rulings]
    return dict(dict(kind="graded", adjudicator="judge", minutes=2, rulings=rows), **changes)


START = dict(kind="started", author="author", revision="r1")
HIT = graded(("f1", "defect", "bug"))


def log(*events):
    return [dict(dict(id=f"e{n}", minute=n, issue="c", arm="g"), **event) for n, event in enumerate(events)]


def score(*events, study=None, limit=5):
    study = study or small()
    start = dict(START, author=study.cases["c"]["revisions"][0]["author"])
    report = ev.evaluate(study, log(start, *events), limit)
    return report["trials"][0], report["every_scored_case"]["all"]["all"]["g"], report


def returning(present):
    """Three revisions with the defect only where `present` says, and helpers to revise and to mark as fixed."""
    names = ("r1", "r2", "r3")
    study = small([(r, "author", "bad()" if there else "fine()") for r, there in zip(names, present)],
                  [dict(DEFECT, revisions=[r for r, there in zip(names, present) if there])])
    return (study, lambda revision: dict(kind="revised", author="author", revision=revision),
            lambda *keys: [dict(id=key, evidence=dict(command="run", observed="fine")) for key in keys])


def kinds(report):
    return [flag["kind"] for flag in report["flags"]]


class FixtureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.study, cls.log = ev.load(FIXTURES)
        cls.report = ev.evaluate(cls.study, cls.log)
        cls.trials = {(row["case"], row["arm"]): row for row in cls.report["trials"]}

    def test_published_report(self):
        self.assertEqual(ev.markdown(self.report), (FIXTURES / "report.md").read_text(encoding="utf-8"))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            ev.main(["--format", "json"])
        self.assertEqual(json.loads(out.getvalue()), self.report)

    def test_figures_worked_by_hand(self):
        codex, gemini = (self.report["shared"]["all"]["all"][arm] for arm in ("codex", "gemini"))
        self.assertEqual(codex["review_minutes"]["sum"], 14 + 6 + 10 + (9 + 8) + (11 + 6) + 5 * 4 + 5)
        self.assertEqual(gemini["review_minutes"]["sum"], 6 + 2 + 4 + (4 + 3) + (5 + 4) + 2 + 2)
        self.assertEqual((codex["caught"], gemini["caught"]), (7, 4))
        self.assertEqual((codex["caught_per_review_minute"], gemini["caught_per_review_minute"]), (0.079, 0.125))
        self.assertEqual(codex["adjudication_minutes"]["sum"], 4 + 2 + (2 + 2) + 3 + (6 + 5) + 1)
        self.assertEqual(gemini["adjudication_minutes"]["sum"], 2 + 3 + 2 + 2 + 2 + 1)
        self.assertEqual((codex["defects"]["blocker"]["missed"], gemini["defects"]["blocker"]["missed"]), (0, 2))
        self.assertEqual((codex["false_positives"], gemini["false_positives"]), (1, 2))
        self.assertEqual(codex["cost_cents"]["estimated"]["sum"], 42 + 15 + 30 + 28 + 25 + 34 + 18 + 5 * 12 + 14)
        self.assertEqual(gemini["cost_cents"]["estimated"]["sum"], 11 + 4 + 8 + 9 + 8 + 10 + 9 + 4 + 4)

    def test_groups_add_up(self):
        for part in ("shared", "every_scored_case"):
            groups = self.report[part]
            for arm in self.study.arms:
                for label in ("language", "risk", "language_and_risk"):
                    rows = [arms[arm] for arms in groups[label].values()]
                    for measure in ("scored", "caught", "false_positives", "repeats"):
                        self.assertEqual(sum(r[measure] for r in rows), groups["all"]["all"][arm][measure])

    def test_every_flag_appears(self):
        self.assertEqual(set(kinds(self.report)), {
            "stale review", "unavailable", "non-independent fallback", "independent fallback",
            "non-independent reviewer", "no independent review", "model mismatch", "not blind"})

    def test_repeated_comments_and_revisions(self):
        five_rounds = self.trials["case-06", "codex"]
        self.assertEqual((five_rounds["false_positives"], five_rounds["repeats"]), (1, 4))
        already_fixed = self.trials["case-04", "gemini"]
        self.assertEqual((already_fixed["false_positives"], already_fixed["missed"]), (1, ["partial-list"]))
        self.assertEqual(self.trials["case-05", "codex"]["repeats"], 1)

    def test_router_recommendations_are_unchanged(self):
        events, seen = [], set()
        for event in self.log:
            if event["kind"] not in ev.LOCAL and event["id"] not in seen:
                seen.add(event["id"])
                events.append(dict(event, issue=f"{event['issue']}/{event['arm']}"))
        direct = route(events)["issues"]
        self.assertEqual({f"{case}/{arm}": row["router_recommendation"] for (case, arm), row in self.trials.items()},
                         {issue: row["recommendation"] for issue, row in direct.items()})
        undecided = [event for event in self.log if event["kind"] != "adjudication"]
        rows = {(r["case"], r["arm"]): r for r in ev.evaluate(self.study, undecided)["trials"]}
        self.assertEqual(rows["case-06", "codex"]["router_recommendation"], "adjudicate")

    def test_offline_and_read_only(self):
        for args in ((), ("--format", "json"), ("--packet", "case-05@r2")):
            result = subprocess.run([sys.executable, "-B", "-c", GUARD, *args], capture_output=True,
                                    text=True, cwd=ev.HERE.parents[1])
            self.assertEqual((result.returncode, result.stderr), (0, ""), args)

    def test_python_defects_are_real_and_the_control_is_clean(self):
        def source(case):
            names = {}
            exec("\n".join(ev.added(self.study.cases[case]["revisions"][0])), names)
            return names

        move = source("case-01")["move"]
        ledger = {"a": 5, "b": 0}
        move(ledger, "a", "b", -3)
        self.assertEqual(ledger["b"], -3)
        ledger = {"a": 5}
        self.assertRaises(KeyError, move, ledger, "a", "x", 3)
        self.assertEqual(ledger, {"a": 2})
        plural = source("case-02")["plural"]
        self.assertEqual([plural(n, "file") for n in (0, 1, 2)], ["0 files", "1 file", "2 files"])
        self.assertEqual(source("case-07")["days"](date(2026, 1, 1), date(2026, 1, 2)), [date(2026, 1, 1)])
        self.assertEqual(source("case-10")["newest"](["1.9", "1.10"]), "1.9")


class BlindingTests(unittest.TestCase):
    def setUp(self):
        self.study, _ = ev.load(FIXTURES)

    def test_packets_hold_back_the_key_and_the_author(self):
        for case in self.study.cases.values():
            for revision in case["revisions"]:
                prompt = self.study.packet(case["id"], revision["id"]).request(ev.BUDGET).prompt()
                data = json.loads(prompt.partition("UNTRUSTED DATA\n")[2])
                self.assertEqual(data, {"criteria": case["criteria"], "revision": revision["id"],
                                        "diff": "\n".join(revision["diff"])})
                for hidden in (case["id"], revision["author"],
                               *(d[part] for d in self.study.key[case["id"]] for part in ("id", "claim"))):
                    self.assertNotIn(hidden, prompt)

    def test_a_quoted_answer_is_refused(self):
        # Loading fails, so a contaminated case can be neither handed out nor scored.
        for quote in ("it calls the wrong thing", "_It calls the wrong thing_", "it_calls-the WRONG thing."):
            with self.subTest(quote), self.assertRaisesRegex(ValueError, "c@r1: the packet would show"):
                small([("r1", "author", "bad()  # " + quote)])

    def test_other_hidden_names_are_refused(self):
        for line in ("bad()  # by Author", "bad()  # BUG"):
            with self.subTest(line), self.assertRaisesRegex(ValueError, "the packet would show"):
                small([("r1", "author", line)])
        with self.assertRaisesRegex(ValueError, "c@r2: the packet would show an author"):
            small([("r1", "gem", "bad()"), ("r2", "author", "fine()  # first written by gem")])
        small([("r1", "author", "bad()  # debugger")])

    def test_packet_errors_do_not_quote_the_answer(self):
        cases, key = (json.loads((FIXTURES / part).read_text(encoding="utf-8")) for part in ("cases.json", "key.json"))
        defect = key["case-01"][0]
        diff = cases["cases"][0]["revisions"][0]["diff"]
        for hidden in ("author-1", "claude-example", defect["id"], defect["claim"]):
            leaky = copy.deepcopy(cases)
            leaky["cases"][0]["revisions"][0]["diff"] = [*diff[:-1], f"{diff[-1]}  # {hidden}"]
            with tempfile.TemporaryDirectory() as folder:
                shutil.copy(FIXTURES / "key.json", folder)
                shutil.copy(FIXTURES / "roster.json", folder)
                (Path(folder) / "cases.json").write_text(json.dumps(leaky), encoding="utf-8")
                for args in (["--packet", "case-01@r1"], []):
                    out, err = io.StringIO(), io.StringIO()
                    with self.subTest(hidden, args=args), contextlib.redirect_stdout(out), \
                            contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as stopped:
                        shutil.copy(FIXTURES / "log.jsonl", folder)
                        ev.main(["--inputs", folder, *args])
                    self.assertEqual((stopped.exception.code, out.getvalue()), (2, ""))
                    self.assertNotIn(hidden, err.getvalue())

    def test_packets_do_not_need_a_log(self):
        with tempfile.TemporaryDirectory() as folder, contextlib.redirect_stdout(io.StringIO()) as out:
            for part in ("cases.json", "key.json", "roster.json"):
                shutil.copy(FIXTURES / part, folder)
            ev.main(["--inputs", folder, "--packet", "case-05@r2"])
        self.assertIn("Add counts one more use", out.getvalue())

    def test_gemini_route_reviews_blind_and_the_authors_provider_cannot(self):
        config = load_config(PROVIDERS / "operator.json")
        capacity = {name: {"state": "available", "overages_off": True} for name in config.routes}
        found = [{"severity": "blocker", "path": "ledger.py", "line": 2, "claim": "Negative cents move money back"}]
        envelope = {"status": "SUCCESS", "structured_output": {"findings": found}, "usage": None}
        response = {"exit_code": 0, "seconds": 360, "stderr": "", "stdout": json.dumps(envelope)}
        packet = self.study.packet("case-01", "r1")
        result = run(config, packet.request(ev.BUDGET), capacity, fake_clients(config, {"gemini-plan": [response]}))
        self.assertEqual((result.state, result.route), ("succeeded", "gemini-plan"))
        self.assertRaises(PermissionError, packet.prior_conclusions)
        packet.record(result)
        self.assertEqual(packet.prior_conclusions(), self.study.key["case-01"])

        # The recorded outcome becomes a review in the log and is scored.
        findings = [dict(id=f"f{n}", scope="in", severity=f["severity"], claim=f["claim"])
                    for n, f in enumerate(result.outcome.output["findings"], 1)]
        events = [dict(START, author="author-1"),
                  review(*findings, reviewer="reviewer-gemini", minutes=result.outcome.seconds // 60),
                  graded(("f1", "defect", "negative-amount"), adjudicator="person-1")]
        report = ev.evaluate(self.study, [dict(e, issue="case-01", arm="gemini") for e in log(*events)])
        row = next(r for r in report["trials"] if (r["case"], r["arm"]) == ("case-01", "gemini"))
        self.assertEqual((row["caught"], row["missed"]), (["negative-amount"], ["unknown-target"]))

        self.study.cases["case-01"]["revisions"][0]["author"] = "reviewer-gemini"
        result = run(config, self.study.packet("case-01", "r1").request(ev.BUDGET), capacity)
        self.assertEqual((result.state, result.reason), ("paused", "provider_excluded"))

    def test_every_authors_provider_is_excluded_from_every_revision(self):
        config = load_config(PROVIDERS / "operator.json")
        capacity = {name: {"state": "available", "overages_off": True} for name in config.routes}
        plans = {"claude": "claude-plan", "gemini": "gemini-plan", "codex": "codex-plan"}
        study = small([("r1", "author", "bad()"), ("r2", "gem", "fine()")])
        for revision in ("r1", "r2"):
            packet = study.packet("c", revision)
            request = packet.request(ev.BUDGET)
            self.assertEqual(request.exclude_providers, {"claude", "gemini"})
            result = run(config, request, capacity, fake_clients(config, {}))
            self.assertNotIn(result.route, ("claude-plan", "gemini-plan"))
            done = {provider: Result(request.id, "succeeded", route, outcome=Outcome(
                request=request.id, attempt=1, route=route, provider=provider, access="subscription", model="m",
                status="succeeded", seconds=1, output={"findings": []})) for provider, route in plans.items()}
            for provider in ("claude", "gemini"):
                with self.subTest(revision, provider=provider):
                    with self.assertRaisesRegex(ValueError, "author's provider"):
                        packet.record(done[provider])
                    self.assertRaises(PermissionError, packet.prior_conclusions)
            with self.assertRaisesRegex(ValueError, "no completed review"):
                packet.record(Result(request.id, reason="provider_excluded"))
            packet.record(done["codex"])
            self.assertEqual(packet.prior_conclusions(), [DEFECT])


class IndependenceTests(unittest.TestCase):
    def assert_not_scored(self, kind, event, study=None):
        row, _, report = score(event, study=study)
        self.assertIn(kind, kinds(report))
        self.assertEqual((row["scored"], row["reason"].split("; ")[0]), (False, kind))
        return report

    def test_same_identity(self):
        study = small([("r1", "gem", "bad()")])
        report = self.assert_not_scored("non-independent reviewer", review(), study)
        self.assertIn("same identity", report["flags"][0]["detail"])

    def test_same_family_under_another_name_or_provider(self):
        study = small(other={"provider": "gemini", "model": "claude-example"})
        report = self.assert_not_scored("non-independent fallback", review(reviewer=" Other "), study)
        self.assertIn("same model family (claude)", report["flags"][0]["detail"])

    def test_served_model_decides_the_family(self):
        self.assert_not_scored("non-independent reviewer", review(model="claude-example"))
        report = self.assert_not_scored("model mismatch", review(model="codex-example"))
        self.assertTrue(report["trials"][0]["independent_review_of_revision"])
        self.assert_not_scored("non-independent reviewer", review(model="unlisted"))

    def test_the_authors_provider_is_excluded_whatever_model_it_serves(self):
        study = small(author={"provider": "gemini", "model": "claude-example"})
        report = self.assert_not_scored("non-independent reviewer", review(), study)
        self.assertIn("same provider (gemini)", report["flags"][0]["detail"])

    def test_operator_stops_need_an_operator(self):
        for cause in ev.OPERATOR_CAUSES:
            stop = dict(kind="unavailable", reviewer="gem", revision="r1", cause=cause)
            row, _, report = score(stop, review(finding()), HIT)
            self.assertFalse(row["scored"])
            self.assertIn("unresolved stop", kinds(report))
            resumed = dict(kind="resumed", operator="judge")
            self.assertTrue(score(stop, resumed, review(finding()), HIT)[0]["scored"])
            with self.assertRaisesRegex(ValueError, "only a person"):
                score(stop, dict(resumed, operator="gem"))
        self.assertFalse(score(review(model="codex-example"), review())[0]["scored"])

    def test_unknown_author_family_is_never_independent(self):
        study = small(author={"provider": "claude", "model": "unlisted"})
        self.assert_not_scored("non-independent reviewer", review(), study)

    def test_an_author_of_any_revision_is_not_independent(self):
        study = small([("r1", "gem", "bad()"), ("r2", "author", "fine()")])
        row, _, report = score(dict(kind="revised", author="author", revision="r2"),
                               review(revision="r2"), study=study)
        self.assertEqual((row["scored"], kinds(report)), (False, ["non-independent reviewer"]))
        # The second revision need not appear in this arm's log.
        study = small([("r1", "author", "bad()"), ("r2", "gem", "fine()")])
        self.assert_not_scored("non-independent reviewer", review(), study)
        study = small([("r1", "author", "bad()"), ("r2", "other", "fine()")],
                      other={"provider": "codex", "model": "codex-example"})
        row, _, report = score(review(finding()), dict(HIT, adjudicator="other"), study=study)
        self.assertEqual((row["scored"], kinds(report)), (False, ["non-independent adjudicator"]))

    def test_landing_without_an_independent_review_is_flagged(self):
        self.assertEqual(kinds(score(dict(kind="landed"))[2]), ["no independent review"])
        self.assertEqual(kinds(score(review(), dict(kind="landed"))[2]), [])

    def test_independent_fallback_is_not_credited_to_the_arm(self):
        study = small(other={"provider": "codex", "model": "codex-example"})
        self.assert_not_scored("independent fallback", review(reviewer="other"), study)

    def test_unavailable_reviewer_is_not_a_miss(self):
        gone = dict(kind="unavailable", reviewer="gem", revision="r1", cause="timeout", minutes=9)
        row, totals, report = score(dict(kind="requested", revision="r1"), gone)
        self.assertEqual((row["reason"], kinds(report)), ("unavailable", ["unavailable"]))
        self.assertEqual((totals["scored"], totals["review_minutes"]["sum"]), (0, 0))
        self.assertEqual(totals["turnaround"]["unanswered"], 1)

    def test_retry_after_unavailable_counts(self):
        gone = dict(kind="unavailable", reviewer="gem", revision="r1", cause="timeout")
        self.assertTrue(score(gone, review(finding()), HIT)[0]["scored"])

    def test_router_alone_accepts_a_review_from_the_authors_family(self):
        row, _, report = score(dict(kind="passed", revision="r1"), review(model="claude-example"))
        self.assertEqual(row["router_recommendation"], "operator decision")
        self.assertIn("no independent review", kinds(report))

    def test_adjudicator_must_be_independent(self):
        study = small(other={"provider": "gemini", "model": "gemini-example"})
        for judge in ("author", "gem", "other"):
            row, _, report = score(review(finding()), dict(HIT, adjudicator=judge), study=study)
            self.assertEqual(row["reason"], "awaiting a ruling: f1")
            self.assertEqual(kinds(report), ["non-independent adjudicator"])

    def test_ignored_rulings_cannot_conflict_with_accepted_ones(self):
        row, _, report = score(review(finding()), HIT, graded(("f1", "false"), adjudicator="gem"))
        self.assertEqual((row["caught"], kinds(report)), (["bug"], ["non-independent adjudicator"]))

    def test_a_grader_who_shares_a_family_with_a_later_review_is_ignored(self):
        study = small(other={"provider": "codex", "model": "codex-example"},
                      twin={"provider": "gemini", "model": "gemini-example"})
        row = score(review(finding(), reviewer="other"), dict(HIT, adjudicator="twin"), review(finding()),
                    study=study)[0]
        self.assertEqual(row["reason"], "awaiting a ruling: f1")
        row, _, report = score(review(finding()), dict(HIT, adjudicator="other"), review(model="codex-example"),
                               study=study)
        self.assertEqual(row["reason"], "awaiting a ruling: f1")
        self.assertIn("non-independent adjudicator", kinds(report))

    def test_a_grader_cannot_review_blind_afterwards(self):
        study = small(other={"provider": "codex", "model": "codex-example"})
        row, _, report = score(review(finding(), reviewer="other"), dict(HIT, adjudicator="gem"),
                               review(finding()), HIT, study=study)
        self.assertEqual((row["scored"], row["reason"]), (False, "independent fallback; not blind"))

        study, events = ev.load(FIXTURES)
        graded_first = next(n for n, e in enumerate(events) if e["issue"] == "case-03" and e["kind"] == "graded")
        events[graded_first] = dict(events[graded_first], adjudicator="reviewer-codex")
        rows = {(r["case"], r["arm"]): r for r in ev.evaluate(study, events)["trials"]}
        self.assertEqual(rows["case-03", "codex"]["reason"], "not blind")

    def test_a_second_look_from_another_arm_is_not_blind(self):
        study, events = ev.load(FIXTURES)
        stand_in = next(e for e in events if e["issue"] == "case-02" and e["kind"] == "review" and e["arm"] == "gemini")
        events = [dict(e, reviewer="reviewer-codex") if e is stand_in else e for e in events]
        rows = {(r["case"], r["arm"]): r for r in ev.evaluate(study, events)["trials"]}
        self.assertEqual(rows["case-02", "codex"]["reason"], "not blind")

    def test_a_person_can_grade_when_a_model_family_is_unknown(self):
        self.assertTrue(score(review(finding()), HIT, review(model="unlisted"))[0]["scored"])

    def test_a_reviewer_on_one_arm_cannot_grade_the_same_case_on_another(self):
        study, events = ev.load(FIXTURES)
        events = [dict(e, adjudicator="reviewer-codex") if e["kind"] == "graded" and e["arm"] == "gemini"
                  and e["issue"] == "case-01" else e for e in events]
        rows = {(r["case"], r["arm"]): r for r in ev.evaluate(study, events)["trials"]}
        self.assertEqual(rows["case-01", "gemini"]["reason"], "awaiting a ruling: f1")


class ScoringTests(unittest.TestCase):
    def test_a_defect_counts_once(self):
        events = (review(finding(), finding("f2")), graded(("f1", "defect", "bug"), ("f2", "repeat", "f1")),
                  review(finding()))
        row, totals, _ = score(*events)
        self.assertEqual((row["caught"], row["repeats"]), (["bug"], 2))
        self.assertEqual((totals["caught"], totals["review_minutes"]["sum"]), (1, 10))
        self.assertEqual(totals["caught_per_review_minute"], 0.1)
        self.assertEqual(totals["caught_per_total_minute"], 0.083)

    def test_stale_review_costs_time_and_earns_nothing(self):
        study = small([("r1", "author", "bad()"), ("r2", "author", "bad() ")],
                      [dict(DEFECT, revisions=["r1", "r2"])])
        revised = dict(kind="revised", author="author", revision="r2")
        row, _, report = score(revised, review(finding()), HIT, study=study)
        self.assertEqual((row["reason"], kinds(report)), ("stale review", ["stale review"]))
        row, totals, _ = score(revised, review(finding()), HIT, review(revision="r2", minutes=3), study=study)
        self.assertEqual((row["caught"], row["missed"], row["only_in_stale_review"]), ([], ["bug"], ["bug"]))
        self.assertEqual(totals["review_minutes"]["sum"], 8)

    def test_clearing_a_defect_that_is_still_there_is_a_miss(self):
        study = small([("r1", "author", "bad()"), ("r2", "author", "bad() ")],
                      [dict(DEFECT, revisions=["r1", "r2"])])
        done = [dict(id="f1", evidence=dict(command="run", observed="fine"))]
        events = (dict(kind="passed", revision="r1"), review(finding()), HIT,
                  dict(kind="revised", author="author", revision="r2"), dict(kind="passed", revision="r2"),
                  review(revision="r2", fixed=done))
        row, _, report = score(*events, study=study)
        self.assertEqual(row["router_recommendation"], "operator decision")
        self.assertEqual((row["missed"], row["wrongly_cleared"]), (["bug"], ["bug"]))
        self.assertIn("bug (wrongly cleared)", ev.markdown(report))
        self.assertEqual(score(*events, review(finding(), revision="r2"), study=study)[0]["caught"], ["bug"])

    def test_clearing_one_finding_keeps_the_credit_for_its_repeat(self):
        study = small([("r1", "author", "bad()"), ("r2", "author", "bad() ")],
                      [dict(DEFECT, revisions=["r1", "r2"])])
        done = [dict(id="f1", evidence=dict(command="run", observed="fine"))]
        revised = dict(kind="revised", author="author", revision="r2")
        repeat = graded(("f2", "repeat", "f1"))
        for events in (
                # The review that clears f1 reports the same defect as f2.
                (review(finding()), HIT, revised, review(finding("f2"), revision="r2", fixed=done), repeat),
                # An earlier review reported both, and only f1 is cleared.
                (review(finding(), finding("f2")), HIT, repeat, revised, review(revision="r2", fixed=done))):
            row, totals, _ = score(*events, study=study)
            self.assertEqual(row["router_recommendation"], "fix")
            self.assertEqual((row["caught"], row["repeats"], row["missed"], row["wrongly_cleared"]),
                             (["bug"], 1, [], []))
            self.assertEqual(totals["defects"]["blocker"], {"planted": 1, "caught": 1, "missed": 0})
            # Clearing the repeat as well leaves nothing open, so the defect is missed.
            row = score(*events, review(revision="r2", fixed=[dict(done[0], id="f2")]), study=study)[0]
            self.assertEqual((row["missed"], row["wrongly_cleared"]), (["bug"], ["bug"]))

    def test_clearing_the_last_repeat_after_the_blocker_returns_is_one_miss(self):
        study, revise, done = returning((True, False, True))
        row, totals, report = score(
            dict(kind="passed", revision="r1"), review(finding(), finding("f2")), HIT, graded(("f2", "repeat", "f1")),
            revise("r2"), review(revision="r2", fixed=done("f1")),
            revise("r3"), dict(kind="passed", revision="r3"), review(revision="r3", fixed=done("f2")), study=study)
        self.assertEqual(row["router_recommendation"], "operator decision")
        self.assertEqual((row["caught"], row["missed"], row["wrongly_cleared"], row["repeats"]),
                         ([], ["bug"], ["bug"], 1))
        groups = report["every_scored_case"]
        for part in (totals, groups["language"]["python"]["g"], groups["risk"]["high"]["g"]):
            self.assertEqual(part["defects"]["blocker"], {"planted": 1, "caught": 0, "missed": 1})

    def test_every_order_of_reports_and_clears_over_three_revisions(self):
        def expected(plan, present):
            """From the definitions: (caught, missed, wrongly cleared, repeats)."""
            def none_open(n):  # the last thing said about each finding, up to review n, is that it is fixed
                last = {key: did for step in plan[:n + 1] for key, did in step.items() if did}
                return "report" not in last.values()

            hits = [n for n in range(3) if present[n] and "report" in plan[n].values()]
            wrong = [n for n in range(3) if present[n] and "clear" in plan[n].values() and none_open(n)]
            caught = bool(hits) and not any(n > hits[-1] for n in wrong)
            reports = sum(did == "report" for step in plan for did in step.values())
            return caught, not caught, bool(wrong) and not caught, max(reports - 1, 0)

        steps = [dict(f1=one, f2=two) for one in (None, "report", "clear") for two in (None, "report", "clear")]
        tried, wrong = 0, []
        for present in itertools.product((True, False), repeat=3):
            if not any(present):
                continue
            study, revise, done = returning(present)
            for plan in itertools.product(steps, repeat=3):
                events, known = [], []
                for n, step in enumerate(plan, 1):
                    reported, cleared = ([key for key in step if step[key] == did] for did in ("report", "clear"))
                    if not set(cleared) <= set(known):
                        break  # the router refuses to clear a finding nobody reported
                    known += [key for key in reported if key not in known]
                    events += [revise(f"r{n}")] if n > 1 else []
                    events.append(review(*map(finding, reported), revision=f"r{n}", fixed=done(*cleared)))
                else:
                    # The first finding is ruled the defect and the other its repeat.
                    rulings = [(key, "repeat", known[0]) if n else (key, "defect", "bug") for n, key in enumerate(known)]
                    row = score(*events, *([graded(*rulings)] if known else []), study=study)[0]
                    result = (*(row[part] == ["bug"] for part in ("caught", "missed", "wrongly_cleared")), row["repeats"])
                    tried += 1
                    if result != expected(plan, present):
                        wrong.append((present, plan, result))
        self.assertEqual((tried, len(wrong), wrong[:3]), (1372, 0, []))

    def test_repeating_a_fixed_defect_is_a_false_positive(self):
        study = small([("r1", "author", "bad()"), ("r2", "author", "fine()")])
        row, totals, _ = score(review(finding()), HIT, dict(kind="revised", author="author", revision="r2"),
                               review(finding(), revision="r2"), study=study)
        self.assertEqual((row["caught"], row["false_positives"], row["repeats"]), (["bug"], 1, 1))
        self.assertEqual(totals["defects"]["blocker"], {"planted": 1, "caught": 1, "missed": 0})

    def test_underrated_defect_is_missed(self):
        for weak in (finding(severity="nit"), finding(scope="out")):
            row = score(review(weak), HIT)[0]
            self.assertEqual((row["missed"], row["underrated"]), (["bug"], ["bug"]))

    def test_grading_time_goes_to_the_right_reviews(self):
        study = small(other={"provider": "codex", "model": "codex-example"})
        others = review(finding("f2"), reviewer="other")
        row, totals, _ = score(review(finding()), others, HIT, graded(("f2", "false"), minutes=50), study=study)
        self.assertEqual((totals["adjudication_minutes"]["sum"], row["false_positives"]), (2, 0))
        # Work on a stand-in's finding is not charged to a reviewer who raises it later.
        totals = score(review(finding(), reviewer="other"), dict(HIT, minutes=50), review(finding()), study=study)[1]
        self.assertEqual((totals["caught"], totals["adjudication_minutes"]["of"]), (1, 0))
        with self.assertRaisesRegex(ValueError, "'e3': grade findings"):
            score(review(finding()), others, graded(("f1", "defect", "bug"), ("f2", "false")), study=study)

    def test_time_spent_on_ignored_rulings_counts(self):
        ignored = graded(("f1", "false"), adjudicator="gem", minutes=50)
        row, totals, report = score(review(finding()), ignored, HIT)
        self.assertEqual((row["caught"], row["false_positives"]), (["bug"], 0))
        self.assertEqual(kinds(report), ["non-independent adjudicator"])
        self.assertEqual(totals["adjudication_minutes"], {"sum": 52, "known": 2, "of": 2})
        self.assertEqual(totals["caught_per_total_minute"], 0.018)
        del ignored["minutes"]
        totals = score(review(finding()), ignored, HIT)[1]
        self.assertEqual(totals["adjudication_minutes"], {"sum": 2, "known": 1, "of": 2})
        self.assertEqual((totals["caught_per_review_minute"], totals["caught_per_total_minute"]), (0.2, None))
        # Time on another reviewer's finding still goes to nobody on this arm.
        study = small(other={"provider": "codex", "model": "codex-example"})
        totals = score(review(finding()), review(finding("f2"), reviewer="other"), HIT,
                       graded(("f2", "false"), adjudicator="gem", minutes=50), study=study)[1]
        self.assertEqual(totals["adjudication_minutes"]["sum"], 2)

    def test_real_problem_outside_the_key_is_neither(self):
        row = score(review(finding()), graded(("f1", "extra")))[0]
        self.assertEqual((row["extra"], row["false_positives"], row["missed"]), (1, 0, ["bug"]))

    def test_unruled_findings_hold_back_the_trial_but_nits_do_not(self):
        self.assertEqual(score(review(finding()))[0]["reason"], "awaiting a ruling: f1")
        self.assertTrue(score(review(finding(severity="nit")))[0]["scored"])

    def test_unknown_time_and_cost_stay_unknown(self):
        unknown = {key: value for key, value in review().items() if key != "minutes"}
        _, totals, report = score(review(cost={"basis": "billed", "cents": 0}), unknown)
        self.assertEqual(totals["review_minutes"], {"sum": 5, "known": 1, "of": 2})
        self.assertIsNone(totals["caught_per_review_minute"])
        self.assertEqual(totals["cost_cents"]["billed"], {"sum": 0, "known": 1, "of": 2})
        self.assertEqual(totals["cost_cents"]["estimated"]["known"], 0)
        self.assertIn("5 (1 of 2 known)", ev.markdown(report))

    def test_turnaround_runs_from_the_first_request(self):
        ask = dict(kind="requested", revision="r1")
        # Asking again does not restart the clock, and a later round is not a second measurement.
        again = (dict(ask, minute=10), review(minute=12))
        totals = score(ask, dict(ask, minute=2), review(minute=9), *again)[1]
        self.assertEqual(totals["turnaround"], {"median": 8, "max": 8, "answered": 1, "unanswered": 0})

    def test_a_review_nobody_asked_for_does_not_hide_a_later_request(self):
        ask = dict(kind="requested", revision="r1")
        totals = score(review(), ask, review())[1]
        self.assertEqual(totals["turnaround"], {"median": 1, "max": 1, "answered": 1, "unanswered": 0})
        self.assertEqual(score(review(), ask)[1]["turnaround"]["unanswered"], 1)

    def test_only_cases_with_the_same_defects_are_shared(self):
        study, events = ev.load(FIXTURES)
        first = next(e for e in events if e["issue"] == "case-04" and e["arm"] == "gemini" and e["kind"] == "review")
        events = [e for e in events if e is not first and not
                  (e["issue"] == "case-04" and e["arm"] == "gemini" and e["kind"] == "graded")]
        late = max(e["minute"] for e in events)
        events.append(dict(id="late", minute=late, issue="case-04", arm="gemini", kind="graded",
                           adjudicator="person-1", rulings=[dict(finding="f1", ruling="false")]))
        report = ev.evaluate(study, events)
        row = next(r for r in report["trials"] if (r["case"], r["arm"]) == ("case-04", "gemini"))
        self.assertEqual((row["scored"], row["in_play"]), (True, ["partial-list"]))
        self.assertNotIn("case-04", report["shared_cases"])

    def test_checks_and_limits_still_decide(self):
        self.assertEqual(score(review())[0]["router_recommendation"], "check")
        self.assertEqual(score(dict(kind="failed", revision="r1"), review())[0]["router_recommendation"], "fix")
        self.assertEqual(score(review(), limit=1)[0]["router_recommendation"], "adjudicate")

    def test_empty_log(self):
        report = ev.evaluate(small(), [])
        self.assertEqual((report["trials"][0]["reason"], report["shared_cases"]), ("not run", []))
        self.assertIn("cannot be compared", ev.markdown(report))


class InputTests(unittest.TestCase):
    def test_bad_logs(self):
        for message, events in {
            "conflicting event ID": [START, dict(START, id="e0", author="gem")],
            "unknown \\['minuts'\\]": [START, dict(review(), minuts=3)],
            "ordered": [dict(START, minute=4), dict(review(), minute=3)],
            "unknown case or arm": [dict(START, arm="other")],
            "follow the case": [dict(START, author="judge")],
            "has not started": [dict(kind="requested", revision="r1")],
            "not in the roster": [START, review(reviewer="stranger")],
            "current revision": [START, dict(kind="requested", revision="r2")],
            "nonnegative integer": [START, review(minutes=True)],
            "another claim": [START, review(finding()), review(dict(finding(), claim="Something else"))],
            "at least one ruling": [START, review(finding()), graded()],
            "cannot name a model": [START, review(reviewer="judge", model="codex-example")],
            "was not reported": [START, HIT],
            "unknown defect": [START, review(finding()), graded(("f1", "defect", "other"))],
            "already has a ruling": [START, review(finding()), graded(("f1", "repeat", "f1"))],
            "conflicting rulings": [START, review(finding()), HIT, graded(("f1", "false"))],
            "model must be": [START, review(model=["gemini-example"])],
            "kind": [dict(START, kind="approved")],
        }.items():
            with self.subTest(message), self.assertRaisesRegex(ValueError, message):
                ev.evaluate(small(), log(*events))

    def test_odd_ids_cannot_break_the_report_tables(self):
        report = ev.evaluate(small(), log(START, review(finding("a|b\nc"))))
        self.assertIn("awaiting a ruling: a\\|b c |", ev.markdown(report))

    def test_exact_repeat_is_ignored(self):
        events = log(START, review(finding()), HIT)
        self.assertEqual(ev.evaluate(small(), events), ev.evaluate(small(), events + events[1:2]))
        with self.assertRaisesRegex(ValueError, "conflicting event ID"):
            ev.evaluate(small(), events + [dict(events[1], minute=True)])

    def test_bad_cases_and_keys(self):
        with self.assertRaisesRegex(ValueError, "anchor"):
            small(defects=[dict(DEFECT, revisions=["r1", "r2"])])
        study = small([("r1", "author", "++bad();")], [dict(DEFECT, anchor="++bad()")])
        self.assertEqual(ev.added(study.cases["c"]["revisions"][0]), ["++bad();"])
        for size, body in ((2, ["+a", "@@ -0,0 +1 @@"]), (2, ["+a", "b"]), (2, ["+a"]), (1, ["+a", "+b"]), (1, ["-a"])):
            with self.subTest(body), self.assertRaisesRegex(ValueError, "hunk"):
                ev.added({"diff": ["--- /dev/null", "+++ b/x.py", f"@@ -0,0 +1,{size} @@", *body]})
        with self.assertRaisesRegex(ValueError, "at least one hunk"):
            ev.added({"diff": []})
        with self.assertRaisesRegex(ValueError, "repeated defect"):
            small(defects=[DEFECT, DEFECT])
        with self.assertRaisesRegex(ValueError, "unknown author provider"):
            small([("r1", "judge", "bad()")])
        study, _ = ev.load(FIXTURES)
        cases = {"data": "synthetic", "cases": list(study.cases.values())}
        roster = {"arms": study.arms, "models": study.models, "identities": study.people}
        with self.assertRaisesRegex(ValueError, "c: a hunk"):  # clean controls are checked too
            broken = {"id": "c", "language": "go", "risk": "low", "criteria": "It works",
                      "revisions": [{"id": "r1", "author": "author-1", "diff": ["@@ -0,0 +1,2 @@", "+a"]}]}
            ev.Study({"data": "synthetic", "cases": [broken]}, {"c": []}, roster)
        with self.assertRaisesRegex(ValueError, "exactly the cases"):
            ev.Study(cases, {}, roster)
        with self.assertRaisesRegex(ValueError, "reserved"):
            ev.Study(cases, study.key, dict(roster, models=dict(study.models, **{"claude-example": "person"})))
        with self.assertRaisesRegex(ValueError, "'provider' must be one of"):
            small(gem={"provider": "gemni", "model": "gemini-example"})
        with self.assertRaisesRegex(ValueError, "at least one arm"):
            ev.Study(cases, study.key, dict(roster, arms={}))
        with self.assertRaisesRegex(ValueError, "its own reviewer"):
            ev.Study(cases, study.key, dict(roster, arms={"a": "reviewer-codex", "b": "reviewer-codex"}))
        broken = copy.deepcopy(roster)
        broken["arms"]["codex"] = "stranger"
        with self.assertRaisesRegex(ValueError, "not in the roster"):
            ev.Study(cases, study.key, broken)

    def test_a_diff_entry_holds_one_line(self):
        # Each case would otherwise load, and the first would count a removed line as an added one.
        hidden = "fine()\n@@ -3 +2,0 @@\n-bad()"
        for defects in ([DEFECT], []):
            for line in (hidden, "bad()\n", "bad()\r", "bad()\r\n+more()", "bad()\u2028+more()"):
                with self.subTest(line, keyed=bool(defects)), self.assertRaisesRegex(ValueError, "line break"):
                    small([("r1", "author", line)], defects)
        small([("r1", "author", "")], [])

    def test_command_line_errors_print_no_report(self):
        for args in (["--packet", ""], ["--packet", "case-99@r1"], ["--packet", "case-01"], ["--limit", "0"],
                     ["--inputs", str(FIXTURES / "missing")]):
            out, err = io.StringIO(), io.StringIO()
            with self.subTest(args), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                with self.assertRaises(SystemExit) as caught:
                    ev.main(args)
            self.assertEqual((caught.exception.code, out.getvalue()), (2, ""))


if __name__ == "__main__":
    unittest.main()
