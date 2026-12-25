"""Offline tests: fake transports, and disposable servers on this machine's loopback."""
import contextlib
import http.client
import io
import json
import logging
import os
import shutil
import socket
import ssl
import subprocess
import tempfile
import threading
import time
import traceback
import unittest
from unittest.mock import Mock, patch

from integrations.exograph.client import model, smoke, wire
from integrations.exograph.client.fixture_server import VAULT, FixtureServer, failure
from integrations.exograph.client.hosted import (
    ClientConfig, HostedClient, events, secret_from_env, secret_from_file)
from integrations.exograph.client.model import ClientError, ConfigurationError, Observation, Relation
from integrations.exograph.client.wire import (
    Cancellation, Deadline, Endpoint, HttpTransport, Request, Stop, TransportFailure, tls_context)

TOKEN = "synthetic-token-0001"
CANARY = "CANARY-private-handoff"
LINE = Observation("decision", CANARY, "stated", unsourced="invented")
STATUS = dict(
    server=dict(version="1", role="reader", chain=["agent:one"], vaults=[], write_vaults=[]),
    totals=dict(repos=0, behind=0, max_lag_seconds=0), vault=dict(notes=0, lines=0))
RECEIPT = dict(note="a.md", vault=VAULT, checksum="sha256:0", write_id="w.1", written=[dict(line=1, line_id="0" * 12)])


def enabled(**settings):
    return ClientConfig(**dict(dict(enabled=True, endpoint="https://memory.example/mcp", timeout=5,
                                    write_timeout=5), **settings))


def tool(body, **extra):
    return dict(dict(structuredContent=body, isError="error" in body), **extra)


class Reply:
    def __init__(self, status=200, body=b"", kind="application/json", chunks=None, **headers):
        self.status, self.closed = status, False
        self._chunks = [body] if chunks is None else chunks
        self._headers = {"content-type": kind,
                         **{name.lower().replace("_", "-"): value for name, value in headers.items()}}

    def header(self, name):
        return self._headers.get(name.lower())

    def chunks(self):
        for chunk in self._chunks:
            if isinstance(chunk, Exception):
                raise chunk
            yield chunk

    def close(self):
        self.closed = True


class FakeTransport:
    """Opens a session by itself, and answers each tool call with `respond(message)`: a tool
    result, a `Reply` or an exception to raise."""

    def __init__(self, respond=None, initialize=None, session="fake-session"):
        self.respond, self.initialize, self.session = respond, initialize, session
        self.requests = []

    def exchange(self, request, deadline):
        message = json.loads(request.body) if request.body else None
        self.requests.append((request, message))
        if message is None or "id" not in message:
            return Reply(202)
        if message["method"] == "initialize":
            outcome = dict(dict(protocolVersion="2025-11-25", capabilities=dict(tools={}),
                                serverInfo=dict(name="exograph", version="1")), **(self.initialize or {}))
        else:
            outcome = self.respond(message)
        if isinstance(outcome, Exception):
            raise outcome
        if isinstance(outcome, Reply):
            return outcome
        body = json.dumps(dict(jsonrpc="2.0", id=message["id"], result=outcome)).encode()
        extra = dict(mcp_session_id=self.session) if message["method"] == "initialize" else {}
        return Reply(body=body, **extra)

    def methods(self):
        return [message["method"] if message else request.method for request, message in self.requests]


def fake(respond=None, **settings):
    transport = FakeTransport(respond)
    return HostedClient(enabled(**settings), lambda: TOKEN, transport).open(), transport


def append(client, **options):
    return client.note_append("a.md", vault=VAULT, title="T", observations=[LINE], **options)


class RawServer:
    """Accepts connections on loopback and runs `serve(connection, request)` for each."""

    def __init__(self, serve, read_body=True):
        self.serve, self.read_body, self.requests = serve, read_body, []
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.port = self.listener.getsockname()[1]
        self.url = "http://127.0.0.1:%d/mcp" % self.port

    def __enter__(self):
        threading.Thread(target=self.run, daemon=True).start()
        return self

    def run(self):
        while True:
            try:
                connection, _ = self.listener.accept()
            except OSError:
                return
            threading.Thread(target=self.handle, args=(connection,), daemon=True).start()

    def handle(self, connection):
        with connection, contextlib.suppress(OSError):
            stream = connection.makefile("rb")
            request = list(iter(stream.readline, b"\r\n"))
            if self.read_body:  # Closing with a part unread would reset the connection.
                stream.read(sum(int(line[15:]) for line in request if line.startswith(b"Content-Length:")))
            self.requests.append(request)
            self.serve(connection, request)

    def __exit__(self, *_):
        self.listener.close()


class Case(unittest.TestCase):
    def fails(self, kind, call, *arguments, **options):
        with self.assertRaises(ClientError) as caught:
            call(*arguments, **options)
        self.assertEqual(caught.exception.kind, kind, caught.exception)
        return caught.exception


