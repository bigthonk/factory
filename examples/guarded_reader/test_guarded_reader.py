"""Inspect real child inputs and the authenticated loopback calls for each phase."""
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import asdict
from pathlib import Path
from unittest.mock import patch

from examples.guarded_reader import __main__ as demo
from integrations.exograph.worker_read import recheck
from workers.assignment_evidence.demo import assignment


GATE = ["status", demo.PLAIN, "status"]
READY = GATE + ["status", demo.JOURNAL, demo.NOTE] + GATE


class GuardedTests(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.server = demo.TeamService()
        self.memory = self.server.memory = demo.ScopedMemory()
        self.server.__enter__()
        self.addCleanup(self.server.__exit__)
        self.reader = self.server.tokens[demo.READER]
        env = patch.dict(os.environ, dict(HOME=home.name, FACTORY_MEMORY_TOKEN=self.reader), clear=True)
        env.start()
        self.addCleanup(env.stop)

    def calls(self):
        steps = []
        sessions = set()
        for _, _, headers, msg in self.server.seen:
            if headers.get("Authorization") != "Bearer " + self.reader:
                continue
            if not msg or msg["method"] != "tools/call":
                continue
            sessions.add(headers["Mcp-Session-Id"])
            tool = msg["params"]
            if tool["name"] == "status":
                self.assertEqual(tool["arguments"], {})
                steps.append("status")
            else:
                self.assertEqual(tool["name"], "read")
                args = tool["arguments"]
                self.assertEqual(args, dict(vault=demo.VAULT, note=args["note"]))
                steps.append(args["note"])
        return steps, len(sessions)

    def run_case(self, name, initial, final, before, after, *, profile=False):
        popen, send, trial = subprocess.Popen, recheck.send, demo.trial
        messages = []
        forbidden = [*self.server.tokens.values(), self.server.url, demo.VAULT, demo.READER,
                     "secret://", "policy.json", "Bearer "]

        def inspect_config(config, *args, **options):
            # The reader talks to a relay on a different port from its target.
            self.assertTrue(config.endpoint != self.server.url)
            forbidden.extend([config.endpoint, config.secret_ref, str(options["policy"])])
            return trial(config, *args, **options)

        def isolated(args, **options):
            self.assertEqual(self.calls()[0], before)
            self.assertFalse(self.server.sessions)
            home = options["cwd"]
            self.assertEqual(options["env"], {"HOME": home})
            self.assertNotEqual(home, os.environ["HOME"])
            self.assertEqual(os.listdir(home), [])
            self.assertEqual(args, [sys.executable, "-I", "-S",
                                    str(Path(recheck.__file__).with_name("before_action.py").resolve())])
            self.assertFalse(any(value in str((args, options)) for value in forbidden))
            return popen(args, **options)

        def inspect(child, data):
            self.assertFalse(self.server.sessions)
            messages.append((child.pid, data))
            return send(child, data)

        out = io.StringIO()
        with patch.object(demo, "trial", side_effect=inspect_config), \
                patch.object(subprocess, "Popen", side_effect=isolated) as launch, \
                patch.object(recheck, "send", side_effect=inspect), \
                redirect_stdout(out), redirect_stderr(out):
            row = demo.exercise(self.server, name, profile=profile)
        self.assertTrue(out.getvalue() == "")
        self.assertEqual(launch.call_count, 1)
        self.assertEqual(len({pid for pid, _ in messages}), 1)
        request, built, reply = [data for _, data in messages]
        self.assertEqual(built, "built")
        self.assertFalse(any(value in json.dumps([row, messages], default=sorted) for value in forbidden))
        self.assertEqual((row["initial_reason"], row["final_reason"]), (initial, final))
        self.assertEqual(row["units"], 72)
        self.assertEqual(row["assigned"], row["unchecked"])
        self.assertEqual(row["assigned"], "large" if initial == "ok" else "abstain")
        self.assertEqual(row["pool"], "large" if final == "ok" else "abstain")
        self.assertEqual(reply["reason"], final)
        for reason, phase in ((initial, "initial"), (final, "final")):
            state = {"ok": "ready", "no_hits": "no_hits"}.get(reason, "withheld")
            self.assertEqual(row[phase], state)
        self.assertEqual(reply["state"], row["final"])
        if initial != "ok":
            self.assertEqual(request, asdict(assignment("guarded", 9, "abstain")))
        if final != "ok":
            self.assertEqual(set(reply), {"recheck", "state", "reason"})
        for reason, fields in ((initial, dict(request["untrusted"])), (final, reply)):
            if reason == "ok":
                self.assertEqual(json.loads(fields["memory_brief"]), dict(
                    untrusted=True, kind="anchor", source="handoff:7", topic="compact-units",
                    revision="current", value="64", anchor=demo.TABLE + ":2"))
                scope = json.loads(fields["memory_review"])
                self.assertEqual(set(scope), {"repository", "revision", "expires_at"})
                self.assertEqual((scope["repository"], scope["revision"]), ("sample/pools", "r2"))
        self.assertEqual(self.calls()[0], before + after)
        self.assertEqual(self.memory.writes, 2)  # Fixture writer only.
        return row

    def test_scoped_reader_gets_fresh_review_and_exact_citation(self):
        self.run_case("scoped", "ok", "ok", READY, READY)
        self.assertEqual(self.calls()[1], 6)

    def test_excess_writes_stop_before_either_read(self):
        self.run_case("excess", "policy_mismatch", "policy_mismatch", ["status"], ["status"])
        self.assertEqual(self.calls()[1], 2)

    def test_changed_chain_blocks_the_second_lookup(self):
        self.run_case("delegated", "ok", "policy_mismatch", READY, ["status"])

    def test_revocation_refuses_a_new_session(self):
        self.run_case("revoked", "ok", "denied", READY, [])
        self.assertEqual(self.server.seen[-1][3]["method"], "initialize")

    def test_complete_empty_is_a_negative(self):
        self.run_case("empty", "ok", "no_hits", READY, GATE)

    def test_missing_index_is_unknown(self):
        self.run_case("missing", "ok", "indeterminate", READY, ["status", demo.PLAIN])

    def test_profile_checks_changed_source_against_the_original_receipt(self):
        row = self.run_case("changed_source", "ok", "protocol", READY, READY[:-3], profile=True)
        self.assertIn("compact-80", self.memory.notes[demo.NOTE][-1])
        self.assertEqual(self.memory.notes[demo.PLAIN], [demo.RECORD])
        self.assertEqual(self.calls()[1], 5)
        self.assertNotIn("release", row["observed"]["action"]["by_purpose"])

    def test_profile_loses_connection_before_action_session_opens(self):
        row = self.run_case("dropped", "ok", "indeterminate", READY, [], profile=True)
        self.assertEqual(self.calls()[1], 3)
        self.assertEqual(row["observed"]["action"], dict(
            open_attempts=1, by_purpose={"screen": []}, status=0, reads=0))

    def test_profile_rechecks_policy_after_the_last_action_read(self):
        read = self.memory.tool_read
        indexes = 0

        def change(worker, args):
            nonlocal indexes
            if args["note"] == demo.PLAIN:
                indexes += 1
                if indexes == 4:
                    self.memory.writable = True
            return read(worker, args)

        self.memory.tool_read = change
        row = self.run_case("scoped", "ok", "policy_mismatch", READY, READY, profile=True)
        self.assertEqual(self.calls()[1], 6)
        self.assertEqual(row["candidate"]["possible_status_savings"], 2)
        self.assertEqual(row["observed"]["action"]["by_purpose"]["release"],
                         ["status", "index", "status"])

    def test_authority_change_during_stamped_reads_blocks_release(self):
        read = self.memory.tool_read

        def change(worker, args):
            if args["note"] == demo.NOTE:
                self.memory.writable = True
            return read(worker, args)

        self.memory.tool_read = change
        self.run_case("scoped", "policy_mismatch", "policy_mismatch", READY[:-2], ["status"])

    def test_index_cannot_substitute_a_different_claim(self):
        read = self.memory.tool_read

        def change(worker, args):
            if args["note"] == demo.PLAIN:
                self.memory.notes[demo.PLAIN] = [demo.RECORD.replace("compact-64", "compact-80")]
            return read(worker, args)

        self.memory.tool_read = change
        self.run_case("scoped", "inconsistent", "inconsistent", READY, READY)

    def test_lost_match_before_release_is_a_conflict(self):
        read = self.memory.tool_read

        def change(worker, args):
            if args["note"] == demo.NOTE:
                self.memory.notes[demo.PLAIN] = ["# No records"]
            return read(worker, args)

        self.memory.tool_read = change
        self.run_case("scoped", "index_changed", "no_hits", READY, GATE)

    def test_missing_stamped_note_never_releases_the_plain_index(self):
        read = self.memory.tool_read

        def remove(worker, args):
            self.memory.notes.pop(demo.JOURNAL, None)
            return read(worker, args)

        self.memory.tool_read = remove
        partial = GATE + ["status", demo.JOURNAL]
        self.run_case("scoped", "not_found", "not_found", partial, partial)

    def test_failed_trial_emits_only_fixed_diagnostic(self):
        out = io.StringIO()
        with patch.object(demo, "trial", side_effect=ValueError(self.reader)), \
                redirect_stdout(out), redirect_stderr(out):
            self.assertEqual(demo.main([]), 1)
        self.assertTrue(out.getvalue() == '{"state": "unverified"}\n')
