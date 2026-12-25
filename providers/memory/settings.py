"""Operator settings, attempt metadata and short-lived credentials for worker memory."""
import ipaddress
import math
import re
from dataclasses import asdict, dataclass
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


class Secret:
    """A credential value that does not print, compare or pickle.

    `clear` drops the reference. Python cannot promise to wipe the memory.
    """

    __slots__ = ("_value", "expires_at")

    def __init__(self, value, expires_at):
        if not isinstance(value, str) or not re.fullmatch(r"[!-~]{16,4096}", value):
            raise ValueError("a credential must be 16 to 4096 visible ASCII characters")
        if type(expires_at) not in (int, float) or not math.isfinite(expires_at):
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
class MemoryConfig:
    mode: str = "disabled"
    endpoint: Optional[str] = None
    vault: Optional[str] = None
    identity: Optional[str] = None
    secret_ref: Optional[str] = None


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


def _endpoint(value, loopback_fixture):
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
    return value


def _match(row, name, pattern, shape):
    # Errors name the field and never the value, in case a token was pasted there.
    if not isinstance(row[name], str) or not pattern.fullmatch(row[name]):
        raise ValueError("%s must look like %s" % (name, shape))
    return row[name]


def parse_config(row=None):
    """Validate operator settings. No settings means disabled, never a default server."""
    if row is None:
        return MemoryConfig()
    fields = {"endpoint", "vault", "identity", "secret_ref"}
    known = fields | {"version", "mode", "allow_loopback_fixture"}
    if not isinstance(row, dict) or not set(row) <= known:
        raise ValueError("memory settings must be an object with known fields only")
    if type(row.get("version")) is not int or row["version"] != 1:
        raise ValueError("unsupported memory settings version")
    if not isinstance(row.get("mode"), str) or row["mode"] not in MODES:
        raise ValueError("mode must be one of " + ", ".join(MODES))
    fixture = row.get("allow_loopback_fixture", False)
    if type(fixture) is not bool:
        raise ValueError("allow_loopback_fixture must be true or false")
    if row["mode"] == "disabled" and not fields & set(row):
        return MemoryConfig()
    if not fields <= set(row):
        raise ValueError("memory needs endpoint, vault, identity and secret_ref")
    return MemoryConfig(
        row["mode"],
        _endpoint(row["endpoint"], fixture),
        _match(row, "vault", _VAULT, "team/example"),
        _match(row, "identity", _IDENTITY, "agent:example"),
        _match(row, "secret_ref", _SECRET_REF, "secret://example"),
    )


def load_config(path):
    with open(path, encoding="utf-8") as file:
        return parse_config(strict_json(file.read()))


def resolve_secret(config, broker, clock):
    """Ask the operator's broker for the one configured reference. Nothing else is tried."""
    secret, problem = None, None
    try:
        secret = broker(config.secret_ref)
    except Exception:
        problem = "credential_unavailable"
    # Raised here rather than in the handler, so the broker's error is not chained.
    if problem is None:
        now = clock()  # after the broker, which may have been slow
        if secret is None:
            problem = "credential_missing"
        elif not isinstance(secret, Secret):
            problem = "credential_invalid"
        elif secret.expires_at < now + MIN_SECRET_SECONDS:
            problem = "credential_expired"
        elif secret.expires_at > now + MAX_SECRET_SECONDS:
            problem = "credential_not_short_lived"
    if problem:
        if isinstance(secret, Secret):
            secret.clear()
        raise Problem(problem)
    return secret
