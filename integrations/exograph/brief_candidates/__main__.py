"""Exercise a fictional review. Only the temporary audit export goes to disk."""
import json
from dataclasses import asdict, replace
from pathlib import Path
from tempfile import TemporaryDirectory

from integrations.exograph.audit_export import opaque
from integrations.exograph.audit_export.export import assemble
from integrations.exograph.policy import Context, Source
from integrations.exograph.reconciliation.reader import located, locator
from integrations.exograph.worker_write.record import build, note_path, sha256

from . import Access, Review, Scope, Support, propose

ACCESS = Access(True, "p1", "sample/export", "sample-service", "sample-vault")
REVISION = "ab" * 20
FIX = "Streaming rows keeps the exporter within its buffer limit."
LIMIT = "The batch format in this project requires one header."


def example(folder, *, constraint=False):
    """Simulate an approved observation and a later worker's retained edit."""
    topic = "header" if constraint else "buffer"
    source = Source("check-1", "harness", ACCESS.repository, sha256("check passed"),
                    shared=True, revision=REVISION)
    context = Context(ACCESS.repository, "7", "trial", "first", REVISION, "agent:writer",
                      ACCESS.vault, "repositories/sample/export/issues",
                      frozenset(), frozenset({"reviewer"}), {"event:check": source})
    note = dict(version=1, repository=context.repository, issue=context.issue,
                run=context.run, attempt=context.attempt, revision=context.revision,
                recorded_by=context.actor, author=context.actor, vault=context.vault,
                path=note_path(context.repository, context.issue), model=None,
                kind="observation", topic=topic, finding=LIMIT if constraint else FIX,
                rationale="The batch passed the export check.", uncertainty=None,
                next_action=None, disagrees_with=[],
                citations=[dict(source="event:check", origin=source.origin, author=source.author,
                                digest=source.digest, revision=source.revision)])
    saved = located(build(note, sha256(note)), ACCESS.server)
    evidence = locator(saved)
    name = opaque(ACCESS.project, evidence)

    def write(label, rows):
        path = folder / label
        path.write_text("".join(json.dumps(dict(project=ACCESS.project, issue="8", **row))
                                + "\n" for row in rows), encoding="ascii")
        return path

    job = write("job.jsonl", [
        dict(id="start", minute=1, kind="started", attempt="second"),
        dict(id="stop", minute=5, kind="stopped", attempt="second"),
        dict(id="land", minute=6, kind="landed", change="patch"),
        dict(id="accept", minute=7, kind="accepted", changes=["patch"])])
    memory = write("memory.jsonl", [
        dict(id="assign", minute=1, kind="assigned", attempt="second", memory="on",
             worker="reader", task="fix", model="sample", size="small", risk="low"),
        dict(id="snapshot", minute=1, kind="available", attempt="second", evidence=[evidence])])
    observations = write("observations.jsonl", [
        dict(id="use", minute=8, kind="handoff", attempt="second", evidence=evidence,
             writer=context.actor, actions=[
                 dict(id="edit", minute=4, change="patch", superseded=False,
                      check=dict(minute=8, by="checker", retained=True))])])
    bundle, _ = assemble(project=ACCESS.project, start=0, end=10, as_of=10,
                         job=job, memory_log=memory, observations=observations)
    path = folder / "export.json"
    path.write_text(json.dumps(bundle), encoding="ascii")
    facts = Support(sha256(asdict(saved)), context, control=False, current=True, conflicted=False)
    scope = Scope(("batch-export",), expires=20, capability=None if constraint else "streaming")
    return path, dict(access=ACCESS, now=10, records=(saved,), support={name: facts},
                      rules={topic: scope}, decisions={})


def demo(folder):
    path, args = example(folder)
    name = next(iter(args["support"]))

    def show(case):
        result, = propose(path, **args)
        print(json.dumps(dict(case=case, status=result.status, reason=result.reason)))
        return result

    pending = show("retained fix")
    args["decisions"][name] = Review("reviewer", "approve", pending.digest)
    show("capability review")
    scope = args["rules"]["buffer"]
    args["rules"]["buffer"] = replace(scope, capability=None)
    show("same review for whole project")
    args["rules"]["buffer"] = scope
    bundle = json.loads(path.read_text())
    bundle[ACCESS.project]["audit"][0]["actions"][0]["id"] = "another-edit"
    path.write_text(json.dumps(bundle))
    show("changed evidence")
    bundle[ACCESS.project]["events"].append(
        dict(id="reopen", minute=10, kind="reopened", issue=opaque(ACCESS.project, "8")))
    path.write_text(json.dumps(bundle))
    show("reopened issue")
    path, args = example(folder, constraint=True)
    show("project constraint")


if __name__ == "__main__":
    with TemporaryDirectory() as directory:
        demo(Path(directory))
