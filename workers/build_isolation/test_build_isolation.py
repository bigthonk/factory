"""Offline checks. Run with unittest discovery from the repository root."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from workers import build_isolation as runner
from workers.build_isolation import Artifact, Evidence, result_for, run


ACCESS = "public-synthetic"
REVISION = "a" * 40


def script(path, label):
    path.write_text(f'#!/bin/sh\necho {label}\ntest "$1" = {label}\n')
    path.chmod(0o700)


def native(path, label):
    program = f"""
        #include <stdio.h>
        #include <string.h>
        int main(int argc, char **argv) {{
            puts("{label}");
            return argc != 2 || strcmp(argv[1], "{label}") != 0;
        }}
    """
    subprocess.run(
        ["cc", "-x", "c", "-", "-o", path], input=program.encode(), check=True,
        cwd=path.parent, timeout=20,
        env={"HOME": str(path.parent), "TMPDIR": str(path.parent), "PATH": os.defpath},
    )


def identity(path, revision=REVISION):
    return Artifact(hashlib.sha256(path.read_bytes()).hexdigest(), "probe", revision)


class IsolationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).absolute()
        temp = patch.object(tempfile, "tempdir", str(self.root))
        temp.start()
        self.addCleanup(temp.stop)
        self.shared = self.root / "probe"
        script(self.shared, "alpha")
        self.expected = identity(self.shared)

    def race(self, build):
        # Each builder measures its own output before publishing to the same path.
        def publish(label, revision, ready=None):
            directory = self.root / label
            directory.mkdir()
            staging = directory / self.shared.name
            build(staging, label)
            artifact = identity(staging, revision)
            if ready is not None:
                self.assertTrue(ready.wait(30))
            staging.replace(self.shared)
            return artifact

        captured = threading.Event()
        launch = runner._execute
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(publish, "alpha", REVISION)
            second = pool.submit(publish, "bravo", "b" * 40, captured)
            alpha = first.result()

            def after_capture(fd, args):
                captured.set()
                second.result()
                control = subprocess.run(
                    [self.shared, "alpha"], cwd=self.root, timeout=5, capture_output=True,
                    env={"HOME": str(self.root), "TMPDIR": str(self.root)},
                )
                self.assertEqual((control.stdout, control.returncode), (b"bravo\n", 1))
                return launch(fd, args)

            with patch.object(runner, "_execute", after_capture):
                checked = run(self.shared, alpha, ["alpha"], access=ACCESS)

        bravo = second.result()
        self.assertNotEqual(alpha.sha256, bravo.sha256)
        self.assertEqual(checked, Evidence(alpha, "passed", "exit"))
        self.assertEqual(result_for(bravo, checked), "incompatible")
        late = run(self.shared, alpha, access=ACCESS)
        self.assertEqual(result_for(alpha, late), "incompatible")
        self.assertEqual(result_for(bravo, late), "unknown")
        other = run(self.shared, bravo, ["bravo"], access=ACCESS)
        self.assertEqual(other, Evidence(bravo, "passed", "exit"))
        self.assertEqual(identity(self.shared, bravo.revision), bravo)

    def test_racing_script_builds(self):
        self.race(script)

    @unittest.skipUnless(shutil.which("cc", path=os.defpath), "optional C compiler")
    def test_racing_native_builds(self):
        self.race(native)

    def test_evidence_requires_all_three_fields(self):
        check = run(self.shared, self.expected, ["wrong"], access=ACCESS)
        self.assertEqual(result_for(self.expected, check), "failed")
        for field, value in [("sha256", "b" * 64), ("target", "other"),
                             ("revision", "b" * 40)]:
            self.assertEqual(result_for(replace(self.expected, **{field: value}), check),
                             "incompatible")
        self.assertEqual(result_for(self.expected, None), "unknown")
        self.assertEqual(result_for(self.expected, replace(check, artifact=None)), "unknown")
        self.assertEqual(result_for(self.expected, replace(check, reason="timeout")), "unknown")

    def test_no_access_or_unknown_provenance_never_opens_source(self):
        with patch.object(runner, "_capture") as capture:
            self.assertEqual(run(self.shared, self.expected, access="other"),
                             Evidence(None, "unknown", "access"))
            for expected in (None, replace(self.expected, revision="unknown"),
                             replace(self.expected, revision="0" * 40),
                             replace(self.expected, sha256="short"),
                             replace(self.expected, target="UNKNOWN"),
                             replace(self.expected, target="")):
                self.assertEqual(run(self.shared, expected, access=ACCESS),
                                 Evidence(None, "unknown", "provenance"))
            capture.assert_not_called()

    def test_invalid_sources_and_size_limit(self):
        with patch.object(runner, "_execute") as launch:
            with patch.object(runner, "MAX_BYTES", self.shared.stat().st_size - 1):
                self.assertEqual(run(self.shared, self.expected, access=ACCESS).reason, "size")
            link = self.root / "alias"
            link.symlink_to(self.shared)
            pipe = self.root / "pipe"
            os.mkfifo(pipe)
            self.shared.chmod(0o600)
            for path in (self.root, link, pipe, self.shared):
                self.assertEqual(run(path, self.expected, access=ACCESS).reason, "not_executable")
            self.shared.unlink()
            self.assertEqual(run(self.shared, self.expected, access=ACCESS),
                             Evidence(None, "unknown", "unavailable"))
            launch.assert_not_called()

    def test_wrong_digest_or_invalid_arguments_never_launch(self):
        with patch.object(runner, "_execute") as launch:
            wrong = replace(self.expected, sha256="b" * 64)
            refused = run(self.shared, wrong, access=ACCESS)
            self.assertIsNone(refused.artifact)
            self.assertEqual(result_for(wrong, refused), "incompatible")
            for args in ("alpha", [None], ["alpha\0"]):
                self.assertEqual(run(self.shared, self.expected, args, access=ACCESS).reason,
                                 "arguments")
            launch.assert_not_called()

    def test_change_mid_copy(self):
        with runner._private_file() as private, patch.object(runner, "_CHUNK", 4):
            write = private.write

            def write_chunk(chunk):
                result = write(chunk)
                self.shared.write_bytes(b"short")
                return result

            with patch.object(private, "write", write_chunk):
                self.assertEqual(runner._capture(self.shared, private, self.expected), "changed")

    def test_change_during_capture_even_if_private_digest_matches(self):
        seal = runner.fcntl.fcntl
        for replace_name in (False, True):
            script(self.shared, "alpha")

            def mutate(*args):
                if replace_name:
                    other = self.root / "other"
                    script(other, "alpha")
                    other.replace(self.shared)
                else:
                    self.shared.write_bytes(b"changed")
                return seal(*args)

            with patch.object(runner.fcntl, "fcntl", mutate), \
                    patch.object(runner, "_execute") as launch:
                self.assertEqual(run(self.shared, self.expected, access=ACCESS),
                                 Evidence(None, "unknown", "changed"))
                launch.assert_not_called()

    def test_copy_is_sealed_then_released_even_on_error(self):
        def inspect(fd, args):
            with self.assertRaises(PermissionError):
                os.write(fd, b"more")
            raise OSError

        with patch.object(runner, "_execute", side_effect=inspect) as launch:
            self.assertEqual(run(self.shared, self.expected, access=ACCESS).outcome, "unknown")
            with self.assertRaises(OSError):
                os.fstat(launch.call_args.args[0])

    def test_isolated_environment_and_cleanup(self):
        self.shared.write_text(
            '#!/bin/sh\n[ "$PWD" = "$HOME" ] && [ "$TMPDIR" = "$HOME" ] '
            '&& [ -z "$FIXTURE_PARENT" ]\n'
        )
        with patch.dict(os.environ, FIXTURE_PARENT="present"):
            check = run(self.shared, identity(self.shared), access=ACCESS)
        self.assertEqual(check.outcome, "passed")
        self.assertEqual(list(self.root.iterdir()), [self.shared])

    def test_closed_standard_descriptors(self):
        # Close the streams in a disposable process, leaving the test runner alone.
        probe = """