class OptInTests(Case):
    def test_off_by_default_and_touches_nothing(self):
        for config in (ClientConfig(), ClientConfig(endpoint="https://memory.example/mcp")):
            secret = Mock()
            client = HostedClient(config, secret)
            with patch("socket.socket") as opened, patch("socket.getaddrinfo") as looked_up:
                for call in (client.open, client.status, lambda: client.search("x"),
                             lambda: client.read(note="a.md"), lambda: client.links(note="a.md"),
                             lambda: append(client), lambda: client.search(""), client.read, client.links,
                             lambda: client.note_append("a.md", vault=VAULT)):
                    self.fails("disabled", call)
                self.assertFalse(client.close())
            for untouched in (secret, opened, looked_up):
                untouched.assert_not_called()

    def test_settings_are_checked_before_use(self):
        for settings in (dict(enabled="false"), dict(enabled=1), dict(timeout=0), dict(timeout=float("nan")),
                         dict(timeout=True), dict(write_timeout=1e9), dict(max_request_bytes=1),
                         dict(max_response_bytes=2 ** 40), dict(allow_loopback_http="yes")):
            with self.subTest(settings=settings):
                with self.assertRaises(ConfigurationError):
                    HostedClient(enabled(**settings))

    def test_endpoint_rules(self):
        for url in ("https://memory.example/mcp", "https://memory.example:8443/mcp", "https://[::1]/mcp"):
            self.assertTrue(Endpoint(url).secure)
        for url in (None, "", "memory.example/mcp", "ftp://memory.example/", "https:///mcp",
                    "https://user:pass@memory.example/mcp", "https://memory.example/mcp?token=x",
                    "https://memory.example/mcp#x", "https://memory.example:99999/", "https://memory.example:0/",
                    "https://memory.example\\@other.example/", "https://memory.example/a b",
                    "https://memory.example/\r\nX: y", "https://[::1/mcp", "http://memory.example/mcp",
                    "http://localhost:1/mcp", "http://192.0.2.1/mcp", "http://127.0.0.1.example/mcp"):
            with self.subTest(url=url), self.assertRaises(ConfigurationError):
                Endpoint(url, allow_loopback_http=True)
        for url in ("http://127.0.0.1:1/mcp", "http://[::1]:1/mcp"):
            self.assertFalse(Endpoint(url, allow_loopback_http=True).secure)
            self.assertEqual(self.fails("configuration", Endpoint, url).reason, "plain_http")
        self.assertEqual(Endpoint("https://[::1]:8443/").authority, "[::1]:8443")

    def test_session_misuse(self):
        client, transport = fake(lambda _: tool(STATUS))
        self.assertEqual(self.fails("invalid_request", client.open).reason, "already_open")
        self.assertTrue(client.close())
        self.assertFalse(client.close())
        self.assertEqual(self.fails("invalid_request", client.status).reason, "not_open")
        self.assertEqual(transport.methods(), ["initialize", "notifications/initialized", "DELETE"])
        client.open()
        self.assertEqual(client.status().version, "1")

    def test_bad_arguments_are_refused_before_sending(self):
        client, transport = fake()
        before = len(transport.requests)
        for call in (lambda: client.search(""), lambda: client.search("x", vaults="team/smoke"),
                     lambda: client.search("x", limit={1}), lambda: client.search("x", limit=float("nan")),
                     lambda: client.read(), lambda: client.read(note="a", repo="b"),
                     lambda: client.read(note="a", lines=(1, True)), lambda: client.links(),
                     lambda: client.status(cancel=1), lambda: client.note_append("a.md", vault=VAULT, title="T"),
                     lambda: client.note_append("a.md", vault=VAULT, observations=[LINE]),
                     lambda: client.note_append("a.md", vault=None, title="T", observations=[LINE]),
                     lambda: client.note_append("a.md", vault=VAULT, title="T", observations=[vars(LINE)]),
                     lambda: append(client, expected_checksum="sha256:0")):
            self.assertEqual(self.fails("invalid_request", call).reason, "bad_argument")
        self.assertEqual(len(transport.requests), before)


