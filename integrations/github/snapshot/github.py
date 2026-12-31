"""The fixed queries this command may send, and the authenticated `gh` that sends them.

Every query is a constant in this file. Titles, descriptions of issues and people's names are
never requested. The description of a pull request is, because a closing keyword aimed at a branch
other than the default one appears nowhere else. It is parsed in memory and dropped.
"""
import json
import os
import re
import subprocess

from integrations.github.reader import Interrupted, Response

TIMEOUT = 60  # Seconds before a request counts as lost.

_PULL = ("... on PullRequest{number state draft:isDraft updated_at:updatedAt merged_at:mergedAt "
         "base:baseRefName repository{nameWithOwner defaultBranchRef{name}}}")
_PAGE = "pageInfo{hasNextPage endCursor}"

# Lists inside one issue or pull request. %s takes the cursor when a list needs another page.
# A response uses these names, so an error path names the part it damaged.
PARTS = {
    "issues": {
        "labels": "labels:labels(first:50%s){" + _PAGE + " nodes{name}}",
        "links": "links:closedByPullRequestsReferences(first:25,includeClosedPrs:true%s){"
                 + _PAGE + " nodes{" + _PULL + "}}",
        "references": "references:timelineItems(first:50,itemTypes:[CROSS_REFERENCED_EVENT]%s){" + _PAGE
                      + " nodes{... on CrossReferencedEvent{willCloseTarget source{__typename " + _PULL + "}}}}",
    },
    "pulls": {
        "closing": "closing:closingIssuesReferences(first:25%s){" + _PAGE
                   + " nodes{number repository{nameWithOwner}}}",
        "reviews": "reviews:latestOpinionatedReviews(first:50%s){" + _PAGE + " nodes{id state commit{oid}}}",
        "checks": "checks:commits(last:1){nodes{commit{oid statusCheckRollup{contexts(first:100%s){" + _PAGE
                  + " nodes{__typename ... on CheckRun{databaseId name status conclusion checkSuite{databaseId}}"
                  " ... on StatusContext{context state}}}}}}}",
    },
}
_FIELDS = {
    "issues": "id number state state_reason:stateReason updated_at:updatedAt closed_at:closedAt "
              "assignees(first:1){totalCount} "
              "closed:timelineItems(last:1,itemTypes:[CLOSED_EVENT]){nodes{... on ClosedEvent{createdAt "
              "closer{__typename " + _PULL + " ... on Commit{oid associatedPullRequests(first:5){"
              "totalCount nodes{" + _PULL + "}}}}}}} "
              # `totalCount` ignores itemTypes. `filteredCount` does not.
              "reopened:timelineItems(last:1,itemTypes:[REOPENED_EVENT]){filteredCount "
              "nodes{... on ReopenedEvent{createdAt}}} ",
    "pulls": "id number state draft:isDraft created_at:createdAt updated_at:updatedAt merged_at:mergedAt "
             "closed_at:closedAt base:baseRefName head:headRefOid merge_commit:mergeCommit{oid} body "
             "decision:reviewDecision requested:reviewRequests(first:1){totalCount} ",
}
_CONNECTION = {"issues": ("issues", 50, "Issue"), "pulls": ("pullRequests", 25, "PullRequest")}


def _queries():
    result = {}
    for source, parts in PARTS.items():
        field, size, kind = _CONNECTION[source]
        # Oldest first, so an item that changes during the read keeps its place in the list.
        result[source] = (
            "query($owner:String!,$name:String!,$after:String){repository(owner:$owner,name:$name){"
            "nameWithOwner defaultBranchRef{name} items:%s(first:%d,after:$after,"
            "orderBy:{field:CREATED_AT,direction:ASC}){totalCount %s nodes{%s%s}}}}"
            % (field, size, _PAGE, _FIELDS[source], " ".join(part % "" for part in parts.values())))
        for name, part in parts.items():
            result[source + "." + name] = ("query($id:ID!,$after:String!){node(id:$id){... on %s{%s}}}"
                                           % (kind, part % ",after:$after"))
    return result


QUERIES = _queries()


class NoAccess(Exception):
    """`gh` is missing or not signed in, so no repository can be read."""


def parse(text):
    """Split the output of `gh api --include` into a status, lowercase headers and a body."""
    head, _, body = text.replace("\r\n", "\n").partition("\n\n")
    lines = head.split("\n")
    status = re.fullmatch(r"HTTP/[0-9.]+ ([0-9]{3})\b.*", lines[0])
    if not status:
        raise Interrupted("no response")
    headers = {name.strip().lower(): value.strip()
               for name, _, value in (line.partition(":") for line in lines[1:])}
    try:
        return Response(int(status[1]), headers, json.loads(body))
    except ValueError as error:
        if status[1] != "200":  # A gateway may answer an error with a page of HTML.
            return Response(int(status[1]), headers, None)
        raise Interrupted("the response was cut short") from error


class Gh:
    """Send one of QUERIES through `gh`, which keeps the token to itself."""

    def ask(self, name, variables):
        payload = json.dumps({"query": QUERIES[name], "variables": variables})
        environment = {key: value for key, value in os.environ.items() if key not in ("GH_DEBUG", "DEBUG")}
        environment.update(GH_PROMPT_DISABLED="1", GH_NO_UPDATE_NOTIFIER="1")
        try:
            done = subprocess.run(
                ["gh", "api", "graphql", "--include", "--hostname", "github.com", "--input", "-"],
                input=payload.encode(), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                timeout=TIMEOUT, env=environment)
        except subprocess.TimeoutExpired as error:
            raise Interrupted("no answer in time") from error
        except OSError as error:
            raise NoAccess("gh could not be started") from error
        # What gh writes to stderr can quote the response, so it is dropped, not repeated.
        if done.returncode == 4 and not done.stdout:
            raise NoAccess("gh is not signed in")
        return parse(done.stdout.decode("utf-8", "replace"))
