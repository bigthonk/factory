"""Offline first-action checks with disposable same-version readers."""
import json
import subprocess
import sys
import unittest
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

from integrations.exograph.runtime_status.continuity import WITHHELD, Observation, compare_use
from integrations.exograph.runtime_status.reader_fixture import NEW, OLD, sample


SCRIPT = """import json, sys
for index, line in enumerate(sys.stdin):
    revision = "prior" if index == 2 else "corrected"
    print(json.dumps(["0.2.0", line.strip() == "reconcile-append", 8, revision]))
"""


def run_reader(source, requests):
    """Retain the synthetic script image at launch. One pipe per process."""
    with TemporaryDirectory() as home:
        path = Path(home).resolve() / "reader.py"
        path.write_bytes(source.encode())
        build = replace(NEW, sha256=sha256(path.read_bytes()).hexdigest())
        child = subprocess.run([sys.executable, "-I", "-S", str(path)], cwd=home,
                               env={"HOME": home, "TMPDIR": home}, text=True,
                               input=requests, capture_output=True, timeout=5, check=True)
        return build, [json.loads(line) for line in child.stdout.splitlines()]


class ContinuityTests(unittest.TestCase):
    def setUp(self):
        assignment, reader, self.receipt, inventory = sample("attempt-a", NEW, True)
        self.before = Observation("job-a", assignment, replace(reader, observed_at=99),
                                  "launch-a", "pipe-a", inventory, ((8, "corrected"),))
        self.after = replace(self.before, reader=replace(reader, observed_at=100),
                             inventory=replace(inventory, observed_at=100))

    def compare(self, **changes):
        inputs = dict(preflight=self.before, action=self.after, receipt=self.receipt,
                      now=100, max_age=10)
        return compare_use(**{**inputs, **changes})

    def test_disposable_readers(self):
        request = "reconcile-append\n"
        selected, responses = run_reader(SCRIPT, request * 3)
        assignment = self.before.assignment
        assignment = replace(assignment, selected=replace(assignment.selected, build=selected))

        def observe(base, image, response, launch):
            version, supported, record, revision = response
            self.assertEqual(version, self.receipt.version)
            reader = replace(base.reader, image=image, supported=supported)
            return replace(base, assignment=assignment, reader=reader, process="launch-" + launch,
                           connection="pipe-" + launch, served=((record, revision),))

        first, second, stale = responses
        self.before = observe(self.before, selected, first, "a")
        self.after = observe(self.after, selected, second, "a")
        result = self.compare()
        self.assertEqual(result["continuity"], "confirmed")
        self.assertEqual(set(result["changes"].values()), {"same"})
        self.assertEqual(self.compare(action=None),
                         dict(continuity="unknown", reason="missing_sample"))

        result = self.compare(action=observe(self.after, selected, stale, "a"))
        self.assertEqual(result["continuity"], "broken")
        self.assertEqual(result["changes"]["revision"], "changed")
        self.assertEqual(result["action"], dict(probe="supported", capability="supported",
                         image="current", runtime="current", data="current", served="stale"))

        for source, expected in ((SCRIPT, "same"), (SCRIPT + "# rebuild\n", "changed")):
            image, (response,) = run_reader(source, request)
            result = self.compare(action=observe(self.after, image, response, "b"))
            self.assertEqual(result["continuity"], "broken")
            self.assertEqual(result["changes"], dict(process="changed", connection="changed",
                             selection="same", image=expected, approvals="same", revision="same"))
            self.assertEqual(result["action"]["image"], "current" if expected == "same" else "stale")
            self.assertEqual(result["action"]["served"], "current")

    def test_reconnect_and_restart_each_require_new_evidence(self):
        for field in ("connection", "process"):
            result = self.compare(action=replace(self.after, **{field: "other"}))
            self.assertEqual(result["continuity"], "broken")
            self.assertEqual(result["changes"][field], "changed")
            self.assertEqual(result["preflight"], result["action"])
            for value in (None, " ", 1):
                result = self.compare(action=replace(self.after, **{field: value}))
                self.assertEqual(result["continuity"], "unknown")
                self.assertEqual(result["changes"][field], "unknown")

    def test_scope_and_assignment_cannot_be_rebound(self):
        for field in ("worker", "endpoint", "attempt", "identity", "vault", "repository"):
            other = replace(self.after.reader.target, **{field: "other"})
            reader = replace(self.after.reader, target=other)
            self.assertEqual(self.compare(action=replace(self.after, reader=reader))["reason"],
                             "unbound_sample")
            switch = replace(self.after, reader=reader,
                             assignment=replace(self.after.assignment, target=other),
                             inventory=replace(self.after.inventory, target=other))
            self.assertEqual(self.compare(action=switch),
                             dict(continuity="broken", reason="binding_changed"))
        self.assertEqual(self.compare(action=replace(self.after, assignment_id="other"))["reason"],
                         "binding_changed")
        self.assertEqual(self.compare(action=replace(self.after, assignment_id=""))["continuity"],
                         "unknown")

    def test_changed_pins_even_when_both_checks_pass(self):
        assignment = self.after.assignment
        switched = replace(assignment, selected=replace(assignment.selected, build=OLD))
        result = self.compare(action=replace(self.after, assignment=switched,
                                             reader=replace(self.after.reader, image=OLD)))
        self.assertEqual(result["continuity"], "broken")
        self.assertEqual(result["changes"]["selection"], "changed")
        self.assertEqual(result["action"]["image"], "current")
        inventory = self.after.inventory
        approval, = inventory.approvals
        head, = inventory.revisions
        changed = replace(inventory, revisions=(replace(head, revision="later"),))
        result = self.compare(action=replace(self.after, inventory=changed))
        self.assertEqual(result["continuity"], "broken")
        self.assertEqual((result["action"]["data"], result["action"]["served"]),
                         ("stale", "current"))
        approved = replace(changed, approvals=(replace(approval, revision="later"),))
        result = self.compare(action=replace(self.after, inventory=approved, served=((8, "later"),)))
        self.assertEqual(result["continuity"], "broken")
        self.assertEqual(result["changes"]["approvals"], "changed")
        self.assertEqual(result["action"], result["preflight"])

    def test_missing_and_negative_are_distinct_at_either_end(self):
        for name, item in (("preflight", self.before), ("action", self.after)):
            for changes, expected in ((dict(supported=None), "unknown"), (dict(image=None), "unknown"),
                                      (dict(supported=False), "broken"), (dict(image=OLD), "broken")):
                changed = replace(item, reader=replace(item.reader, **changes))
                self.assertEqual(self.compare(**{name: changed})["continuity"], expected)
            for served in (None, (), item.served * 2, ((9, "corrected"),), ((8, ""),)):
                result = self.compare(**{name: replace(item, served=served)})
                self.assertEqual(result["continuity"], "unknown")
                self.assertEqual(result[name]["served"], "unknown")
            for inventory in (None, replace(item.inventory, revisions=None)):
                result = self.compare(**{name: replace(item, inventory=inventory)})
                self.assertEqual(result["continuity"], "unknown")

    def test_image_change_survives_missing_revision_and_vice_versa(self):
        for image, served, image_change, revision_change in (
                (OLD, None, "changed", "unknown"),
                (None, ((8, "prior"),), "unknown", "changed"),
                (OLD, ((8, "prior"),), "changed", "changed")):
            action = replace(self.after, reader=replace(self.after.reader, image=image),
                             served=served)
            result = self.compare(action=action)
            self.assertEqual(result["continuity"], "broken")
            self.assertEqual(result["changes"]["image"], image_change)
            self.assertEqual(result["changes"]["revision"], revision_change)

    def test_no_replays_or_backdated_delivery(self):
        for at in (89, 99, 101, None, True):
            reader = replace(self.after.reader, observed_at=at)
            self.assertEqual(self.compare(action=replace(self.after, reader=reader)),
                             dict(continuity="unknown", reason="invalid_sample_time"))
        replay = replace(self.after, inventory=self.before.inventory)
        self.assertEqual(self.compare(action=replay)["continuity"], "unknown")
        for receipt in (None, replace(self.receipt, at=100), replace(self.receipt, attempt="other"),
                        replace(self.receipt, delivered=False)):
            self.assertEqual(self.compare(receipt=receipt)["continuity"], "unknown")
        with self.assertRaises(ValueError):
            self.compare(max_age=True)

    def test_withheld_access_needs_no_private_sample(self):
        for name in ("preflight", "action"):
            self.assertEqual(self.compare(**{name: WITHHELD, "receipt": None}),
                             dict(continuity="unknown", reason="access_unconfirmed"))
            self.assertEqual(self.compare(**{name: None}),
                             dict(continuity="unknown", reason="missing_sample"))
        self.assertEqual(compare_use(WITHHELD, None, receipt=None, now=100, max_age=10),
                         dict(continuity="unknown", reason="access_unconfirmed"))

    def test_access_before_comparison_and_fixed_output(self):
        for name, item in (("preflight", self.before), ("action", self.after)):
            for field in ("assignment", "inventory"):
                for flag in (None, False, 1):
                    denied = replace(getattr(item, field), authorized=flag)
                    changed = replace(item, process="other", **{field: denied})
                    self.assertEqual(self.compare(**{name: changed}),
                                     dict(continuity="unknown", reason="access_unconfirmed"))
        for value in ("attempt-a", "job-a", "launch-a", "pipe-a", NEW.sha256, "corrected",
                      self.receipt.checksum, self.before.reader.target.identity):
            self.assertNotIn(value, json.dumps(self.compare()))