class SecretTests(Case):
    def test_each_worker_uses_its_own_secret(self):
        with FixtureServer() as server:
            config = enabled(endpoint=server.url, allow_loopback_http=True)
            with HostedClient(config, lambda: server.tokens["worker-a"]) as one, \
                    HostedClient(config, lambda: server.tokens["worker-b"]) as two:
                self.assertEqual(one.status().chain, ("agent:smoke-writer",))
                self.assertEqual(two.status().chain, ("agent:smoke-reader",))
                self.assertEqual(one.status().write_vaults, (VAULT,))
                self.fails("denied", append, two)
            for method, path, headers, _ in server.seen:
                self.assertNotIn("fixture-", path)
                self.assertEqual(sum("fixture-" in value for value in headers.values()), 1)

    def test_a_new_session_asks_for_the_secret_again(self):
        tokens = iter(["first-token", "second-token"])
        transport = FakeTransport(lambda _: tool(STATUS))
        client = HostedClient(enabled(), lambda: next(tokens), transport)
        for token in ("first-token", "second-token"):
            transport.requests.clear()
            with client:
                client.status()
            self.assertEqual({dict(request.headers)["Authorization"] for request, _ in transport.requests},
                             {"Bearer " + token})
        self.assertNotIn("second-token", repr(vars(client)))

    def test_environment_and_file_sources(self):
        with patch.dict(os.environ, SYNTHETIC_MEMORY_TOKEN=TOKEN):
            self.assertEqual(secret_from_env("SYNTHETIC_MEMORY_TOKEN")(), TOKEN)
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "token")
            with open(path, "w") as file:
                file.write(TOKEN + "\n")
            os.chmod(path, 0o600)
            self.assertEqual(secret_from_file(path)(), TOKEN)
            if os.name == "posix":
                os.chmod(path, 0o640)
                with self.assertRaises(PermissionError):
                    secret_from_file(path)()

    def test_unusable_secrets_stop_before_sending(self):
        def broken():
            raise RuntimeError(CANARY)
        for source in (None, broken, lambda: None, lambda: "", lambda: "two words", lambda: "a\r\nX: b",
                       secret_from_env("SYNTHETIC_UNSET_VARIABLE")):
            transport = FakeTransport()
            error = self.fails("configuration", HostedClient(enabled(), source, transport).open)
            self.assertEqual(error.reason, "no_secret")
            self.assertEqual(transport.requests, [])


