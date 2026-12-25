"""One HTTP request on one connection to one origin, inside a time and a size limit.

No redirect is followed, no proxy variable is read and nothing is sent twice. Every wait is
cut into short slices, so a slow server cannot stretch a limit and a cancelled call returns
soon. A failure is a `TransportFailure` with a fixed reason and no text from the network.
"""
import errno
import http.client
import io
import ipaddress
import re
import selectors
import socket
import ssl
import threading
import time
from urllib.parse import urlsplit

from integrations.exograph.client.model import ConfigurationError, Quiet, quiet

SLICE = 0.05  # Seconds between two looks at the deadline and the cancellation.
HEAD_ROOM = 64 * 1024  # Bytes allowed for the status line, headers and framing.


class TransportFailure(Exception):
    """`sent` says whether any byte of the request may have reached the service."""

    def __init__(self, reason, sent):
        super().__init__(reason)
        self.reason, self.sent = reason, sent


class Stop(Exception):
    """A limit was reached. Used only between this module's functions and the client."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


class Cancellation:
    """Give one to a call, and call `cancel` from any thread to end it."""

    def __init__(self):
        self._event = threading.Event()

    def cancel(self):
        self._event.set()

    @property
    def cancelled(self):
        return self._event.is_set()


class Deadline:
    def __init__(self, seconds, *cancellations):
        self._end = time.monotonic() + seconds
        self._cancellations = [c for c in cancellations if c is not None]

    def left(self):
        """Seconds left. Raises `Stop` when there are none, or when the call was cancelled."""
        if any(c.cancelled for c in self._cancellations):
            raise Stop("cancelled")
        left = self._end - time.monotonic()
        if left <= 0:
            raise Stop("timeout")
        return left

    def slice(self):
        return min(SLICE, self.left())


@quiet
class Request(Quiet):
    """What a transport is asked to send. `headers` holds the credential."""
    method: str
    headers: tuple
    body: bytes
    max_response_bytes: int


class Endpoint(Quiet):
    """The one origin and path a client talks to."""

    def __init__(self, url, allow_loopback_http=False):
        parts = port = None
        try:
            if isinstance(url, str) and re.fullmatch(r"[!-~]{1,2048}", url) and "\\" not in url:
                parts = urlsplit(url)
                port = parts.port
        except ValueError:
            parts = None
        if (parts is None or parts.scheme not in ("https", "http") or not parts.hostname
                or "@" in parts.netloc or "%" in parts.netloc or port == 0
                or "?" in url or "#" in url):
            raise ConfigurationError("bad_endpoint")
        self.host, self.path = parts.hostname, parts.path or "/"
        self.secure = parts.scheme == "https"
        self.address = None
        try:
            self.address = ipaddress.ip_address(self.host)
        except ValueError:
            pass
        if not self.secure and not (allow_loopback_http is True and self.address is not None
                                    and self.address.is_loopback):
            raise ConfigurationError("plain_http")
        default = 443 if self.secure else 80
        self.port = default if port is None else port
        name = "[%s]" % self.host if ":" in self.host else self.host
        self.authority = name if self.port == default else "%s:%d" % (name, self.port)


def tls_context(ca_file=None):
    """Certificates and host names are always checked. A CA file replaces the system's list."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    loaded = False
    try:
        if ca_file is None:
            context.load_default_certs()
        else:
            context.load_verify_locations(cafile=ca_file)
        loaded = True
    except (OSError, TypeError, ValueError):
        pass
    if not loaded:
        raise ConfigurationError("bad_ca_file")
    return context


class HttpTransport:
    """The default transport. A replacement needs `exchange(request, deadline)`, giving an
    object with `status`, `header(name)`, `chunks()` and `close()`."""

    def __init__(self, url, allow_loopback_http=False, ca_file=None):
        self._endpoint = Endpoint(url, allow_loopback_http)
        self._tls = tls_context(ca_file) if self._endpoint.secure else None

    def exchange(self, request, deadline):
        return Reply(self._endpoint, self._tls, request, deadline)


