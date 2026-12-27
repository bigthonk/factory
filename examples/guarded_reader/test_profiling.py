"""Check the public profile against the original receiver on the same cases."""
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from examples.guarded_reader import __main__ as demo
from examples.guarded_reader.profiling import Profile


class ProfileTests(unittest.TestCase):
    def test_observed_calls_and_shadow_decisions(self):
        # Action status, reads, potential skips across both phases, final state.
        expected = {
            "scoped": (5, 4, 2, "ready"),
            "delegated": (1, 0, 1, "withheld"),
            "changed_source": (3, 3, 2, "withheld"),
            "dropped": (0, 0, 1, "withheld"),
            "empty": (2, 1, 2, "no_hits"),
            "missing": (1, 1, 1, "withheld"),
            "during_read": (2, 1, 2, "withheld"),
        }
        output = io.StringIO()
        with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, {"HOME": home}, clear=True):
            with redirect_stdout(output):
                self.assertEqual(demo.main(["--profile"]), 0)
            report = json.loads(output.getvalue())
            self.assertEqual(report["decision"], "reject")
            self.assertEqual(set(report["cases"]), set(expected))
            for name, row in report["cases"].items():
                with self.subTest(name=name), demo.TeamService() as server:
                    server.memory = demo.ScopedMemory()
                    control = demo.exercise(server, name)
                    observed = row.pop("observed")
                    candidate = row.pop("candidate")
                    self.assertEqual(row, control)
                    status, reads, possible, state = expected[name]
                    self.assertEqual(row["final"], state)
                    self.assertEqual(row["pool"], "large" if state == "ready" else "abstain")
                    self.assertEqual((row["status"], row["reads"]), (5 + status, 4 + reads))
                    self.assertEqual(observed["assignment"], dict(
                        status=5, reads=4, open_attempts=3, by_purpose=dict(
                            screen=["status", "index", "status"],
                            evidence=["status", "journal", "source"],
                            release=["status", "index", "status"])))
                    action = observed["action"]
                    self.assertEqual((action["status"], action["reads"]), (status, reads))
                    if name == "scoped":
                        self.assertEqual(action, observed["assignment"])
                    match = dict(fresh="match", reused="match")
                    audits = dict(assignment=match)
                    if possible == 2:
                        audits["action"] = match
                    if name == "during_read":
                        audits["action"] = dict(fresh="policy_mismatch", reused="match")
                    self.assertEqual(candidate, dict(audits=audits, possible_status_savings=possible,
                                                     verdict_changed=name == "during_read"))

    def test_no_shadow_across_scope_changes(self):
        for field in ("phase", "session", "revision"):
            with self.subTest(field=field):
                profile = Profile()
                profile.open()
                profile.tool("status")
                profile.shadow("r2", 0)
                profile.tool("index")
                if field == "phase":
                    profile.phase = "action"
                elif field == "session":
                    profile.session += 1
                profile.tool("status")
                profile.shadow("r3" if field == "revision" else "r2", 1)
                self.assertEqual(profile.comparisons, {})
                self.assertIsNone(profile.saved)

    def test_failed_read_clears_the_shadow_on_close(self):
        profile = Profile()
        profile.open()
        profile.tool("status")
        profile.shadow("r2", 0)
        profile.tool("index")
        profile.close()
        self.assertIsNone(profile.saved)
        self.assertEqual(profile.comparisons, {})
