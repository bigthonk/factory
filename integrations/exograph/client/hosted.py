"""An opt-in client for a hosted Exograph service, over MCP Streamable HTTP.

It is off until `ClientConfig(enabled=True, ...)` says otherwise. One client is one worker
with one credential and one session. It makes one call at a time and never repeats one.
"""
import json
import math
import os
import re
import stat
import threading
from typing import Optional

from integrations.exograph.client import model
from integrations.exograph.client.model import (
    AuthenticationError, Busy, Cancelled, ClientError, ConfigurationError, Conflict, Denied,
    Disabled, InvalidRequest, NotFound, Observation, ProtocolError, Quiet, Relation, Source,
    Unavailable, UncertainWrite, Unsupported, quiet)
from integrations.exograph.client.wire import (
    Cancellation, Deadline, HttpTransport, Request, Stop, TransportFailure)

PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26")  # Those with sessions, newest first.
JSON, EVENTS = "application/json", "text/event-stream"
MAX_BYTES = 16 * 1024 * 1024  # The highest limit a setting may ask for.
MAX_SECONDS = 600
FAREWELL = 1  # Seconds at most to tell the service that a call was abandoned.
SESSION_ID = re.compile(r"[!-~]{1,256}")
BEARER = re.compile(r"[A-Za-z0-9._~+/-]{1,4096}={0,2}")

# The service sends both of these with the code `refused`, so only the words tell them apart.
QUEUE_FULL = "tool calls waiting behind the one running"
WRONG_TOKENS = "too many failed attempts"

# Statuses that say the request was turned away before any tool ran.
TURNED_AWAY = {400, 401, 403, 404, 405, 406, 413, 415, 429}
TOOL_ERRORS = {
    "invalid_argument": InvalidRequest, "invalid_line": InvalidRequest, "ambiguous": InvalidRequest,
    "not_found": NotFound, "not_indexed": Unavailable, "cursor_expired": Conflict,
    "stale_checksum": Conflict, "refused": Denied, "internal": Unavailable,
}


@quiet
class ClientConfig(Quiet):
    enabled: bool = False
    endpoint: Optional[str] = None
    allow_loopback_http: bool = False  # Only for a disposable fixture on this machine.
    ca_file: Optional[str] = None  # Trust these authorities instead of the system's.
    timeout: float = 10
    write_timeout: float = 40  # The service may wait 30 seconds for its write lock.
    max_request_bytes: int = 256 * 1024
    max_response_bytes: int = 2 * 1024 * 1024


def secret_from_env(name):
    """A source that reads the token from an environment variable when a session opens."""
    return lambda: os.environ[name]


def secret_from_file(path):
    """A source that reads the token from a file only its owner can use."""
    def read():
        with open(path, encoding="ascii") as file:
            mode = os.fstat(file.fileno()).st_mode
            if not stat.S_ISREG(mode) or (os.name == "posix" and mode & 0o077):
                raise PermissionError("the secret file is open to others")
            return file.read(8192).rstrip("\r\n")
    return read


