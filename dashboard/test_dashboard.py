import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from html.parser import HTMLParser
from pathlib import Path
from unittest import mock

import build
from model import build_view

REPLAY = Path(__file__).resolve().parent.parent / "examples" / "replay"
VOID = {"meta", "link", "img", "br", "hr", "input"}


def stream(*events):
    """Encode (minute, issue, kind) tuples as JSON Lines with generated ids."""
    return b"\n".join(json.dumps(dict(id=f"e{number}", minute=minute, issue=issue, kind=kind)
                                 ).encode() for number, (minute, issue, kind) in enumerate(events))


def scenario(page):
    row = next(row for row in json.loads((build.FIXTURES / "scenarios.json").read_text())
               if row["page"] == page)
    return build_view((build.FIXTURES / row["events"]).read_bytes(), as_of=row["as_of"],
                      expected=row["expected"])


def names(view, lane):
    return [issue["name"] for issue in view["lanes"][lane]]


def find(view, name):
    return next(issue for rows in view["lanes"].values() for issue in rows
                if issue["name"] == name)


def status(issue, evidence):
    return next(state for name, state, _ in issue["evidence"] if name == evidence)


class Page(HTMLParser):
    """Collect the parts of a page these tests inspect, and check that tags nest."""

    def __init__(self, text):
        super().__init__()
        self.tags, self.open, self.text = [], [], []
        self.feed(text)
        self.close()
        assert not self.open, self.open

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))
        if tag not in VOID:
            self.open.append(tag)

    def handle_endtag(self, tag):
        assert self.open.pop() == tag, tag

    def handle_data(self, data):
        self.text.append(data)

    def all(self, name):
        return [attrs for tag, attrs in self.tags if tag == name]


def page_for(view):
    return build.render(view, "Test", "About", "Source")


class LaneTests(unittest.TestCase):
    def test_mixed_example_fills_every_lane(self):
        view = scenario("index")
        self.assertEqual(names(view, "adjudication"), ["B"])
        self.assertEqual(names(view, "deferred"), ["E", "F"])
        self.assertEqual(names(view, "active"), ["D", "C"])
        self.assertEqual(names(view, "completed"), ["A"])
        self.assertEqual(names(view, "unseen"), [])
        self.assertEqual(find(view, "B")["wait"], 12)
        self.assertEqual((view["age"], view["freshness"]), (6, "current"))
        self.assertEqual((view["seen"], view["expected"]), (6, 6))
        self.assertTrue(all(not issue["flags"] for rows in view["lanes"].values()
                            for issue in rows))

    def test_agrees_with_the_starter_replay(self):
        sys.path.insert(0, str(REPLAY))
        self.addCleanup(sys.path.remove, str(REPLAY))
        from replay import replay
        data = (REPLAY / "events.jsonl").read_bytes()
        lanes = {"landed": "completed", "awaiting adjudication": "adjudication",
                 "in review": "active", "working": "active"}
        for limit in (1, 5, 6):
            view = build_view(data, limit=limit)
            for name, row in replay(map(json.loads, data.splitlines()), limit).items():
                issue = find(view, name)
                self.assertEqual(issue["lane"], lanes[row["state"]])
                self.assertEqual(issue["reviews"], row["reviews"])
                self.assertEqual(issue["elapsed"], row.get("elapsed"))

    def test_wait_starts_when_the_limit_is_reached(self):
        data = stream((0, "A", "started"), (2, "A", "review"), (5, "A", "review"),
                      (9, "A", "review"))
        self.assertEqual(find(build_view(data, limit=2, as_of=10), "A")["wait"], 5)

    def test_a_start_ends_a_deferral(self):
        events = [(0, "A", "deferred"), (4, "A", "deferred")]
        issue = find(build_view(stream(*events), as_of=10), "A")
        self.assertEqual((issue["lane"], issue["wait"]), ("deferred", 10))
        issue = find(build_view(stream(*events, (6, "A", "started")), as_of=10), "A")
        self.assertEqual((issue["lane"], issue["notes"]), ("active", []))

    def test_deferral_does_not_hide_a_pending_decision(self):
        data = stream((0, "A", "started"), (1, "A", "review"), (2, "A", "deferred"))
        issue = find(build_view(data, limit=1), "A")
        self.assertEqual(issue["lane"], "adjudication")
        self.assertIn("Also deferred", issue["notes"][0])

    def test_a_deferral_after_landing_keeps_its_reason(self):
        event = dict(id="x", minute=2, issue="A", kind="deferred", reason="Waits for B")
        data = stream((0, "A", "started"), (1, "A", "landed"))
        view = build_view(data + b"\n" + json.dumps(event).encode())
        self.assertEqual(names(view, "completed"), ["A"])
        self.assertIn("Reason: Waits for B. Does not change the state", page_for(view))

    def test_every_deferral_reason_stays_in_the_history(self):
        events = [dict(id="a", minute=0, issue="A", kind="deferred", reason="First wait"),
                  dict(id="b", minute=1, issue="A", kind="deferred", reason="Second wait"),
                  dict(id="c", minute=2, issue="A", kind="started"),
                  dict(id="d", minute=3, issue="A", kind="review"),
                  dict(id="e", minute=4, issue="A", kind="deferred", reason="Third wait")]
        view = build_view(b"\n".join(json.dumps(event).encode() for event in events), limit=1)
        self.assertEqual(names(view, "adjudication"), ["A"])
        for reason in ("First wait", "Second wait", "Third wait"):
            self.assertIn(f"Reason: {reason}", page_for(view))

    def test_events_after_landing_do_not_reopen(self):
        data = stream((0, "A", "started"), (1, "A", "landed"), (2, "A", "review"))
        issue = find(build_view(data, limit=1), "A")
        self.assertEqual((issue["lane"], issue["reviews"]), ("completed", 0))
        self.assertIn("Does not change the state", issue["events"][-1]["notes"][0])


    def test_a_reason_is_shown_or_reported_as_unreadable(self):
        for reason, shown in (("Waits for Y\nthen\tretries", "Waits for Y then retries"),
                              ("bad\x00", "recorded, but not readable text"),
                              (["Y"], "recorded, but not readable text"),
                              ("\ud800", "recorded, but not readable text"),
                              (None, "none recorded")):
            with self.subTest(reason=reason):
                event = dict(id="x", minute=4, issue="X", kind="deferred", reason=reason)
                view = build_view(json.dumps(event).encode())
                self.assertEqual(find(view, "X")["reason"], shown)
                self.assertEqual(find(view, "X")["events"][0]["notes"], [f"Reason: {shown}"])


