"""Read issues and pull requests page by page into one checkpoint file per repository."""
import hashlib
import json
import re
import time
from pathlib import Path

from integrations.github import reader
from integrations.github.reader import Checkpoint, Interrupted, Response, Unreadable

from .github import PARTS, NoAccess

SOURCES = ("issues", "pulls")
GONE = ("not_found", "refused", "renamed")  # GitHub no longer offers what it offered before.
FORMAT = 1  # Raise this when the shape of the saved state changes.
_PULL_URL = re.compile(r"/pull/[0-9]+\Z", re.I)  # An owner or a repository can be called "pull" too.
_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}/(?!\.{1,2}$)[a-z0-9_.-]{1,100}")


class Stopped(Exception):
    """This source cannot be read further now. `everything` ends the whole run."""

    def __init__(self, reason, everything=False, resume_after=None):
        super().__init__(reason)
        self.reason, self.everything, self.resume_after = reason, everything, resume_after


class State(Checkpoint):
    """A checkpoint that is used only if this version of this module wrote it, unchanged since."""

    def __init__(self, path, name, origin):
        super().__init__(path, name)
        self.format = "%s snapshot %d" % (origin, FORMAT)

    def _digest(self, state):
        kept = {key: value for key, value in state.items() if key != "digest"}
        return hashlib.sha256(json.dumps(kept, sort_keys=True).encode()).hexdigest()

    def load(self):
        try:
            state = super().load()
        except (KeyError, OSError) as error:
            raise Unreadable("checkpoint cannot be used") from error
        if not self.path.exists():
            return dict(state, snapshot={}, newer={}, gone={}, format=self.format)
        if state.get("format") != self.format or state.get("digest") != self._digest(state):
            raise Unreadable("checkpoint was not written by this version, or was changed")
        return state

    def save(self, state):
        super().save(dict(state, digest=self._digest(state)))


def repository(name):
    """Return the lowercase owner/name that qualifies every ID. GitHub ignores case in names."""
    if not isinstance(name, str) or not _NAME.fullmatch(name.lower()):
        raise ValueError("expected a repository as owner/name")
    return name.lower()


def _qualified(raw):
    return "%s#%d" % (raw["repository"]["nameWithOwner"].lower(), raw["number"])


def stamp(value, optional=False):
    return reader._time(value, optional)


def _summary(raw):
    """What a link says about the pull request at its other end."""
    default = raw["repository"]["defaultBranchRef"]
    return {"state": raw["state"].lower(), "draft": raw["draft"], "updated_at": stamp(raw["updated_at"]),
            "merged_at": stamp(raw["merged_at"], optional=True),
            "into_default": raw["base"] == default["name"] if default else None}


def keywords(body, own):
    """Return the issues that a description says it closes, in any repository.

    These are the reader's rules. `references` there keeps only one repository's numbers.
    """
    found = set()
    for match in reader._REFERENCE.finditer(reader._NOT_PROSE.sub("\0", (body or "").replace("\r\n", "\n"))):
        if _PULL_URL.search(match[0]):  # Closing a pull request closes no issue.
            continue
        if match["word"] and match["word"].lower() not in ("replaces", "supersedes"):
            name = (match["repo"] or match["urlrepo"] or own).lower()
            found.add("%s#%s" % (name, match["hash"] or match["gh"] or match["url"]))
    return sorted(found)


# One row of a nested list -> (key, value), or None for a row that is of no use here ----------

def _label(raw):
    return raw["name"], True


def _link(raw):
    return _qualified(raw), _summary(raw)


def _reference(raw):
    source = raw["source"]
    if source["__typename"] != "PullRequest":
        return None
    return _qualified(source), dict(_summary(source), declared=raw["willCloseTarget"])


def _closing(raw):
    return _qualified(raw), True


def _review(raw):
    return raw["id"], {"state": raw["state"].lower(), "revision": (raw["commit"] or {}).get("oid")}


