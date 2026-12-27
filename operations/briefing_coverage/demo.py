"""Build four synthetic, private projections for the offline replay."""
import json
import subprocess
import sys
import tempfile
from dataclasses import replace
from pathlib import Path

from integrations.exograph.client.model import Status
from integrations.exograph.delivery_receipts import create_spec
from integrations.exograph.runtime_status import Target, capture
from integrations.exograph.worker_read.snapshot import note_path
from workers.assignment_evidence import demo, receiver, serialize

from . import Scope


def render(scope, attempt, cached_at, rendered_at):
    query = replace(demo.QUERY, repository=scope.repository)
    location = replace(demo.DOCUMENT.location, note=note_path(scope.repository))
    document = replace(demo.DOCUMENT, location=location)
    prepared, spec = create_spec(
        demo.assignment(attempt, 9, "abstain"), query, vault=scope.vault,
        document=document, catalog=demo.CATALOG,
        review=replace(demo.REVIEW, repository=scope.repository),
        cached_at=cached_at, now=rendered_at)
    return document, prepared, spec


def refresh(scope, at):
    document, prepared, _ = render(scope, "refresh", at, at)
    target = Target("reader", "fixture", "refresh", scope.repository,
                    scope.vault, "reader", "1.0.0")
    status = Status("1.0.0", "reader", ("reader",), "credential", (scope.vault,),
                    (), 0, 0, 0, 1, 1)
    receipt = capture(target.worker, target.endpoint, target.attempt, at,
                      status=status, document=document, brief=prepared.brief)
    return scope.poll(target, receipt)


def launch(scope, attempt, cached_at, rendered_at, at):
    _, prepared, selected = render(scope, attempt, cached_at, rendered_at)
    request = prepared.request
    with tempfile.TemporaryDirectory() as home:
        output = subprocess.check_output(
            [sys.executable, "-I", "-S", str(Path(receiver.__file__).resolve())],
            input=serialize(request), cwd=home, env={"HOME": home}, timeout=5)
    return (scope.start(request.issue, attempt, at, eligible=True),
            scope.delivery(request.issue, attempt, at, selected=selected,
                           received_digest=json.loads(output)["receipt"],
                           origin=selected, max_age=10))


def example():
    projects = {}
    for alias in ("p1", "p2", "p3", "p4"):
        scope = Scope(alias, "sample/" + alias, "demo")
        polls = [refresh(scope, at) for at in (95, 103)]
        feeds = dict(polls=polls, starts=[], deliveries=[], gaps=[])
        projects[alias] = feeds
        if alias == "p2":
            start, receipt = launch(scope, "first", 95, 100, 105)
            feeds.update(starts=[start], deliveries=[receipt])
        elif alias == "p3":
            feeds.update(starts=None, deliveries=None, gaps=[[100, 110]])
        elif alias == "p4":
            start, receipt = launch(scope, "first", 103, 104, 105)
            feeds.update(starts=[start], deliveries=[receipt])
    return dict(now=110, projects=projects)


if __name__ == "__main__":
    print(json.dumps(example()))
