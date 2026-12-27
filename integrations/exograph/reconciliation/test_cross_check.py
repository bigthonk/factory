"""Offline worker + SQLite trials. Only the Exograph subprocess is simulated."""
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from time import monotonic
import unittest
from unittest.mock import patch

from integrations.exograph.reconciliation import cross_check as adapter
from workers.append_recovery import Decision


class Fixture:
    """Two builds with the same version, synthetic detailed reads and lost replies."""

    def __init__(self, home):
        self.home = home
        self.binary = home / "exograph"
        self.binary.touch()
        self.supported = True
        self.calls = []
        self.sent = []
        self.before = home / "before"
        self.author = dict(actor=adapter.WRITER, id="abcde123", chain=[adapter.WRITER],
                           identity_trust="local", origin="record", kind="ai")
        self.server = dict(version="0.2.0", chain=[adapter.WRITER], identity_trust="local",
                           vaults=[adapter.VAULT], write_vaults=[adapter.VAULT])
        self.values = [adapter.PLAIN]
        self.capture = (0, b'{"status":"captured"}')
        self.check = None
        self.change = lambda page: None

    def page(self):
        text = "# Trial\n\n## Observations\n\n"
        rows = []
        for i, value in enumerate(self.values, 1):
            line = (f"- [decision] {value} #stated (by:writer-a@abcde123 2026-01-01)"
                    " (unsourced - owner fiat, Synthetic fixture) (2026-01-01)")
            text += line + "\n"
            number = text.count("\n")
            loc = dict(adapter.PLACE, lines=[number, number],
                       line_id=sha256(line[2:].encode()).hexdigest()[:12])
            rows.append(dict(loc=loc, write_id=f"aaaa0000000{i}.1", author=self.author.copy(),
                             category="decision", provenance="stated", sources=[],
                             unsourced="Synthetic fixture"))
        version = adapter.checksum(text.encode())
        for row in rows:
            row["loc"]["checksum"] = version
        return dict(text=text, loc=dict(adapter.PLACE, checksum=version), lines=rows,
                    drift=[], truncated=False, vaults=[adapter.VAULT])

    def match(self, index=-1):
        row = self.page()["lines"][index]
        return dict(status="matched", line=row["loc"]["lines"][0],
                    line_id=row["loc"]["line_id"], write_id=row["write_id"])

    def save(self, root, raw):
        """Leave note bytes and one journal entry per call for the real Trial observer."""
        request = json.loads(raw)
        vault = root / "vaults" / request["vault"]
        note = vault / request["note"]
        journal = vault / ".exograph/writes/session/log.jsonl"
        if "title" in request:
            self.before = root.parent / "before"
            self.values = []
            note.parent.mkdir(parents=True)
            journal.parent.mkdir(parents=True)
        else:
            self.sent.append(raw.encode())
        self.values.append(request["observations"][0]["text"])
        page = self.page()
        note.write_text(page["text"], encoding="utf-8")
        row = dict(adapter.PLACE, order=len(self.values), author=self.author["id"],
                   lines=[page["text"].splitlines()[-1]], id=self.match()["write_id"])
        with journal.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(row) + "\n")

    def run(self, argv, **options):
        self.calls.append((argv, options))
        code = 0
        if argv[1] == "--version":
            data = b"exograph 0.2.0"
        elif argv[1:3] == ["reconcile-append", "--help"]:
            code = 0 if self.supported else 2
            data = b"exograph reconcile-append capture|check FILE" if self.supported else b""
        elif argv[1:3] == ["reconcile-append", "capture"]:
            self.before.touch(mode=0o600)
            self.before.write_bytes(b"synthetic baseline")
            code, data = self.capture
        elif argv[1:3] == ["reconcile-append", "check"]:
            if isinstance(self.check, Exception):
                raise self.check
            answer = self.match() if self.sent else {"status": "unchanged"}
            code, data = self.check or (0, json.dumps(answer).encode())
        elif argv[1:] == ["sync", "--root", "store", "--no-fetch"]:
            (options["cwd"] / "store/index").mkdir()
            vault = dict(notes=1, lines=len(self.values), defects=0, drifted=0,
                         skipped=dict(oversize=0, unreadable=0))
            data = json.dumps(dict(ok=True, repos=[], vault=vault)).encode()
        elif argv[6] == "search":
            page = self.page()
            hits = [dict(loc=row["loc"], line=row, by=row["author"],
                         text=[page["text"].splitlines()[row["loc"]["lines"][0] - 1]])
                    for row in page["lines"]]
            data = json.dumps(dict(more=False, hits=hits, vaults=[adapter.VAULT])).encode()
        elif argv[6] == "status":
            data = json.dumps(dict(server=self.server, author=self.author)).encode()
        elif argv[6] == "read":
            page = self.page()
            self.change(page)
            data = json.dumps(page).encode()
        elif argv[6] == "note_append":
            self.save(options["cwd"] / "store", argv[7])
            data = b"{}" if options["stdout"] == subprocess.PIPE else None
        else:
            raise AssertionError
        return subprocess.CompletedProcess(argv, code, data)


class CrossCheckTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name)
        self.cli = Fixture(self.home)
        process = patch("subprocess.run", side_effect=self.cli.run)
        process.start()
        self.addCleanup(process.stop)
        self.local = adapter.Local(self.cli.binary, self.home, monotonic() + 30,
                                   adapter.Diagnostic())
        self.trial = adapter.Trial(self.local, "lost_reply")
        self.approvals = {adapter.ENTRY.attempt: adapter.Approval(adapter.DEST, adapter.ENTRY, True)}
        self.client = adapter.CrossCheck(self.trial, self.approvals.get)

    def interrupt(self, case="lost_reply"):
        self.trial.case = case
        self.assertEqual(self.client.capture(), "captured")
        self.assertEqual(self.client.send_once(), "review")

    def assertExplanation(self, expected):
        calls = len(self.cli.calls)
        self.assertEqual(self.client.explain(), expected)
        self.assertEqual(self.client.explain(), expected)
        self.assertEqual(len(self.cli.calls), calls)

    def check_recovery(self, result, explanation):
        sends = self.client.sends, len(self.cli.sent)
        self.assertEqual(self.client.recover(), result)
        self.assertExplanation(explanation)
        self.assertEqual((self.client.sends, len(self.cli.sent)), sends)

    def test_disposable_trial_counts_physical_records_and_rebuilt_citations(self):
        for case, count, ids in [("prior_identical", 2, 1), ("lost_reply", 2, 2),
                                 ("dropped", 1, 1)]:
            with self.subTest(case=case):
                self.cli.sent.clear()
                row = adapter.run(self.cli.binary, case)
                self.assertEqual(row["physical"], count)
                self.assertEqual(row["citations"], count)
                self.assertEqual(row["distinct_writes"], count)
                self.assertEqual(row["distinct_line_ids"], ids)
                self.assertEqual(len(self.cli.sent), count - 1)

    def test_same_version_missing_capability_stops_before_seed(self):
        version = self.local.command("--version")
        self.assertTrue(adapter.supported(self.local))
        self.cli.supported = False
        self.assertEqual(self.local.command("--version"), version)
        self.assertEqual(adapter.run(self.cli.binary, "lost_reply"),
                         dict(case="lost_reply", decision="hold", cli="unavailable", sends=0))
        self.assertEqual(self.client.capture(), "hold")
        self.assertEqual(self.client.send_once(), "hold")
        self.check_recovery(adapter.Result(), adapter.Explanation(
            "capability_unavailable", "capture_and_check_support"))
        self.assertFalse(any(argv[1] == "call" for argv, _ in self.cli.calls))

    def test_capture_must_succeed_and_keep_private_file(self):
        self.assertEqual(self.client.send_once(), "hold")
        self.cli.capture = (1, b'{"status":"captured"}')
        self.assertEqual(self.client.capture(), "hold")
        self.assertExplanation(adapter.Explanation("cli_capture_unconfirmed", "successful_cli_capture"))
        self.assertTrue(self.cli.before.exists())
        self.assertEqual(self.client.send_once(), "hold")
        self.assertEqual(self.client.recover().decision, adapter.HOLD)
        self.assertEqual(self.cli.sent, [])

    def test_capture_distinguishes_missing_grant_status_from_denial(self):
        for key in ("vaults", "write_vaults"):
            with self.subTest(key=key):
                grants = self.cli.server.pop(key)
                self.assertEqual(self.client.capture(), "hold")
                self.assertExplanation(adapter.Explanation("access_unconfirmed", "same_caller_access"))
                self.cli.server[key] = []
                self.assertEqual(self.client.capture(), "hold")
                self.assertExplanation(adapter.Explanation("access_denied", "same_caller_access"))
                self.cli.server[key] = grants
        self.assertFalse(any(argv[2] == "capture" or "read" in argv for argv, _ in self.cli.calls))
        self.assertEqual(self.cli.sent, [])

    def test_capture_distinguishes_worker_read_markers_and_private_file(self):
        self.cli.change = lambda page: page.update(truncated=True)
        self.assertEqual(self.client.capture(), "hold")
        self.assertExplanation(adapter.Explanation("read_unavailable", "complete_authorized_read"))
        self.cli.change = lambda page: None
        self.cli.values.append(adapter.MARKED)
        self.assertEqual(self.client.capture(), "hold")
        self.assertExplanation(adapter.Explanation("markers_already_present", "prior_attempt_binding"))
        self.cli.values.pop()
        self.cli.before.touch()
        self.cli.before.chmod(0o644)
        self.assertEqual(self.client.capture(), "hold")
        self.assertExplanation(adapter.Explanation("baseline_unavailable", "original_private_baseline"))
        self.assertEqual(self.client.send_once(), "hold")
        self.assertEqual(self.cli.sent, [])

    def test_repeated_send_and_capture_cannot_replace_the_original_baseline(self):
        self.interrupt()
        self.cli.calls.clear()
        self.assertEqual(self.client.send_once(), "hold")
        self.assertExplanation(adapter.Explanation("resend_blocked", "original_delivery_outcome"))
        self.assertEqual(self.client.capture(), "hold")
        self.assertExplanation(adapter.Explanation("recapture_blocked", "original_delivery_outcome"))
        self.assertEqual(self.cli.calls, [])
        self.assertEqual(len(self.cli.sent), 1)

    def test_changed_baseline_blocks_initial_send(self):
        self.assertEqual(self.client.capture(), "captured")
        self.cli.before.write_bytes(b"replacement")
        self.assertEqual(self.client.send_once(), "hold")
        self.assertExplanation(adapter.Explanation("stale_baseline", "original_private_baseline"))
        self.assertEqual(self.cli.sent, [])

    def test_lost_response_exact_scope_and_request_no_second_send(self):
        self.interrupt()
        self.check_recovery(
            adapter.Result("already_recorded", "matched", Decision("already_recorded"), True),
            adapter.Explanation("agreement", None, "matched", "one_marked", "one_new", "changed"))
        self.assertEqual(self.client.send_once(), "hold")
        self.assertEqual(len(self.cli.sent), 1)
        operations = []
        for argv, options in self.cli.calls:
            self.assertEqual(argv[0], self.cli.binary)
            self.assertEqual(options["cwd"], self.home)
            self.assertEqual(options["env"], dict(HOME=str(self.home), TMPDIR=str(self.home)))
            self.assertTrue(0 < options["timeout"] <= 30)
            scope = ["--root", "store", "--as", adapter.WRITER]
            if argv[1] == "call":
                self.assertEqual(argv[2:6], scope)
                if argv[6] == "note_append":
                    operations.append(argv[6])
                    self.assertEqual(options["stdout"], subprocess.DEVNULL)
            elif argv[2] != "--help":
                operations.append(argv[2])
                self.assertEqual(argv[3:], ["before", *scope])
                self.assertEqual(options["input"], self.cli.sent[0])
        self.assertEqual(operations, ["capture", "note_append", "check"])

    def test_prior_identical_unmarked_observation_does_not_establish_worker_ids(self):
        self.interrupt("prior_identical")
        self.assertEqual(self.cli.match(0)["line_id"], self.cli.match()["line_id"])
        self.assertNotEqual(self.cli.match(0)["write_id"], self.cli.match()["write_id"])
        self.check_recovery(
            adapter.Result("hold", "matched", adapter.HOLD, True),
            adapter.Explanation("missing_markers", "attempt_and_evidence_for_write",
                                "matched", "unmarked", "repeated_line_id", "changed"))
        self.assertEqual(self.cli.values, [adapter.PLAIN, adapter.PLAIN])

    def test_unmarked_write_preserves_cli_evidence_gaps(self):
        self.interrupt("prior_identical")
        for answer, reason, needed in [
                (dict(status="unresolved"), "cli_unresolved", "conclusive_cli_check"),
                (dict(status="unchanged"), "condition_disagreement", "same_condition_observation"),
                (dict(self.cli.match(), line=6.0), "incomplete_match", "complete_cli_occurrence"),
                (self.cli.match(0), "occurrence_mismatch", "same_new_line_and_write")]:
            with self.subTest(reason=reason):
                code = 1 if answer["status"] == "unresolved" else 0
                self.cli.check = (code, json.dumps(answer).encode())
                self.check_recovery(
                    adapter.Result("hold", answer["status"]),
                    adapter.Explanation(reason, needed, "matched", "unmarked",
                                        "repeated_line_id", "changed"))

    def test_two_new_matching_writes_cannot_be_resolved_by_picking_either(self):
        self.interrupt()
        self.cli.values.append(adapter.MARKED)  # Independent write with the same markers.
        first, second = self.cli.match(1), self.cli.match(2)
        self.assertEqual(first["line_id"], second["line_id"])
        self.assertNotEqual(first["write_id"], second["write_id"])
        for answer in (first, second):
            self.cli.check = (0, json.dumps(answer).encode())
            self.check_recovery(
                adapter.Result("hold", "matched"),
                adapter.Explanation("ambiguous_writes", "unique_attempt_to_write_binding",
                                    "matched", "multiple_marked", "multiple_new", "changed"))
        self.assertEqual(len(self.cli.sent), 1)

    def test_marked_observation_cannot_prove_an_unmarked_request(self):
        self.interrupt("prior_identical")
        self.cli.values[-1] = adapter.MARKED
        self.check_recovery(
            adapter.Result("already_recorded", "matched", adapter.HOLD, True),
            adapter.Explanation("request_mismatch", "original_request_binding",
                                "matched", "one_marked", "one_new", "changed"))

    def test_stale_or_missing_baseline_stops_before_any_lookup_of_the_note(self):
        self.interrupt()
        self.cli.calls.clear()
        self.cli.before.write_bytes(b"replacement")
        self.check_recovery(adapter.Result("hold"), adapter.Explanation(
            "stale_baseline", "original_private_baseline"))
        self.cli.before.unlink()
        self.check_recovery(adapter.Result("hold"), adapter.Explanation(
            "baseline_unavailable", "original_private_baseline"))
        self.assertEqual(self.cli.calls, [])

    def test_missing_status_and_explicit_access_loss_are_distinct(self):
        self.interrupt()
        self.cli.calls.clear()
        self.cli.server.pop("vaults")
        self.check_recovery(adapter.Result("hold"), adapter.Explanation(
            "access_unconfirmed", "same_caller_access"))
        self.cli.server["vaults"] = []
        self.check_recovery(adapter.Result("hold"), adapter.Explanation(
            "access_lost", "same_caller_access", "changed"))
        self.assertEqual([argv[6] for argv, _ in self.cli.calls], ["status", "status"])

    def test_lost_access_discards_observations_even_after_a_successful_read(self):
        self.interrupt()
        self.cli.change = lambda page: self.cli.server.update(write_vaults=[])
        self.check_recovery(adapter.Result("already_recorded"), adapter.Explanation(
            "access_lost", "same_caller_access", "changed"))
        self.assertFalse(any(argv[2] == "check" for argv, _ in self.cli.calls))

    def test_unavailable_and_unresolved_checks_keep_only_authorized_labels(self):
        self.interrupt()
        self.cli.check = FileNotFoundError(adapter.PLAIN, adapter.PLACE["note"])
        self.check_recovery(
            adapter.Result("already_recorded"),
            adapter.Explanation("cli_unavailable", "valid_cli_check",
                                "matched", "one_marked", "one_new", "changed"))
        self.cli.check = (1, b'{"status":"unresolved"}')
        self.check_recovery(
            adapter.Result("already_recorded", "unresolved"),
            adapter.Explanation("cli_unresolved", "conclusive_cli_check",
                                "matched", "one_marked", "one_new", "changed"))
        for reply in [(0, b'{"status":"nope"}'), (1, b'{"status":"unresolved","extra":1}'),
                      (0, b"[]"), (0, adapter.PLAIN.encode())]:
            self.cli.check = reply
            self.check_recovery(
                adapter.Result("already_recorded"),
                adapter.Explanation("invalid_cli_answer", "valid_cli_check",
                                    "matched", "one_marked", "one_new", "changed"))

    def test_dropped_request_only_agreement_retains_original_condition(self):
        self.interrupt("dropped")
        self.check_recovery(
            adapter.Result("retry_original", "unchanged",
                           Decision("retry_original", self.client.attempt.before.checksum)),
            adapter.Explanation("agreement", None, "matched", "none_new", "none_new", "unchanged"))
        for reply, status, reason, needed in [
                ((0, json.dumps(self.cli.match()).encode()), "matched",
                 "condition_disagreement", "same_condition_observation"),
                ((1, b'{"status":"unresolved"}'), "unresolved", "cli_unresolved", "conclusive_cli_check"),
                ((2, b'{"status":"unchanged"}'), "unavailable", "invalid_cli_answer", "valid_cli_check"),
                ((0, b'{"status":"unchanged","status":"unchanged"}'),
                 "unavailable", "invalid_cli_answer", "valid_cli_check"),
                ((0, b""), "unavailable", "invalid_cli_answer", "valid_cli_check"),
                (FileNotFoundError(), "unavailable", "cli_unavailable", "valid_cli_check"),
                (subprocess.TimeoutExpired("check", 1), "unavailable", "cli_unavailable", "valid_cli_check")]:
            with self.subTest(reply=reply):
                self.cli.check = reply
                self.check_recovery(
                    adapter.Result("retry_original", status),
                    adapter.Explanation(reason, needed, "matched", "none_new", "none_new", "unchanged"))
        self.assertEqual(self.cli.sent, [])

    def test_disagreement_or_wrong_line_number_line_id_or_write_id(self):
        self.interrupt()
        old = self.cli.match(0)
        for change in [dict(line=old["line"]), dict(line_id=old["line_id"]),
                       dict(write_id=old["write_id"])]:
            with self.subTest(change=change):
                answer = dict(self.cli.match(), **change)
                self.cli.check = (0, json.dumps(answer).encode())
                self.check_recovery(
                    adapter.Result("already_recorded", "matched"),
                    adapter.Explanation("occurrence_mismatch", "same_new_line_and_write",
                                        "matched", "one_marked", "one_new", "changed"))
        for change in [dict(line=6.0), dict(write_id=None), dict(line_id=adapter.PLACE["note"])]:
            answer = dict(self.cli.match(), **change)
            self.cli.check = (0, json.dumps(answer).encode())
            self.check_recovery(
                adapter.Result("already_recorded", "matched"),
                adapter.Explanation("incomplete_match", "complete_cli_occurrence",
                                    "matched", "one_marked", "one_new", "changed"))
        self.cli.check = (0, b'{"status":"unchanged"}')
        self.check_recovery(
            adapter.Result("already_recorded", "unchanged"),
            adapter.Explanation("condition_disagreement", "same_condition_observation",
                                "matched", "one_marked", "one_new", "changed"))
        self.assertEqual(len(self.cli.sent), 1)

    def test_incomplete_or_reattributed_worker_read_never_falls_back(self):
        self.interrupt()
        for change in [lambda page: page.update(truncated=True),
                       lambda page: page["lines"].pop(),
                       lambda page: page["lines"][1].update(write_id=page["lines"][0]["write_id"]),
                       lambda page: page["lines"][1]["author"].update(kind="person"),
                       lambda page: page["lines"][1]["loc"].update(note="another.md"),
                       lambda page: page["lines"][1].pop("write_id")]:
            with self.subTest(change=change):
                self.cli.change = change
                self.check_recovery(adapter.Result("hold"), adapter.Explanation(
                    "read_unavailable", "complete_authorized_read"))
        self.cli.change = lambda page: page["lines"][0].update(write_id="123456abcdef.1")
        self.check_recovery(adapter.Result("hold"), adapter.Explanation(
            "prefix_changed", "intact_original_prefix"))
        self.assertFalse(any(argv[2] == "check" for argv, _ in self.cli.calls))
        self.assertEqual(len(self.cli.sent), 1)

    def test_changed_identity_access_or_approval_suppresses_retry(self):
        self.interrupt("dropped")
        original = deepcopy(self.cli.server)
        for change in [dict(principal="other"), dict(write_vaults=[]), dict(vaults=[])]:
            self.cli.server = dict(original, **change)
            self.assertEqual(self.client.recover().decision, adapter.HOLD)
        self.cli.server = original
        self.cli.author.update(harness="changed")
        self.assertEqual(self.client.recover().decision, adapter.HOLD)
        self.cli.author.pop("harness")
        self.approvals.clear()
        self.check_recovery(adapter.Result("hold"), adapter.Explanation(
            "worker_unavailable", "authorized_worker_read"))
        self.assertEqual(self.cli.sent, [])

    def test_replaced_executable_is_not_launched(self):
        self.interrupt()
        self.cli.binary.write_bytes(b"replacement")
        self.cli.calls.clear()
        self.check_recovery(adapter.Result("hold"), adapter.Explanation(
            "scope_changed", "original_scope", "changed"))
        self.assertEqual(self.cli.calls, [])
