import contextlib
import copy
import io
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from integrations.github import reader
from integrations.github.reader import Interrupted, Response, references
from integrations.github.snapshot.__main__ import main
from integrations.github.snapshot.collect import Run, keywords, repository
from integrations.github.snapshot.github import QUERIES, Gh, NoAccess, parse
from integrations.github.snapshot.replay import Replay, load
from integrations.github.snapshot.view import build, counts
from scheduling.idle.planner import preview

HERE = Path(__file__).parent
ROOT = HERE.parents[2]
# Hundreds of small file replacements are slow on some disks, so use memory where the system has it.
SCRATCH = "/dev/shm" if os.access("/dev/shm", os.W_OK) else None
NOW = 1768910400  # 2026-01-20T12:00:00Z, the time in the sample.
WIDGETS, GADGETS = "example/widgets", "example/gadgets"


class SnapshotCase(unittest.TestCase):
    def setUp(self):
        # These tests lose a process, not power, so they skip the slow flush to disk.
        flush = mock.patch.object(reader.os, "fsync")
        flush.start()
        self.addCleanup(flush.stop)
        directory = tempfile.TemporaryDirectory(dir=SCRATCH)
        self.addCleanup(directory.cleanup)
        self.state = Path(directory.name) / "state"
        self.data, self.now = load(), NOW

    def read(self, transport=None, names=(WIDGETS, GADGETS), max_age=900, **options):
        """Read as a new process would: only the state directory carries over."""
        run = Run(transport or Replay(self.data), self.state, lambda: self.now, "replay", **options)
        return build(run.collect(names), self.now, max_age, "replay")

    def clean(self, data=None, **options):
        transport = Replay(data or self.data, **options)
        with tempfile.TemporaryDirectory(dir=SCRATCH) as directory:
            reports = Run(transport, directory, lambda: self.now, "replay").collect((WIDGETS, GADGETS))
        return build(reports, self.now, 900, "replay"), len(transport.requests)

    def row(self, kind, own, number):
        return next(row for row in self.data["repositories"][own][kind] if row["number"] == number)

    @staticmethod
    def find(snapshot, identity, kind="issues"):
        return next(row for row in snapshot[kind] if row["id"] == identity)

    @staticmethod
    def status(snapshot):
        return {(row["repository"], row["source"]): (row["status"], row["reason"]) for row in snapshot["coverage"]}


class CleanTests(SnapshotCase):
    def test_work_is_told_apart_from_open_issues(self):
        snapshot, _ = self.clean()
        self.assertEqual({row["id"]: row["work"] for row in snapshot["issues"]}, {
            "example/gadgets#1": "pull_open", "example/gadgets#2": "pull_open", "example/gadgets#3": "pull_open",
            "example/widgets#1": "closed", "example/widgets#2": "pull_open", "example/widgets#3": "pull_open",
            "example/widgets#4": "merged_issue_open", "example/widgets#5": "no_pull_seen",
            "example/widgets#6": "mentioned_by_open_pull", "example/widgets#7": "no_pull_seen",
            "example/widgets#8": "closed", "example/widgets#9": "closed"})

    def test_a_worker_is_never_judged(self):
        for snapshot in (self.clean()[0], self.read(max_requests=1)):
            self.assertEqual({row["worker"] for row in snapshot["issues"]}, {"unknown"})
            self.assertNotIn("idle", json.dumps(snapshot))

    def test_repeated_numbers_stay_apart(self):
        snapshot, _ = self.clean()
        first, second = self.find(snapshot, "example/gadgets#1"), self.find(snapshot, "example/widgets#1")
        self.assertEqual((first["state"], second["state"]), ("open", "closed"))
        self.assertEqual([link["pull"] for link in second["links"]], ["example/widgets#11"])
        identities = [row["id"] for row in snapshot["issues"] + snapshot["pulls"]]
        self.assertEqual(len(identities), len(set(identities)))

    def test_cross_repository_links(self):
        snapshot, _ = self.clean()
        link = self.find(snapshot, "example/gadgets#1")["links"][0]
        self.assertEqual((link["pull"], link["relation"], link["basis"]),
                         ("example/widgets#17", "closes", ["github", "keyword"]))
        # The other end is known from the link alone when its repository was not asked for.
        link = self.find(snapshot, "example/gadgets#2")["links"][0]
        self.assertEqual((link["pull"], link["state"]), ("example/site#7", "open"))
        alone = self.read(names=[GADGETS])
        self.assertEqual(self.find(alone, "example/gadgets#1")["work"], "pull_open")

    def test_declared_and_mentioned(self):
        snapshot, _ = self.clean()
        links = {link["pull"]: link for link in self.find(snapshot, "example/widgets#6")["links"]}
        self.assertEqual({link["relation"] for link in links.values()}, {"mentions"})
        self.assertEqual(self.find(snapshot, "example/gadgets#3")["links"][0]["basis"], ["keyword"])

    def test_a_keyword_for_a_pull_request_names_no_issue(self):
        self.row("pulls", WIDGETS, 12)["body"] = "Closes #2, closes #13, closes example/gadgets#4"
        pull = self.find(self.clean()[0], "example/widgets#12", "pulls")
        self.assertEqual([row["issue"] for row in pull["closes"]], ["example/widgets#2"])

    def test_a_link_shows_that_a_number_elsewhere_is_a_pull_request(self):
        self.row("pulls", WIDGETS, 12)["body"] += ". Closes example/site#7, closes example/site#8"
        pull = self.find(self.clean()[0], "example/widgets#12", "pulls")
        self.assertEqual([row["issue"] for row in pull["closes"]], ["example/site#8", "example/widgets#2"])

    def test_a_later_mention_does_not_undo_a_declared_link(self):
        issue = self.row("issues", WIDGETS, 2)
        issue["links"] = []
        issue["references"] = [{"pull": "example/site#7", "will_close": True}, {"pull": "example/site#7"}]
        self.data["repositories"][WIDGETS]["elsewhere"] = self.data["repositories"][GADGETS]["elsewhere"]
        links = self.find(self.clean()[0], "example/widgets#2")["links"]
        self.assertEqual({link["pull"]: link["relation"] for link in links},
                         {"example/site#7": "closes", "example/widgets#12": "closes"})

    def test_reviews_and_checks_belong_to_the_head(self):
        snapshot, _ = self.clean()
        pull = self.find(snapshot, "example/widgets#12", "pulls")
        self.assertEqual(pull["review"], {"decision": "changes_requested", "requested": 0, "approved": 1,
                                          "approved_older_revision": 1, "changes_requested": 1})
        self.assertEqual(pull["checks"], {"verdict": "failed", "failing": ["unit"]})
        self.assertEqual(self.find(snapshot, "example/widgets#13", "pulls")["checks"]["verdict"], "pending")
        self.assertEqual(self.find(snapshot, "example/widgets#14", "pulls")["checks"]["verdict"], "missing")
        self.row("pulls", WIDGETS, 17)["checks_for"] = "older"
        pull = self.find(self.clean()[0], "example/widgets#17", "pulls")
        self.assertEqual((pull["checks"]["verdict"], pull["unknown"]), ("unknown", ["checks"]))

    def test_close_evidence(self):
        snapshot, _ = self.clean()
        closes = {number: self.find(snapshot, "example/widgets#%d" % number)["last_close"] for number in (1, 5, 7, 8, 9)}
        self.assertEqual((closes[1]["by"], closes[1]["pulls"]), ("pull", ["example/widgets#11"]))
        self.assertEqual(closes[5]["by"], "pull")  # Reopened since, but the close is still evidence.
        self.assertIsNone(closes[7])
        self.assertIsNone(closes[8]["by"])
        self.assertEqual((closes[9]["commit"], closes[9]["pulls"]), ("merge-16", ["example/widgets#16"]))
        self.row("issues", WIDGETS, 9)["last_close"]["closer"]["pulls"].append("example/widgets#11")
        issue = self.find(self.clean()[0], "example/widgets#9")
        self.assertEqual({link["relation"] for link in issue["links"]}, {"mentions"})

    def test_a_commit_proves_nothing_about_a_pull_request_that_had_not_merged(self):
        issue = self.row("issues", WIDGETS, 5)
        issue.update(links=[], references=[])
        issue["last_close"]["closer"] = {"commit": "c", "pulls": ["example/widgets#12"]}
        self.row("pulls", WIDGETS, 15).update(body="", closing=[])
        five = self.find(self.clean()[0], "example/widgets#5")
        self.assertEqual((five["work"], five["links"][0]["relation"]), ("mentioned_by_open_pull", "mentions"))
        self.row("pulls", WIDGETS, 12).update(state="MERGED", merged_at="2026-01-05T00:00:01Z")
        self.assertEqual(self.find(self.clean()[0], "example/widgets#5")["links"][0]["relation"], "mentions")

    def test_reopened(self):
        issue = self.find(self.clean()[0], "example/widgets#5")
        self.assertEqual((issue["reopens"], issue["reopened_at"]), (1, "2026-01-08T00:00:00Z"))
        self.row("pulls", WIDGETS, 15)["merged_at"] = "2026-01-09T00:00:00Z"
        self.assertEqual(self.find(self.clean()[0], "example/widgets#5")["work"], "merged_issue_open")

    def test_published_sample_output(self):
        expected = json.loads((HERE / "fixtures" / "snapshot.json").read_text())
        self.assertEqual(self.clean()[0], expected)