class ProtocolTests(Case):
    def test_initialization_negotiates_and_sets_headers(self):
        for version in ("2025-11-25", "2025-06-18", "2025-03-26"):
            transport = FakeTransport(lambda _: tool(STATUS), dict(protocolVersion=version))
            with HostedClient(enabled(), lambda: TOKEN, transport) as client:
                client.status()
            self.assertEqual(transport.methods(),
                             ["initialize", "notifications/initialized", "tools/call", "DELETE"])
            first, *others = [dict(request.headers) for request, _ in transport.requests]
            self.assertNotIn("Mcp-Session-Id", first)
            self.assertNotIn("MCP-Protocol-Version", first)
            for headers in others:
                self.assertEqual(headers["Mcp-Session-Id"], "fake-session")
                self.assertEqual(headers["MCP-Protocol-Version"], version)
            self.assertEqual(first["Accept"], "application/json, text/event-stream")
            self.assertEqual(transport.requests[0][1]["params"]["protocolVersion"], "2025-11-25")

    def test_a_service_without_session_ids_works(self):
        transport = FakeTransport(lambda _: tool(STATUS), session="")
        client = HostedClient(enabled(), lambda: TOKEN, transport).open()
        client.status()
        client.close()
        self.assertEqual(transport.methods(), ["initialize", "notifications/initialized", "tools/call"])

    def test_unsupported_services_are_left_in_order(self):
        for change, reason in ((dict(protocolVersion="2024-11-05"), "protocol_version"),
                               (dict(protocolVersion=None), "protocol_version"),
                               (dict(serverInfo=dict(name="other")), "not_exograph"),
                               (dict(capabilities={}), "not_exograph")):
            transport = FakeTransport(initialize=change)
            error = self.fails("unsupported", HostedClient(enabled(), lambda: TOKEN, transport).open)
            self.assertEqual(error.reason, reason)
            self.assertEqual(transport.methods(), ["initialize", "DELETE"])

    def test_bad_session_id(self):
        for session in ("a b", "a\tb", "x" * 257):
            transport = FakeTransport(session=session)
            self.fails("protocol", HostedClient(enabled(), lambda: TOKEN, transport).open)

    def test_all_tools_over_json_and_streams(self):
        for streamed in (False, True):
            with self.subTest(streamed=streamed), FixtureServer(streamed=streamed) as server:
                config = enabled(endpoint=server.url, allow_loopback_http=True)
                with HostedClient(config, lambda: server.tokens["worker-a"]) as client:
                    made = client.note_append(
                        "plan.md", vault=VAULT, title="Plan", observations=[LINE],
                        relations=[Relation("part_of", "Plan"), Relation("relates_to", "Plan")])
                    self.assertEqual([line.line for line in made.lines], [2, 3, 4])
                    self.assertEqual(client.status().note_lines, 4)
                    (hit,) = client.search(CANARY.lower(), detailed=True).hits
                    self.assertEqual((hit.location.note, hit.location.lines, hit.actor),
                                     ("plan.md", (2, 2), "agent:smoke-writer"))
                    self.assertIn(CANARY, hit.text[0])
                    document = client.read(note="plan.md", vault=VAULT)
                    self.assertEqual(document.location.checksum, made.checksum)
                    self.assertFalse(document.truncated)
                    (link,) = client.links(note="plan.md").links
                    self.assertEqual((link.name, link.source.lines, link.target.note),
                                     ("relates_to", (4, 4), "plan.md"))
                    self.fails("not_found", client.read, note="absent.md")
                    more = dict(vault=VAULT, expected_checksum=made.checksum, observations=[LINE])
                    self.assertEqual(client.note_append("plan.md", **more).lines[0].line, 5)
                    self.fails("conflict", client.note_append, "plan.md", **more)
                self.assertEqual(server.sessions, {})

    def test_event_streams_in_any_pieces(self):
        stream = (b": note\r\nid: 0\r\ndata:\r\n\r\ndata: {\"a\":\rdata: 1}\r\revent: message\ndata:two\n\n"
                  b"data: never finished\n")
        for size in range(1, len(stream) + 1):
            pieces = [stream[start:start + size] for start in range(0, len(stream), size)]
            self.assertEqual(list(events(pieces)), [b'{"a":\n1}', b"two"], size)
        self.assertEqual(list(events([b"data: 1\r", b"", b"\ndata: 2\n\n"])), [b"1\n2"])

    def test_other_messages_on_the_stream_are_passed_over(self):
        def respond(message):
            number = message["id"]
            others = [dict(jsonrpc="2.0", method="notifications/message", params={}),
                      dict(jsonrpc="2.0", id=number, method="ping"),
                      dict(jsonrpc="2.0", id=number + 1, result={}), dict(jsonrpc="2.0", id=str(number), result={}),
                      dict(jsonrpc="2.0", id=True, result={}), [], dict(id=number, result={})]
            wanted = dict(jsonrpc="2.0", id=number, result=tool(STATUS))
            chunks = [b"data: " + json.dumps(m).encode() + b"\n\n" for m in others + [wanted]]
            # Nothing after the answer is waited for.
            return Reply(kind="text/event-stream; charset=utf-8", chunks=chunks + [AssertionError("read on")])
        client, _ = fake(respond)
        self.assertEqual(client.status().version, "1")

    def test_answers_the_contract_does_not_allow(self):
        def rpc(result):
            return lambda message: Reply(body=json.dumps(
                dict(jsonrpc="2.0", id=message["id"], result=result)).encode())
        cases = [lambda _: Reply(body=b"{"), lambda _: Reply(body=b"[" * 100000), lambda _: Reply(body=b"\xff"),
                 lambda _: Reply(body=b"[]"), lambda _: Reply(body=b"{}", kind="text/html"),
                 lambda _: Reply(202), lambda _: Reply(body=b"{}", content_encoding="gzip"),
                 lambda _: Reply(body=b'{"jsonrpc":"2.0","id":99,"result":{}}'),
                 lambda m: Reply(body=b'{"jsonrpc":"2.0","id":%d,"result":NaN}' % m["id"]),
                 rpc([]), rpc({}), rpc(tool([])), rpc(tool(STATUS, isError="no")),
                 rpc(tool(dict(STATUS, server={}))), rpc(tool(dict(STATUS, totals=dict(repos=True)))),
                 rpc(dict(content=[])), rpc(dict(content=[dict(type="text", text="not json")]))]
        for number, respond in enumerate(cases):
            with self.subTest(case=number):
                client, _ = fake(respond)
                self.assertEqual(self.fails("protocol", client.status).reason, "bad_answer")
                self.assertEqual(self.fails("uncertain_write", append, client).reason, "bad_answer")

    def test_text_only_results(self):
        client, _ = fake(lambda _: dict(content=[dict(type="text", text=json.dumps(STATUS))]))
        self.assertEqual(client.status().version, "1")

    def test_what_a_search_left_out_is_reported(self):
        body = dict(hits=[], more=True, cursor="c", match="partial", cut=True, unindexed=dict(notes=True), skipped=[])
        client, transport = fake(lambda _: tool(body))
        page = client.search("x", vaults=[VAULT], limit=5, detailed=True)
        self.assertEqual((page.more, page.cursor, page.partial_match, page.incomplete),
                         (True, "c", True, ("cut", "unindexed")))
        self.assertEqual(transport.requests[-1][1]["params"], dict(name="search", arguments=dict(
            query="x", vault=[VAULT], limit=5, verbosity="detailed")))


