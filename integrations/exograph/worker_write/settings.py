"""The operator's settings and decisions. A worker must not be able to write either file."""
import os
import re
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Mapping, Optional

from integrations.exograph.client.hosted import ClientConfig, secret_from_env, secret_from_file
from integrations.exograph.worker_write.record import canonical, sha256
from integrations.exograph.worker_write.task import decode

NAME = r"[a-z0-9][a-z0-9-]{0,62}"
SLUG = r"[a-z0-9][a-z0-9_-]{0,62}"
DECISION = {"version", "handoff", "digest", "decision", "approver"}


class SettingsError(ValueError):
    """Names a setting, never its value."""


@dataclass(frozen=True, repr=False)
class Worker:
    identity: str
    vault: str
    repositories: frozenset
    secret: Callable[[], str]


@dataclass(frozen=True, repr=False)
class Settings:
    """Off by default. Every worker has one identity, one vault and its own credential."""
    enabled: bool = False
    client: ClientConfig = ClientConfig()
    journal: Optional[Path] = None
    approvals: Optional[Path] = None
    owners: frozenset = frozenset()
    approvers: frozenset = frozenset()
    workers: Mapping[str, Worker] = field(default_factory=dict)


def _need(holds, name):
    if not holds:
        raise SettingsError(name)


def _names(value, pattern, name):
    _need(type(value) is list and value and all(
        type(item) is str and re.fullmatch(pattern, item) for item in value), name)
    return frozenset(value)


def _read(path):
    """The text of a file, and whether only its owner can change it."""
    with open(path, encoding="utf-8") as file:
        mode = os.fstat(file.fileno()).st_mode
        return file.read(), stat.S_ISREG(mode) and not (os.name == "posix" and mode & 0o022)


def load_settings(path):
    """Read the operator's file. Unless it says `"enabled": true`, nothing else counts."""
    path = Path(path).absolute()
    try:
        text, guarded = _read(path)
        data = decode(text)
    except (OSError, ValueError):
        raise SettingsError("settings file") from None
    _need(type(data) is dict, "settings file")
    if data.get("enabled") is not True:
        return Settings()
    _need(guarded, "settings file is writable by others")
    required = {"version", "enabled", "endpoint", "journal", "approvals", "owners", "approvers",
                "workers"}
    _need(required <= data.keys() <= required | {"allow_loopback_http", "ca_file"}, "fields")
    _need(type(data["version"]) is int and data["version"] == 1, "version")
    for name in ("endpoint", "journal", "approvals", "ca_file"):
        _need(type(data.get(name)) is str and data[name]
              or name == "ca_file" and data.get(name) is None, name)
    _need(type(data.get("allow_loopback_http", False)) is bool, "allow_loopback_http")
    workers = data["workers"]
    _need(type(workers) is dict and workers, "workers")
    return Settings(
        True, ClientConfig(enabled=True, endpoint=data["endpoint"],
                           allow_loopback_http=data.get("allow_loopback_http", False),
                           ca_file=data.get("ca_file") and str(path.parent / data["ca_file"])),
        path.parent / data["journal"], path.parent / data["approvals"],
        _names(data["owners"], "person:" + NAME, "owners"),
        _names(data["approvers"], "person:" + NAME, "approvers"),
        {identity: _worker(identity, given, path.parent) for identity, given in workers.items()})


def _worker(identity, given, folder):
    _need(re.fullmatch("agent:" + NAME, identity), "workers")
    _need(type(given) is dict and given.keys() in (
        {"vault", "repositories", "token_env"}, {"vault", "repositories", "token_file"}), "workers")
    token = given.get("token_env", given.get("token_file"))
    _need(type(token) is str and token, "workers.token")
    _need(type(given["vault"]) is str and re.fullmatch("team/" + NAME, given["vault"]),
          "workers.vault")
    return Worker(identity, given["vault"],
                  _names(given["repositories"], SLUG + "/" + SLUG, "workers.repositories"),
                  secret_from_env(token) if "token_env" in given
                  else secret_from_file(folder / token))


def latest_decision(settings, handoff):
    """The operator's last word on one handoff, or None. Raise `ValueError` if any line of
    the file cannot be read, because that line may be a refusal."""
    try:
        text, guarded = _read(settings.approvals)
    except FileNotFoundError:
        return None
    _need(guarded, "approvals file is writable by others")
    lines = text.split("\n")
    if lines.pop():
        raise ValueError("unfinished decision")
    found = None
    for line in lines:
        entry = decode(line)
        if (type(entry) is not dict or entry.keys() != DECISION
                or type(entry["version"]) is not int or entry["version"] != 1
                or entry["decision"] not in ("approve", "reject")
                or not all(type(entry[name]) is str for name in DECISION - {"version"})):
            raise ValueError("unreadable decision")
        if entry["handoff"] == handoff:
            found = entry
    return found


def decide(settings, shown, approver, approve):
    """Record an operator's decision on the output of `preview`. Contacts nothing."""
    _need(settings.enabled, "enabled")
    _need(approver in settings.approvers, "approver")
    preview = shown.get("preview") if type(shown) is dict else None
    if (type(preview) is not dict or type(preview.get("handoff")) is not str
            or sha256(preview) != shown.get("digest")):
        raise ValueError("the preview is missing or was changed")
    entry = dict(version=1, handoff=preview["handoff"], digest=shown["digest"],
                 decision="approve" if approve else "reject", approver=approver)
    if latest_decision(settings, entry["handoff"]) != entry:
        file = os.open(settings.approvals, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        with open(file, "wb", buffering=0) as output:
            output.write(canonical(entry).encode("ascii") + b"\n")
            os.fsync(file)
    return entry