class PageTests(SnapshotCase):
    def test_any_page_size_and_repeated_rows(self):
        expected, _ = self.clean()
        for page in (1, 2, 5, 100):
            for part in (1, 2, 100):
                for overlap in (0, 1, 3):
                    with self.subTest(page=page, part=part, overlap=overlap):
                        self.assertEqual(self.clean(page_size=page, part_size=part, overlap=overlap)[0], expected)

    def test_newer_copy_of_an_item_wins(self):
        rows = self.data["repositories"][WIDGETS]["issues"]
        old = self.row("issues", WIDGETS, 7)
        newer = dict(old, state="CLOSED", updated_at="2026-01-19T00:00:00Z")
        others = [row for row in rows if row is not old]
        for copies in ([old, newer], [newer, old]):
            self.data["repositories"][WIDGETS]["issues"] = copies + others
            self.assertEqual(self.find(self.clean()[0], "example/widgets#7")["state"], "closed")

    def test_short_list_is_partial(self):
        def short(body):
            body["data"]["repository"]["items"]["totalCount"] += 1

        snapshot = self.read(Replay(self.data, page_size=100, faults={1: short}))
        self.assertEqual(self.status(snapshot)[GADGETS, "issues"], ("partial", None))

    def test_pages_that_go_round_are_dropped(self):
        def cursor(value, more=True):
            def change(body):
                body["data"]["repository"]["items"]["pageInfo"] = {"hasNextPage": more, "endCursor": value}
            return change

        def nested(value):
            def change(body):
                body["data"]["node"]["labels"]["pageInfo"] = {"hasNextPage": True, "endCursor": value}
            return change

        wide = {"page_size": 100, "part_size": 1}
        for number, (options, faults) in enumerate((
                ({}, {1: cursor("3"), 2: cursor("6"), 3: cursor("3")}),
                (wide, {2: nested("2"), 3: nested("1")}))):
            with self.subTest(number=number):
                self.state = self.state.with_name("round-%d" % number)
                snapshot = self.read(Replay(self.data, faults=faults, **options), names=[WIDGETS], max_requests=50)
                self.assertEqual(self.status(snapshot)[WIDGETS, "issues"], ("missing", "unexpected_response"))
                self.assertEqual(self.status(snapshot)[WIDGETS, "pulls"], ("complete", None))

    def test_looping_pages_are_dropped(self):
        def loop(body):
            body["data"]["repository"]["items"]["pageInfo"]["endCursor"] = "3"

        snapshot = self.read(Replay(self.data, faults={2: loop}), names=[WIDGETS])
        self.assertEqual(self.status(snapshot)[WIDGETS, "issues"], ("missing", "unexpected_response"))
        again = self.read(names=[WIDGETS])
        self.assertEqual({status for status, _ in self.status(again).values()}, {"complete"})

    def test_malformed_pages_are_refused_and_reread(self):
        for body in (None, [], {}, {"data": {}}, {"data": {"repository": {}}}, {"errors": [None]}):
            with self.subTest(body=body):
                snapshot = self.read(Replay(self.data, faults={1: Response(200, {}, body)}), names=[GADGETS])
                self.assertEqual(self.status(snapshot)[GADGETS, "issues"][0], "missing")
                self.assertEqual(self.status(snapshot)[GADGETS, "pulls"][0], "complete")
        self.assertEqual({status for status, _ in self.status(self.read()).values()}, {"complete"})


