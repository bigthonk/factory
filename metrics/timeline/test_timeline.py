import json
import random
import subprocess
import sys
import unittest
from pathlib import Path

from metrics.scorecard import scorecard
from metrics.timeline import timeline

ROOT = Path(__file__).resolve().parents[2]
M = timeline.MINUTE


def log(*rows):
    """Build events from (minute, kind, extra fields) for one issue named A."""
    return [dict(id="e%d" % n, issue="A", minute=minute, kind=kind, **(extra[0] if extra else {}))
            for n, (minute, kind, *extra) in enumerate(rows)]


def delivered(close, *between):
    return log((0, "started", {"attempt": "a1"}), *between, (close, "landed", {"change": "c"}),
               (close, "accepted", {"changes": ["c"]}))


def span(name, stage, start=None, end=None, **extra):
    row = dict(kind="span", id=name, issue="A", stage=stage, **extra)
    if start is not None:
        row["start_ms"] = round(start * M)
    if end is not None:
        row["end_ms"] = round(end * M)
    return row


def trace(events, spans, **options):
    result = timeline.build(events, spans, **options)
    return result["issues"]["A"], {p["id"]: p["reason"] for p in result["excluded_spans"]}


def steps(issue):
    return [s["id"] for s in issue["critical_path"]]


class FixtureTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.result = timeline.build(scorecard.load(timeline.FIXTURES / "events.jsonl"),
                                    scorecard.load(timeline.FIXTURES / "spans.jsonl"))

    def minutes(self, issue, stage, field="elapsed_ms"):
        return self.result["issues"][issue]["stages"][stage][field] / M

    def test_command_prints_the_published_report(self):
        run = subprocess.run([sys.executable, "-m", "metrics.timeline.timeline"], cwd=ROOT,
                             capture_output=True, text=True, check=True)
        self.assertEqual(run.stdout, (timeline.FIXTURES / "timeline.md").read_text(encoding="utf-8"))

    def test_fast_issue_is_blocked_behind_a_slow_review(self):
        fast = self.result["issues"]["fast"]
        self.assertEqual(fast["elapsed_ms"], 65 * M)
        self.assertEqual(fast["critical_work_ms"], 6 * M)
        self.assertEqual(self.minutes("fast", "review", "critical_ms"), 55)
        self.assertEqual(fast["wait_share"], round(58 / 65, 4))
        # The other issue's review was answered at 80. Until then it was open beside this one.
        reviews = {n: next(s for s in self.result["issues"][n]["critical_path"] if s["stage"] == "review")
                   for n in ("slow", "fast")}
        self.assertLess(reviews["slow"]["start_ms"], reviews["fast"]["start_ms"])
        self.assertLess(reviews["slow"]["end_ms"], reviews["fast"]["end_ms"])

    def test_parallel_review_and_jobs_do_not_add_up(self):
        issue = self.result["issues"]["parallel"]
        self.assertEqual(self.minutes("parallel", "review"), 17)
        self.assertEqual(self.minutes("parallel", "review", "critical_ms"), 0)
        self.assertEqual(self.minutes("parallel", "ci_execution"), 21)  # Jobs of 6 and 18 minutes.
        self.assertEqual(steps(issue), ["p-think", "p-e2e-queue", "p-e2e", "p-merge"])
        self.assertEqual(issue["critical_wait_ms"] + issue["critical_work_ms"], 36 * M)

    def test_summary_matches_the_hand_worked_figures(self):
        summary = self.result["summary"]
        self.assertEqual(summary["claim_to_acceptance"], dict(p50_ms=65 * M, p90_ms=85 * M))
        self.assertEqual([summary[k] / M for k in ("elapsed_ms", "critical_wait_ms", "critical_work_ms",
                                                   "ambiguous_ms", "unrecorded_ms")],
                         [283, 172, 89, 0, 22])
        self.assertEqual((summary["wait_share"], summary["coverage"]), (0.6078, 0.9223))
        review = summary["stages"]["review"]
        self.assertEqual((review["p50_ms"], review["p90_ms"]), (17 * M, 55 * M))
        self.assertEqual((review["observed"], review["missing"]), (5, 0))