class HostedClient:
    """`secret` is a function that returns this worker's bearer token. It is called once for
    each `open`, and the token is dropped on `close`. `transport` replaces the network."""

    def __init__(self, config=ClientConfig(), secret=None, transport=None):
        check_config(config)
        self._config, self._secret, self._transport = config, secret, transport
        self._busy = threading.Lock()
        self._closing = Cancellation()
        self._token = self._session = self._version = None
        self._open = False
        self._last_id = 0

    # The session ---------------------------------------------------------------------

    def open(self, cancel=None):
        """Starts the session. `with HostedClient(...) as client:` does this too."""
        self._need_enabled("open")
        check_cancel(cancel, "open")
        with self._turn("open"):
            if self._open:
                raise InvalidRequest("already_open", "open", settled=True)
            if self._transport is None:
                self._transport = HttpTransport(
                    self._config.endpoint, self._config.allow_loopback_http, self._config.ca_file)
            self._closing = Cancellation()
            self._session = self._version = None
            self._token = resolve_secret(self._secret)
            ready = False
            try:
                self._handshake(cancel)
                self._open = ready = True
            finally:
                if not ready:
                    self._farewell()
        return self

    def close(self):
        """Ends the session, cancelling a call that another thread is making. Returns whether
        the service confirmed the end. It never raises, and a second close does nothing."""
        self._closing.cancel()
        with self._busy:
            return self._farewell()

    def __enter__(self):
        return self.open()

    def __exit__(self, *_):
        self.close()

    # The tools -----------------------------------------------------------------------

    def status(self, *, cancel=None):
        self._need_enabled("status")
        return self._read("status", {}, model.status, cancel)

    def search(self, query, *, vaults=None, repos=None, scope=None, path=None, kinds=None,
               mode=None, limit=None, cursor=None, detailed=False, cancel=None):
        self._need_enabled("search")
        arguments = dict(
            query=text(query, "search"), vault=texts(vaults, "search"), repo=texts(repos, "search"),
            scope=texts(scope, "search"), path=path, kind=texts(kinds, "search"), mode=mode,
            limit=limit, cursor=cursor, verbosity="detailed" if detailed else None)
        return self._read("search", arguments, model.search_page, cancel)

    def read(self, *, note=None, vault=None, anchor=None, repo=None, path=None, commit=None,
             symbol=None, ref=None, lines=None, max_lines=None, cancel=None):
        """Reads one note, one file or one commit. `lines` is (first, last)."""
        self._need_enabled("read")
        arguments = dict(note=note, vault=vault, anchor=anchor, repo=repo, path=path, commit=commit,
                         symbol=symbol, ref=ref, max_lines=max_lines,
                         lines=None if lines is None else sequence(lines, int, "read"))
        if sum(target is not None for target in (note, anchor, repo)) != 1:
            raise InvalidRequest("bad_argument", "read", settled=True)
        return self._read("read", arguments, model.document, cancel)

    def links(self, *, note=None, vault=None, line_id=None, repo=None, path=None, symbol=None,
              direction=None, kinds=None, depth=None, limit=None, cursor=None, cancel=None):
        """Follows the links of one note or one repository."""
        self._need_enabled("links")
        arguments = dict(note=note, vault=vault, line_id=line_id, repo=repo, path=path, symbol=symbol,
                         direction=direction, kind=texts(kinds, "links"), depth=depth, limit=limit,
                         cursor=cursor)
        if (note is None) == (repo is None):
            raise InvalidRequest("bad_argument", "links", settled=True)
        return self._read("links", arguments, model.link_page, cancel)

    def note_append(self, note, *, vault, observations=(), relations=(), expected_checksum=None,
                    title=None, type=None, model_name=None, cancel=None):
        """Appends lines to one note, or creates it. It is the only write.

        Give `expected_checksum` from the last read to append, or `title` to create. When the
        answer does not settle whether the lines landed, this raises `UncertainWrite`. The
        client never sends them again.
        """
        self._need_enabled("note_append")
        lines = (sequence(observations, Observation, "note_append")
                 + sequence(relations, Relation, "note_append"))
        if not lines or (title is None) == (expected_checksum is None):
            raise InvalidRequest("bad_argument", "note_append", settled=True)
        arguments = dict(
            note=text(note, "note_append"), vault=text(vault, "note_append"),
            expected_checksum=expected_checksum, title=title, type=type, model=model_name,
            observations=[plain(line) for line in observations] or None,
            relations=[plain(line) for line in relations] or None)
        failure = None
        try:
            return self._tool("note_append", arguments, model.append_receipt,
                              self._config.write_timeout, cancel)
        except ClientError as error:
            failure = error
        if not failure._settled:
            failure = UncertainWrite(failure.reason, "note_append", failure.http_status,
                                     failure.retry_after)
        raise failure

    # MCP -------------------------------------------------------------------------------

    def _handshake(self, cancel):
        result = self._request("initialize", dict(
            protocolVersion=PROTOCOLS[0], capabilities={},
            clientInfo=dict(name="factory-hosted-client", version="1")),
            "open", self._config.timeout, cancel)
        server, abilities = result.get("serverInfo"), result.get("capabilities")
        if result.get("protocolVersion") not in PROTOCOLS:
            raise Unsupported("protocol_version", "open")
        if (not isinstance(server, dict) or server.get("name") != "exograph"
                or not isinstance(abilities, dict) or not isinstance(abilities.get("tools"), dict)):
            raise Unsupported("not_exograph", "open")
        self._version = result["protocolVersion"]
        self._send(dict(jsonrpc="2.0", method="notifications/initialized"), "open",
                   Deadline(self._config.timeout, cancel, self._closing), accepted)

    def _read(self, name, arguments, parse, cancel):
        return self._tool(name, arguments, parse, self._config.timeout, cancel)

    def _tool(self, name, arguments, parse, seconds, cancel):
        check_cancel(cancel, name)
        arguments = {key: value for key, value in arguments.items() if value is not None}
        with self._turn(name):
            if not self._open:
                raise InvalidRequest("not_open", name, settled=True)
            result = self._request("tools/call", dict(name=name, arguments=arguments), name, seconds, cancel)
        body = tool_body(result, name)
        try:
            return parse(body)
        except model.Malformed:
            pass
        raise ProtocolError("bad_answer", name)

    def _request(self, method, params, operation, seconds, cancel):
        """The result of one JSON-RPC request."""
        self._last_id += 1
        number = self._last_id
        message = dict(jsonrpc="2.0", id=number, method=method, params=params)
        deadline = Deadline(seconds, cancel, self._closing)
        failure = None
        try:
            reply = self._send(message, operation, deadline, lambda answer: find_reply(answer, number))
        except ClientError as error:
            failure = error
        if failure is not None:
            if failure.reason in ("cancelled", "timeout") and not failure._settled and method != "initialize":
                self._abandon(number)
            raise failure
        if "error" in reply:
            raise rpc_error(reply["error"], method, operation)
        if not isinstance(reply.get("result"), dict):
            raise ProtocolError("bad_answer", operation)
        return reply["result"]

    def _abandon(self, number):
        """Tells the service that nobody waits for this call. The outcome stays unknown."""
        message = dict(jsonrpc="2.0", method="notifications/cancelled", params=dict(requestId=number))
        try:
            self._send(message, "cancel", Deadline(FAREWELL), accepted)
        except ClientError:
            pass

    def _farewell(self):
        confirmed = False
        if self._session is not None:
            try:
                confirmed = self._send(None, "close", Deadline(self._config.timeout), accepted, "DELETE")
            except ClientError:
                pass
        self._forget()
        return confirmed

    def _need_enabled(self, operation):
        if not self._config.enabled:
            raise Disabled("disabled", operation, settled=True)

    def _forget(self):
        self._token = self._session = self._version = None
        self._open = False

    def _turn(self, operation):
        return Turn(self._busy, operation)

    # HTTP ------------------------------------------------------------------------------

    def _send(self, message, operation, deadline, receive, method="POST"):
        """Makes one HTTP request and returns `receive(answer)`. Every way it can fail is a
        `ClientError` that holds no text from the service, the transport or the request."""
        body = b"" if message is None else encode(message, operation, self._config.max_request_bytes)
        request = Request(method, self._headers(message), body, self._config.max_response_bytes)
        failure, answer = None, None
        try:
            answer = Answer(self._transport.exchange(request, deadline), deadline, request)
            if 200 <= answer.status < 300:
                self._adopt(message, answer, operation)
                return receive(answer)
            failure = http_error(answer, operation, self._session is not None)
        except ClientError as error:
            failure = error
        except TransportFailure as error:
            failure = transport_error(error.reason, error.sent is not False, operation)
        except Stop as stop:
            failure = transport_error(stop.reason, answer is not None, operation)
        except model.Malformed:
            failure = ProtocolError("bad_answer", operation)
        except Exception:  # A replacement transport may raise anything, its text included.
            failure = Unavailable("transport_error", operation)
        finally:
            if answer is not None:
                answer.close()
        if failure.reason == "session_lost":
            self._forget()
        raise failure

    def _headers(self, message):
        headers = [("Accept", JSON + ", " + EVENTS), ("User-Agent", "factory-hosted-client"),
                   ("Authorization", "Bearer " + self._token)]
        if message is not None:
            headers.append(("Content-Type", JSON))
        if self._session is not None:
            headers.append(("Mcp-Session-Id", self._session))
        if self._version is not None:
            headers.append(("MCP-Protocol-Version", self._version))
        return tuple(headers)

    def _adopt(self, message, answer, operation):
        """Keeps the session id that came with the answer to `initialize`."""
        if message is None or message["method"] != "initialize":
            return
        session = answer.header("Mcp-Session-Id")
        if session and not SESSION_ID.fullmatch(session):
            raise ProtocolError("bad_answer", operation)
        self._session = session or None  # MCP lets a service do without one.