class OutcomeTests(Case):
    """Each failure once for a read and once for the write, which also counts what was sent."""

    def outcomes(self, respond):
        client, transport = fake(respond)
        with self.assertRaises(ClientError) as read:
            client.status()
        client, transport = fake(respond)
        with self.assertRaises(ClientError) as write:
            append(client)
        self.assertEqual(transport.methods().count("tools/call"), 1)
        return read.exception, write.exception

    def test_http_statuses(self):
        refused = json.dumps(failure("refused")).encode()
        wrong = json.dumps(failure("refused", "too many failed attempts with this credential; try later")).encode()
        for status, body, kind, after in (
                (400, b"", "unsupported", "unsupported"), (401, b"", "authentication", "authentication"),
                (403, b"", "denied", "denied"), (404, b"", "unavailable", "unavailable"),
                (405, b"", "unsupported", "unsupported"), (408, b"", "unavailable", "uncertain_write"),
                (413, b"", "invalid_request", "invalid_request"), (429, b"", "busy", "busy"),
                (429, refused, "busy", "busy"), (429, wrong, "authentication", "authentication"),
                (307, b"", "unsupported", "uncertain_write"), (500, b"", "unavailable", "uncertain_write"),
                (502, b"", "unavailable", "uncertain_write"), (503, refused, "busy", "uncertain_write"),
                (503, b"<html>", "unavailable", "uncertain_write"), (504, b"", "unavailable", "uncertain_write")):
            with self.subTest(status=status, body=body):
                read, write = self.outcomes(lambda _: Reply(status, body))
                self.assertEqual((read.kind, write.kind), (kind, after))
                self.assertEqual((read.http_status, write.http_status), (status, status))

    def test_tool_errors(self):
        full = "this session already has 32 tool calls waiting behind the one running; send this call again"
        for code, message, kind, after in (
                ("invalid_argument", "", "invalid_request", None), ("invalid_line", "", "invalid_request", None),
                ("ambiguous", "", "invalid_request", None), ("not_found", "", "not_found", None),
                ("not_indexed", "", "unavailable", None), ("cursor_expired", "", "conflict", None),
                ("stale_checksum", "", "conflict", None), ("refused", "", "denied", None),
                ("refused", full, "busy", None), ("internal", "", "unavailable", "uncertain_write"),
                (CANARY, "", "unavailable", "uncertain_write"), (None, "", "unavailable", "uncertain_write")):
            with self.subTest(code=code, message=message):
                read, write = self.outcomes(lambda _: tool(failure(code, message)))
                self.assertEqual((read.kind, write.kind), (kind, after or kind))

    def test_rpc_errors(self):
        for code, kind, after in ((-32601, "unsupported", "unsupported"), (-32602, "invalid_request", "invalid_request"),
                                  (-32603, "unavailable", "uncertain_write"), (CANARY, "unavailable", "uncertain_write")):
            read, write = self.outcomes(lambda message: Reply(body=json.dumps(dict(
                jsonrpc="2.0", id=message["id"], error=dict(code=code, message=CANARY))).encode()))
            self.assertEqual((read.kind, write.kind), (kind, after))

    def test_transport_failures(self):
        stream = "text/event-stream"
        for outcome, kind, after in (
                (TransportFailure("connection_failed", False), "unavailable", "unavailable"),
                (TransportFailure("timeout", False), "unavailable", "unavailable"),
                (TransportFailure("cancelled", False), "cancelled", "cancelled"),
                (TransportFailure("connection_lost", True), "unavailable", "uncertain_write"),
                (TransportFailure("timeout", True), "unavailable", "uncertain_write"),
                (TransportFailure("cancelled", True), "cancelled", "uncertain_write"),
                (TransportFailure(CANARY, True), "unavailable", "uncertain_write"),
                (RuntimeError(CANARY), "unavailable", "uncertain_write"),
                (Reply(kind=stream, chunks=[b"data: {"]), "unavailable", "uncertain_write"),
                (Reply(kind=stream, chunks=[TransportFailure("connection_lost", True)]), "unavailable",
                 "uncertain_write")):
            with self.subTest(outcome=getattr(outcome, "reason", type(outcome))):
                read, write = self.outcomes(lambda _: outcome)
                self.assertEqual((read.kind, write.kind), (kind, after))

    def test_busy_hint_and_lost_session(self):
        client, transport = fake(lambda _: Reply(429, retry_after="7"))
        self.assertEqual(self.fails("busy", client.status).retry_after, 7)
        transport.respond = lambda _: Reply(429, retry_after=CANARY)
        self.assertIsNone(self.fails("busy", client.status).retry_after)
        transport.respond = lambda _: Reply(404)
        self.assertEqual(self.fails("unavailable", client.status).reason, "session_lost")
        self.assertNotIn(TOKEN, repr(vars(client)))
        self.assertEqual(self.fails("invalid_request", client.status).reason, "not_open")
        self.assertFalse(client.close())
        self.assertNotIn("DELETE", transport.methods())

    def test_opening_failures(self):
        for reply, kind in ((Reply(401), "authentication"), (Reply(403), "denied"), (Reply(404), "unsupported"),
                            (Reply(429), "busy"), (Reply(503), "unavailable"),
                            (Reply(503, json.dumps(failure("refused")).encode()), "busy")):
            transport = FakeTransport()
            with patch.object(transport, "exchange", return_value=reply):
                self.fails(kind, HostedClient(enabled(), lambda: TOKEN, transport).open)
            self.assertTrue(reply.closed)

    def test_size_limits(self):
        client, transport = fake(lambda _: Reply(chunks=[b" " * 800, b" " * 800]), max_request_bytes=2048,
                                 max_response_bytes=1024)
        before = len(transport.requests)
        error = self.fails("invalid_request", client.search, "x" * 2048)
        self.assertEqual((error.reason, len(transport.requests)), ("request_too_large", before))
        self.assertEqual(self.fails("protocol", client.status).reason, "response_too_large")
        self.assertEqual(self.fails("uncertain_write", append, client).reason, "response_too_large")