class TimelineTest(unittest.TestCase):
    def test_every_stage_is_separate(self):
        spans = [span("s%d" % n, stage, n, n + 1) for n, stage in enumerate(timeline.STAGES)]
        issue, _ = trace(delivered(8), spans)
        self.assertEqual({k: v["critical_ms"] for k, v in issue["stages"].items()},
                         dict.fromkeys(timeline.STAGES, M))
        self.assertEqual((issue["critical_wait_ms"], issue["critical_work_ms"]), (5 * M, 3 * M))

    def test_restart_spans_both_attempts_and_never_stretches_a_lost_span(self):
        events = log((0, "started", {"attempt": "a1"}), (10, "stopped", {"attempt": "a1"}),
                     (20, "started", {"attempt": "a2"}))
        lost = span("lost", "inference", 0, attempt="a1")
        issue, excluded = trace(events, [lost, span("quota", "quota_wait", 10, 20)], as_of=30)
        self.assertEqual(excluded, {"lost": "missing_end"})
        self.assertEqual(issue["elapsed_ms"], 30 * M)
        self.assertEqual(issue["stages"]["inference"]["status"], "missing")
        issue, _ = trace(events, [lost, span("retry", "inference", 20, attempt="a2")], as_of=30)
        self.assertEqual(issue["stages"]["inference"]["elapsed_ms"], 10 * M)
        self.assertEqual(issue["stages"]["inference"]["status"], "missing")

    def test_open_issue_shows_the_wait_so_far_and_stays_out_of_percentiles(self):
        result = timeline.build(log((0, "started"), (5, "review_requested")), [], as_of=60)
        review = result["issues"]["A"]["stages"]["review"]
        self.assertEqual((review["status"], review["critical_ms"]), ("open", 55 * M))
        self.assertIsNone(result["summary"]["stages"]["review"]["p50_ms"])
        self.assertIsNone(result["summary"]["wait_share"])
        # A span known to finish later was still running at the as-of minute.
        issue, _ = trace(log((0, "started")), [span("q", "quota_wait", 2, 90)], as_of=10)
        self.assertEqual(issue["stages"]["quota_wait"],
                         dict(status="open", elapsed_ms=8 * M, critical_ms=8 * M))

    def test_missing_timestamps_are_reported_and_not_filled_in(self):
        spans = [span("no-end", "ci_queue", 1), span("no-start", "ci_execution", None, 5),
                 span("neither", "local_build")]
        issue, excluded = trace(delivered(10, (5, "passed", {"change": "c"})), spans)
        self.assertEqual(excluded, {"no-end": "missing_end", "no-start": "missing_start",
                                    "neither": "missing_start"})
        for stage in ("ci_queue", "ci_execution", "local_build", "inference", "merge"):
            self.assertEqual(issue["stages"][stage], dict(status="missing", elapsed_ms=None, critical_ms=0))
        self.assertEqual(issue["stages"]["quota_wait"]["status"], "not_recorded")
        self.assertEqual((issue["coverage"], issue["unrecorded_ms"]), (0.0, 10 * M))

    def test_partly_missing_stage_stays_out_of_percentiles(self):
        result = timeline.build(delivered(10), [span("a", "local_build", 1, 3), span("b", "local_build", 5)])
        build = result["summary"]["stages"]["local_build"]
        self.assertEqual((build["p50_ms"], build["observed"], build["missing"]), (None, 0, 1))
        self.assertEqual(build["critical_ms"], 2 * M)

    def test_measured_clock_offset_is_removed(self):
        clock = dict(kind="clock", clock="ci", offset_ms=-30 * M)
        shifted = [span("work", "inference", 0, 4), span("queue", "ci_queue", -26, -20, clock="ci")]
        issue, excluded = trace(delivered(10), shifted + [clock])
        self.assertEqual((steps(issue), excluded), (["work", "queue"], {}))
        self.assertEqual(issue["stages"]["ci_queue"]["critical_ms"], 6 * M)

    def test_unusable_clocks_are_excluded(self):
        spans = [span("unmeasured", "ci_queue", 1, 3, clock="ci"), span("backwards", "merge", 6, 5),
                 span("elsewhere", "quota_wait", 50, 60)]
        issue, excluded = trace(delivered(10), spans)
        self.assertEqual(excluded, {"unmeasured": "unaligned", "backwards": "reversed",
                                    "elsewhere": "outside"})
        self.assertEqual(issue["stages"]["ci_queue"]["status"], "missing")
        self.assertEqual(issue["stages"]["quota_wait"]["status"], "not_recorded")
        self.assertEqual(issue["critical_path"], [])

    def test_small_skew_is_forgiven_and_larger_overlap_is_ambiguous(self):
        spans = [span("work", "inference", 0, 5.5), span("queue", "ci_queue", 5, 10)]
        issue, _ = trace(delivered(10), spans)
        self.assertEqual(steps(issue), ["work", "queue"])
        self.assertEqual((issue["critical_work_ms"], issue["critical_wait_ms"]), (5 * M, 5 * M))
        issue, _ = trace(delivered(10), spans, tolerance_ms=0)
        self.assertEqual(steps(issue), ["queue"])
        self.assertEqual((issue["ambiguous_ms"], issue["coverage"]), (5 * M, 1.0))

    def test_instant_span_never_joins_the_path(self):
        spans = [span("work", "inference", 0, 6.2), span("instant", "ci_queue", 5, 5),
                 span("merge", "merge", 5.3, 10)]
        issue, _ = trace(delivered(10), spans)
        self.assertEqual(steps(issue), ["work", "merge"])
        self.assertEqual(issue["ambiguous_ms"], 0)
        self.assertEqual(issue["stages"]["ci_queue"]["status"], "observed")

    def test_wait_that_outlasts_acceptance_did_not_delay_it(self):
        spans = [span("work", "inference", 0, 10), span("optional", "ci_queue", 2, 30)]
        issue, _ = trace(delivered(10), spans)
        self.assertEqual(steps(issue), ["work"])
        self.assertEqual(issue["stages"]["ci_queue"],
                         dict(status="observed", elapsed_ms=8 * M, critical_ms=0))

    def test_time_before_the_claim_is_left_out(self):
        events = [dict(id="q", issue="A", minute=0, kind="queued")] + [
            dict(e, minute=e["minute"] + 20) for e in delivered(10)]
        issue, _ = trace(events, [span("quota", "quota_wait", 5, 23)])
        self.assertEqual((issue["elapsed_ms"], issue["critical_wait_ms"]), (10 * M, 3 * M))

    def test_spans_that_only_touch_the_window_are_outside(self):
        events = [dict(e, minute=e["minute"] + 20) for e in delivered(10)]
        spans = [span("before", "quota_wait", 5, 20), span("after", "merge", 30, 35),
                 span("before-lost", "ci_queue", None, 20), span("after-lost", "ci_queue", 30)]
        issue, excluded = trace(events, spans)
        self.assertEqual(excluded, dict.fromkeys(("before", "after", "before-lost", "after-lost"), "outside"))
        self.assertEqual([issue["stages"][s]["status"] for s in ("quota_wait", "ci_queue", "merge")],
                         ["not_recorded", "not_recorded", "missing"])
        # A recorded zero on either edge is an observation.
        issue, excluded = trace(events, [span("a", "ci_queue", 20, 20), span("b", "merge", 30, 30)])
        self.assertEqual(excluded, {})
        for stage in ("ci_queue", "merge"):
            self.assertEqual(issue["stages"][stage], dict(status="observed", elapsed_ms=0, critical_ms=0))
        # A wait that begins at the as-of minute of an open issue is running.
        issue, _ = trace(log((0, "started")), [span("q", "quota_wait", 10)], as_of=10)
        self.assertEqual(issue["stages"]["quota_wait"]["status"], "open")

    def test_recorded_review_wins_a_tie_with_events(self):
        events = delivered(9, (2, "review_requested", {"change": "c"}), (9, "review", {"change": "c"}))
        issue, _ = trace(events, [span("seen", "review", 2, 9)])
        self.assertEqual(steps(issue), ["seen"])
        self.assertEqual(issue["stages"]["review"]["elapsed_ms"], 7 * M)

    def test_issues_without_a_known_claim_are_counted_but_not_timed(self):
        result = timeline.build(log((3, "stopped", {"attempt": "a1"})), [span("x", "inference", 0, 3)])
        self.assertEqual(result["issues"]["A"], dict(state="claim_missing"))
        self.assertEqual(result["excluded_spans"][0]["reason"], "claim_missing")
        result = timeline.build(log((0, "queued")), [span("x", "quota_wait", 0, 3), dict(
            span("y", "merge", 0, 1), issue="B")])
        self.assertEqual(result["summary"]["issues"]["not_claimed"], 1)
        self.assertEqual([p["reason"] for p in result["excluded_spans"]], ["not_claimed", "no_events"])
        self.assertIn("not claimed", timeline.to_markdown(result))
        self.assertIn("on the critical path.\n\nNone.\n", timeline.to_markdown(result))

    def test_instant_acceptance_has_no_share(self):
        issue, _ = trace(delivered(0), [])
        self.assertEqual((issue["elapsed_ms"], issue["wait_share"], issue["coverage"]), (0, None, None))

    def test_percentiles_use_nearest_rank(self):
        self.assertIsNone(timeline.percentile([], 50))
        self.assertEqual(timeline.percentile([7], 90), 7)
        values = list(range(10, 0, -1))
        self.assertEqual((timeline.percentile(values, 50), timeline.percentile(values, 90)), (5, 9))
        self.assertEqual(timeline.percentile(list(range(1, 12)), 90), 10)

    def test_starter_replay_has_no_acceptance(self):
        result = timeline.build(scorecard.load(ROOT / "examples/replay/events.jsonl"), as_of=20)
        self.assertEqual(result["summary"]["issues"],
                         dict(accepted=0, open=2, claim_missing=0, not_claimed=0))

    def test_repeats_are_ignored_and_bad_rows_stop_the_run(self):
        row = span("a", "merge", 1, 2)
        clock = dict(kind="clock", clock="ci", offset_ms=1)
        self.assertEqual(timeline.build(delivered(3), [row, dict(row), clock, dict(clock)])["spans"], 1)
        for bad in (
            [row, span("a", "merge", 1, 3)], [clock, dict(clock, offset_ms=2)], ["text"], [dict(kind="other")],
            [dict(row, stage="lunch")], [dict(row, stage=["merge"])], [dict(row, start_ms=None)],
            [dict(row, start_ms=True)], [dict(row, end_ms=1.5)], [dict(row, note="hi")],
            [dict(row, id="(events)")], [dict(kind="clock", clock="ci")], [dict(kind="span", id="a")],
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                timeline.build(delivered(3), bad)
        with self.assertRaises(ValueError):
            timeline.build(delivered(3), tolerance_ms=-1)

    def test_random_overlaps_never_exceed_wall_time(self):
        rng = random.Random(50)
        for _ in range(300):
            close = rng.randint(1, 30)
            spans = []
            for n in range(rng.randint(0, 12)):
                start = rng.randint(-5, 35)
                spans.append(span("s%d" % n, rng.choice(list(timeline.STAGES)), start,
                                  start + rng.randint(0, 12)))
            shuffled = rng.sample(spans, len(spans))
            tolerance = rng.choice((0, M, 3 * M))
            issue, _ = trace(delivered(close), spans, tolerance_ms=tolerance)
            self.assertEqual(issue, trace(delivered(close), shuffled, tolerance_ms=tolerance)[0])

            def covered(rows):
                return {m for m in range(close) for s in rows
                        if s["start_ms"] <= m * M < s["end_ms"]}

            self.assertEqual(issue["elapsed_ms"] - issue["unrecorded_ms"], len(covered(spans)) * M)
            for stage, row in issue["stages"].items():
                own = covered([s for s in spans if s["stage"] == stage])
                self.assertEqual(row["elapsed_ms"] or 0, len(own) * M)
                self.assertLessEqual(row["critical_ms"], len(own) * M)
            path = issue["critical_path"]
            for before, after in zip(path, path[1:]):
                self.assertLessEqual(before["end_ms"], after["start_ms"])
            self.assertGreaterEqual(issue["ambiguous_ms"], 0)
            self.assertEqual(sum(issue[k] for k in ("critical_wait_ms", "critical_work_ms",
                                                    "ambiguous_ms", "unrecorded_ms")), close * M)

    def test_json_command_accepts_files_and_reports_errors(self):
        command = [sys.executable, "-m", "metrics.timeline.timeline"]
        run = subprocess.run(command + ["metrics/scorecard/fixtures/events.jsonl", "--format", "json"],
                             cwd=ROOT, capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(run.stdout)["issues"]["B"]["stages"]["review"]["elapsed_ms"], 11 * M)
        run = subprocess.run(command + ["--spans", "missing.jsonl"], cwd=ROOT, capture_output=True, text=True)
        self.assertEqual((run.returncode, run.stdout), (2, ""))


if __name__ == "__main__":
    unittest.main()
