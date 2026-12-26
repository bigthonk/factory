"""Scoped read-only evidence adapters for briefing validity checks."""
from typing import Dict, Mapping, Optional, Protocol, Sequence, Tuple, Union

from integrations.exograph.client.model import (
    Denied, Document, Link, LinkPage, NotFound, Quiet, Status, Unavailable,
)


class EvidenceSource(Protocol):
    """Read-only provider of current scoped Exograph notes and links."""

    def read_status(self) -> Optional[Status]:
        """Return session status if available, or None for pre-scoped snapshots."""
        ...

    def read_note(self, vault: str, note: str) -> Document:
        """Read the current note document inside `vault`."""
        ...

    def read_links(self, vault: str, note: str, *, limit: int,
                   cursor: Optional[str] = None) -> LinkPage:
        """Read one page of depth-1 links incident to `(vault, note)`."""
        ...

    def resolve_line_id(self, vault: str, note: str, line_id: str) -> Optional[int]:
        """Resolve `line_id` inside `(vault, note)` to a 1-indexed line number.

        Raise `NotFound` if the line ID definitively does not exist in the note.
        Return `None` when the backend interface cannot authoritatively verify
        line IDs (the checker will fail closed as `partial_evidence`).
        """
        ...


class HostedClientEvidence(Quiet):
    """Read-only adapter over an already-open `HostedClient`."""

    def __init__(self, client, *, cancel=None):
        self._client = client
        self._cancel = cancel

    def read_status(self) -> Status:
        return self._client.status(cancel=self._cancel)

    def read_note(self, vault: str, note: str) -> Document:
        return self._client.read(note=note, vault=vault, cancel=self._cancel)

    def read_links(self, vault: str, note: str, *, limit: int,
                   cursor: Optional[str] = None) -> LinkPage:
        return self._client.links(
            note=note,
            vault=vault,
            direction="both",
            depth=1,
            limit=limit,
            cursor=cursor,
            cancel=self._cancel,
        )

    def resolve_line_id(self, vault: str, note: str, line_id: str) -> Optional[int]:
        # HostedClient.read(note=...) returns raw text without a per-line ID map.
        return None


class InMemoryEvidence(Quiet):
    """Deterministic offline evidence store over typed Exograph model objects.

    Supports paginated `LinkPage` sequences, injected per-note errors (such as
    `Denied`, `NotFound`, `Unavailable`), optional `Status` enforcement, and
    optional authoritative `line_ids` maps `{(vault, note): {line_id: line}}`.
    """

    def __init__(
        self,
        documents: Mapping[Tuple[str, str], Union[Document, Exception]],
        links: Mapping[Tuple[str, str], Union[Sequence[Link], Sequence[LinkPage], Exception]] = (),
        *,
        status: Union[Status, Exception, None] = None,
        line_ids: Optional[Mapping[Tuple[str, str], Mapping[str, int]]] = None,
    ):
        self._documents: Dict[Tuple[str, str], Union[Document, Exception]] = dict(documents)
        self._links = dict(links) if isinstance(links, Mapping) else {}
        self._status = status
        self._line_ids = {
            key: dict(mapping) for key, mapping in line_ids.items()
        } if line_ids is not None else None

    def read_status(self) -> Optional[Status]:
        if isinstance(self._status, Exception):
            raise self._status
        return self._status

    def _allowed_by_status(self, vault: str) -> bool:
        if isinstance(self._status, Status):
            return vault in self._status.vaults
        return True

    def read_note(self, vault: str, note: str) -> Document:
        if not self._allowed_by_status(vault):
            raise Denied("refused", "read")
        key = (vault, note)
        if key not in self._documents:
            raise NotFound("not_found", "read")
        value = self._documents[key]
        if isinstance(value, Exception):
            raise value
        return value

    def read_links(self, vault: str, note: str, *, limit: int,
                   cursor: Optional[str] = None) -> LinkPage:
        if not self._allowed_by_status(vault):
            raise Denied("refused", "links")
        key = (vault, note)
        if key not in self._documents and key not in self._links:
            raise NotFound("not_found", "links")
        entry = self._links.get(key, ())
        if isinstance(entry, Exception):
            raise entry
        total = len(entry)
        if total == 0:
            if cursor is not None:
                raise Unavailable("cursor_expired", "links")
            return LinkPage(links=(), more=False, cursor=None, cut=False)
        first = entry[0]
        if isinstance(first, LinkPage):
            if cursor is None:
                return first
            if first.cursor == cursor:
                if total < 2:
                    raise Unavailable("cursor_expired", "links")
                return entry[1]
            for index in range(1, total - 1):
                if entry[index].cursor == cursor:
                    return entry[index + 1]
            raise Unavailable("cursor_expired", "links")
        start = 0
        if cursor is not None:
            if not cursor.startswith("offset:") or not cursor[7:].isdecimal():
                raise Unavailable("cursor_expired", "links")
            start = int(cursor[7:])
        end = min(start + limit, total)
        if start == 0:
            page_links = (first,) + tuple(entry[i] for i in range(1, end)) if end > 0 else ()
        else:
            page_links = tuple(entry[i] for i in range(start, end))
        more = end < total
        next_cursor = f"offset:{end}" if more else None
        return LinkPage(links=page_links, more=more, cursor=next_cursor, cut=False)

    def resolve_line_id(self, vault: str, note: str, line_id: str) -> Optional[int]:
        if not self._allowed_by_status(vault):
            raise Denied("refused", "read")
        key = (vault, note)
        if key not in self._documents:
            raise NotFound("not_found", "read")
        if self._line_ids is None or key not in self._line_ids:
            return None
        mapping = self._line_ids[key]
        if line_id not in mapping:
            raise NotFound("not_found", "read")
        return mapping[line_id]
