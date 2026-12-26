"""End-to-end checks with synthetic local repositories and isolated homes."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

SCRIPT = Path(__file__).with_name("compose.py").resolve()
CHECK = [sys.executable, "check.py"]


class CompositionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.repo = self.root / "source"
        self.repo.mkdir()
        self.scratch = self.root / "scratch"
        self.scratch.mkdir()
        self.env = {
            "PATH": os.defpath, "HOME": str(self.root), "TMPDIR": str(self.scratch),
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
        }
        self.git("init", "-b", "main", "--template=")
        self.git("config", "user.name", "Example")
        self.git("config", "user.email", "example@example.invalid")
        self.commit({
            "check.py": "from api import emit\nfrom client import accept\nassert accept(emit())\n",
            "api.py": "def emit(): return 1\n",
            "client.py": "def accept(value): return value in (1, 2)\n",
        })
        self.branch("producer", "api.py", "def emit(): return 2\n")
        self.branch("consumer", "client.py", "def accept(value): return value == 1\n")
        self.branch("notes", "notes.txt", "new\n")
        self.git("checkout", "main")
        self.remote = self.root / "remote.git"
        self.git("init", "--bare", "--template=", str(self.remote))
        self.git("remote", "add", "origin", str(self.remote))
        (self.repo / "api.py").write_text("staged\n")
        self.git("add", "api.py")
        (self.repo / "api.py").write_text("unstaged\n")
        (self.repo / "draft").write_text("private to original tree\n")

    def git(self, *args):
        return subprocess.check_output(
            ["git", *args], cwd=self.repo, env=self.env, stderr=subprocess.PIPE,
        )

    def commit(self, files):
        for name, content in files.items():
            (self.repo / name).write_text(content)
        self.git("add", ".")
        self.git("commit", "-m", "Synthetic revision")

    def branch(self, name, path, text):
        self.git("checkout", "-b", name, "main")
        self.commit({path: text})

    def state(self):
        # Include the source index, refs, reflogs, worktree registration, config,
        # dirty files and the entire local remote (including any new objects).
        return {file.relative_to(self.root): file.read_bytes()
                for folder in (self.repo, self.remote)
                for file in folder.rglob("*") if file.is_file()}

    def invoke(self, *branches, command=CHECK, options=(), base="main"):
        before = self.state()
        result = subprocess.run(
            [sys.executable, str(SCRIPT), "--base", base, *options, *branches, "--", *command],
            cwd=self.repo, env=self.env, capture_output=True, timeout=20,
        )
        self.assertEqual(before, self.state())
        self.assertEqual(list(self.scratch.iterdir()), [])
        return result

    def check(self, expected, *branches, **kwargs):
        result = self.invoke(*branches, **kwargs)
        self.assertEqual(result.stderr, b"")
        report = json.loads(result.stdout)
        self.assertEqual(report["status"], expected, report)
        self.assertEqual(result.returncode,
                         {"clean": 0, "conflict": 1, "failed": 1, "inconclusive": 2}[expected])
        self.assertNotIn("approval", report)
        return report

    def test_disjoint_changes_and_isolation(self):
        hook = self.repo / ".git/hooks/post-checkout"
        hook.parent.mkdir()
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
        self.env.update(EXAMPLE_SENTINEL="ignored", GIT_DIR=str(self.repo / ".git"),
                        GIT_WORK_TREE=str(self.repo), GIT_INDEX_FILE=str(self.repo / ".git/index"),
                        GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="core.hooksPath",
                        GIT_CONFIG_VALUE_0=str(hook.parent))
        script = """
import os, subprocess, sys
from pathlib import Path
assert 'EXAMPLE_SENTINEL' not in os.environ
assert os.environ['GIT_ATTR_NOSYSTEM'] == '1'
assert Path.home() == Path.cwd().parent
assert not Path('draft').exists()
assert Path('notes.txt').read_text().strip() == 'new'
assert 'return 2' in Path('api.py').read_text()
assert not subprocess.check_output(['git', 'remote'])
assert not subprocess.check_output(['git', 'branch', '--list', 'main'])
assert sys.argv[1] == 'literal; $(false)'
Path('draft').write_text('discarded')
print('private output')
"""
        report = self.check("clean", "producer", "notes",
                            command=[sys.executable, "-c", script, "literal; $(false)"])
        self.assertEqual(report["subsets"], [])
        self.assertEqual(report["branches"], ["producer", "notes"])
        self.assertEqual(report["revisions"], {
            name: self.git("rev-parse", name).decode().strip()
            for name in ("main", "producer", "notes")
        })
        self.assertNotIn("private output", json.dumps(report))

    def test_disjoint_green_changes_disagree_on_interface(self):
        self.check("clean", "producer", "notes")
        self.check("clean", "consumer", "notes")
        report = self.check("failed", "notes", "producer", "consumer")
        self.assertEqual(report["exit"], 1)
        self.assertEqual(report["pair"], ["producer", "consumer"])
        self.assertEqual([probe["status"] for probe in report["subsets"]],
                         ["clean"] * 5 + ["failed"])

    def test_read_only_source_pack_directory(self):
        pack = self.repo / ".git/objects/pack"
        self.addCleanup(pack.chmod, pack.stat().st_mode)
        pack.chmod(0o555)
        if os.access(pack, os.W_OK):
            self.skipTest("permissions do not restrict this user")
        self.check("clean", "producer", "notes")

    def test_scratch_on_another_filesystem(self):
        other = Path("/dev/shm")
        if not os.access(other, os.W_OK | os.X_OK) or other.stat().st_dev == self.repo.stat().st_dev:
            self.skipTest("no separate writable temporary filesystem")
        with tempfile.TemporaryDirectory(dir=other) as scratch:
            self.scratch = Path(scratch)
            self.env["TMPDIR"] = scratch
            self.check("clean", "producer", "notes")
            report = self.check("failed", "producer", "consumer")
            self.assertEqual(report["pair"], ["producer", "consumer"])

    def test_text_conflict_without_running_combined_check(self):
        self.git("checkout", "-b", "alternate")
        (self.repo / "api.py").write_text("def emit(): return 1 + 0\n")
        self.git("commit", "-am", "Alternate implementation")
        report = self.check("conflict", "notes", "producer", "alternate",
                            options=["--max-subsets", "3"])
        self.assertEqual(report["at"], "alternate")
        self.assertEqual(report["pair"], ["producer", "alternate"])
        self.assertEqual(len(report["subsets"]), 3)
        report = self.check("conflict", "notes", "alternate", base="producer")
        self.assertEqual(report["diagnosis"], "conflicting branch not clean alone")
        self.assertEqual(len(report["subsets"]), 1)
        self.assertIsNone(report["pair"])
        report = self.check("conflict", "producer", "alternate", options=["--max-subsets", "0"],
                            command=[sys.executable, "-c", "raise SystemExit(3)"])
        self.assertEqual(report["subsets"], [])

    def test_budget_and_three_way_interaction(self):
        report = self.check("failed", "notes", "producer", "consumer",
                            options=["--max-subsets", "4"])
        self.assertEqual(len(report["subsets"]), 4)
        self.assertEqual(report["diagnosis"], "budget exhausted")
        self.assertIsNone(report["pair"])
        script = """
