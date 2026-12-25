"""Serve a synthetic JSON file as if it were GitHub's REST API. Nothing leaves the process."""
import json
import re
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from reader import Interrupted, Response

SAMPLE = Path(__file__).with_name("fixtures") / "sample.json"


def load(path=SAMPLE):
    return json.loads(Path(path).read_text(encoding="utf-8"))


class FixtureTransport:
    """Page through fixture lists.

    `repeat` serves every page that many times in a row. `faults` maps a request count,
    starting at 1, to a Response to serve instead or to an exception to raise.
    """

    def __init__(self, data, page_size=4, repeat=1, faults=None):
        self.data, self.page_size, self.repeat = data, page_size, repeat
        self.faults, self.requests = dict(faults or {}), []

    def get(self, url):
        self.requests.append(url)
        fault = self.faults.get(len(self.requests))
        if isinstance(fault, Response):
            return fault
        if fault is not None:
            raise fault
        parts = urlsplit(url)
        prefix = "/repos/" + self.data["repository"]
        if not parts.path.startswith(prefix):
            raise KeyError("no fixture for this repository")
        path = unquote(parts.path[len(prefix):]).lstrip("/")
        if path == "":
            return Response(200, {}, {"default_branch": self.data["default_branch"]})
        checks = re.fullmatch(r"commits/(.+)/check-runs", path)
        if checks:  # GitHub answers with an empty list when a commit has no check runs.
            rows = [run for run in self.data["check_runs"] if run["head_sha"] == checks[1]]
        else:
            rows = self.data["lists"][path]
        page = int(parse_qs(parts.query).get("page", ["1"])[0])
        start = (page - 1) // self.repeat * self.page_size
        chunk = rows[start:start + self.page_size]
        headers = {}
        if page < -(-len(rows) // self.page_size) * self.repeat:
            base = re.sub(r"&page=\d+", "", url)
            headers["link"] = '<%s&page=%d>; rel="next"' % (base, page + 1)
        return Response(200, headers, {"total_count": len(rows), "check_runs": chunk} if checks else chunk)


def stop_after(count):
    """Faults that cut the connection once `count` requests have been answered."""
    return {count + 1: Interrupted("stopped on purpose")}
