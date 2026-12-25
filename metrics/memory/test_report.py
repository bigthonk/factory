import contextlib
import copy
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from metrics.memory import report
from metrics.memory.report import FIXTURES, InputError, build, load, to_json, to_markdown

ROOT = Path(__file__).resolve().parents[2]


def fixture():
    return load(FIXTURES / "events.jsonl", "event log"), load(FIXTURES / "memory.jsonl", "memory")


def numbered(rows, prefix):
    """Turn (minute, attempt, kind, fields) rows into numbered records. X-1 belongs to issue X."""
    return [(n, dict(dict(id="%s%d" % (prefix, n), minute=minute, issue=attempt.split("-")[0],
                          attempt=attempt, kind=kind), **fields))
            for n, (minute, attempt, kind, fields) in enumerate(rows, 1)]


def run(*attempts, stopped=True):
    """An event log where each attempt runs for a minute, one after another."""
    rows = []
    for n, name in enumerate(attempts):
        rows.append((2 * n, name, "started", {}))
        if stopped:
            rows.append((2 * n + 1, name, "stopped", {}))
    return numbered(rows, "e")


def assigned(attempt, worker, memory="on", minute=0, **changes):
    fields = dict(worker=worker, memory=memory, model="demo", task="fix", size="small", risk="low")
    return minute, attempt, "assigned", dict(fields, **changes)


def wrote(attempt, record, evidence="ev"):
    return 0, attempt, "wrote", dict(record=record, evidence=evidence)


def stage(attempt, kind, *evidence, **fields):
    return 0, attempt, kind, dict(evidence=list(evidence), **fields)


def lookup(attempt, status, *evidence, ms=5, tokens=7):
    return stage(attempt, "lookup", *evidence, status=status, ms=ms, tokens=tokens)


def failures(attempt, *names):
    return 0, attempt, "failures", dict(failures=list(names))


def usage(attempt, tokens):
    return 0, attempt, "usage", dict(tokens=tokens)


def check(log, *rows, **options):
    return build(log, numbered(rows, "m"), **options)


class FixtureTests(unittest.TestCase):
    """The figures worked by hand in the README."""

    def setUp(self):
        self.events, self.memory = fixture()
        self.report = build(self.events, self.memory)

    def test_published_reports_match_and_repeat(self):
        for form, name in ((to_json, "report.json"), (to_markdown, "report.md")):
            published = (FIXTURES / name).read_text(encoding="utf-8")
            self.assertEqual(form(self.report), published)
            self.assertEqual(form(build(*fixture())), published)

    def test_stages_are_separate_with_denominators(self):
        got = {name: (r["observed"], r["pairs"], r["from_other_worker"], r["own"], r["unknown_author"])
               for name, r in self.report["stages"].items()}
        self.assertEqual(got, dict(available=(4, 7, 6, 0, 1), retrieved=(4, 5, 4, 0, 1), read=(4, 4, 3, 0, 1),
                                   cited=(2, 2, 2, 0, 0), verified=(2, 2, 2, 0, 0)))
        steps = {name: (r["from_previous"]["kept"], r["from_previous"]["previous"], r["from_previous"]["issues"])
                 for name, r in self.report["stages"].items() if "from_previous" in r}
        self.assertEqual(steps, dict(retrieved=(4, 6, 4), read=(3, 4, 4), cited=(2, 3, 2), verified=(2, 2, 2)))

    def test_missed_handoffs(self):
        missed = self.report["missed"]
        self.assertEqual((missed["missed"], missed["available"], missed["open"]), (3, 6, 2))
        self.assertEqual([(r["issue"], r["evidence"], r["reason"]) for r in missed["handoffs"]], [
            ("issue-4", "evidence-2", "not_read"),
            ("issue-7", "evidence-1", "not_retrieved_degraded"),
            ("issue-7", "evidence-2", "not_retrieved_degraded")])

    def test_comparison(self):
        comparison = self.report["comparison"]
        self.assertEqual(comparison["compared"], 4)
        self.assertEqual({k: v for k, v in comparison["excluded"].items() if v}, dict(
            not_started=["issue-8"], arm_not_recorded=["issue-6"],
            mixed_arms=["issue-5"], no_counterpart=["issue-7"]))
        cohort, = comparison["cohorts"]
        self.assertEqual(cohort["workers_in_both"], 1)
        for arm, tokens, active, micros, missing in (("on", 950, 12, 80000, 1), ("off", 1300, 12.5, 130000, 0)):
            row = cohort[arm]
            self.assertEqual((row["issues"], row["attempts"], row["retries"]["count"]), (2, 3, 1))
            self.assertEqual((row["tokens"]["median"], row["active_minutes"]["median"]), (tokens, active))
            self.assertEqual((row["actual_usd_micros"]["median"], row["actual_usd_micros"]["missing"]),
                             (micros, missing))

    def test_lookups_and_repeat_failures(self):
        looks = self.report["lookups"]
        self.assertEqual((looks["ms"]["total"], looks["ms"]["median"], looks["ms"]["missing"]), (2620, 260, 1))
        self.assertEqual((looks["tokens"]["total"], looks["tokens"]["missing"]), (450, 1))
        self.assertEqual((looks["attempts"]["degraded"], looks["attempts"]["observed"]), (3, 5))
        got = {arm: (r["observed"], r["attempts"], r["failures"], r["repeated"])
               for arm, r in self.report["failures"].items()}
        self.assertEqual(got, dict(on=(3, 5, 1, 1), off=(4, 4, 3, 1), not_recorded=(0, 1, 0, 0)))


