"""Synthetic observations and disposable worker homes only."""
import json
import os
import tempfile
import unittest
from html.parser import HTMLParser
from pathlib import Path
from unittest.mock import patch

from dashboard.operations import build, report
from dispatcher import plan
from metrics.usage import quota, usage
from review import route
from workers.leases import LEASE_MINUTES, MAX_RETRIES, Leases


def queue(size=0):
    tasks = [dict(issue=f"task-{n}", reads=[], writes=[], estimate=1, priority=1,
                  requires=[] if n < 4 else ["missing"]) for n in range(size)]
    return dict(capacity=8, budget_remaining=None, claims=[], tasks=tasks, completed=[])


class Markup(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links, self.targets, self.tags = [], [], []

    def handle_starttag(self, tag, attrs):
        self.tags.append(tag)
        attrs = dict(attrs)
        if tag == "a":
            self.links.append(attrs["href"])
        if attrs.get("tabindex") == "-1":
            self.targets.append("#" + attrs["id"])


class Operations(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.folder = Path(home.name)
        env = patch.dict(os.environ, HOME=home.name)
        env.start()
        self.addCleanup(env.stop)
        self.project = dict(dispatcher="queue.json", reviews="reviews.json")
        self.settings = dict(as_of=30, minute_zero="2026-02-03T11:30:00Z",
                             projects={"Store": self.project})
        self.write("reviews.json", route.route([]))
        self.write("queue.json", queue())

    def write(self, name, data):
        path = self.folder / name
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def view(self):
        return report.build(self.write("settings.json", self.settings))

    def store(self):
        return self.view()["projects"]["Store"]

    def counts(self, project):
        rows = [item for lane in project["lanes"].values() for item in lane]
        self.assertEqual(project["total"], len(rows))
        self.assertEqual(project["total"], len({item.issue for item in rows}))
        return [len(project["lanes"][lane]) for lane in report.LANES]

    def test_empty_snapshot_is_evidence(self):
        store = self.store()
        self.assertEqual(self.counts(store), [0, 0, 0, 0])
        self.assertEqual(store["unknown"], set())
        self.assertIn("empty queue", store["notes"]["dispatcher"])
        self.assertIn("freshness unknown", store["notes"]["dispatcher"])

    def test_absent_blank_invalid_are_unknown(self):
        self.project.update(dispatcher="missing", reviews=None)
        self.assertEqual(self.store()["unknown"], set(report.LANES))
        self.assertIn("Missing source", self.store()["notes"]["dispatcher"])
        for content, expected in [(b"", "Empty feed"), (b"  ", "Empty feed"),
                                  (b'{"a":1,"a":2}', "invalid"), (b"[]", "invalid")]:
            (self.folder / "missing").write_bytes(content)
            self.assertIn(expected, self.store()["notes"]["dispatcher"])
            self.assertIn("Runnable · Unknown", build.render(self.view()))

    def test_thirty_open_four_eligible(self):
        self.write("queue.json", queue(30))
        self.project["since"] = {"Runnable": {f"task-{i}": i for i in range(4)}}
        store = self.store()
        self.assertEqual(self.counts(store), [4, 0, 26, 0])
        self.assertEqual([item.age for item in store["lanes"]["Runnable"]], [30, 29, 28, 27])
        page = build.render(self.view())
        self.assertIn("Missing prerequisite", page)
        self.assertIn("Oldest 30 min", page)
        self.assertIn("30 distinct open issues", page)
        del self.project["since"]["Runnable"]["task-2"]
        self.assertNotIn("Oldest 30 min", build.render(self.view()))

    def test_full_and_missing_review(self):
        data = queue(3)
        data.update(capacity=1, claims=[dict(issue="task-0", reads=[], writes=[])])
        self.write("queue.json", data)
        del self.project["reviews"]
        store = self.store()
        self.assertEqual(self.counts(store), [0, 1, 2, 0])
        page = build.render(self.view())
        for text in ("1 of 1 slots claimed", "No slot left", "Awaiting review · Unknown",
                     "Runnable · 0"):
            self.assertIn(text, page)

    def test_existing_cli_exports(self):
        snapshot = json.loads(plan.SAMPLE.read_text())
        self.write("queue.json", plan.plan(snapshot))
        self.write("reviews.json", route.route(route.load(route.SAMPLE)))
        self.settings["quota"] = "quota.json"
        now = usage.instant({"now": "2026-02-03T12:00:00Z"}, "now")
        signals = usage.read_rows(quota.FIXTURES / "quota.jsonl")
        self.write("quota.json", [quota.assess(row, now) for row in signals])
        store = self.store()
        self.assertEqual(self.counts(store), [3, 0, 9, 4])
        self.assertIn("Claimed", store["unknown"])
        self.assertIn("adjudicate · 5 rounds · 1 unresolved", build.render(self.view()))
        self.assertTrue(any("unknown (stale)" in x for x in self.view()["capacity"]))

    def test_each_configured_ownership_source_must_be_complete(self):
        self.project["leases"] = "leases.sqlite"
        self.assertIn("Runnable · 0", build.render(self.view()))
        self.write("queue.json", queue(1))
        db = self.folder / "leases.sqlite"
        for content in (None, b"", b"truncated"):
            with self.subTest(content=content):
                if content is not None:
                    db.write_bytes(content)
                store = self.store()
                self.assertEqual(self.counts(store), [1, 0, 0, 0])
                self.assertIn("Runnable", store["unknown"])
                self.assertIn("Claimed · Unknown", build.render(self.view()))
        db.unlink()
        Leases(self.folder)
        self.assertEqual(self.store()["unknown"], set())

        snapshot = json.loads(plan.SAMPLE.read_text())
        self.write("queue.json", plan.plan(snapshot))
        self.assertEqual(self.store()["unknown"], {"Claimed"})
        self.assertIn("Claimed · Unknown", build.render(self.view()))
        self.write("queue.json", snapshot)
        self.assertEqual(self.store()["unknown"], set())
        self.assertEqual(self.store()["lanes"]["Claimed"][0].issue, "payments-api")
        self.project["dispatcher"] = "missing"
        self.assertIn("Claimed", self.store()["unknown"])

    def test_unreadable_review_can_change_observed_assignments(self):
        self.write("queue.json", queue(1))
        self.project["reviews"] = "missing"
        self.assertIn("Runnable", self.store()["unknown"])
        self.assertIn("Awaiting review · Unknown", build.render(self.view()))

    def test_provider_freshness_is_recomputed(self):
        self.settings["quota"] = "observations.json"
        row = dict(provider="claude", pool="sample", source="fixture", funding="allowance",
                   observed_at="2026-02-03T11:45:00Z", units="turns", remaining="2")
        self.write("observations.json", [row])
        self.assertIn("available", self.view()["capacity"][0])
        self.settings["as_of"] += 1
        self.assertIn("unknown (stale)", self.view()["capacity"][0])
        self.settings["as_of"] -= 2
        self.write("observations.json", [dict(row, remaining="0")])
        self.assertIn("exhausted", self.view()["capacity"][0])
        self.write("observations.json", [dict(row, funding="api")])
        self.assertIn("capacity unknown", self.view()["capacity"][0])
        self.write("observations.json", [row, dict(row, funding=None, pool="another")])
        readings = self.view()["capacity"]
        self.assertIn("available", readings[0])
        self.assertIn("capacity unknown (missing funding)", readings[1])

    def test_router_blank_lines_and_empty_feed(self):
        self.project["reviews"] = "events.jsonl"
        path = self.folder / "events.jsonl"
        path.write_bytes(b"\n \n" + route.SAMPLE.read_bytes() + b"\n\n")
        self.assertEqual(self.counts(self.store()), [0, 0, 0, 4])
        path.write_bytes(b"\n \n")
        self.assertIn("Empty feed", self.store()["notes"]["reviews"])
        self.assertIn("Awaiting review", self.store()["unknown"])

    def test_worker_copy_expiry_retries_and_precedence(self):
        db = self.folder / "leases.sqlite"
        worker = Leases(self.folder)
        worker.advance(25)
        worker.claim("task-0")
        worker.claim("old")
        worker.advance(5)
        current = worker.claim("task-0")
        worker.claim("extra")
        worker.cancel(worker.claim("cancelled").attempt_id)
        worker.complete(worker.claim("finished").attempt_id)
        self.project["leases"] = db.name
        self.write("queue.json", queue(2))
        before = db.read_bytes()
        self.assertEqual(self.counts(self.store()), [1, 2, 0, 0])
        self.assertEqual(before, db.read_bytes())
        page = build.render(self.view())
        self.assertNotIn(current.attempt_id, page)
        self.assertIn("expires at minute 35", page)
        self.settings["as_of"] = 35
        store = self.store()
        self.assertEqual(self.counts(store), [1, 0, 2, 0])
        self.assertEqual(store["unknown"], {"Claimed", "Runnable"})
        self.assertEqual([row.issue for row in store["lanes"]["Blocked"]], ["extra", "task-0"])
        page = build.render(self.view())
        for text in ("deadlines passed", "Ownership unknown", "Claimed · Unknown", "partial data"):
            self.assertIn(text, page)

        snapshot = queue(2)
        snapshot["claims"] = [dict(issue="task-0", reads=[], writes=[])]
        self.write("queue.json", snapshot)
        self.assertEqual(self.counts(self.store()), [1, 1, 1, 0])
        worker.advance(5)
        self.assertEqual(self.counts(self.store()), [1, 1, 0, 0])
        self.assertEqual(self.store()["unknown"], set())

    def test_review_overrides_lease_and_queue_once(self):
        self.write("queue.json", queue(3))
        worker = Leases(self.folder)
        worker.advance(30)
        worker.claim("task-0")
        self.project["leases"] = "leases.sqlite"
        events = [dict(id=str(i), issue=f"task-{i}", kind="started", author="sample",
                       minute=1, revision="v1") for i in range(3)]
        events.extend([dict(id="4", issue="task-1", kind="failed", revision="v1", minute=2),
                       dict(id="5", issue="task-2", kind="landed", minute=3)])
        self.write("reviews.json", route.route(events))
        store = self.store()
        self.assertEqual(self.counts(store), [0, 0, 2, 1])
        self.assertEqual(len(store["lanes"]["Awaiting review"][0].reasons), 3)
        self.assertIn("None counted here", build.render(self.view()))
        self.assertIn("Landing conflicts", build.render(self.view()))
        self.write("queue.json", queue())
        self.assertEqual(self.counts(self.store()), [0, 0, 1, 1])

    def test_latest_worker_attempt_can_veto_a_preview(self):
        worker = Leases(self.folder)
        self.project["leases"] = "leases.sqlite"
        worker.complete(worker.claim("task-0").attempt_id)
        worker.cancel(worker.claim("task-1").attempt_id)
        worker.claim("task-3")
        for _ in range(MAX_RETRIES + 1):
            worker.claim("task-2")
            worker.advance(LEASE_MINUTES)
        self.assertEqual(self.counts(self.store()), [0, 0, 0, 0])
        snapshot = queue(4)
        self.write("queue.json", snapshot)
        store = self.store()
        self.assertEqual(self.counts(store), [1, 0, 3, 0])
        self.assertEqual(store["lanes"]["Runnable"][0].issue, "task-3")
        page = build.render(self.view())
        for text in ("attempt completed", "attempt cancelled", "no retries left"):
            self.assertIn(text, page)
        for n in range(3):
            self.assertIsNone(worker.claim(f"task-{n}"))

        snapshot["claims"] = [dict(issue="task-0", reads=[], writes=[])]
        self.write("queue.json", snapshot)
        self.write("reviews.json", route.route([dict(id="e", issue="task-1", kind="started",
                                                     minute=1, author="sample", revision="r")]))
        self.assertEqual(self.counts(self.store()), [1, 1, 1, 1])
        self.assertIsNotNone(worker.claim("task-3"))

    def test_untrusted_values_and_raw_text(self):
        name = '<img alt="x">&'
        self.settings["projects"] = {name: self.project}
        data = plan.plan(queue(5))
        data["assigned"][0].update(issue=name, body="TASK BODY")
        data["deferred"][0]["reasons"][0]["message"] = "PRIVATE PATH"
        self.write("queue.json", data)
        self.write("reviews.json", route.route(route.load(route.SAMPLE)))
        page = build.render(self.view())
        self.assertIn("&lt;img alt=&quot;x&quot;&gt;&amp;", page)
        for hidden in ("<img", "TASK BODY", "PRIVATE PATH", "reviewer-1", "An empty table crashes",
                       "table --rows", "reviews.json", str(self.folder)):
            self.assertNotIn(hidden, page)

    def test_demo_links_and_controls(self):
        view = report.build(build.SETTINGS)
        self.assertEqual([self.counts(p) for p in view["projects"].values()],
                         [[3, 1, 9, 4], [0, 1, 1, 0]])
        page = build.render(view)
        self.assertIn("fresh · 2 min old", page)
        self.assertIn("stale · 18 min old", page)
        self.assertIn("default-src 'none'", page)
        parser = Markup()
        parser.feed(page)
        self.assertEqual(parser.links[0], "#main")
        self.assertEqual(set(parser.links), set(parser.targets))
        self.assertEqual(len(parser.targets), len(set(parser.targets)))
        self.assertEqual(parser.tags.count("summary"), 19)
        self.assertEqual(parser.tags.count("details"), 19)
        self.assertNotIn("script", parser.tags)
        self.assertIn(":focus-visible", page)

    def test_deterministic_private_output(self):
        args = ["--out", str(self.folder)]
        build.main(args)
        output = self.folder / "index.html"
        self.assertEqual(output.read_text(encoding="utf-8"), build.render(report.build(build.SETTINGS)))
        if os.name == "posix":
            self.assertEqual(output.stat().st_mode & 0o077, 0)


if __name__ == "__main__":
    unittest.main()
