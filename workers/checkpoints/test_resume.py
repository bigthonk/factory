"""Offline replacement drill with two disposable, standalone Git worktrees."""

import json
import shutil
from unittest.mock import patch

from workers.checkpoints.brief import resume
from workers.checkpoints.test_checkpoints import CheckpointFixture
from workers.checkpoints.tree import observe, valid_revision
from workers.leases import LEASE_MINUTES


def observation(number, *inputs, result="pass"):
    return dict(kind="observation", result=result, evidence=f"local-{number}",
                inputs=list(inputs))


class ResumeFixture(CheckpointFixture):
    def setUp(self):
        super().setUp()
        self.git("config", "--local", "factory.repository", "fixture")
        self.commit("rules", "ok")
        self.git("branch", "-f", "main", "HEAD")
        self.base = self.git("rev-parse", "main")
        self.checks = {
            "parse": observation(1, "case.py"),
            "validate": observation(2, "rules", result="fail"),
            "integration": observation(3, "case.py", "rules"),
            "land": dict(kind="approval", result="pass", evidence="local-4"),
            "legacy": dict(result="pass", evidence="local-5"),
            "uncited": dict(observation(6, "rules"), evidence=None),
        }

    def commit(self, path, value):
        if value is None:
            self.git("rm", path)
        else:
            (self.workspace / path).write_text(value)
            self.git("add", path)
        self.git("commit", "-m", "update")

    def publish(self):
        request = self.request()
        request["progress"] = dict(completed=["private-step"], next="private-advice",
                                   checks=self.checks)
        result = self.cli("save", json.dumps(request).encode())
        self.assertEqual(result.returncode, 0, result.stderr)

    def replace(self, *, interrupt=False, history=True, issue="A"):
        self.publish()
        # Prepare a local mirror before interruption. No reads of the old checkout
        # are possible during resume, even for a source-only topic commit.
        mirror = self.root / "mirror"
        self.git("clone", "--bare", "--no-hardlinks", ".", str(mirror))
        if interrupt:
            self.interrupt(self.request())
        self.old = self.attempt
        self.leases.advance(LEASE_MINUTES)
        shutil.rmtree(self.workspace)
        replacement = self.leases.claim(issue)
        self.attempt = replacement.attempt_id
        self.workspace = replacement.workspace
        if history:
            self.git("clone", "--no-hardlinks", "-b", "main", str(mirror), ".")
        else:
            self.git("init", "-b", "main")
            self.commit("case.py", "example = 1\n")
            self.commit("rules", "ok")
        self.git("config", "--local", "factory.repository", "fixture")

    def brief(self):
        current = self.git("rev-parse", "HEAD")
        database = self.root / "leases.sqlite"
        before = database.read_bytes()
        result = self.cli("resume", options=("--current", current))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, b"")
        self.assertEqual(before, database.read_bytes())
        self.assertLess(len(result.stdout), 8192)
        for hidden in (b"private-", b"case.py", b"rules", b"fixture", b"local-4", b"local-5"):
            self.assertNotIn(hidden, result.stdout)
        brief = json.loads(result.stdout)
        self.assertEqual(brief["current"], current)
        return brief


