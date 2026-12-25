"""Try the hosted client on a disposable local service and print one JSON line per step.

By default the service is the bundled fixture. `--exograph PATH` starts a real Exograph
binary on loopback with an invented root in a temporary folder, and removes it afterwards.
There is no option for any other service.
"""
import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time

from integrations.exograph.client.fixture_server import VAULT, WORKERS, FixtureServer
from integrations.exograph.client.hosted import ClientConfig, HostedClient
from integrations.exograph.client.model import ClientError, Observation, Relation, Unavailable

NOTE, TITLE = "smoke/queue-format.md", "Smoke queue format"
CONFIG = """schema = 2
organisation = "smoke"

[people.ada]
teams = ["smoke"]

[people.ben]
teams = []

[agents.smoke-writer]
owner = "person:ada"

[agents.smoke-reader]
owner = "person:ben"
"""
OWNERS = {"worker-a": "person:ada", "worker-b": "person:ben"}
SERVING = re.compile(r"over HTTP at (http://127\.0\.0\.1:\d+/mcp)")


class SmokeFailure(Exception):
    pass


class LocalExograph:
    """The same `url` and `tokens` as the fixture, from a real binary and a temporary root."""

    def __init__(self, binary):
        self.binary = shutil.which(binary)
        if self.binary is None:
            raise SmokeFailure("no such binary")
        self.binary = os.path.abspath(self.binary)

    def __enter__(self):
        self.folder, self.process = tempfile.mkdtemp(prefix="factory-memory-smoke-"), None
        try:
            self.start()
        except BaseException:
            self.__exit__()
            raise
        return self

    def start(self):
        root, log = os.path.join(self.folder, "root"), os.path.join(self.folder, "log")
        os.mkdir(root, 0o700)
        with open(os.path.join(root, "exograph.toml"), "w", encoding="utf-8") as config:
            config.write(CONFIG)
        # A home of its own, so that nobody's settings or repositories take part.
        environment = dict(HOME=self.folder, LANG="C.UTF-8", PATH=os.environ.get("PATH", os.defpath))
        self.tokens = {}
        for worker, agent in WORKERS.items():
            issued = subprocess.run(
                [self.binary, "credential", "issue", "--root", root, "--as", agent,
                 "--for", OWNERS[worker], "--expires", "1h"],
                env=environment, stdin=subprocess.DEVNULL, capture_output=True, timeout=30)
            if issued.returncode:
                raise SmokeFailure("the binary issued no credential")
            self.tokens[worker] = json.loads(issued.stdout)["token"]
        with open(log, "wb") as output:
            self.process = subprocess.Popen(
                [self.binary, "serve", "--root", root, "--http", "127.0.0.1:0"],
                env=environment, stdin=subprocess.DEVNULL, stdout=output, stderr=output)
        end = time.monotonic() + 30
        while time.monotonic() < end and self.process.poll() is None:
            with open(log, encoding="utf-8", errors="replace") as output:
                serving = SERVING.search(output.read())
            if serving:
                self.url = serving.group(1)
                return
            time.sleep(0.05)
        raise SmokeFailure("the binary did not start to serve")

    def __exit__(self, *_):
        if self.process is not None and self.process.poll() is None:
            self.process.send_signal(signal.SIGTERM)
            try:
                self.process.wait(45)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
        shutil.rmtree(self.folder)


def expect(kind, call, *arguments, **options):
    """Returns the diagnostic of the failure that `call` must end in."""
    try:
        call(*arguments, **options)
    except ClientError as error:
        if error.kind == kind:
            return error.diagnostic()
        raise
    raise SmokeFailure("a call that must fail did not")


def settle(call, good, seconds=20):
    """Repeats a read until the index shows the note. Only reads may be repeated."""
    end = time.monotonic() + seconds
    while True:
        try:
            result = call()
            if good(result):
                return result
        except Unavailable as error:
            if error.reason != "not_indexed":
                raise
        if time.monotonic() > end:
            raise SmokeFailure("the index did not show the note")
        time.sleep(0.2)


def check(holds):
    if not holds:
        raise SmokeFailure("an answer is not what this step expects")


def steps(service):
    config = ClientConfig(enabled=True, endpoint=service.url, allow_loopback_http=True)

    def client(worker):
        return HostedClient(config, lambda: service.tokens[worker])

    yield "disabled by default", expect("disabled", HostedClient().open)
    yield "wrong credential", expect("authentication", HostedClient(config, lambda: "not-a-credential").open)

    writer = client("worker-a").open()
    status = writer.status()
    check(status.chain[-1] == WORKERS["worker-a"] and VAULT in status.write_vaults)
    yield "status", dict(notes=status.notes)

    decision = Observation("decision", "Workers exchange the synthetic queue as JSON Lines", "stated",
                           unsourced="Invented for the smoke command")
    made = writer.note_append(NOTE, vault=VAULT, title=TITLE, observations=[decision],
                              relations=[Relation("relates_to", TITLE)])
    check(len(made.lines) == 2)
    yield "create a note", dict(lines=len(made.lines))

    found = settle(lambda: writer.search("synthetic queue", vaults=[VAULT], detailed=True),
                   lambda page: page.hits)
    check(found.hits[0].location.line_id == made.lines[0].line_id)
    yield "search", dict(hits=len(found.hits))

    document = writer.read(note=NOTE, vault=VAULT)
    check(document.location.checksum == made.checksum and decision.text in document.text)
    yield "read", dict(same_checksum=True)

    links = settle(lambda: writer.links(note=NOTE, vault=VAULT, kinds=["relation"]), lambda page: page.links)
    yield "links", dict(relations=len({link.source.line_id for link in links.links}))

    again = Observation("decision", "A second synthetic line", "stated", unsourced="Invented as well")
    writer.note_append(NOTE, vault=VAULT, expected_checksum=made.checksum, observations=[again])
    yield "append", dict(lines=1)
    yield "append to a stale copy", expect(
        "conflict", writer.note_append, NOTE, vault=VAULT, expected_checksum=made.checksum,
        observations=[again])

    with client("worker-b") as reader:
        yield "write without permission", expect(
            "denied", reader.note_append, "smoke/other.md", vault=VAULT, title="Other", observations=[again])
    check(writer.close())
    yield "close", expect("invalid_request", writer.status)


def main(arguments=None):
    parser = argparse.ArgumentParser(description=__doc__.partition("\n")[0])
    parser.add_argument("--exograph", metavar="PATH", help="an Exograph binary to run instead of the fixture")
    options = parser.parse_args(arguments)
    try:
        with LocalExograph(options.exograph) if options.exograph else FixtureServer() as service:
            for step, result in steps(service):
                print(json.dumps(dict(step=step, result=result)))
    except ClientError as error:
        print(json.dumps(dict(step="failed", result=error.diagnostic())))
        return 1
    except SmokeFailure as error:
        print(json.dumps(dict(step="failed", result=str(error))))
        return 1
    print(json.dumps(dict(step="passed", service="exograph" if options.exograph else "fixture")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