class Turn:
    """One call at a time. A second one is told so at once and nothing is sent for it."""

    def __init__(self, lock, operation):
        self._lock, self._operation = lock, operation

    def __enter__(self):
        if not self._lock.acquire(blocking=False):
            raise Busy("call_in_progress", self._operation, settled=True)

    def __exit__(self, *_):
        self._lock.release()


# Checking what the worker gave -----------------------------------------------------------

def check_config(config):
    ok = isinstance(config, ClientConfig) and isinstance(config.enabled, bool)
    if ok and config.enabled:
        ok = (isinstance(config.allow_loopback_http, bool)
              and all(type(seconds) in (int, float) and math.isfinite(seconds) and 0 < seconds <= MAX_SECONDS
                      for seconds in (config.timeout, config.write_timeout))
              and all(type(size) is int and 1024 <= size <= MAX_BYTES
                      for size in (config.max_request_bytes, config.max_response_bytes)))
    if not ok:
        raise ConfigurationError("bad_setting", settled=True)


def check_cancel(cancel, operation):
    if cancel is not None and not isinstance(cancel, Cancellation):
        raise InvalidRequest("bad_argument", operation, settled=True)


def resolve_secret(source):
    token = None
    try:
        token = source()
    except Exception:  # Its text may name the secret, so it goes no further.
        pass
    if not isinstance(token, str) or not BEARER.fullmatch(token):
        raise ConfigurationError("no_secret", "open", settled=True)
    return token


