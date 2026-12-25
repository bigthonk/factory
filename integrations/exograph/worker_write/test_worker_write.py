"""Offline tests. Every service is synthetic and listens on loopback only."""
import io
import json
import os
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Condition, Event

from integrations.exograph.client.model import Unavailable
from integrations.exograph.worker_write import Writer, postflight
from integrations.exograph.worker_write import __main__ as cli, demo
from integrations.exograph.worker_write.demo import FIXTURES, example, hypothesis
from integrations.exograph.worker_write.record import build, note_path, parse, text
from integrations.exograph.worker_write.service import VAULT, WRITERS, Relay, TeamService
from integrations.exograph.worker_write.settings import (
    Settings, SettingsError, decide, latest_decision, load_settings)
from integrations.exograph.worker_write.task import load_task
from workers.leases import LEASE_MINUTES, Leases
from workers.memory import Call, Limits, Report, State, Supervisor

NOTE = note_path("sample/export", 7)
REVISION = "7a" * 20
README = Path(__file__).with_name("README.md")


class ServiceTest(unittest.TestCase):
    def setUp(self):
        self.service = self._enter(TeamService())
        self.relay = self._enter(Relay(self.service.url))
        self.folder = Path(self._enter(TemporaryDirectory()))
        self.tokens = {worker: self.folder / worker.partition(":")[2] for worker in WRITERS}
        for worker, path in self.tokens.items():
            self.write_token(worker, self.service.tokens[worker])
        self.data = json.loads((FIXTURES / "settings.json").read_text(encoding="utf-8"))
        self.data.update(endpoint=self.relay.url, allow_loopback_http=True)
        for worker, given in self.data["workers"].items():
            del given["token_env"]
            given["token_file"] = str(self.tokens[worker])
        self.settings = self.load()
        self.revision = REVISION
        self.task, self.result = example("format")

    def _enter(self, manager):
        value = manager.__enter__()
        self.addCleanup(manager.__exit__, None, None, None)
        return value

    def write_token(self, worker, token):
        path = self.tokens[worker]
        path.write_text(token, encoding="ascii")
        path.chmod(0o600)

    def load(self, **changes):
        path = self.folder / "settings.json"
        path.write_text(json.dumps(dict(self.data, **changes)), encoding="utf-8")
        path.chmod(0o600)
        return load_settings(path)

    def writer(self, settings=None):
        return Writer(settings or self.settings, lambda: self.revision)

    def preview(self, task=None, result=None):
        return self.writer().preview(load_task(task or self.task), result or self.result)

    def commit(self, task=None, result=None, settings=None):
        return self.writer(settings).commit(load_task(task or self.task), result or self.result)

    def decide(self, outcome, approve=True, approver="person:oscar"):
        shown = json.loads(json.dumps(dict(digest=outcome.digest, preview=outcome.preview)))
        return decide(self.settings, shown, approver, approve)

    def approve(self, task=None, result=None):
        outcome = self.preview(task, result)
        self.assertEqual(outcome.status, "needs_approval", outcome.reasons)
        self.decide(outcome)
        return outcome

    def saved(self, note=NOTE):
        lines = self.service.memory.notes.get(note, [])
        return [record for record in (parse(line, VAULT, note) for line in lines) if record]

    def check(self, outcome, status, *reasons, written=False):
        self.assertEqual((outcome.status, outcome.reasons, outcome.written),
                         (status, reasons, written))


