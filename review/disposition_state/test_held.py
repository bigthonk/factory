"""Exercise the real router and inspect its input at the handoff."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from review import route
from review.disposition_state.state import AccessDenied, assess


SAMPLE = Path(__file__).with_name("events.jsonl")
POLICY = SAMPLE.with_name("policy.json")


class HeldTests(unittest.TestCase):
    def setUp(self):
        self.events = route.load(SAMPLE)
        self.decision = self.events[-1]
        self.items = self.decision["decisions"]
        self.policy = json.loads(POLICY.read_text(encoding="utf-8"))
        self.router = patch.object(route, "route", wraps=route.route)
        self.calls = self.router.start()
        self.addCleanup(self.router.stop)

    def run_case(self, events=None, head="g1", eligible=("arbiter",), humans=("arbiter",),
                 policy=None):
        return assess(iter(self.events if events is None else events), issue="grid", head=head,
                      eligible=eligible, route_held=True, humans=humans, policy=policy)

    def stopped(self, **options):
        result = self.run_case(**options)
        self.calls.assert_not_called()
        self.assertIn(result["status"], ("missing", "refused"))
        self.assertIsNone(result["recommendation"])
        return result

    def test_one_canonical_case_and_one_call(self):
        self.events.insert(1, dict(self.events[0], id="elsewhere", issue="other"))
        self.events[2]["findings"].append(dict(self.events[2]["findings"][0], id="style",
                                               severity="nit"))
        self.events[3]["findings"] = [dict(self.events[2]["findings"][0],
                                           id="zero", same_as="empty")]
        self.items[0]["id"] = "zero"
        self.events.append(self.decision.copy())
        result = self.run_case(humans=[" ARBITER "])
        self.calls.assert_called_once()
        self.assertEqual(self.calls.call_args.kwargs, {"held_head": "g1"})
        replay, = self.calls.call_args.args
        self.assertEqual([e["id"] for e in replay],
                         ["start", "r1", "r2", "r3", "r4", "r5", "decision"])
        self.assertEqual([f["id"] for f in replay[1]["findings"]], ["empty"])
        self.assertEqual(replay[2]["findings"][0]["id"], "empty")
        self.assertEqual(replay[-1]["decisions"][0], dict(self.items[0], id="empty",
                                                         reported_as="zero"))
        self.assertEqual(self.items[0]["id"], "zero")
        self.assertEqual(result["assessment"]["findings"]["empty"]["reports"], ["r1", "r2"])
        self.assertEqual(result["review"], "r5")
        self.assertEqual(result["disposition"], "decision")
        self.assertEqual(result["unresolved"], [])
        self.assertEqual(result["recommendation"], "check")
        self.assertEqual(result["review_rounds_remaining"], 0)

    def test_only_verified_fixes_on_current_head_reach_router(self):
        first = self.events[1]
        first["findings"].append(dict(first["findings"][0], id="edge"))
        self.events[0]["revision"] = first["revision"] = "old"
        self.events.insert(2, dict(self.events[0], id="edit", kind="revised",
                                   revision="g1", minute=1))
        proof = self.items[0]["evidence"]
        self.events[3]["fixed"] = [dict(id="empty", evidence=proof, passed=False),
                                   dict(id="edge", evidence=proof)]
        result = self.run_case(eligible=["reader", "arbiter"])
        replay, = self.calls.call_args.args
        self.assertEqual([f["id"] for f in replay[3]["fixed"]], ["edge"])
        self.assertEqual(result["assessment"]["ignored"], ["r2"])
        self.assertEqual(result["recommendation"], "check")

    def test_superseded_and_author_fixes_cannot_remove_old_blocker(self):
        proof = dict(id="empty", evidence=self.items[0]["evidence"])
        self.events[0]["revision"] = self.events[1]["revision"] = "old"
        self.events[2].update(revision="middle", fixed=[proof])
        self.events[3].update(reviewer=" WRITER ", fixed=[proof])
        self.events.insert(3, dict(self.events[0], id="edit", kind="revised",
                                   revision="g1", minute=2))
        self.events.insert(2, dict(self.events[0], id="previous", kind="revised",
                                   revision="middle", minute=1))
        result = self.run_case(eligible=["writer", "reader", "arbiter"])
        replay, = self.calls.call_args.args
        self.assertFalse(any(e.get("fixed") for e in replay))
        self.assertEqual(result["assessment"]["findings"]["empty"]["superseded"], ["r2"])
        self.assertEqual(result["assessment"]["ignored"], ["r3"])
        self.assertEqual(result["recommendation"], "check")

    def test_rejection_keeps_the_independent_objection(self):
        self.decision["disposition"] = "reject"
        self.items[0].update(decision="uphold")
        result = self.run_case()
        self.assertEqual(result["unresolved"], ["empty"])
        self.assertEqual(result["assessment"]["objections"], ["decision"])
        self.assertEqual(result["recommendation"], "escalate")

    def test_repair_routes_each_upheld_finding(self):
        self.decision["disposition"] = "repair"
        for item in self.items:
            item.update(decision="uphold", command="grid test", paths=["grid.py"])
        result = self.run_case()
        self.assertEqual(result["recommendation"], "repair")
        self.assertEqual(result["unresolved"], ["empty", "width"])
        self.assertEqual(result["escalation_owner"], "operator")
        self.assertNotIn("grid.py", json.dumps(result))

    def test_later_dissent_and_new_blocker_survive(self):
        first = self.events[1]["findings"][0]
        self.events.append(dict(self.events[1], id="late", minute=7,
                                findings=[first, dict(first, id="lost")]))
        result = self.stopped()
        self.assertEqual(result["reason"], "conflicting findings or decisions")
        self.assertEqual(result["unresolved"], ["empty", "lost", "width"])
        findings = result["assessment"]["findings"]
        self.assertEqual(findings["empty"]["reports"], ["r1", "late"])
        self.assertEqual(findings["lost"]["reports"], ["late"])

    def test_conflicting_humans_in_either_order(self):
        other = dict(self.decision, id="other", adjudicator="second", disposition="reject",
                     decisions=[dict(self.items[0], decision="uphold"), self.items[1]])
        for pair in ([other, self.decision], [self.decision, other]):
            result = self.stopped(events=self.events[:-1] + pair, eligible=["arbiter", "second"],
                                  humans=["arbiter", "second"])
            self.assertEqual(result["unresolved"], ["empty", "width"])
            self.assertEqual(result["assessment"]["findings"]["empty"]["status"], "ambiguous")

    def test_amendment_invalidates_both_old_and_new_pin_for_old_clearance(self):
        self.events.append(dict(self.events[0], id="amend", kind="revised",
                                revision="g2", minute=7))
        for head in ("g1", "g2", "g", "G2"):
            result = self.stopped(head=head)
            self.assertEqual(result["unresolved"], ["empty", "width"])
            for row in result["assessment"]["findings"].values():
                self.assertEqual(row["superseded"], ["decision"])

    def test_actor_and_human_trust_come_from_caller(self):
        self.decision.update(human=True, eligible=True)
        self.assertEqual(self.stopped(humans=[])["status"], "missing")
        self.stopped(eligible=[])
        for actor in (" Writer ", "Reader"):
            self.decision.update(adjudicator=actor)
            self.stopped(eligible=[actor], humans=[actor])
        self.decision.update(adjudicator="arbiter", authenticated=False)
        self.stopped()

    def test_no_ordinary_partial_mislinked_or_contradictory_clearance(self):
        ordinary = self.decision.copy()
        del ordinary["review"], ordinary["disposition"]
        for decision in (ordinary, dict(self.decision, decisions=self.items[:1]),
                         dict(self.decision, review="r1"),
                         dict(self.decision, decisions=[dict(i, evidence=None) for i in self.items]),
                         dict(self.decision, decisions=[dict(i, decision="uphold") for i in self.items])):
            result = self.stopped(events=self.events[:-1] + [decision])
            self.assertEqual(result["unresolved"], ["empty", "width"])
        self.stopped(events=self.events[:-1])
        del self.events[5]["verdict"]
        self.stopped()

    def test_no_case_or_missing_observation_differs_from_observed_empty(self):
        self.assertEqual(self.stopped(events=[])["status"], "missing")
        self.events[1]["findings"] = []
        self.items.clear()
        del self.events[5]["findings"]
        self.assertEqual(self.stopped()["status"], "missing")
        self.events[5]["findings"] = []
        self.events.append(dict(self.events[0], kind="passed", minute=7, id="green"))
        result = self.run_case()
        self.assertEqual(result["assessment"]["status"], "no_blockers")
        self.assertEqual(result["recommendation"], "operator decision")

    def test_untrusted_check_and_regression_never_advance(self):
        self.events.append(dict(self.events[0], id="check", minute=7, kind="passed",
                                authenticated=None))
        self.stopped()
        self.events[-1] = dict(self.events[1], id="v", kind="verification", verifier="other",
                               minute=7, findings=[dict(self.events[1]["findings"][0], id="new")])
        self.assertIn("new", self.stopped()["unresolved"])

    def test_router_rejection_never_drops_a_hold(self):
        self.decision.update(disposition="repair")
        self.items[0].update(decision="uphold", command="grid test", paths=["../outside"])
        result = self.run_case()
        self.calls.assert_called_once()
        self.assertEqual(result["status"], "refused")
        self.assertEqual(result["unresolved"], ["empty", "width"])
        self.assertIsNone(result["recommendation"])

    def test_same_pinned_agent_needs_explicit_permission(self):
        self.decision.update(policy=self.policy, human=True, verified=True)
        missing = self.stopped(humans=[])
        self.assertEqual(missing["status"], "missing")
        required = self.stopped(humans=[], policy=dict(self.policy, human_only=True))
        self.assertEqual((required["status"], required["reason"]), ("refused", "human required"))
        for hold in (missing, required):
            self.assertEqual(hold["unresolved"], ["empty", "width"])
        allowed = self.run_case(humans=[], policy=self.policy)
        self.calls.assert_called_once()
        self.assertEqual(allowed["policy"], dict(id="grid-policy", decision_class="routine",
                                                 human_only=False, kind="agent"))
        self.assertEqual(allowed["review"], "r5")
        self.assertEqual(allowed["disposition"], "decision")
        self.assertEqual(allowed["unresolved"], [])
        self.assertEqual(allowed["recommendation"], "check")
        self.assertEqual(allowed["assessment"], self.run_case()["assessment"])

    def test_reserved_case_requires_consistent_policy_and_confirmed_human(self):
        reserved = dict(self.policy, decision_class="reserved", human_only=True)
        self.stopped(humans=[], policy=reserved)
        self.stopped(policy=self.policy)  # agent also named as a confirmed human
        person = dict(reserved, kind="human")
        self.assertEqual(self.stopped(humans=[], policy=person)["status"], "missing")
        for policy, humans in ((reserved, []), (person, ["arbiter"])):
            hold = self.stopped(humans=humans, policy=dict(policy, human_only=False))
            self.assertEqual(hold["reason"], "conflicting policy")
        self.assertEqual(self.run_case(policy=person)["recommendation"], "check")

    def test_policy_cannot_replace_trust_or_evidence(self):
        self.stopped(humans=[], eligible=[], policy=self.policy)
        for key in self.policy:
            with self.subTest(key=key):
                incomplete = self.policy.copy()
                del incomplete[key]
                self.assertEqual(self.stopped(humans=[], policy=incomplete)["status"], "missing")
        for change in (dict(verified=False), dict(kind="unknown"), dict(decision_class="other")):
            hold = self.stopped(humans=[], policy=dict(self.policy, **change))
            self.assertEqual(hold["status"], "refused")
        for change in (dict(human_only=0), dict(verified=1), dict(override=True)):
            with self.assertRaises(ValueError):
                self.run_case(humans=[], policy=dict(self.policy, **change))
        self.decision["authenticated"] = False
        self.stopped(humans=[], policy=self.policy)
        self.decision["authenticated"] = True
        del self.items[0]["evidence"]
        self.stopped(humans=[], policy=self.policy)

    def test_policy_scope_must_match_the_entire_handoff(self):
        for key in ("case", "issue", "head", "review", "disposition", "adjudicator"):
            with self.subTest(key=key):
                changed = dict(self.policy, **{key: "elsewhere"})
                self.assertEqual(self.stopped(humans=[], policy=changed)["status"], "refused")
        self.events.append(dict(self.events[0], id="amend", kind="revised",
                                revision="g2", minute=7))
        self.stopped(humans=[], policy=self.policy)

    def test_owner_aliases_cover_earlier_authors_and_reviewers(self):
        self.events.insert(1, dict(self.events[0], id="edit", kind="revised"))
        self.events[0].update(author="former", revision="g0")
        self.events[2].update(reviewer="prior")
        owners = dict(self.policy["owners"], former="pine", prior="birch")
        for alias in owners:
            with self.subTest(alias=alias):
                incomplete = owners.copy()
                del incomplete[alias]
                policy = dict(self.policy, owners=incomplete)
                self.assertEqual(self.stopped(humans=[], policy=policy)["status"], "missing")
                if alias != "arbiter":
                    policy = dict(self.policy, owners=dict(owners, **{alias: " ASH "}))
                    self.assertEqual(self.stopped(humans=[], policy=policy)["reason"], "shared ownership")
        for extra in ({" ARBITER ": "cedar"}, {"reader": "oak"}):
            self.stopped(humans=[], policy=dict(self.policy, owners={**owners, **extra}))
        self.assertEqual(self.run_case(humans=[], policy=dict(self.policy, owners=owners))["status"],
                         "routed")

    def test_dissent_after_agent_judgment_keeps_the_hold_and_evidence(self):
        self.events.append(dict(self.events[1], id="late", minute=7))
        result = self.stopped(humans=[], policy=self.policy)
        self.assertEqual(result["unresolved"], ["empty", "width"])
        finding = result["assessment"]["findings"]["empty"]
        self.assertEqual(finding["status"], "ambiguous")
        self.assertEqual(finding["reports"], ["r1", "late"])
        self.assertEqual(finding["judgments"], [dict(event="decision", decision="dismiss")])

    def test_agent_cannot_waive_checks_or_approve(self):
        for kind, expected in (("failed", "escalate"), ("passed", "operator decision")):
            check = dict(self.events[0], id="check", minute=7, kind=kind)
            row = self.run_case(events=self.events + [check], humans=[], policy=self.policy)
            self.assertEqual((row["recommendation"], row["checks"]), (expected, kind))
            self.assertEqual(row["review_rounds_remaining"], 0)
            self.assertEqual(row["escalation_owner"], "operator")

    def test_policy_access_checked_even_for_missing_history(self):
        with self.assertRaises(AccessDenied):
            self.run_case(events=[], policy=dict(self.policy, hidden={"authorized": None}))
        with self.assertRaises(ValueError):
            assess(self.events, issue="grid", head="g1", policy=self.policy)

    def cli(self, *args):
        with tempfile.TemporaryDirectory() as home:
            path = Path(home) / "history.jsonl"
            data = "\n".join(map(json.dumps, self.events))
            path.write_text(data, encoding="utf-8")
            proc = subprocess.run(
                [sys.executable, "-B", "-m", "review.disposition_state.state", str(path),
                 "--issue", "grid", "--head", "g1", "--eligible", "arbiter", "--route", *args],
                env={"HOME": home, "PYTHONNOUSERSITE": "1", "PATH": ""},
                capture_output=True, text=True, check=False)
            self.assertEqual(list(Path(home).iterdir()), [path])
            self.assertEqual(path.read_text(encoding="utf-8"), data)
            return proc

    def test_cli_returns_only_pointers_and_fails_closed(self):
        self.items[0]["reason"] = "withheld"
        result = self.cli("--human", "arbiter")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(json.loads(result.stdout), self.run_case())
        for value in ("withheld", "arbiter", "writer", "grid wide", "truncated"):
            self.assertNotIn(value, result.stdout)
        result = self.cli()
        self.assertEqual(result.returncode, 1)
        self.assertIsNone(json.loads(result.stdout)["recommendation"])
        self.events.append(dict(self.events[0], id="other", issue="other", minute=8,
                                nested={"authorized": None, "text": "withheld"}))
        result = self.cli("--human", "arbiter")
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, "")
        self.assertNotIn("withheld", result.stderr)
        self.assertIn("access unavailable", result.stderr)

    def test_policy_cli_keeps_owner_details_private_and_rejects_conflicts(self):
        result = self.cli("--policy", str(POLICY))
        self.assertEqual(result.returncode, 0)
        self.assertEqual(json.loads(result.stdout), self.run_case(humans=[], policy=self.policy))
        for private in ("arbiter", "reader", "ash", "elm", "grid wide"):
            self.assertNotIn(private, result.stdout)
        repeated = self.cli("--policy", str(POLICY), "--policy", str(POLICY))
        self.assertEqual((repeated.returncode, repeated.stdout), (2, ""))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "policy.json"
            for data in ('{"human_only":true,"human_only":false}', 'null',
                         '{"withheld":{"authorized":false}}'):
                path.write_text(data, encoding="utf-8")
                result = self.cli("--human", "arbiter", "--policy", str(path))
                self.assertEqual((result.returncode, result.stdout), (2, ""))
                self.assertNotIn("withheld", result.stderr)
