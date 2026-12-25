"""Read GitHub-shaped pages into a local checkpoint that survives a restart.

This module only ever asks a transport to `get` a URL. It contains no network code.
"""
import json
import os
import re
from collections import namedtuple
from pathlib import Path
from urllib.parse import quote

VERSION = 1
COMMIT_LIST_CAP = 250  # GitHub returns at most this many commits for one pull request.
DEFAULT_WAIT = 60  # Seconds to wait when a rate limit names no time.

Response = namedtuple("Response", "status headers body")
Sync = namedtuple("Sync", "status requests resume_after")


class Interrupted(Exception):
    """A transport raises this when a response did not arrive whole."""


class Unreadable(Exception):
    """A response or checkpoint cannot be used, and retrying will not help."""


# References in pull request text -------------------------------------------------

_NOT_PROSE = re.compile(
    r"<!--.*?(?:-->|\Z)"
    r"|^[ \t>]*(?:(?:[-*+]|[0-9]{1,9}[.)])[ \t]+)?(`{3,}(?=[^`\n]*\n)|~{3,})[^\n]*\n"
    r".*?(?:^[ \t>]*\1[`~]*[ \t]*$|\Z)"
    r"|(?<!`)(`+)(?!`)[^\n]+?(?<!`)\2(?!`)",
    re.S | re.M,
)
_REFERENCE = re.compile(
    r"(?:(?<![\w-])(?P<word>close[sd]?|fix(?:e[sd])?|resolve[sd]?|replaces|supersedes):?[ \t]+)?"
    r"(?<![\w/#&])(?:"
    r"(?P<repo>[\w.-]{1,39}/[\w.-]{1,100})?#(?P<hash>[1-9][0-9]{0,9})"
    r"|GH-(?P<gh>[1-9][0-9]{0,9})"
    r"|https://github\.com/(?P<urlrepo>[\w.-]{1,39}/[\w.-]{1,100})/(?:issues|pull)/(?P<url>[1-9][0-9]{0,9})"
    r")(?!\w)",
    re.I,
)


def references(text, repository):
    """Return the local numbers that text closes, replaces or only mentions."""
    found = {"closes": set(), "replaces": set(), "mentions": set()}
    text = (text or "").replace("\r\n", "\n")  # GitHub's web editor saves CRLF.
    # A placeholder keeps "Closes `x` #1" from reading as "Closes #1".
    for match in _REFERENCE.finditer(_NOT_PROSE.sub("\0", text)):
        repo = match["repo"] or match["urlrepo"]
        if repo and repo.lower() != repository.lower():
            continue
        word = (match["word"] or "").lower()
        kind = "mentions" if not word else "replaces" if word in ("replaces", "supersedes") else "closes"
        found[kind].add(int(match["hash"] or match["gh"] or match["url"]))
    found["mentions"] -= found["closes"] | found["replaces"]
    return {kind: sorted(numbers) for kind, numbers in found.items()}


# Projections: keep only the fields the outcomes need ------------------------------

_STAMP = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ")


def _time(value, optional=False):
    if value is None and optional:
        return None
    if not isinstance(value, str) or not _STAMP.fullmatch(value):
        raise Unreadable("expected a UTC timestamp such as 2026-01-01T00:00:00Z")
    return value


def _issue(raw, repository):
    if raw.get("pull_request"):  # GitHub lists pull requests as issues too.
        return None
    return raw["number"], {
        "number": raw["number"],
        "state": raw["state"],
        "state_reason": raw.get("state_reason"),
        "updated_at": _time(raw["updated_at"]),
    }


def _event(raw, repository):
    if raw["event"] not in ("closed", "reopened", "connected", "disconnected") or not raw.get("issue"):
        return None
    return raw["id"], {
        "event": raw["event"],
        "issue": raw["issue"]["number"],
        "at": _time(raw["created_at"]),
        "commit": raw.get("commit_id"),
    }


def _pull(raw, repository):
    merged_at = _time(raw.get("merged_at"), optional=True)
    return raw["number"], {
        "number": raw["number"],
        "state": "merged" if merged_at else raw["state"],
        "created_at": _time(raw["created_at"]),
        "updated_at": _time(raw["updated_at"]),
        "merged_at": merged_at,
        # Before a merge this field names a throwaway test merge, which is not evidence.
        "merge_commit": raw.get("merge_commit_sha") if merged_at else None,
        "head": raw["head"]["sha"],
        "base": raw["base"]["ref"],
        **references(raw.get("body"), repository),
    }


def _commit(raw, repository):
    return raw["sha"], {"sha": raw["sha"]}


def _check(raw, repository):
    return raw["id"], {
        "id": raw["id"],
        "name": raw["name"],
        "suite": (raw.get("check_suite") or {}).get("id"),
        "revision": raw["head_sha"],
        "status": raw["status"],
        "conclusion": raw.get("conclusion"),
    }


# What to read, and in which order -------------------------------------------------

def _plan(resources):
    """Yield (name, query, projection) in read order.

    Issues come before pull requests, and the default branch comes last. A merge that
    happens during the read can then look late, but never like a close with no merge.
    """
    yield "", "", None
    yield "issues", "?state=all&sort=created&direction=asc&per_page=100", _issue
    yield "issues/events", "?per_page=100", _event
    yield "pulls", "?state=all&sort=created&direction=asc&per_page=100", _pull
    pulls = sorted(resources["pulls"]["items"].values(), key=lambda pull: pull["number"])
    for pull in pulls:
        yield "pulls/%d/commits" % pull["number"], "?per_page=100", _commit
    revisions = {}
    for pull in pulls:
        for sha in [*resources["pulls/%d/commits" % pull["number"]]["items"], pull["head"]]:
            revisions[sha] = True
    for sha in revisions:
        yield "commits/%s/check-runs" % quote(sha, safe=""), "?per_page=100", _check
    branch = resources[""]["items"]["default_branch"]
    yield "commits", "?sha=%s&per_page=100" % quote(branch, safe=""), _commit


