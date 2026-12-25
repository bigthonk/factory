import contextlib
import io
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import inventory

HERE = Path(__file__).parent
EXAMPLE = inventory.EXAMPLE.read_text(encoding="utf-8")
BLANK = inventory.WORKSHEET.read_text(encoding="utf-8")
EVENTS = [json.loads(line) for line in
          (HERE / "example-events.jsonl").read_text(encoding="utf-8").splitlines()]
STAGES = ["Intake", "Claims", "Worktrees", "Provider choice", "Retry", "Review", "Merge", "Recovery"]


def swap(text, old, new):
    if text.count(old) != 1:
        raise AssertionError(f"expected one copy of {old!r}")
    return text.replace(old, new)


def finding(result, name):
    row = next(row for row in result["transitions"] if row["id"] == name)
    return row["finding"]["owner"], row["finding"]["action"]


class WorksheetTests(unittest.TestCase):
    def test_every_stage_has_transitions(self):
        stages = {}
        for heading, _, _ in inventory.sections(BLANK):
            if heading.startswith("## "):
                stage = heading[3:]
            elif heading.startswith("### "):
                stages.setdefault(stage, []).append(heading)
        self.assertEqual(list(stages), STAGES)

    def test_blank_worksheet_is_all_unknown(self):
        result = inventory.export(BLANK)
        self.assertEqual({finding(result, row["id"]) for row in result["transitions"]},
                         {("unknown", "unknown")})

    def test_readme_counts_transitions(self):
        readme = (HERE / "README.md").read_text(encoding="utf-8")
        self.assertIn(f"{len(inventory.template()[2])} transitions", readme)