def text(value, operation):
    if not isinstance(value, str) or not value:
        raise InvalidRequest("bad_argument", operation, settled=True)
    return value


def sequence(values, kind, operation):
    """A list of the values. A lone string is refused, not taken apart."""
    if not isinstance(values, (list, tuple)) or any(type(value) is not kind for value in values):
        raise InvalidRequest("bad_argument", operation, settled=True)
    return list(values)


def texts(values, operation):
    return None if values is None else sequence(values, str, operation)


def plain(line):
    """An input line as the service's JSON, without the fields that were left out."""
    record = {name: value for name, value in vars(line).items() if value is not None}
    if isinstance(line, Observation):
        record["sources"] = [plain(source) for source in sequence(line.sources, Source, "note_append")]
        if not record["sources"]:
            del record["sources"]
    return record


def encode(message, operation, limit):
    body = None
    try:
        body = json.dumps(message, allow_nan=False).encode("ascii")
    except (TypeError, ValueError, RecursionError):
        pass
    if body is None:
        raise InvalidRequest("bad_argument", operation, settled=True)
    if len(body) > limit:
        raise InvalidRequest("request_too_large", operation, settled=True)
    return body


# Reading what the service answered ---------------------------------------------------------

class Answer:
    """A transport's reply, with the size and time limits held here too."""

    def __init__(self, reply, deadline, request):
        self._reply, self._deadline, self._limit = reply, deadline, request.max_response_bytes
        self.status = reply.status

    def header(self, name):
        return self._reply.header(name) or ""

    def media_type(self):
        return self.header("Content-Type").split(";")[0].strip().lower()

    def chunks(self):
        taken = 0
        for chunk in self._reply.chunks():
            self._deadline.left()
            taken += len(chunk)
            if taken > self._limit:
                raise Stop("response_too_large")
            yield chunk

    def body(self):
        return b"".join(self.chunks())

    def close(self):
        try:
            self._reply.close()
        except Exception:
            pass


def accepted(answer):
    """Any 2xx status will do for a message that has no JSON-RPC answer."""
    return True


def parse_json(data):
    try:
        return json.loads(data.decode("utf-8"), parse_constant=refuse_constant)
    except (ValueError, RecursionError):
        pass
    raise model.Malformed("not JSON")


def refuse_constant(_):
    raise ValueError("not JSON")


def events(chunks):
    """The data of each server-sent event, as soon as the blank line after it is there."""
    parts, data, after_return = [], [], False
    for chunk in filter(None, chunks):
        if after_return and chunk.startswith(b"\n"):
            chunk = chunk[1:]  # The second half of a line end that two chunks share.
        after_return = chunk.endswith(b"\r")
        *lines, rest = re.split(rb"\r\n|\r|\n", chunk)
        for line in lines:
            line = b"".join(parts) + line
            parts = []
            name, _, value = line.partition(b":")
            if not line:
                if any(data):
                    yield b"\n".join(data)
                data = []
            elif name == b"data":
                data.append(value[1:] if value.startswith(b" ") else value)
        parts.append(rest)