from pathlib import Path
from api import emit
from client import accept
if Path("notes.txt").exists():
    assert accept(emit())
"""
        report = self.check("failed", "notes", "producer", "consumer",
                            command=[sys.executable, "-c", script])
        self.assertEqual(report["diagnosis"], "no pair established")
        self.assertIsNone(report["pair"])

    def test_two_branch_diagnosis_reuses_full_result_and_requires_green_singles(self):
        report = self.check("failed", "producer", "consumer")
        self.assertEqual(report["pair"], ["producer", "consumer"])
        self.assertEqual(len(report["subsets"]), 2)
        report = self.check("failed", "producer", "consumer",
                            command=[sys.executable, "-c", "raise SystemExit(1)"])
        self.assertIsNone(report["pair"])
        self.assertEqual(report["subsets"][0]["status"], "failed")

    def test_interrupted_single_leaves_pair_unresolved(self):
        script = """
import os, signal
from api import emit
from client import accept
if emit() == 2 and accept(2):
    os.kill(os.getpid(), signal.SIGTERM)
assert accept(emit())
"""
        report = self.check("failed", "producer", "consumer",
                            command=[sys.executable, "-c", script])
        self.assertEqual(report["subsets"][0]["status"], "inconclusive")
        self.assertEqual(report["diagnosis"], "incomplete trials")
        self.assertIsNone(report["pair"])

    def test_timeout_stops_child_and_removes_checkout(self):
        marker = self.root / "survived"
        started = self.root / "started"
        script = """
import pathlib, subprocess, sys, time
subprocess.Popen([sys.executable, '-c',
    'import sys,time,pathlib; time.sleep(4); pathlib.Path(sys.argv[1]).touch()', sys.argv[1]])
pathlib.Path(sys.argv[2]).touch()
time.sleep(10)
"""
        report = self.check("inconclusive", "producer", "notes", options=["--timeout", "3"],
                            command=[sys.executable, "-c", script, str(marker), str(started)])
        self.assertEqual(report["reason"], "check timed out")
        self.assertEqual(report["subsets"], [])
        self.assertTrue(started.exists())
        time.sleep(2)
        self.assertFalse(marker.exists())

    def test_unavailable_input_does_not_run_check(self):
        self.git("tag", "tag-only", "notes")
        self.git("update-ref", "refs/remotes/origin/notes", "notes")
        self.git("symbolic-ref", "refs/heads/alias", "refs/heads/notes")
        marker = self.root / "ran"
        for name in ("missing", "tag-only", "origin/notes", "alias", "notes~1", "producer", "main"):
            with self.subTest(name=name):
                self.check("inconclusive", "producer", name,
                           command=[sys.executable, "-c",
                                    "import pathlib,sys; pathlib.Path(sys.argv[1]).touch()",
                                    str(marker)])
        self.assertFalse(marker.exists())
        self.check("inconclusive", "producer", "notes", base="missing")
        self.git("config", "remote.origin.promisor", "true")
        self.check("inconclusive", "producer", "notes")
        self.git("config", "--unset", "remote.origin.promisor")
        (self.repo / ".git/shallow").write_bytes(self.git("rev-parse", "main"))
        report = self.check("inconclusive", "producer", "notes")
        self.assertEqual(report["reason"], "shallow repository")

    def test_check_unavailable_and_unrelated_history(self):
        self.check("inconclusive", "producer", "notes", command=["missing-synthetic-check"])
        self.check("inconclusive", "producer", "notes",
                   command=[sys.executable, "-c", "raise SystemExit(127)"])
        orphan = self.git("commit-tree", "main^{tree}", "-m", "Unrelated").strip().decode()
        self.git("branch", "unrelated", orphan)
        self.check("inconclusive", "unrelated", "notes")

    def test_cli_requires_bounded_settings_and_explicit_command(self):
        for options in (["--timeout", "0"], ["--max-subsets", "-1"], ["--max-subsets", "21"]):
            self.assertEqual(self.invoke("producer", "notes", options=options).returncode, 2)
        self.assertEqual(self.invoke("producer", "notes", command=[]).returncode, 2)
        self.assertEqual(self.invoke("producer").returncode, 2)


if __name__ == "__main__":
    unittest.main()
