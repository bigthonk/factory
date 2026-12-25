"""Take two synthetic handoffs through review, a crash, a race and a repeated delivery.

Every command runs as a process of its own against an HTTP service on loopback. By default
that is a bundled imitation. `--exograph PATH` starts a real Exograph binary instead, in a
temporary folder that is removed afterwards. There is no option for any other service.
"""
import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event

from integrations.exograph.client.hosted import ClientConfig, HostedClient
from integrations.exograph.client.model import NotFound
from integrations.exograph.client.smoke import SmokeFailure
from integrations.exograph.worker_write.record import note_path, parse
from integrations.exograph.worker_write.service import VAULT, LocalTeam, Relay, TeamService

FIXTURES = Path(__file__).with_name("fixtures")
ROOT = Path(__file__).resolve().parents[3]
WORKERS = {"agent:writer-a": "WRITER_A_MEMORY_TOKEN", "agent:writer-b": "WRITER_B_MEMORY_TOKEN"}


def example(name):
    return [json.loads((FIXTURES / ("%s.%s.json" % (name, part))).read_text(encoding="utf-8"))
            for part in ("task", "result")]


def hypothesis(attempt, actor, topic, finding):
    """Another synthetic attempt at issue 7, with a guess that cites nothing."""
    task, _ = example("format")
    task["attempt"].update(attempt=attempt, actor=actor)
    task.update(topic=topic, decisions=[], anchors=[], sources={})
    for event in task["events"]:
        event["attempt"] = attempt
    return task, dict(outcome="succeeded", basis="agent_hypothesis", finding=finding,
                      rationale="The writer opens the file late.", evidence=[],
                      uncertainty="Nobody has measured this.", next_action="Try it once.")


class Desk:
    """An operator's folder with settings, decisions and one journal for each machine."""

    def __init__(self, folder, service, relay):
        self.folder, self.service, self.relay = Path(folder), service, relay
        self.environment = dict({name: os.environ[name] for name in ("PATH", "SYSTEMROOT")
                                 if name in os.environ}, PYTHONDONTWRITEBYTECODE="1")
        self.settings = json.loads((FIXTURES / "settings.json").read_text(encoding="utf-8"))
        self.settings.update(endpoint=relay.url, allow_loopback_http=True)
        self.save("settings.json", self.settings)
        self.save("elsewhere.json", dict(self.settings, journal="elsewhere.sqlite"))

    def save(self, name, value):
        path = self.folder / name
        path.write_text(json.dumps(value), encoding="utf-8")
        path.chmod(0o600)
        return str(path)

    def start(self, command, *options, settings="settings.json", tokens=True):
        """Start one command as a new process, with a credential only where it needs one."""
        environment = dict(self.environment)
        if tokens:
            environment.update({variable: self.service.tokens[worker]
                                for worker, variable in WORKERS.items()})
        return subprocess.Popen(
            [sys.executable, "-m", "integrations.exograph.worker_write", command,
             "--settings", str(self.folder / settings), *options],
            cwd=ROOT, env=environment, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL)

    def handoff(self, name, task, result):
        self.save(name + ".task.json", task)
        self.save(name + ".result.json", result)

    def inputs(self, name):
        task = json.loads((self.folder / (name + ".task.json")).read_text(encoding="utf-8"))
        return ("--task", str(self.folder / (name + ".task.json")),
                "--result", str(self.folder / (name + ".result.json")),
                "--current-revision", task["attempt"]["revision"])

    def run(self, command, name, **options):
        process = self.start(command, *self.inputs(name), **options)
        output, _ = process.communicate(timeout=60)
        answer = json.loads(output)
        if command == "preview":
            self.save(name + ".preview.json", answer)
        return answer

    def decide(self, name, choice):
        process = self.start("decide", "--preview", str(self.folder / (name + ".preview.json")),
                             "--approver", "person:oscar", "--" + choice, tokens=False)
        output, _ = process.communicate(timeout=60)
        return json.loads(output)

    def crash(self, name):
        """Kill the process when its append has landed and before it learns that."""
        started, processes = Event(), []

        def kill():
            started.wait(60)
            processes[0].kill()

        self.relay.after = kill
        processes.append(self.start("commit", *self.inputs(name)))
        started.set()
        [process] = processes
        process.communicate(timeout=60)
        return process.returncode

    def lines(self, issue):
        """The record lines of one note, read by a client of its own."""
        config = ClientConfig(enabled=True, endpoint=self.service.url, allow_loopback_http=True)
        with HostedClient(config, lambda: self.service.tokens["agent:writer-b"]) as client:
            try:
                text = client.read(note=note_path("sample/export", issue), vault=VAULT).text
            except NotFound:
                return []
        return [line for line in text.split("\n") if parse(line, VAULT, note_path(
            "sample/export", issue))]

    def records(self, issue):
        found = [parse(line, VAULT, note_path("sample/export", issue)) for line in self.lines(issue)]
        return ["%s by %s" % (saved.candidate["attempt"], saved.record.author) for saved in found]


def steps(desk):
    def row(step, answer, issue=7):
        return dict(step=step, status=answer["status"], reasons=answer.get("reasons", []),
                    records=desk.records(issue), appends=desk.relay.appends)

    desk.handoff("format", *example("format"))
    desk.handoff("sorting", *example("sorting"))
    yield row("preview the first handoff", desk.run("preview", "format"))
    yield row("commit without a decision", desk.run("commit", "format"))
    yield row("approve it", desk.decide("format", "approve"))

    task, result = example("format")
    desk.handoff("changed", task, dict(result, next_action="Use sorted keys."))
    yield row("commit changed content", desk.run("commit", "changed"))

    yield row("preview the second handoff", desk.run("preview", "sorting"), 8)
    yield row("decline it", desk.decide("sorting", "reject"), 8)
    yield row("commit the declined handoff", desk.run("commit", "sorting"), 8)

    code = desk.crash("format")
    yield row("crash after the append", dict(status="killed" if code else "finished"))
    before = desk.lines(7)
    yield row("restart", desk.run("commit", "format"))
    yield row("deliver again", desk.run("commit", "format"))

    desk.handoff("empty", *hypothesis("7:2", "agent:writer-b", "empty-input",
                                      "Empty input may leave no file"))
    desk.handoff("rival", *hypothesis("7:3", "agent:writer-a", "file-names",
                                      "Long names may be cut"))
    for name in ("empty", "rival"):
        desk.run("preview", name)
        desk.decide(name, "approve")
    rival = []
    desk.relay.before = lambda: rival.append(
        desk.run("commit", "rival", settings="elsewhere.json"))
    answer = desk.run("commit", "empty")
    yield row("another machine writes first", rival[0])
    yield row("the slower writer", answer)
    yield dict(step="earlier lines unchanged", holds=desk.lines(7)[:1] == before)

    desk.save("settings.json", dict(desk.settings, enabled=False))
    requests = desk.relay.requests
    yield row("switched off", desk.run("commit", "empty"))
    yield dict(step="requests while switched off", count=desk.relay.requests - requests)


def main(arguments=None):
    parser = argparse.ArgumentParser(description=__doc__.partition("\n")[0])
    parser.add_argument("--exograph", metavar="PATH",
                        help="an Exograph binary to run instead of the imitation")
    options = parser.parse_args(arguments)
    try:
        with LocalTeam(options.exograph) if options.exograph else TeamService() as service:
            with Relay(service.url) as relay, TemporaryDirectory() as folder:
                for row in steps(Desk(folder, service, relay)):
                    print(json.dumps(row), flush=True)
    except SmokeFailure as error:
        print(json.dumps(dict(step="failed", reason=str(error))))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
