import json
import os
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import reader
from fixture import FixtureTransport, load, stop_after
from outcomes import reconstruct
from reader import Checkpoint, Interrupted, Response, Unreadable, references, sync

HERE = Path(__file__).parent


class ReaderCase(unittest.TestCase):
    def setUp(self):
        # These tests lose a process, not power, so they skip the slow flush to disk.
        flush = mock.patch.object(reader.os, "fsync")
        flush.start()
        self.addCleanup(flush.stop)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "state.json"
        self.data = load()
        self.now = 1000

    def sync(self, transport):
        """Read as a new process would: only the file carries over."""
        return sync(transport, Checkpoint(self.path, self.data["repository"]), lambda: self.now)

    def state(self):
        return Checkpoint(self.path, self.data["repository"]).load()

    def clean(self, data=None):
        """Return the snapshot and request count of a read with no faults."""
        transport = FixtureTransport(data or self.data)
        with tempfile.TemporaryDirectory() as directory:
            checkpoint = Checkpoint(Path(directory) / "state.json", self.data["repository"])
            self.assertEqual(sync(transport, checkpoint, lambda: 0).status, "complete")
            return checkpoint.load()["snapshot"], len(transport.requests)


class RestartTests(ReaderCase):
    def test_restart_after_every_request(self):
        expected, total = self.clean()
        for count in range(total):
            with self.subTest(stopped_after=count):
                self.path.unlink(missing_ok=True)
                self.assertEqual(self.sync(FixtureTransport(self.data, faults=stop_after(count))).status, "interrupted")
                self.assertIsNone(self.state()["snapshot"])
                second = FixtureTransport(self.data)
                self.assertEqual(self.sync(second).status, "complete")
                self.assertEqual(self.state()["snapshot"], expected)
                self.assertEqual(count + len(second.requests), total)

    def test_crash_before_every_checkpoint_write(self):
        expected, _ = self.clean()
        real, attempt = os.replace, 0
        while True:
            self.path.unlink(missing_ok=True)
            writes = iter(range(attempt + 1))

            def replace(source, target):
                if next(writes) == attempt:
                    raise OSError("crash")
                real(source, target)

            with self.subTest(write=attempt), mock.patch.object(reader.os, "replace", replace):
                try:
                    self.sync(FixtureTransport(self.data))
                    break
                except OSError:
                    pass
            self.assertEqual(self.sync(FixtureTransport(self.data)).status, "complete")
            self.assertEqual(self.state()["snapshot"], expected)
            attempt += 1
        self.assertGreater(attempt, 40)

    def test_duplicated_pages(self):
        expected, total = self.clean()
        transport = FixtureTransport(self.data, repeat=3)
        self.assertEqual(self.sync(transport).status, "complete")
        self.assertGreater(len(transport.requests), total)
        self.assertEqual(self.state()["snapshot"], expected)

    def test_second_read_does_not_double_count(self):
        self.sync(FixtureTransport(self.data))
        first = self.state()["snapshot"]
        self.sync(FixtureTransport(self.data))
        self.assertEqual(self.state()["snapshot"], first)
        self.assertEqual(sum(reconstruct(first)["summary"].values()), 10)

    def test_last_snapshot_survives_until_the_next_is_whole(self):
        self.sync(FixtureTransport(self.data))
        first = self.state()["snapshot"]
        self.data["lists"]["commits"] = [{"sha": "root"}]  # A rewritten branch loses its merges.
        self.sync(FixtureTransport(self.data, faults=stop_after(20)))
        self.assertEqual(self.state()["snapshot"], first)
        self.sync(FixtureTransport(self.data))
        self.assertEqual(list(self.state()["snapshot"]["commits"]["items"]), ["root"])

    def test_checkpoint_is_not_shared_or_guessed(self):
        self.sync(FixtureTransport(self.data))
        with self.assertRaises(Unreadable):
            Checkpoint(self.path, "example/other").load()
        for text in ("{", "[]", '{"version": 99}'):
            self.path.write_text(text)
            with self.assertRaises(Unreadable):
                self.state()