class ExampleTests(unittest.TestCase):
    def setUp(self):
        self.result = inventory.export(EXAMPLE)
        self.events = {event["id"]: event for event in EVENTS}

    def one(self, issue, kind, **fields):
        found = [event for event in EVENTS if event["issue"] == issue and event["kind"] == kind
                 and all(event.get(key) == value for key, value in fields.items())]
        self.assertEqual(len(found), 1)
        return found[0]

    def test_committed_export_is_current(self):
        committed = (HERE / "example-export.json").read_text(encoding="utf-8")
        self.assertEqual(committed, json.dumps(self.result, indent=2) + "\n")

    def test_events_extend_the_starter_shape(self):
        self.assertEqual(len(self.events), len(EVENTS))
        minutes = [event["minute"] for event in EVENTS]
        self.assertEqual(minutes, sorted(minutes))
        for event in EVENTS:
            self.assertIs(type(event["minute"]), int)
            self.assertTrue(all(type(event[key]) is str for key in ("id", "issue", "kind")))

    def cited(self):
        lines = next(lines for heading, _, lines in inventory.sections(EXAMPLE) if heading == "## Evidence")
        cited = {}
        for _, (key, kind, _, kept) in inventory.table(lines, 0, inventory.EVIDENCE_HEADER):
            cited[key] = [self.events[name] for name in re.findall(r"\be\d+\b", kept)]
            self.assertEqual(bool(cited[key]), kind in ("event log", "code host record"))
        return cited

    def test_cited_events_show_what_the_evidence_says(self):
        passed = dict(kind="passed", actor="code host")
        asked = dict(kind="review requested", actor="scheduler", by="checks passed")
        claimed = dict(kind="claimed", actor="scheduler", client="default", model="default",
                       choice_rule="fixed default")
        started = dict(kind="started", actor="worker")
        beat = dict(kind="heartbeat", actor="worker")
        c2, c3 = dict(change="C-2", revision="c2r1"), dict(change="C-3", revision="c3r1")
        expected = {
            "E3": [dict(kind="selected", actor="scheduler", by="label")] * 2,
            "E5": [dict(claimed, attempt=attempt) for attempt in (1, 1, 1, 2)],
            "E7": [dict(started, attempt=attempt, worktree=worktree, base="main")
                   for attempt, worktree in ((1, "w1"), (1, "w2"), (2, "w4"))],
            "E8": [dict(started, issue="L-3", attempt=1, worktree="w3", base="C-2")],
            "E10": [dict(passed, **c2), dict(asked, **c2), dict(passed, **c3), dict(asked, **c3)],
            "E11": [dict(started, issue="L-2", attempt=1, worktree="w2"),
                    dict(c2, id="e13", kind="finding", actor="reviewer"),
                    dict(kind="pushed", actor="worker", attempt=1, worktree="w2", change="C-2",
                         revision="c2r2", fixes="e13")],
            "E12": [dict(kind="approved", actor="reviewer", change="C-2", revision="c2r2"),
                    dict(kind="merged", change="C-3", into="C-2", result="c2r3"),
                    dict(kind="approval accepted", actor="code host", change="C-2", revision="c2r3",
                         approval="c2r2")],
            "E15": [dict(beat, attempt=1), dict(kind="stall reported", actor="person", attempt=1,
                                                by="manual check", claim="held"),
                    dict(kind="released", actor="person", attempt=1)],
        }
        cited = self.cited()
        for key, facts in expected.items():
            self.assertEqual(len(cited[key]), len(facts), key)
            for event, fact in zip(cited[key], facts):
                self.assertEqual({name: event.get(name) for name in fact}, fact, key)
        for event in cited["E6"]:
            self.assertIn((event["kind"], event["actor"]), {("claimed", "scheduler"), ("heartbeat", "worker")})

    def test_observed_owners_appear_in_cited_events(self):
        parts = inventory.sections(EXAMPLE)
        cited = self.cited()
        checked = 0
        for heading, _, lines in parts:
            if not heading.startswith("### "):
                continue
            for _, (view, owner, _, keys) in inventory.table(lines, 0, inventory.VIEW_HEADER):
                if view == "Observed" and owner != "unknown":
                    actors = {event["actor"] for key in keys.split(", ") for event in cited[key]}
                    self.assertIn(owner, actors, heading)
                    checked += 1
        self.assertGreater(checked, 0)

    def test_intended_answers_come_from_the_invented_policy(self):
        rules = {}
        for source, name in (("E1", "## Team guide"), ("E2", "## Scheduler settings")):
            lines = next(lines for heading, _, lines in inventory.sections(EXAMPLE) if heading == name)
            for _, line in lines:
                if line.startswith("- "):
                    key, rule = re.fullmatch(r"- `([a-z.]+)`: (.+)", line).groups()
                    self.assertNotIn(key, rules)
                    rules[key] = source, rule
        for heading, _, lines in inventory.sections(EXAMPLE):
            if heading.startswith("### "):
                _, owner, action, cited = inventory.table(lines, 0, inventory.VIEW_HEADER)[0][1]
                with self.subTest(heading):
                    if action in ("unknown", "no policy"):
                        self.assertNotIn(heading[4:], rules)
                        continue
                    source, rule = rules.pop(heading[4:])
                    self.assertEqual(cited, source)
                    self.assertEqual(inventory.codes(rule), [action])
                    if owner == "no policy":
                        self.assertIn("does not say whose", rule)
                    else:
                        self.assertIn(owner, rule)
        self.assertEqual(rules, {})

    def test_only_the_stalled_claim_outlived_its_expiry(self):
        expires, late = {}, []
        for event in EVENTS:
            issue, minute = event["issue"], event["minute"]
            if issue in expires and minute > expires[issue]:
                late.append(event["kind"])
            if event["kind"] in ("claimed", "heartbeat"):
                self.assertEqual(event["expires"], minute + 15)
                expires[issue] = event["expires"]
            elif event["kind"] in ("opened", "released"):
                expires.pop(issue)
        self.assertEqual(late, ["stall reported", "released"])
        self.assertGreater(expires["L-1"], 95)

    def test_readme_shows_a_real_example_event(self):
        readme = (HERE / "README.md").read_text(encoding="utf-8")
        shown = [json.loads(line) for line in readme.splitlines() if line.startswith('{"')]
        self.assertEqual(shown, [self.one("L-3", "merged")])
        extra = {key for event in EVENTS for key in event} - {"id", "issue", "minute", "kind"}
        listed = readme.split("then adds ")[1].split(" where they apply")[0]
        self.assertEqual(set(re.findall(r"`(\w+)`", listed)), extra)

    def test_stalled_worker_was_released_by_hand(self):
        last = max(event["minute"] for event in EVENTS
                   if event["kind"] == "heartbeat" and event["issue"] == "L-1" and event["attempt"] == 1)
        self.assertEqual(last, 12)
        self.assertEqual(self.one("L-1", "stall reported", actor="person", claim="held")["minute"], 63)
        self.assertEqual(self.one("L-1", "released", actor="person")["minute"], 64)
        self.one("L-1", "claimed", actor="scheduler", attempt=2, by="automatic retry")
        self.one("L-1", "started", attempt=2, inherits="nothing")
        self.assertEqual(finding(self.result, "recovery.release"), ("differs", "differs"))
        self.assertEqual(finding(self.result, "recovery.fence"), ("not observed", "not observed"))

    def test_stacked_change_was_done_before_it_landed(self):
        self.one("L-3", "selected", actor="person", by="hand", needs="L-2",
                 override="started before L-2 landed")
        stacked = self.one("L-3", "merged", actor="person")
        landed = self.one("L-2", "merged", actor="person", into="main")
        self.assertEqual((stacked["into"], stacked["result"]), (landed["change"], landed["revision"]))
        self.assertEqual(landed["minute"] - self.one("L-3", "closed", actor="scheduler", by="C-3 merged")["minute"], 12)
        self.assertNotEqual(self.one("L-2", "approved")["revision"], landed["revision"])
        self.assertEqual(finding(self.result, "merge.complete"), ("matches", "differs"))
        accepted = self.one("L-2", "approval accepted", actor="code host")
        self.assertEqual((accepted["approval"], accepted["revision"]), ("c2r2", landed["revision"]))
        self.assertEqual(finding(self.result, "review.bind"), ("matches", "differs"))

    def test_merging_does_not_show_permission(self):
        self.assertEqual(finding(self.result, "merge.approve"), ("not observed", "not observed"))