def _check(raw):
    """Give check runs and commit statuses the shape that the outcome rules judge."""
    if raw["__typename"] == "CheckRun":
        return "run %d" % raw["databaseId"], {
            "id": raw["databaseId"], "name": raw["name"], "suite": (raw["checkSuite"] or {}).get("databaseId"),
            "status": raw["status"].lower(), "conclusion": (raw["conclusion"] or "").lower() or None}
    state = raw["state"].lower()
    waiting = state in ("pending", "expected")
    return "status " + raw["context"], {
        "id": 0, "name": raw["context"], "suite": "commit status",
        "status": "in_progress" if waiting else "completed", "conclusion": None if waiting else state}


_ROWS = {"labels": _label, "links": _link, "references": _reference,
         "closing": _closing, "reviews": _review, "checks": _check}


def _advance(place, page):
    """Move to the next page. A position seen before means that the pages go round."""
    if not page["hasNextPage"]:
        place["next"] = None
        return
    if not page["endCursor"] or page["endCursor"] in place["seen"]:
        raise Unreadable("pages loop")
    place["next"] = page["endCursor"]
    place["seen"].append(page["endCursor"])


def _add(part, name, raw, head):
    """Merge one page of a nested list. A row that GitHub withheld leaves the part not whole."""
    if raw is None:
        part.update(next=None, whole=False)
        return
    if name == "checks":  # Only the head revision counts, and it may have moved since.
        commit = raw["nodes"][0]["commit"] if raw["nodes"] else None
        if commit is None or commit["oid"] != head:
            part.update(next=None, whole=False)
            return
        if commit["statusCheckRollup"] is None:  # Nothing has reported on this revision.
            part.update(next=None, whole=part["whole"] and not part["rows"])
            return
        raw = commit["statusCheckRollup"]["contexts"]
    for row in raw["nodes"]:
        if row is None or (name == "references" and row["source"] is None):
            part["whole"] = False
            continue
        kept = _ROWS[name](row)
        if kept is None:
            continue
        key, value = kept
        if name == "checks":
            value["revision"] = head
        old = part["rows"].get(key)
        if name == "references" and old:  # One pull request can refer to an issue many times.
            value = dict(max(old, value, key=lambda row: row["updated_at"]),
                         declared=old["declared"] or value["declared"])
        part["rows"][key] = value
    _advance(part, raw["pageInfo"])


# One issue or pull request ------------------------------------------------------------------

def _last_close(raw, unknown):
    """Say what closed an issue last, even if it was reopened. A person shows only as `by: null`."""
    rows = raw["closed"]["nodes"]
    if not rows or rows[0] is None:
        if rows or raw["state"] == "CLOSED":
            unknown.add("last_close")
        return None
    closer = rows[0]["closer"]
    result = {"at": stamp(rows[0]["createdAt"]), "by": None, "commit": None, "pulls": {}}
    if closer is None:
        return result
    if closer["__typename"] == "PullRequest":
        return dict(result, by="pull", pulls=dict([_link(closer)]))
    if closer["__typename"] == "Commit":
        held = closer["associatedPullRequests"]
        if held is None or None in held["nodes"] or held["totalCount"] > len(held["nodes"]):
            unknown.add("last_close")
        pulls = {} if held is None else dict(_link(row) for row in held["nodes"] if row)
        return dict(result, by="commit", commit=closer["oid"], pulls=pulls)
    return dict(result, by="other")


def _item(source, raw, damaged, own):
    """Keep only the fields the snapshot reports. `damaged` names what an error left empty."""
    unknown = set()
    if source == "issues":
        reopened = raw["reopened"]
        item = {
            "state": raw["state"].lower(), "state_reason": (raw["state_reason"] or "").lower() or None,
            "updated_at": stamp(raw["updated_at"]), "closed_at": stamp(raw["closed_at"], optional=True),
            "assignees": raw["assignees"] and raw["assignees"]["totalCount"],
            "last_close": raw["closed"] and _last_close(raw, unknown),
            "reopens": reopened and reopened["filteredCount"],
            "reopened_at": None,
        }
        if reopened is None or (reopened["filteredCount"] and not any(reopened["nodes"])):
            unknown.add("reopens")
        elif reopened["filteredCount"]:
            item["reopened_at"] = stamp(reopened["nodes"][0]["createdAt"])
    else:
        item = {
            "state": raw["state"].lower(), "draft": raw["draft"], "created_at": stamp(raw["created_at"]),
            "updated_at": stamp(raw["updated_at"]), "merged_at": stamp(raw["merged_at"], optional=True),
            "closed_at": stamp(raw["closed_at"], optional=True), "base": raw["base"], "head": raw["head"],
            "merge_commit": (raw["merge_commit"] or {}).get("oid"),
            "keywords": keywords(raw["body"], own),
            "decision": (raw["decision"] or "").lower() or None,
            "requested": raw["requested"] and raw["requested"]["totalCount"],
        }
    parts = {}
    for name in PARTS[source]:
        parts[name] = {"rows": {}, "next": None, "seen": [], "whole": name not in damaged}
        _add(parts[name], name, raw[name], raw.get("head"))
    aliases = {"closed": "last_close", "reopened": "reopens", "body": "keywords"}
    unknown |= {aliases.get(name, name) for name in damaged if name not in parts}
    return dict(item, node=raw["id"], parts=parts, unknown=sorted(unknown))


