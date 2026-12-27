"""Offline MCP and access-audit protocol fixtures for the worker gate."""
import argparse
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

from integrations.exograph.client.fixture_server import FixtureServer, VAULT, WORKERS, failure
from integrations.exograph.preflight import Claim, Query
from integrations.exograph.reader_authority import preflight
from integrations.exograph.worker_read import preflight as original_preflight
from integrations.exograph.worker_read.snapshot import note_path
from providers.contract import strict_json
from providers.memory.settings import MemoryConfig, Secret


QUERY = Query("sample/export", "B", "r2", ("result.txt",))
NOTE = note_path(QUERY.repository)
CATALOG = {"format": Claim("decision", "format", "JSON Lines")}
READER = WORKERS["worker-b"]
POLICY = dict(organisation="smoke", chain=["person:sample", READER],
              required_reads=[VAULT], allowed_writes=[])


class FixtureAudit:
    """Script the access-audit module's policy_file and compare interface."""

    @staticmethod
    def policy_file(path):
        policy = strict_json(Path(path).read_text(encoding="utf-8"))
        if policy.keys() != POLICY.keys():
            raise ValueError
        return policy

    @staticmethod
    def compare(report, policy, body):
        server = body["server"]
        if (report["adapter_intent"] != "read-only" or "cut" in body
                or server.get("identity_trust") != "credential" or "config_error" in server):
            return 3
        report["identity_trust"] = "credential"
        if server["principal"] != policy["organisation"] or server["chain"] != policy["chain"]:
            return 1
        reads, writes = server.get("vaults"), server.get("write_vaults")
        if type(reads) is not list or type(writes) is not list:
            return 3
        if not set(writes) <= set(reads):
            return 3
        if not set(policy["required_reads"]) <= set(reads) or writes:
            return 1
        report.update(missing_reads=[], writable_reads=[], write_count=0, unexpected_writes=0)
        return 0


AUDIT = FixtureAudit


