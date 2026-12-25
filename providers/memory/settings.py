"""Operator settings, attempt metadata and short-lived credentials for worker memory."""
import hashlib
import ipaddress
import re
import threading
from dataclasses import asdict, dataclass, fields
from typing import Optional
from urllib.parse import urlsplit

from providers.contract import PROVIDERS, strict_json

MODES = ("disabled", "retrieval_only", "approved_write")
MIN_SECRET_SECONDS = 60
MAX_SECRET_SECONDS = 3600

# Every reason memory can stop. Problems carry a code only, because messages from
# a broker or transport can repeat a credential.
REASONS = (
    "approval_expired",
    "approval_invalid",
    "approval_missing",
    "auth_failed",
    "brief_invalid",
    "cancelled",
    "credential_expired",
    "credential_in_brief",
    "credential_in_metadata",
    "credential_in_payload",
    "credential_invalid",
    "credential_missing",
    "credential_not_short_lived",
    "credential_unavailable",
    "denied",
    "identity_mismatch",
    "memory_unavailable",
    "personal_server_configured",
    "session_invalid",
    "timeout",
    "vault_not_granted",
)

_WORD = r"[a-z0-9][a-z0-9._-]*"
_VAULT = re.compile(r"%s(/%s)?" % (_WORD, _WORD))
_IDENTITY = re.compile("agent:" + _WORD)
_SECRET_REF = re.compile("secret://%s(/%s)*" % (_WORD, _WORD))
_ENDPOINT = re.compile(r"https?://(\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9.-]+)(:[0-9]{1,5})?(/[A-Za-z0-9._~/-]*)?")
_LABEL = r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?"
# A last label that starts with a digit is a number some resolvers read as an address.
_HOSTNAME = re.compile(r"(%s\.)*(?![0-9])%s" % (_LABEL, _LABEL))


class Problem(Exception):
    """Memory stopped for a known reason. Never holds a message from elsewhere."""

    def __init__(self, reason):
        if reason not in REASONS:
            raise ValueError("unknown reason code")
        super().__init__(reason)
        self.reason = reason


class Rejected(Problem):
    """The server refused a write before changing anything. Only `append` raises it."""


def is_time(value):
    """True for a usable timestamp. NaN, infinity and huge integers are not."""
    return type(value) in (int, float) and -1e15 < value < 1e15


class Secret:
    """A credential value that does not print, compare or pickle.

    `clear` drops the reference. Python cannot promise to wipe the memory.
    """

    __slots__ = ("_value", "expires_at")

    def __init__(self, value, expires_at):
        if not isinstance(value, str) or not re.fullmatch(r"[!-~]{16,4096}", value):
            raise ValueError("a credential must be 16 to 4096 visible ASCII characters")
        if not is_time(expires_at):
            raise ValueError("a credential needs an expiry time")
        self._value, self.expires_at = value, expires_at

    def reveal(self):
        if self._value is None:
            raise RuntimeError("this credential was cleared")
        return self._value

    def copy(self):
        return Secret(self.reveal(), self.expires_at)

    def clear(self):
        self._value = None

    def __repr__(self):
        return "Secret(<redacted>)"

    def __reduce_ex__(self, protocol):
        raise TypeError("a credential cannot be serialized")


@dataclass(frozen=True)
class Attempt:
    """What Factory says about a run. None of it is evidence of identity."""

    id: str
    issue: str
    revision: str
    provider: str
    model: str

    def __post_init__(self):
        for name, value in asdict(self).items():
            if not isinstance(value, str) or not re.fullmatch(r"[!-~]{1,200}", value):
                raise ValueError(name + " must be 1 to 200 visible ASCII characters")
        if self.provider not in PROVIDERS:
            raise ValueError("unknown provider")


def _is_loopback(host):
    """True or False for a clear host, None for one that cannot be judged."""
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        if not _HOSTNAME.fullmatch(host):
            return None
        return host == "localhost" or host.endswith(".localhost")
    if getattr(address, "ipv4_mapped", None) or address.is_unspecified:
        return None
    return address.is_loopback


def _check_endpoint(value, loopback_fixture):
    shaped = isinstance(value, str) and _ENDPOINT.fullmatch(value)
    parts = loopback = None
    if shaped:
        try:
            parts = urlsplit(value)
            if parts.port != 0:
                loopback = _is_loopback(parts.hostname or "")
        except ValueError:
            pass  # its message can repeat part of the value
    if loopback is None:
        raise ValueError("endpoint must be a plain https URL without credentials, query or fragment")
    if loopback != loopback_fixture or (parts.scheme == "http" and not loopback):
        raise ValueError(
            "endpoint must be hosted https, or loopback with allow_loopback_fixture: true"
        )