def _damage(errors, base):
    """Map a row index to the fields an error touched. An error with no such place is fatal."""
    result = {}
    for error in errors:
        path = error.get("path") or []
        if path[:len(base)] != base or len(path) <= len(base):
            raise Stopped({"NOT_FOUND": "not_found", "FORBIDDEN": "refused"}.get(error.get("type"), "query_failed"))
        result.setdefault(path[len(base)], set()).update(path[len(base) + 1:len(base) + 2])
    return result


def _store_list(source, entry, body, own):
    damage = _damage(body.get("errors") or [], ["repository", "items", "nodes"])
    found = body["data"]["repository"]
    if found is None:
        raise Stopped("not_found")
    if found["nameWithOwner"].lower() != own:
        # Links elsewhere use the new name, so the old one would split one issue into two.
        raise Stopped("renamed to " + found["nameWithOwner"].lower())
    entry["default_branch"] = (found["defaultBranchRef"] or {}).get("name")
    page = found["items"]
    for index, raw in enumerate(page["nodes"]):
        if raw is None:
            entry["whole"] = False
            continue
        item, key = _item(source, raw, damage.get(index, ()), own), str(raw["number"])
        old = entry["items"].get(key)
        if old is None or old["updated_at"] < item["updated_at"]:
            entry["items"][key] = item
    entry["expected"] = page["totalCount"]
    _advance(entry, page["pageInfo"])
    entry["listed"] = entry["next"] is None
    if entry["listed"] and len(entry["items"]) < entry["expected"]:
        entry["whole"] = False


def _store_part(item, name, body):
    part, node, errors = item["parts"][name], (body.get("data") or {}).get("node"), body.get("errors") or []
    if node is None:
        if any(error.get("type") not in ("NOT_FOUND", "FORBIDDEN") for error in errors):
            raise Stopped("query_failed")
        part.update(next=None, whole=False)  # Deleted, moved or out of reach since it was listed.
        return
    part["whole"] = part["whole"] and not errors
    _add(part, name, node[name], item.get("head"))


# A whole run --------------------------------------------------------------------------------