import os, sys
from pathlib import Path
from workers.build_isolation import Artifact, run
expected = Artifact(sys.argv[2], 'probe', 'a' * 40)
for fd in (0, 1, 2):
    os.close(fd)
check = run(Path(sys.argv[1]), expected, ['alpha'], access='public-synthetic')
sys.exit(0 if check.outcome == 'passed' else 1)
"""
        subprocess.run(
            [sys.executable, "-BS", "-c", probe, self.shared, self.expected.sha256],
            check=True, timeout=5, env={"HOME": str(self.root), "TMPDIR": str(self.root)},
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )

    def test_unexpected_exit_and_timeout_are_unknown(self):
        for body, reason in [("exit 2", "unexpected_exit"), ("while :; do :; done", "timeout")]:
            self.shared.write_text("#!/bin/sh\n" + body + "\n")
            expected = identity(self.shared)
            with patch.object(runner, "TIMEOUT", 0.5):
                check = run(self.shared, expected, access=ACCESS)
            self.assertEqual(check.reason, reason)
            self.assertEqual(result_for(expected, check), "unknown")
            self.assertEqual(list(self.root.iterdir()), [self.shared])

    def test_preserve_foreign_files(self):
        self.shared.write_text("#!/bin/sh\necho keep > neighbor\n")
        self.assertEqual(run(self.shared, identity(self.shared), access=ACCESS).outcome, "unknown")
        neighbor, = self.root.glob("build-check-*/neighbor")
        self.assertEqual(neighbor.read_text(), "keep\n")

    def test_cleanup_error_preserves_timeout(self):
        self.shared.write_text("#!/bin/sh\necho keep > neighbor\nwhile :; do :; done\n")
        with patch.object(runner, "TIMEOUT", 0.5):
            check = run(self.shared, identity(self.shared), access=ACCESS)
        self.assertEqual(check.reason, "timeout")
        neighbor, = self.root.glob("build-check-*/neighbor")
        self.assertEqual(neighbor.read_text(), "keep\n")