class ApprovalTests(ServiceTest):
    def test_preview_names_revision_destination_and_everything_left_out(self):
        outcome = self.preview()
        self.check(outcome, "needs_approval", "approval_required")
        shown = outcome.preview
        self.assertEqual(shown["revision"], REVISION)
        self.assertEqual(shown["destination"],
                         dict(server=self.relay.url, vault=VAULT, note=NOTE))
        self.assertEqual(shown["identity"], "agent:writer-a")
        content = shown["content"]
        self.assertEqual((content["kind"], content["author"], content["recorded_by"]),
                         ("decision", "person:olive", "agent:writer-a"))
        self.assertEqual(shown["not_saved"], ["outcome", "rejected"])
        self.assertEqual(shown["draft"]["sidecar"]["rejected"][0]["approach"], "Export rows as CSV")
        self.assertEqual(self.relay.appends, 0)

    def test_approved_handoff_is_saved_once_with_its_author(self):
        approved = self.approve()
        for _ in range(3):
            outcome = self.commit()
            self.check(outcome, "saved", written=True)
            self.assertEqual(outcome.author, "agent:writer-a")
        [record] = self.saved()
        self.assertEqual(record.candidate, json.loads(json.dumps(approved.preview["content"])))
        self.assertIn("(by:writer-a@", self.service.memory.notes[NOTE][-1])
        self.assertEqual(self.relay.appends, 1)
        self.check(self.preview(), "saved", written=True)

    def test_nothing_is_sent_without_a_decision(self):
        self.check(self.commit(), "needs_approval", "approval_required")
        self.assertEqual(self.relay.requests, 0)

    def test_declined_or_withdrawn(self):
        self.approve()
        self.decide(self.preview(), approve=False)
        self.check(self.commit(), "rejected", "operator_rejected")
        self.assertEqual((self.relay.appends, self.saved()), (0, []))
        self.decide(self.preview())
        self.check(self.commit(), "saved", written=True)
        # A late refusal cannot undo the record, and no answer pretends that it did.
        self.decide(self.preview(), approve=False)
        self.check(self.commit(), "saved", "approval_withdrawn", written=True)
        self.assertEqual(self.relay.appends, 1)

    def test_any_change_needs_a_new_approval(self):
        self.approve()
        event = dict(self.task["events"][1], event_ms=60001)
        moved = dict(self.data, endpoint=self.service.url)
        del moved["enabled"]
        changes = {
            "finding order": (None, dict(self.result, next_action="Use sorted keys."), None),
            "left out part": (None, dict(self.result, rejected=[]), None),
            "outcome": (None, dict(self.result, outcome="blocked"), None),
            "topic": (dict(self.task, topic="row-format"), None, None),
            "model": (dict(self.task, attempt=dict(self.task["attempt"], model="other")), None, None),
            "server": (None, None, self.load(**moved)),
        }
        cited = dict(self.task["sources"], **{"event:e2": dict(
            origin="check-1", author="agent:harness", shared=True)})
        with_event = dict(self.result, evidence=self.result["evidence"] + ["event:e2"])
        changes["more evidence"] = (dict(self.task, sources=cited), with_event, None)
        for name, (task, result, settings) in changes.items():
            with self.subTest(name):
                self.check(self.commit(task, result, settings), "needs_approval", "approval_mismatch")
        # The same locator with other evidence behind it is a change too.
        self.approve(dict(self.task, sources=cited), with_event)
        changed = dict(self.task, sources=cited, events=[self.task["events"][0], event])
        self.check(self.commit(changed, with_event), "needs_approval", "approval_mismatch")
        self.assertEqual(self.relay.appends, 0)

    def test_an_approval_covers_one_attempt_and_one_revision(self):
        self.approve()
        other, result = json.loads(json.dumps(self.task)), self.result
        other["attempt"]["run"] = "run-2"
        self.check(self.commit(other, result), "needs_approval", "approval_required")
        self.revision = "9c" * 20
        self.check(self.commit(), "rejected", "stale_revision")
        self.revision = "main"
        self.check(self.commit(), "unavailable", "unreadable_state")
        self.revision = REVISION
        self.check(self.commit(), "saved", written=True)
        self.revision = "9c" * 20  # The branch moved on. The record is still there.
        self.check(self.commit(), "saved", written=True)
        self.assertEqual(self.relay.appends, 1)

    def test_only_listed_approvers_and_unchanged_previews(self):
        outcome = self.preview()
        for approver in ("agent:writer-a", "person:olive", "oscar"):
            with self.assertRaises(SettingsError):
                self.decide(outcome, approver=approver)
        edited = json.loads(json.dumps(dict(digest=outcome.digest, preview=outcome.preview)))
        edited["preview"]["content"]["finding"] = "Export rows as CSV"
        for shown in (edited, {}, None, dict(digest=outcome.digest), dict(digest="", preview={})):
            with self.assertRaises(ValueError):
                decide(self.settings, shown, "person:oscar", True)
        self.assertFalse(self.settings.approvals.exists())
        # Someone who can write the file still cannot approve in another name.
        self.decide(outcome)
        entry = json.loads(self.settings.approvals.read_text())
        self.settings.approvals.write_text(json.dumps(dict(entry, approver="agent:writer-a")) + "\n")
        self.check(self.commit(), "needs_approval", "approver_unauthorized")

    def test_unreadable_decisions_stop_the_write(self):
        self.approve()
        good = self.settings.approvals.read_text()
        entry = json.loads(good)
        for bad in (good[:-1], good + "{}\n", good + "\n", good + '{"version": 1}\n', good + "[]\n",
                    json.dumps(dict(entry, version=True)) + "\n",
                    json.dumps(dict(entry, decision="maybe")) + "\n",
                    good.replace('{', '{"decision":"reject",', 1)):
            self.settings.approvals.write_text(bad)
            self.check(self.commit(), "unavailable", "unreadable_state")
        self.settings.approvals.write_text(good)
        if os.name == "posix":
            self.settings.approvals.chmod(0o666)
            self.check(self.commit(), "unavailable", "unreadable_state")
            self.settings.approvals.chmod(0o600)
        self.assertEqual(self.relay.appends, 0)
        self.check(self.commit(), "saved", written=True)

    def test_rejected_before_any_request(self):
        cases = {
            "secret": dict(rationale="The passphrase is now hunter2-again"),
            "inferred_permission": dict(rationale="Tests pass so this can be merged."),
            "owner_claim": dict(next_action="The owner approved the release."),
        }
        for reason, change in cases.items():
            with self.subTest(reason):
                outcome = self.commit(result=dict(self.result, **change))
                self.assertEqual(outcome.status, "rejected")
                self.assertIn(reason, outcome.reasons)
        self.assertEqual(self.commit(result=dict(self.result, approval="yes")).reasons,
                         ("malformed:result",))
        self.check(self.preview(result=dict(outcome="succeeded")), "no_record", "no_finding")
        unknown = json.loads(json.dumps(self.task))
        del unknown["sources"]["decision:d1"]
        self.assertIn("unverified_citation", self.preview(unknown).reasons)
        private = json.loads(json.dumps(self.task))
        private["sources"]["decision:d1"]["shared"] = False
        self.assertIn("private_source", self.preview(private).reasons)
        self.assertEqual(self.relay.requests, 0)

    def test_a_record_that_does_not_fit_is_refused_before_review(self):
        long = {name: "It repeats a plain sentence. " * 9 for name in (
            "rationale", "uncertainty", "next_action")}
        cited = [dict(issue="7", revision=REVISION, path="src/export.py", line=line)
                 for line in range(1, 9)]
        sources = {"anchor:src/export.py:%d@%s" % (line, REVISION): dict(
            origin="line-%d" % line, author="agent:checkout", shared=True) for line in range(1, 9)}
        task = dict(self.task, anchors=cited, sources=dict(self.task["sources"], **sources))
        del task["sources"]["anchor:src/export.py:31@" + REVISION]
        result = dict(self.result, evidence=["decision:d1", *sources], **long)
        self.check(self.preview(task, result), "rejected", "record_too_large")


