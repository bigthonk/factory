from dataclasses import replace
import json
import multiprocessing
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from examples.proposal_roundtrip import roundtrip
from examples.proposal_roundtrip.__main__ import note_sample
from experiments.proposal_history import history
from experiments.proposal_intake.__main__ import OFFER, POLICY, PREMISE, SOURCES
from experiments.proposal_intake.intake import Premise, Source, check


def _rewrite(identity, revision="r1"):
    item = json.loads(OFFER)
    item["request"].update(id=identity, question="Does retrying a lost ack save twice?")
    return Premise(json.dumps(item), SOURCES[:2] + (replace(SOURCES[2], revision=revision),))


def _contend(start, output, premise, approval, crash):
    home = Path.home()
    execute = roundtrip._execute

    def count(*args):
        if crash == "before":
            os._exit(21)
        with (home / "executions").open("a") as log:
            print(json.loads(args[0].candidate)["request"]["id"], file=log)
        artifact = execute(*args)
        if crash == "after":
            (home / "witness").write_text(json.dumps(artifact))
            os._exit(22)
        return artifact

    with patch.object(roundtrip, "_execute", count):
        start.wait(timeout=15)
        report = history.run(home / "history", premise.proposal, premise=premise,
                             current=premise.sources, policy=POLICY, approval=approval)
        output.send(report["status"])


class HistoryTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        env = patch.dict(os.environ, HOME=temp.name)
        env.start()
        self.addCleanup(env.stop)
        self.path = Path(temp.name) / "history"
        history.initialize(self.path)
        self.inputs = dict(premise=PREMISE, current=SOURCES, policy=POLICY)

    def run_offer(self, offer=OFFER, approval=PREMISE, **changes):
        return history.run(self.path, offer, approval=approval, **dict(self.inputs, **changes))

    def recover(self, **changes):
        return history.recover(self.path, **dict(self.inputs, **changes))

    def processes(self, premise=PREMISE, approval=PREMISE, *, count=1, crash=None):
        ctx = multiprocessing.get_context("spawn")
        start = ctx.Barrier(count)
        children = []
        for _ in range(count):
            reader, writer = ctx.Pipe(duplex=False)
            child = ctx.Process(target=_contend, args=(start, writer, premise, approval, crash))
            child.start()
            writer.close()
            self.addCleanup(reader.close)
            self.addCleanup(child.terminate)
            children.append((child, reader))
        for child, reader in children:
            child.join(timeout=20)
            self.assertEqual(child.exitcode, {None: 0, "before": 21, "after": 22}[crash])
        if crash:
            return []
        statuses = []
        for child, reader in children:
            self.assertTrue(reader.poll(1), "missing process result")
            statuses.append(reader.recv())
        return statuses

    def executions(self):
        log = Path.home() / "executions"
        return log.read_text().splitlines() if log.exists() else []

    def test_two_processes_restart_reword_change_and_exhaust_repeat(self):
        self.assertCountEqual(self.processes(count=2), ["measured", "equivalent"])
        rewritten = _rewrite("reworded")
        self.assertEqual(self.processes(rewritten, rewritten), ["equivalent"])
        changed = _rewrite("follow-up", "r2")
        self.assertEqual(self.processes(changed, None), ["approval_required"])
        self.assertEqual(self.processes(changed, PREMISE), ["approval_required"])
        baseline = json.loads(OFFER)["request"]["id"]
        self.assertEqual(self.executions(), [baseline])
        self.assertEqual(self.processes(changed, changed), ["measured"])
        self.assertEqual(self.processes(changed, changed), ["equivalent"])
        third = _rewrite("another", "r3")
        self.assertEqual(self.processes(third, third), ["review"])
        self.assertEqual(self.executions(), [baseline, "follow-up"])

        recovered = self.recover()
        candidate = check(OFFER, **self.inputs).candidate
        self.assertEqual(recovered["status"], "verified")
        self.assertEqual(recovered["trial"].proposal.candidate, candidate.envelope)
        self.assertEqual(recovered["trial"].outcome, "refuted")
        self.assertEqual(recovered["artifact"]["saved_ids"], [baseline])
        self.assertEqual(recovered["artifact"]["request_id"], baseline)
        follow_up = self.recover(premise=changed, current=changed.sources)
        self.assertEqual(follow_up["trial"].proposal.evidence_revisions["c1"], "r2")

    def test_crash_before_executor_keeps_claim_without_measurement(self):
        self.processes(crash="before")
        self.assertEqual(self.recover(), {"status": "pending"})
        self.assertEqual(self.processes(), ["review"])
        changed = _rewrite("changed", "r2")
        self.assertEqual(self.processes(changed, changed), ["review"])
        self.assertEqual(self.executions(), [])

    def test_crash_after_execution_requires_verified_reconciliation(self):
        self.processes(crash="after")
        self.assertEqual(self.processes(count=2), ["review", "review"])
        artifact = json.loads((Path.home() / "witness").read_text())
        for invalid in (note_sample(), dict(artifact, saved_ids=[]),
                        dict(artifact, request_id="other"), dict(artifact, sources=[])):
            self.assertEqual(self.recover(recording=invalid), {"status": "review"})
        self.assertEqual(self.recover(), {"status": "pending"})
        self.assertEqual(self.recover(recording=artifact)["status"], "verified")
        self.assertEqual(self.recover(recording=artifact), {"status": "review"})
        self.assertEqual(self.processes(), ["equivalent"])
        self.assertEqual(self.executions(), [artifact["request_id"]])

    def test_preserves_limits_and_requires_approval_before_first_claim(self):
        self.assertEqual(self.run_offer(approval=None), {"status": "approval_required"})
        report = self.run_offer()
        self.assertEqual(report["max_attempts"], 1)
        self.assertEqual(report["budget"], dict(attempt_seconds=60, total_seconds=360,
                                                attempt_tokens=2, total_tokens=2, spend_cents=0))
        self.assertEqual(self.recover()["artifact"], report["artifact"])
        reordered = replace(PREMISE, sources=SOURCES[::-1])
        self.assertEqual(self.recover(premise=reordered), {"status": "review"})
        self.assertEqual(self.recover(current=SOURCES[::-1])["status"], "verified")
        self.assertEqual(self.run_offer(), {"status": "equivalent"})

    def test_recheck_access_and_current_sources_before_history(self):
        self.run_offer()
        for project in POLICY.granted_projects:
            limited = replace(POLICY, granted_projects=POLICY.granted_projects - {project})
            self.assertEqual(self.run_offer(policy=limited), {"status": "denied"})
            self.assertEqual(self.recover(policy=limited), {"status": "denied"})
        self.assertEqual(self.run_offer(current=SOURCES[:2]), {"status": "incomplete"})
        self.assertEqual(self.recover(current=None), {"status": "incomplete"})
        changed = _rewrite("changed", "r2").sources
        self.assertEqual(self.run_offer(current=changed), {"status": "changed"})
        self.assertEqual(self.recover(current=changed), {"status": "changed"})
        same_id = Premise(OFFER, changed)
        self.assertEqual(self.run_offer(premise=same_id, approval=same_id, current=changed),
                         {"status": "review"})
        moved = SOURCES[:2] + (replace(SOURCES[2], project="Atlas"),)
        rebound = Premise(OFFER, moved)
        self.assertEqual(self.run_offer(premise=rebound, approval=rebound, current=moved),
                         {"status": "review"})

    def test_changed_decision_is_not_equivalent(self):
        item = json.loads(OFFER)
        item["request"]["decision_refs"] = ["d1"]
        for revision, status in (("r1", "measured"), ("r2", "review")):
            premise = Premise(json.dumps(item), SOURCES + (Source("d1", "Atlas", revision),))
            result = self.run_offer(premise.proposal, premise=premise, current=premise.sources,
                                    approval=premise)
            self.assertEqual(result["status"], status)

    def test_unavailable_observation_is_not_a_negative_result(self):
        with patch.object(roundtrip, "_execute", side_effect=OSError) as execute:
            self.assertEqual(self.run_offer(), {"status": "outage"})
            self.assertEqual(self.run_offer(), {"status": "review"})
            self.assertEqual(self.recover(), {"status": "pending"})
            execute.assert_called_once()

    def test_unavailable_or_damaged_history_never_starts_over(self):
        artifact = self.run_offer()["artifact"]
        header, claim, completion = self.path.read_bytes().splitlines(keepends=True)
        wrong_scope = history._line(dict(artifact=note_sample()))
        wrong_id = history._line(dict(artifact=dict(artifact, request_id="other")))
        with patch.object(roundtrip, "_execute") as execute:
            for data in (b"", header + claim[:-1], header + claim + completion[:-1],
                         header + claim + claim, header + completion,
                         header + claim + completion.replace(b"saved_ids", b"saved__id"),
                         header + claim + wrong_scope, header + claim + wrong_id):
                self.path.write_bytes(data)
                self.assertEqual(self.run_offer(), {"status": "review"})
                self.assertEqual(self.recover(), {"status": "review"})
            self.path.unlink()
            self.assertEqual(self.run_offer(), {"status": "review"})
            self.assertFalse(self.path.exists())
            execute.assert_not_called()

    def test_claim_must_sync_before_execution(self):
        with patch.object(os, "fsync", side_effect=OSError), patch.object(
                roundtrip, "_execute") as execute:
            self.assertEqual(self.run_offer(), {"status": "review"})
            execute.assert_not_called()
        self.assertEqual(self.recover(), {"status": "pending"})
        self.assertEqual(self.run_offer(), {"status": "review"})

    def test_failed_completion_append_preserves_private_recording(self):
        write = history._write

        def fail_completion(stream, data):
            if "artifact" in json.loads(data.partition(b" ")[2]):
                raise OSError
            write(stream, data)

        with patch.object(history, "_write", fail_completion):
            report = self.run_offer()
        self.assertEqual(set(report), {"status", "recording"})
        self.assertEqual(report["status"], "review")
        self.assertEqual(self.run_offer(), {"status": "review"})
        self.assertEqual(self.recover(), {"status": "pending"})
        result = self.recover(recording=report["recording"])
        self.assertEqual(result["status"], "verified")
        self.assertEqual(self.run_offer(), {"status": "equivalent"})

    def test_failed_completion_sync_can_leave_a_readable_completion(self):
        with patch.object(os, "fsync", side_effect=[None, OSError, OSError]):
            report = self.run_offer()
            self.assertEqual(report["status"], "review")
            self.assertEqual(self.recover(), {"status": "review"})
        result = self.recover()
        self.assertEqual(result["status"], "verified")
        self.assertEqual(result["artifact"], report["recording"])
        self.assertEqual(self.run_offer(), {"status": "equivalent"})

    def test_exclusive_initialization_and_private_storage(self):
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        with self.assertRaises(FileExistsError):
            history.initialize(self.path)
        for mode in (0o644, 0o400):
            self.path.chmod(mode)
            self.assertEqual(self.run_offer(), {"status": "review"})
        self.path.chmod(0o600)
        target = self.path.rename(self.path.with_name("target"))
        self.path.symlink_to(target)
        self.assertEqual(self.run_offer(), {"status": "review"})
        self.path.unlink()
        os.link(target, self.path)
        self.assertEqual(self.run_offer(), {"status": "review"})
        target.unlink()
        self.path.parent.chmod(0o755)
        self.assertEqual(self.run_offer(), {"status": "review"})