class FindingTests(unittest.TestCase):
    def test_every_documented_finding(self):
        cases = {
            "matches": ("a", ["a", "a"]),
            "differs": ("a", ["b", "unknown"]),
            "mixed": ("a", ["a", "b"]),
            "partly observed": ("a", ["a", "unknown"]),
            "unwritten": ("no policy", ["a"]),
            "not observed": ("a", ["unknown"]),
            "policy unknown": ("unknown", ["a"]),
            "unknown": ("unknown", ["unknown"]),
            "compare by hand": ("other", ["other", "a"]),
        }
        for expected, (intended, seen) in cases.items():
            self.assertEqual(inventory.compare(intended, seen), expected)
        self.assertEqual(inventory.compare("no policy", ["unknown"]), "not observed")
        self.assertEqual(inventory.compare("other", ["a"]), "differs")
        readme = (HERE / "README.md").read_text(encoding="utf-8")
        table = readme.split("## Read the findings")[1].split("##")[0]
        self.assertEqual(re.findall(r"^\| `([^`]+)`", table, re.M), list(cases))


class RedactionTests(unittest.TestCase):
    CANARY = "PRIVATE-CANARY"

    def test_free_text_never_reaches_the_export(self):
        text = re.sub(r"(?m)^((?:Installation|Observation window|Tasks traced|Notes|Open question):).*",
                      rf"\1 {self.CANARY}", EXAMPLE)
        text = re.sub(r"(?m)^(\| E\d+ \| [^|]+ \|).*", rf"\1 {self.CANARY} | {self.CANARY} |", text)
        text = text.replace("## What happened", f"## {self.CANARY}\n\n{self.CANARY}")
        self.assertGreater(text.count(self.CANARY), 80)
        self.assertEqual(inventory.export(text), inventory.export(EXAMPLE))

    def test_export_uses_only_published_words(self):
        vocabulary, _, transitions = inventory.template()
        kinds = set(vocabulary["Records"] + vocabulary["Statements"])
        for row, (name, _, choices) in zip(inventory.export(EXAMPLE)["transitions"], transitions):
            self.assertEqual(row["id"], name)
            for view in [row["intended"]] + row["observed"]:
                self.assertEqual(set(view), {"owner", "action", "evidence"})
                self.assertIn(view["owner"], vocabulary["Owners"] + ["unknown", "no policy"])
                self.assertIn(view["action"], choices + ["unknown", "no policy"])
                self.assertLessEqual(set(view["evidence"]), kinds)

    def test_repeated_behavior_is_not_counted(self):
        row = "| Observed | worker | heartbeat | E6 |\n"
        self.assertEqual(inventory.export(swap(EXAMPLE, row, row * 3)), inventory.export(EXAMPLE))

    def test_errors_do_not_quote_the_worksheet(self):
        edits = [
            ("| Observed | worker | heartbeat | E6 |", f"| Observed | {self.CANARY} | heartbeat | E6 |"),
            ("| Observed | worker | heartbeat | E6 |", f"| Observed | worker | {self.CANARY} | E6 |"),
            ("| Observed | worker | heartbeat | E6 |", f"| Observed | worker | heartbeat | {self.CANARY} |"),
            ("| Observed | worker | heartbeat | E6 |", f"| {self.CANARY} | worker | heartbeat | E6 |"),
            ("### claim.renew", f"### {self.CANARY}"),
            ("Basis: fictional", f"Basis: {self.CANARY}"),
            ("| E6 | event log |", f"| E6 | {self.CANARY} |"),
            ("| E6 | event log |", f"| {self.CANARY} | event log |"),
        ]
        for old, new in edits:
            with self.subTest(new=new), tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / "copy.md"
                path.write_text(swap(EXAMPLE, old, new), encoding="utf-8")
                with self.assertRaises(SystemExit) as caught, \
                        contextlib.redirect_stdout(io.StringIO()) as printed:
                    inventory.main(["export", str(path)])
                self.assertRegex(str(caught.exception), r"line \d+")
                self.assertNotIn(self.CANARY, str(caught.exception))
                self.assertEqual(printed.getvalue(), "")


