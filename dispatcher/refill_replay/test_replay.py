import unittest
from copy import deepcopy
from dataclasses import replace

from dispatcher.refill_replay.__main__ import example
from dispatcher.refill_replay.replay import Poll, replay
from scheduling.refill.quota_replay import fixture
from scheduling.resume_gate.gate import Reading


def run(*polls, rows=8, checks=4):
    return replay(polls, row_limit=rows, lookup_limit=checks)


def claims(result):
    return [(c["repo"], c["issue"], c["provider"]) for c in result["claims"]]


def review_poll(minute, independent, slots=1):
    snapshot = fixture(minute)
    build, review = snapshot.resumes[0], snapshot.resumes[-1]
    snapshot = replace(snapshot, resumes=(build, replace(review, independent=independent)),
                       backlog=(), build_slots=0, review_slots=slots)
    readings = {c.scope: Reading(c.scope, minute, "available", True)
                for c in snapshot.resumes}
    return Poll(minute, snapshot, readings, {})


class ReplayTests(unittest.TestCase):
    def test_recovery_revisits_only_the_flexible_job_then_continues(self):
        polls = [example(m) for m in range(60, 65)]
        original = deepcopy(polls)
        result = run(*polls)
        self.assertEqual(polls, original)
        scan, audit = result["bounded"], result["exhaustive"]
        self.assertEqual(claims(scan), [("demo/apple", "work-00", "claude"),
                                        ("demo/berry", "work-00", "codex")])
        self.assertEqual(claims(scan), claims(audit)[::-1])
        for lane in (scan, audit):
            self.assertEqual(lane["by_project"], {"demo/apple": 1, "demo/berry": 1})
            self.assertFalse(lane["unknown"])
        self.assertEqual(result["eligible_missed"], 0)
        self.assertEqual(result["extra"], [])
        self.assertEqual([(p["rows"], p["checks"]) for p in scan["polls"]],
                         [(8, 3), (8, 1), (8, 3), (8, 1), (7, 2)])
        self.assertEqual((scan["rows"], scan["checks"], scan["indexed"]), (39, 10, 15))
        self.assertEqual((audit["rows"], audit["checks"], audit["indexed"]), (75, 9, 15))
        self.assertEqual([p["indexed"] for p in audit["polls"]], [6, 6, 3, 0, 0])
        self.assertEqual([v["reason"] for v in audit["polls"][0]["visits"]],
                         ["held"] * 36 + ["eligible"])  # 35 primaries and one alternate
        visited = [v["index"] for p in scan["polls"] for v in p["visits"]]
        self.assertEqual(visited, [0, *range(15), 0, 0, *range(15, 36)])
        self.assertEqual(run(*polls[:2])["confirmed_missed"], [("demo/berry", "work-00")])

    def test_transition_competes_with_tail_for_the_last_slot(self):
        polls = []
        for minute in (60, 61, 62):
            p = example(minute)
            tail = p.snapshot.backlog[-1]
            if minute < 62:
                p.readings[tail.scope] = Reading(tail.scope, minute, "quota_exhausted", True)
            snapshot = replace(p.snapshot, build_slots=1,
                               backlog=p.snapshot.backlog[:5] + (tail,))
            polls.append(replace(p, snapshot=snapshot))
        result = run(*polls, rows=3)
        for lane in ("bounded", "exhaustive"):
            self.assertEqual(claims(result[lane]), [("demo/apple", "work-00", "claude")])

    def test_primary_recovery_uses_one_slot_per_issue(self):
        first, second = example(60), example(61)
        scope = second.snapshot.backlog[0].scope
        second.readings[scope] = Reading(scope, 61, "available", True)
        scan = run(first, second, second)["bounded"]
        self.assertEqual(claims(scan), [("demo/apple", "work-00", "codex"),
                                        ("demo/apple", "work-01", "codex")])
        self.assertEqual(scan["polls"][-1]["rows"], 0)

    def test_current_pin_and_authorization_win_over_recovery(self):
        for change, reason in (("pin", "held"), ("missing", "unknown"), ("deny", "denied"),
                               ("claimed", "claimed"), ("paid", "included_only")):
            with self.subTest(change=change):
                p = example(62)
                key = p.snapshot.backlog[0].attempt_id
                alt = p.alternatives[key]
                c = alt.candidate
                p.alternatives[key] = {
                    "pin": replace(alt, pinned=True),
                    "missing": replace(alt, pinned=None),
                    "deny": replace(alt, candidate=replace(c, authorized=False)),
                    "claimed": replace(alt, candidate=replace(c, unclaimed=False)),
                    "paid": replace(alt, candidate=replace(c, offer=replace(c.offer, extra_cents=1))),
                }[change]
                report = run(example(60), p)
                scan = report["bounded"]
                self.assertEqual(scan["claims"], [])
                retried = [v for v in scan["polls"][1]["visits"] if v["index"] == 0]
                self.assertEqual(retried[-1]["reason"], reason)
                self.assertEqual(scan["unknown"], reason == "unknown")

    def test_unknown_primary_never_unlocks_a_known_fallback_and_vice_versa(self):
        for which in ("primary", "alternative"):
            for condition in ("missing", "stale", "unconfirmed", "wrong_scope"):
                with self.subTest(which=which, condition=condition):
                    p = example(62)
                    first, *_, last = p.snapshot.backlog
                    alt = p.alternatives[first.attempt_id].candidate
                    scope = first.scope if which == "primary" else alt.scope
                    reading = p.readings[scope]
                    p.readings[scope] = {
                        "missing": None, "stale": replace(reading, observed=61),
                        "unconfirmed": replace(reading, authoritative=False),
                        "wrong_scope": replace(reading, scope=last.scope),
                    }[condition]
                    result = run(p)
                    self.assertIsNone(result["eligible_missed"])
                    self.assertTrue(result["bounded"]["unknown"])
                    self.assertEqual(result["bounded"]["claims"], [])
                    self.assertEqual(result["exhaustive"]["by_project"]["demo/apple"], 0)
                    recovered = run(p, example(63))["bounded"]
                    self.assertEqual(claims(recovered), [("demo/apple", "work-00", "claude")])

    def test_no_borrowing_review_capacity_or_bypassing_independence(self):
        polls = [review_poll(60, False), review_poll(61, None), review_poll(62, True)]
        result = run(*polls)
        for name in ("bounded", "exhaustive"):
            lane = result[name]
            self.assertEqual([p["visits"][-1]["reason"] for p in lane["polls"]],
                             ["not_independent", "unknown", "eligible"])
            self.assertEqual([c["role"] for c in lane["claims"]], ["review"])
            self.assertEqual(lane["checks"], 1)
        self.assertIsNone(result["eligible_missed"])

    def test_full_role_does_not_starve_another_role_with_one_row(self):
        p = review_poll(60, True)
        result = run(p, p, rows=1)
        self.assertEqual(result["bounded"]["claims"], result["exhaustive"]["claims"])
        self.assertEqual(result["bounded"]["claims"][0]["role"], "review")
        first = replace(p, snapshot=replace(p.snapshot, build_slots=2, review_slots=0))
        self.assertEqual(run(first, p)["bounded"]["by_project"]["demo/apple"], 2)

    def test_project_slot_opens_after_earlier_route_did_not_fit(self):
        first = example(62)
        project = first.snapshot.bundle["projects"]["demo/apple"]
        project["dispatcher"]["data"]["capacity"] = 0
        result = run(first, example(63))
        self.assertEqual(claims(result["bounded"]), [("demo/apple", "work-00", "claude")])

    def test_missing_export_is_not_an_empty_queue(self):
        missing = replace(example(60), snapshot=replace(example(60).snapshot, backlog=None))
        result = run(missing, example(62))
        self.assertIsNone(result["eligible_missed"])
        self.assertEqual(result["bounded"]["polls"][0]["gaps"], {"candidates": "missing"})
        self.assertIsNone(result["bounded"]["polls"][0]["pending"])
        self.assertEqual(result["bounded"]["polls"][0]["checks"], 0)
        empty = replace(missing, snapshot=replace(missing.snapshot, backlog=()), alternatives={})
        self.assertEqual(run(empty)["eligible_missed"], 0)

    def test_limits_charge_deferred_routes_and_retry_with_fresh_inputs(self):
        for rows, checks, stop in ((1, 2, "row_limit"), (2, 1, "lookup_limit"),
                                   (0, 0, "row_limit"), (3, 0, "lookup_limit")):
            with self.subTest(rows=rows, checks=checks):
                scan = run(example(60), example(62), rows=rows, checks=checks)["bounded"]
                self.assertEqual(scan["claims"], [])
                for page in scan["polls"]:
                    self.assertLessEqual(page["rows"], rows)
                    self.assertLessEqual(page["checks"], checks)
                    self.assertEqual(page["stop"], stop)
        result = run(example(62), example(63), checks=2)
        first, second = result["bounded"]["polls"]
        self.assertEqual(first["visits"][-1]["reason"], "lookup_limit")
        self.assertEqual(second["visits"][0]["index"], first["visits"][-1]["index"])

    def test_reservations_protect_conflicts_budget_and_project_capacity(self):
        for limit in ("path", "budget", "capacity"):
            p = example(62)
            first, second = p.snapshot.backlog[:2]
            second = replace(second, account="healthy")
            p = replace(p, snapshot=replace(p.snapshot, backlog=(first, second)))
            data = p.snapshot.bundle["projects"]["demo/apple"]["dispatcher"]["data"]
            if limit == "path":
                data["tasks"][1]["writes"] = ["parts/0/sub"]
            elif limit == "budget":
                data["budget_remaining"] = 1
            else:
                data["capacity"] = 1
            result = run(p, p, rows=2)
            for name in ("bounded", "exhaustive"):
                self.assertEqual(claims(result[name]), [("demo/apple", "work-00", "claude")])

    def test_rejects_wrong_identity_reordered_feed_and_resume_fallback(self):
        p = example(60)
        key = p.snapshot.backlog[0].attempt_id
        alternative = p.alternatives[key]
        review = review_poll(60, True)
        for bad in (replace(p, alternatives={key: p.alternatives[p.snapshot.backlog[1].attempt_id]}),
                    replace(review, alternatives={review.snapshot.resumes[1].attempt_id: alternative})):
            with self.assertRaises(ValueError):
                run(bad)
        with self.assertRaises(ValueError):
            run(p, replace(p, snapshot=replace(p.snapshot, backlog=p.snapshot.backlog[::-1])))
        with self.assertRaises(ValueError):
            run(example(61), p)
        with self.assertRaises(ValueError):
            run(p, checks=True)
