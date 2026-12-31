"""Take one approved investigation from request to result. Prints JSON.

Exit status 0 means that the command produced what it names, whatever the outcome was. 1 means
that a request was held or denied, or that an export came from different sources. 2 means that
the input, the export, the state or an operator file is unusable.
"""
import argparse
import json
import sqlite3
import sys
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

from integrations.exograph.investigations import Desk, verify
from integrations.exograph.investigations.request import (
    content, digest, is_id, load_config, load_json, parse_request,
)

FIXTURES = Path(__file__).with_name("fixtures")


def preview(request, project, queue_item, config):
    """Show exactly what an approval would cover, with a row for the operator to complete."""
    request = parse_request(request)
    settings = config.policy["tests"].get(request["test_id"])
    if settings is None:
        raise ValueError("the policy does not allow this test")
    agreed = content(project, queue_item, request, settings)
    row = dict(version=1, id=None, request_id=request["id"], queue_item=queue_item,
               approver=None, decision=None, digest=digest(agreed))
    return dict(content=agreed, approval=row)


def simulate(config, request, subject):
    """Point the policy at another subject and approve that as the fictional operator would."""
    tests = {request["test_id"]: dict(subject=subject,
                                      timeout_seconds=2 if subject == "stalled" else 20)}
    config = replace(config, policy=dict(config.policy, tests=tests))
    row = preview(request, config.policy["project"], config.approvals[0]["queue_item"], config)
    return replace(config, approvals=[dict(row["approval"], id="approval-replay",
                                           approver="operator-1", decision="approve")])


def replay(out):
    """Yield each step of the fixture round trip, using a real child process for each attempt."""
    request, config = load_json(FIXTURES / "request.json"), load_config(FIXTURES)
    project, name = config.policy["project"], request["id"]

    def step(label, answer):
        shown = ("status", "reasons", "queue_item", "duplicate", "outcome", "attempt_id",
                 "verified", "attempts")
        return dict(step=label, **{key: answer[key] for key in shown if key in answer})

    unapproved = replace(config, approvals=[])
    yield step("intake without approval", Desk(out / "state").intake(request, project, unapproved))
    yield step("intake", Desk(out / "state").intake(request, project, config))
    yield step("intake again after restart", Desk(out / "state").intake(request, project, config))
    for subject in ("reconcile", "append_again", "ack_kept", "stalled"):
        chosen = config if subject == "reconcile" else simulate(config, request, subject)
        desk = Desk(out / ("state" if subject == "reconcile" else f"state-{subject}"))
        desk.intake(request, project, chosen)
        for _ in range(request["max_attempts"]):  # A finished request just returns its result.
            answer = desk.run(name, chosen)
        yield step(f"run {subject}", answer)
        desk.export(name, out / subject)
        yield step(f"verify {subject}", verify(out / subject))


def main(arguments=None):
    parser = argparse.ArgumentParser(prog="investigations", description=__doc__.partition("\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("preview", "intake"):
        command = commands.add_parser(name)
        command.add_argument("request", type=Path)
        command.add_argument("--project", required=True, help="the project this request came from")
        command.add_argument("--config", type=Path, required=True, help="the operator's directory")
        if name == "preview":
            command.add_argument("--queue-item", required=True, help="an issue in queue.json")
    commands.choices["intake"].add_argument("--state", type=Path, required=True)
    command = commands.add_parser("run")
    command.add_argument("request_id")
    command.add_argument("--config", type=Path, required=True, help="the operator's directory")
    command.add_argument("--state", type=Path, required=True)
    command = commands.add_parser("export")
    command.add_argument("request_id")
    command.add_argument("directory", type=Path, help="a directory that does not exist yet")
    command.add_argument("--state", type=Path, required=True)
    command = commands.add_parser("verify")
    command.add_argument("directory", type=Path)
    command = commands.add_parser("replay", help="run the offline fixtures in a temporary place")
    command.add_argument("--out", type=Path, help="keep the results in this new directory")
    options = parser.parse_args(arguments)
    try:
        if options.command == "replay":
            with TemporaryDirectory() as temporary:
                if options.out:
                    options.out.mkdir(mode=0o700, parents=True)
                for line in replay(options.out or Path(temporary)):
                    print(json.dumps(line), flush=True)
            return 0
        if options.command == "preview":
            answer = preview(load_json(options.request), options.project, options.queue_item,
                             load_config(options.config))
        elif options.command == "intake":
            answer = Desk(options.state).intake(load_json(options.request), options.project,
                                                load_config(options.config))
        elif options.command == "run":
            if not is_id(options.request_id):
                raise ValueError("invalid request id")
            answer = Desk(options.state).run(options.request_id, load_config(options.config))
        elif options.command == "export":
            answer = Desk(options.state).export(options.request_id, options.directory)
        else:
            answer = verify(options.directory)
    except (OSError, ValueError, sqlite3.Error) as error:
        reason = "cannot read or write a file"
        if isinstance(error, ValueError):
            reason = str(error)
        elif isinstance(error, sqlite3.Error):
            reason = "the state directory's journal is busy or damaged"
        print(json.dumps(dict(status="unusable", reasons=[reason])))
        return 2
    print(json.dumps(answer, indent=2))
    refused = answer.get("status") in ("held", "denied") or answer.get("verified") is False
    return 1 if refused else 0


if __name__ == "__main__":
    sys.exit(main())