class Run:
    """Read several repositories. One that fails does not hide the others."""

    def __init__(self, transport, directory, clock=time.time, origin="github", max_requests=None):
        self.transport, self.directory, self.origin = transport, Path(directory), origin
        self.clock, self.left, self.requests = (lambda: int(clock())), max_requests, 0

    def _ask(self, name, variables):
        if self.left is not None and self.requests >= self.left:
            raise Stopped("request_limit", everything=True)
        self.requests += 1
        try:
            response = self.transport.ask(name, variables)
        except Interrupted:
            raise Stopped("interrupted")
        except NoAccess as error:
            raise Stopped(str(error), everything=True)
        body = response.body
        errors = (body.get("errors") if isinstance(body, dict) else None) or []
        if any(error.get("type") in ("RATE_LIMITED", "RATE_LIMIT") for error in errors):
            response = Response(429, response.headers, body)  # GraphQL can report a limit with another status.
        if any(error.get("type") == "INVALID_CURSOR_ARGUMENTS" for error in errors):
            raise Unreadable("the saved position is no longer valid")
        wait = reader._rate_limit_wait(response, self.clock())
        if wait is not None:
            raise Stopped("rate_limited", everything=True, resume_after=wait)
        if response.status == 401:
            raise Stopped("gh is not signed in", everything=True)
        if response.status != 200:
            raise Stopped("interrupted" if response.status >= 500 else "refused")
        return body

    def _read(self, source, own, state, save):
        """Continue the read of one source, saving every page with the position after it.

        Return the finished read. It replaces the saved one unless only the saved one is whole.
        Then it is kept next to it, because what it did see is newer.
        """
        entry = state["reading"].get(source) or {
            "started": self.clock(), "items": {}, "next": None, "seen": [], "listed": False, "whole": True,
            "expected": None, "default_branch": None}
        try:
            while not entry["listed"]:
                owner, name = own.split("/")
                body = self._ask(source, {"owner": owner, "name": name, "after": entry["next"]})
                _store_list(source, entry, body, own)
                state["reading"][source] = entry  # Not before a page arrived, or its age would be wrong.
                save()
            for item in entry["items"].values():
                for name, part in item["parts"].items():
                    while part["next"]:
                        body = self._ask(source + "." + name, {"id": item["node"], "after": part["next"]})
                        _store_part(item, name, body)
                        save()
        except (KeyError, IndexError, TypeError, AttributeError, ValueError, Unreadable):
            state["reading"].pop(source, None)  # These pages cannot be continued. Start over next time.
            save()
            raise Stopped("unexpected_response")
        del state["reading"][source]
        state["gone"].pop(source, None)
        saved = state["snapshot"].get(source)
        if entry["whole"] or not saved or not saved["whole"]:
            state["snapshot"][source] = entry
            state["newer"].pop(source, None)
        else:
            state["newer"][source] = entry
        save()
        return entry

    def collect(self, names):
        """Return one report per repository, in name order."""
        names = sorted({repository(name) for name in names})
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        # One login has one limit, so the wait belongs to the directory and not to a repository.
        shared = State(self.directory / (self.origin + ".json"), "every repository", self.origin)
        common = shared.load()
        turns = common.setdefault("turns", {})
        opened, reports = {}, {own: {} for own in names}
        for own in names:
            checkpoint = State(self.directory / (own + ".json"), own, self.origin)
            try:
                opened[own] = checkpoint, checkpoint.load()
            except Unreadable:
                reports[own] = {source: dict(reason="state_unreadable", resume_after=None, entry=None, finished=False, fresh=[])
                                for source in SOURCES}
        halted, stops, entries = None, {}, {}
        if self.clock() < common["resume_after"]:
            halted = Stopped("rate_limited", True, common["resume_after"])
        # Whatever was read longest ago goes first, so that short runs reach every source in turn.
        queue = [(own, source) for own in opened for source in SOURCES]
        for own, source in sorted(queue, key=lambda row: turns.get(" ".join(row), 0)):
            checkpoint, state = opened[own]
            stop, entry = halted, None
            if stop is None:
                try:
                    entry = self._read(source, own, state, lambda: checkpoint.save(state))
                except Stopped as error:
                    stop = error
                    if stop.everything:
                        halted = stop
                    if stop.resume_after:
                        common["resume_after"] = stop.resume_after
                    if stop.reason.startswith(GONE):
                        # Remember it until a read succeeds. A refusal can concern one source only.
                        lost = (source,) if stop.reason == "refused" else SOURCES
                        state["gone"].update({name: stop.reason for name in lost})
                        checkpoint.save(state)
                if halted is None:  # A source that was cut short keeps its turn.
                    turns[" ".join((own, source))] = max(turns.values(), default=0) + 1
                shared.save(common)
            stops[own, source], entries[own, source] = stop, entry
        for own, source in queue:  # Only now, because one source can show that the whole repository is gone.
            state, stop, entry = opened[own][1], stops[own, source], entries[own, source]
            finished, reading = entry or state["snapshot"].get(source), state["reading"].get(source)
            # Pages read after the last whole read. They are not the whole list, but they are newer.
            fresh = [] if entry or not finished else [state["newer"].get(source), reading]
            reports[own][source] = {
                "reason": state["gone"].get(source) or (stop and stop.reason), "resume_after": stop and stop.resume_after,
                "entry": finished or reading, "finished": bool(finished), "fresh": [held for held in fresh if held]}
        return [(own, {source: reports[own][source] for source in SOURCES}) for own in names]