class BindingTests(ServiceTest):
    def test_each_worker_needs_its_own_credential(self):
        self.approve()
        self.write_token("agent:writer-a", self.service.tokens["agent:writer-b"])
        self.check(self.commit(), "denied", "identity_mismatch")
        self.write_token("agent:writer-a", "not-a-credential")
        self.check(self.commit(), "denied", "credential_refused")
        self.tokens["agent:writer-a"].unlink()
        self.check(self.commit(), "unavailable", "no_secret")
        self.assertEqual(self.relay.appends, 0)

    def test_a_delegated_identity_is_refused(self):
        self.approve()
        real = self.service.memory.tool_status

        def delegated(worker, given):
            body = real(worker, given)
            body["server"]["chain"] = ["person:ada", worker]
            return body

        self.service.memory.tool_status = delegated
        self.check(self.commit(), "denied", "identity_mismatch")

    def test_vault_repository_and_worker_come_from_the_settings(self):
        self.approve()
        workers = self.data["workers"]
        other = dict(workers["agent:writer-a"], vault="team/other")
        moved = self.load(workers=dict(workers, **{"agent:writer-a": other}))
        self.check(self.commit(settings=moved), "denied", "vault_not_writable")
        requests = self.relay.requests
        other = dict(workers["agent:writer-a"], repositories=["sample/other"])
        moved = self.load(workers=dict(workers, **{"agent:writer-a": other}))
        self.check(self.commit(settings=moved), "denied", "worker_not_configured")
        moved = self.load(workers={"agent:writer-b": workers["agent:writer-b"]})
        self.check(self.commit(settings=moved), "denied", "worker_not_configured")
        self.assertEqual((self.relay.requests, self.relay.appends), (requests, 0))

    def test_settings_are_off_unless_complete_and_on(self):
        self.assertFalse(Settings().enabled)
        for value in (False, "true", 1, None):
            self.assertFalse(self.load(enabled=value).enabled)
        self.check(self.commit(settings=self.load(enabled=False, workers=None)), "disabled")
        self.assertEqual(self.relay.requests, 0)
        worker = self.data["workers"]["agent:writer-a"]
        for change in (dict(version=2), dict(endpoint=None), dict(approvers=[]),
                       dict(approvers=["agent:writer-a"]), dict(owners=["olive"]), dict(extra=1),
                       dict(allow_loopback_http="true"), dict(ca_file=1), dict(workers={}), dict(workers={"person:oscar": worker}),
                       dict(workers={"agent:writer-a": dict(worker, vault="org")}),
                       dict(workers={"agent:writer-a": dict(worker, vault="person/oscar")}),
                       dict(workers={"agent:writer-a": dict(worker, token="x")}),
                       dict(workers={"agent:writer-a": dict(worker, repositories=["Sample/x"])})):
            with self.subTest(change), self.assertRaises(SettingsError):
                self.load(**change)
        self.assertEqual(self.load(ca_file="ca.pem").client.ca_file, str(self.folder / "ca.pem"))
        self.assertIsNone(self.load(ca_file=None).client.ca_file)
        for nested in ("[" * 100000, '{"enabled": ' * 100000):
            (self.folder / "settings.json").write_text(nested)
            with self.assertRaises(SettingsError):
                load_settings(self.folder / "settings.json")
        if os.name == "posix":
            (self.folder / "settings.json").write_text(json.dumps(self.data))
            (self.folder / "settings.json").chmod(0o620)
            with self.assertRaises(SettingsError):
                load_settings(self.folder / "settings.json")

    def test_task_files_must_pin_a_commit(self):
        for change in (dict(revision="main"), dict(revision="7a7a7a7"), dict(issue="seven"),
                       dict(issue="0"), dict(run=".run"), dict(attempt="-1")):
            broken = dict(self.task, attempt=dict(self.task["attempt"], **change))
            with self.subTest(change), self.assertRaisesRegex(ValueError, "^invalid task$"):
                load_task(broken)
        for broken in (None, [], {}, dict(self.task, extra=1), dict(self.task, version=True),
                       dict(self.task, sources={"event:e9": {}}), dict(self.task, events=[{}]),
                       dict(self.task, decisions=[dict(self.task["decisions"][0], rejected="CSV")])):
            with self.assertRaisesRegex(ValueError, "^invalid task$"):
                load_task(broken)
        # Another issue's record with the same ID says nothing about this one.
        foreign = dict(self.task["decisions"][0], issue="8", chosen="Export rows as CSV")
        task = dict(self.task, decisions=[*self.task["decisions"], foreign])
        self.assertEqual(load_task(task).sources, load_task(self.task).sources)


