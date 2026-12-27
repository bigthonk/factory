"""All Git state, inputs and outputs are synthetic and temporary."""
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from integrations.exograph import artifact_observer as observer
from integrations.exograph.outcomes.retention import assess


OUTCOMES = "integrations.exograph.outcomes"
SAMPLE = Path(__file__).resolve().parents[1] / "outcomes" / "sample.json"


class ObserverTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.env = dict(HOME=str(self.home), PATH=os.defpath, PYTHONNOUSERSITE="1",
                        GIT_CONFIG_NOSYSTEM="1", GIT_ALLOW_PROTOCOL="")
        self.init("sha1")
        self.worker = self.commit(b'{"pool":"large","extra":"private-fixture"}')
        self.data = json.loads(SAMPLE.read_text(encoding="utf-8"))
        check = self.data["trials"][0].pop("check")
        del check["observed"]
        self.rule = dict(check, project="p0", repository="sample/pools", vault="demo",
                         issue="1", change="pull-11", expected="large", path="config/pool.json",
                         field="pool", op="equals", value="large")
        self.accept(self.worker)
        self.output = self.home / "checked.json"

    def init(self, algorithm):
        self.repo = self.home / algorithm
        self.repo.mkdir()
        self.file = self.repo / "config" / "pool.json"
        self.file.parent.mkdir()
        self.git("init", "-q", "--template=", "--object-format=" + algorithm)
        self.git("config", "user.name", "fixture")
        self.git("config", "user.email", "fixture@example.invalid")

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.repo, env=self.env,
                                       timeout=5).decode("ascii").strip()

    def commit(self, raw):
        self.file.write_bytes(raw)
        self.git("add", ".")
        self.git("commit", "-qm", "fixture")
        return self.git("rev-parse", "HEAD")

    def accept(self, revision):
        self.data["landing"]["revision"] = self.data["acceptance"]["revision"] = revision
        self.rule["revision"] = revision

    def cli(self, success=True, raw_source=None, raw_rule=None):
        source, rule = self.home / "input.json", self.home / "rule.json"
        source.write_text(raw_source or json.dumps(self.data), encoding="ascii")
        rule.write_text(raw_rule or json.dumps(self.rule), encoding="ascii")
        result = subprocess.run(
            [sys.executable, "-m", observer.__name__, "--repo", self.repo,
             "--rule", rule, "--input", source, "--output", self.output],
            capture_output=True, env=self.env, timeout=10)
        if not success:
            self.assertEqual(result.returncode, 2)
            self.assertEqual(result.stdout, b"")
            self.assertEqual(result.stderr,
                             b"Invalid arguments, authorization, snapshot or file. See --help.\n")
            return
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, b"")
        self.assertEqual(stat.S_IMODE(self.output.stat().st_mode), 0o600)
        raw = self.output.read_bytes()
        self.assertNotIn(b"private-fixture", raw)
        self.assertNotIn(b"pool.json", raw)
        rows = subprocess.check_output(
            [sys.executable, "-m", OUTCOMES, "--project", "p0", "--input", self.output],
            env=self.env, timeout=10)
        self.output.unlink()
        return json.loads(result.stdout), json.loads(rows)[0]

    def test_review_changes_only_the_accepted_tree(self):
        retained = self.git("commit-tree", "HEAD^{tree}", "-p", self.worker, "-m", "retain")
        reverted = self.commit(b'{"pool":"small-private-fixture"}')
        missing = self.commit(b'{"other":"private-fixture"}')
        self.git("checkout", "-q", "--detach", self.worker)
        for revision, status, expected in ((retained, "match", True),
                                           (reverted, "mismatch", False),
                                           (missing, "unknown", None)):
            with self.subTest(status=status):
                self.accept(revision)
                report, row = self.cli()
                self.assertEqual(report, {"status": status})
                self.assertEqual(row, dict(trial=1, delivered=True, cited=True, applied=True,
                                           retained=expected,
                                           reverted=None if expected is None else not expected))
                self.assertEqual(self.git("rev-parse", "HEAD"), self.worker)
                self.assertEqual(self.git("status", "--porcelain"), "")
                self.assertEqual(json.loads(self.file.read_bytes())["pool"], "large")

    def result(self):
        snapshot, status = observer.observe(self.repo, self.data, self.rule)
        self.assertNotIn("check", self.data["trials"][0])
        row = assess(snapshot, "p0")[0][0]
        if status == "unknown":
            self.assertNotIn("observed", snapshot["trials"][0]["check"])
            self.assertIsNone(row["retained"])
            self.assertIsNone(row["reverted"])
        return status

    def test_replace_refs_and_ambient_git_state_cannot_change_result(self):
        other = self.commit(b'{"pool":"small"}')
        self.git("replace", self.worker, other)
        self.git("gc", "--quiet")
        with patch.dict(os.environ, {"GIT_DIR": str(self.home), "GIT_OBJECT_DIRECTORY": "/",
                                     "GIT_CONFIG_COUNT": "bogus"}):
            self.assertEqual(self.result(), "match")
        self.accept(other)
        self.assertEqual(self.result(), "mismatch")

    def test_sha256_and_exact_size_limit(self):
        self.init("sha256")
        self.accept(self.commit(b'{"pool":"large"}'.ljust(65536)))
        self.assertEqual(self.result(), "match")
        self.git("gc", "--quiet")
        self.assertEqual(self.result(), "match")

    def test_misfiled_object_is_not_an_observation(self):
        original = self.git("rev-parse", "HEAD:config/pool.json")
        self.commit(b'{"pool":"small"}')
        wrong = self.git("rev-parse", "HEAD:config/pool.json")
        objects = self.repo / ".git" / "objects"
        target = objects / original[:2] / original[2:]
        target.unlink()
        target.write_bytes((objects / wrong[:2] / wrong[2:]).read_bytes())
        self.assertEqual(self.result(), "unknown")

    def test_absent_object_wrong_type_and_unavailable_blob(self):
        blob = self.git("rev-parse", "HEAD:config/pool.json")
        self.git("tag", "-a", "review", "-m", "fixture")
        for revision in ("1" * 40, blob, self.git("rev-parse", "review")):
            self.accept(revision)
            self.assertEqual(self.result(), "unknown")
        self.accept(self.worker)
        (self.repo / ".git" / "objects" / blob[:2] / blob[2:]).unlink()
        self.assertEqual(self.result(), "unknown")

    def test_links_submodules_and_directories(self):
        self.file.unlink()
        self.file.symlink_to("../target")
        (self.repo / "target").write_bytes(b'{"pool":"large"}')
        self.git("add", ".")
        self.git("commit", "-qm", "link")
        self.accept(self.git("rev-parse", "HEAD"))
        for path in ("config/pool.json", "config/pool.json/child", "config", "missing"):
            self.rule["path"] = path
            self.assertEqual(self.result(), "unknown")
        self.git("update-index", "--add", "--cacheinfo", "160000", self.worker, "nested")
        self.git("commit", "-qm", "gitlink")
        self.accept(self.git("rev-parse", "HEAD"))
        self.rule["path"] = "nested/config/pool.json"
        self.assertEqual(self.result(), "unknown")

    def test_malformed_missing_or_oversized_is_unknown(self):
        for raw in (b"invalid", b"\xff", b'{"pool":"large","pool":"small"}',
                    b'{"pool":null}', b'{"pool":NaN}', b'{"pool":1e999}', b'{"pool":[]}',
                    b'{"pool":true}', b'{"pool":"' + b"x" * 257 + b'"}',
                    b'{"pool":"small"}' + b" " * 65536):
            self.accept(self.commit(raw))
            self.assertEqual(self.result(), "unknown")

    def test_typed_integer_threshold_and_equality(self):
        self.accept(self.commit(b'{"pool":1}'))
        for op, value, status in (("at_least", 1, "match"), ("at_least", 2, "mismatch"),
                                  ("equals", True, "unknown"), ("equals", 1, "match")):
            self.rule.update(op=op, value=value)
            self.assertEqual(self.result(), status)

    def test_boolean_and_reserved_negative_label(self):
        self.accept(self.commit(b'{"pool":true}'))
        self.rule["value"] = True
        self.assertEqual(self.result(), "match")
        self.rule["value"] = False
        self.rule["expected"] = self.data["trials"][0]["actions"][0]["expected"] = "different"
        report, row = self.cli()
        self.assertEqual(report, {"status": "mismatch"})
        self.assertIs(row["reverted"], True)

    def test_invalid_rules_and_mismatched_authority_never_read(self):
        changes = [dict(path=path) for path in
                   ("", "/escape", "../escape", "a/./b", "a//b", "a\\b", "a:b",
                    ".git/config", "a/*", "a/" * 9 + "b", "a\0b", "x" * 65)]
        changes += [dict(revision=rev) for rev in ("HEAD", self.worker[:12], self.worker + "~")]
        changes += [dict(project="p1"), dict(repository="sample/other"), dict(vault="else"),
                    dict(issue="2"), dict(attempt="b"), dict(change="pull-2"),
                    dict(expected="other"), dict(evidence="other"), dict(artifact="other"),
                    dict(revision="a" * 40), dict(by="READER"), dict(by="author"),
                    dict(independent=False), dict(minute=6), dict(minute=10),
                    dict(op="regex"), dict(op="at_least", value=True), dict(value="x" * 257),
                    dict(field="*"), dict(command="other")]
        with patch.object(observer, "read_blob") as read:
            for change in changes:
                with self.subTest(change=change), self.assertRaises(ValueError):
                    observer.observe(self.repo, self.data, dict(self.rule, **change))
            self.data["events"].append(dict(id="again", kind="reopened", issue="1", minute=8))
            with self.assertRaises(ValueError):
                self.result()
            read.assert_not_called()

    def test_wrong_root_redirects_and_alternates_are_refused(self):
        link = self.home / "link"
        link.symlink_to(self.repo)
        nested = self.repo / "config"
        (nested / ".git").write_text("gitdir: ../.git\n", encoding="ascii")
        for root in (link, nested, self.home):
            with self.assertRaises((ValueError, OSError)):
                observer.observe(root, self.data, self.rule)
        (self.repo / ".git/objects/info/alternates").touch()
        with self.assertRaises(ValueError):
            self.result()

    def test_nested_json_has_only_generic_diagnostic(self):
        nested = "[" * 3000 + "0" + "]" * 3000
        self.cli(success=False, raw_source=nested)
        self.cli(success=False, raw_rule=nested)
        self.assertFalse(self.output.exists())

    def test_private_files_and_diagnostics(self):
        self.rule["field"] = "private-fixture" * 600
        self.cli(success=False)
        self.assertFalse(self.output.exists())
        self.rule["field"] = "pool"
        self.data["trials"][0]["check"] = {"observed": "private-fixture"}
        self.cli(success=False)
        self.assertFalse(self.output.exists())
        del self.data["trials"][0]["check"]
        self.output.write_bytes(b"keep")
        self.cli(success=False)
        self.assertEqual(self.output.read_bytes(), b"keep")