class ReuseTests(unittest.TestCase):
    def relations(self, result, name="read"):
        row = result["stages"][name]
        return row["from_other_worker"], row["own"], row["unknown_author"]

    def test_only_another_workers_evidence_is_shared(self):
        result = check(run("A-1", "B-1", "C-1", "D-1"),
                       assigned("A-1", "w1", "off"), wrote("A-1", "r1"),
                       assigned("B-1", "w1"), stage("B-1", "read", "ev"),
                       assigned("C-1", "w2"), stage("C-1", "read", "ev"),
                       assigned("D-1", "w2"), stage("D-1", "read", "unseen"))
        self.assertEqual(self.relations(result), (1, 1, 1))

    def test_retries_and_common_evidence_count_once(self):
        result = check(run("A-1", "A-2", "B-1", "B-2"),
                       assigned("A-1", "w1", "off"), wrote("A-1", "r1"), wrote("A-1", "r1"),
                       assigned("A-2", "w2", "off"), wrote("A-2", "r2"),
                       assigned("B-1", "w3"), stage("B-1", "read", "ev", "ev"), stage("B-1", "read", "ev"),
                       assigned("B-2", "w4"), stage("B-2", "read", "ev"))
        self.assertEqual(self.relations(result), (1, 0, 0))
        self.assertEqual(result["writes"], dict(records=2, distinct_evidence=1))

    def test_writing_evidence_down_again_does_not_change_its_origin(self):
        result = check(run("A-1", "B-1"),
                       assigned("A-1", "w1", "off"), wrote("A-1", "r1"),
                       assigned("B-1", "w2"), stage("B-1", "available", "ev"), lookup("B-1", "ok", "ev"),
                       wrote("B-1", "r2"), stage("B-1", "read", "ev"))
        self.assertEqual(self.relations(result), (1, 0, 0))
        self.assertEqual(result["missed"]["missed"], 0)

    def test_another_worker_can_miss_what_the_author_read(self):
        result = check(run("A-1", "A-2"),
                       assigned("A-1", "w1"), wrote("A-1", "r1"), stage("A-1", "available", "ev"),
                       lookup("A-1", "ok", "ev"), stage("A-1", "read", "ev"),
                       assigned("A-2", "w2"), stage("A-2", "available", "ev"),
                       lookup("A-2", "ok", "ev"), stage("A-2", "read"))
        self.assertEqual([r["reason"] for r in result["missed"]["handoffs"]], ["not_read"])

    def test_missed_without_a_degraded_lookup(self):
        result = check(run("A-1", "B-1"),
                       assigned("A-1", "w1", "off"), wrote("A-1", "r1"),
                       assigned("B-1", "w2"), stage("B-1", "available", "ev"),
                       lookup("B-1", "no_hits"), stage("B-1", "read"))
        self.assertEqual([r["reason"] for r in result["missed"]["handoffs"]], ["not_retrieved"])

    def test_the_worker_or_an_author_cannot_verify(self):
        for by, pairs, dependent in (("w1", 0, 1), ("w2", 0, 1), ("w3", 1, 0)):
            with self.subTest(by=by):
                result = check(run("A-1", "B-1"),
                               assigned("A-1", "w1", "off"), wrote("A-1", "r1"),
                               assigned("B-1", "w2"), stage("B-1", "verified", "ev", by=by))
                reuse = result["reuse"]
                self.assertEqual((reuse["pairs"], reuse["observed"], reuse["dependent_checks"]),
                                 (pairs, pairs, dependent))
                self.assertEqual(reuse["in_accepted_issues"], 0)

    def test_a_stage_reached_without_the_one_before_is_shown(self):
        result = check(run("A-1", "B-1"),
                       assigned("A-1", "w1", "off"), wrote("A-1", "r1"),
                       assigned("B-1", "w2"), stage("B-1", "read"), stage("B-1", "cited", "ev"))
        step = result["stages"]["cited"]["from_previous"]
        self.assertEqual((step["kept"], step["previous"], step["skipped"]), (0, 0, 1))

    def test_more_writes_change_only_the_volume(self):
        events, memory = fixture()
        before = build(events, memory)
        extra = [(100 + n, dict(id="x%d" % n, minute=52, issue="C", attempt="C-1", kind="wrote",
                                record="more-%d" % n, evidence="more-%d" % n)) for n in range(50)]
        after = build(events, memory + extra)
        self.assertEqual(after.pop("writes"), dict(records=54, distinct_evidence=52))
        before.pop("writes")
        self.assertEqual(after, before)

    def test_repeat_failures(self):
        result = check(run("A-1", "A-2", "B-1"),
                       assigned("A-1", "w1", "off"), failures("A-1", "f1", "f1"), failures("A-1", "f1"),
                       assigned("A-2", "w1", "off"), failures("A-2", "f1", "f2"),
                       assigned("B-1", "w2"), failures("B-1", "f2"))
        self.assertEqual((result["failures"]["off"]["failures"], result["failures"]["off"]["repeated"]), (3, 1))
        self.assertEqual((result["failures"]["on"]["failures"], result["failures"]["on"]["repeated"]), (1, 1))