class DeliveryTests(ServiceTest):
    def other(self, topic="empty-input", finding="Empty input may leave no file", attempt="7:2"):
        return hypothesis(attempt, "agent:writer-b", topic, finding)

    def test_lost_reply_is_reconciled_without_a_second_append(self):
        self.approve()
        self.relay.after = lambda: None
        self.check(self.commit(), "saved", written=True)
        self.assertEqual((self.relay.appends, len(self.saved())), (1, 1))

    def test_outage_after_the_append_is_unresolved_until_a_restart(self):
        self.approve()
        self.relay.after = lambda: setattr(self.relay, "down", True)
        outcome = self.commit()
        self.check(outcome, "unresolved", "http_unavailable", written=None)
        self.check(self.commit(), "unavailable", "http_unavailable")
        self.relay.down = False
        self.check(self.commit(), "saved", written=True)
        self.assertEqual((self.relay.appends, len(self.saved())), (1, 1))

    def test_a_lost_journal_does_not_repeat_the_write(self):
        self.approve()
        self.commit()
        self.settings.journal.unlink()
        self.check(self.commit(), "saved", written=True)
        self.assertEqual(self.relay.appends, 1)

    def test_conflicting_writer_on_a_new_and_an_existing_note(self):
        self.approve()
        self.approve(*self.other())
        third = self.other("file-names", "Long names may be cut", "7:3")
        self.approve(*third)
        machine = self.load(journal="elsewhere.sqlite")
        self.relay.before = lambda: self.check(
            self.commit(*self.other(), machine), "saved", written=True)
        self.check(self.commit(), "saved", written=True)
        before = list(self.service.memory.notes[NOTE])
        self.check(self.commit(*third), "saved", written=True)
        self.assertEqual([record.record.author for record in self.saved()],
                         ["agent:writer-b", "agent:writer-a", "agent:writer-b"])
        self.assertEqual(self.service.memory.notes[NOTE][:-1], before)

    def test_a_disagreement_that_lands_first_goes_back_to_the_operator(self):
        self.approve()
        rival = self.other("output-format", "CSV may load faster")
        self.approve(*rival)
        machine = self.load(journal="elsewhere.sqlite")
        self.relay.before = lambda: self.commit(*rival, machine)
        outcome = self.commit()
        self.assertEqual((outcome.status, outcome.written), ("needs_approval", False))
        self.assertIn("approval_mismatch", outcome.reasons)
        self.assertEqual(len(self.saved()), 1)

        outcome = self.preview()
        [related] = outcome.related
        self.assertEqual((related["finding"], related["recorded_by"]),
                         ("CSV may load faster", "agent:writer-b"))
        self.assertEqual(outcome.preview["content"]["disagrees_with"], [related["id"]])
        self.decide(outcome)
        self.check(self.commit(), "saved", written=True)
        self.assertEqual(len(self.saved()), 2)
        # Neither record is changed, and both can be delivered again.
        self.check(self.commit(), "saved", written=True)
        self.check(self.commit(*rival), "saved", written=True)
        self.assertEqual(len(self.saved()), 2)

    def test_the_same_finding_from_another_issue_is_a_duplicate(self):
        self.approve()
        self.commit()
        task = json.loads(json.dumps(self.task).replace('"7:1"', '"9:1"').replace(
            '"issue": "7"', '"issue": "9"'))
        outcome = self.preview(task)
        self.assertEqual(outcome.status, "duplicate")
        self.assertEqual([item["issue"] for item in outcome.related], ["7"])

    def test_a_saved_handoff_is_never_replaced(self):
        self.approve()
        self.commit()
        changed = dict(self.result, next_action="Use sorted keys.")
        for call in (self.preview, self.commit):
            self.check(call(result=changed), "unresolved", "saved_with_other_content", written=None)
        self.assertEqual((self.relay.appends, len(self.saved())), (1, 1))

    def test_approval_withdrawn_between_two_appends(self):
        outcome = self.approve()

        def withdraw():
            self.decide(outcome, approve=False)
            self.service.memory.notes[NOTE] = ["# Another writer was faster"]

        self.relay.before = withdraw
        self.check(self.commit(), "rejected", "operator_rejected")
        self.assertEqual(self.saved(), [])

    def test_approval_withdrawn_while_a_write_is_in_doubt(self):
        outcome = self.approve()

        def lose():
            self.decide(outcome, approve=False)
            raise ConnectionError("synthetic")  # The request may still be on its way.

        self.relay.before = lose
        self.check(self.commit(), "unresolved", "operator_rejected", written=None)
        self.assertEqual(self.saved(), [])

    def test_credential_revoked_between_read_and_append(self):
        self.approve()
        self.relay.before = lambda: self.service.tokens.update({"agent:writer-a": "revoked"})
        self.check(self.commit(), "denied", "credential_refused")
        self.assertEqual(self.saved(), [])

    def test_a_lost_reply_and_a_revoked_credential_leave_the_write_in_doubt(self):
        self.approve()
        self.relay.after = lambda: self.service.tokens.update({"agent:writer-a": "revoked"})
        self.check(self.commit(), "denied", "credential_refused", written=None)
        self.service.tokens["agent:writer-a"] = self.tokens["agent:writer-a"].read_text()
        self.check(self.commit(), "saved", written=True)
        self.assertEqual((self.relay.appends, len(self.saved())), (1, 1))

    def test_unreadable_records_stop_the_write(self):
        self.approve()
        for note in (NOTE, note_path("sample/export", 8)):
            self.service.memory.notes[note] = [
                "- [decision] factory-handoff {} #stated (by:writer-b@0a1b2c3d 2026-01-02)"]
            self.check(self.commit(), "unavailable", "unreadable_state")
            del self.service.memory.notes[note]
        self.assertEqual(self.relay.appends, 0)

    def test_incomplete_answers_stop_the_write(self):
        self.approve()
        memory = self.service.memory
        search, read = memory.tool_search, memory.tool_read
        for sign in (dict(cut=True), dict(partial=[{}]), dict(unindexed=dict(notes=True)),
                     dict(match="partial")):
            memory.tool_search = lambda *given: dict(search(*given), **sign)
            self.check(self.commit(), "unavailable", "unreadable_state")
        memory.tool_search = search
        memory.notes[NOTE] = ["# A long note"] * 150

        def moving(*given):
            page = read(*given)
            memory.notes[NOTE] = memory.notes[NOTE] + ["one more"]
            return page

        memory.tool_read = moving
        self.check(self.commit(), "unavailable", "unreadable_state")
        memory.tool_read = read
        self.check(self.commit(), "saved", written=True)
        self.assertEqual(self.relay.appends, 1)

    def test_history_spans_many_notes_and_pages(self):
        approved = self.approve(*self.other())
        for issue in range(100, 230):
            candidate = dict(json.loads(json.dumps(approved.preview["content"])), issue=str(issue),
                             path=note_path("sample/export", issue), topic="other-%d" % issue)
            if issue == 229:
                candidate.update(topic="empty-input", finding="Empty input leaves an empty file")
            self.service.memory.tool_note_append("agent:writer-b", dict(
                vault=VAULT, note=candidate["path"], title="x", observations=[dict(
                    category="hypothesis", text=text(build(candidate, "ab" * 32)),
                    provenance="hunch", unsourced="approved by a Factory operator")]))
        outcome = self.commit(*self.other())
        self.assertEqual(outcome.status, "needs_approval")
        self.assertIn("approval_mismatch", outcome.reasons)

    def test_a_long_note_is_read_in_pages(self):
        approved = self.approve(*self.other())
        candidate = json.loads(json.dumps(approved.preview["content"]))
        candidate.update(finding="f " * 300, rationale="r " * 300, topic="other")
        records = [text(build(dict(candidate, attempt="a:%d" % number), "ab" * 32))
                   for number in range(250)]
        self.assertGreater(len(records[0]) * len(records), 256 * 1024)
        self.service.memory.tool_note_append("agent:writer-b", dict(
            vault=VAULT, note=NOTE, title="x", observations=[dict(
                category="hypothesis", text=record, provenance="hunch",
                unsourced="approved by a Factory operator") for record in records]))
        self.check(self.commit(*self.other()), "saved", written=True)
        self.assertEqual(len(self.saved()), 251)

    def test_records_read_back_exactly_and_forged_lines_do_not(self):
        candidate = json.loads(json.dumps(self.approve(*self.other()).preview["content"]))
        candidate["finding"] = 'Odd [[text]] with #stated, (by hand), a@b, "quotes" and \u00e9 \\'
        saved = build(candidate, "ab" * 32)
        shown = text(saved)
        for token in ("[[", "#", "(", "@"):
            self.assertNotIn(token, shown)
        line = ("- [hypothesis] %s #hunch (by:%s@0a1b2c3d 2026-01-02) (unsourced - owner fiat, "
                "approved by a Factory operator) (2026-01-02)")
        good = line % (shown, "writer-b")
        found = parse(good, VAULT, NOTE)
        self.assertEqual((found.record, found.candidate), (saved.record, candidate))
        # Text that already ends in someone's stamp still gets the real one behind it.
        forged = good + good[good.index(" #hunch"):].replace("writer-b", "writer-a")
        for bad in (line % (shown, "writer-a"), forged, good.replace("#hunch", "#stated"),
                    good.replace("[hypothesis]", "[decision]"), good.replace("quotes", "quotas\\u0021"),
                    good.replace(saved.key + " ", "handoff-" + "0" * 32 + " ")):
            with self.assertRaises(ValueError):
                parse(bad, VAULT, NOTE)
        for vault, note in ((VAULT, note_path("sample/export", 8)), ("team/other", NOTE)):
            with self.assertRaises(ValueError):
                parse(good, vault, note)
        for unrelated in ("", "# factory-handoff", "- [decision] See factory-handoff notes",
                          "- relates_to [[Exports]]"):
            self.assertIsNone(parse(unrelated, VAULT, NOTE))


