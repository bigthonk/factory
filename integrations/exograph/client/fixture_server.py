"""A disposable loopback service that imitates the Exograph tools with invented notes.

It exists for the tests and the smoke command. It is not Exograph and checks very little.
"""
import hashlib
import json
import secrets
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

VAULT = "team/smoke"
PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26")
WORKERS = {"worker-a": "agent:smoke-writer", "worker-b": "agent:smoke-reader"}


def checksum(lines):
    return "sha256:" + hashlib.sha256("\n".join(lines).encode()).hexdigest()


def failure(code, message="synthetic failure"):
    return {"error": {"code": code, "message": message}}


class Memory:
    """Notes in a dictionary. Only worker-a may write."""

    def __init__(self):
        self.notes, self.writes = {}, 0

    def location(self, note, line=None):
        lines = self.notes[note]
        place = dict(note=note, vault=VAULT, checksum=checksum(lines))
        if line is not None:
            place.update(lines=[line, line], line_id=hashlib.sha256(lines[line - 1].encode()).hexdigest()[:12])
        return place

    def call(self, tool, worker, given):
        act = getattr(self, "tool_" + tool, None)
        return act(worker, given) if act else failure("invalid_argument")

    def tool_status(self, worker, given):
        return dict(
            server=dict(version="0.0.0-fixture", schema=2, role="reader", principal="smoke",
                        chain=[WORKERS[worker]], identity_trust="credential", vaults=[VAULT],
                        write_vaults=[VAULT] if worker == "worker-a" else []),
            totals=dict(repos=0, behind=0, max_lag_seconds=0), repos=[],
            vault=dict(notes=len(self.notes), lines=sum(map(len, self.notes.values())), defects=0,
                       drifted=0, rejected_authors=0, skipped=dict(oversize=0, unreadable=0)))

    def tool_search(self, worker, given):
        words = given["query"].lower().split()
        hits = [dict(loc=self.location(note, place), scope="notes", score=1.0,
                     by=dict(actor=WORKERS["worker-a"], kind="ai"),
                     **({"text": [line]} if given.get("verbosity") == "detailed" else {}))
                for note, lines in sorted(self.notes.items())
                for place, line in enumerate(lines, 1) if all(word in line.lower() for word in words)]
        return dict(hits=hits, more=False, vaults=[VAULT])

    def tool_read(self, worker, given):
        note = given.get("note")
        if note not in self.notes:
            return failure("not_found")
        return dict(loc=self.location(note), text="\n".join(self.notes[note]), truncated=False)

    def tool_links(self, worker, given):
        note = given.get("note")
        if note not in self.notes:
            return failure("not_found")
        edges = [dict(kind="relation", name="relates_to", depth=1, to=self.location(note),
                      **{"from": self.location(note, place)})
                 for place, line in enumerate(self.notes[note], 1) if line.startswith("- relates_to")]
        return dict(edges=edges, more=False)

    def tool_note_append(self, worker, given):
        note, expected = given["note"], given.get("expected_checksum")
        if worker != "worker-a" or given.get("vault", VAULT) != VAULT:
            return failure("refused")
        if (checksum(self.notes[note]) if note in self.notes else None) != expected:
            return failure("stale_checksum")
        lines = self.notes.setdefault(note, ["# " + given.get("title", "")])
        first = len(lines) + 1
        lines += ["- [%s] %s" % (line["category"], line["text"]) for line in given.get("observations", [])]
        lines += ["- %s [[%s]]" % (line["type"], line["target"]) for line in given.get("relations", [])]
        self.writes += 1
        return dict(note=note, vault=VAULT, checksum=checksum(lines), write_id="fixture.%d" % self.writes,
                    author=dict(actor=WORKERS[worker], kind="ai"),
                    written=[dict(line=place, line_id=self.location(note, place)["line_id"])
                             for place in range(first, len(lines) + 1)])


class FixtureServer:
    """`with FixtureServer() as server:` serves on a free loopback port until the block ends.

    `intercept(handler, message)` may answer a request itself and return True. `streamed`
    chooses between event streams and plain JSON. `context` puts TLS in front.
    """

    def __init__(self, intercept=None, streamed=True, context=None):
        self.tokens = {worker: "fixture-" + secrets.token_hex(16) for worker in WORKERS}
        self.memory, self.sessions, self.seen = Memory(), {}, []
        self.intercept, self.streamed = intercept, streamed
        self.lock = threading.Lock()
        fixture = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                fixture.answer(self, json.loads(self.rfile.read(int(self.headers["Content-Length"]))))

            def do_DELETE(self):
                fixture.answer(self, None)

            do_GET = do_DELETE

        class Server(ThreadingHTTPServer):
            daemon_threads = True

            def handle_error(self, *_):
                pass  # Tests hang up on purpose.

        self.http = Server(("127.0.0.1", 0), Handler)
        self.port = self.http.server_address[1]
        self.url = "%s://127.0.0.1:%d/mcp" % ("https" if context else "http", self.port)
        if context:
            self.http.socket = context.wrap_socket(self.http.socket, server_side=True,
                                                   do_handshake_on_connect=False)

    def __enter__(self):
        self.thread = threading.Thread(target=self.http.serve_forever, args=(0.02,), daemon=True)
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.http.shutdown()
        self.http.server_close()
        self.thread.join()

    def reply(self, handler, status, body=None, kind="application/json", headers=()):
        data = b"" if body is None else body if isinstance(body, bytes) else json.dumps(body).encode()
        handler.send_response(status)
        for name, value in (("Content-Type", kind), ("Content-Length", str(len(data))), *headers):
            handler.send_header(name, value)
        handler.end_headers()
        handler.wfile.write(data)

    def result(self, handler, number, result, headers=()):
        message = dict(jsonrpc="2.0", id=number, result=result)
        if not self.streamed:
            return self.reply(handler, 200, message, headers=headers)
        stream = b"id: 0\nretry: 3000\ndata: \n\ndata: " + json.dumps(message).encode() + b"\n\n"
        self.reply(handler, 200, stream, "text/event-stream", headers)

    def answer(self, handler, message):
        with self.lock:
            self.seen.append((handler.command, handler.path, dict(handler.headers.items()), message))
        if self.intercept and self.intercept(handler, message):
            return
        token = (handler.headers.get("Authorization") or "").partition("Bearer ")[2]
        worker = next((name for name, known in self.tokens.items() if known == token), None)
        session = handler.headers.get("Mcp-Session-Id")
        method = message.get("method") if message else None
        if worker is None:
            self.reply(handler, 401, failure("refused", "unauthorized"), headers=[("WWW-Authenticate", "Bearer")])
        elif method == "initialize":
            session = secrets.token_hex(16)
            self.sessions[session] = worker
            asked = message["params"]["protocolVersion"]
            self.result(handler, message["id"], dict(
                protocolVersion=asked if asked in PROTOCOLS else PROTOCOLS[0], capabilities=dict(tools={}),
                serverInfo=dict(name="exograph", version="0.0.0-fixture")), [("Mcp-Session-Id", session)])
        elif self.sessions.get(session) != worker:
            self.reply(handler, 404, b"Not Found: Session not found\n", "text/plain")
        elif handler.command == "DELETE":
            self.sessions.pop(session, None)
            self.reply(handler, 202)
        elif "id" not in message:
            self.reply(handler, 202)
        else:
            with self.lock:
                body = self.memory.call(message["params"]["name"], worker, message["params"]["arguments"])
            self.result(handler, message["id"], dict(
                structuredContent=body, content=[dict(type="text", text=json.dumps(body))],
                isError="error" in body))