def find_reply(answer, number):
    """The JSON-RPC response to request `number`. Other messages of a stream are passed over."""
    kind = answer.media_type()
    if answer.status != 200 or answer.header("Content-Encoding").lower() not in ("", "identity"):
        raise model.Malformed("not an MCP answer")
    if kind == JSON:
        messages = [parse_json(answer.body())]
    elif kind == EVENTS:
        messages = (parse_json(data) for data in events(answer.chunks()))
    else:
        raise model.Malformed("not an MCP answer")
    for message in messages:
        if (isinstance(message, dict) and message.get("jsonrpc") == "2.0" and "method" not in message
                and type(message.get("id")) is int and message["id"] == number):
            return message
    if kind == EVENTS:
        raise Stop("connection_lost")
    raise model.Malformed("not the answer to this request")


def tool_body(result, operation):
    """The object a tool answered with, or the error it reported."""
    body, failed = result.get("structuredContent"), result.get("isError", False)
    try:
        if body is None:  # Protocols before 2025-06-18 have only the text.
            content = model.field(result, "content", list)
            body = parse_json(model.field(content[0] if len(content) == 1 else None, "text", str).encode())
        if not isinstance(body, dict) or not isinstance(failed, bool):
            body = None
    except (model.Malformed, UnicodeError):
        body = None
    if body is None:
        raise ProtocolError("bad_answer", operation)
    if not failed:
        return body
    code, message = refusal(body)
    if code == "refused" and QUEUE_FULL in message:
        raise Busy("session_queue_full", operation, settled=True)
    if code not in TOOL_ERRORS:
        raise Unavailable("tool_error", operation)
    # `internal` also covers a call that broke off part way.
    raise TOOL_ERRORS[code](code, operation, settled=code != "internal")


def refusal(body):
    """The code and message of an error body, used to choose a reason and then dropped."""
    error = body.get("error") if isinstance(body, dict) else None
    pair = [error.get(name) if isinstance(error, dict) else None for name in ("code", "message")]
    return tuple(value if isinstance(value, str) else "" for value in pair)


def rpc_error(error, method, operation):
    code = error.get("code") if isinstance(error, dict) else None
    if method == "initialize" and code in (-32600, -32602):
        return Unsupported("protocol_version", operation)
    if code == -32601:
        return Unsupported("unknown_method", operation, settled=True)
    if code in (-32700, -32600, -32602):
        return InvalidRequest("rpc_rejected", operation, settled=True)
    return Unavailable("rpc_error", operation)


def transport_error(reason, sent, operation):
    kind = {"cancelled": Cancelled, "response_too_large": ProtocolError,
            "bad_answer": ProtocolError}.get(reason, Unavailable)
    return kind(reason, operation, settled=not sent)


def http_error(answer, operation, in_session):
    status, code, message = answer.status, "", ""
    if status in (429, 503):
        try:
            code, message = refusal(parse_json(answer.body()))
        except (Stop, TransportFailure, model.Malformed):
            pass  # The status says enough.
    after = answer.header("Retry-After")
    after = int(after) if re.fullmatch(r"[0-9]{1,6}", after) else None
    if status == 401:
        kind, reason = AuthenticationError, "credential_refused"
    elif status == 403:
        kind, reason = Denied, "forbidden"
    elif status == 404:
        kind, reason = (Unavailable, "session_lost") if in_session else (Unsupported, "no_mcp_endpoint")
    elif status == 429 and code == "refused" and WRONG_TOKENS in message:
        kind, reason = AuthenticationError, "too_many_refusals"
    elif status == 429 or (status == 503 and code == "refused"):
        kind, reason = Busy, "rate_limited"
    elif status == 413:
        kind, reason = InvalidRequest, "request_too_large"
    elif 300 <= status < 400:
        kind, reason = Unsupported, "redirect"
    elif 400 <= status < 500 and status != 408:
        kind, reason = Unsupported, "http_rejected"
    else:
        kind, reason = Unavailable, "http_unavailable"
    return kind(reason, operation, status, after, settled=status in TURNED_AWAY)
