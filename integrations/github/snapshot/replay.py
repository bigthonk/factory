"""Serve a synthetic JSON file as if it were GitHub's GraphQL API. Nothing leaves the process."""
import json
from pathlib import Path

from integrations.github.reader import Response

from .github import PARTS

SAMPLE = Path(__file__).with_name("fixtures") / "sample.json"


def load(path=SAMPLE):
    return json.loads(Path(path).read_text(encoding="utf-8"))


class Replay:
    """Page through fixture rows.

    `faults` maps a request count, starting at 1, to a Response to serve instead, to an exception
    to raise, or to a function that edits the body. `overlap` repeats that many rows of the page
    before.
    """

    def __init__(self, data, page_size=3, part_size=2, overlap=0, faults=None):
        self.repositories, self.requests = data["repositories"], []
        self.page_size, self.part_size, self.overlap = page_size, part_size, overlap
        self.faults = dict(faults or {})

    def ask(self, name, variables):
        self.requests.append((name, variables))
        fault = self.faults.get(len(self.requests))
        if isinstance(fault, Response):
            return fault
        if isinstance(fault, BaseException):
            raise fault
        body = self._answer(name, variables)
        if fault:
            fault(body)
        return Response(200, {}, body)

    def _answer(self, name, variables):
        source, _, part = name.partition(".")
        if part:
            for own, held in self.repositories.items():
                for row in held[source]:
                    if self._id(own, row) == variables["id"]:
                        return {"data": {"node": {part: self._part(own, source, row, part, variables["after"])}}}
            return {"data": {"node": None}, "errors": [{"type": "NOT_FOUND", "path": ["node"]}]}
        own = "%(owner)s/%(name)s" % variables
        held = self.repositories.get(own)
        if held is None:
            return {"data": {"repository": None}, "errors": [{"type": "NOT_FOUND", "path": ["repository"]}]}
        page = self._page(held[source], variables["after"], self.page_size, self.overlap)
        page["nodes"] = [self._row(own, source, row) for row in page["nodes"]]
        return {"data": {"repository": {
            "nameWithOwner": held.get("name", own), "defaultBranchRef": {"name": held["default_branch"]},
            "items": dict(page, totalCount=len({row["number"] for row in held[source]}))}}}

    @staticmethod
    def _id(own, row):
        return "%s#%d" % (own, row["number"])

    @staticmethod
    def _page(rows, after, size, overlap=0):
        start = int(after or 0)
        end = start + size
        return {"pageInfo": {"hasNextPage": end < len(rows), "endCursor": str(end)},
                "nodes": rows[max(0, start - overlap):end]}

    def _pull(self, identity):
        """Look up the other end of a link. A pull request elsewhere is written out in `elsewhere`."""
        own, number = identity.rsplit("#", 1)
        default = self.repositories.get(own, {}).get("default_branch", "main")
        for row in self.repositories.get(own, {"pulls": []})["pulls"]:
            if row["number"] == int(number):
                break
        else:
            row = next(held["elsewhere"][identity] for held in self.repositories.values()
                       if identity in held.get("elsewhere", {}))
        return {"__typename": "PullRequest", "number": int(number), "base": row["base"],
                "repository": {"nameWithOwner": own, "defaultBranchRef": {"name": default}},
                "state": row["state"], "draft": row.get("draft", False),
                "updated_at": row["updated_at"], "merged_at": row.get("merged_at")}

    def _part(self, own, source, row, name, after=None):
        rows = row.get(name, [])
        if name == "checks":
            commit = {"oid": row.get("checks_for", row["head"]), "statusCheckRollup": None}
            if rows:
                commit["statusCheckRollup"] = {"contexts": self._page(rows, after, self.part_size)}
            return {"nodes": [{"commit": commit}]}
        page = self._page(rows, after, self.part_size)
        convert = {
            "labels": lambda value: {"name": value},
            "links": self._pull,
            "references": lambda value: {
                "willCloseTarget": value.get("will_close", False),
                "source": self._pull(value["pull"]) if "pull" in value else {"__typename": "Issue"}},
            "closing": lambda value: {"number": int(value.rsplit("#", 1)[1]),
                                      "repository": {"nameWithOwner": value.rsplit("#", 1)[0]}},
            "reviews": lambda value: {"id": value["id"], "state": value["state"], "commit": {"oid": value["on"]}},
        }[name]
        page["nodes"] = [convert(value) for value in page["nodes"]]
        return page

    def _row(self, own, source, row):
        result = {"id": self._id(own, row), "number": row["number"], "state": row["state"],
                  "updated_at": row["updated_at"], "closed_at": row.get("closed_at")}
        if source == "issues":
            closed = []
            if "last_close" in row:
                closer = row["last_close"]["closer"]
                if closer and "pull" in closer:
                    closer = self._pull(closer["pull"])
                elif closer:
                    holders = [self._pull(pull) for pull in closer["pulls"]]
                    closer = {"__typename": "Commit", "oid": closer["commit"],
                              "associatedPullRequests": {"totalCount": len(holders), "nodes": holders}}
                closed = [{"createdAt": row["last_close"]["at"], "closer": closer}]
            reopened = row.get("reopened", [])
            result.update(
                state_reason=row.get("state_reason"), assignees={"totalCount": row.get("assignees", 0)},
                closed={"nodes": closed},
                reopened={"filteredCount": len(reopened), "nodes": [{"createdAt": at} for at in reopened[-1:]]})
        else:
            result.update(
                draft=row.get("draft", False), created_at=row["created_at"], merged_at=row.get("merged_at"),
                base=row["base"], head=row["head"], body=row.get("body", ""), decision=row.get("decision"),
                merge_commit=row.get("merge_commit") and {"oid": row["merge_commit"]},
                requested={"totalCount": row.get("requested", 0)})
        for name in PARTS[source]:
            result[name] = self._part(own, source, row, name)
        return result