class MissingDataTests(unittest.TestCase):
    def test_no_sidecar(self):
        for path in (FIXTURES / "events.jsonl", ROOT / "examples" / "replay" / "events.jsonl"):
            with self.subTest(path=path.parent.name):
                result = build(load(path, "event log"), [])
                self.assertEqual(result["coverage"]["not_recorded"], result["coverage"]["attempts"])
                self.assertEqual(result["comparison"]["compared"], 0)
                self.assertEqual(result["comparison"]["cohorts"], [])
                to_markdown(result)

    def test_nothing_at_all(self):
        self.assertIn("0 issues, 0 attempts", to_markdown(build([], [])))

    def test_each_lost_observation_becomes_missing_and_not_zero(self):
        events, memory = fixture()
        before = build(events, memory)
        self.assertEqual(before["stages"]["read"]["missing"], 0)
        for kind, name in (("available", "available"), ("lookup", "retrieved"), ("read", "read"),
                           ("cited", "cited"), ("verified", "verified")):
            with self.subTest(kind=kind):
                kept = [(n, e) for n, e in memory if (e["kind"], e["attempt"]) != (kind, "B-1")]
                row = build(events, kept)["stages"][name]
                self.assertEqual(row["missing"], before["stages"][name]["missing"] + 1)
        kept = [(n, e) for n, e in memory if e["kind"] not in ("usage", "failures")]
        arm = build(events, kept)["comparison"]["cohorts"][0]["on"]
        self.assertEqual((arm["tokens"]["missing"], arm["tokens"]["median"], arm["tokens"]["total"]), (2, None, None))
        self.assertEqual((arm["repeat_failures"]["missing"], arm["repeat_failures"]["observed"]), (2, 0))
        self.assertIn("| Median tokens | - over 0 (2 missing) |", to_markdown(build(events, kept)))

    def test_an_empty_list_and_a_zero_are_observed(self):
        result = check(run("A-1", "B-1"),
                       assigned("A-1", "w1"), stage("A-1", "read"), usage("A-1", 0),
                       lookup("A-1", "no_hits", ms=0, tokens=0),
                       assigned("B-1", "w1", "off"), usage("B-1", 0))
        self.assertEqual((result["stages"]["read"]["observed"], result["stages"]["read"]["pairs"]), (1, 0))
        self.assertEqual(result["lookups"]["ms"], dict(recorded=1, missing=0, total=0, median=0))
        self.assertEqual(result["comparison"]["cohorts"][0]["on"]["tokens"]["median"], 0)

    def test_running_attempts_are_open(self):
        result = check(run("A-1", stopped=False) + [(9, dict(id="z", minute=0, issue="B", kind="started",
                                                             attempt="B-1"))],
                       assigned("A-1", "w1"), usage("A-1", 5), assigned("B-1", "w2", "off"))
        arm = result["comparison"]["cohorts"][0]["on"]
        self.assertEqual((arm["tokens"]["open"], arm["tokens"]["observed"], arm["running"]), (1, 0, 1))
        self.assertEqual(result["coverage"]["running_with_memory"], 1)

    def test_an_unrecorded_attempt_leaves_every_stage_missing(self):
        rows = (assigned("A-1", "w1", "off"), wrote("A-1", "r1"),
                assigned("B-1", "w2"), stage("B-1", "available", "ev"), lookup("B-1", "timeout"),
                stage("B-1", "read"), stage("B-1", "cited"), stage("B-1", "verified", by="w3"))
        lost_start = run("A-1") + [(9, dict(id="z", minute=1, issue="B", kind="passed", change="b"))] + [
            (n, dict(e, id="b%d" % n, minute=2)) for n, e in run("B-1")]
        for log, missing in ((run("A-1", "B-1"), 0), (run("A-1", "B-1", "B-2"), 1), (lost_start, 1)):
            with self.subTest(missing=missing, attempts=len(log)):
                result = check(log, *rows)
                self.assertEqual([r["missing"] for r in result["stages"].values()], [missing] * 5)
                self.assertEqual((result["missed"]["missing"], result["missed"]["missed"]), (missing, 1 - missing))
                self.assertEqual(result["reuse"]["missing"], missing)

    def test_an_attempt_with_only_a_cost_is_missing_and_not_running(self):
        log = run("B-1") + [(9, dict(id="z", minute=1, issue="A", kind="cost", attempt="A-1",
                                     basis="actual", usd="0.1"))]
        result = check(log, assigned("A-1", "w1"), usage("A-1", 5), failures("A-1"),
                       assigned("B-1", "w2", "off"))
        arm = result["comparison"]["cohorts"][0]["on"]
        self.assertEqual((arm["running"], result["coverage"]["running_with_memory"]), (0, 0))
        for name in ("active_minutes", "retries", "tokens", "actual_usd_micros", "repeat_failures"):
            self.assertEqual((arm[name]["missing"], arm[name]["open"]), (1, 0), name)
        text = to_markdown(result)
        self.assertIn("| Retries | - over 0 (1 missing) | 0 over 1 |", text)
        self.assertIn("| First check passed | not applicable | not applicable |", text)

    def test_half_a_micro_is_not_dropped(self):
        self.assertEqual([report.usd(v) for v in (1.5, 2, 1000000.5)], ["0.0000015", "0.000002", "1.0000005"])

    def test_a_lost_attempt_or_a_plan_is_not_compared(self):
        log = [(1, dict(id="e1", issue="A", minute=0, kind="passed", change="a")),
               (2, dict(id="e2", issue="B", minute=0, kind="cost", attempt="B-1", basis="estimated", usd="1"))]
        result = check(log, assigned("B-1", "w1"))
        self.assertEqual(result["comparison"]["excluded"]["arm_not_recorded"], ["issue-1"])
        self.assertEqual(result["comparison"]["excluded"]["not_started"], ["issue-2"])
        self.assertEqual(result["coverage"]["assigned_not_run"], 1)


