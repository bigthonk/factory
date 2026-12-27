"""Strictly read-only loader for explicit lease exports (SQLite or JSON/JSONL)."""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .path_safety import (
    SymlinkRefusedError,
    open_path_nofollow,
    read_file_nofollow,
)

VALID_LEASE_STATES = frozenset({"active", "completed", "cancelled", "expired", "released"})
INACTIVE_CONFIRMED_STATES = frozenset({"completed", "cancelled", "released"})
MAX_EXPORT_BYTES = 10 * 1024 * 1024  # 10 MiB safety bound
MAX_PID = 2_147_483_647


@dataclass(frozen=True)
class LeaseRecord:
    source: str
    workspace: str
    workspace_dev_ino: Optional[Tuple[int, int]]
    state: str
    attempt_id: Optional[str] = None
    issue: Optional[str] = None
    issue_state: Optional[str] = None
    owner: Optional[str] = None
    expires: Optional[int] = None
    clock_minute: Optional[int] = None
    pid: Optional[int] = None
    stale_heartbeat: Optional[bool] = None
    has_symlink_alias: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "source": self.source,
            "workspace": self.workspace,
            "attempt_id": self.attempt_id,
            "issue": self.issue,
            "issue_state": self.issue_state,
            "owner": self.owner,
            "state": self.state,
            "expires": self.expires,
            "clock_minute": self.clock_minute,
            "pid": self.pid,
            "stale_heartbeat": self.stale_heartbeat,
            "has_symlink_alias": self.has_symlink_alias,
        }


@dataclass(frozen=True)
class LeaseExportReport:
    path: str
    kind: str  # "sqlite", "json", "jsonl", "unknown"
    status: str  # "loaded", "missing", "symlink_refused", "not_a_file", "unreadable", "corrupt"
    record_count: int
    clock_minute: Optional[int] = None
    error: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "path": self.path,
            "kind": self.kind,
            "status": self.status,
            "record_count": self.record_count,
            "clock_minute": self.clock_minute,
            "error": self.error,
        }


@dataclass(frozen=True)
class LoadedLeases:
    exports_supplied: bool
    reports: Tuple[LeaseExportReport, ...]
    records: Tuple[LeaseRecord, ...]
    has_export_errors: bool
    unresolved_symlink_alias_count: int = 0


def _safe_stat_dir_identity(path_str: str) -> Tuple[Optional[Tuple[int, int]], bool]:
    """Return ((st_dev, st_ino) | None, has_symlink_alias) without following symlinks."""
    try:
        fd = open_path_nofollow(path_str, expect_dir=True)
    except SymlinkRefusedError:
        return None, True
    except FileNotFoundError:
        return None, False
    except OSError:
        return None, True
    try:
        st = os.fstat(fd)
        return (st.st_dev, st.st_ino), False
    finally:
        os.close(fd)


def _normalize_workspace_path(raw: str, base_dir: Path) -> str:
    if ".." in Path(raw).parts or "\0" in raw:
        raise ValueError("invalid workspace path")
    p = Path(raw)
    if not p.is_absolute():
        p = base_dir / p
    return "/" + os.path.normpath(str(p)).lstrip("/")


def _is_int_strict(val: Any) -> bool:
    return type(val) is int


def _opt_str(val: Any, field: str) -> Optional[str]:
    if val is None:
        return None
    if not isinstance(val, str) or not val.strip():
        raise ValueError(f"invalid {field}")
    return val.strip()


def _opt_int(val: Any, field: str) -> Optional[int]:
    if val is None:
        return None
    if not _is_int_strict(val):
        raise ValueError(f"invalid {field}")
    return val


