"""Resume a charged file control and inspect the exact isolated child input."""

from dataclasses import asdict, replace
import json
from unittest.mock import Mock

from integrations.exograph.brief_candidates import Result
from integrations.exograph.brief_candidates.ranking import Report
from integrations.exograph.worker_write.record import sha256
from providers.contract import Budget, Request
from workers.assignment_evidence.briefing import FIELD, INCOMPLETE
from workers.assignment_evidence.demo import launch_wire
from workers.checkpoints.assignment import Reference, render_resumed
from workers.checkpoints.test_access import AccessFixture, REF
from workers.checkpoints.test_resume import observation
from workers.leases import LEASE_MINUTES


FOR = Reference("probe", "local-1", Report("run-a", "two", "two copies log:4\n"))
AGAINST = Reference("experiment", REF, Report("run-b", "one", 'one copy "résumé" 🧪 log:5\n'))


def digest(ref):
    return sha256(asdict(ref))


def approved(ref):
    return Result("approved", "exact_scope", "private preview", digest(ref))


class ResumedAssignment(AccessFixture):
    def setUp(self):
        super().setUp()
        self.task = Request(
            self.attempt, "A", "default", "Investigate duplicate saves. Cite the résumé.",
            Budget(3, 7, 256, 512, 2), (("workload", json.dumps({"fallback": "abstain"})),),
            exclude_providers=frozenset({"claude", "gemini"}))
        self.candidates = {digest(ref): ref for ref in (FOR, AGAINST)}
        self.reviews = {ref: approved(ref) for ref in (FOR, AGAINST)}
        self.complete = self.expected(FOR.report.line + AGAINST.report.line)
        self.marker = self.expected(INCOMPLETE)
        self.limit = len(self.complete)

    def expected(self, text=None):
        data = asdict(self.task)
        if text is not None:
            data["untrusted"] += ((FIELD, text),)
        return json.dumps(data, default=sorted).encode("ascii")

    def render(self, **changes):
        args = dict(request=self.task, current=self.base, recipient="reader", destination="Quill",
                    grants={REF: self.proof}, byte_limit=self.limit, required={"one", "two"},
                    candidates=self.candidates, review=self.reviews.get)
        return render_resumed(self.root, **dict(args, **changes))

    def received(self, expected, **changes):
        assignment = self.render(**changes)
        self.assertEqual(assignment.wire, expected)
        self.assertLessEqual(len(assignment.wire), changes.get("byte_limit", self.limit))
        # The isolated fixture checks the digest of its entire stdin.
        self.assertEqual(launch_wire(assignment.wire)["pool"], "abstain")
        return assignment.selection

    def test_revoke_only_counterexample_restore_and_reprice(self):
        files = [self.root / name for name in ("leases.sqlite", self.old + ".json")]
        before = [path.read_bytes() for path in files]
        access = self.proof.access
        policy = replace(access.policy, granted_projects=access.policy.granted_projects - {"Loft"})
        revoked = replace(self.proof, access=replace(access, policy=policy))
        review = Mock(side_effect=self.reviews.get)
        missing = self.received(self.marker, grants={REF: revoked}, review=review,
                                byte_limit=self.limit + 100)
        review.assert_called_once_with(FOR)
        self.assertEqual(missing.selected, ())

        restored = replace(self.proof, access=replace(access))
        for delta in (-1, 0, 1):
            expected = self.marker if delta < 0 else self.complete
            selection = self.received(expected, grants={REF: restored}, byte_limit=self.limit + delta)
            if delta < 0:
                self.assertEqual(selection.reason, "insufficient_budget")
                self.assertEqual(selection.selected, ())
            else:
                self.assertEqual(selection.selected, (digest(FOR), digest(AGAINST)))
        self.assertEqual([path.read_bytes() for path in files], before)
        self.assertEqual(self.history, [self.proof.result.trial])

    def test_replacement_needs_its_own_review_and_uses_current_cost(self):
        alternate = replace(AGAINST, report=replace(AGAINST.report, line="one copy log:8\n"))
        short = self.expected(alternate.report.line + FOR.report.line)
        del self.candidates[digest(AGAINST)]
        self.candidates[digest(alternate)] = alternate
        self.received(self.marker)
        self.reviews[alternate] = approved(AGAINST)
        self.received(self.marker)
        self.reviews[alternate] = Result("pending", "review_required", digest=digest(alternate))
        self.received(self.marker)
        self.reviews[alternate] = approved(alternate)
        self.received(self.marker, grants={})
        self.received(short, byte_limit=len(short))

    def test_reselect_an_independent_alternative_after_revocation(self):
        self.checks["replica"] = observation(7, "case.py")
        self.publish()
        other = Reference("replica", "local-7", Report("run-c", "one", "one copy log:9\n"))
        self.candidates[digest(other)] = other
        self.received(self.marker, grants={})
        self.reviews[other] = approved(other)
        result = self.received(self.expected(other.report.line + FOR.report.line), grants={})
        self.assertEqual(result.selected, (digest(other), digest(FOR)))

    def test_missing_and_swapped_bindings_or_changed_input(self):
        for ref in (replace(AGAINST, check="legacy"), replace(AGAINST, check="land"),
                    replace(AGAINST, check="probe"), replace(AGAINST, evidence="evidence-922")):
            self.received(self.marker, candidates={digest(FOR): FOR, digest(ref): ref},
                          review=approved)
        self.received(self.marker, candidates={digest(FOR): FOR})
        self.received(self.marker, candidates={digest(FOR): AGAINST, digest(AGAINST): FOR})
        self.received(self.marker, recipient="other")
        self.commit("rules", "changed")
        self.received(self.marker, current=self.git("rev-parse", "HEAD"))

    def test_missing_empty_denied_and_unresolved_are_distinct(self):
        for changes in (dict(candidates=None), dict(required=None), dict(review=None),
                        dict(review=lambda ref: Result("unknown", "unavailable"))):
            self.assertEqual(self.received(self.marker, **changes).status, "unknown")
        empty = self.received(self.expected(), required=set(), candidates={})
        self.assertEqual(empty.status, "no_hits")
        denied = self.received(self.expected(), grants={},
                               review=lambda ref: Result("withheld", "denied"))
        self.assertEqual(denied.status, "withheld")
        unknown = replace(AGAINST, report=replace(AGAINST.report, execution=None))
        result = self.received(self.marker, candidates={digest(FOR): FOR, digest(unknown): unknown},
                               review=approved)
        self.assertEqual(result.reason, "unresolved_outcome")

    def test_refuse_stale_request_wrong_lease_or_impossible_limit(self):
        for field in (FIELD, "memory_brief", "memory_review"):
            with self.assertRaises(ValueError):
                self.render(request=replace(self.task, untrusted=((field, "old"),)))
        for changes in (dict(id=self.old), dict(issue="other")):
            with self.assertRaises(PermissionError):
                self.render(request=replace(self.task, **changes))
        self.received(self.marker, byte_limit=len(self.marker))
        for limit in (len(self.marker) - 1, len(self.expected()) - 1, True, -1):
            with self.assertRaises(ValueError):
                self.render(byte_limit=limit)

    def test_release_fence_covers_review(self):
        def delayed(ref):
            if ref == AGAINST:
                self.leases.advance(1)
            return approved(ref)

        with self.assertRaisesRegex(ValueError, "release tick"):
            self.render(review=delayed)
        self.received(self.marker)
        self.leases.advance(LEASE_MINUTES - 1)
        with self.assertRaises(PermissionError):
            self.render()

    def test_changed_or_missing_checkpoint_does_not_release_old_lines(self):
        def changed(ref):
            if ref == AGAINST:
                self.publish()
            return approved(ref)

        with self.assertRaisesRegex(ValueError, "checkpoint changed"):
            self.render(review=changed)
        for attempt in (self.attempt, self.old):
            (self.root / (attempt + ".json")).unlink()
        review = Mock()
        self.received(self.marker, review=review)
        review.assert_not_called()
