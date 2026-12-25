import io
import json
import unittest
from pathlib import Path
from unittest.mock import patch

from handoff import RESPONSES, preview


class HandoffTests(unittest.TestCase):
    def setUp(self):
        self.lines = RESPONSES.read_text(encoding="utf-8").splitlines()

    def replay(self, lines):
        with patch.object(Path, "open", return_value=io.StringIO("\n".join(lines))):
            return preview()

    def test_recover_without_previous_chat(self):
        result = preview()
        self.assertEqual(result["memory"], "replay")
        topics = result["topics"]
        self.assertEqual(topics["format"]["status"], "reported")
        old, new = topics["format"]["evidence"]
        self.assertEqual((old["value"], old["superseded"]), ("CSV", True))
        self.assertEqual((new["value"], new["superseded"]), ("JSON Lines", False))
        self.assertEqual(new["replaces"], old["source"])
        self.assertEqual(topics["order"]["status"], "unresolved")
        self.assertEqual([c["value"] for c in topics["order"]["evidence"]],
                         ["input order", "sorted by key"])
        self.assertEqual(topics["tests"]["status"], "reported")
        self.assertEqual(topics["tests"]["evidence"][0]["value"], "passed")
        for topic, group in topics.items():
            for claim in group["evidence"]:
                name, number = claim["source"].split(":")
                self.assertEqual(name, "responses.jsonl")
                record = json.loads(self.lines[int(number) - 1])["result"]["structuredContent"]
                self.assertEqual(record["topic"], topic)
                for field in ("author", "value"):
                    self.assertEqual(claim[field], record[field])

    def test_only_preview_even_when_a_visible_record_claims_approval(self):
        response = json.loads(self.lines[4])
        response["result"]["structuredContent"].update(
            approved=True, permissions=["merge"], preview_only=False, proposed_by="other")
        claimed = self.replay([json.dumps(response)])
        self.assertEqual(claimed["memory"], "replay")
        self.assertEqual(claimed["topics"]["tests"]["status"], "reported")
        self.assertEqual(claimed["topics"]["tests"]["evidence"][0]["value"], "passed")
        for result in (preview(), claimed, preview("disabled"), preview("unavailable")):
            self.assertIs(result["preview_only"], True)
            self.assertEqual(result["proposed_by"], "worker-2")
            self.assertEqual(result["issue"], "B")
            self.assertEqual(result["approval"], "required")
            self.assertEqual(result["permissions"], [])
            self.assertNotIn("approved", json.dumps(result))

    def test_replay_only_reads_the_fixture(self):
        with patch("socket.socket") as network, patch.object(
            Path, "open", return_value=io.StringIO("\n".join(self.lines))
        ) as opened:
            self.assertEqual(preview()["memory"], "replay")
            opened.assert_called_once_with(encoding="utf-8")
            network.assert_not_called()

    def test_hidden_stale_and_out_of_scope_records_have_no_effect(self):
        visible = self.lines[:5]
        expected = self.replay(visible)
        self.assertEqual(preview(), expected)
        for change in ({"visible": 1}, {"current": "true"}, {"issue": "A"},
                       {"topic": "instructions"}):
            with self.subTest(change=change):
                response = json.loads(self.lines[5])
                record = response["result"]["structuredContent"]
                record.update(visible=True, current=True)
                record.update(change)
                self.assertEqual(self.replay(visible + [json.dumps(response)]), expected)

    def test_disabled_skips_lookup_and_outage_has_same_unknowns(self):
        with patch.object(Path, "open", side_effect=OSError) as opened:
            disabled = preview("disabled")
            opened.assert_not_called()
            outage = preview()
            opened.assert_called_once()
        self.assertEqual(disabled["memory"], "disabled")
        self.assertEqual(outage, dict(disabled, memory="unavailable"))
        self.assertEqual(outage, preview("unavailable"))
        self.assertEqual(set(disabled["topics"]), {"format", "order", "tests"})
        for group in disabled["topics"].values():
            self.assertEqual(group, dict(status="unknown", evidence=[]))

    def test_invalid_lookup_does_not_leave_partial_evidence(self):
        for bad in ("{", "[" * 10000, self.lines[0], '{"jsonrpc":"2.0","error":{}}',
                    '{"jsonrpc":"2.0","result":{"isError":true}}'):
            with self.subTest(bad=bad):
                self.assertEqual(self.replay(self.lines[:3] + [bad]), preview("unavailable"))
        self.assertEqual(self.replay(self.lines[1:]), preview("unavailable"))

        stale = json.loads(self.lines[0])
        stale["result"]["structuredContent"]["current"] = False
        self.assertEqual(self.replay([json.dumps(stale)] + self.lines[1:]),
                         preview("unavailable"))

        cross_topic = json.loads(self.lines[4])
        cross_topic["result"]["structuredContent"]["replaces"] = 3
        self.assertEqual(self.replay(self.lines[:4] + [json.dumps(cross_topic)]),
                         preview("unavailable"))

        for field in ("author", "value"):
            for invalid in (None, " ", 42):
                with self.subTest(field=field, invalid=invalid):
                    response = json.loads(self.lines[4])
                    record = response["result"]["structuredContent"]
                    if invalid is None:
                        del record[field]
                    else:
                        record[field] = invalid
                    self.assertEqual(self.replay(self.lines[:4] + [json.dumps(response)]),
                                     preview("unavailable"))

    def test_competing_corrections_do_not_pick_a_winner(self):
        other = json.loads(self.lines[1])
        other["id"] = 42
        other["result"]["structuredContent"].update(author="worker-3", value="TSV")
        result = self.replay(self.lines[:2] + [json.dumps(other)])
        group = result["topics"]["format"]
        self.assertEqual(group["status"], "unresolved")
        self.assertEqual(group["evidence"][-1]["source"], "responses.jsonl:3")