class RestartTests(SnapshotCase):
    def test_stop_after_every_request(self):
        expected, total = self.clean()
        for count in range(1, total):
            with self.subTest(stopped_after=count):
                self.state = self.state.with_name("state-%d" % count)
                first = self.read(max_requests=count)
                self.assertIn("request_limit", {reason for _, reason in self.status(first).values()})
                second = Replay(self.data)
                resumed = self.read(second)
                wanted = {row["id"]: row for row in expected["issues"]}
                self.assertEqual({row["id"]: row for row in resumed["issues"]}, wanted)
                self.assertEqual(resumed["pulls"], expected["pulls"])

    def test_resume_keeps_the_pages_already_read(self):
        _, total = self.clean()
        first = Replay(self.data, faults={3: Interrupted("lost")})
        self.read(first, names=[WIDGETS])
        asked = [request for request in first.requests if request[0] == "issues"]
        second = Replay(self.data)
        self.read(second, names=[WIDGETS])
        self.assertEqual([variables["after"] for _, variables in asked], [None, "3", "6"])
        self.assertEqual(second.requests[0][1]["after"], "6")

    def test_the_same_short_run_repeated_finishes_everything(self):
        expected, total = self.clean()
        for budget in (1, 2, 5):
            with self.subTest(budget=budget):
                self.state = self.state.with_name("budget-%d" % budget)
                for count in range(1, total + 1):
                    snapshot = self.read(max_requests=budget)
                    if {status for status, _ in self.status(snapshot).values()} == {"complete"}:
                        break
                self.assertLessEqual((count - 1) * budget, total)
                self.assertEqual((snapshot["issues"], snapshot["pulls"]), (expected["issues"], expected["pulls"]))

    def test_a_source_that_always_fails_does_not_hold_up_the_rest(self):
        failed = Response(200, {}, {"data": None, "errors": [{"message": "Something went wrong"}]})

        class Broken(Replay):
            def ask(self, name, variables):
                response = super().ask(name, variables)
                return failed if variables.get("name") == "gadgets" and name == "issues" else response

        for _ in range(40):
            snapshot = self.read(Broken(self.data), max_requests=1)
        self.assertEqual(self.status(snapshot)[GADGETS, "issues"][0], "missing")
        self.assertEqual({row["status"] for row in snapshot["coverage"][1:]}, {"complete"})

    def test_crash_before_every_write(self):
        expected, _ = self.clean()
        real, attempt = os.replace, 0
        while True:
            self.state = self.state.with_name("crash-%d" % attempt)
            writes = iter(range(attempt + 1))

            def replace(source, target):
                if next(writes) == attempt:
                    raise OSError("crash")
                real(source, target)

            with self.subTest(write=attempt), mock.patch.object(reader.os, "replace", replace):
                try:
                    self.read()
                    break
                except OSError:
                    pass
            resumed = self.read()
            self.assertEqual((resumed["issues"], resumed["pulls"]), (expected["issues"], expected["pulls"]))
            attempt += 1
        self.assertGreater(attempt, 10)

    def test_rejected_position_starts_over(self):
        invalid = {"data": {"repository": None}, "errors": [{"type": "INVALID_CURSOR_ARGUMENTS", "path": ["repository"]}]}
        self.read(max_requests=1, names=[WIDGETS])
        self.read(Replay(self.data, faults={1: Response(200, {}, invalid)}), names=[WIDGETS])
        again = Replay(self.data)
        self.read(again, names=[WIDGETS])
        self.assertIsNone(again.requests[0][1]["after"])


class ThrottleTests(SnapshotCase):
    def test_every_kind_of_limit(self):
        limited = {"errors": [{"type": "RATE_LIMITED", "message": "x"}]}
        for number, (response, resume) in enumerate((
                (Response(429, {"retry-after": "30"}, None), "2026-01-20T12:00:30Z"),
                (Response(403, {"x-ratelimit-remaining": "0", "x-ratelimit-reset": str(NOW + 90)}, {}), "2026-01-20T12:01:30Z"),
                (Response(200, {"x-ratelimit-remaining": "0", "x-ratelimit-reset": str(NOW + 60)}, limited), "2026-01-20T12:01:00Z"),
                (Response(200, {}, limited), "2026-01-20T12:01:00Z"),
                (Response(403, {}, limited), "2026-01-20T12:01:00Z"),
                (Response(403, {}, {"message": "You have exceeded a secondary rate limit"}), "2026-01-20T12:01:00Z"))):
            with self.subTest(resume=resume, status=response.status):
                self.state, self.now = self.state.with_name("throttle-%d" % number), NOW
                transport = Replay(self.data, faults={3: response})
                snapshot = self.read(transport)
                self.assertEqual(len(transport.requests), 3)  # One login has one limit, so nothing else is asked.
                self.assertEqual(self.status(snapshot), {
                    (GADGETS, "issues"): ("complete", None), (GADGETS, "pulls"): ("complete", None),
                    (WIDGETS, "issues"): ("missing", "rate_limited"), (WIDGETS, "pulls"): ("missing", "rate_limited")})
                self.assertEqual(snapshot["coverage"][-1]["resume_after"], resume)
                early = Replay(self.data)
                self.read(early)
                self.read(early, names=[GADGETS])  # The limit was met while reading the other one.
                self.assertEqual(early.requests, [])
                self.now = NOW + 90
                self.assertEqual({status for status, _ in self.status(self.read()).values()}, {"complete"})

    def test_ordinary_refusal_is_not_a_limit(self):
        snapshot = self.read(Replay(self.data, faults={1: Response(403, {}, {"message": "Forbidden"})}))
        self.assertEqual(self.status(snapshot)[GADGETS, "issues"], ("missing", "refused"))
        self.assertEqual(self.status(snapshot)[GADGETS, "pulls"], ("complete", None))