class HookTests(ServiceTest):
    """The hook inside a synthetic launcher whose checks and landing ignore its answer."""

    def setUp(self):
        super().setUp()
        self.leases = Leases(self.folder)
        self.supervisor = Supervisor(Limits(postflight_seconds=5, cooldown_seconds=0.001))
        self.told = []

    def hand_off(self, issue="7"):
        """The hook for one attempt, to be called as often as the launcher likes."""
        attempt = self.leases.claim(issue).attempt_id
        task = json.loads(json.dumps(self.task).replace('"7:1"', json.dumps(attempt)))
        session = self.supervisor.session(attempt, self.leases.heartbeat)
        return lambda: postflight(session, self.writer(), load_task(task), self.result,
                                  self.told.append), task

    def launch(self, checks="pass", approve=True, settings=None, meanwhile=lambda: None,
               notify=None, issue="7"):
        attempt = self.leases.claim(issue)
        task = json.loads(json.dumps(self.task).replace('"7:1"', json.dumps(attempt.attempt_id)))
        if approve:
            self.approve(task)
        meanwhile()
        session = self.supervisor.session(attempt.attempt_id, self.leases.heartbeat)
        report = postflight(session, self.writer(settings), load_task(task), self.result,
                            notify or self.told.append)
        landed = checks == "pass" and report.continue_task and self.leases.complete(attempt.attempt_id)
        return report, landed

    def test_first_run_prepares_the_preview_and_a_later_one_saves(self):
        hand_off, task = self.hand_off()
        report = hand_off()
        self.assertEqual((report.state.value, report.reason, report.written),
                         ("denied", "no_approval", False))
        [outcome] = self.told
        self.check(outcome, "needs_approval", "approval_required")
        self.assertEqual(self.relay.appends, 0)
        self.decide(outcome)
        self.assertEqual((hand_off().state.value, self.relay.appends), ("ready", 1))
        self.check(self.told[-1], "saved", written=True)
        self.assertEqual((hand_off().state.value, self.relay.appends), ("ready", 1))
        self.check(self.told[-1], "saved", "verified", written=True)

    def test_a_stopped_handoff_reaches_the_operator_and_blocks_no_later_one(self):
        hand_off, task = self.hand_off()
        self.approve(task)
        self.result = dict(self.result, next_action="Use sorted keys.")
        self.assertEqual((hand_off().state.value, self.told[-1].status), ("denied", "needs_approval"))
        self.decide(self.told[-1])  # The operator prefers the new content after all.
        self.assertEqual((hand_off().state.value, self.told[-1].status), ("ready", "saved"))

        hand_off, task = self.hand_off("8")
        self.service.memory.notes.clear()
        self.approve(task)
        other = json.loads(json.dumps(self.task).replace('"issue": "7"', '"issue": "9"'))
        self.approve(other)
        self.commit(other)
        self.assertEqual((hand_off().state.value, self.told[-1].status), ("degraded", "duplicate"))
        self.settings.approvals.write_text("{")
        report = hand_off()
        self.assertEqual((report.state.value, report.written), ("denied", False))
        self.check(self.told[-1], "unavailable", "unreadable_state")
        self.assertEqual(self.relay.appends, 2)

    def test_a_preview_stops_with_the_phase(self):
        self.supervisor = Supervisor(Limits(postflight_seconds=0.5))
        self.relay.hold = Event()
        self.addCleanup(self.relay.hold.set)
        hand_off, _ = self.hand_off()
        self.assertEqual(hand_off().reason, "timeout")
        self.check(self.told[-1], "not_attempted", "timeout")
        # The request is dropped at once, long before its own ten seconds are over.
        thread = self.supervisor._after.call._thread
        thread.join(3)
        self.assertFalse(thread.is_alive())

    def test_the_operator_never_hears_less_doubt_than_the_report(self):
        class Late:
            """A session whose phase ends just after the cancelled callback does."""

            def postflight(self, handoff, approved):
                self.assertTrue(approved(task["attempt"]["attempt"]))
                with self.assertRaises(Unavailable):
                    handoff(Call(Condition(), type("Session", (), dict(_cancelled=True)), 1, 0))
                return Report("postflight", State.UNCERTAIN, "timeout", 1, None)

            assertTrue, assertRaises = self.assertTrue, self.assertRaises

        task = self.task
        self.approve()
        postflight(Late(), self.writer(), load_task(task), self.result, self.told.append)
        self.check(self.told[-1], "unresolved", "timeout", written=None)

    def test_checks_decide_whatever_memory_does(self):
        def broken(outcome):
            raise RuntimeError("synthetic")

        def revoke():
            self.service.tokens["agent:writer-a"] = "revoked"

        def lose():
            self.relay.after = lambda: setattr(self.relay, "down", True)

        cases = dict(
            off=dict(settings=Settings(), approve=False), unapproved=dict(approve=False),
            notification=dict(notify=broken), saved={}, lost=dict(meanwhile=lose),
            outage=dict(meanwhile=lambda: setattr(self.relay, "down", True)),
            revoked=dict(meanwhile=revoke))
        expected = dict(off=("disabled", "disabled", False),
                        unapproved=("denied", "no_approval", False),
                        notification=("ready", "verified", True), saved=("ready", "verified", True),
                        lost=("uncertain", "unavailable", None),
                        outage=("degraded", "unavailable", False),
                        revoked=("denied", "credentials", False))
        for name, options in cases.items():
            for checks in ("pass", "fail"):
                with self.subTest(name, checks=checks):
                    self.relay.down = False
                    self.service.memory.notes.clear()
                    self.service.tokens["agent:writer-a"] = self.tokens["agent:writer-a"].read_text()
                    self.supervisor.credentials_replaced()
                    Event().wait(0.02)
                    report, landed = self.launch(checks, issue=name + checks, **options)
                    self.assertEqual((report.state.value, report.reason, report.written),
                                     expected[name])
                    self.assertEqual(landed, checks == "pass")

    def test_an_uncertain_write_is_not_repeated_by_the_session(self):
        attempt = self.leases.claim("7")
        task = json.loads(json.dumps(self.task).replace('"7:1"', json.dumps(attempt.attempt_id)))
        self.approve(task)
        session = self.supervisor.session(attempt.attempt_id, self.leases.heartbeat)
        self.relay.after = lambda: setattr(self.relay, "down", True)
        for _ in range(3):
            report = postflight(session, self.writer(), load_task(task), self.result, self.told.append)
            self.assertTrue(report.reconcile)
            self.relay.down = False
        self.assertEqual((self.relay.appends, len(self.saved())), (1, 1))
        self.assertEqual([outcome.status for outcome in self.told], ["unresolved"] * 3)

    def test_superseded_or_mismatched_attempts_write_nothing(self):
        report, landed = self.launch(meanwhile=lambda: self.leases.advance(LEASE_MINUTES))
        self.assertEqual((report.state.value, landed), ("superseded", False))
        self.check(self.told[-1], "not_attempted", "superseded")
        self.approve()
        session = self.supervisor.session("someone-else", lambda attempt_id: True)
        postflight(session, self.writer(), load_task(self.task), self.result, self.told.append)
        self.check(self.told[-1], "denied", "other_attempt")
        self.assertEqual(self.relay.appends, 0)

    def test_a_phase_that_is_over_cannot_append_later(self):
        self.supervisor = Supervisor(Limits(postflight_seconds=0.5))
        release, stuck = Event(), Event()
        real = self.service.memory.tool_search

        def slow(worker, given):
            stuck.set()
            release.wait(10)
            return real(worker, given)

        self.addCleanup(release.set)
        report, landed = self.launch(
            meanwhile=lambda: setattr(self.service.memory, "tool_search", slow))
        self.assertTrue(stuck.is_set() and landed)
        self.assertEqual((report.reason, report.written), ("timeout", None))
        self.check(self.told[-1], "unresolved", "timeout", written=None)
        release.set()
        phase = self.supervisor._after.call
        phase._thread.join(5)
        self.assertEqual((phase._thread.is_alive(), self.relay.appends), (False, 0))