class CompareCommandTests(unittest.TestCase):
    """Run the shell block that compare.md tells operators to paste."""
    EARLIER = {"old.json": "earlier old export\n", "new.json": "earlier new export\n"}
    INVALID = swap(EXAMPLE, "| Observed | worker | heartbeat | E6 |", "| Observed | worker | heartbeat | E99 |")

    def compare(self, old, new, earlier):
        """Return the exit status, how often diff ran, and the files left beside the worksheets."""
        block, = re.findall(r"(?ms)^```sh\n(.*?)^```$", (HERE / "compare.md").read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            tool, private, wrappers = root / "docs/inventory", root / ".local", root / "bin"
            for path in (tool, private, wrappers):
                path.mkdir(parents=True)
            for name in ("inventory.py", "worksheet.md"):
                shutil.copy(HERE / name, tool)
            worksheets = {"inventory.md": old, "replacement.md": new}
            for name, text in {**worksheets, **earlier}.items():
                (private / name).write_text(text, encoding="utf-8")
            wrapper = wrappers / "diff"
            wrapper.write_text(f'#!/bin/sh\necho run >> "$DIFF_LOG"\nexec "{shutil.which("diff")}" "$@"\n',
                               encoding="utf-8")
            wrapper.chmod(0o755)
            log = root / "diff.log"
            env = {**os.environ, "DIFF_LOG": str(log), "PATH": f"{wrappers}{os.pathsep}{os.environ['PATH']}"}
            done = subprocess.run(["sh", "-c", block], cwd=root, env=env, stdin=subprocess.DEVNULL,
                                  capture_output=True, text=True)
            runs = len(log.read_text(encoding="utf-8").splitlines()) if log.exists() else 0
            left = {path.name: path.read_text(encoding="utf-8") if path.is_file() else None
                    for path in private.iterdir() if path.name not in worksheets}
            return done, runs, left

    def test_a_failed_export_keeps_earlier_files_and_is_never_compared(self):
        pairs = {"old": (self.INVALID, EXAMPLE), "new": (EXAMPLE, self.INVALID),
                 "both": (self.INVALID, self.INVALID)}
        for invalid, (old, new) in pairs.items():
            for earlier in (self.EARLIER, {}):
                with self.subTest(invalid=invalid, earlier=bool(earlier)):
                    done, runs, left = self.compare(old, new, earlier)
                    self.assertNotEqual(done.returncode, 0)
                    self.assertIn("worksheet not accepted", done.stderr)
                    self.assertEqual(done.stdout, "")
                    self.assertEqual(runs, 0)
                    self.assertEqual(left, earlier)

    def test_valid_exports_are_published_and_compared(self):
        changed = swap(EXAMPLE, "| Observed | worker | heartbeat | E6 |", "| Observed | person | heartbeat | E6 |")
        for new, status in ((EXAMPLE, 0), (changed, 1)):
            with self.subTest(status=status):
                done, runs, left = self.compare(EXAMPLE, new, self.EARLIER)
                self.assertEqual((done.returncode, done.stderr, runs), (status, "", 1))
                self.assertEqual(bool(done.stdout), bool(status))
                self.assertEqual({name: json.loads(text) for name, text in left.items()},
                                 {"old.json": inventory.export(EXAMPLE), "new.json": inventory.export(new)})


class ValidationTests(unittest.TestCase):
    ROW = "| Observed | worker | heartbeat | E6 |"

    def rejected(self, rule, old, new):
        with self.assertRaisesRegex(inventory.WorksheetError, rule):
            inventory.export(swap(EXAMPLE, old, new))

    def test_policy_cannot_support_an_observation(self):
        for source in ("E1", "E2", "none"):
            self.rejected("must cite a record", self.ROW, f"| Observed | worker | heartbeat | {source} |")

    def test_a_record_cannot_support_policy(self):
        for source in ("E6", "none"):
            self.rejected("must cite a statement", "| Intended | worker | heartbeat | E2 |",
                          f"| Intended | worker | heartbeat | {source} |")

    def test_no_policy_is_not_an_observation(self):
        self.rejected("owner is not", self.ROW, "| Observed | no policy | heartbeat | E6 |")

    def test_unknown_needs_an_open_question(self):
        self.rejected("open question", "Open question: Who is told when a change reaches the limit?",
                      "Open question: none")

    def test_other_needs_notes(self):
        self.rejected("explain 'other'", self.ROW, "| Observed | worker | other | E6 |")

    def test_choices_cannot_be_widened_in_a_copy(self):
        self.rejected("must match worksheet.md", "`heartbeat` `fixed deadline`",
                      "`heartbeat` `private word` `fixed deadline`")

    def test_transitions_cannot_be_dropped_or_repeated(self):
        start, end = EXAMPLE.index("### recovery.reopen"), len(EXAMPLE)
        for text in (EXAMPLE[:start], EXAMPLE + EXAMPLE[start:end]):
            with self.assertRaisesRegex(inventory.WorksheetError, "headings from"):
                inventory.export(text)
        middle = EXAMPLE[EXAMPLE.index("### claim.renew"):EXAMPLE.index("### claim.release")]
        self.rejected("expected the heading '### claim.renew'", middle, "")

    def test_rows_and_evidence_are_well_formed(self):
        self.rejected("Observed rows", self.ROW + "\n", "")
        self.rejected("needs 4 cells", self.ROW, "| Observed | worker | heartbeat |")
        self.rejected("cite listed", self.ROW, "| Observed | worker | heartbeat | E99 |")
        self.rejected("unique ID", "| E7 | event log |", "| E6 | event log |")
        for hidden in (f"<!-- {self.ROW} -->", self.ROW + "\n\n<table>", self.ROW + "\n\n```"):
            self.rejected("HTML, comments", self.ROW, hidden)

    def test_a_displayed_row_is_never_skipped(self):
        bare = self.ROW.strip("| ")
        for lost in (bare, bare + " |", "| " + bare, "> " + self.ROW):
            for new in (lost, self.ROW + "\n" + lost, self.ROW + "\n\n" + lost):
                with self.subTest(new=new):
                    self.rejected(r"use \| only", self.ROW, new)
        table = "| View | Owner | Action | Evidence |\n| --- | --- | --- | --- |\n" + self.ROW
        for before in ("### claim.release", "### intake.select"):
            for extra in ("#### More", "## Claims", before):
                self.rejected("expected the heading", before, f"{extra}\n\n{table}\n\n{before}")
            self.rejected("first column", before, f" {before}\n\n{table}\n\n{before}")
        self.rejected("nothing between", "## Intake", "## Intake\n\n" + table)
        for level in ("#", "##", "###", "####"):
            self.rejected("under their stage", "## Intake",
                          f"{level} **intake.select**\n\n{table}\n\n## Intake")
        for early in (table, table.replace("| View", "| **View**").replace("Observed", "**Observed**"),
                      self.ROW.strip("| ")):
            self.rejected("under their own headings", "## Intake", f"## More\n\n{early}\n\n## Intake")
        self.rejected("first column", self.ROW, self.ROW + "\n  " + self.ROW)
        for new in (self.ROW + "\nObserved", "\n" + self.ROW):
            self.rejected("keep table rows together", self.ROW, new)

    def test_shifted_or_broken_columns_are_rejected(self):
        for new in ("|" + self.ROW, self.ROW + "|"):
            self.rejected("needs 4 cells", self.ROW, new)
        self.rejected(r"use \| only", self.ROW, "| Observed | worker | heartbeat \\| E6 |")
        self.rejected(r"use \| only", self.ROW, "text\u2028" + self.ROW)
        header = "| ID | Kind | What it shows | Kept at |\n"
        for rule in ("| --- | --- | | --- |", "| --- | --- | --- |", "| --- | --- | x | --- |"):
            self.rejected("original table header", header + "| --- | --- | --- | --- |", header + rule)


if __name__ == "__main__":
    unittest.main()
