"""Disposable services on loopback for the tests and the demonstration.

`TeamService` imitates Exograph for two workers who share a team vault. `LocalTeam` starts a
real Exograph binary in a temporary folder instead. `Relay` stands in front of either one, so
that the same faults can be tried on both. All names and tokens are invented.
"""
import http.client
import json
import os
import re
import secrets
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from integrations.exograph.client.fixture_server import (
    VAULT, FixtureServer, Memory, checksum, failure)
from integrations.exograph.client.smoke import SERVING, LocalExograph, SmokeFailure

ANSWER = 256 * 1024  # Longer text is cut.
WRITERS = ("agent:writer-a", "agent:writer-b")
CONFIG = """schema = 2
organisation = "smoke"

[people.ada]
teams = ["smoke"]

[agents.writer-a]
owner = "team:smoke"
teams = ["smoke"]

[agents.writer-b]
owner = "team:smoke"
teams = ["smoke"]
"""


class TeamMemory(Memory):
    """Both writers may add lines. The service stamps each line with its author."""

    def tool_status(self, worker, given):
        body = dict(super().tool_status("worker-a", given))
        body["server"].update(chain=[worker], vaults=[VAULT], write_vaults=[VAULT])
        return body

    def tool_read(self, worker, given):
        if given["note"] not in self.notes:
            return failure("not_found")
        lines = self.notes[given["note"]]
        first, end = given.get("lines", [1, len(lines)])
        end = min(end, len(lines))
        last = min(end, first + given.get("max_lines", 400) - 1)
        text = "\n".join(lines[first - 1:last]) + "\n"
        body = dict(loc=self.location(given["note"]), text=text[:ANSWER], truncated=last < end)
        if last < end:
            body["next"] = [last + 1, end]
        if len(text) > ANSWER:
            body["cut"] = True
        return body

    def tool_search(self, worker, given):
        hits = [dict(loc=self.location(note, place), scope="notes", score=1.0, text=[line],
                     by=dict(actor="agent:" + re.search(r"\(by:([a-z0-9-]+)@", line)[1], kind="ai"))
                for note, lines in sorted(self.notes.items())
                for place, line in enumerate(lines, 1)
                if line.startswith("- [") and given["query"] in line
                and note.startswith(given["path"] + "/")]
        first = int(given.get("cursor", 0))
        last = first + given["limit"]
        return dict(hits=hits[first:last], more=len(hits) > last, cursor=str(last), vaults=[VAULT])

    def tool_note_append(self, worker, given):
        note, expected = given["note"], given.get("expected_checksum")
        if given.get("vault") != VAULT:
            return failure("refused")
        if note in self.notes and "title" in given:
            return failure("invalid_argument")
        if expected != (checksum(self.notes[note]) if note in self.notes else None):
            return failure("stale_checksum" if note in self.notes else "not_found")
        added = []
        for line in given["observations"]:
            if len(line["text"]) > 2000 or "(by:" in line["text"]:
                return failure("invalid_line")
            added.append("- [%s] %s #%s (by:%s@%s 2026-01-02) (unsourced - owner fiat, %s) (2026-01-02)" % (
                line["category"], line["text"], line["provenance"], worker.partition(":")[2],
                "0a1b2c3d", line["unsourced"]))
        lines = self.notes.setdefault(note, ["# " + given.get("title", ""), ""])
        lines += added
        self.writes += 1
        places = range(len(lines) - len(added) + 1, len(lines) + 1)
        return dict(note=note, vault=VAULT, checksum=checksum(lines), write_id="fixture.%d" % self.writes,
                    author=dict(actor=worker, kind="ai"),
                    written=[dict(line=place, line_id=self.location(note, place)["line_id"])
                             for place in places])


class TeamService(FixtureServer):
    def __init__(self):
        super().__init__()
        self.memory = TeamMemory()
        self.tokens = {worker: "fixture-" + secrets.token_hex(16) for worker in WRITERS}


class LocalTeam(LocalExograph):
    """The same `url` and `tokens` from a real binary. Agents act for themselves here."""

    def start(self):
        root, log = os.path.join(self.folder, "root"), os.path.join(self.folder, "log")
        os.mkdir(root, 0o700)
        with open(os.path.join(root, "exograph.toml"), "w", encoding="utf-8") as config:
            config.write(CONFIG)
        # A home of its own, so that nobody's settings or repositories take part.
        environment = dict(HOME=self.folder, LANG="C.UTF-8", PATH=os.environ.get("PATH", os.defpath))
        self.tokens = {}
        for worker in WRITERS:
            issued = subprocess.run(
                [self.binary, "credential", "issue", "--root", root, "--as", worker,
                 "--expires", "1h"], env=environment, stdin=subprocess.DEVNULL,
                capture_output=True, timeout=30)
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


class Relay:
    """Passes requests on to a loopback service and counts the appends.

    `before` and `after` are each called once, around the next append. If `before` raises, the
    append is lost on the way and the caller gets no answer. `after` runs when the
    service has acted, and the caller then gets no answer. `down` refuses everything, and
    searches wait for the event in `hold`.
    """

    def __init__(self, url):
        self.target = urlsplit(url)
        self.appends, self.requests = 0, 0
        self.before = self.after = None
        self.down, self.hold = False, None
        self.lock = threading.Lock()
        relay = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                relay.answer(self, self.rfile.read(int(self.headers.get("Content-Length", 0))))

            do_DELETE = do_POST

        class Server(ThreadingHTTPServer):
            daemon_threads = True

            def handle_error(self, *_):
                pass  # Callers are killed on purpose.

        self.http = Server(("127.0.0.1", 0), Handler)
        self.url = "http://127.0.0.1:%d%s" % (self.http.server_address[1], self.target.path)

    def __enter__(self):
        self.thread = threading.Thread(target=self.http.serve_forever, args=(0.02,), daemon=True)
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.http.shutdown()
        self.http.server_close()
        self.thread.join()

    def _once(self, name):
        with self.lock:
            action = getattr(self, name)
            setattr(self, name, None)
        return action

    def answer(self, handler, body):
        with self.lock:
            self.requests += 1
        if self.down:
            handler.send_error(503)
            return
        if self.hold is not None and b'"search"' in body:
            self.hold.wait(10)
        appending = b'"note_append"' in body
        if appending:
            before = self._once("before")
            if before is not None:
                before()
            with self.lock:
                self.appends += 1
        headers = {name: value for name, value in handler.headers.items()
                   if name.lower() not in ("host", "connection", "content-length")}
        upstream = http.client.HTTPConnection(self.target.hostname, self.target.port, timeout=30)
        try:
            upstream.request(handler.command, self.target.path, body, headers)
            reply = upstream.getresponse()
            data = reply.read()
        finally:
            upstream.close()
        after = self._once("after") if appending else None
        if after is not None:
            after()
            return  # The connection closes without an answer.
        handler.send_response(reply.status)
        for name, value in reply.getheaders():
            if name.lower() not in ("connection", "content-length", "transfer-encoding",
                                    "server", "date"):
                handler.send_header(name, value)
        handler.send_header("Content-Length", str(len(data)))
        handler.end_headers()
        handler.wfile.write(data)