class LimitTests(ReaderCase):
    def limited(self, response, resume_after):
        self.path.unlink(missing_ok=True)
        self.now = 1000
        transport = FixtureTransport(self.data, faults={7: response})
        result = self.sync(transport)
        self.assertEqual(result, ("rate_limited", 7, resume_after))
        self.now = resume_after - 1
        self.assertEqual(self.sync(transport), ("rate_limited", 0, resume_after))
        self.now = resume_after
        self.assertEqual(self.sync(transport).status, "complete")
        self.assertEqual(self.state()["snapshot"], self.clean()[0])
        self.assertEqual(len(transport.requests), self.clean()[1] + 1)

    def test_waits_then_continues(self):
        self.limited(Response(429, {"retry-after": "30"}, {}), 1030)
        self.limited(Response(403, {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "4000"}, {}), 4000)
        self.limited(Response(429, {}, {}), 1060)
        self.limited(Response(429, {"retry-after": "Thu, 01 Jan 2026 00:00:00 GMT"}, {}), 1060)
        self.limited(Response(403, {"x-ratelimit-remaining": "0"}, {}), 1060)
        self.limited(Response(403, {}, {"message": "You have exceeded a secondary rate limit"}), 1060)

    def test_server_error_keeps_position(self):
        self.assertEqual(self.sync(FixtureTransport(self.data, faults={7: Response(502, {}, None)})).status, "interrupted")
        self.assertEqual(self.sync(FixtureTransport(self.data)).requests, self.clean()[1] - 6)

    def test_refusal_is_not_a_rate_limit(self):
        with self.assertRaises(Unreadable):
            self.sync(FixtureTransport(self.data, faults={2: Response(403, {"x-ratelimit-remaining": "9"}, {})}))

    def test_refused_checks_become_a_gap(self):
        class NoChecks(FixtureTransport):
            def get(self, url):
                return Response(403, {}, {}) if "check-runs" in url else super().get(url)

        self.assertEqual(self.sync(NoChecks(self.data)).status, "complete")
        rows = reconstruct(self.state()["snapshot"])["pulls"].values()
        self.assertEqual({row["checks"]["verdict"] for row in rows}, {"unknown"})


class PageTests(ReaderCase):
    def test_newer_copy_of_an_item_wins(self):
        rows = self.data["lists"]["issues"]
        newer = dict(rows[0], state="open", updated_at="2026-02-01T00:00:00Z")
        for copies in ([rows[0], newer], [newer, rows[0]]):
            self.data["lists"]["issues"] = copies + rows[1:]
            self.assertEqual(self.clean()[0]["issues"]["items"]["1"]["state"], "open")

    def test_conflicting_event_is_refused(self):
        rows = self.data["lists"]["issues/events"]
        rows.append(dict(rows[0], created_at="2026-02-01T00:00:00Z"))
        with self.assertRaises(Unreadable):
            self.sync(FixtureTransport(self.data))
        rows.pop()
        self.assertEqual(self.sync(FixtureTransport(self.data)).status, "complete")

    def test_looping_pages_are_refused(self):
        class Loop(FixtureTransport):
            def get(self, url):
                response = super().get(url)
                if "/issues?" in url:
                    response.headers["link"] = '<%s>; rel="next"' % url
                return response

        with self.assertRaises(Unreadable):
            self.sync(Loop(self.data))

    def test_malformed_page_is_refused(self):
        for body in ({}, [{}], [None], None):
            with self.subTest(body=body), self.assertRaises(Unreadable):
                self.sync(FixtureTransport(self.data, faults={2: Response(200, {}, body)}))

    def test_short_lists_are_marked_incomplete(self):
        self.data["lists"]["pulls/11/commits"] = [{"sha": "c%d" % n} for n in range(250)]
        snapshot = self.clean()[0]
        self.assertFalse(snapshot["pulls/11/commits"]["complete"])
        self.assertTrue(snapshot["pulls/12/commits"]["complete"])

        class Short(FixtureTransport):
            def get(self, url):
                response = super().get(url)
                if "check-runs" in url:
                    response.body["total_count"] += 1
                return response

        self.data = load()
        self.sync(Short(self.data))
        self.assertFalse(self.state()["snapshot"]["commits/head-11/check-runs"]["complete"])

    def test_people_and_prose_are_not_stored(self):
        for rows in self.data["lists"].values():
            for row in rows:
                row.update(user={"login": "PRIVATE"}, actor={"login": "PRIVATE"}, title="PRIVATE")
        self.data["lists"]["pulls"][0]["body"] += "\nPRIVATE"
        self.sync(FixtureTransport(self.data))
        self.assertNotIn("PRIVATE", self.path.read_text())