class EvidenceTests(unittest.TestCase):
    def test_empty(self):
        view = scenario("empty")
        self.assertEqual((view["lines"], view["freshness"], view["age"]), (0, "no events", None))
        self.assertEqual((view["seen"], view["expected"]), (0, 2))
        self.assertEqual(names(view, "unseen"), ["A", "B"])
        self.assertIn("no usable events", page_for(view))

    def test_stale(self):
        view = scenario("stale")
        self.assertEqual((view["age"], view["freshness"]), (83, "stale"))
        self.assertEqual(status(find(view, "B"), "Passing checks"), "delayed")
        self.assertEqual(find(view, "C")["flags"], [])

    def test_stale_only_past_the_threshold(self):
        data = stream((0, "A", "started"))
        for as_of, freshness, evidence in ((15, "current", "waiting"), (16, "stale", "delayed")):
            view = build_view(data, as_of=as_of)
            self.assertEqual(view["freshness"], freshness)
            self.assertEqual(status(find(view, "A"), "Passing checks"), evidence)

    def test_partial(self):
        view = scenario("partial")
        self.assertEqual((view["seen"], view["expected"]), (3, 5))
        self.assertEqual((view["lines"], view["used"]), (8, 6))
        self.assertEqual([row["line"] for row in view["set_aside"]], [6, 8])
        self.assertEqual(status(find(view, "A"), "Start"), "missing")
        self.assertEqual(status(find(view, "B"), "Passing checks"), "delayed")
        self.assertEqual(status(find(view, "C"), "Passing checks"), "missing")
        self.assertEqual(status(find(view, "C"), "Review"), "missing")
        self.assertEqual(names(view, "unseen"), ["D", "E"])
        self.assertEqual(find(view, "D")["flags"], ["missing", "set aside"])

    def test_duplicate(self):
        view = scenario("duplicate")
        self.assertEqual((view["lines"], view["used"], view["repeats"]), (11, 7, 3))
        self.assertEqual(find(view, "A")["reviews"], 1)
        self.assertEqual(find(view, "A")["events"][2]["repeated_on"], [6, 11])
        issue = find(view, "B")
        self.assertEqual(issue["lane"], "active")
        self.assertEqual([event["minute"] for event in issue["events"]], [1, 5, 9])
        self.assertEqual(issue["flags"], ["late", "set aside"])
        self.assertIn("reuses the id of line 8", issue["set_aside"][0]["reason"])

    def test_repeating_a_whole_file_changes_nothing_but_the_count(self):
        data = (build.FIXTURES / "mixed.jsonl").read_bytes()
        once, twice = build_view(data, as_of=30), build_view(data + data, as_of=30)
        self.assertEqual(twice["repeats"], once["used"])
        for lane in once["lanes"]:
            self.assertEqual(names(once, lane), names(twice, lane))

    def test_an_id_conflict_marks_both_issues(self):
        data = (b'{"id":"x","minute":0,"issue":"A","kind":"started"}\n'
                b'{"id":"x","minute":0,"issue":"B","kind":"started"}')
        view = build_view(data)
        self.assertEqual(find(view, "A")["flags"], ["unknown", "set aside"])
        self.assertEqual(find(view, "B")["lane"], "unseen")

    def test_a_late_start_leaves_elapsed_time_unknown(self):
        data = stream((1, "A", "passed"), (2, "A", "started"), (5, "A", "landed"))
        issue = find(build_view(data), "A")
        self.assertIsNone(issue["elapsed"])
        self.assertEqual(status(issue, "Start"), "missing")

    def test_unknown_clock_and_coverage_stay_unknown(self):
        view = build_view(stream((9, "A", "started")))
        self.assertEqual((view["freshness"], view["seen"]), ("no clock", None))
        self.assertEqual(find(view, "A")["flags"], ["unknown"])
        view = build_view(stream((9, "A", "started")), as_of=3)
        self.assertEqual((view["freshness"], view["age"]), ("clock behind", None))
        self.assertIsNone(find(view, "A")["wait"])

    def test_unexpected_issues_do_not_raise_coverage(self):
        view = build_view(stream((0, "A", "started")), expected=["B", "B"])
        self.assertEqual((view["seen"], view["expected"]), (0, 1))
        self.assertIn("Not on the expected list", find(view, "A")["notes"][0])

    def test_bad_records_are_set_aside(self):
        good = dict(id="x", minute=0, issue="A", kind="started")
        bad = [b"[]", b"null", b"\xff", b"{", b"[" * 100000, b'{"id":"a","id":"b"}',
               b'{"id":"a","minute":NaN}']
        bad += [json.dumps(dict(good, **change)).encode() for change in (
            dict(id=1), dict(id=" "), dict(id="x "), dict(issue=" A"), dict(issue="A  B"),
            dict(issue=None), dict(issue="\ud800"),
            dict(issue="A\u202e"), dict(minute=True), dict(minute=1.0), dict(minute=-1),
            dict(minute="1"), dict(kind=[]), dict(kind="merged"))]
        for raw in bad:
            with self.subTest(raw=raw[:60]):
                view = build_view(raw)
                self.assertEqual((view["used"], len(view["set_aside"])), (0, 1))
                text = page_for(view)
                text.encode("utf-8")
                Page(text)

    def test_a_repeated_field_is_named_as_the_problem(self):
        view = build_view(b'{"id":"x","id":"y","minute":0,"issue":"A","kind":"started"}')
        self.assertEqual(view["used"], 0)
        self.assertEqual(view["set_aside"][0]["reason"], "names the same field twice")

    def test_an_unusable_record_does_not_claim_its_id(self):
        view = build_view(b'{"id":"x","minute":1,"issue":"A","kind":"paused"}\n'
                          b'{"id":"x","minute":2,"issue":"B","kind":"started"}')
        self.assertEqual((names(view, "active"), names(view, "unseen")), (["B"], ["A"]))
        self.assertEqual([row["line"] for row in view["set_aside"]], [1])

    def test_blank_lines_and_windows_line_ends_are_fine(self):
        data = stream((0, "A", "started"), (1, "A", "passed")).replace(b"\n", b"\r\n\r\n")
        view = build_view(data)
        self.assertEqual((view["lines"], view["used"], view["set_aside"]), (2, 2, []))


class PageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        cls.paths = build.build_examples(Path(folder.name))
        cls.html = {path.stem: path.read_text(encoding="utf-8") for path in cls.paths}
        cls.pages = {name: Page(text) for name, text in cls.html.items()}

    def test_all_examples_are_built_and_linked(self):
        self.assertEqual(set(self.pages), {"index", "empty", "stale", "partial", "duplicate"})
        for name, page in self.pages.items():
            links = [link for link in page.all("a") if not link["href"].startswith("#")]
            self.assertEqual({link["href"] for link in links},
                             {f"{other}.html" for other in self.pages})
            self.assertEqual([link["href"] for link in links if link.get("aria-current")],
                             [f"{name}.html"])

    def test_nothing_is_loaded_or_run(self):
        for name, page in self.pages.items():
            tags = {tag for tag, _ in page.tags}
            self.assertFalse(tags & {"script", "img", "link", "iframe", "object", "embed", "form",
                                     "video", "audio", "svg", "base"})
            for word in ("http:", "https:", "url(", "@import", "src="):
                self.assertNotIn(word, self.html[name])
            self.assertIn("default-src 'none'", page.all("meta")[1]["content"])

    def test_keyboard_order_and_targets(self):
        for page in self.pages.values():
            ids = [attrs["id"] for _, attrs in page.tags if "id" in attrs]
            self.assertEqual(len(ids), len(set(ids)))
            focusable = {attrs["id"] for tag, attrs in page.tags if "id" in attrs
                         and (tag == "summary" or attrs.get("tabindex") == "-1")}
            local = [link["href"][1:] for link in page.all("a") if link["href"][0] == "#"]
            self.assertEqual(local[0], "main")
            self.assertLessEqual(set(local), focusable)
            # Only native controls are in the tab order, and it follows the page.
            self.assertEqual({attrs["tabindex"] for _, attrs in page.tags if "tabindex" in attrs},
                             {"-1"})
            self.assertEqual(len(page.all("details")), len(page.all("summary")))

    def test_headings_do_not_skip_levels(self):
        for page in self.pages.values():
            levels = [int(tag[1]) for tag, _ in page.tags if tag in ("h1", "h2", "h3", "h4")]
            self.assertEqual(levels[:2], [1, 2])
            self.assertTrue(all(after <= before + 1 for before, after in zip(levels, levels[1:])))

    def test_every_issue_has_a_drill_down(self):
        for name, page in self.pages.items():
            view = scenario(name)
            self.assertEqual(len(page.all("details")), sum(map(len, view["lanes"].values())))
        self.assertIn("Events for issue B, in minute order", self.html["duplicate"])
        self.assertIn("Repeated on lines 6, 11 and counted once", self.html["duplicate"])
        self.assertIn("Waits for D", self.html["index"])

    def test_event_text_is_escaped(self):
        name = '<img src=x onerror="alert(1)">'
        event = dict(id=name, minute=0, issue=name, kind="deferred", reason=name)
        page = Page(page_for(build_view(json.dumps(event).encode(), expected=[name])))
        self.assertEqual(page.all("img"), [])
        self.assertIn(name, page.text)


