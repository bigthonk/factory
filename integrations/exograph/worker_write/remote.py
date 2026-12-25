"""One worker's session with the service, limited to its own vault and one repository.

It is also the tool that the append coordinator writes through.
"""
from contextlib import contextmanager

from integrations.exograph.append import ChecksumConflict, Destination, Snapshot
from integrations.exograph.client.model import (
    ClientError, Conflict, InvalidRequest, NotFound, Observation)
from integrations.exograph.worker_write.record import (
    MARKER, PROVENANCE, UNSOURCED, note_path, parse, text)

class WrongWorker(Exception):
    """The credential works, but it is not the one that the settings describe."""


PAGES = 100  # Most answers read for one note or one search. More counts as a failure.
# The service cuts answers over 256 KiB, and a record has about 2 KiB.
LINES, HITS = 100, 50


@contextmanager
def translated():
    """Raise what the coordinator expects. Anything else ends its delivery."""
    try:
        yield
    except ClientError as error:
        if error.kind in ("authentication", "denied"):
            raise PermissionError from None
        if error.kind in ("unavailable", "uncertain_write"):
            raise TimeoutError from None
        raise


class Remote:
    def __init__(self, client, worker, repository, issue, io, cancel):
        self._client, self._io, self._cancel = client, io, cancel
        self.worker, self.repository, self.issue = worker, repository, issue
        self.directory = "repositories/%s/issues" % repository
        self.note = note_path(repository, issue)
        # The coordinator has fixed names for its one vault and its note files.
        self.destination = Destination("team", "%s/%d.jsonl" % (self.directory, issue))
        self.error = None  # The last failure, for the operator.
        self.in_doubt = False  # Whether an append of this session may have landed unseen.
        self.outgoing = {}  # What the coordinator may append, by its attempt ID.

    def _ask(self, method, *arguments, **options):
        try:
            with self._io():
                answer = getattr(self._client, method)(*arguments, cancel=self._cancel, **options)
            self.error = None
            return answer
        except ClientError as error:
            self.error = error
            self.in_doubt |= error.kind == "uncertain_write"
            raise

    def open(self):
        """Start the session and check that the credential is this worker's and no other's."""
        self._ask("open")
        status = self._ask("status")
        if status.chain != (self.worker.identity,) or status.identity_trust != "credential":
            raise WrongWorker("identity_mismatch")
        if self.worker.vault not in status.write_vaults:
            raise WrongWorker("vault_not_writable")

    def close(self):
        self._client.close()

    def saved(self):
        """The checksum of this issue's note and the records in it, straight from the note."""
        parts, checksum, lines = [], None, None
        for _ in range(PAGES):
            try:
                page = self._ask("read", note=self.note, vault=self.worker.vault, lines=lines,
                                 max_lines=LINES)
            except NotFound:
                if parts:
                    raise ConnectionError("the note changed while it was read") from None
                self.error = None
                return None, ()
            if page.cut or (page.location.note, page.location.vault) != (
                    self.note, self.worker.vault):
                raise ValueError("incomplete note")
            if parts and page.location.checksum != checksum:
                raise ConnectionError("the note changed while it was read")
            checksum = page.location.checksum
            parts += page.text.split("\n")
            if not page.truncated:
                found = (parse(line, self.worker.vault, self.note) for line in parts)
                return checksum, tuple(record for record in found if record)
            lines = page.next_lines
            if lines is None:
                break
        raise ValueError("incomplete note")

    def elsewhere(self):
        """The records in the repository's other notes, as far as the service indexed them."""
        found, cursor = [], None
        for _ in range(PAGES):
            page = self._ask("search", MARKER, vaults=[self.worker.vault], scope=["notes"],
                             path=self.directory, mode="literal", limit=HITS, cursor=cursor,
                             detailed=True)
            if page.incomplete or page.partial_match:
                raise ValueError("incomplete search")
            for hit in page.hits:
                place = hit.location
                if place.vault != self.worker.vault or len(hit.text) != 1:
                    raise ValueError("unexpected hit")
                if place.note == self.note:
                    continue
                record = parse(hit.text[0], place.vault, place.note)
                if record is not None:
                    if hit.actor != record.record.author:
                        raise ValueError("unreadable record")
                    found.append(record)
            if not page.more:
                return tuple(found)
            cursor = page.cursor
            if cursor is None:
                break
        raise ValueError("incomplete search")

    # The coordinator's tool ----------------------------------------------------------------

    def read(self, destination):
        if destination != self.destination:
            raise PermissionError
        with translated():
            checksum, records = self.saved()
        return Snapshot(destination, checksum, tuple(saved.record for saved in records))

    def append(self, destination, record, *, expected):
        saved = self.outgoing.get(record.attempt)
        if (destination != self.destination or saved is None or saved.record != record
                or record.author != self.worker.identity):
            raise PermissionError
        kind = saved.candidate["kind"]
        line = Observation(kind, text(saved), PROVENANCE[kind], unsourced=UNSOURCED)
        place = dict(expected_checksum=expected)
        if expected is None:
            place = dict(title="Factory handoffs for %s issue %d" % (self.repository, self.issue))
        try:
            with translated():
                self._ask("note_append", self.note, vault=self.worker.vault,
                          observations=[line], **place)
            self.in_doubt = True  # An answer is no proof. The coordinator reads the note again.
        except Conflict:
            raise ChecksumConflict from None
        except InvalidRequest as error:
            # This is how the service answers a second creator of the same note.
            if expected is None and error.reason == "invalid_argument":
                raise ChecksumConflict from None
            raise