def _parse_json_record(
    obj: Any,
    *,
    source: str,
    base_dir: Path,
    default_clock: Optional[int],
) -> LeaseRecord:
    if not isinstance(obj, dict):
        raise ValueError("lease entry must be an object")

    if "workspace" in obj and "worktree" in obj and obj["workspace"] != obj["worktree"]:
        raise ValueError("conflicting workspace paths")
    raw_ws = obj.get("worktree", obj.get("workspace"))
    if not isinstance(raw_ws, str) or not raw_ws.strip():
        raise ValueError("lease entry missing worktree/workspace path")
    ws_norm = _normalize_workspace_path(raw_ws, base_dir)

    state = obj.get("state")
    if not isinstance(state, str) or state not in VALID_LEASE_STATES:
        raise ValueError(f"invalid lease state: {state!r}")

    attempt_id = _opt_str(obj.get("attempt_id"), "attempt_id")
    issue = _opt_str(obj.get("issue"), "issue")
    issue_state = _opt_str(obj.get("issue_state"), "issue_state")
    owner = _opt_str(obj.get("owner"), "owner")
    expires = _opt_int(obj.get("expires"), "expires")
    clock_minute = _opt_int(obj.get("clock_minute", default_clock), "clock_minute")
    pid = _opt_int(obj.get("pid"), "pid")
    if pid is not None and (pid <= 0 or pid > MAX_PID):
        raise ValueError("pid must be a positive 32-bit integer")

    stale_heartbeat: Optional[bool]
    if "stale_heartbeat" in obj and obj["stale_heartbeat"] is not None:
        if type(obj["stale_heartbeat"]) is not bool:
            raise ValueError("stale_heartbeat must be boolean")
        stale_heartbeat = obj["stale_heartbeat"]
    elif state == "expired":
        stale_heartbeat = True
    elif state == "active" and expires is not None and clock_minute is not None:
        stale_heartbeat = expires <= clock_minute
    else:
        stale_heartbeat = None

    dev_ino, sym_alias = _safe_stat_dir_identity(ws_norm)
    return LeaseRecord(
        source=source,
        workspace=ws_norm,
        workspace_dev_ino=dev_ino,
        state=state,
        attempt_id=attempt_id,
        issue=issue,
        issue_state=issue_state,
        owner=owner,
        expires=expires,
        clock_minute=clock_minute,
        pid=pid,
        stale_heartbeat=stale_heartbeat,
        has_symlink_alias=sym_alias,
    )