class ComparisonTests(unittest.TestCase):
    def test_every_dimension_splits_cohorts(self):
        for change in (dict(task="docs"), dict(size="large"), dict(risk="high"), dict(model="other")):
            with self.subTest(change=change):
                rows = [assigned("A-1", "w1"), assigned("B-1", "w2", "off")]
                self.assertEqual(check(run("A-1", "B-1"), *rows)["comparison"]["compared"], 2)
                rows[1] = assigned("B-1", "w2", "off", **change)
                result = check(run("A-1", "B-1"), *rows)["comparison"]
                self.assertEqual((result["compared"], result["excluded"]["no_counterpart"]),
                                 (0, ["issue-1", "issue-2"]))

    def test_mixed_issues_are_left_out(self):
        for change, reason in ((dict(memory="off"), "mixed_arms"), (dict(model="other"), "mixed_models")):
            with self.subTest(reason=reason):
                result = check(run("A-1", "A-2"), assigned("A-1", "w1"), assigned("A-2", "w1", **change))
                self.assertEqual(result["comparison"]["excluded"][reason], ["issue-1"])

    def test_a_degraded_attempt_stays_on_the_memory_on_side(self):
        result = check(run("A-1", "B-1"), assigned("A-1", "w1"), lookup("A-1", "unavailable"),
                       assigned("B-1", "w1", "off"))
        cohort, = result["comparison"]["cohorts"]
        self.assertEqual((cohort["on"]["issues"], cohort["on"]["degraded"]["degraded"]), (1, 1))