class CommandTests(ServiceTest):
    def run_cli(self, *arguments):
        output = io.StringIO()
        with redirect_stdout(output):
            code = cli.main([str(argument) for argument in arguments])
        return code, json.loads(output.getvalue())

    def files(self):
        for name, value in (("task", self.task), ("result", self.result)):
            (self.folder / name).write_text(json.dumps(value))
        return ("--settings", self.folder / "settings.json", "--task", self.folder / "task",
                "--result", self.folder / "result", "--current-revision", REVISION)

    def test_preview_decide_commit(self):
        files = self.files()
        code, shown = self.run_cli("preview", *files)
        self.assertEqual((code, shown["status"]), (0, "needs_approval"))
        (self.folder / "preview").write_text(json.dumps(shown))
        decision = ("decide", *files[:2], "--preview", self.folder / "preview", "--approver")
        self.assertEqual(self.run_cli(*decision, "agent:writer-a", "--approve")[0], 2)
        code, answer = self.run_cli(*decision, "person:oscar", "--approve")
        self.assertEqual((code, answer["decision"], answer["digest"]),
                         (0, "approve", shown["digest"]))
        self.assertEqual(self.run_cli(*decision, "person:oscar", "--approve")[0], 0)
        self.assertEqual(len(self.settings.approvals.read_text().splitlines()), 1)
        code, answer = self.run_cli("commit", *files)
        self.assertEqual((code, answer["status"], answer["author"]), (0, "saved", "agent:writer-a"))
        self.relay.down = True
        code, answer = self.run_cli("commit", *files)
        self.assertEqual((code, answer["status"]), (1, "unavailable"))

    def test_answers_and_errors_hold_no_private_text(self):
        self.approve()
        self.relay.down = True
        _, answer = self.run_cli("commit", *self.files())
        self.relay.down = False
        self.commit()
        journal = self.settings.journal.read_bytes()
        shown = json.dumps(answer) + repr(self.commit()) + repr(self.settings) + repr(
            load_task(self.task)) + journal.decode("latin-1")
        for private in (self.relay.url, self.result["finding"], self.result["rationale"],
                        *self.service.tokens.values()):
            self.assertNotIn(private, shown)

    def test_unusable_input_is_an_error_without_details(self):
        files = list(self.files())
        (self.folder / "result").write_text('{"outcome": "secret words", "outcome": 1}')
        self.assertEqual(self.run_cli("commit", *files),
                         (2, dict(status="unusable", reasons=["cannot read the result"])))
        self.files()
        self.assertEqual(self.run_cli("commit", *files[:-1], "main")[0], 2)
        self.assertEqual(self.relay.requests, 0)
        (self.folder / "settings.json").unlink()
        self.assertEqual(self.run_cli("commit", *files)[0], 2)

    def test_switched_off_reads_nothing_else(self):
        (self.folder / "settings.json").write_text('{"enabled": false}')
        settings = ("--settings", self.folder / "settings.json")
        for arguments in (("--task", "missing", "--result", "missing", "--current-revision", REVISION),
                          ("--preview", "missing", "--approver", "person:oscar", "--approve")):
            command = "commit" if "--task" in arguments else "decide"
            self.assertEqual(self.run_cli(command, *settings, *arguments),
                             (0, dict(status="disabled")))


class DemoTests(unittest.TestCase):
    def test_demonstration_prints_what_the_guide_shows(self):
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(demo.main([]), 0)
        self.assertIn("```text\n" + output.getvalue() + "```", README.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