class WireTests(Case):
    def client(self, url, **settings):
        return HostedClient(enabled(endpoint=url, allow_loopback_http=True, **settings), lambda: TOKEN)

    def test_disconnected(self):
        with socket.create_server(("127.0.0.1", 0)) as listener:
            port = listener.getsockname()[1]
        error = self.fails("unavailable", self.client("http://127.0.0.1:%d/mcp" % port).open)
        self.assertEqual(error.reason, "connection_failed")
        with patch("socket.getaddrinfo", side_effect=socket.gaierror(CANARY)):
            error = self.fails("unavailable", HostedClient(enabled(), lambda: TOKEN).open)
        self.assertEqual(error.reason, "name_not_resolved")

    def test_the_next_address_is_tried(self):
        opened, real = [], socket.socket

        def limited(family=-1, *arguments, **options):
            opened.append(family)
            if family == socket.AF_INET6:
                raise OSError(CANARY)
            return real(family, *arguments, **options)
        with socket.create_server(("127.0.0.1", 0)) as unused:
            closed = unused.getsockname()
        with FixtureServer() as server:
            found = [(socket.AF_INET6, 1, 6, "", ("::1", 1, 0, 0)), (socket.AF_INET, 1, 6, "", closed),
                     (socket.AF_INET, 1, 6, "", ("127.0.0.1", server.port))]
            endpoint = Endpoint("https://memory.example/mcp")
            with patch("socket.getaddrinfo", return_value=found), patch("socket.socket", limited):
                reply = wire.Reply(endpoint, None, Request("GET", (), b"", 1024), Deadline(5))
            self.assertEqual(reply.status, 401)
            reply.close()
        self.assertEqual(opened[:3], [socket.AF_INET6, socket.AF_INET, socket.AF_INET])

    def test_a_slow_name_lookup_does_not_outlast_the_timeout(self):
        release = threading.Event()
        self.addCleanup(release.set)
        with patch("socket.getaddrinfo", side_effect=lambda *_, **__: release.wait(30) and []):
            start = time.monotonic()
            error = self.fails("unavailable", HostedClient(enabled(timeout=0.2), lambda: TOKEN).open)
        self.assertEqual(error.reason, "timeout")
        self.assertLess(time.monotonic() - start, 3)

    def test_broken_answers(self):
        head = b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
        for data, kind, reason in (
                (b"", "unavailable", "connection_lost"), (head, "protocol", "bad_answer"),
                (head + b"Content-Length: 50\r\n\r\n{", "unavailable", "connection_lost"),
                (head + b"Transfer-Encoding: chunked\r\n\r\n50\r\n{", "unavailable", "connection_lost"),
                (CANARY.encode() + b"\r\n\r\n", "protocol", "bad_answer"),
                (b"HTTP/1.1 200 OK\r\n" + b"X: y\r\n" * 500, "protocol", "bad_answer"),
                (head + b"Content-Length: 9999999\r\n\r\n" + b" " * 9999999, "protocol", "response_too_large"),
                (b"HTTP/1.1 100 Continue\r\n\r\n" * 9999, "protocol", "response_too_large")):
            with self.subTest(data=data[:60]), RawServer(lambda c, _: c.sendall(data)) as server:
                error = self.fails(kind, self.client(server.url, max_response_bytes=2048).open)
                self.assertEqual(error.reason, reason)
                self.assertEqual(len(server.requests), 1)

    def test_a_dripping_server_cannot_stretch_the_timeout(self):
        def drip(connection, _):
            for byte in b"HTTP/1.1 200 OK\r\nX: " + b"y" * 1000:
                connection.sendall(bytes([byte]))
                time.sleep(0.02)
        with RawServer(drip) as server:
            start = time.monotonic()
            self.assertEqual(self.fails("unavailable", self.client(server.url, timeout=0.3).open).reason, "timeout")
            self.assertLess(time.monotonic() - start, 3)

    def test_a_server_that_does_not_read_cannot_stretch_the_timeout(self):
        request = Request("POST", (), b"x" * 16_000_000, 1024)
        with RawServer(lambda *_: time.sleep(3), read_body=False) as server:
            start = time.monotonic()
            with self.assertRaises(TransportFailure) as caught:
                HttpTransport(server.url, True).exchange(request, Deadline(0.3))
            self.assertEqual((caught.exception.reason, caught.exception.sent), ("timeout", True))
            self.assertLess(time.monotonic() - start, 2)

    def test_redirects_and_proxies_never_see_the_credential(self):
        with FixtureServer() as other:
            def redirect(handler, _):
                handler.send_response(307)
                handler.send_header("Location", other.url)
                handler.send_header("Content-Length", "0")
                handler.end_headers()
                return True
            proxies = {name: other.url for name in ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY")}
            with FixtureServer(redirect) as server, patch.dict(os.environ, proxies):
                error = self.fails("unsupported", self.client(server.url).open)
                self.assertEqual((error.reason, error.http_status), ("redirect", 307))
                self.assertEqual(len(server.seen), 1)
            self.assertEqual(other.seen, [])


class CancellationTests(Case):
    def stuck(self, tool_name):
        """A fixture that never answers `tool_name`, and an event that says it was asked."""
        asked, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def intercept(_, message):
            if message and message["method"] == "tools/call" and message["params"]["name"] == tool_name:
                asked.set()
                release.wait(30)
                return True
        return FixtureServer(intercept), asked

    def client(self, server, **settings):
        return HostedClient(enabled(endpoint=server.url, allow_loopback_http=True, **settings),
                            lambda: server.tokens["worker-a"]).open()

    def when(self, asked, action):
        def wait():
            asked.wait(30)
            action()
        thread = threading.Thread(target=wait)
        thread.start()
        self.addCleanup(thread.join)

    def test_a_running_call_can_be_cancelled(self):
        for name, call, kind in (("status", lambda client, cancel: client.status(cancel=cancel), "cancelled"),
                                 ("note_append", lambda client, cancel: append(client, cancel=cancel),
                                  "uncertain_write")):
            stuck, asked = self.stuck(name)
            with self.subTest(name=name), stuck as server:
                client, cancel = self.client(server, timeout=20, write_timeout=20), Cancellation()
                self.when(asked, cancel.cancel)
                start = time.monotonic()
                self.assertEqual(self.fails(kind, call, client, cancel).reason, "cancelled")
                self.assertLess(time.monotonic() - start, 10)
                messages = [message for *_, message in server.seen if message]
                self.assertEqual(messages[-1]["method"], "notifications/cancelled")
                self.assertEqual(messages[-1]["params"], dict(requestId=messages[-2]["id"]))
                self.assertEqual(sum(message["method"] == "tools/call" for message in messages), 1)
                # The session goes on.
                self.assertTrue(client.search("nothing").hits == ())
                self.assertTrue(client.close())

    def test_a_timeout_leaves_a_write_uncertain(self):
        stuck, _ = self.stuck("note_append")
        with stuck as server:
            client = self.client(server, write_timeout=0.3)
            error = self.fails("uncertain_write", append, client)
            self.assertEqual((error.reason, error.operation), ("timeout", "note_append"))
            self.assertEqual(sum(bool(message) and message["method"] == "tools/call" for *_, message in server.seen), 1)

    def test_cancelled_before_it_started(self):
        with FixtureServer() as server:
            client, cancel = self.client(server), Cancellation()
            cancel.cancel()
            seen = len(server.seen)
            self.fails("cancelled", client.status, cancel=cancel)
            self.fails("cancelled", append, client, cancel=cancel)
            self.assertEqual(len(server.seen), seen)

    def test_closing_ends_a_running_call_and_a_second_call_is_told_to_wait(self):
        stuck, asked = self.stuck("status")
        with stuck as server:
            client, confirmed, busy = self.client(server, timeout=20), [], []

            def meanwhile():
                try:
                    append(client)
                except ClientError as error:
                    busy.append(error)
                confirmed.append(client.close())
            self.when(asked, meanwhile)
            self.fails("cancelled", client.status)
            self.doCleanups()
            self.assertEqual((busy[0].kind, busy[0].reason), ("busy", "call_in_progress"))
            self.assertEqual((confirmed, server.sessions), ([True], {}))


@unittest.skipUnless(shutil.which("openssl"), "needs the openssl command to make a certificate")
class TlsTests(Case):
    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        cls.paths = {}
        for name, subject in (("right", "IP:127.0.0.1"), ("wrong", "DNS:other.example")):
            key, certificate = (os.path.join(folder.name, name + end) for end in (".key", ".pem"))
            subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
                            "-subj", "/CN=synthetic", "-addext", "subjectAltName=" + subject,
                            "-keyout", key, "-out", certificate], check=True, capture_output=True)
            cls.paths[name] = certificate, key

    def serve(self, name):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(*self.paths[name])
        return FixtureServer(context=context)

    def client(self, server, ca_file):
        return HostedClient(enabled(endpoint=server.url, ca_file=ca_file), lambda: server.tokens["worker-a"])

    def test_https_with_a_trusted_certificate(self):
        with self.serve("right") as server, self.client(server, self.paths["right"][0]) as client:
            append(client)
            self.assertEqual(client.status().notes, 1)

    def test_nothing_is_sent_to_an_unverified_service(self):
        for name, ca_file in (("right", None), ("right", self.paths["wrong"][0]), ("wrong", self.paths["wrong"][0])):
            with self.subTest(name=name, ca_file=bool(ca_file)), self.serve(name) as server:
                error = self.fails("unavailable", self.client(server, ca_file).open)
                self.assertEqual(error.reason, "tls_certificate")
                self.assertEqual(server.seen, [])


