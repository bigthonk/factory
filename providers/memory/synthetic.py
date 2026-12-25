"""An in-memory stand-in for the hosted server and the operator's secret broker."""
import itertools

from providers.memory.access import SessionInfo
from providers.memory.settings import Problem, Rejected, Secret

NOW = 1000.0


class SyntheticMemory:
    """Issues a new credential per request and records every call. No network."""

    def __init__(self, identity="agent:factory-example", vaults=("team/example",), write_vaults=()):
        self.info = SessionInfo((identity,), "credential", tuple(vaults), tuple(write_vaults))
        self.notes = {"team/example": {"decisions/format.md": "Use JSON Lines for the event log."}}
        self.secrets, self.opened, self.calls, self.closed = [], [], [], 0
        self.seconds, self.outage, self.append_error = 600, None, None
        self._numbers = itertools.count(1)

    def broker(self, reference):
        value = "synthetic-credential-%04d" % next(self._numbers)
        self.secrets.append((reference, value))
        return Secret(value, NOW + self.seconds)

    def connect(self, endpoint, secret):
        self.opened.append((endpoint, secret.reveal()))
        if self.outage:
            # A transport error that repeats the credential, as a careless one might.
            raise ConnectionError("%s refused %s" % (endpoint, secret.reveal()))
        return SyntheticSession(self)


class SyntheticSession:
    def __init__(self, memory):
        self.memory, self.open = memory, True

    def _call(self, name, vault):
        if not self.open:
            raise ConnectionError("closed")
        self.memory.calls.append((name, vault))
        if vault not in self.memory.info.vaults:
            raise Problem("denied")

    def info(self):
        return self.memory.info

    def search(self, vault, query):
        self._call("search", vault)
        return [note for note, text in self.memory.notes[vault].items() if query in text]

    def read(self, vault, note):
        self._call("read", vault)
        return self.memory.notes[vault][note]

    def links(self, vault, note):
        self._call("links", vault)
        return []

    def append(self, vault, note, lines, claimed):
        self._call("append", vault)
        if vault not in self.memory.info.write_vaults:
            raise Rejected("denied")
        old = self.memory.notes[vault].get(note, "")
        self.memory.notes[vault][note] = "\n".join(([old] if old else []) + list(lines))
        if self.memory.append_error:
            raise self.memory.append_error  # after the write, so the caller cannot tell

    def close(self):
        if self.open:
            self.open = False
            self.memory.closed += 1


def retrieve(reader, attempt):
    """A minimal brief. The real preflight would rank and bound its evidence."""
    return "\n".join("%s: %s" % (note, reader.read(note)) for note in reader.search("event log"))