class AuthorityTests(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        environment = patch.dict(os.environ, {"HOME": home.name}, clear=True)
        environment.start()
        self.addCleanup(environment.stop)
        self.path = Path(home.name) / "policy.json"
        self.policy()
        server = self.server = FixtureServer()
        server.__enter__()
        self.addCleanup(server.__exit__)
        server.memory.notes[NOTE] = ["- factory-v1 2 B r2 result.txt format"]
        self.access = dict(chain=POLICY["chain"])
        original = server.memory.tool_status

        def status(worker, given):
            body = original(worker, given)
            body["server"].update(self.access)
            return body

        server.memory.tool_status = status
        self.config = MemoryConfig("retrieval_only", server.url, VAULT, READER,
                                   "secret://sample/reader", allow_loopback_fixture=True)
        self.secret = Secret(server.tokens["worker-b"], time.time() + 300)
        self.addCleanup(self.secret.clear)
        self.broker = Mock(return_value=self.secret)
        self.sent = []
        self.options = dict(expected_endpoint=server.url, policy_path=self.path,
                            audit=AUDIT, broker=self.broker, catalog=CATALOG, handoff=self.sent.append)

    def policy(self, **changes):
        self.path.write_text(json.dumps({**POLICY, **changes}), encoding="utf-8")

    def calls(self):
        return [msg["params"]["name"] for _, _, _, msg in self.server.seen
                if msg and msg.get("method") == "tools/call"]

    def tearDown(self):
        self.assertLessEqual(set(self.calls()), {"status", "read"})
        self.assertEqual(self.server.memory.writes, 0)

    def check(self, expected, config=None, **changes):
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(out):
            result = preflight(QUERY, config or self.config, **{**self.options, **changes})
        self.assertTrue(out.getvalue() == "")
        self.assertEqual(result, expected)
        if expected != "handed_off":
            self.assertFalse(self.sent)

    def test_passing_original_read_with_three_write_grants_is_blocked(self):
        vaults = [VAULT, "org", "agent/sample"]
        self.access.update(chain=[READER], vaults=vaults, write_vaults=vaults)
        self.policy(chain=[READER])
        task = dict(repository=QUERY.repository, issue=QUERY.issue, revision=QUERY.revision,
                    paths=list(QUERY.paths), attempt="one", provider="codex", model="scripted")
        control = original_preflight(task, self.config, catalog=CATALOG, broker=self.broker)
        self.assertEqual((control.state, control.reason), ("ready", "ok"))
        self.check("policy_mismatch")
        self.assertEqual(self.calls(), ["status", "read", "status"])

    def test_delegation_releases_only_the_brief_after_close(self):
        def launch(payload):
            self.assertFalse(self.server.sessions)
            # A fresh process gets only a public claim on stdin and an empty home.
            with tempfile.TemporaryDirectory() as folder:
                child = subprocess.run(
                    [sys.executable, "-I", "-c",
                     "import json, os, sys\n"
                     "assert set(os.environ) <= {'HOME', 'LC_CTYPE'}\n"
                     "assert os.listdir(os.environ['HOME']) == []\n"
                     "[(label, text)] = json.load(sys.stdin)\n"
                     "assert label == 'memory_brief'\n"
                     "assert json.loads(text) == dict(untrusted=True, source='handoff:2', "
                     "revision='current', kind='decision', topic='format', value='JSON Lines')"],
                    cwd=folder, env={"HOME": folder}, capture_output=True,
                    input=json.dumps(payload), text=True, timeout=5)
                self.sent.append(child.returncode)

        os.environ["FACTORY_MEMORY_TOKEN"] = self.secret.reveal()
        self.check("handed_off", handoff=launch)
        self.assertEqual(self.sent, [0])
        self.broker.assert_called_once_with(self.config.secret_ref)
        self.assertEqual(self.calls(), ["status", "read", "status"])
        self.assertEqual(len({headers["Mcp-Session-Id"] for _, _, headers, msg in self.server.seen
                              if msg and msg["method"] == "tools/call"}), 1)

    def test_revoked_after_success_cannot_reuse_a_result(self):
        self.check("handed_off")
        self.sent.clear()
        del self.server.tokens["worker-b"]
        self.check("denied")
        self.assertEqual(self.broker.call_count, 2)
        self.assertEqual(self.calls(), ["status", "read", "status"])

    def test_no_opt_in_and_unbound_inputs_do_no_io(self):
        self.check("disabled", MemoryConfig())
        self.check("indeterminate", audit=None)
        self.check("indeterminate", expected_endpoint=None)
        self.check("indeterminate", policy_path=None)
        self.check("policy_mismatch", expected_endpoint=self.server.url + "/other")
        self.check("policy_mismatch", replace(self.config, mode="approved_write"))
        for change in (dict(allowed_writes=[VAULT]), dict(required_reads=[]),
                       dict(chain=["agent:another"])):
            self.policy(**change)
            self.check("policy_mismatch")
        self.path.write_text("{}", encoding="utf-8")
        self.check("indeterminate")
        self.broker.assert_not_called()
        self.assertFalse(self.server.seen)

    def test_absent_secret_and_broker_failure_are_unknown(self):
        self.check("indeterminate", broker=lambda ref: None)
        self.check("indeterminate", broker=Mock(side_effect=ValueError(self.secret.reveal())))
        self.assertFalse(self.server.seen)

    def test_identity_and_reach_must_match_exactly(self):
        for change in (dict(principal="other"), dict(chain=["person:other", READER]),
                       dict(chain=[READER]), dict(vaults=[]), dict(vaults=[VAULT, "org"]),
                       dict(vaults=[VAULT, "org"], write_vaults=["org"])):
            self.access = {"chain": POLICY["chain"], **change}
            self.check("policy_mismatch")
        self.assertEqual(set(self.calls()), {"status"})

    def test_unknown_reach_is_not_zero(self):
        original = self.server.memory.tool_status
        for field in ("vaults", "write_vaults", "identity_trust"):
            def omit(worker, given):
                body = original(worker, given)
                del body["server"][field]
                return body

            self.server.memory.tool_status = omit
            self.check("indeterminate")
        self.server.memory.tool_status = original
        for change in (dict(write_vaults=None), dict(write_vaults=["org"]),
                       dict(identity_trust="local"),
                       dict(config_error=VAULT)):
            self.access = {"chain": POLICY["chain"], **change}
            self.check("indeterminate")
        self.assertEqual(set(self.calls()), {"status"})

    def test_substituted_clean_report_cannot_cover_a_writable_session(self):
        self.access.update(write_vaults=[VAULT])

        class Substitution(FixtureAudit):
            @staticmethod
            def compare(report, policy, body):
                return FixtureAudit.compare(report, policy, {
                    "server": dict(principal="smoke", chain=POLICY["chain"],
                                   identity_trust="credential", vaults=[VAULT], write_vaults=[])})

        self.check("indeterminate", audit=Substitution)
        self.assertEqual(self.calls(), ["status"])

    def test_clean_status_alone_cannot_replace_an_audit(self):
        for code in (0, 3, False):
            audit = Mock(policy_file=AUDIT.policy_file)
            audit.compare.return_value = code
            self.check("indeterminate", audit=audit)
            audit.compare.assert_called_once()
        self.assertEqual(self.calls(), ["status"] * 3)

    def test_stale_audit_cannot_release_a_brief(self):
        # Patch only the wrapper's clock. Network deadlines use the real clock.
        clock = Mock()
        clock.time.side_effect = time.time
        clock.monotonic.side_effect = [0, 1, 5]
        with patch("integrations.exograph.reader_authority.time", clock):
            self.check("indeterminate")
        self.assertEqual(self.calls(), ["status", "read", "status"])

    def test_granted_write_during_read_blocks_release(self):
        original = self.server.memory.tool_read

        def change(worker, given):
            self.access["write_vaults"] = [VAULT]
            return original(worker, given)

        self.server.memory.tool_read = change
        self.check("policy_mismatch")
        self.assertEqual(self.calls(), ["status", "read", "status"])

    def test_refusal_missing_and_complete_negative_are_distinct(self):
        self.server.memory.notes[NOTE] = ["- factory-v1 2 C r2 other.txt format"]
        self.check("no_hits")
        del self.server.memory.notes[NOTE]
        self.check("indeterminate")
        self.server.memory.tool_read = lambda *_: failure("refused")
        self.check("denied")

    def test_unconfirmed_close_and_unsafe_claims_block_release(self):
        for value in (self.secret.reveal(), VAULT):
            self.check("indeterminate", catalog={"format": Claim("decision", "format", value)})

        def refuse_close(handler, message):
            if message is None:
                self.server.reply(handler, 503)
                return True

        self.server.intercept = refuse_close
        self.check("indeterminate")

    def test_no_retry_after_callback_exception(self):
        launch = Mock(side_effect=ValueError(VAULT))
        self.check("handoff_unknown", handoff=launch)
        launch.assert_called_once()


if __name__ == "__main__":
    # Optional compatibility run with a separately trusted Exograph checkout.
    parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    parser.add_argument("--audit")
    options, remaining = parser.parse_known_args()
    if options.audit is not None:
        spec = importlib.util.spec_from_file_location("access_audit", options.audit)
        AUDIT = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(AUDIT)
    unittest.main(argv=[sys.argv[0], *remaining])