REQUIRED = ("", "issues", "issues/events", "pulls")


def _next_link(headers):
    for part in headers.get("link", "").split(","):
        match = re.fullmatch(r'\s*<([^>]+)>\s*;.*\brel="next".*', part)
        if match:
            return match[1]
    return None


def _whole(value):
    """Return a header's whole number, or None. Retry-After may also hold a date."""
    return int(value) if re.fullmatch(r"[0-9]+", value or "") else None


def _rate_limit_wait(response, now):
    """Return the time to resume at, or None when this is not a rate limit."""
    if response.status not in (403, 429):
        return None
    if "retry-after" in response.headers:
        seconds = _whole(response.headers["retry-after"])
        return now + (DEFAULT_WAIT if seconds is None else seconds)
    if response.headers.get("x-ratelimit-remaining") == "0":
        reset = _whole(response.headers.get("x-ratelimit-reset"))
        return now + DEFAULT_WAIT if reset is None else max(now + 1, reset)
    message = response.body.get("message", "") if isinstance(response.body, dict) else ""
    if response.status == 429 or "rate limit" in message.lower():
        return now + DEFAULT_WAIT
    return None  # An ordinary refusal. Waiting would not change it.


def _store_page(name, entry, response, project, repository):
    """Merge one page into an entry. Reading the same page again changes nothing."""
    body = response.body
    if name == "":
        entry["items"] = {"default_branch": body["default_branch"]}
        entry["next"] = None
        return
    rows = body["check_runs"] if project is _check else body
    if not isinstance(rows, list):
        raise TypeError("expected a list")
    for raw in rows:
        projected = project(raw, repository)
        if projected is None:
            continue
        key, item = str(projected[0]), projected[1]
        old = entry["items"].get(key)
        if old is not None and old != item:
            if project is _event:
                raise Unreadable("event %s was served with two different contents" % key)
            if item.get("updated_at", "") < old.get("updated_at", ""):
                continue
        entry["items"][key] = item
    entry["seen"].append(entry["next"])
    entry["next"] = _next_link(response.headers)
    if entry["next"] in entry["seen"]:
        raise Unreadable("pagination of %r loops" % name)
    if project is _check and len(entry["items"]) < body["total_count"] and not entry["next"]:
        entry["complete"] = False
    if name.startswith("pulls/") and len(entry["items"]) >= COMMIT_LIST_CAP:
        entry["complete"] = False


class Checkpoint:
    """One JSON file holding the read in progress and the last complete snapshot."""

    def __init__(self, path, repository):
        self.path, self.repository = Path(path), repository

    def load(self):
        try:
            state = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {"version": VERSION, "repository": self.repository,
                    "resume_after": 0, "reading": {}, "snapshot": None}
        except ValueError as error:
            raise Unreadable("checkpoint is not valid JSON") from error
        if not isinstance(state, dict) or state.get("version") != VERSION:
            raise Unreadable("checkpoint has another version")
        if state["repository"] != self.repository:
            raise Unreadable("checkpoint belongs to another repository")
        return state

    def save(self, state):
        """Replace the file in one step, so a crash leaves the old or the new state."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_name(self.path.name + ".tmp")
        with temporary.open("w", encoding="utf-8") as stream:
            stream.write(json.dumps(state))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, self.path)


def sync(transport, checkpoint, clock):
    """Continue the read in progress, or start a new one, until it ends or must stop.

    The items of a page and the position after it are saved together. The snapshot is
    replaced only when a whole read has finished, so commits that left a branch leave
    the snapshot too.
    """
    state = checkpoint.load()
    requests = 0
    if clock() < state["resume_after"]:
        return Sync("rate_limited", requests, state["resume_after"])
    resources = state["reading"]
    for name, query, project in _plan(resources):
        entry = resources.setdefault(name, {
            "items": {}, "seen": [], "complete": True,
            "next": "/repos/%s%s%s" % (checkpoint.repository, "/" + name if name else "", query),
        })
        while entry["next"]:
            requests += 1
            try:
                response = transport.get(entry["next"])
            except Interrupted:
                return Sync("interrupted", requests, None)
            if response.status >= 500:
                return Sync("interrupted", requests, None)
            wait = _rate_limit_wait(response, clock())
            if wait is not None:
                state["resume_after"] = wait
                checkpoint.save(state)
                return Sync("rate_limited", requests, wait)
            if response.status == 200:
                try:
                    _store_page(name, entry, response, project, checkpoint.repository)
                except (KeyError, TypeError, AttributeError, Unreadable) as error:
                    # Pages that disagree cannot be continued. Drop them and keep the snapshot.
                    state["reading"] = {}
                    checkpoint.save(state)
                    if isinstance(error, Unreadable):
                        raise
                    raise Unreadable("unexpected response shape for %r" % name) from error
            elif response.status == 401 or name in REQUIRED:
                raise Unreadable("status %d for %r" % (response.status, name))
            else:  # Record the gap. Outcomes that depend on it become unknown.
                entry.update(next=None, complete=False)
            checkpoint.save(state)
    state["snapshot"] = {name: {"items": entry["items"], "complete": entry["complete"]}
                         for name, entry in resources.items()}
    state["reading"] = {}
    checkpoint.save(state)
    return Sync("complete", requests, None)
