"""Observe the serial fixture. Only fresh decisions go back to the gate."""
from integrations.exograph.client.smoke import check
from integrations.exograph.reader_authority.test_reader_authority import FixtureAudit

from . import INDEX


# Each lookup opens at most three sessions, in this order. Short circuits
# produce prefixes. Never infer a successful session from an open attempt.
PURPOSES = {
    "screen": ("status", "index", "status"),
    "evidence": ("status", "journal", "source"),
    "release": ("status", "index", "status"),
}


class Profile(FixtureAudit):
    """One disposable reader, with a shadow of the first screen audit only."""

    def __init__(self):
        self.observed = {"assignment": {}, "action": {}}
        self.phase = "assignment"
        self.comparisons = {}
        self.session = 0
        self.active = False
        self.saved = None

    def after_delivery(self):
        check(not self.active)
        self.phase = "action"

    def open(self):
        sessions = self.observed[self.phase]
        check(not self.active and len(sessions) < len(PURPOSES))
        self.session += 1
        self.active = True
        self.purpose = tuple(PURPOSES)[len(sessions)]
        self.calls = sessions[self.purpose] = []

    def tool(self, name):
        check(self.active)
        self.calls.append(name)
        check(tuple(self.calls) == PURPOSES[self.purpose][:len(self.calls)])

    def close(self):
        self.saved = None
        self.active = False

    def compare(self, report, policy, body):
        # Always run and return the real comparison. A shadow match can
        # neither supply the reader's status nor influence its handoff.
        code = super().compare(report, policy, body)
        if self.active and self.purpose == "screen":
            self.shadow(INDEX.revision, code)
        return code

    def shadow(self, revision, code):
        scope = (self.phase, self.session, revision)
        verdict = {0: "match", 1: "policy_mismatch"}.get(code, "indeterminate")
        if self.calls == ["status"] and code == 0:
            self.saved = (scope, verdict)
        elif self.saved is not None:
            previous, reused = self.saved
            self.saved = None
            if previous == scope and tuple(self.calls) == PURPOSES["screen"]:
                self.comparisons[self.phase] = dict(fresh=verdict, reused=reused)

    def report(self):
        observed = {}
        for phase, sessions in self.observed.items():
            calls = [call for group in sessions.values() for call in group]
            status = calls.count("status")
            observed[phase] = dict(open_attempts=len(sessions), by_purpose=sessions,
                                   status=status, reads=len(calls) - status)
        changed = any(row["fresh"] != row["reused"] for row in self.comparisons.values())
        candidate = dict(audits=self.comparisons, possible_status_savings=len(self.comparisons),
                         verdict_changed=changed)
        return dict(observed=observed, candidate=candidate)
