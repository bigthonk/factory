import json
import unittest
from datetime import datetime, timedelta, timezone

from quota import assess
from usage import FIXTURES, read_rows

NOW = datetime(2026, 2, 3, 12)


class QuotaTests(unittest.TestCase):
    good = dict(provider="gemini", pool="pool-a", funding="allowance", units="percent",
                source="invented-status-page", observed_at="2026-02-03T11:50:00Z",
                remaining="25.50", resets_at="2026-02-03T13:00:00Z")

    def check(self, status, usable, reasons=(), **changes):
        found = assess(dict(self.good, **changes), NOW)
        self.assertEqual((found["status"], found["usable"], found["reasons"]),
                         (status, usable, list(reasons)))
        return found

    def test_fixtures(self):
        found = {row["pool"]: (row["status"], row["usable"])
                 for row in (assess(row, NOW) for row in read_rows(FIXTURES / "quota.jsonl"))}
        self.assertEqual(found, {
            "gemini-included": ("available", "40"), "gemini-overage": ("exhausted", "0"),
            "claude-included": ("unknown", None), "codex-included": ("unknown", None),
            "grok-prepaid": ("unknown", None)})

    def test_genuine_zero_is_not_missing(self):
        self.check("available", "25.5")
        self.check("exhausted", "0", remaining="0")
        self.check("exhausted", "0", remaining="0.00")
        self.check("unknown", None, ["missing remaining"], remaining=None)

    def test_missing_fields(self):
        for name in ("pool", "funding", "units", "source", "observed_at", "remaining"):
            with self.subTest(name):
                self.check("unknown", None, [f"missing {name}"], **{name: None})
                row = dict(self.good)
                del row[name]
                self.assertEqual(assess(row, NOW)["reasons"], [f"missing {name}"])
        self.assertIsNone(self.check("available", "25.5", resets_at=None)["resets_at"])

    def test_stale(self):
        self.check("available", "25.5", observed_at="2026-02-03T11:45:00Z")
        old = self.check("unknown", None, ["stale"], observed_at="2026-02-03T11:44:59Z")
        self.assertEqual(old["remaining"], "25.5")  # kept as history, not as capacity
        self.check("unknown", None, ["stale"], observed_at="2026-02-03T11:44:59Z", remaining="0")
        self.check("unknown", None, ["observed in the future"],
                   observed_at="2026-02-03T12:00:01Z")
        self.assertEqual(assess(self.good, NOW, timedelta(minutes=5))["reasons"], ["stale"])

    def test_reset_is_not_a_refill(self):
        for remaining in ("0", "25.5"):
            self.check("unknown", None, ["reset time passed"], remaining=remaining,
                       resets_at="2026-02-03T12:00:00Z")

    def test_clock_with_a_time_zone(self):
        zone = timezone(timedelta(hours=-7))
        for now in (NOW.replace(tzinfo=timezone.utc), datetime(2026, 2, 3, 5, tzinfo=zone)):
            self.assertEqual(assess(self.good, now), assess(self.good, NOW))

    def test_token_counts_say_nothing_about_quota(self):
        found = assess(dict(provider="gemini", tokens=dict(output=5), limit="100"), NOW)
        self.assertEqual((found["status"], found["remaining"]), ("unknown", None))

    def test_private_and_malformed_values(self):
        found = assess(dict(self.good, account="CANARY", email="CANARY"), NOW)
        self.assertNotIn("CANARY", json.dumps(found))
        self.assertEqual(set(found), {"schema", *self.good, "status", "usable", "reasons"})
        for name, value in (("provider", "other"), ("provider", None), ("remaining", "-1"),
                            ("remaining", 0), ("remaining", "101"), ("remaining", "NaN"),
                            ("pool", "person@example.invalid"), ("pool", "/example/path"),
                            ("funding", "free"), ("observed_at", "yesterday")):
            with self.subTest(name=name, value=value), self.assertRaises(ValueError) as caught:
                assess(dict(self.good, **{name: value}), NOW)
            self.assertNotIn(str(value), str(caught.exception).replace("None", ""))
        with self.assertRaises(ValueError):
            assess(self.good, NOW, timedelta(0))


if __name__ == "__main__":
    unittest.main()
