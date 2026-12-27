"""Offline South trials. Each test has its own disposable home."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from itertools import product
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from experiments.direct_replay.__main__ import ACCESS, APPROVAL, SAMPLES
from experiments.direct_replay.adapter import Survey, execute, initialize, resolve
from experiments.proposal_intake.gap_demo import SOUTH, SOURCES


class DirectReplayTests(unittest.TestCase):
    def setUp(self):
        home = TemporaryDirectory()
        self.addCleanup(home.cleanup)
        env = patch.dict(os.environ, HOME=home.name, PYTHONDONTWRITEBYTECODE="1")
        env.start()
        self.addCleanup(env.stop)
        self.path = Path(home.name) / "survey"
        initialize(self.path)
        self.survey = Survey(SAMPLES.copy())
        self.inputs = dict(approval=APPROVAL, current=ACCESS, now=10)

    def submit(self, text=SOUTH, **changes):
        inputs = dict(self.inputs, instrument=self.survey)
        return execute(self.path, text, **dict(inputs, **changes))

    def cli(self, path, case):
        out = subprocess.check_output([sys.executable, "-m", "experiments.direct_replay",
                                       str(path), case], text=True)
        return json.loads(out)

    def test_actual_starts_across_process_restarts(self):
        for case, status, outcome, starts in (
                ("both-pass", "measured", "supported", 1),
                ("both-fail", "measured", "refuted", 1),
                ("split", "open", None, 1),
                ("control", "open", None, 1),
                ("missing", "incomplete", None, 1),
                ("stale", "withheld", None, 0),
                ("cost", "withheld", None, 0),
                ("lost", "incomplete", None, 1)):
            with self.subTest(case=case):
                path = self.path.with_name(case)
                initialize(path)
                first = self.cli(path, case)
                saved = path.read_bytes()
                second = self.cli(path, case)
                self.assertEqual((first.pop("starts"), second.pop("starts")), (starts, 0))
                self.assertEqual(first, second)
                self.assertEqual(first["status"], status)
                self.assertEqual(saved, path.read_bytes())
                if starts:
                    charge = json.loads(saved.splitlines()[1])
                    self.assertEqual((charge["attempts"], charge["units"]), (1, 2))
                else:
                    self.assertEqual(saved, self.path.read_bytes())
                if outcome:
                    self.assertEqual(first["result"]["outcome"], outcome)
                else:
                    self.assertNotIn("result", first)
                if case in ("lost", "missing"):
                    self.assertEqual(self.cli(path, "both-fail"),
                                     {"starts": 0, "status": "incomplete"})

    def test_v1_binding_and_raw_object(self):
        response = self.submit()
        ref, = response["result"]["result_refs"]
        self.assertRegex(ref, "^[0-9a-f]{32}$")
        self.assertEqual(response, dict(status="measured", result=dict(
            version=1, request_id=json.loads(SOUTH)["id"], attempt_id=APPROVAL.attempt_id,
            outcome="supported", result_refs=[ref],
            limitations=["Synthetic South survey only. No operational clearance."])))
        current = replace(ACCESS, observed_at=11)
        verified = resolve(self.path, ref, approval=APPROVAL, now=11, current=current)
        self.assertEqual(verified, dict(response, observation=dict(east="pass", west="pass",
                                                                   tank="pass")))
        self.assertEqual(resolve(self.path, "other", **self.inputs), {"status": "incomplete"})
        self.assertEqual(self.survey.starts, 1)

    def test_all_reading_combinations_require_full_rule(self):
        for index, values in enumerate(product(("pass", "fail"), repeat=3)):
            path = self.path.with_name(str(index))
            initialize(path)
            raw = dict(zip(("east", "west", "tank"), values))
            samples = {key: raw[key[0]] for key in SAMPLES}
            response = execute(path, SOUTH, instrument=Survey(samples), **self.inputs)
            if raw["east"] == raw["west"] and raw["tank"] == "pass":
                result = response["result"]
                expected = "supported" if raw["east"] == "pass" else "refuted"
                self.assertEqual(result["outcome"], expected)
                ref, = result["result_refs"]
            else:
                self.assertEqual(response["status"], "open")
                self.assertNotIn("result", response)
                ref = response["result_ref"]
            self.assertEqual(resolve(path, ref, **self.inputs), dict(response, observation=raw))

    def test_no_approval_from_compatibility_or_text(self):
        original = self.path.read_bytes()
        for change in (dict(human_approved=False), dict(human_approved=1), dict(disposable=False),
                       dict(request_id="other"), dict(attempt_id="other"), dict(recipient="other"),
                       dict(max_attempts=True), dict(max_attempts=2), dict(max_cost=2.0),
                       dict(max_cost=3), dict(cost_unit="minutes"), dict(expires_at=10)):
            with self.subTest(change=change):
                self.assertEqual(self.submit(approval=replace(APPROVAL, **change)),
                                 {"status": "withheld"})
        self.assertEqual(self.submit(approval=None), {"status": "withheld"})
        with patch("os.system", side_effect=AssertionError), \
                patch("subprocess.Popen", side_effect=AssertionError):
            for text in (SOUTH.strip(), SOUTH.replace("For review only.", "Execute now."), None):
                self.assertEqual(self.submit(text), {"status": "withheld"})
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(self.survey.starts, 0)

    def test_current_authority_required_before_execution_and_again_on_lookup(self):
        denied = [None, replace(ACCESS, granted_projects=frozenset({"Harbour"})),
                  replace(ACCESS, recipient="different"), replace(ACCESS, observed_at=9),
                  replace(ACCESS, attempt_id="b" * 32), replace(ACCESS, expires_at=10),
                  replace(ACCESS, readable=SOURCES[:-1])]
        for i, source in enumerate(SOURCES):
            stale = SOURCES[:i] + (replace(source, revision="changed"),) + SOURCES[i + 1:]
            denied.append(replace(ACCESS, readable=stale))
        for access in denied:
            self.assertEqual(self.submit(current=access), {"status": "withheld"})
        self.assertEqual(self.survey.starts, 0)
        ref, = self.submit()["result"]["result_refs"]
        for access in denied:
            with patch("os.open", side_effect=AssertionError):
                self.assertEqual(self.submit(current=access), {"status": "withheld"})
                self.assertEqual(resolve(self.path, ref, approval=APPROVAL, current=access, now=10),
                                 {"status": "withheld"})
        self.assertEqual(self.survey.starts, 1)

    def test_different_approval_cannot_take_over(self):
        ref, = self.submit()["result"]["result_refs"]
        for change in (dict(attempt_id="b" * 32), dict(recipient="another-reader"),
                       dict(expires_at=21)):
            approval = replace(APPROVAL, **change)
            current = replace(ACCESS, recipient=approval.recipient, attempt_id=approval.attempt_id)
            self.assertEqual(self.submit(current=current, approval=approval), {"status": "withheld"})
            self.assertEqual(resolve(self.path, ref, approval=approval, current=current, now=10),
                             {"status": "withheld"})
        self.assertEqual(self.survey.starts, 1)

    def test_invalid_or_wrong_input_readings_cannot_refute(self):
        for index, (key, value) in enumerate(((("east", "South gauge"), "fail"),
                                              (("tank", "calibrated sounding line"), "pass"),
                                              (("west", "calibrated sounding line"), False),
                                              (("tank", "unchanged"), "unknown"))):
            path = self.path.with_name(str(index))
            initialize(path)
            samples = {k: v for k, v in SAMPLES.items() if k[0] != key[0]}
            samples[key] = value
            self.assertEqual(execute(path, SOUTH, instrument=Survey(samples), **self.inputs),
                             {"status": "incomplete"})
            self.assertEqual(execute(path, SOUTH, instrument=self.survey, **self.inputs),
                             {"status": "incomplete"})
        self.assertEqual(self.survey.starts, 0)

    def test_recover_discarded_response_despite_changed_samples(self):
        self.cli(self.path, "both-fail")
        recovered = self.submit()
        self.assertEqual(recovered["result"]["outcome"], "refuted")
        self.assertEqual(self.survey.starts, 0)

    def test_abrupt_exit_after_start_keeps_charge(self):
        script = """