class TlsSettingTests(Case):
    def test_verification_is_always_on(self):
        context = tls_context()
        self.assertEqual((context.verify_mode, context.check_hostname), (ssl.CERT_REQUIRED, True))
        self.assertGreaterEqual(context.minimum_version, ssl.TLSVersion.TLSv1_2)
        self.assertEqual(self.fails("configuration", tls_context, "/absent/ca.pem").reason, "bad_ca_file")


class DiagnosticTests(Case):
    """Everything that could be logged is searched for the token, the handoff and the payload."""

    def assert_clean(self, shown):
        for secret in (TOKEN, CANARY, "memory.example"):
            self.assertNotIn(secret, shown)

    def shown(self, error):
        chain, seen = [], error
        while seen is not None:
            chain.append(seen)
            seen = seen.__cause__ or seen.__context__
        self.assertEqual(chain, [error])  # Even with the context that a traceback hides.
        return "".join([str(error), repr(error), repr(error.args), json.dumps(error.diagnostic()), repr(vars(error)),
                        *traceback.format_exception(type(error), error, error.__traceback__)])

    def test_failures_hold_no_contents(self):
        payload = CANARY.encode()
        cases = [Reply(body=payload), Reply(200, payload, kind=CANARY), Reply(503, payload), Reply(429, payload),
                 Reply(302, payload, location=CANARY), Reply(401, payload, www_authenticate=CANARY),
                 Reply(kind="text/event-stream", body=b"data: " + payload + b"\n\n"),
                 RuntimeError(CANARY + TOKEN), OSError(CANARY), TransportFailure(CANARY, True),
                 Reply(chunks=[ValueError(CANARY)]),
                 *(tool(dict(error=dict(code=code, message=CANARY, field=CANARY, reason=CANARY)))
                   for code in ("refused", "invalid_line", "stale_checksum", "internal", CANARY)),
                 tool(dict(server=CANARY)), dict(content=[dict(text=CANARY)])]
        for number, outcome in enumerate(cases):
            for call in (HostedClient.status, append, lambda client: client.search(CANARY)):
                with self.subTest(case=number):
                    client, _ = fake(lambda _: outcome)
                    with self.assertRaises(ClientError) as caught:
                        call(client)
                    self.assert_clean(self.shown(caught.exception))

    def test_local_failures_hold_no_contents(self):
        def broken():
            raise RuntimeError(CANARY)
        client, _ = fake(max_request_bytes=1024)
        for call in (HostedClient(enabled(), broken, FakeTransport()).open,
                     lambda: Endpoint("https://user:%s@memory.example/" % CANARY),
                     lambda: client.search(CANARY * 100), lambda: client.search(CANARY, limit={CANARY}),
                     lambda: client.read(note=CANARY, lines=CANARY), lambda: tls_context(CANARY),
                     lambda: HostedClient(ClientConfig(enabled=CANARY))):
            with self.assertRaises(ClientError) as caught:
                call()
            self.assert_clean(self.shown(caught.exception))

    def test_wire_failures_hold_no_contents(self):
        head = b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
        for data in (CANARY.encode() + b"\r\n\r\n", head + b"Transfer-Encoding: chunked\r\n\r\n" + CANARY.encode(),
                     head + b"\r\n" + CANARY.encode(), head + b"Content-Length: 99\r\n\r\n" + CANARY.encode()):
            with RawServer(lambda c, _: c.sendall(data)) as server:
                client = HostedClient(enabled(endpoint=server.url, allow_loopback_http=True), lambda: TOKEN)
                with self.assertRaises(ClientError) as caught:
                    client.open()
                self.assert_clean(self.shown(caught.exception))

    def test_values_and_logs_hold_no_contents(self):
        log, output = io.StringIO(), io.StringIO()
        handler = logging.StreamHandler(log)
        root = logging.getLogger()
        root.addHandler(handler)
        self.addCleanup(root.removeHandler, handler)
        level = root.level
        root.setLevel(logging.DEBUG)
        self.addCleanup(root.setLevel, level)
        with FixtureServer() as server, patch.object(http.client.HTTPConnection, "debuglevel", 1), \
                contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            server.tokens["worker-a"] = TOKEN
            config = enabled(endpoint=server.url, allow_loopback_http=True)
            with HostedClient(config, lambda: TOKEN) as client:
                values = [config, client, LINE, Request("POST", (("Authorization", TOKEN),), CANARY.encode(), 1),
                          append(client), client.status(), client.search(CANARY, detailed=True),
                          client.read(note="a.md"), client.links(note="a.md")]
                values += [values[6].hits[0], values[6].hits[0].location, enabled()]
            for value in values:
                logging.debug("%r %s", value, value)
        self.assertIn("contents not shown", log.getvalue())
        self.assertEqual(output.getvalue(), "")
        self.assert_clean(log.getvalue())
        self.assertNotIn("a.md", log.getvalue())


class SmokeTests(Case):
    def test_the_fixture_passes_and_prints_no_contents(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(smoke.main([]), 0)
        rows = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(rows[-1], dict(step="passed", service="fixture"))
        self.assertEqual([row["result"]["kind"] for row in rows[:-1] if "kind" in row["result"]],
                         ["disabled", "authentication", "conflict", "denied", "invalid_request"])
        for hidden in ("fixture-", "synthetic queue", "sha256", "127.0.0.1"):
            self.assertNotIn(hidden, output.getvalue())

    def test_a_missing_binary_is_a_failure(self):
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(smoke.main(["--exograph", "/absent/exograph"]), 1)
        self.assertEqual(json.loads(output.getvalue())["step"], "failed")


if __name__ == "__main__":
    unittest.main()
