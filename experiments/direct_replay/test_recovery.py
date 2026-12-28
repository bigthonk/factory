"""Kill a disposable executor without returning its response to the dispatcher."""
from dataclasses import asdict, replace
from hashlib import sha256
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from experiments.direct_replay.__main__ import ACCESS, APPROVAL, LostReply, SAMPLES
from experiments.direct_replay.adapter import Survey, execute, initialize, recover, resolve
from experiments.proposal_intake.gap_demo import SOUTH


def interrupted_executor(boundary, case):
    samples = SAMPLES.copy()
    if case in ("split", "both-fail"):
        samples["east", "calibrated sounding line"] = "fail"
    if case == "both-fail":
        samples["west", "calibrated sounding line"] = "fail"
    survey = Survey(samples)

    def checkpoint(stage):
        print(stage, survey.starts, flush=True)
        if stage == boundary:
            os.kill(os.getpid(), signal.SIGKILL)

    execute(Path.home() / "ledger", SOUTH, instrument=survey, approval=APPROVAL,
            current=ACCESS, now=10, checkpoint=checkpoint)
    raise AssertionError("executor returned")


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        home = TemporaryDirectory()
        self.addCleanup(home.cleanup)
        env = patch.dict(os.environ, HOME=home.name, PYTHONDONTWRITEBYTECODE="1")
        env.start()
        self.addCleanup(env.stop)
        self.path = Path.home() / "ledger"
        initialize(self.path)
        self.fresh = dict(approval=APPROVAL, current=replace(ACCESS, observed_at=11), now=11)
        self.unresolved = dict(status="unresolved", request_id=APPROVAL.request_id,
                               attempt_id=APPROVAL.attempt_id)

    def interrupt(self, boundary, case="both-fail"):
        child = subprocess.run([sys.executable, "-m", "experiments.direct_replay.test_recovery",
                                boundary, case], stdout=subprocess.PIPE, text=True, timeout=15)
        self.assertEqual(child.returncode, -signal.SIGKILL)
        stages = ["after_charge 0", "after_report 1", "after_persist 1"]
        count = {"after_charge": 1, "after_report": 2, "after_persist": 3}[boundary]
        self.assertEqual(child.stdout.splitlines(), stages[:count])
        saved = self.path.read_bytes()
        lines = saved.splitlines()
        self.assertEqual(len(lines), 4 if boundary == "after_persist" else 2)
        self.assertEqual(json.loads(lines[1]), dict(approval=asdict(APPROVAL), attempts=1, units=2))
        self.addCleanup(lambda: self.assertEqual(self.path.read_bytes(), saved))

    def check_restart(self):
        with patch.object(Survey, "start", side_effect=AssertionError):
            report = recover(self.path, SOUTH, **self.fresh)
        output = subprocess.check_output([sys.executable, "-m", "experiments.direct_replay",
                                          str(self.path), "recover"], text=True, timeout=15)
        self.assertEqual(json.loads(output), report)

        # No result, reference or even charge status after revocation.
        for current in (None, ACCESS, replace(ACCESS, observed_at=11, granted_projects=frozenset()),
                        replace(ACCESS, observed_at=11, readable=ACCESS.readable[:-1])):
            with patch("os.open", side_effect=AssertionError):
                self.assertEqual(recover(self.path, SOUTH, **dict(self.fresh, current=current)),
                                 {"status": "withheld"})

        survey = Survey(SAMPLES.copy())
        for changes in (dict(attempt_id="b" * 32), dict(recipient="different"), dict(expires_at=21)):
            other = replace(APPROVAL, **changes)
            current = replace(self.fresh["current"], recipient=other.recipient,
                              attempt_id=other.attempt_id)
            inputs = dict(approval=other, current=current, now=11)
            self.assertEqual(recover(self.path, SOUTH, **inputs), {"status": "withheld"})
            self.assertEqual(execute(self.path, SOUTH, instrument=survey, **inputs),
                             {"status": "withheld"})
        retry = execute(self.path, SOUTH, instrument=survey, **self.fresh)
        self.assertEqual(survey.starts, 0)
        self.assertEqual(retry, {"status": "incomplete"} if report == self.unresolved else report)
        return report

    def test_kill_after_charge(self):
        self.interrupt("after_charge")
        self.assertEqual(self.check_restart(), self.unresolved)

    def test_kill_after_report(self):
        self.interrupt("after_report", "both-pass")
        self.assertEqual(self.check_restart(), self.unresolved)

    def test_lost_reply_stays_unresolved(self):
        survey = LostReply(SAMPLES.copy())
        report = execute(self.path, SOUTH, instrument=survey, approval=APPROVAL,
                         current=ACCESS, now=10)
        self.assertEqual(report, {"status": "incomplete"})
        self.assertEqual(survey.starts, 1)
        saved = self.path.read_bytes()
        self.assertEqual(self.check_restart(), self.unresolved)
        self.assertEqual(self.path.read_bytes(), saved)

    def test_kill_after_persist(self):
        self.interrupt("after_persist")
        report = self.check_restart()
        self.assertEqual(report["status"], "measured")
        self.assertEqual(report["result"]["outcome"], "refuted")
        ref, = report["result"]["result_refs"]
        self.assertEqual(resolve(self.path, ref, **self.fresh),
                         dict(report, observation=dict(east="fail", west="fail", tank="pass")))

    def test_kill_after_persist_supported(self):
        self.interrupt("after_persist", "both-pass")
        report = self.check_restart()
        self.assertEqual(report["result"]["outcome"], "supported")
        self.assertEqual(report["result"]["result_refs"], ["e8429c3f86956c9ee1a043fbb20bf725"])

    def test_kill_after_persist_open_observation(self):
        self.interrupt("after_persist", "split")
        report = self.check_restart()
        self.assertEqual(report, dict(status="open", result_ref=report["result_ref"]))
        self.assertEqual(resolve(self.path, report["result_ref"], **self.fresh),
                         dict(report, observation=dict(east="fail", west="pass", tank="pass")))

    def test_recovery_never_initializes_or_launches(self):
        header = self.path.read_bytes()
        self.assertEqual(recover(self.path, SOUTH, **self.fresh), {"status": "withheld"})
        self.assertEqual(self.path.read_bytes(), header)
        self.path.unlink()
        self.assertEqual(recover(self.path, SOUTH, **self.fresh), {"status": "incomplete"})
        self.assertFalse(self.path.exists())

    def test_damaged_or_foreign_record_is_unresolved(self):
        execute(self.path, SOUTH, instrument=Survey(SAMPLES), **self.fresh)
        saved = self.path.read_bytes()
        self.assertEqual(recover(self.path, SOUTH.strip(), **self.fresh), {"status": "withheld"})
        foreign = self.path.with_name("other")
        initialize(foreign)
        execute(foreign, SOUTH, instrument=Survey(SAMPLES),
                **dict(self.fresh, approval=replace(APPROVAL, expires_at=21)))
        prefix = b"".join(saved.splitlines(keepends=True)[:2])
        partial = b'{"east":"fail","west":"fail"}\n'
        digest = sha256(prefix.split(b"\n", 1)[1] + partial).hexdigest().encode()
        for damaged in (saved[:-1], saved.replace(b"pass", b"fail"), saved + b"extra",
                        prefix + b"\xff", prefix + b"{}\n", prefix + b"x" * 4096,
                        prefix + partial + digest + b"\n",
                        prefix + foreign.read_bytes().split(b"\n", 2)[2]):
            self.path.write_bytes(damaged)
            self.assertEqual(recover(self.path, SOUTH, **self.fresh), self.unresolved)
            self.assertEqual(self.path.read_bytes(), damaged)


if __name__ == "__main__":
    interrupted_executor(*sys.argv[1:])