class ReferenceTests(unittest.TestCase):
    def check(self, text, closes=(), mentions=(), replaces=()):
        self.assertEqual(references(text, "example/widgets"),
                         {"closes": list(closes), "mentions": list(mentions), "replaces": list(replaces)}, text)

    def test_keywords(self):
        self.check("Closes #1, fixes: #2 and RESOLVED example/widgets#3", closes=[1, 2, 3])
        self.check("Fixes https://github.com/example/widgets/issues/4 and closes GH-5", closes=[4, 5])
        self.check("Closes #1, #2. Refs #3", closes=[1], mentions=[2, 3])
        self.check("Supersedes #8. Closes #1. See #1", closes=[1], replaces=[8])
        self.check(None)

    def test_text_that_is_not_a_reference(self):
        self.check("other/repo#1 closes other/repo#2 https://github.com/other/repo/issues/3")
        self.check("prefix#1 #2nd &#39; path/#4 #0 example/widgets/x#5")
        self.check("enclosed #1 prefix-fix #2", mentions=[1, 2])

    def test_code_and_comments_are_ignored(self):
        self.check("<!-- Closes #1 --> `Closes #2`\n```\nCloses #3\n```\nCloses #4", closes=[4])
        self.check("<!-- Closes #1")
        self.check("```\r\nCloses #3\r\n```\r\nCloses #4", closes=[4])
        self.check("Closes `the bug` #5", mentions=[5])
        self.check("```x``` is fixed.\nCloses #1", closes=[1])
        self.check("- ```sh\n  Closes #2\n  ```\n\nCloses #1", closes=[1])
        self.check("> ~~~\n> Closes #2\n> ~~~\n\nCloses #1", closes=[1])


class OfflineTests(ReaderCase):
    def run_cli(self, *arguments):
        # An empty environment carries no token, proxy or home directory.
        return subprocess.run([sys.executable, str(HERE / "run.py"), *arguments], env={},
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)

    def test_no_network_is_used(self):
        with mock.patch.object(socket, "socket", side_effect=AssertionError("network used")):
            self.assertEqual(self.sync(FixtureTransport(self.data)).status, "complete")

    def test_commands_agree(self):
        clean = self.run_cli()
        self.assertEqual(clean.returncode, 0, clean.stderr)
        faults = self.run_cli("--faults")
        self.assertIn("rate_limited", faults.stderr)
        self.assertIn("interrupted", faults.stderr)
        self.assertEqual(faults.stdout, clean.stdout)
        stopped = self.run_cli("--state", str(self.path), "--stop-after", "5")
        self.assertEqual((stopped.returncode, stopped.stdout), (75, ""))
        resumed = self.run_cli("--state", str(self.path))
        self.assertEqual(resumed.stdout, clean.stdout)
        self.assertEqual(json.loads(clean.stdout)["summary"]["landed"], 5)


if __name__ == "__main__":
    unittest.main()
