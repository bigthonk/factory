"""Exercise the real sealed-file runner and receipt generator offline."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
import hashlib
import json
import os
from pathlib import Path
import select
import shlex
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from examples.verified_binary import TestPlan, observe, verify
from workers.build_isolation import Artifact


ACCESS = "public-synthetic"
REVISION = "a" * 40


def stage(directory, label, barrier=""):
    directory.mkdir()
    path = directory / "probe"
    path.write_text(f"""#!/bin/sh
if [ "$1" = --version ]; then echo 1.0; exit 0; fi
[ "$1" = --check ] || exit 2
{barrier}
echo {label}
test "$2" = {label}
""", encoding="utf-8")
    path.chmod(0o700)
    return path, Artifact(hashlib.sha256(path.read_bytes()).hexdigest(), "probe-linux", REVISION)


class VerifiedBinaryTests(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.root = Path(home.name).absolute()
        storage = patch.object(tempfile, "tempdir", str(self.root))
        storage.start()
        self.addCleanup(storage.stop)
        self.source, self.alpha = stage(self.root / "first", "alpha")
        self.plan = TestPlan("run-1", replace(self.alpha), "alpha")

    def check(self, build, attempt, verdict):
        decision = verify(build, attempt, access=ACCESS)
        self.assertEqual(decision["verdict"], verdict)
        if verdict in ("passed", "failed"):
            self.assertEqual(decision["artifact"], asdict(build))
            record = decision["receipt"]
            self.assertEqual(record["verdict"], verdict)
            self.assertEqual(record["revision"], build.revision)
            self.assertEqual(record["run_id"], attempt.plan.run_id)
            self.assertEqual(record["platform"], "linux")
            self.assertEqual(record["totals"][verdict], 1)
            self.assertEqual(record["suites"]["probe"]["checks"],
                             {"emits:" + attempt.plan.output: verdict})
        else:
            self.assertIsNone(decision["artifact"])
            self.assertIsNone(decision["receipt"])
        return decision["reason"]

    def control(self, path, *args):
        with tempfile.TemporaryDirectory() as home:
            result = subprocess.run(
                [path, *args], capture_output=True, text=True, timeout=5, cwd=home,
                env={"HOME": home, "TMPDIR": home},
            )
            return result.stdout, result.returncode

    def pipe(self, name):
        path = self.root / name
        os.mkfifo(path, 0o600)
        fd = os.open(path, os.O_RDWR | os.O_NONBLOCK)
        self.addCleanup(os.close, fd)
        return shlex.quote(str(path)), fd

    def test_replace_while_running(self):
        ready, reader = self.pipe("ready")
        release, writer = self.pipe("release")
        barrier = f'echo ready > {ready} || exit 2\nread -r go < {release} || exit 2'
        first, alpha = stage(self.root / "paused", "alpha", barrier)
        second, bravo = stage(self.root / "second", "bravo")
        self.assertEqual(first.name, second.name)
        for path in (first, second):
            self.assertEqual(self.control(path, "--version"), ("1.0\n", 0))
        self.assertNotEqual(alpha.sha256, bravo.sha256)
        shared = self.root / "probe"
        first.replace(shared)
        plan = TestPlan("race", replace(alpha), "alpha")
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(observe, shared, alpha, plan, access=ACCESS)
            try:
                self.assertTrue(select.select([reader], [], [], 5)[0])
                self.assertEqual(os.read(reader, 64), b"ready\n")
                second.replace(shared)
                self.assertEqual(self.control(shared, "--check", "alpha"), ("bravo\n", 1))
                self.assertFalse(pending.done())
            finally:
                os.write(writer, b"go\n")
            pinned = pending.result(timeout=5)

        self.check(alpha, pinned, "passed")
        self.check(bravo, pinned, "incompatible")
        late = observe(shared, alpha, replace(plan, run_id="late"), access=ACCESS)
        self.assertIsNone(late.launch.artifact)
        self.check(alpha, late, "incompatible")
        fresh = observe(shared, bravo, TestPlan("fresh", bravo, "bravo"), access=ACCESS)
        self.check(bravo, fresh, "passed")
        self.check(alpha, fresh, "incompatible")

    def test_replace_before_exec(self):
        second, bravo = stage(self.root / "second", "bravo")
        launch = subprocess.run

        def switch_then_run(*args, **kwargs):
            second.replace(self.source)
            return launch(*args, **kwargs)

        with patch.object(subprocess, "run", switch_then_run):
            pinned = observe(self.source, self.alpha, self.plan, access=ACCESS)
        self.assertEqual(self.control(self.source, "--check", "alpha"), ("bravo\n", 1))
        self.check(self.alpha, pinned, "passed")
        self.check(bravo, pinned, "incompatible")

    def test_wrong_claim_or_review_build_loses_credit(self):
        good = observe(self.source, self.alpha, self.plan, access=ACCESS)
        self.check(self.alpha, good, "passed")
        for field, value in [("target", "probe-other"), ("revision", "b" * 40),
                             ("sha256", "b" * 64)]:
            with self.subTest(field=field):
                other = replace(self.alpha, **{field: value})
                self.check(other, good, "incompatible")
                plan = replace(self.plan, claim=other, run_id="wrong-" + field)
                wrong = observe(self.source, self.alpha, plan, access=ACCESS)
                self.assertEqual(wrong.launch.outcome, "passed")
                record = json.loads(wrong.record)
                self.assertEqual(record["artifact"], asdict(other))
                self.assertEqual(record["receipt"]["verdict"], "passed")
                self.assertEqual(self.check(self.alpha, wrong, "incompatible"), "claim_mismatch")

    def test_substituted_or_missing_record(self):
        first = observe(self.source, self.alpha, self.plan, access=ACCESS)
        second = observe(self.source, self.alpha, replace(self.plan, run_id="run-2"), access=ACCESS)
        self.check(self.alpha, second, "passed")
        changed = json.loads(first.record)
        changed["artifact"]["target"] = "probe-other"
        for record in (None, second.record, json.dumps(changed, sort_keys=True)):
            self.check(self.alpha, replace(first, record=record), "unknown")
        self.check(self.alpha, replace(first, launch=None), "unknown")
        self.check(self.alpha, first, "passed")

    def test_assertion_failure_requires_matching_identity(self):
        plan = replace(self.plan, output="bravo")
        negative = observe(self.source, self.alpha, plan, access=ACCESS)
        self.check(self.alpha, negative, "failed")
        self.check(replace(self.alpha, target="other"), negative, "incompatible")
        self.assertEqual(list(self.root.iterdir()), [self.source.parent])

    def test_missing_or_invalid_provenance(self):
        self.check(self.alpha, None, "unknown")
        for invalid in (None, replace(self.alpha, revision=""), replace(self.alpha, target="unknown"),
                        replace(self.alpha, sha256="0" * 64)):
            with self.subTest(identity=invalid):
                missing = observe(self.source, invalid, self.plan, access=ACCESS)
                self.check(self.alpha, missing, "unknown")
                plan = replace(self.plan, claim=invalid)
                unbound = observe(self.source, self.alpha, plan, access=ACCESS)
                self.check(self.alpha, unbound, "unknown")
                self.check(invalid, unbound, "unknown")

    def test_no_access_at_capture_or_handoff(self):
        with patch("examples.verified_binary.run") as launch:
            self.assertIsNone(observe(self.source, self.alpha, self.plan, access="denied"))
            launch.assert_not_called()
        good = observe(self.source, self.alpha, self.plan, access=ACCESS)
        self.assertEqual(verify(self.alpha, good, access="denied"),
                         dict(verdict="unknown", reason="access", artifact=None, receipt=None))

    def test_unavailable_execution_or_receipt(self):
        missing = observe(self.root / "absent", self.alpha, self.plan, access=ACCESS)
        self.assertEqual(self.check(self.alpha, missing, "unknown"), "unavailable")
        good = observe(self.source, self.alpha, self.plan, access=ACCESS)
        with patch("examples.verified_binary.receipt", side_effect=OSError):
            self.assertEqual(self.check(self.alpha, good, "unknown"), "receipt_unavailable")
        with patch("examples.verified_binary.receipt", return_value={"verdict": "incomplete"}):
            self.assertEqual(self.check(self.alpha, good, "unknown"), "receipt_disagrees")
        self.assertEqual(list(self.root.iterdir()), [self.source.parent])