def _load_sqlite_export(path: Path, raw_bytes: bytes) -> Tuple[LeaseExportReport, List[LeaseRecord]]:
    """Query an in-memory snapshot. Never open the export with SQLite."""
    path_str = str(path)
    try:
        # An uncheckpointed WAL or hot journal can make the main file stale.
        for suffix in ("-journal", "-wal", "-shm"):
            try:
                read_file_nofollow(path_str + suffix, 0)
            except FileNotFoundError:
                continue
            raise ValueError("sqlite sidecar present")
        if raw_bytes[18:20] != b"\x01\x01":
            raise ValueError("expected a standalone rollback-mode SQLite snapshot")
        with closing(sqlite3.connect(":memory:")) as db:
            if not hasattr(db, "deserialize"):
                raise ValueError("SQLite snapshots require sqlite3.deserialize (Python 3.11+)")
            db.deserialize(raw_bytes)
            db.execute("PRAGMA query_only = ON")
            db.execute("PRAGMA trusted_schema = OFF")
            db.execute("PRAGMA temp_store = MEMORY")
            if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                raise ValueError("invalid SQLite export")
            tables = db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('clock','attempts')"
            ).fetchall()
            if len(tables) != 2:
                raise ValueError("missing SQLite lease tables")
            clock = db.execute("SELECT singleton, minute FROM clock").fetchall()
            if len(clock) != 1 or clock[0][0] != 1 or not _is_int_strict(clock[0][1]):
                raise ValueError("missing or invalid clock row")
            clock_minute = clock[0][1]
            rows = db.execute(
                "SELECT attempt_id, issue, retry, expires, state FROM attempts"
            ).fetchall()
    except ValueError as exc:
        return LeaseExportReport(path_str, "sqlite", "corrupt", 0, error=str(exc)), []
    except sqlite3.DatabaseError as exc:
        return (
            LeaseExportReport(
                path=path_str,
                kind="sqlite",
                status="corrupt",
                record_count=0,
                error=f"sqlite read error: {type(exc).__name__}",
            ),
            [],
        )
    except OSError as exc:
        return (
            LeaseExportReport(
                path=path_str,
                kind="sqlite",
                status="unreadable",
                record_count=0,
                error=f"os error: {type(exc).__name__}",
            ),
            [],
        )

    records: List[LeaseRecord] = []
    base_dir = path.parent
    for row in rows:
        attempt_id, issue, _retry, expires, state = row
        if (
            not isinstance(attempt_id, str)
            or not attempt_id.strip()
            or "\0" in attempt_id
            or "/" in attempt_id
            or "\\" in attempt_id
            or attempt_id in (".", "..")
            or not isinstance(issue, str)
            or not issue.strip()
            or not _is_int_strict(expires)
            or not isinstance(state, str)
            or state not in VALID_LEASE_STATES
        ):
            return (
                LeaseExportReport(
                    path=path_str,
                    kind="sqlite",
                    status="corrupt",
                    record_count=0,
                    clock_minute=clock_minute,
                    error="invalid attempt row in sqlite export",
                ),
                [],
            )
        ws_norm = os.path.normpath(str(base_dir / attempt_id))
        stale_hb = None
        if state in ("active", "expired"):
            stale_hb = state == "expired" or expires <= clock_minute
        dev_ino, sym_alias = _safe_stat_dir_identity(ws_norm)
        records.append(
            LeaseRecord(
                source=path_str,
                workspace=ws_norm,
                workspace_dev_ino=dev_ino,
                state=state,
                attempt_id=attempt_id,
                issue=issue,
                owner=attempt_id if state == "active" else None,
                expires=expires,
                clock_minute=clock_minute,
                stale_heartbeat=stale_hb,
                has_symlink_alias=sym_alias,
            )
        )

    return (
        LeaseExportReport(
            path=path_str,
            kind="sqlite",
            status="loaded",
            record_count=len(records),
            clock_minute=clock_minute,
        ),
        records,
    )