class PartialTests(SnapshotCase):
    def test_one_repository_fails_alone(self):
        expected, _ = self.clean()
        snapshot = self.read(names=[WIDGETS, "example/absent", GADGETS])
        self.assertEqual(self.status(snapshot)["example/absent", "issues"], ("missing", "not_found"))
        self.assertEqual(self.status(snapshot)["example/absent", "pulls"], ("missing", "not_found"))
        # Keep every observation from the other repositories, but no claim of absence.
        for issue in expected["issues"]:
            issue["unknown"] = ["links"]
            if issue["work"] == "no_pull_seen":
                issue.update(work="unknown", work_reason="some pull request closing references were not read")
        self.assertEqual(snapshot["issues"], expected["issues"])

    def test_an_unseen_cross_repository_keyword_can_be_the_only_link(self):
        def withhold(body):
            body["data"]["repository"]["items"]["nodes"][0] = None

        pull = self.row("pulls", GADGETS, 4)
        for status in ("missing", "partial", "stale"):
            with self.subTest(status=status):
                self.state = self.state.with_name(status)
                if status == "stale":
                    pull.update(body="Closes #3", updated_at="2026-01-17T00:00:00Z")
                    self.read()
                    self.now += 901
                pull.update(body="Closes example/widgets#7", updated_at="2026-01-20T12:00:00Z")
                fault = withhold if status == "partial" else Interrupted("lost")
                snapshot = self.read(Replay(self.data, page_size=100, part_size=100, faults={2: fault}))
                self.assertEqual(self.status(snapshot)[GADGETS, "pulls"][0], status)
                for source in ("issues", "pulls"):
                    self.assertEqual(self.status(snapshot)[WIDGETS, source], ("complete", None))
                seven = self.find(snapshot, "example/widgets#7")
                self.assertEqual((seven["links"], seven["work"], seven["unknown"]), ([], "unknown", ["links"]))
                self.assertEqual(self.find(self.read(), "example/widgets#7")["work"], "pull_open")

    def test_missing_pull_requests_hide_no_absence(self):
        for number, fault in enumerate((Interrupted("lost"), Response(502, {}, None))):
            self.state = self.state.with_name("partial-%d" % number)
            snapshot = self.read(Replay(self.data, page_size=100, part_size=100, faults={2: fault}), names=[WIDGETS])
            self.assertEqual(self.status(snapshot)[WIDGETS, "pulls"], ("missing", "interrupted"))
            seven = self.find(snapshot, "example/widgets#7")
            self.assertEqual((seven["work"], seven["work_reason"], seven["unknown"]),
                             ("unknown", "pulls of this repository are missing", ["links"]))
            self.assertEqual(snapshot["coverage"][0]["items_with_unknowns"], 9)
            # What was seen still counts.
            self.assertEqual(self.find(snapshot, "example/widgets#2")["work"], "pull_open")
            self.assertEqual(self.find(snapshot, "example/widgets#1")["work"], "closed")

    def test_errors_inside_a_page_mark_only_what_they_touch(self):
        def damage(body):
            nodes = body["data"]["repository"]["items"]["nodes"]
            nodes[0]["labels"] = nodes[1]["assignees"] = nodes[8] = None
            nodes[5]["references"]["nodes"][0] = None  # A withheld link that no error explains.
            nodes[7]["closed"]["nodes"][0]["closer"] = None
            place = ["repository", "items", "nodes"]
            body["errors"] = [{"type": "FORBIDDEN", "path": place + path} for path in (
                [0, "labels"], [1, "assignees"], [7, "closed", "nodes", 0, "closer"], [8])]

        self.row("issues", WIDGETS, 6)["references"] = [{"pull": "example/widgets#11"}, {}]
        snapshot = self.read(Replay(self.data, page_size=100, part_size=100, faults={1: damage}), names=[WIDGETS])
        self.assertEqual({row["id"][-1]: row["unknown"] for row in snapshot["issues"] if row["unknown"]},
                         {"1": ["labels"], "2": ["assignees"], "6": ["links"], "8": ["last_close"]})
        self.assertIsNone(self.find(snapshot, "example/widgets#2")["assignees"])
        self.assertEqual(self.status(snapshot)[WIDGETS, "issues"], ("partial", None))
        self.assertEqual(snapshot["coverage"][0]["items_with_unknowns"], 4)
        self.assertEqual(self.find(snapshot, "example/widgets#6")["work"], "unknown")

    def test_a_withheld_link_alone_makes_absence_unknown(self):
        def withhold(body):
            body["data"]["repository"]["items"]["nodes"][6]["references"]["nodes"] = [
                {"willCloseTarget": False, "source": None}]

        snapshot = self.read(Replay(self.data, page_size=100, part_size=100, faults={1: withhold}), names=[WIDGETS])
        seven = self.find(snapshot, "example/widgets#7")
        self.assertEqual((seven["work"], seven["unknown"]), ("unknown", ["links"]))
        self.assertEqual(self.status(snapshot)[WIDGETS, "issues"], ("complete", None))

    def test_a_vanished_item_ends_its_own_lists_only(self):
        gone = Response(200, {}, {"data": {"node": None}, "errors": [{"type": "NOT_FOUND", "path": ["node"]}]})
        transport = Replay(self.data, page_size=100, faults={2: gone})
        snapshot = self.read(transport, names=[WIDGETS])
        self.assertEqual(transport.requests[1][0], "issues.labels")
        self.assertEqual(self.find(snapshot, "example/widgets#1")["unknown"], ["labels"])
        self.assertEqual(self.status(snapshot)[WIDGETS, "issues"], ("complete", None))

    def test_an_error_without_a_place_stops_the_source(self):
        failed = Response(200, {}, {"data": None, "errors": [{"message": "Something went wrong"}]})
        snapshot = self.read(Replay(self.data, faults={1: failed}))
        self.assertEqual(self.status(snapshot)[GADGETS, "issues"], ("missing", "query_failed"))

    def test_renamed_repository(self):
        self.data["repositories"][GADGETS]["name"] = "Example/Gizmos"
        snapshot = self.read()
        self.assertEqual(self.status(snapshot)[GADGETS, "issues"], ("missing", "renamed to example/gizmos"))

    def test_foreign_or_broken_state_is_left_alone(self):
        path = self.state / (GADGETS + ".json")
        path.parent.mkdir(parents=True)
        legacy = {"version": 1, "repository": GADGETS, "resume_after": 0, "reading": {}, "snapshot": {"": {}}}
        for text in ("{", "[]", '{"version": 1}', json.dumps(legacy), json.dumps(dict(legacy, format="github")),
                     json.dumps(dict(legacy, format="replay snapshot 1", snapshot={})), self.edited()):
            path.write_text(text)
            snapshot = self.read()
            self.assertEqual(self.status(snapshot)[GADGETS, "pulls"], ("missing", "state_unreadable"))
            self.assertEqual(self.status(snapshot)[WIDGETS, "pulls"], ("complete", None))
            self.assertEqual(path.read_text(), text)

    def edited(self):
        """Return a checkpoint this module wrote, with one value changed since."""
        with tempfile.TemporaryDirectory(dir=SCRATCH) as directory:
            Run(Replay(self.data), directory, lambda: self.now, "replay").collect([GADGETS])
            return (Path(directory) / (GADGETS + ".json")).read_text().replace('"resume_after": 0', '"resume_after": 1')

    def test_unread_keywords_make_absence_unknown(self):
        """A merged pull request into another branch counts only through its description."""
        def hide(body):
            node = next(row for row in body["data"]["repository"]["items"]["nodes"] if row["number"] == 14)
            node["closing"]["nodes"] = [None]

        self.row("pulls", WIDGETS, 14).update(body="", closing=["example/widgets#4"])
        whole = {"page_size": 100, "part_size": 100}
        self.assertEqual(self.find(self.read(names=[WIDGETS]), "example/widgets#4")["work"], "merged_issue_open")
        snapshot = self.read(Replay(self.data, faults={2: hide}, **whole), names=[WIDGETS])
        self.assertEqual(self.find(snapshot, "example/widgets#14", "pulls")["unknown"], ["closes"])
        self.assertEqual(self.find(snapshot, "example/widgets#4")["work"], "unknown")

    def test_a_failed_read_elsewhere_hides_no_merge(self):
        self.data["repositories"][GADGETS]["issues"].append(
            {"number": 5, "state": "OPEN", "updated_at": "2026-01-17T00:00:00Z", "references": [{"pull": "example/widgets#14"}]})
        merged = self.row("pulls", WIDGETS, 14)
        merged["body"] = "Closes example/gadgets#5"
        self.assertEqual(self.find(self.clean()[0], "example/gadgets#5")["work"], "merged_issue_open")
        whole = {"page_size": 100, "part_size": 100}
        lost = Replay(self.data, faults={4: Interrupted("lost")}, **whole)
        snapshot = self.read(lost)
        self.assertEqual(self.status(snapshot)[WIDGETS, "pulls"], ("missing", "interrupted"))
        self.assertEqual(self.find(snapshot, "example/gadgets#5")["work"], "unknown")
        # An open one may close the issue just as well.
        merged.update(state="OPEN", merged_at=None)
        self.state = self.state.with_name("open")
        snapshot = self.read(Replay(self.data, faults={4: Interrupted("lost")}, **whole))
        self.assertEqual(self.find(snapshot, "example/gadgets#5")["work"], "unknown")
        self.assertEqual(self.find(self.read(), "example/gadgets#5")["work"], "pull_open")
        merged.update(state="MERGED", merged_at="2026-01-10T00:00:00Z")
        # GitHub settles this default-branch mention, but another pull could still close the issue.
        merged.update(base="main", body="")
        self.state = self.state.with_name("default")
        snapshot = self.read(Replay(self.data, faults={4: Interrupted("lost")}, **whole))
        five = self.find(snapshot, "example/gadgets#5")
        self.assertEqual([(link["relation"], link["certain"]) for link in five["links"]], [("mentions", True)])
        self.assertEqual((five["work"], five["unknown"]), ("unknown", ["links"]))
        self.assertEqual(self.find(self.read(), "example/gadgets#5")["work"], "no_pull_seen")


