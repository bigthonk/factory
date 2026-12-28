"""Offline assignment checks using private inputs and a fixed public projection."""
import json
import os
import unittest
from dataclasses import replace
from tempfile import TemporaryDirectory
from unittest.mock import patch

from integrations.exograph.preflight.capabilities import Report
from integrations.exograph.runtime_status.reader_fixture import COMMAND, NEW, OLD, demo, sample
from integrations.exograph.runtime_status.readers import compare_readers


class ReaderTests(unittest.TestCase):
    def setUp(self):
        home = TemporaryDirectory()
        self.addCleanup(home.cleanup)
        env = patch.dict(os.environ, {"HOME": home.name})
        env.start()
        self.addCleanup(env.stop)
        self.assignment, self.reader, self.receipt, self.inventory = sample("second", NEW, True)

    def check(self, **changes):
        inputs = dict(assignments=[self.assignment], readers=[self.reader],
                      receipts=[self.receipt], inventories=[self.inventory], now=100, max_age=10)
        result = compare_readers(**{**inputs, **changes})
        row, = result["assignments"]
        self.assertEqual(result["all_current"], row == dict(
            assignment=1, probe="supported", image="current", capability="supported",
            runtime="current", data="current"))
        return row

    def test_same_version_and_current_correction_do_not_prove_compatibility(self):
        first, old, lookup, support = sample("first", OLD, False)
        self.assertEqual(first.selected, self.assignment.selected)
        self.assertEqual(lookup.version, self.receipt.version)
        self.assertEqual(lookup.records, (8,))
        self.assertEqual(lookup.records, self.receipt.records)
        self.assertEqual(support.checksum, self.inventory.checksum)
        self.assertEqual(support.revisions, self.inventory.revisions)
        result = demo()
        self.assertFalse(result["all_current"])
        self.assertEqual(result["assignments"], [
            dict(assignment=i, probe="supported", image=image, capability=capability,
                 runtime="current", data="current")
            for i, image, capability in ((1, "stale", "unsupported"), (2, "current", "supported"),
                                         (3, "current", "unknown"))
        ])
        # Reorder private inputs. A positive response on the old image still fails.
        result = compare_readers([first, self.assignment], [self.reader, replace(old, supported=True)],
                                 [self.receipt, lookup], inventories=[self.inventory, support],
                                 now=100, max_age=10)
        self.assertFalse(result["all_current"])
        self.assertEqual([r["image"] for r in result["assignments"]], ["stale", "current"])
        self.assertTrue(all(r["capability"] == "supported" for r in result["assignments"]))

    def test_live_command_is_independent_of_probe_and_image(self):
        self.assertEqual(self.check()["capability"], "supported")
        for changes, expected in [(dict(supported=False), "unsupported"),
                                  (dict(supported=None), "unknown"),
                                  (dict(supported=1), "unknown"),
                                  (dict(command="call"), "unknown")]:
            row = self.check(readers=[replace(self.reader, **changes)])
            self.assertEqual((row["image"], row["capability"]), ("current", expected))
        for image in (None, replace(NEW, sha256="0.2.0"), replace(NEW, system="")):
            row = self.check(readers=[replace(self.reader, image=image)])
            self.assertEqual((row["image"], row["capability"]), ("unknown", "supported"))
        other = replace(self.reader, image=replace(NEW, machine="other"))
        self.assertEqual(self.check(readers=[other])["image"], "stale")

    def test_missing_unapproved_or_inconclusive_selection(self):
        for selection in (None, Report("unapproved"), Report("incomplete"),
                          Report("supported", replace(NEW, sha256=""), (COMMAND,))):
            row = self.check(assignments=[replace(self.assignment, selected=selection)])
            self.assertEqual((row["probe"], row["image"], row["capability"], row["data"]),
                             ("unknown", "unknown", "supported", "current"))
        for selection in (Report("supported", NEW, ("call",)),
                          Report("supported", NEW, (COMMAND,), (COMMAND,)),
                          Report("incomplete", NEW, incomplete=(COMMAND,))):
            row = self.check(assignments=[replace(self.assignment, selected=selection)])
            self.assertEqual((row["probe"], row["image"]), ("unknown", "current"))
        negative = Report("unsupported", NEW, unsupported=(COMMAND,))
        row = self.check(assignments=[replace(self.assignment, selected=negative)])
        self.assertEqual((row["probe"], row["capability"]), ("unsupported", "supported"))

    def test_no_fallback_to_another_reader_or_ambiguous_history(self):
        self.assertEqual(self.check(readers=[replace(self.reader, observed_at=90)])["image"],
                         "current")
        missing = self.check(readers=[])
        self.assertEqual((missing["probe"], missing["image"], missing["capability"], missing["data"]),
                         ("supported", "unknown", "unknown", "current"))
        for at in (89, True, None, 101):
            self.assertEqual(self.check(readers=[replace(self.reader, observed_at=at)]), missing)
        self.assertEqual(self.check(readers=[self.reader, self.reader]), missing)
        for field in ("attempt", "worker", "endpoint", "identity", "vault", "repository"):
            other = replace(self.reader.target, **{field: "other"})
            self.assertEqual(self.check(readers=[replace(self.reader, target=other)]), missing)

    def test_empty_or_repeated_assignment_cannot_establish_coverage(self):
        empty = compare_readers([], [], [], inventories=[], now=100, max_age=10)
        self.assertEqual(empty, dict(all_current=False, assignments=[]))
        duplicate = compare_readers([self.assignment] * 2, [self.reader], [self.receipt],
                                    inventories=[self.inventory], now=100, max_age=10)
        self.assertFalse(duplicate["all_current"])
        self.assertEqual([r["data"] for r in duplicate["assignments"]], ["unknown", "unknown"])

    def test_changed_evidence_and_missing_coverage(self):
        head, = self.inventory.revisions
        changed = replace(self.inventory, revisions=(replace(head, revision="newer"),))
        for image, expected in ((NEW, "current"), (OLD, "stale")):
            row = self.check(inventories=[changed], readers=[replace(self.reader, image=image)])
            self.assertEqual((row["image"], row["runtime"], row["data"]),
                             (expected, "current", "stale"))
        for changes in (dict(inventories=[]), dict(receipts=[]),
                        dict(inventories=[replace(self.inventory, observed_at=95)]),
                        dict(receipts=[replace(self.receipt, at=89)]),
                        dict(receipts=[replace(self.receipt, attempt="other")]),
                        dict(receipts=[replace(self.receipt, identity="other")]),
                        dict(receipts=[replace(self.receipt, delivered=False)])):
            row = self.check(**changes)
            self.assertEqual((row["image"], row["data"]), ("current", "unknown"))
        wrong_version = replace(self.receipt, version="0.1.9")
        row = self.check(receipts=[wrong_version])
        self.assertEqual((row["image"], row["runtime"], row["data"]),
                         ("current", "stale", "current"))

    def test_access_and_redaction(self):
        hidden = dict(assignment=1, probe="unknown", image="unknown", capability="unknown",
                      runtime="unknown", data="unknown")
        for flag in (False, None, 1):
            self.assertEqual(self.check(assignments=[replace(self.assignment, authorized=flag)]),
                             hidden)
            self.assertEqual(self.check(inventories=[replace(self.inventory, authorized=flag)]),
                             hidden)
        disabled = replace(self.assignment.target, enabled=False)
        off = replace(self.assignment, target=disabled)
        self.assertEqual(self.check(assignments=[off]), dict(hidden, runtime="disabled"))
        for flag in (False, None, 1):
            self.assertEqual(self.check(assignments=[replace(off, authorized=flag)]), hidden)
            denied = replace(self.inventory, target=disabled, authorized=flag)
            self.assertEqual(self.check(assignments=[off], inventories=[denied]), hidden)
        duplicate = compare_readers([off, off], [], [], inventories=[], now=100, max_age=10)
        self.assertEqual(duplicate["assignments"], [hidden, dict(hidden, assignment=2)])
        for value in (NEW.sha256, self.receipt.checksum, self.reader.target.identity, "result.txt",
                      "JSON Lines", "corrected", self.reader.target.repository, COMMAND, "second"):
            self.assertNotIn(value, json.dumps(self.check()))