class Resume(ResumeFixture):
    def test_interruption_then_unrelated_base_skips_verified_step(self):
        def run(cache):
            executed = []
            results = {}
            for name, path, expected in (("parse", "case.py", "example = 1\n"),
                                         ("legacy", "rules", "ok")):
                if name in cache:
                    results[name] = cache[name]["result"]
                else:
                    executed.append(name)
                    value = (self.workspace / path).read_text()
                    results[name] = "pass" if value == expected else "fail"
            return results, executed

        original, _ = run({})
        for name, result in original.items():
            self.checks[name]["result"] = result
        self.replace(interrupt=True)
        self.commit("notes", "unrelated")
        self.assertEqual(self.read()["status"], "invalidated")
        brief = self.brief()
        self.assertEqual(brief, dict(
            status="assessed", current=self.git("rev-parse", "HEAD"),
            observations={
                "parse": dict(result="pass", evidence="local-1"),
                "validate": dict(result="fail", evidence="local-2"),
                "integration": dict(result="pass", evidence="local-3"),
            },
            renew_approvals=["land"],
            rerun=dict(legacy="inputs_unknown", uncited="evidence_missing"),
        ))
        # A successor only needs the uncached probe. Compare with a cold run.
        cold, all_steps = run({})
        warm, remaining = run(brief["observations"])
        self.assertEqual(cold, warm)
        self.assertEqual(all_steps, ["parse", "legacy"])
        self.assertEqual(remaining, ["legacy"])

    def test_maximum_brief_and_mode_change(self):
        self.checks = {"a" * 38 + f"{i:02}": observation(9999999999, "case.py")
                       for i in range(64)}
        self.replace()
        self.assertEqual(len(self.brief()["observations"]), 64)
        (self.workspace / "case.py").chmod(0o755)
        self.git("add", "case.py")
        self.git("commit", "-m", "executable")
        brief = self.brief()
        self.assertEqual(len(brief["rerun"]), 64)
        self.assertEqual(set(brief["rerun"].values()), {"input_changed"})

    def long_inputs(self, count):
        # These entries plus Git metadata would exceed the 32 KiB output cap.
        paths = [f"{i:03}" + "x" * 197 for i in range(count)]
        for path in paths:
            (self.workspace / path).touch()
        self.git("add", "--", *paths)
        self.git("commit", "-m", "additional inputs")
        self.git("branch", "-f", "main", "HEAD")
        return paths

    def test_uncited_paths_cannot_exhaust_git_budget_for_nested_input(self):
        (self.workspace / "src").mkdir()
        self.commit("src/input", "original")
        paths = self.long_inputs(127)
        self.checks = {"nested": observation(7, "src/input"),
                       "uncited": dict(observation(8, *paths), evidence=None)}
        self.replace()
        brief = self.brief()
        self.assertEqual(brief["observations"]["nested"]["evidence"], "local-7")
        self.assertEqual(brief["rerun"], {"uncited": "evidence_missing"})
        self.commit("src/input", "changed")
        self.assertEqual(self.brief()["rerun"]["nested"], "input_changed")

    def test_repository_label_change_invalidates_same_lease_handoff(self):
        self.publish()
        self.git("config", "factory.repository", "fork")
        report = self.read()
        self.assertEqual(report["status"], "invalidated")
        self.assertEqual(report["reasons"], ["changed_repository", "requires_resume"])

    def test_all_128_max_length_inputs_can_be_verified(self):
        paths = self.long_inputs(128)
        self.checks = {"first": observation(7, *paths[:64]),
                       "last": observation(8, *paths[64:])}
        self.replace()
        self.assertEqual(set(self.brief()["observations"]), {"first", "last"})
        self.commit(paths[-1], "changed")
        self.assertEqual(self.brief()["rerun"], {"last": "input_changed"})

    def test_directory_input_does_not_expand_siblings_of_nested_file(self):
        (self.workspace / "src").mkdir()
        self.commit("src/input", "original")
        self.commit("src/caf\u00e9", "unrelated")
        self.git("branch", "-f", "main", "HEAD")
        self.checks = {"nested": observation(7, "src/input"),
                       "directory": observation(8, "src")}
        self.replace()
        brief = self.brief()
        self.assertEqual(brief["rerun"], {"directory": "input_unverified"})
        self.assertIn("nested", brief["observations"])

    def test_changed_and_removed_input_withhold_only_affected_results(self):
        self.replace()
        for value, reason in (("changed", "input_changed"), (None, "input_removed")):
            self.commit("case.py", value)
            brief = self.brief()
            self.assertEqual(brief["observations"], {
                "validate": dict(result="fail", evidence="local-2")})
            for name in ("parse", "integration"):
                self.assertEqual(brief["rerun"][name], reason)
            self.assertNotIn("local-1", json.dumps(brief))
            self.assertNotIn("local-3", json.dumps(brief))

    def test_compares_old_topic_instead_of_assuming_base_was_tested(self):
        self.commit("case.py", "topic only")
        self.replace()
        brief = self.brief()
        self.assertEqual(brief["rerun"]["parse"], "input_changed")
        self.assertIn("validate", brief["observations"])

    def test_missing_history_with_identical_files_is_unknown(self):
        self.replace(history=False)
        brief = self.brief()
        self.assertEqual(brief["observations"], {})
        self.assertEqual(brief["rerun"]["validate"], "history_unavailable")
        self.assertNotIn("fail", json.dumps(brief))

    def test_divergent_base_with_identical_files_and_available_history(self):
        self.replace()
        # Amend only the message. Both siblings and their parent are available.
        self.git("commit", "--amend", "-m", "different history")
        self.assertNotEqual(self.base, self.git("rev-parse", "HEAD"))
        self.assertEqual(self.git("diff", "--name-only", self.base, "HEAD"), "")
        brief = self.brief()
        self.assertEqual(brief["observations"], {})
        self.assertEqual(brief["rerun"]["parse"], "history_unavailable")

    def test_regular_file_replaced_by_symlink_is_unverified(self):
        self.replace()
        self.git("rm", "rules")
        (self.workspace / "rules").symlink_to("case.py")
        self.git("add", "rules")
        self.git("commit", "-m", "link")
        brief = self.brief()
        self.assertEqual(brief["rerun"]["validate"], "input_unverified")
        self.assertEqual(set(brief["observations"]), {"parse"})

    def test_dirty_or_unverified_inputs_never_count(self):
        self.checks["absent"] = observation(7, "missing")
        self.replace()
        self.assertEqual(self.brief()["rerun"]["absent"], "input_unverified")
        (self.workspace / "rules").write_text("dirty")
        self.assertEqual(self.brief()["observations"], {})
        self.assertEqual(self.brief()["rerun"]["validate"], "dirty_tree")

    def test_dirty_source_disqualifies_even_a_clean_replacement(self):
        (self.workspace / "rules").write_text("unsaved")
        self.replace()
        brief = self.brief()
        self.assertEqual(brief["observations"], {})
        self.assertEqual(brief["rerun"]["validate"], "dirty_tree")

    def test_superseded_snapshot_during_observation_is_rejected(self):
        self.replace()

        def supersede(workspace, branch):
            self.publish()
            return observe(workspace, branch)

        with patch("workers.checkpoints.brief.observe", supersede):
            with self.assertRaisesRegex(ValueError, "checkpoint changed"):
                resume(self.root, self.attempt, current=self.base)

    def test_scope_boundaries_and_pinned_revision(self):
        self.assertIs(valid_revision(self.base), True)
        self.assertIs(valid_revision("HEAD"), False)
        self.replace()
        self.commit("notes", "new base")
        for options in ((), ("--current", self.base), ("--current", "discard this"),
                        ("--current", "--discard"), ("--current", "HEAD")):
            result = self.cli("resume", options=options)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(result.stdout, b"")
            self.assertNotIn(b"discard", result.stderr)
        self.git("config", "--unset", "factory.repository")
        self.assertEqual(self.brief()["status"], "repository_unknown")
        self.git("config", "factory.repository", "fork")
        result = self.cli("resume", options=("--current", self.git("rev-parse", "HEAD")))
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, b"")
        self.assertNotIn(b"fork", result.stderr)

    def test_missing_other_issue_and_legacy_scope(self):
        self.replace(issue="B")
        self.assertEqual(self.brief()["status"], "missing")
        self.git("config", "--unset", "factory.repository")
        self.checks = {"old": dict(result="pass", evidence="evidence-8")}
        self.publish()
        self.git("config", "factory.repository", "fixture")
        brief = self.brief()
        self.assertEqual(brief["status"], "repository_unknown")
        self.assertEqual(brief["observations"], {})

    def test_fenced_readers_and_expiry_during_git(self):
        self.replace()
        with self.assertRaises(PermissionError):
            resume(self.root, self.old, current=self.base)
        self.root.chmod(0o755)
        with self.assertRaises(PermissionError):
            resume(self.root, self.attempt, current=self.base)
        self.root.chmod(0o700)

        def expire(workspace, branch):
            self.leases.advance(LEASE_MINUTES)
            return observe(workspace, branch)

        with patch("workers.checkpoints.brief.observe", expire):
            with self.assertRaises(PermissionError):
                resume(self.root, self.attempt, current=self.base)

    def test_corrupt_source_id_cannot_expose_a_traceback(self):
        self.replace()
        with self.leases._transaction() as db:
            db.execute("UPDATE attempts SET attempt_id = NULL WHERE attempt_id = ?", (self.old,))
        result = self.cli("resume", options=("--current", self.base))
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, b"")
        self.assertEqual(result.stderr, b"Checkpoint unavailable or request rejected.\n")

    def test_invalid_dependencies_and_approval_fields_rejected(self):
        for check in (observation(1), observation(1, "../outside"), observation(1, ".git/config"),
                      observation(1, "raw prompt"), observation(1, "a", "a"),
                      dict(observation(1, "a"), kind="approval"),
                      dict(observation(1, "a"), private="discard")):
            request = self.request()
            request["progress"]["checks"] = {"probe": check}
            result = self.cli("save", json.dumps(request).encode())
            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn(b"discard", result.stdout + result.stderr)