class StaleTests(SnapshotCase):
    def test_last_whole_read_is_kept_and_marked(self):
        first = self.read()
        self.now += 60
        self.row("issues", WIDGETS, 7)["state"] = "CLOSED"
        snapshot = self.read(Replay(self.data, faults={3: Interrupted("lost")}))
        self.assertEqual(self.status(snapshot)[WIDGETS, "issues"], ("complete", "interrupted"))
        self.assertEqual(snapshot["coverage"][2]["age_seconds"], 60)
        snapshot = self.read(Replay(self.data, faults={3: Interrupted("lost")}), max_age=59)
        self.assertEqual(self.status(snapshot)[WIDGETS, "issues"], ("stale", "interrupted"))
        seven = self.find(snapshot, "example/widgets#7")
        self.assertEqual((seven["state"], seven["work"]), ("open", "unknown"))
        self.assertEqual(len(snapshot["issues"]), len(first["issues"]))
        self.assertEqual(self.find(self.read(), "example/widgets#7")["state"], "closed")

    def test_a_partial_read_does_not_replace_a_whole_one(self):
        def withhold(body):
            body["data"]["repository"]["items"]["nodes"][6] = None

        whole = {"page_size": 100, "part_size": 100}
        self.read(names=[WIDGETS])
        partial = self.read(Replay(self.data, faults={1: withhold}, **whole), names=[WIDGETS])
        self.assertEqual((self.status(partial)[WIDGETS, "issues"], len(partial["issues"])), (("partial", None), 8))
        snapshot = self.read(Replay(self.data, faults={1: Interrupted("lost")}, **whole), names=[WIDGETS])
        self.assertEqual((self.status(snapshot)[WIDGETS, "issues"], len(snapshot["issues"])), (("complete", "interrupted"), 9))

    def test_a_repository_that_is_gone_is_stale_at_once(self):
        self.read()
        del self.data["repositories"][GADGETS]
        snapshot = self.read()
        self.assertEqual(self.status(snapshot)[GADGETS, "issues"], ("stale", "not_found"))
        self.assertEqual(len(snapshot["issues"]), 12)
        # A run that cannot ask again has no reason to trust it more.
        for budget in (0, 1):
            snapshot = self.read(max_requests=budget)
            self.assertEqual({self.status(snapshot)[GADGETS, source] for source in ("issues", "pulls")}, {("stale", "not_found")})
        self.data = load()
        self.assertEqual({status for status, _ in self.status(self.read()).values()}, {"complete"})

    def test_one_source_can_show_that_the_whole_repository_is_gone(self):
        self.read(names=[WIDGETS])
        gone = Response(200, {}, {"data": {"repository": None}, "errors": [{"type": "NOT_FOUND", "path": ["repository"]}]})
        first = self.read(Replay(self.data, page_size=100, part_size=100, faults={2: gone}), names=[WIDGETS])
        for snapshot in (first, self.read(names=[WIDGETS], max_requests=0)):
            self.assertEqual(set(self.status(snapshot).values()), {("stale", "not_found")})

    def test_a_refusal_concerns_its_own_source(self):
        self.read(names=[WIDGETS])
        refused = Response(403, {}, {"message": "Forbidden"})
        self.read(Replay(self.data, faults={1: refused}), names=[WIDGETS], max_requests=1)
        snapshot = self.read(names=[WIDGETS], max_requests=0)
        self.assertEqual(self.status(snapshot), {
            (WIDGETS, "issues"): ("stale", "refused"), (WIDGETS, "pulls"): ("complete", "request_limit")})

    def test_a_read_that_never_began_has_no_age(self):
        self.read(Replay(self.data, faults={1: Interrupted("lost")}), names=[WIDGETS])
        self.now += 901
        snapshot = self.read(names=[WIDGETS])
        self.assertEqual(self.status(snapshot)[WIDGETS, "issues"], ("complete", None))
        self.assertEqual(snapshot["coverage"][0]["age_seconds"], 0)

    def test_a_description_read_before_the_merge_settles_nothing(self):
        pull = self.row("pulls", WIDGETS, 14)
        merged = dict(pull)
        pull.update(state="OPEN", merged_at=None, body="See #4", updated_at="2026-01-09T00:00:00Z")
        self.assertEqual(self.find(self.read(names=[WIDGETS]), "example/widgets#4")["work"], "mentioned_by_open_pull")
        pull.update(merged)
        lost = Replay(self.data, page_size=100, part_size=100, faults={2: Interrupted("lost")})
        snapshot = self.read(lost, names=[WIDGETS])
        self.assertEqual(self.status(snapshot)[WIDGETS, "pulls"], ("complete", "interrupted"))
        four = self.find(snapshot, "example/widgets#4")
        self.assertEqual((four["work"], four["links"][0]["state"]), ("unknown", "merged"))
        self.assertEqual(self.find(self.read(names=[WIDGETS]), "example/widgets#4")["work"], "merged_issue_open")

    def test_a_keyword_read_before_the_description_changed_proves_nothing(self):
        pull = self.row("pulls", WIDGETS, 14)
        merged = dict(pull, body="See #4")
        pull.update(state="OPEN", merged_at=None, updated_at="2026-01-09T00:00:00Z")
        self.assertEqual(self.find(self.read(names=[WIDGETS]), "example/widgets#4")["work"], "pull_open")
        pull.update(merged)
        lost = Replay(self.data, page_size=100, part_size=100, faults={2: Interrupted("lost")})
        four = self.find(self.read(lost, names=[WIDGETS]), "example/widgets#4")
        self.assertEqual((four["work"], four["links"][0]["relation"], four["links"][0]["certain"]), ("unknown", "mentions", False))
        self.assertEqual(self.find(self.read(names=[WIDGETS]), "example/widgets#4")["work"], "no_pull_seen")

    def test_another_issue_can_show_that_a_description_changed(self):
        self.read(names=[WIDGETS])
        # Only issue 4 shows a newer summary. The cached description says nothing about issue 7.
        self.row("pulls", WIDGETS, 14).update(body="Closes #7", updated_at="2026-01-19T00:00:00Z")
        lost = Replay(self.data, page_size=100, part_size=100, faults={2: Interrupted("lost")})
        snapshot = self.read(lost, names=[WIDGETS])
        self.assertEqual(self.status(snapshot)[WIDGETS, "pulls"], ("complete", "interrupted"))
        seven = self.find(snapshot, "example/widgets#7")
        self.assertEqual((seven["links"], seven["work"], seven["unknown"]), ([], "unknown", ["links"]))
        self.assertEqual(self.find(self.read(names=[WIDGETS]), seven["id"])["work"], "merged_issue_open")

    def test_an_unfinished_read_corrects_the_last_whole_one(self):
        for updated, link, work in (
                ("2026-01-19T00:00:00Z", True, "pull_open"), ("2026-01-14T00:00:00Z", True, "pull_open"),
                # The labels are still to come here, and links could be too.
                ("2026-01-19T00:00:00Z", False, "unknown"), ("2026-01-14T00:00:00Z", False, "no_pull_seen")):
            with self.subTest(updated=updated, link=link):
                self.data, self.state = load(), self.state.with_name("fresh-%s-%s" % (updated[:10], link))
                self.assertEqual(self.find(self.read(names=[WIDGETS]), "example/widgets#7")["work"], "no_pull_seen")
                seven = self.row("issues", WIDGETS, 7)
                seven.update(updated_at=updated, references=[{}, {}, {}], links=["example/widgets#12"] if link else [])
                snapshot = self.read(Replay(self.data, page_size=100), names=[WIDGETS], max_requests=1)
                self.assertEqual(self.status(snapshot)[WIDGETS, "issues"], ("complete", "request_limit"))
                self.assertEqual((self.find(snapshot, "example/widgets#7")["work"], len(snapshot["issues"])), (work, 9))

    def test_an_unfinished_read_of_pull_requests_counts_too(self):
        self.read(names=[WIDGETS])
        new = dict(self.row("pulls", WIDGETS, 12), number=18, body="Closes #7", closing=["example/widgets#7"],
                   created_at="2026-01-20T00:00:00Z", updated_at="2026-01-20T00:00:00Z")
        self.data["repositories"][WIDGETS]["pulls"].append(new)
        # The issues are read again and still show no link. The pull requests are cut short.
        snapshot = self.read(Replay(self.data, page_size=100), names=[WIDGETS], max_requests=8)
        self.assertEqual(self.status(snapshot)[WIDGETS, "pulls"], ("complete", "request_limit"))
        self.assertEqual(self.find(snapshot, "example/widgets#7")["work"], "pull_open")

    def test_a_partial_read_still_corrects_the_whole_one_later(self):
        def withhold(body):
            body["data"]["repository"]["items"]["nodes"][0] = None

        whole = {"page_size": 100, "part_size": 100}
        self.read(names=[WIDGETS])
        self.row("issues", WIDGETS, 7).update(links=["example/widgets#12"], updated_at="2026-01-19T00:00:00Z")
        self.read(Replay(self.data, faults={1: withhold}, **whole), names=[WIDGETS])
        snapshot = self.read(names=[WIDGETS], max_requests=0)
        self.assertEqual((self.find(snapshot, "example/widgets#7")["work"], len(snapshot["issues"])), ("pull_open", 9))

    def test_a_missing_merge_time(self):
        def damage(body):
            nodes = body["data"]["repository"]["items"]["nodes"]
            index = next(index for index, row in enumerate(nodes) if row["number"] == 14)
            nodes[index]["merged_at"] = None
            body["errors"] = [{"type": "FORBIDDEN", "path": ["repository", "items", "nodes", index, "merged_at"]}]

        whole = {"page_size": 100, "part_size": 100}
        snapshot = self.read(Replay(self.data, faults={2: damage}, **whole), names=[WIDGETS])
        self.assertEqual(self.find(snapshot, "example/widgets#14", "pulls")["unknown"], ["merged_at"])
        self.assertEqual(self.find(snapshot, "example/widgets#4")["work"], "merged_issue_open")  # The link has it.
        self.row("issues", WIDGETS, 4)["references"] = []
        self.state = self.state.with_name("alone")
        snapshot = self.read(Replay(self.data, faults={2: damage}, **whole), names=[WIDGETS])
        self.assertEqual(self.find(snapshot, "example/widgets#4")["work"], "unknown")

    def test_age_counts_from_the_first_page(self):
        self.read(max_requests=1, names=[WIDGETS])
        self.now += 901
        snapshot = self.read(names=[WIDGETS])
        self.assertEqual(self.status(snapshot), {(WIDGETS, "issues"): ("stale", None), (WIDGETS, "pulls"): ("complete", None)})
        self.assertEqual(self.find(snapshot, "example/widgets#7")["work"], "unknown")

    def test_clock_that_moved_back(self):
        self.read(max_requests=1, names=[WIDGETS])
        self.now -= 10
        self.assertEqual(self.status(self.read(names=[WIDGETS]))[WIDGETS, "issues"][0], "stale")

    def test_later_copy_of_a_pull_request_wins(self):
        def merge(body):
            node = next(row for row in body["data"]["repository"]["items"]["nodes"] if row["number"] == 12)
            node.update(state="MERGED", merged_at="2026-01-20T12:00:01Z", updated_at="2026-01-20T12:00:01Z")

        # The issue was read just before, when the pull request was still open.
        snapshot = self.read(Replay(self.data, page_size=100, part_size=100, faults={2: merge}), names=[WIDGETS])
        merged = self.find(snapshot, "example/widgets#2")
        self.assertEqual(merged["links"][0]["state"], "merged")
        self.assertEqual((merged["work"], merged["work_reason"]), ("unknown", "a pull request merged during the read"))