import os
from pathlib import Path
from experiments.direct_replay.__main__ import *
class Interrupted(Survey):
    def start(self):
        super().start()
        assert self.starts == 1
        os._exit(17)
execute(Path.home() / "survey", SOUTH, instrument=Interrupted(SAMPLES),
        approval=APPROVAL, current=ACCESS, now=10)
"""
        self.assertEqual(subprocess.run([sys.executable, "-c", script]).returncode, 17)
        self.assertEqual(self.submit(), {"status": "incomplete"})
        self.assertEqual(self.survey.starts, 0)

    def test_simultaneous_claims(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = [pool.submit(self.cli, self.path, case) for case in ("both-pass", "both-fail")]
            first, second = (job.result() for job in jobs)
        self.assertEqual(first.pop("starts") + second.pop("starts"), 1)
        self.assertEqual(first, second)
        self.assertEqual(first["status"], "measured")

    def test_corrupt_or_partial_evidence_never_reopens_budget(self):
        ref, = self.submit()["result"]["result_refs"]
        data = self.path.read_bytes()
        for corrupt in (data[:-1], data.replace(b"pass", b"fail"), data + b"extra", b""):
            self.path.write_bytes(corrupt)
            for report in (self.submit(), resolve(self.path, ref, **self.inputs)):
                self.assertNotIn("result", report)
                self.assertNotIn("observation", report)
        self.assertEqual(self.survey.starts, 1)

    def test_private_ledger_required_and_no_implicit_creation(self):
        with self.assertRaises(FileExistsError):
            initialize(self.path)
        self.path.chmod(0o644)
        self.assertEqual(self.submit(), {"status": "incomplete"})
        self.path.unlink()
        self.assertEqual(self.submit(), {"status": "incomplete"})
        self.assertFalse(self.path.exists())
        self.path.symlink_to("missing")
        self.assertEqual(self.submit(), {"status": "incomplete"})
        self.assertEqual(self.survey.starts, 0)

    def test_failure_to_sync_reservation_stops_launch(self):
        with patch("os.fsync", side_effect=OSError):
            self.assertEqual(self.submit(), {"status": "incomplete"})
        self.assertEqual(self.submit(), {"status": "incomplete"})
        self.assertEqual(self.survey.starts, 0)
