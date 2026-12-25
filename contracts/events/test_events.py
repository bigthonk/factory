"""Compatibility and stream tests using only synthetic inputs."""
import json
import subprocess
import sys
import unittest
from pathlib import Path

from contracts.events.events import MAX_INT, validate
from examples.replay.replay import SAMPLE, replay

HERE = Path(__file__).parent
FIXTURES = HERE / "fixtures"
START = dict(version=1, id="a", seq=1, issue="A", attempt="A:1",
             kind="started", event_ms=0)
REVIEW = dict(START, id="b", seq=2, kind="review", revision="A:r1")


def read(*rows, starter=False):
    return validate([json.dumps(row).encode() for row in rows], starter=starter)


def fixture(name):
    with (FIXTURES / name).open("rb") as stream:
        return validate(stream)


class StreamTests(unittest.TestCase):
    def test_redelivery_and_reordering_preserve_retry(self):
        rows = fixture("valid/retry.jsonl")
        self.assertEqual(fixture("valid/redelivery.jsonl"), rows)
        self.assertEqual([r["id"] for r in rows], ["s1", "e2", "s2", "e4", "e5"])
        self.assertEqual([r["attempt"] for r in rows], ["a1", "a1", "a2", "a2", "a2"])

    def test_invalid_streams(self):
        cases = {
            "duplicate": "line 3: conflicting event ID",
            "retry": "line 2: reused attempt ID",
            "reordered": "line 1: expected active attempt",
            "revision": "line 4: conflicting revision ID",
            "sequence": "line 2: conflicting sequence",
        }
        for name, message in cases.items():
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, message):
                fixture(f"invalid/{name}.jsonl")

    def test_landing_is_explicit_and_terminal(self):
        landed = dict(REVIEW, kind="landed")
        self.assertEqual(read(landed, START), [START, landed])
        for extra in (dict(REVIEW, id="c", seq=3),
                      dict(START, id="d", seq=4, attempt="A:2")):
            with self.assertRaisesRegex(ValueError, "already landed"):
                read(START, extra, landed)

    def test_distinct_revisions_in_one_attempt(self):
        later = dict(REVIEW, id="c", seq=3, revision="A:r2")
        self.assertEqual(read(START, REVIEW, later), [START, REVIEW, later])

    def test_attempt_and_clock_scope(self):
        other = dict(START, issue="B", id="d", seq=3)
        with self.assertRaisesRegex(ValueError, "reused attempt"):
            read(START, other)
        with self.assertRaisesRegex(ValueError, "active attempt"):
            read(START, dict(REVIEW, issue="B"))
        with self.assertRaisesRegex(ValueError, "event time"):
            read(dict(START, event_ms=1), REVIEW)
        with self.assertRaisesRegex(ValueError, "ingest_ms"):
            read(dict(START, event_ms=1, ingest_ms=0))
        self.assertEqual(len(read(dict(START, event_ms=1), dict(other, attempt="B:1"))), 2)


class CompatibilityTests(unittest.TestCase):
    def test_additive_metadata_preserved_and_compared(self):
        extended = dict(START, x_source="simulation", ingest_ms=10)
        reordered = dict(reversed(list(extended.items())))
        self.assertEqual(read(extended, reordered), [extended])
        for changed in (dict(extended, x_source="other"), dict(extended, ingest_ms=11)):
            with self.assertRaisesRegex(ValueError, "conflicting event ID"):
                read(extended, changed)

    def test_unsupported_versions_and_malformed_duplicates(self):
        for key, values in {
            "version": [0, 2, "1", True, 1.0],
            "seq": [0, 1.0, True, MAX_INT + 1],
            "event_ms": [False, 0.0, -1, "0"],
            "ingest_ms": [None, -1, False],
            "id": [None, " ", 1], "attempt": [""], "issue": ["a b"],
            "kind": ["merged", []], "revision": ["r1", None],
            "extra": ["unknown"], "x_code": [False, None],
        }.items():
            for value in values:
                with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                    read(dict(START, **{key: value}))
                with self.subTest(duplicate=key, value=value), self.assertRaises(ValueError):
                    read(START, dict(START, **{key: value}))

    def test_required_fields(self):
        for key in REVIEW:
            with self.subTest(key=key), self.assertRaises(ValueError):
                read(START, {k: v for k, v in REVIEW.items() if k != key})

    def test_strict_json_lines(self):
        duplicate = b'{"id":"a",' + json.dumps(START).encode()[1:]
        for raw in (b"\n", b"[]", b"{", b"\xff", duplicate):
            with self.subTest(raw=raw), self.assertRaisesRegex(ValueError, "line 1"):
                validate([raw])
        with self.assertRaisesRegex(ValueError, "empty stream"):
            validate([])

    def test_cli_rejects_whole_invalid_stream(self):
        result = subprocess.run(
            [sys.executable, HERE / "events.py", FIXTURES / "invalid/reordered.jsonl"],
            capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")
        self.assertIn("line 1: expected active attempt", result.stderr)


class MigrationTests(unittest.TestCase):
    def test_starter_round_trip_and_outcomes(self):
        original = list(map(json.loads, SAMPLE.read_bytes().splitlines()))
        result = subprocess.check_output([sys.executable, HERE / "events.py", "--migrate", SAMPLE])
        migrated = validate(result.splitlines())
        self.assertEqual(migrated[0], START)
        for seq, row in enumerate(migrated, 1):
            self.assertEqual(row["seq"], seq)
            self.assertEqual(row["event_ms"], original[seq - 1]["minute"] * 60_000)
            self.assertEqual(row["attempt"], row["issue"] + ":1")
            if row["kind"] != "started":
                self.assertEqual(row["revision"], row["issue"] + ":r1")
            self.assertNotIn("ingest_ms", row)
        restored = [dict(id=r["id"], issue=r["issue"], kind=r["kind"],
                         minute=r["event_ms"] // 60_000) for r in migrated]
        self.assertEqual(restored, original)
        for limit, expected in ((5, "awaiting adjudication"), (6, "in review")):
            outcomes = replay(restored, limit)
            self.assertEqual(outcomes["A"]["state"], "landed")
            self.assertEqual(outcomes["A"]["elapsed"], 6)
            self.assertEqual(outcomes["B"]["reviews"], 5)
            self.assertEqual(outcomes["B"]["state"], expected)

    def test_starter_ties_duplicates_and_invalid_input(self):
        start = dict(id="a", issue="A", minute=0, kind="started")
        review = dict(start, id="b", kind="review")
        self.assertEqual(read(start, start, review, start, starter=True), [START, REVIEW])
        for rows in ([review], [start, dict(start, id="c")], [start, dict(start, minute=1)],
                     [dict(start, minute=1), review], [dict(start, minute=False)],
                     [dict(start, minute=MAX_INT)], [dict(start, extra="lossy")]):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                read(*rows, starter=True)