def _unique_keys(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError("duplicate JSON field")
        obj[key] = value
    return obj


def _load_json_export(path: Path, raw_bytes: bytes) -> Tuple[LeaseExportReport, List[LeaseRecord]]:
    path_str = str(path)
    kind = "jsonl" if path.suffix.lower() == ".jsonl" else "json"
    try:
        raw = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return (
            LeaseExportReport(
                path=path_str,
                kind=kind,
                status="corrupt",
                record_count=0,
                error="non-utf8 lease export",
            ),
            [],
        )

    base_dir = path.parent
    records: List[LeaseRecord] = []
    clock_minute: Optional[int] = None

    try:
        if kind == "jsonl":
            for line in raw.splitlines():
                stripped = line.strip()
                if not stripped:
                    continue
                obj = json.loads(stripped, object_pairs_hook=_unique_keys)
                records.append(
                    _parse_json_record(
                        obj, source=path_str, base_dir=base_dir, default_clock=None
                    )
                )
        else:
            payload = json.loads(raw, object_pairs_hook=_unique_keys)
            if isinstance(payload, list):
                items = payload
            elif isinstance(payload, dict):
                clock_minute = _opt_int(payload.get("clock_minute"), "clock_minute")
                if "leases" in payload and "attempts" in payload:
                    raise ValueError("ambiguous lease collections")
                if "leases" in payload:
                    items = payload["leases"]
                elif "attempts" in payload:
                    items = payload["attempts"]
                else:
                    raise ValueError("JSON export must contain 'leases' or 'attempts'")
                if not isinstance(items, list):
                    raise ValueError("'leases'/'attempts' must be a list")
            else:
                raise ValueError("JSON export must be an object or list")

            for item in items:
                records.append(
                    _parse_json_record(
                        item,
                        source=path_str,
                        base_dir=base_dir,
                        default_clock=clock_minute,
                    )
                )
    except (RecursionError, ValueError) as exc:
        return (
            LeaseExportReport(
                path=path_str,
                kind=kind,
                status="corrupt",
                record_count=0,
                error=str(exc),
            ),
            [],
        )

    return (
        LeaseExportReport(
            path=path_str,
            kind=kind,
            status="loaded",
            record_count=len(records),
            clock_minute=clock_minute,
        ),
        records,
    )


def _is_sqlite_bytes(path: Path, raw_bytes: bytes) -> bool:
    if raw_bytes[:16] == b"SQLite format 3\x00":
        return True
    return path.suffix.lower() in (".sqlite", ".sqlite3", ".db")


def load_lease_exports(export_paths: Optional[Sequence[Path | str]]) -> LoadedLeases:
    """Load explicitly supplied lease exports without mutating or following any symlinks."""
    if not export_paths:
        return LoadedLeases(
            exports_supplied=False,
            reports=(),
            records=(),
            has_export_errors=False,
            unresolved_symlink_alias_count=0,
        )

    reports: List[LeaseExportReport] = []
    all_records: List[LeaseRecord] = []
    has_errors = False

    for raw_path in export_paths:
        path_str = os.path.normpath(os.path.abspath(str(raw_path)))
        path = Path(path_str)
        try:
            if not str(raw_path) or ".." in Path(raw_path).parts:
                raise ValueError("invalid export path")
            raw_bytes = read_file_nofollow(path_str, MAX_EXPORT_BYTES)
        except SymlinkRefusedError:
            has_errors = True
            reports.append(
                LeaseExportReport(
                    path=path_str,
                    kind="unknown",
                    status="symlink_refused",
                    record_count=0,
                    error="refused to follow symlink in lease export path",
                )
            )
            continue
        except FileNotFoundError:
            has_errors = True
            reports.append(
                LeaseExportReport(
                    path=path_str,
                    kind="unknown",
                    status="missing",
                    record_count=0,
                    error="lease export file not found",
                )
            )
            continue
        except (IsADirectoryError, NotADirectoryError):
            has_errors = True
            reports.append(
                LeaseExportReport(
                    path=path_str,
                    kind="unknown",
                    status="not_a_file",
                    record_count=0,
                    error="lease export path is not a regular file",
                )
            )
            continue
        except ValueError as exc:
            has_errors = True
            reports.append(
                LeaseExportReport(
                    path=path_str,
                    kind="unknown",
                    status="corrupt",
                    record_count=0,
                    error=str(exc),
                )
            )
            continue
        except OSError as exc:
            has_errors = True
            reports.append(
                LeaseExportReport(
                    path=path_str,
                    kind="unknown",
                    status="unreadable",
                    record_count=0,
                    error=f"read error: {type(exc).__name__}",
                )
            )
            continue

        if _is_sqlite_bytes(path, raw_bytes):
            rep, recs = _load_sqlite_export(path, raw_bytes)
        else:
            rep, recs = _load_json_export(path, raw_bytes)

        reports.append(rep)
        if rep.status != "loaded":
            has_errors = True
        else:
            all_records.extend(recs)

    unresolved_aliases = sum(1 for r in all_records if r.has_symlink_alias)
    return LoadedLeases(
        exports_supplied=True,
        reports=tuple(reports),
        records=tuple(all_records),
        has_export_errors=has_errors,
        unresolved_symlink_alias_count=unresolved_aliases,
    )


def match_worktree_leases(
    loaded: LoadedLeases,
    worktree_norm: str,
    worktree_dev_ino: Optional[Tuple[int, int]],
) -> Dict[str, Any]:
    """Match lease records to one worktree and distinguish missing data from inactive history."""
    if not loaded.exports_supplied:
        return {
            "status": "missing_export",
            "active_owners": [],
            "records": [],
            "stale_heartbeat": None,
            "pids": [],
            "has_active_owner": None,
            "confirmed_inactive": False,
        }

    matched: List[LeaseRecord] = []
    for rec in loaded.records:
        if worktree_dev_ino is not None and rec.workspace_dev_ino == worktree_dev_ino:
            matched.append(rec)
        elif rec.workspace == worktree_norm:
            matched.append(rec)
        elif rec.state not in INACTIVE_CONFIRMED_STATES and os.path.commonpath(
            [worktree_norm, rec.workspace]
        ) in (worktree_norm, rec.workspace):
            # An owner of the parent or a subtree can still be using these paths.
            matched.append(rec)

    active_records = [r for r in matched if r.state == "active"]
    active_owners: List[str] = []
    for r in active_records:
        label = r.owner or r.attempt_id or "active-unnamed-owner"
        if label not in active_owners:
            active_owners.append(label)
    pids = sorted({r.pid for r in matched if r.pid is not None})

    if loaded.has_export_errors:
        return {
            "status": "unreadable_export",
            "active_owners": active_owners,
            "records": [r.to_dict() for r in matched],
            "stale_heartbeat": None,
            "pids": pids,
            "has_active_owner": True if active_records else None,
            "confirmed_inactive": False,
        }

    if not matched:
        if loaded.unresolved_symlink_alias_count > 0:
            return {
                "status": "ambiguous_symlink_alias",
                "active_owners": [],
                "records": [],
                "stale_heartbeat": None,
                "pids": [],
                "has_active_owner": None,
                "confirmed_inactive": False,
            }
        return {
            "status": "missing_record",
            "active_owners": [],
            "records": [],
            "stale_heartbeat": None,
            "pids": [],
            "has_active_owner": None,
            "confirmed_inactive": False,
        }

    # Check for conflicting state assertions on the same attempt_id across exports.
    attempt_states: Dict[str, set] = {}
    for rec in matched:
        if rec.attempt_id is not None:
            attempt_states.setdefault(rec.attempt_id, set()).add(rec.state)
    conflicting = any(len(states) > 1 for states in attempt_states.values()) or any(
        rec.attempt_id in attempt_states and rec not in matched for rec in loaded.records
    )

    expired_records = [r for r in matched if r.state == "expired"]

    stale_flags = [r.stale_heartbeat for r in matched if r.stale_heartbeat is not None]
    stale_heartbeat: Optional[bool]
    if any(stale_flags):
        stale_heartbeat = True
    elif stale_flags:
        stale_heartbeat = False
    else:
        stale_heartbeat = None

    if conflicting:
        status = "conflicting_records"
        has_active_owner: Optional[bool] = True if active_records else None
        confirmed_inactive = False
    elif active_records:
        status = "active"
        has_active_owner = True
        confirmed_inactive = False
    elif expired_records:
        status = "expired"
        has_active_owner = None  # Stale heartbeat alone cannot confirm owner exit.
        confirmed_inactive = False
    elif loaded.unresolved_symlink_alias_count > 0:
        status = "ambiguous_symlink_alias"
        has_active_owner = None
        confirmed_inactive = False
    elif all(r.state in INACTIVE_CONFIRMED_STATES for r in matched):
        status = "inactive"
        has_active_owner = False
        confirmed_inactive = True
    else:
        status = "uncertain"
        has_active_owner = None
        confirmed_inactive = False

    return {
        "status": status,
        "active_owners": active_owners,
        "records": [r.to_dict() for r in matched],
        "stale_heartbeat": stale_heartbeat,
        "pids": pids,
        "has_active_owner": has_active_owner,
        "confirmed_inactive": confirmed_inactive,
    }