class PrivacyTests(SnapshotCase):
    def test_queries_only_read_and_ask_for_little(self):
        self.assertGreater(len(QUERIES), 7)
        for name, query in QUERIES.items():
            with self.subTest(query=name):
                self.assertTrue(query.startswith("query("))
                self.assertEqual(query.count("{"), query.count("}"))
                self.assertEqual(query.count("("), query.count(")"))
                for word in ("mutation", "subscription", "title", "login", "email", "author", "comments"):
                    self.assertNotRegex(query, r"(?i)\b%s\b" % word)
                self.assertEqual(bool(re.search(r"\bbody\b", query)), name == "pulls")

    def test_descriptions_are_not_kept(self):
        for own in self.data["repositories"].values():
            for row in own["pulls"]:
                row["body"] = row.get("body", "") + "\nPRIVATE"
        snapshot = self.read()
        kept = "".join(path.read_text() for path in self.state.rglob("*") if path.is_file())
        self.assertIn("example/widgets", kept)
        self.assertNotIn("PRIVATE", kept + json.dumps(snapshot))

    def test_counts_name_no_item(self):
        self.data["repositories"][GADGETS]["name"] = "example/gizmos"
        found = counts(self.read())
        self.assertNotRegex(json.dumps(found), r"#\d|head-|merge-|urgent|example|renamed|2026")
        self.assertEqual(found["coverage"]["pulls"], {"missing": 1, "complete": 1, "items": 7, "items_with_unknowns": 0})

    def test_keywords_agree_with_the_reader(self):
        for text in (None, "Closes #1, fixes: #2 and RESOLVED example/widgets#3", "Closes #1, #2. Refs #3",
                     "<!-- Closes #1 --> `Closes #2`\r\n```\r\nCloses #3\r\n```\r\nCloses GH-4",
                     "Supersedes #8. Fixes https://github.com/example/widgets/issues/5"):
            self.assertEqual(sorted(keywords(text, WIDGETS)),
                             sorted("%s#%d" % (WIDGETS, number) for number in references(text, WIDGETS)["closes"]))
        for text, closes in (("example/widgets/pull/3", []), ("example/widgets/PULL/3", []), ("example/pull/pull/3", []),
                             ("example/pull/issues/7", ["example/pull#7"]), ("pull/widgets/issues/7", ["pull/widgets#7"])):
            self.assertEqual(keywords("Closes https://github.com/" + text, WIDGETS), closes)
        self.assertEqual(keywords("Closes Other/Repo#2, resolves #3, see #4", WIDGETS), ["example/widgets#3", "other/repo#2"])

    def test_repository_names(self):
        self.assertEqual(repository("Example/Widgets.js"), "example/widgets.js")
        for name in ("widgets", "a/b/c", "../x", "a/..", "a/.", "a/b?c", "/a", "a/", "a b/c", "", None, "a/b\n"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                repository(name)


FAKE = """#!%s
import json, os, sys
home = os.environ["HOME"]
with open(home + "/asked", "w") as stream:
    json.dump([sys.argv[1:], json.load(sys.stdin), "GH_DEBUG" in os.environ], stream)
sys.stderr.write("PRIVATE")
sys.stdout.write(open(home + "/answer", newline="").read())
sys.exit(int(open(home + "/code").read()))
""" % sys.executable


class GhTests(unittest.TestCase):
    """Run a stand-in `gh` in an empty home, so no login and no network are involved."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name)
        (self.home / "gh").write_text(FAKE)
        (self.home / "gh").chmod(0o700)
        change = mock.patch.dict(os.environ, {"HOME": str(self.home), "PATH": str(self.home), "GH_DEBUG": "api"}, clear=True)
        change.start()
        self.addCleanup(change.stop)

    def ask(self, answer, code=0):
        (self.home / "answer").write_text(answer)
        (self.home / "code").write_text(str(code))
        return Gh().ask("issues", {"owner": "example", "name": "widgets", "after": None})

    def test_request_and_response(self):
        response = self.ask('HTTP/2.0 200 OK\r\nX-RateLimit-Remaining: 7\r\n\r\n{"data": {}}')
        self.assertEqual(response, Response(200, {"x-ratelimit-remaining": "7"}, {"data": {}}))
        arguments, sent, debug = json.loads((self.home / "asked").read_text())
        self.assertEqual(arguments, ["api", "graphql", "--include", "--hostname", "github.com", "--input", "-"])
        self.assertEqual(sent["query"], QUERIES["issues"])
        self.assertFalse(debug)

    def test_error_statuses_keep_their_headers(self):
        response = self.ask("HTTP/2.0 403 Forbidden\nRetry-After: 30\n\n{}", code=1)
        self.assertEqual((response.status, response.headers["retry-after"]), (403, "30"))
        self.assertEqual(self.ask("HTTP/1.1 502 Bad Gateway\n\n<html>", code=1), Response(502, {}, None))

    def test_failures(self):
        for answer, code, expected in (("", 4, NoAccess), ("", 1, Interrupted),
                                       ('HTTP/2.0 200 OK\n\n{"data": {', 1, Interrupted)):
            with self.subTest(answer=answer, code=code), self.assertRaises(expected) as caught:
                self.ask(answer, code)
            self.assertNotIn("PRIVATE", str(caught.exception))
        (self.home / "gh").unlink()
        with self.assertRaises(NoAccess):
            self.ask("")
        with self.assertRaises(Interrupted):
            parse("")

    def test_a_missing_login_stops_the_run(self):
        (self.home / "answer").write_text("HTTP/2.0 401 Unauthorized\n\n{}")
        (self.home / "code").write_text("1")
        run = Run(Gh(), self.home / "state")
        reports = run.collect([WIDGETS, GADGETS])
        self.assertEqual(run.requests, 1)
        self.assertEqual({held["reason"] for _, report in reports for held in report.values()}, {"gh is not signed in"})


class CommandTests(SnapshotCase):
    def command(self, *arguments):
        # An empty environment carries no token, proxy or home directory.
        return subprocess.run([sys.executable, "-m", "integrations.github.snapshot", *arguments], env={}, cwd=str(ROOT),
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)

    def call(self, *arguments):
        """Run in this process, which is quicker than starting another."""
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(list(arguments))
        return code, out.getvalue()

    def test_replay_needs_nothing(self):
        done = self.command("--replay")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout, (HERE / "fixtures" / "snapshot.json").read_text())

    def test_replay_uses_no_network_and_no_gh(self):
        blocked = AssertionError("left the process")
        with mock.patch.object(socket, "socket", side_effect=blocked), \
                mock.patch.object(subprocess, "run", side_effect=blocked):
            self.assertEqual(self.call("--replay", "--counts")[0], 0)

    def test_stop_and_resume(self):
        state = str(self.state)
        code, out = self.call("--replay", "--state", state, "--max-requests", "5")
        self.assertEqual(code, 75)
        self.assertIn("request_limit", out)
        code, out = self.call("--replay", "--state", state)
        self.assertEqual((code, out), (0, (HERE / "fixtures" / "snapshot.json").read_text()))
        self.assertEqual(self.state.stat().st_mode & 0o777, 0o700)

    def test_bad_arguments(self):
        for arguments in ((), ("--repo", "widgets"), ("--replay", "--max-age", "-1"),
                          ("--replay", str(self.state / "absent"))):
            with self.subTest(arguments=arguments), self.assertRaises(SystemExit) as caught:
                self.call(*arguments)
            self.assertEqual(caught.exception.code, 2)

    def test_replay_files_that_cannot_be_used(self):
        self.state.mkdir()
        path = self.state / "replay.json"
        now = {"now": "2026-01-20T12:00:00Z"}
        for data in ([], {}, now, dict(now, repositories=[]), dict(now, repositories={}), dict(now, repositories=None),
                     {"repositories": {}}, dict(now, repositories={"widgets": {}})):
            path.write_text(json.dumps(data))
            with self.subTest(data=data), self.assertRaises(SystemExit) as caught:
                self.call("--replay", str(path))
            self.assertEqual(caught.exception.code, 2)
        self.data["repositories"][GADGETS]["elsewhere"] = {}  # A link that leads nowhere.
        path.write_text(json.dumps(self.data))
        self.assertEqual(self.call("--replay", str(path))[0], 75)

    YOURS = {"reads": [], "writes": ["src"], "priority": 1, "requires": [], "providers": ["pine"], "approved": True, "turns": 1}

    def idle(self, snapshot, **writes):
        """Run the example in the README. `writes` gives paths by number for widgets, and the rest use src."""
        space = {}
        exec(re.search(r"```python\n(.*?)```", (HERE / "README.md").read_text(), re.S)[1], space)
        operator = {"example/widgets#7": self.YOURS}
        for pull in ("gadgets#4", "widgets#12", "widgets#13", "widgets#14", "widgets#17"):
            operator["example/" + pull] = {"reads": [], "writes": ["src"]}
        for number, path in writes.items():
            identity = "example/widgets#" + number.strip("_")
            operator[identity] = dict(operator[identity], writes=[path])
        return space["idle_input"](copy.deepcopy(snapshot), operator)

    @staticmethod
    def first(part):
        """Ask the planner about one slot, with invented values for the sources GitHub does not show."""
        minute = NOW // 60
        others = json.loads((ROOT / "scheduling" / "idle" / "sample.json").read_text())
        observed = dict(dict.fromkeys(others["observed"], minute), **part["observed"])
        pools = {name: dict(pool, observed=minute) for name, pool in others["pools"].items()}
        slot = preview(dict(others, **dict(
            part, observed=observed, minute=minute, completed=[], pools=pools,
            history={"start": minute - 1, "observed": minute, "events": []})))["slots"]["first"]
        return slot["next"], slot["reason"]

    def test_documented_rows_for_the_idle_planner(self):
        """Give what the example in the README returns to the planner itself."""
        snapshot, _ = self.clean()
        minute = NOW // 60
        part, by_hand = self.idle(snapshot)
        issues = ["example/gadgets#1", "example/gadgets#2", "example/gadgets#3", "example/widgets#2", "example/widgets#3"]
        pulls = ["example/gadgets#4", "example/widgets#12", "example/widgets#13", "example/widgets#17"]
        self.assertEqual(part["prs"], [{"issue": issue, "reads": [], "writes": []} for issue in issues]
                         + [{"issue": pull, "reads": [], "writes": ["src"]} for pull in pulls])
        self.assertEqual(part["queue"], [dict(self.YOURS, issue="example/widgets#7")])
        self.assertEqual(by_hand, ["example/widgets#4", "example/widgets#5", "example/widgets#6"])
        self.assertEqual(part["observed"], {"queue": minute, "prs": minute})
        self.assertEqual(self.first(part), (None, "conflicts_with_claim"))
        self.assertEqual(self.first(self.idle(snapshot, _7="docs")[0])[0], "example/widgets#7")
        for row in snapshot["coverage"]:
            row["status"] = "stale"  # Either source alone is enough to doubt both answers.
            part, _ = self.idle(snapshot, _7="docs")
            self.assertEqual(part["observed"], {"queue": None, "prs": None})
            self.assertEqual(self.first(part), (None, "refresh"))
            row["status"] = "complete"
        for row, field in ((self.find(snapshot, "example/widgets#17", "pulls"), "closes"), (snapshot["issues"][0], "links")):
            row["unknown"] = [field]
            self.assertEqual(self.idle(snapshot)[0]["observed"], {"queue": minute, "prs": None})
            row["unknown"] = []
        # An open change can still name an issue that a person closed.
        self.row("issues", GADGETS, 2)["state"] = "CLOSED"
        part, _ = self.idle(self.clean()[0])
        self.assertIn("example/gadgets#2", [row["issue"] for row in part["prs"]])

    def test_a_pull_request_takes_up_paths_in_its_own_repository(self):
        """widgets#17 closes an issue of gadgets, but what it changes is in widgets."""
        snapshot, _ = self.clean()
        self.assertEqual(self.first(self.idle(snapshot, _7="docs", _17="docs")[0]), (None, "conflicts_with_claim"))
        self.assertEqual(self.first(self.idle(snapshot, _7="docs", _17="src")[0])[0], "example/widgets#7")

    def test_an_unread_open_mention_stops_the_planner(self):
        pull = self.row("pulls", WIDGETS, 14)
        pull.update(state="OPEN", merged_at=None, body="See #4", updated_at="2026-01-09T00:00:00Z")
        part, _ = self.idle(self.read(names=[WIDGETS]), _7="docs")
        self.assertEqual(self.first(part)[0], "example/widgets#7")
        pull.update(body="Closes #4", updated_at="2026-01-19T00:00:00Z")
        lost = Replay(self.data, page_size=100, part_size=100, faults={2: Interrupted("lost")})
        snapshot = self.read(lost, names=[WIDGETS])
        self.assertEqual({status for status, _ in self.status(snapshot).values()}, {"complete"})
        part, _ = self.idle(snapshot, _7="docs")
        self.assertEqual((part["observed"]["prs"], self.first(part)), (None, (None, "refresh")))

    def test_an_unread_merged_keyword_can_be_the_only_link(self):
        def hide(body):
            nodes = body["data"]["repository"]["items"]["nodes"]
            index = next(i for i, row in enumerate(nodes) if row["number"] == 14)
            nodes[index]["body"] = None
            body["errors"] = [{"type": "FORBIDDEN", "path": ["repository", "items", "nodes", index, "body"]}]

        self.row("pulls", WIDGETS, 14)["body"] = "Closes #7"
        snapshot = self.read(Replay(self.data, page_size=100, part_size=100, faults={2: hide}), names=[WIDGETS])
        self.assertEqual(set(self.status(snapshot).values()), {("complete", None)})
        self.assertEqual(self.find(snapshot, "example/widgets#14", "pulls")["unknown"], ["closes"])
        seven = self.find(snapshot, "example/widgets#7")
        self.assertEqual((seven["links"], seven["work"], seven["unknown"]), ([], "unknown", ["links"]))
        part, manual = self.idle(snapshot, _7="docs")
        self.assertIn(seven["id"], manual)
        self.assertEqual((part["queue"], part["observed"]["prs"], self.first(part)), ([], None, (None, "refresh")))
        self.assertEqual(self.find(self.read(names=[WIDGETS]), seven["id"])["work"], "merged_issue_open")

    def test_planner_checks_merged_closing_evidence_even_without_issue_rows(self):
        snapshot, _ = self.clean()
        snapshot["issues"] = []
        self.find(snapshot, "example/widgets#14", "pulls")["unknown"] = ["closes"]
        self.assertIsNone(self.idle(snapshot)[0]["observed"]["prs"])


if __name__ == "__main__":
    unittest.main()