class CommandTests(unittest.TestCase):
    def run_main(self, *args):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return build.main(list(map(str, args)))

    def test_a_supplied_file(self):
        with tempfile.TemporaryDirectory() as folder:
            self.run_main("--events", REPLAY / "events.jsonl", "--as-of", 15, "--expected", "A",
                          "B", "C", "--out", folder)
            self.assertEqual([path.name for path in Path(folder).iterdir()], ["view.html"])
            text = "".join(Page((Path(folder) / "view.html").read_text(encoding="utf-8")).text)
            self.assertIn("2 of 3", text)
            self.assertIn("issue B, waiting 2 min", text)
            self.assertNotIn("Synthetic", text)

    def test_the_event_file_is_never_replaced(self):
        data = (REPLAY / "events.jsonl").read_bytes()
        for link in (False, True):
            with self.subTest(link=link), tempfile.TemporaryDirectory() as folder:
                page = Path(folder) / "view.html"
                events = Path(folder) / "events.jsonl" if link else page
                events.write_bytes(data)
                if link:
                    page.symlink_to(events)
                with self.assertRaises(SystemExit):
                    self.run_main("--events", events, "--out", folder)
                self.assertEqual(events.read_bytes(), data)

    def test_a_link_at_a_page_is_replaced_not_followed(self):
        for link in (os.symlink, os.link):
            with self.subTest(link=link.__name__), tempfile.TemporaryDirectory() as folder:
                target = Path(folder) / "events.jsonl"
                target.write_text("keep")
                out = Path(folder) / "out"
                out.mkdir()
                link(target, out / "index.html")
                build.build_examples(out)
                self.assertEqual(target.read_text(), "keep")
                self.assertIn("Mixed work", (out / "index.html").read_text(encoding="utf-8"))

    def test_a_link_that_appears_during_the_build_is_safe(self):
        with tempfile.TemporaryDirectory() as folder:
            target, page = Path(folder) / "events.jsonl", Path(folder) / "view.html"
            target.write_text("keep")
            replace = os.replace

            def link_then_replace(source, destination):
                page.symlink_to(target)
                replace(source, destination)

            with mock.patch("build.os.replace", link_then_replace):
                build.write_page(page, "new")
            self.assertEqual((target.read_text(), page.read_text()), ("keep", "new"))
            self.assertEqual(len(list(Path(folder).iterdir())), 2)

    def test_bad_options(self):
        events = REPLAY / "events.jsonl"
        for args in (["--as-of", 1], ["--events", "missing.jsonl"], ["--events", events, "--limit",
                     0], ["--events", events, "--as-of", -1]):
            with self.subTest(args=args), self.assertRaises(SystemExit):
                self.run_main(*args)


if __name__ == "__main__":
    unittest.main()
