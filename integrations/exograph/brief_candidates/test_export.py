"""Offline integration tests for revision-bound briefing export and preview diff."""
import io
import json
import os
import stat
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import asdict, replace
from pathlib import Path
from unittest.mock import patch

from integrations.exograph.audit_export import opaque
from integrations.exograph.audit_export.export import assemble
from integrations.exograph.brief_candidates import Access, Review, Scope, Support, propose
from integrations.exograph.brief_candidates.__main__ import ACCESS, FIX, LIMIT, REVISION, example
from integrations.exograph.brief_candidates.export import (
    ENTRY_KIND,
    MANIFEST_KIND,
    demo,
    entry_id,
    export_briefings,
    main,
    serialize_request,
)
from integrations.exograph.reconciliation.reader import Located, located, locator
from integrations.exograph.worker_write.record import build, sha256
from metrics.handoff_audit import inputs


def _synthetic_secret_tag():
    """Build a secret-shaped negative-test token at runtime without a literal in source."""
    return "".join(("sk", "-", "a1b2" * 5))


def _project_fixture(folder, project, *, saved=None, context=None, scope=None,
                     now=10, server=ACCESS.server, vault=ACCESS.vault,
                     repository=ACCESS.repository):
    """Build an isolated audit export and args for one project, reusing a note if given."""
    seed = folder / f"seed-{project}"
    seed.mkdir(parents=True, exist_ok=True)
    _, base_args = example(seed)
    if saved is None:
        saved, = base_args["records"]
        base_facts = next(iter(base_args["support"].values()))
        context = base_facts.context
        scope = base_args["rules"]["buffer"]
    else:
        assert context is not None and scope is not None

    access = Access(True, project, repository, server, vault)
    evidence = locator(saved)
    name = opaque(project, evidence)
    work = folder / f"proj-{project}"
    work.mkdir(parents=True, exist_ok=True)

    def write(label, rows):
        p = work / label
        p.write_text(
            "".join(json.dumps(dict(project=project, issue="8", **row)) + "\n" for row in rows),
            encoding="ascii",
        )
        return p

    job = write("job.jsonl", [
        dict(id="start", minute=1, kind="started", attempt="second"),
        dict(id="stop", minute=5, kind="stopped", attempt="second"),
        dict(id="land", minute=6, kind="landed", change="patch"),
        dict(id="accept", minute=7, kind="accepted", changes=["patch"]),
    ])
    memory = write("memory.jsonl", [
        dict(id="assign", minute=1, kind="assigned", attempt="second", memory="on",
             worker="reader", task="fix", model="sample", size="small", risk="low"),
        dict(id="snapshot", minute=1, kind="available", attempt="second", evidence=[evidence]),
    ])
    observations = write("observations.jsonl", [
        dict(id="use", minute=8, kind="handoff", attempt="second", evidence=evidence,
             writer=context.actor, actions=[
                 dict(id="edit", minute=4, change="patch", superseded=False,
                      check=dict(minute=8, by="checker", retained=True))]),
    ])
    bundle, _ = assemble(
        project=project, start=0, end=10, as_of=10,
        job=job, memory_log=memory, observations=observations,
    )
    export_path = work / "export.json"
    export_path.write_text(json.dumps(bundle), encoding="ascii")
    facts = Support(sha256(asdict(saved)), context, control=False, current=True, conflicted=False)
    args = dict(
        access=access, now=now, records=(saved,), support={name: facts},
        rules={saved.candidate["topic"]: scope}, decisions={},
    )
    return export_path, args, name


class BriefExportTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        home = patch.dict(os.environ, HOME=folder.name)
        home.start()
        self.addCleanup(home.stop)
        self.root = Path(folder.name)
        self.path, self.args = example(self.root)
        self.saved, = self.args["records"]
        self.name, = self.args["support"]
        self.facts = self.args["support"][self.name]
        self.context = self.facts.context
        self.manifest_path = self.root / "manifest.json"

    def run_cli(self, argv):
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = main(argv)
        return rc, buf.getvalue()

    def approve(self, path=None, args=None, reviewer="reviewer"):
        path = self.path if path is None else path
        args = self.args if args is None else args
        pending, = propose(path, **args)
        self.assertEqual(pending.status, "pending")
        name = next(iter(args["support"]))
        review = Review(reviewer, "approve", pending.digest)
        args["decisions"][name] = review
        approved, = propose(path, **args)
        self.assertEqual(approved.status, "approved")
        return approved, review

    def _two_topic_args(self):
        """Return `(path, args, other_name, other_saved, other_facts)` with two approved topics."""
        other_note = dict(self.saved.candidate, topic="header", attempt="third", finding=LIMIT)
        other_saved = located(build(other_note, sha256(other_note)), ACCESS.server)
        other_name = opaque(ACCESS.project, locator(other_saved))
        bundle = json.loads(self.path.read_text())
        row = bundle[ACCESS.project]["audit"][0]
        other_row = dict(
            row, id=opaque(ACCESS.project, "use-header"), evidence=other_name,
            actions=[dict(row["actions"][0], id=opaque(ACCESS.project, "edit-header"))],
        )
        bundle[ACCESS.project]["audit"].append(other_row)
        self.path.write_text(json.dumps(bundle))

        other_facts = replace(
            self.facts, at_use=sha256(asdict(other_saved)),
            context=replace(self.context, attempt="third"),
        )
        args = dict(
            self.args,
            records=(self.saved, other_saved),
            support={self.name: self.facts, other_name: other_facts},
            rules={
                "buffer": self.args["rules"]["buffer"],
                "header": Scope(("batch-export",), expires=20),
            },
            decisions={},
        )
        for res in propose(self.path, **args):
            ev = json.loads(res.preview)["evidence"]
            args["decisions"][ev] = Review("reviewer", "approve", res.digest)
        return self.path, args, other_name, other_saved, other_facts

    def test_round_trip_review_preview_write_and_idempotent_replay(self):
        approved, _ = self.approve()
        preview = export_briefings(self.path, **self.args, existing=self.manifest_path)
        self.assertEqual((preview.status, preview.reason), ("ok", "exported"))
        self.assertEqual(preview.permissions, ())
        self.assertFalse(preview.wrote)
        self.assertFalse(self.manifest_path.exists())
        self.assertEqual(preview.diff["existing_manifest"], "absent")
        self.assertTrue(preview.diff["changed"])
        self.assertEqual(len(preview.diff["added"]), 1)
        self.assertEqual(preview.diff["updated"], [])
        self.assertEqual(preview.diff["removed"], [])
        self.assertEqual(preview.diff["unchanged"], [])

        entry, = preview.manifest["entries"]
        expected_id = entry_id(
            ACCESS.project, sha256(ACCESS.server), ACCESS.vault, ACCESS.repository, self.name)
        self.assertEqual(preview.manifest["kind"], MANIFEST_KIND)
        self.assertEqual(preview.manifest["version"], 1)
        self.assertEqual(entry["id"], expected_id)
        self.assertEqual(entry["kind"], ENTRY_KIND)
        self.assertEqual(entry["project"], ACCESS.project)
        self.assertEqual(entry["audience"], dict(
            repository=ACCESS.repository, topic="buffer",
            requires=["batch-export"], issue=None, capability="streaming",
        ))
        self.assertEqual(entry["references"], dict(
            service_digest=sha256(ACCESS.server), vault=ACCESS.vault,
            handoff=locator(self.saved), evidence=self.name,
            record_digest=self.facts.at_use,
        ))
        self.assertEqual(entry["revision"], REVISION)
        self.assertEqual(entry["expires"], 20)
        self.assertEqual(entry["review"]["decision"], "approve")
        self.assertEqual(entry["review"]["reviewer_digest"], opaque(ACCESS.project, "reviewer"))
        self.assertEqual(entry["review"]["proposal_digest"], approved.digest)

        written = export_briefings(
            self.path, **self.args, existing=self.manifest_path, write_to=self.manifest_path)
        self.assertEqual((written.status, written.reason), ("ok", "exported"))
        self.assertTrue(written.wrote)
        self.assertTrue(self.manifest_path.exists())
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(self.manifest_path.stat().st_mode), 0o600)
        first_bytes = self.manifest_path.read_bytes()

        # Idempotent replay at the same and a later non-expired minute.
        for minute in (10, 14):
            replay = export_briefings(
                self.path, **dict(self.args, now=minute), existing=self.manifest_path)
            self.assertEqual((replay.status, replay.reason), ("ok", "exported"))
            self.assertFalse(replay.wrote)
            self.assertEqual(replay.diff["existing_manifest"], "present")
            self.assertFalse(replay.diff["changed"])
            self.assertEqual(replay.diff["added"], [])
            self.assertEqual(replay.diff["updated"], [])
            self.assertEqual(replay.diff["removed"], [])
            self.assertEqual(replay.diff["unchanged"], [expected_id])
            self.assertEqual(replay.manifest, preview.manifest)

        # Replay write is a no-op when unchanged.
        replay_write = export_briefings(
            self.path, **self.args, existing=self.manifest_path, write_to=self.manifest_path)
        self.assertEqual((replay_write.status, replay_write.reason), ("ok", "exported"))
        self.assertFalse(replay_write.wrote)
        self.assertEqual(self.manifest_path.read_bytes(), first_bytes)

    def test_negative_decisions_and_evidence_come_from_one_snapshot(self):
        self.approve()
        saved = export_briefings(self.path, **self.args).manifest
        rejected = replace(self.args["decisions"][self.name], decision="reject")
        with patch.object(inputs, "load", wraps=inputs.load) as load:
            result = export_briefings(
                self.path, **dict(self.args, decisions={self.name: rejected}), existing=saved)
        load.assert_called_once_with(self.path, ACCESS.project)
        self.assertEqual(result.diff["removed"][0]["reason"], "rejected")

    def test_broken_rules_and_review_keys_cannot_remove_entries(self):
        _, review = self.approve()
        export_briefings(self.path, **self.args, write_to=self.manifest_path)
        before = self.manifest_path.read_bytes()
        for changes, reason in (
            (dict(decisions={"broken": review}), "invalid_decision"),
            (dict(decisions={self.name: replace(review, reviewer=" ")}), "invalid_decision"),
            (dict(rules={"buffer": Scope(("*",), expires=20)}), "ambiguous_scope"),
            (dict(rules={"buffer": Scope(("batch-export",), expires=False)}), "ambiguous_scope"),
        ):
            with self.subTest(reason=reason):
                result = export_briefings(
                    self.path, **dict(self.args, **changes), write_to=self.manifest_path)
                self.assertEqual(result.reason, reason)
                self.assertIsNone(result.manifest)
                self.assertEqual(self.manifest_path.read_bytes(), before)

    def test_no_unlocked_write_or_private_argument_echo(self):
        self.approve()
        with patch("integrations.exograph.brief_candidates.export.fcntl", None):
            result = export_briefings(self.path, **self.args, write_to=self.manifest_path)
        self.assertEqual((result.status, result.reason), ("unknown", "write_failed"))
        self.assertFalse(self.manifest_path.exists())
        errors = io.StringIO()
        with redirect_stderr(errors), self.assertRaises(SystemExit) as raised:
            main(["preview", "--input", "request.json", "--expires", _synthetic_secret_tag()])
        self.assertEqual(raised.exception.code, 2)
        self.assertNotIn(_synthetic_secret_tag(), errors.getvalue())

    def test_default_proposal_path_unchanged(self):
        original = self.path.read_bytes()
        pending, = propose(self.path, **self.args)
        self.assertEqual((pending.status, pending.reason), ("pending", "review_required"))
        self.assertEqual(pending.permissions, ())
        self.args["decisions"][self.name] = Review("reviewer", "approve", pending.digest)
        approved, = propose(self.path, **self.args)
        self.assertEqual((approved.status, approved.reason), ("approved", "exact_scope"))
        self.assertEqual(self.path.read_bytes(), original)

    def test_same_note_under_two_projects_isolated(self):
        p1_path, p1_args, p1_name = _project_fixture(
            self.root, "p1", saved=self.saved, context=self.context,
            scope=self.args["rules"]["buffer"],
        )
        p2_path, p2_args, p2_name = _project_fixture(
            self.root, "p2", saved=self.saved, context=self.context,
            scope=self.args["rules"]["buffer"],
        )
        self.assertNotEqual(p1_name, p2_name)

        p1_approved, p1_review = self.approve(p1_path, p1_args)
        # Replaying p1's approval digest under p2 must fail.
        p2_replay_args = dict(p2_args, decisions={p2_name: p1_review})
        replayed = export_briefings(p2_path, **p2_replay_args)
        self.assertEqual((replayed.status, replayed.reason), ("ok", "no_eligible_entries"))
        self.assertEqual(replayed.manifest["entries"], [])
        self.assertEqual(replayed.outcomes, (("pending", "review_mismatch"),))

        # Independently approving p2 yields isolated project-scoped entry and references.
        p2_approved, _ = self.approve(p2_path, p2_args)
        self.assertNotEqual(p1_approved.digest, p2_approved.digest)

        m1 = self.root / "p1-manifest.json"
        m2 = self.root / "p2-manifest.json"
        r1 = export_briefings(p1_path, **p1_args, existing=m1, write_to=m1)
        r2 = export_briefings(p2_path, **p2_args, existing=m2, write_to=m2)
        e1, = r1.manifest["entries"]
        e2, = r2.manifest["entries"]
        self.assertEqual(e1["references"]["handoff"], e2["references"]["handoff"])
        self.assertEqual(e1["references"]["record_digest"], e2["references"]["record_digest"])
        self.assertEqual(e1["revision"], e2["revision"])
        self.assertNotEqual(e1["project"], e2["project"])
        self.assertNotEqual(e1["id"], e2["id"])
        self.assertNotEqual(e1["references"]["evidence"], e2["references"]["evidence"])
        self.assertNotEqual(e1["review"]["reviewer_digest"], e2["review"]["reviewer_digest"])
        self.assertNotEqual(e1["review"]["proposal_digest"], e2["review"]["proposal_digest"])

        # Cross-project diff/write against p1's manifest must be rejected without touching m1.
        before = m1.read_bytes()
        cross = export_briefings(p2_path, **p2_args, existing=m1, write_to=m1)
        self.assertEqual((cross.status, cross.reason), ("withheld", "manifest_scope_mismatch"))
        self.assertFalse(cross.wrote)
        self.assertEqual(m1.read_bytes(), before)

        # Distinct write_to pointing at p1's manifest is also blocked when diffing against m2.
        cross_target = export_briefings(p2_path, **p2_args, existing=m2, write_to=m1)
        self.assertEqual((cross_target.status, cross_target.reason),
                         ("withheld", "manifest_scope_mismatch"))
        self.assertFalse(cross_target.wrote)
        self.assertEqual(m1.read_bytes(), before)

        # Distinct absent write_to writes a clean copy even when unchanged vs existing.
        m2_copy = self.root / "p2-manifest-copy.json"
        copied = export_briefings(p2_path, **p2_args, existing=m2, write_to=m2_copy)
        self.assertEqual((copied.status, copied.reason), ("ok", "exported"))
        self.assertFalse(copied.diff["changed"])
        self.assertTrue(copied.wrote)
        self.assertEqual(m2_copy.read_bytes(), m2.read_bytes())

        # Symlink manifest target is refused.
        link = self.root / "manifest-link.json"
        link.symlink_to(m2)
        sym = export_briefings(p2_path, **p2_args, existing=link, write_to=link)
        self.assertEqual((sym.status, sym.reason), ("unknown", "invalid_manifest"))
        self.assertFalse(sym.wrote)

    def test_concurrent_different_projects_targeting_absent_manifest_serialized(self):
        p1_path, p1_args, _ = _project_fixture(
            self.root, "p1", saved=self.saved, context=self.context,
            scope=self.args["rules"]["buffer"],
        )
        p2_path, p2_args, _ = _project_fixture(
            self.root, "p2", saved=self.saved, context=self.context,
            scope=self.args["rules"]["buffer"],
        )
        self.approve(p1_path, p1_args)
        self.approve(p2_path, p2_args)

        shared = self.root / "contested-manifest.json"
        barrier = threading.Barrier(2)
        results = {}

        def worker(label, path, args):
            barrier.wait()
            results[label] = export_briefings(path, **args, existing=shared, write_to=shared)

        t1 = threading.Thread(target=worker, args=("p1", p1_path, p1_args))
        t2 = threading.Thread(target=worker, args=("p2", p2_path, p2_args))
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        statuses = sorted((r.status, r.reason, r.wrote) for r in results.values())
        self.assertEqual(
            statuses,
            [("ok", "exported", True), ("withheld", "manifest_scope_mismatch", False)],
        )
        winner = "p1" if results["p1"].wrote else "p2"
        on_disk = json.loads(shared.read_text())
        self.assertEqual(on_disk["project"], winner)

    def test_distinct_write_target_updates_withdrawn_and_protects_missing(self):
        self.approve()
        manifest_a = self.root / "manifest-a.json"
        manifest_b = self.root / "manifest-b.json"

        # Manifest A is an empty valid manifest; Manifest B holds the approved entry.
        empty_res = export_briefings(
            self.path, **dict(self.args, decisions={}), existing=manifest_a, write_to=manifest_a)
        self.assertTrue(empty_res.wrote)
        self.assertEqual(json.loads(manifest_a.read_text())["entries"], [])

        b_res = export_briefings(self.path, **self.args, existing=manifest_b, write_to=manifest_b)
        self.assertTrue(b_res.wrote)
        self.assertEqual(len(json.loads(manifest_b.read_text())["entries"]), 1)

        # Withdrawing approval with existing=A and write_to=B must still update B!
        withdrawn_b = export_briefings(
            self.path, **dict(self.args, decisions={}), existing=manifest_a, write_to=manifest_b)
        self.assertEqual((withdrawn_b.status, withdrawn_b.reason), ("ok", "no_eligible_entries"))
        self.assertFalse(withdrawn_b.diff["changed"])  # Relative to A (both empty).
        self.assertTrue(withdrawn_b.wrote)             # B changed from 1 entry to 0.
        self.assertEqual(json.loads(manifest_b.read_text())["entries"], [])

        # Inverse case: restore two-topic manifest on B, omit second handoff from audit,
        # diff against empty A, write to B -> B's unexpired entry must be protected!
        _, two_args, _, _, _ = self._two_topic_args()
        export_briefings(self.path, **two_args, existing=manifest_b, write_to=manifest_b)
        b_before = manifest_b.read_bytes()

        bundle = json.loads(self.path.read_text())
        bundle[ACCESS.project]["audit"] = [bundle[ACCESS.project]["audit"][0]]
        self.path.write_text(json.dumps(bundle))
        one_only = dict(
            two_args,
            records=(self.saved,),
            support={self.name: self.facts},
            decisions={self.name: two_args["decisions"][self.name]},
        )
        protected = export_briefings(
            self.path, **one_only, existing=manifest_a, write_to=manifest_b)
        self.assertEqual((protected.status, protected.reason), ("unknown", "missing_candidate"))
        self.assertFalse(protected.wrote)
        self.assertEqual(manifest_b.read_bytes(), b_before)

    def test_changed_revision_invalidates_and_reapproval_updates(self):
        self.approve()
        export_briefings(self.path, **self.args, existing=self.manifest_path,
                         write_to=self.manifest_path)

        # Context advances to a new commit: old revision entry loses eligibility.
        new_rev = "cd" * 20
        moved_ctx = replace(self.context, revision=new_rev)
        moved_facts = replace(self.facts, context=moved_ctx)
        stale = export_briefings(
            self.path, **dict(self.args, support={self.name: moved_facts}),
            existing=self.manifest_path,
        )
        self.assertEqual((stale.status, stale.reason), ("ok", "no_eligible_entries"))
        self.assertTrue(stale.diff["changed"])
        self.assertEqual(len(stale.diff["removed"]), 1)
        self.assertEqual(stale.diff["removed"][0]["reason"], "policy")
        # Preview did not touch the existing manifest file.
        self.assertEqual(len(json.loads(self.manifest_path.read_text())["entries"]), 1)

        # Updating the note to the new revision without re-approval is rejected.
        source = replace(self.context.sources["event:check"], revision=new_rev)
        rebound_ctx = replace(self.context, revision=new_rev, sources={"event:check": source})
        updated_note = dict(
            self.saved.candidate, revision=new_rev,
            citations=[dict(self.saved.candidate["citations"][0], revision=new_rev)],
        )
        updated_saved = located(build(updated_note, sha256(updated_note)), ACCESS.server)
        self.assertEqual(locator(updated_saved), locator(self.saved))
        updated_facts = replace(
            self.facts, at_use=sha256(asdict(updated_saved)), context=rebound_ctx)
        rebound_args = dict(
            self.args, records=(updated_saved,), support={self.name: updated_facts},
            decisions=dict(self.args["decisions"]),
        )
        unreviewed = export_briefings(self.path, **rebound_args, existing=self.manifest_path)
        self.assertEqual((unreviewed.status, unreviewed.reason), ("ok", "no_eligible_entries"))
        self.assertEqual(unreviewed.diff["removed"][0]["reason"], "review_mismatch")

        # Fresh review at the new revision updates the entry cleanly.
        self.approve(self.path, rebound_args)
        refreshed = export_briefings(self.path, **rebound_args, existing=self.manifest_path)
        self.assertEqual((refreshed.status, refreshed.reason), ("ok", "exported"))
        self.assertTrue(refreshed.diff["changed"])
        self.assertEqual(len(refreshed.diff["updated"]), 1)
        self.assertIn("revision", refreshed.diff["updated"][0]["changed_fields"])
        self.assertEqual(refreshed.diff["updated"][0]["before"]["revision"], REVISION)
        self.assertEqual(refreshed.diff["updated"][0]["after"]["revision"], new_rev)

    def test_narrower_audience_allowed_and_widened_or_ambiguous_rejected(self):
        # Start with project-wide constraint scope so we can narrow to tags, capability, issue, expiry.
        constraint_dir = self.root / "constraint"
        constraint_dir.mkdir(parents=True, exist_ok=True)
        self.path, self.args = example(constraint_dir, constraint=True)
        self.approve()
        manifest_path = self.root / "constraint-manifest.json"
        export_briefings(self.path, **self.args, existing=manifest_path, write_to=manifest_path)

        # Narrowing: extra tag + capability + shorter expiry (unsorted tags canonicalized).
        narrow_cap = {"header": Scope(("nested", "batch-export"), expires=15, capability="streaming")}
        narrowed = export_briefings(self.path, **self.args, existing=manifest_path, narrow=narrow_cap)
        self.assertEqual((narrowed.status, narrowed.reason), ("ok", "exported"))
        self.assertTrue(narrowed.diff["changed"])
        self.assertEqual(len(narrowed.diff["updated"]), 1)
        entry, = narrowed.manifest["entries"]
        self.assertEqual(entry["audience"]["requires"], ["batch-export", "nested"])
        self.assertEqual(entry["audience"]["capability"], "streaming")
        self.assertIsNone(entry["audience"]["issue"])
        self.assertEqual(entry["expires"], 15)

        # Narrowing from project-wide to a single issue is also allowed.
        narrow_issue = {"header": Scope(("batch-export",), expires=18, issue="42")}
        narrowed_issue = export_briefings(
            self.path, **self.args, existing=manifest_path, narrow=narrow_issue)
        self.assertEqual((narrowed_issue.status, narrowed_issue.reason), ("ok", "exported"))
        self.assertEqual(narrowed_issue.manifest["entries"][0]["audience"]["issue"], "42")

        # Expired narrowed expiry removes eligibility without writing.
        expired_narrow = export_briefings(
            self.path, **dict(self.args, now=15), existing=manifest_path, narrow=narrow_cap)
        self.assertEqual((expired_narrow.status, expired_narrow.reason), ("ok", "no_eligible_entries"))
        self.assertEqual(expired_narrow.diff["removed"][0]["reason"], "expired")

        # Now approve a capability-scoped rule and verify every widening/ambiguity is rejected.
        cap_dir = self.root / "cap"
        cap_dir.mkdir(parents=True, exist_ok=True)
        cap_path, cap_args = example(cap_dir)
        cap_args["rules"]["buffer"] = Scope(("batch-export", "nested"), expires=20,
                                            capability="streaming")
        self.approve(cap_path, cap_args)
        cap_manifest = self.root / "cap-manifest.json"
        export_briefings(cap_path, **cap_args, existing=cap_manifest, write_to=cap_manifest)
        before = cap_manifest.read_bytes()

        widened_cases = (
            ("drop_tag", {"buffer": Scope(("batch-export",), 20, capability="streaming")}),
            ("replace_tag", {"buffer": Scope(("other-tag",), 20, capability="streaming")}),
            ("extend_expiry", {"buffer": Scope(("batch-export", "nested"), 25,
                                               capability="streaming")}),
            ("drop_capability", {"buffer": Scope(("batch-export", "nested"), 20, capability=None)}),
            ("change_capability", {"buffer": Scope(("batch-export", "nested"), 20,
                                                   capability="chunked")}),
        )
        for label, bad_narrow in widened_cases:
            with self.subTest(widened=label):
                res = export_briefings(
                    cap_path, **cap_args, existing=cap_manifest,
                    narrow=bad_narrow, write_to=cap_manifest,
                )
                self.assertEqual((res.status, res.reason), ("withheld", "widened_scope"))
                self.assertFalse(res.wrote)
                self.assertEqual(cap_manifest.read_bytes(), before)

        ambiguous_cases = (
            ("non_dict", ["buffer"]),
            ("unknown_topic", {"other": Scope(("batch-export",), 20)}),
            ("wildcard_tag", {"buffer": Scope(("*",), 20, capability="streaming")}),
            ("duplicate_tag", {"buffer": Scope(("batch-export", "batch-export"), 20,
                                               capability="streaming")}),
            ("issue_and_capability", {"buffer": Scope(("batch-export", "nested"), 20,
                                                      issue="12", capability="streaming")}),
            ("capability_to_issue_swap", {"buffer": Scope(("batch-export", "nested"), 20,
                                                          issue="12", capability=None)}),
            ("secret_like_tag", {"buffer": Scope(("batch-export", "nested", _synthetic_secret_tag()),
                                                 20, capability="streaming")}),
        )
        for label, bad_narrow in ambiguous_cases:
            with self.subTest(ambiguous=label):
                res = export_briefings(
                    cap_path, **cap_args, existing=cap_manifest,
                    narrow=bad_narrow, write_to=cap_manifest,
                )
                self.assertEqual((res.status, res.reason), ("withheld", "ambiguous_scope"))
                self.assertFalse(res.wrote)
                self.assertEqual(cap_manifest.read_bytes(), before)

    def test_withdrawal_rejection_and_expiration_remove_eligibility(self):
        _, review = self.approve()
        export_briefings(self.path, **self.args, existing=self.manifest_path,
                         write_to=self.manifest_path)
        before = self.manifest_path.read_bytes()

        # 1. Withdrawn approval (decision removed).
        withdrawn = export_briefings(
            self.path, **dict(self.args, decisions={}), existing=self.manifest_path)
        self.assertEqual((withdrawn.status, withdrawn.reason), ("ok", "no_eligible_entries"))
        self.assertEqual(withdrawn.manifest["entries"], [])
        self.assertEqual(withdrawn.diff["removed"][0]["reason"], "withdrawn")
        self.assertFalse(withdrawn.wrote)
        self.assertEqual(self.manifest_path.read_bytes(), before)

        # 2. Explicit rejection by authorized reviewer.
        rejected = export_briefings(
            self.path,
            **dict(self.args, decisions={self.name: replace(review, decision="reject")}),
            existing=self.manifest_path,
        )
        self.assertEqual((rejected.status, rejected.reason), ("ok", "no_eligible_entries"))
        self.assertEqual(rejected.diff["removed"][0]["reason"], "rejected")

        # 3. Expiration at now == expires.
        expired = export_briefings(
            self.path, **dict(self.args, now=20), existing=self.manifest_path)
        self.assertEqual((expired.status, expired.reason), ("ok", "no_eligible_entries"))
        self.assertEqual(expired.diff["removed"][0]["reason"], "expired")

        # 4. Explicit write applies the withdrawal removal cleanly.
        applied = export_briefings(
            self.path, **dict(self.args, decisions={}),
            existing=self.manifest_path, write_to=self.manifest_path,
        )
        self.assertTrue(applied.wrote)
        self.assertEqual(json.loads(self.manifest_path.read_text())["entries"], [])

    def test_missing_data_distinct_from_negative_and_preserves_access_boundaries(self):
        self.approve()
        export_briefings(self.path, **self.args, existing=self.manifest_path,
                         write_to=self.manifest_path)
        before = self.manifest_path.read_bytes()

        # Access failures and fixture project never open the export or manifest file.
        with patch("builtins.open", side_effect=AssertionError):
            for change, expected in (
                (dict(authorized=False), ("withheld", "denied")),
                (dict(authorized=None), ("unknown", "access_unknown")),
                (dict(project="p0"), ("withheld", "fixture")),
                (dict(repository="*"), ("withheld", "invalid_repository")),
                (dict(repository="sample/" + _synthetic_secret_tag()),
                 ("withheld", "invalid_repository")),
                (dict(vault=_synthetic_secret_tag()), ("withheld", "invalid_vault")),
            ):
                res = export_briefings(
                    self.path, **dict(self.args, access=replace(ACCESS, **change)),
                    existing=self.manifest_path, write_to=self.manifest_path,
                )
                self.assertEqual((res.status, res.reason), expected)
                self.assertIsNone(res.manifest)
                self.assertIsNone(res.diff)
                self.assertFalse(res.wrote)

        # Missing inventory, incomplete support, or malformed decision returns `unknown`
        # and never drops existing manifest entries.
        missing_cases = (
            dict(records=None),
            dict(support={}),
            dict(support={self.name: replace(self.facts, current=None)}),
            dict(support={self.name: replace(self.facts, context=replace(self.context, sources={}))}),
            dict(decisions={self.name: None}),
            dict(decisions={self.name: Review("reviewer", "approve", "malformed")}),
        )
        for changes in missing_cases:
            res = export_briefings(
                self.path, **dict(self.args, **changes),
                existing=self.manifest_path, write_to=self.manifest_path,
            )
            self.assertEqual(res.status, "unknown")
            self.assertIsNone(res.manifest)
            self.assertIsNone(res.diff)
            self.assertFalse(res.wrote)
            self.assertEqual(self.manifest_path.read_bytes(), before)

        # Corrupted or tampered existing manifest fails closed as `unknown`.
        bad_manifest = self.root / "bad-manifest.json"
        bad_manifest.write_text('{"kind": "brief-manifest-v1", "kind": "brief-manifest-v1"}')
        res = export_briefings(self.path, **self.args, existing=bad_manifest, write_to=bad_manifest)
        self.assertEqual((res.status, res.reason), ("unknown", "invalid_manifest"))
        self.assertFalse(res.wrote)

        tampered = json.loads(self.manifest_path.read_text())
        tampered["entries"][0]["finding"] = "injected prose"
        bad_manifest.write_text(json.dumps(tampered))
        res = export_briefings(self.path, **self.args, existing=bad_manifest)
        self.assertEqual((res.status, res.reason), ("unknown", "invalid_manifest"))

    def test_ambiguous_duplicate_topic_approved_candidates_rejected(self):
        # Two distinct approved observations with different citation origins on the same topic.
        self.approve()
        other_src = replace(self.context.sources["event:check"], origin="check-2",
                            digest=sha256("other check passed"))
        other_note = dict(
            self.saved.candidate, attempt="third",
            citations=[dict(source="event:check2", origin=other_src.origin,
                            author=other_src.author, digest=other_src.digest,
                            revision=other_src.revision)],
        )
        other_saved = located(build(other_note, sha256(other_note)), ACCESS.server)
        other_name = opaque(ACCESS.project, locator(other_saved))

        bundle = json.loads(self.path.read_text())
        row = bundle[ACCESS.project]["audit"][0]
        other_row = dict(
            row, id=opaque(ACCESS.project, "use-2"), evidence=other_name,
            actions=[dict(row["actions"][0], id=opaque(ACCESS.project, "edit-2"))],
        )
        bundle[ACCESS.project]["audit"].append(other_row)
        self.path.write_text(json.dumps(bundle))

        other_ctx = replace(self.context, attempt="third", sources={"event:check2": other_src})
        other_facts = replace(self.facts, at_use=sha256(asdict(other_saved)), context=other_ctx)
        args = dict(
            self.args,
            records=(self.saved, other_saved),
            support={self.name: self.facts, other_name: other_facts},
            decisions={},
        )
        pending = propose(self.path, **args)
        self.assertEqual([r.status for r in pending], ["pending", "pending"])
        for res in pending:
            ev = json.loads(res.preview)["evidence"]
            args["decisions"][ev] = Review("reviewer", "approve", res.digest)

        ambiguous = export_briefings(self.path, **args)
        self.assertEqual((ambiguous.status, ambiguous.reason), ("withheld", "ambiguous_scope"))
        self.assertIsNone(ambiguous.manifest)

    def test_no_private_text_identities_or_secrets_in_output(self):
        fictional_host = "vault.example"
        fictional_server = "https://" + fictional_host + "/memory-endpoint"
        reviewer_alias = "person:reviewer-sample-01"
        saved_on_host = located(self.saved, fictional_server)
        p_path, p_args, _ = _project_fixture(
            self.root, "p3", saved=saved_on_host,
            context=replace(self.context, approvers=frozenset({reviewer_alias})),
            scope=self.args["rules"]["buffer"],
            server=fictional_server,
        )
        self.approve(p_path, p_args, reviewer=reviewer_alias)
        manifest_path = self.root / "clean-manifest.json"
        res = export_briefings(p_path, **p_args, existing=manifest_path, write_to=manifest_path)
        self.assertEqual((res.status, res.reason), ("ok", "exported"))

        blob = "\n".join((
            json.dumps(res.to_dict(), sort_keys=True),
            repr(res),
            manifest_path.read_text(encoding="ascii"),
        ))
        forbidden = (
            FIX,
            LIMIT,
            self.saved.candidate["rationale"],
            self.saved.candidate["path"],
            self.context.actor,
            reviewer_alias,
            fictional_server,
            fictional_host,
            str(self.root),
            "check-1",
            "harness",
        )
        for secret in forbidden:
            with self.subTest(forbidden=secret):
                self.assertNotIn(secret, blob)

    def test_cli_preview_write_narrow_rejections_and_parity(self):
        self.approve()
        req_path = self.root / "request.json"
        req_data = serialize_request(export_path=self.path.name, **self.args)
        req_path.write_text(json.dumps(req_data), encoding="utf-8")

        # Preview does not create manifest file.
        rc, out = self.run_cli(["preview", "--input", str(req_path),
                                "--manifest", str(self.manifest_path)])
        self.assertEqual(rc, 0)
        payload = json.loads(out)
        self.assertEqual(payload["status"], "ok")
        self.assertFalse(payload["wrote"])
        self.assertTrue(payload["diff"]["changed"])
        self.assertFalse(self.manifest_path.exists())
        self.assertNotIn(FIX, out)
        self.assertNotIn(str(self.root), out)

        # Write creates manifest file, replay write is idempotent.
        rc, out = self.run_cli(["write", "--input", str(req_path),
                                "--manifest", str(self.manifest_path)])
        self.assertEqual(rc, 0)
        self.assertTrue(json.loads(out)["wrote"])
        self.assertTrue(self.manifest_path.exists())
        before = self.manifest_path.read_bytes()

        rc, out = self.run_cli(["write", "--input", str(req_path),
                                "--manifest", str(self.manifest_path)])
        self.assertEqual(rc, 0)
        replay = json.loads(out)
        self.assertFalse(replay["wrote"])
        self.assertFalse(replay["diff"]["changed"])

        # CLI narrowing succeeds; CLI widening exits 1 (withheld) without modifying manifest.
        rc, out = self.run_cli([
            "preview", "--input", str(req_path), "--manifest", str(self.manifest_path),
            "--narrow-topic", "buffer", "--require", "batch-export", "--require", "nested",
            "--expires", "15",
        ])
        self.assertEqual(rc, 0)
        narrow_out = json.loads(out)
        self.assertEqual(narrow_out["manifest"]["entries"][0]["expires"], 15)
        self.assertEqual(narrow_out["manifest"]["entries"][0]["audience"]["requires"],
                         ["batch-export", "nested"])

        rc, out = self.run_cli([
            "write", "--input", str(req_path), "--manifest", str(self.manifest_path),
            "--narrow-topic", "buffer", "--expires", "30",
        ])
        self.assertEqual(rc, 1)
        self.assertEqual(json.loads(out)["reason"], "widened_scope")
        self.assertEqual(self.manifest_path.read_bytes(), before)

        # B1 regression: CLI cannot widen an explicitly narrowed request.
        narrow_req = self.root / "narrow-request.json"
        narrow_data = serialize_request(
            export_path=self.path.name,
            **self.args,
            narrow={"buffer": Scope(("batch-export", "nested"), expires=15, capability="streaming")},
        )
        narrow_req.write_text(json.dumps(narrow_data), encoding="utf-8")
        for extra in (
            ["--require", "batch-export", "--expires", "19"],
            ["--require", "batch-export"],
            ["--expires", "19"],
        ):
            with self.subTest(widen_request=extra):
                rc, out = self.run_cli([
                    "write", "--input", str(narrow_req), "--manifest", str(self.manifest_path),
                    "--narrow-topic", "buffer", *extra,
                ])
                self.assertEqual(rc, 1)
                self.assertEqual(json.loads(out)["reason"], "widened_scope")
                self.assertEqual(self.manifest_path.read_bytes(), before)

        # S1 regression: repeated scalar CLI selectors are rejected as ambiguous.
        for bad_flags in (
            ["--narrow-topic", "buffer", "--issue", "12", "--issue", "13"],
            ["--narrow-topic", "buffer", "--capability", "streaming", "--capability", "chunked"],
            ["--narrow-topic", "buffer", "--expires", "15", "--expires", "12"],
            ["--narrow-topic", "buffer", "--narrow-topic", "header"],
            ["--narrow-topic", "buffer", "--capability", "streaming", "--issue", "12"],
        ):
            with self.subTest(repeated_scalar=bad_flags):
                rc, out = self.run_cli([
                    "preview", "--input", str(req_path), "--manifest", str(self.manifest_path),
                    *bad_flags,
                ])
                self.assertEqual(rc, 1)
                self.assertEqual(json.loads(out)["reason"], "ambiguous_scope")

        # B4 regression: malformed serialized decisions (null or missing digest) exit 2
        # as `unknown/invalid_request` and never delete an existing approval.
        for bad_decision in (
            None,
            dict(reviewer="reviewer", decision="approve"),
            dict(reviewer="reviewer", decision="approve", digest="not-a-digest"),
        ):
            with self.subTest(bad_decision=bad_decision):
                corrupt_req = self.root / "corrupt-decision.json"
                corrupt_data = json.loads(json.dumps(req_data))
                corrupt_data["decisions"][self.name] = bad_decision
                corrupt_req.write_text(json.dumps(corrupt_data), encoding="utf-8")
                rc, out = self.run_cli([
                    "write", "--input", str(corrupt_req), "--manifest", str(self.manifest_path),
                ])
                self.assertEqual(rc, 2)
                self.assertEqual(json.loads(out)["status"], "unknown")
                self.assertEqual(json.loads(out)["reason"], "invalid_request")
                self.assertEqual(self.manifest_path.read_bytes(), before)

        # S4 regression: direct API vs CLI parity when `saved.record.author` is tampered.
        tampered_saved = Located(
            self.saved.key,
            self.saved.candidate,
            replace(self.saved.record, author="agent:other-writer"),
            self.saved.server,
        )
        tampered_args = dict(self.args, records=(tampered_saved,))
        direct_res = export_briefings(self.path, **tampered_args, existing=self.manifest_path)
        self.assertEqual((direct_res.status, direct_res.reason), ("unknown", "unavailable"))

        tampered_req = self.root / "tampered-record.json"
        tampered_req.write_text(
            json.dumps(serialize_request(export_path=self.path.name, **tampered_args)),
            encoding="utf-8",
        )
        rc, out = self.run_cli([
            "write", "--input", str(tampered_req), "--manifest", str(self.manifest_path),
        ])
        self.assertEqual(rc, 2)
        self.assertEqual(json.loads(out)["status"], "unknown")
        self.assertEqual(json.loads(out)["reason"], "unavailable")
        self.assertEqual(self.manifest_path.read_bytes(), before)

        # CLI missing request exits 2 (unknown).
        rc, out = self.run_cli(["preview", "--input", str(self.root / "missing.json")])
        self.assertEqual(rc, 2)
        self.assertEqual(json.loads(out)["status"], "unknown")

        # CLI denied access exits 1 without opening export or manifest.
        denied_req = self.root / "denied-request.json"
        denied_data = serialize_request(
            export_path="does-not-exist.json",
            **dict(self.args, access=replace(ACCESS, authorized=False)),
        )
        denied_req.write_text(json.dumps(denied_data), encoding="utf-8")
        rc, out = self.run_cli(["preview", "--input", str(denied_req),
                                "--manifest", str(self.root / "never-opened.json")])
        self.assertEqual(rc, 1)
        self.assertEqual(json.loads(out)["reason"], "denied")

        # Built-in synthetic demo exits 0 and prints fixed-label JSON lines without prose.
        rc, out = self.run_cli(["demo"])
        self.assertEqual(rc, 0)
        lines = [json.loads(line) for line in out.strip().splitlines()]
        self.assertEqual(len(lines), 9)
        self.assertNotIn(FIX, out)

        buf = io.StringIO()
        with redirect_stdout(buf):
            demo(self.root / "demo-direct")
        self.assertEqual(len(buf.getvalue().strip().splitlines()), 9)

    def test_multi_topic_incomplete_missing_attribution_and_non_opaque(self):
        path, args, other_name, _, other_facts = self._two_topic_args()

        # B2 regression: omitting support for one topic fails closed as `unknown`
        # even when exporting to a brand-new manifest.
        fresh_manifest = self.root / "fresh-incomplete.json"
        incomplete = export_briefings(
            path, **dict(args, support={self.name: self.facts}),
            existing=fresh_manifest, write_to=fresh_manifest,
        )
        self.assertEqual((incomplete.status, incomplete.reason), ("unknown", "support_missing"))
        self.assertIsNone(incomplete.manifest)
        self.assertFalse(incomplete.wrote)
        self.assertFalse(fresh_manifest.exists())

        # Complete evaluation writes both entries.
        both = export_briefings(
            path, **args, existing=self.manifest_path, write_to=self.manifest_path)
        self.assertEqual((both.status, both.reason), ("ok", "exported"))
        self.assertEqual(len(both.manifest["entries"]), 2)
        self.assertTrue(both.wrote)
        before = self.manifest_path.read_bytes()

        # Withdrawing only "header" keeps "buffer" unchanged and removes only "header".
        one_withdrawn = dict(args, decisions={self.name: args["decisions"][self.name]})
        partial = export_briefings(path, **one_withdrawn, existing=self.manifest_path)
        self.assertEqual((partial.status, partial.reason), ("ok", "exported"))
        self.assertEqual(len(partial.manifest["entries"]), 1)
        self.assertEqual(len(partial.diff["unchanged"]), 1)
        self.assertEqual(len(partial.diff["removed"]), 1)
        self.assertEqual(partial.diff["removed"][0]["topic"], "header")
        self.assertEqual(partial.diff["removed"][0]["reason"], "withdrawn")

        # S2 regression: distinct negative reasons are attributed per evidence, never merged.
        dual_negative = dict(
            args,
            support={self.name: self.facts, other_name: replace(other_facts, conflicted=True)},
            decisions={
                self.name: replace(args["decisions"][self.name], decision="reject"),
                other_name: args["decisions"][other_name],
            },
        )
        attributed = export_briefings(path, **dual_negative, existing=self.manifest_path)
        self.assertEqual((attributed.status, attributed.reason), ("ok", "no_eligible_entries"))
        by_topic = {row["topic"]: row["reason"] for row in attributed.diff["removed"]}
        self.assertEqual(by_topic, {"buffer": "rejected", "header": "ineligible_support"})

        # Unauthorized reviewer's reject is reported as `invalid_review`, not `rejected`.
        bad_rev = dict(
            args,
            decisions={
                self.name: args["decisions"][self.name],
                other_name: Review("outsider", "reject", args["decisions"][other_name].digest),
            },
        )
        invalid_rev = export_briefings(path, **bad_rev, existing=self.manifest_path)
        self.assertEqual(invalid_rev.status, "ok")
        self.assertEqual(invalid_rev.diff["removed"][0]["reason"], "invalid_review")

        # S3 regression: omitting an unexpired candidate from the audit returns `unknown`
        # rather than misclassifying the disappearance as a withdrawal.
        truncated_path = self.root / "truncated-export.json"
        bundle = json.loads(path.read_text())
        bundle[ACCESS.project]["audit"] = [bundle[ACCESS.project]["audit"][0]]
        truncated_path.write_text(json.dumps(bundle))
        truncated_args = dict(
            args,
            records=(self.saved,),
            support={self.name: self.facts},
            decisions={self.name: args["decisions"][self.name]},
        )
        missing_cand = export_briefings(
            truncated_path, **truncated_args,
            existing=self.manifest_path, write_to=self.manifest_path,
        )
        self.assertEqual((missing_cand.status, missing_cand.reason), ("unknown", "missing_candidate"))
        self.assertFalse(missing_cand.wrote)
        self.assertEqual(self.manifest_path.read_bytes(), before)

        # Hand-crafted export with non-opaque assessment ID is rejected to prevent leakage.
        non_opaque_dir = self.root / "non-opaque"
        non_opaque_dir.mkdir(parents=True, exist_ok=True)
        no_path, no_args = example(non_opaque_dir)
        no_bundle = json.loads(no_path.read_text())
        no_bundle[ACCESS.project]["audit"][0]["id"] = "raw-private-assessment-name"
        no_path.write_text(json.dumps(no_bundle))
        self.approve(no_path, no_args)
        leaked = export_briefings(no_path, **no_args)
        self.assertEqual((leaked.status, leaked.reason), ("withheld", "non_opaque_reference"))
        self.assertIsNone(leaked.manifest)


if __name__ == "__main__":
    unittest.main()