class Reply:
    def __init__(self, endpoint, tls, request, deadline):
        self._deadline = deadline
        self._sock = None
        self._sent = False
        try:
            self._guard(self._connect, endpoint, tls)
            self._response = self._guard(self._send, endpoint, request)
        except BaseException:
            self.close()
            raise
        self.status = self._response.status

    def header(self, name):
        return self._response.getheader(name) or ""

    def chunks(self):
        """The body as it arrives. Raises when it ends before its Content-Length."""
        expected = None if self._response.chunked else self._response.length
        taken = 0
        while expected is None or taken < expected:
            data = self._guard(self._response.read1, 65536)
            if not data:
                if expected is not None:
                    raise TransportFailure("connection_lost", True)
                return
            taken += len(data)
            yield data

    def close(self):
        if self._sock is not None:
            self._sock.close()

    def _guard(self, action, *arguments):
        try:
            return action(*arguments)
        except Stop as stop:
            reason = stop.reason
        except (OSError, http.client.HTTPException, ValueError) as error:
            reason = network_reason(error, self._sent)
        # Raised here, not in the handlers, so that the original error and the text it may
        # quote from the network are not attached as context.
        raise TransportFailure(reason, self._sent)

    def _connect(self, endpoint, tls):
        addresses = resolve(endpoint, self._deadline)
        for place, (family, address) in enumerate(addresses):
            self.close()
            try:
                self._sock = socket.socket(family, socket.SOCK_STREAM)
            except OSError:
                continue  # This machine may lack the address family, and have the next one.
            # One silent address must not use up the time of the others.
            if self._reach(address, self._deadline.left() / (len(addresses) - place)):
                break
        else:
            raise Stop("connection_failed")
        if tls is not None:
            self._sock = tls.wrap_socket(self._sock, server_hostname=endpoint.host,
                                         do_handshake_on_connect=False)
            self._patiently(self._sock.do_handshake)

    def _reach(self, address, seconds):
        self._sock.setblocking(False)
        if self._sock.connect_ex(address) not in (0, errno.EINPROGRESS, errno.EWOULDBLOCK):
            return False
        share = Deadline(seconds)
        with selectors.DefaultSelector() as selector:
            selector.register(self._sock, selectors.EVENT_WRITE)
            while not selector.select(self._deadline.slice()):
                try:
                    share.left()
                except Stop:
                    self._deadline.left()  # The whole call may be what ran out.
                    return False
        return self._sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR) == 0

    def _patiently(self, action, *arguments):
        """Runs one socket operation, looking at the deadline while it waits."""
        while True:
            self._sock.settimeout(self._deadline.slice())
            try:
                return action(*arguments)
            except socket.timeout:
                pass

    def _send(self, endpoint, request):
        connection = http.client.HTTPConnection(endpoint.host, endpoint.port)
        connection.set_debuglevel(0)  # A debug level set on the class would print the headers.
        connection.sock = _Socket(self, request.max_response_bytes + HEAD_ROOM)
        connection.putrequest(request.method, endpoint.path, skip_host=True, skip_accept_encoding=True)
        connection.putheader("Host", endpoint.authority)
        for name, value in request.headers:
            connection.putheader(name, value)
        connection.putheader("Accept-Encoding", "identity")
        connection.putheader("Connection", "close")
        if request.body:
            connection.putheader("Content-Length", str(len(request.body)))
        connection.endheaders(request.body or None)
        return connection.getresponse()

    def _write(self, data):
        rest = memoryview(data)
        while rest:
            self._deadline.left()
            self._sent = True
            rest = rest[self._patiently(self._sock.send, rest):]

    def _read(self, buffer):
        return self._patiently(self._sock.recv_into, buffer)


class _Socket:
    """The part of a socket that `http.client` uses, on top of a `Reply`'s limits."""

    def __init__(self, reply, limit):
        self.sendall = reply._write
        self._reader = io.BufferedReader(_Reader(reply, limit))

    def makefile(self, *_):
        return self._reader

    def close(self):
        pass  # The Reply closes the real one, after the body was read.


class _Reader(io.RawIOBase):
    def __init__(self, reply, limit):
        self._reply, self._left = reply, limit

    def readable(self):
        return True

    def readinto(self, buffer):
        count = self._reply._read(buffer)
        self._left -= count
        if self._left < 0:
            raise Stop("response_too_large")
        return count


def resolve(endpoint, deadline):
    """Addresses of the endpoint. The lookup cannot be interrupted, so it has a thread of its
    own that is left behind when time runs out. It holds no credential."""
    if endpoint.address is not None:
        family = socket.AF_INET6 if endpoint.address.version == 6 else socket.AF_INET
        return [(family, (endpoint.host, endpoint.port))]
    found, done = [], threading.Event()

    def look_up():
        try:
            for family, _, _, _, address in socket.getaddrinfo(
                    endpoint.host, endpoint.port, type=socket.SOCK_STREAM):
                found.append((family, address))
        except (OSError, UnicodeError):
            found.clear()
        done.set()

    threading.Thread(target=look_up, daemon=True).start()
    while not done.wait(deadline.slice()):
        pass
    if not found:
        raise Stop("name_not_resolved")
    return found


def network_reason(error, sent):
    if isinstance(error, ssl.SSLCertVerificationError):
        return "tls_certificate"
    if isinstance(error, ssl.SSLError) and not isinstance(error, (ssl.SSLEOFError, ssl.SSLZeroReturnError)):
        return "tls"
    if isinstance(error, http.client.HTTPException) and not isinstance(
            error, (http.client.IncompleteRead, http.client.RemoteDisconnected)):
        return "bad_answer"
    return "connection_lost" if sent else "connection_failed"