class PrivacyTests(unittest.TestCase):
    def test_no_input_name_reaches_the_report(self):
        """Rename every free name to a canary. The report must not change by one byte."""
        events, memory = fixture()
        want = build(events, memory)
        names = {}

        def rename(value):
            if isinstance(value, list):
                return [rename(v) for v in value]
            return names.setdefault(value, "CANARY-%d/host:secret" % (len(names) + 1))

        free = ("id", "issue", "attempt", "change", "changes", "worker", "model", "record", "evidence",
                "by", "failures")
        renamed = [[(n, {k: rename(v) if k in free else v for k, v in e.items()}) for n, e in rows]
                   for rows in (events, memory)]
        result = build(*renamed)
        for form in (to_json, to_markdown):
            self.assertEqual(form(result), form(want))
            self.assertNotIn("CANARY", form(result))

    def test_no_field_can_carry_text(self):
        for field in ("prompt", "note", "text", "url", "host", "token"):
            with self.assertRaises(InputError) as caught:
                check(run("A-1"), assigned("A-1", "w1", **{field: "CANARY"}))
            self.assertNotIn("CANARY", str(caught.exception))

    def test_errors_name_the_line_and_never_the_value(self):
        good = {"id": "a", "minute": 0, "issue": "A", "kind": "queued"}
        cases = [
            ("CANARY {", ""), ('{"CANARY":1,"CANARY":2}', ""), ("[" * 100000, ""),
            (json.dumps(dict(good, id="CANARY space")), ""), (json.dumps(good), '{"kind":"CANARY"}'),
            (json.dumps(good), json.dumps(numbered([usage("CANARY-1", 1)], "CANARY")[0][1])),
        ]
        with tempfile.TemporaryDirectory(prefix="CANARY") as folder:
            events, memory = Path(folder, "events"), Path(folder, "memory")
            arguments = ["report", "--events", str(events), "--memory", str(memory)]
            for first, second in cases + [(None, "")]:
                events.unlink(missing_ok=True)
                if first is not None:
                    events.write_text(first)
                memory.write_text(second)
                out, err = io.StringIO(), io.StringIO()
                with mock.patch.object(sys, "argv", arguments), contextlib.redirect_stdout(out), \
                        contextlib.redirect_stderr(err):
                    self.assertEqual(report.main(), 2)
                self.assertEqual(out.getvalue(), "")
                self.assertTrue(err.getvalue().startswith("error: "))
                self.assertNotIn("CANARY", err.getvalue())


class ValidationTests(unittest.TestCase):
    def test_contradictions_are_rejected(self):
        on, off = assigned("A-1", "w1"), assigned("A-1", "w1", "off")
        cases = {
            "already assigned": [on, on],
            "no earlier assigned": [usage("A-1", 1)],
            "never ran": [assigned("A-9", "w1"), usage("A-9", 1)],
            "memory off": [off, stage("A-1", "read")],
            "already has usage": [on, usage("A-1", 1), usage("A-1", 1)],
            "other evidence": [on, wrote("A-1", "r1"), wrote("A-1", "r1", "ev-2")],
            "must match": [on, assigned("A-2", "w1", size="large")],
            "ordered": [assigned("A-1", "w1", minute=3), usage("A-1", 1)],
            "status contradicts": [on, lookup("A-1", "timeout", "ev")],
            "unexpected status": [on, lookup("A-1", "fine")],
            "unexpected memory": [assigned("A-1", "w1", "maybe")],
            "integer tokens": [on, usage("A-1", True)],
            "null ms": [on, lookup("A-1", "no_hits", ms=-1)],
            "list of plain strings": [on, stage("A-1", "read", "has space")],
            "string worker": [assigned("A-1", "w@1")],
        }
        for message, rows in cases.items():
            with self.subTest(message=message), self.assertRaisesRegex(InputError, message):
                check(run("A-1", "A-2"), *rows)
        with self.assertRaisesRegex(InputError, "status contradicts"):
            check(run("A-1"), on, lookup("A-1", "ok"))
        with self.assertRaisesRegex(InputError, "as-of"):
            check(run("A-1"), on, as_of=0)

    def test_redelivery_is_ignored_and_conflicts_are_not(self):
        events, memory = fixture()
        want = build(events, memory)
        self.assertEqual(build(events, memory + memory[-1:]), want)
        changed = copy.deepcopy(memory[-1:])
        changed[0][1]["evidence"] = ["ev-order"]
        with self.assertRaisesRegex(InputError, "conflicting event ID"):
            build(events, memory + changed)

    def test_command_line(self):
        for form in ("json", "markdown"):
            done = subprocess.run([sys.executable, "-m", "metrics.memory.report", "--format", form],
                                  cwd=ROOT, capture_output=True, text=True, check=True)
            name = dict(json="report.json", markdown="report.md")[form]
            self.assertEqual(done.stdout, (FIXTURES / name).read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
