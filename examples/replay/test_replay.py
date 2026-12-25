import json
import unittest
from replay import SAMPLE, replay


class ReplayTests(unittest.TestCase):
    def setUp(self):
        self.events = list(map(json.loads, SAMPLE.read_text().splitlines()))

    def test_outcomes(self):
        rows = replay(self.events)
        self.assertEqual(rows["A"]["elapsed"], 6)
        self.assertEqual(rows["B"]["state"], "awaiting adjudication")
        self.assertEqual(replay(self.events, 6)["B"]["state"], "in review")

    def test_checks_do_not_land(self):
        self.assertEqual(replay(self.events[:4])["A"]["state"], "working")

    def test_retries(self):
        self.assertEqual(replay(self.events * 2), replay(self.events))
        with self.assertRaises(ValueError):
            replay(self.events + [dict(self.events[0], minute=99)])

    def test_missing_start(self):
        with self.assertRaises(ValueError):
            replay(self.events[1:])