@dataclass(frozen=True)
class MemoryConfig:
    """Operator settings. Checked however they are built, including by `replace`."""

    mode: str = "disabled"
    endpoint: Optional[str] = None
    vault: Optional[str] = None
    identity: Optional[str] = None
    secret_ref: Optional[str] = None
    allow_loopback_fixture: bool = False

    def __post_init__(self):
        if not isinstance(self.mode, str) or self.mode not in MODES:
            raise ValueError("mode must be one of " + ", ".join(MODES))
        if type(self.allow_loopback_fixture) is not bool:
            raise ValueError("allow_loopback_fixture must be true or false")
        target = (self.endpoint, self.vault, self.identity, self.secret_ref)
        if self.mode == "disabled" and target == (None,) * 4 and not self.allow_loopback_fixture:
            return
        _check_endpoint(self.endpoint, self.allow_loopback_fixture)
        for name, pattern, shape in (
            ("vault", _VAULT, "team/example"),
            ("identity", _IDENTITY, "agent:example"),
            ("secret_ref", _SECRET_REF, "secret://example"),
        ):
            # Errors name the field and never the value, in case a token was pasted there.
            value = getattr(self, name)
            if not isinstance(value, str) or not pattern.fullmatch(value):
                raise ValueError("%s must look like %s" % (name, shape))


def parse_config(row=None):
    """Read operator settings. No settings means disabled, never a default server."""
    if row is None:
        return MemoryConfig()
    if not isinstance(row, dict) or not set(row) <= {"version"} | {f.name for f in fields(MemoryConfig)}:
        raise ValueError("memory settings must be an object with known fields only")
    if type(row.get("version")) is not int or row["version"] != 1:
        raise ValueError("unsupported memory settings version")
    if "mode" not in row:
        raise ValueError("memory settings must name a mode")
    return MemoryConfig(**{name: value for name, value in row.items() if name != "version"})


def load_config(path):
    with open(path, encoding="utf-8") as file:
        return parse_config(strict_json(file.read()))


def check_lifetime(secret, now):
    if secret.expires_at < now + MIN_SECRET_SECONDS:
        raise Problem("credential_expired")
    if secret.expires_at > now + MAX_SECRET_SECONDS:
        raise Problem("credential_not_short_lived")


class Fingerprints:
    """Recognizes every credential a broker returned, without keeping any of them.

    Finds exact copies. An encoded or split credential is not recognized.
    """

    def __init__(self):
        self._digests, self._lengths, self._lock = set(), set(), threading.Lock()

    def add(self, value):
        with self._lock:
            self._digests.add(self._digest(value))
            self._lengths.add(len(value))

    def _spans(self, text):
        with self._lock:
            lengths = sorted(self._lengths)
        # A credential has no spaces, so only long unbroken runs can hold one.
        for run in re.finditer(r"[!-~]{16,}", text):
            for length in lengths:
                for start in range(run.start(), run.end() - length + 1):
                    if self._digest(text[start:start + length]) in self._digests:
                        yield start, start + length

    def found_in(self, *texts):
        return any(True for text in texts for _ in self._spans(text))

    def redact(self, text):
        parts, end = [], 0
        for start, stop in sorted(self._spans(text)):
            if start >= end:
                parts += [text[end:start], "[redacted]"]
            end = max(end, stop)
        return "".join(parts) + text[end:]

    @staticmethod
    def _digest(text):
        return hashlib.sha256(text.encode("utf-8", "surrogatepass")).digest()


def resolve_secret(config, broker, clock, issued):
    """Ask the operator's broker for the one configured reference. Nothing else is tried."""
    secret, problem = None, None
    try:
        secret = broker(config.secret_ref)
    except Exception:
        problem = "credential_unavailable"
    # Raised here rather than in the handler, so the broker's error is not chained.
    if problem is None and not isinstance(secret, Secret):
        problem = "credential_missing" if secret is None else "credential_invalid"
        if isinstance(secret, str) and len(secret) >= 16:
            issued.add(secret)  # not usable, but still worth recognizing
    if problem is None:
        try:
            secret = secret.copy()  # a broker may hand the same object to several attempts
        except RuntimeError:
            problem = "credential_invalid"
    if problem:
        raise Problem(problem)
    issued.add(secret.reveal())  # even if refused below, because a server may still accept it
    try:
        check_lifetime(secret, clock())  # after the broker, which may have been slow
    except Problem:
        secret.clear()
        raise
    return secret
