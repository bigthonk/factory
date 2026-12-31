import copy
import json
from pathlib import Path
import unittest

from operations.github_coverage.report import replay


SAMPLE = Path(__file__).with_name("rollup.json").read_text(encoding="utf-8")


def pull(page):
    return page["data"]["repository"]["pullRequest"]


def commit(page):
    return pull(page)["commits"]["nodes"][0]["commit"]


def connection(page):
    return commit(page)["statusCheckRollup"]["contexts"]


class RollupTest(unittest.TestCase):
    def setUp(self):
        self.data = json.loads(SAMPLE)
        self.reads = self.data["snapshots"][0]["reads"]["p1"]
        self.pages = self.reads["rollup"]["pages"]
        self.first, self.last = self.pages
        self.check = connection(self.first)["nodes"][0]
        self.status = connection(self.last)["nodes"][0]

    def row(self):
        report, = replay(self.data)
        self.assertEqual((report["endpoints"], report["gaps"]), (2, 2))
        self.assertIsNone(report["recovery"])
        repo = report["repositories"]["p1"]
        self.assertEqual((repo["pr"], repo["head"]), (7, "a" * 40))
        self.assertEqual(repo["check_runs"]["verdict"], "unknown")
        runs = repo["workflow_runs"]
        self.assertEqual(runs["coverage"], "forbidden")
        for field in ("expected", "missing", "queued_runs"):
            self.assertIsNone(runs[field])
        return repo["rollup"]

    def test_complete_and_truncated_contexts_during_denial(self):
        full = self.row()
        self.assertEqual((full["observed_at"], full["age_s"]), (115, 5))
        self.assertEqual((full["coverage"], full["seen"], full["missing"]), ("complete", 2, 0))
        check, status = full["contexts"]
        self.assertEqual((check["name"], check["check_id"], check["job_id"]), ("build", 32, 32))
        self.assertEqual(check["attempt_url"], self.check["detailsUrl"])
        self.assertTrue(check["failed"])
        self.assertFalse(status["failed"])
        self.assertEqual(status["name"], "style")
        self.assertEqual(check["annotations"]["coverage"], "incomplete")
        self.assertEqual(check["annotations"]["locations"], [
            dict(path="src/widget.py", start=dict(line=9, column=1), end=dict(line=9, column=5))])
        self.pages.pop()
        partial = self.row()
        self.assertIn("truncated", partial["gaps"])
        self.assertEqual((partial["coverage"], partial["missing"]), ("incomplete", 1))
        self.assertEqual(partial["contexts"], [check])

    def test_stale_page_cannot_supply_a_failure_or_complete_the_head(self):
        for target, field, value in [
            (pull(self.first), "headRefOid", "b" * 40),
            (commit(self.first), "oid", "b" * 40),
            (pull(self.first), "number", 8),
            (self.first["data"]["repository"], "nameWithOwner", "example/other"),
        ]:
            with self.subTest(field=field):
                original = target[field]
                target[field] = value
                row = self.row()
                self.assertEqual(row["coverage"], "incomplete")
                self.assertEqual([c["name"] for c in row["contexts"]], ["style"])
                self.assertNotIn("build", json.dumps(row))
                target[field] = original

    def test_partial_snapshots_never_form_a_traversal(self):
        later = self.pages.pop()
        self.data["snapshots"].append(dict(through=130, reads={
            "p1": dict(rollup=dict(at=128, pages=[later]))}))
        rows = [report["repositories"]["p1"]["rollup"] for report in replay(self.data)]
        self.assertEqual([row["coverage"] for row in rows], ["incomplete", "incomplete"])
        self.assertEqual([row["seen"] for row in rows], [1, 1])
        self.assertTrue(rows[0]["contexts"][0]["failed"])
        self.assertIn("cursor_gap", rows[1]["gaps"])
        pull(later)["headRefOid"] = "b" * 40
        stale = replay(self.data)[1]["repositories"]["p1"]["rollup"]
        self.assertEqual(stale["seen"], 0)
        self.assertIn("missing_or_stale_head", stale["gaps"])

    def test_null_and_hidden_data_are_not_confirmed_empty(self):
        self.pages.pop()
        commit(self.first)["statusCheckRollup"] = None
        row = self.row()
        self.assertIn("missing_rollup", row["gaps"])
        self.assertIsNone(row["expected"])
        self.assertIsNone(row["missing"])
        self.first.update(data=None, errors=[{"message": "omitted"}])
        self.assertIn("graphql_errors", self.row()["gaps"])
        self.assertNotIn("omitted", json.dumps(self.row()))
        self.assertEqual(self.row()["coverage"], "incomplete")

    def test_only_an_intact_zero_is_empty(self):
        self.pages.pop()
        rollup = commit(self.first)["statusCheckRollup"]
        rollup.update(state="PENDING", contexts=dict(
            totalCount=0, nodes=[], pageInfo=dict(hasNextPage=False, endCursor=None)))
        self.assertEqual(self.row()["coverage"], "confirmed_empty")
        rollup["contexts"]["nodes"] = None
        self.assertEqual(self.row()["coverage"], "incomplete")

    def test_duplicate_and_conflicting_pages(self):
        self.pages.insert(1, copy.deepcopy(self.first))
        row = self.row()
        self.assertEqual((row["coverage"], row["seen"]), ("incomplete", 2))
        self.assertIn("duplicate_context", row["gaps"])
        self.assertEqual(sum(c["failed"] for c in row["contexts"]), 1)
        self.assertIsNone(row["missing"])
        self.check["conclusion"] = "SUCCESS"
        with self.assertRaises(ValueError):
            self.row()

    def test_matched_counts_do_not_prove_continuity(self):
        for target, field, value in [
            (self.last, "after", "other"),
            (connection(self.last)["pageInfo"], "endCursor", "first"),
            (connection(self.last)["pageInfo"], "hasNextPage", None),
            (connection(self.first), "totalCount", 3),
            (commit(self.last)["statusCheckRollup"], "state", "SUCCESS"),
            (self.status, "state", None),
            (self.check, "id", None),
            (connection(self.last), "nodes", [None]),
        ]:
            with self.subTest(field=field):
                original = target[field]
                target[field] = value
                row = self.row()
                self.assertEqual(row["coverage"], "incomplete")
                self.assertTrue(row["contexts"][0]["failed"])
                target[field] = original

    def test_printable_relative_annotation_paths(self):
        annotations = self.check["annotations"]
        annotations.update(totalCount=1, pageInfo=dict(hasNextPage=False))
        for path in ("@internal/widget/src/index.ts", "lib/c++/widget.cpp", "src/[id]/view.ts"):
            with self.subTest(path=path):
                annotations["nodes"][0]["path"] = path
                saved = self.row()["contexts"][0]["annotations"]
                self.assertEqual(saved["coverage"], "complete")
                self.assertEqual(saved["locations"][0]["path"], path)

    def test_redacted_annotations_and_untrusted_text(self):
        self.check.update(text="omitted", summary="omitted", detailsUrl=self.check["detailsUrl"] + "?omitted")
        self.status.update(description="omitted", targetUrl="omitted")
        self.last["errors"] = [dict(message="omitted")]
        annotation = self.check["annotations"]["nodes"][0]
        annotation.update(path="../omitted", message="omitted", rawDetails="omitted", title="omitted")
        row = self.row()
        self.assertNotIn("omitted", json.dumps(row))
        check = row["contexts"][0]
        self.assertIsNone(check["attempt_url"])
        self.assertIsNone(check["annotations"]["locations"][0]["path"])
        self.assertEqual(check["annotations"]["locations"][0]["start"]["line"], 9)
        for value, expected in [
            (None, "unknown"),
            (dict(totalCount=1, nodes=dict(path="src/widget.py")), "incomplete"),
            (dict(totalCount=1, nodes=[None], pageInfo=dict(hasNextPage=False)), "incomplete"),
            (dict(totalCount=0, nodes=[], pageInfo=dict(hasNextPage=False)), "complete"),
        ]:
            self.check["annotations"] = value
            item = self.row()["contexts"][0]
            self.assertEqual(item["annotations"], dict(coverage=expected, locations=[]))
            self.assertTrue(item["failed"])

    def test_status_failure_and_pending_check_are_distinct(self):
        self.status["state"] = "ERROR"
        self.check.update(status="QUEUED", conclusion=None,
                          detailsUrl="https://github.com/example/other/actions/runs/8/job/32")
        check, status = self.row()["contexts"]
        self.assertIsNone(check["attempt_url"])
        self.assertIsNone(check["failed"])
        self.assertTrue(status["failed"])

    def test_rollup_needs_repository_scope(self):
        del self.data["repositories"]["p1"]["name_with_owner"]
        with self.assertRaisesRegex(ValueError, "invalid coverage export"):
            replay(self.data)

    def test_future_read_is_rejected(self):
        self.reads["rollup"]["at"] = 121
        with self.assertRaises(ValueError):
            replay(self.data)
