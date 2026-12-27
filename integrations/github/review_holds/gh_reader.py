"""Optional read-only GitHub CLI (gh) reader for live PR queue exports.

This module is opt-in and never runs by default or during offline tests.
It invokes only strictly read-only `gh api --method GET` endpoints, never
mutates reviews, comments, or branches, and records partial permission
refusals as explicit missing data (`None`) rather than empty lists (`[]`).
"""

from __future__ import annotations

import subprocess
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from .scanner import AccessBoundaryError, SchemaError, _is_clean_label, _validate_repository, load_json_strict

DEFAULT_MAX_PRS = 200
DEFAULT_TIMEOUT_SECONDS = 30


class GhFetchError(Exception):
    """Raised when the top-level read-only gh query fails."""


def _default_runner(
    cmd: Sequence[str],
    timeout: int,
) -> Tuple[int, str, str]:
    try:
        proc = subprocess.run(
            list(cmd),
            capture_output=True,
            text=True,
            timeout=timeout,
            shell=False,
            check=False,
        )
    except FileNotFoundError as exc:
        raise GhFetchError("gh CLI executable was not found on PATH") from exc
    except subprocess.TimeoutExpired as exc:
        raise GhFetchError("read-only gh query timed out after %ds" % timeout) from exc
    return proc.returncode, proc.stdout, proc.stderr


def _flatten_slurp(data: Any) -> List[Dict[str, Any]]:
    """Flatten either a single REST array or a `gh api --paginate --slurp` list of pages."""
    if not isinstance(data, list):
        raise GhFetchError("expected JSON array from read-only gh api endpoint")
    if data and all(isinstance(page, list) for page in data):
        rows: List[Dict[str, Any]] = []
        for page in data:
            for item in page:
                if not isinstance(item, dict):
                    raise GhFetchError("unexpected non-object item in paginated gh api response")
                rows.append(item)
        return rows
    for item in data:
        if not isinstance(item, dict):
            raise GhFetchError("unexpected non-object item in gh api response")
    return data


def _gh_get_json(
    endpoint: str,
    *,
    gh_bin: str,
    paginate: bool,
    timeout: int,
    runner: Callable[[Sequence[str], int], Tuple[int, str, str]],
) -> Any:
    if not endpoint.startswith("/repos/"):
        raise GhFetchError("refusing non-repository GitHub API path")
    cmd = [gh_bin, "api", "--method", "GET"]
    if paginate:
        cmd.extend(["--paginate", "--slurp"])
    cmd.append(endpoint)
    rc, stdout, _stderr = runner(cmd, timeout)
    if rc != 0:
        # Never forward raw stderr in case it contains host/auth details.
        raise GhFetchError("read-only gh api GET failed (exit %d) for %s" % (rc, endpoint))
    try:
        return load_json_strict(stdout)
    except SchemaError as exc:
        raise GhFetchError("read-only gh api returned invalid JSON for %s" % endpoint) from exc


def _rest_body(item: Dict[str, Any]) -> Optional[str]:
    """An explicit REST null is an empty body. Missing fields stay unknown."""
    return "" if "body" in item and item["body"] is None else item.get("body")


def fetch_live_queue(
    repository: str,
    *,
    access_boundary: str,
    gh_bin: str = "gh",
    max_prs: int = DEFAULT_MAX_PRS,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
    runner: Optional[Callable[[Sequence[str], int], Tuple[int, str, str]]] = None,
) -> Dict[str, Any]:
    """Read open PR bodies, reviews, comments, and current revision metadata via read-only `gh`.

    Never writes to GitHub. Sub-resource failures (e.g., 403 on inline review comments)
    become `None` (missing data) rather than `[]` (negative result).
    """
    repo = _validate_repository(repository)
    if not _is_clean_label(access_boundary):
        raise AccessBoundaryError("access_boundary must be a non-empty string for gh reads")
    if not isinstance(max_prs, int) or isinstance(max_prs, bool) or max_prs <= 0:
        raise SchemaError("max_prs must be a positive integer")
    if not isinstance(timeout, int) or isinstance(timeout, bool) or timeout <= 0:
        raise SchemaError("timeout must be a positive integer")

    exec_runner = runner or _default_runner
    raw_pulls = _flatten_slurp(
        _gh_get_json(
            "/repos/%s/pulls?state=open&per_page=100" % repo,
            gh_bin=gh_bin,
            paginate=True,
            timeout=timeout,
            runner=exec_runner,
        )
    )

    # Deduplicate PR numbers in case offset pagination shifted while reading live pages.
    deduped_map: Dict[int, Dict[str, Any]] = {}
    for raw in raw_pulls:
        num = raw.get("number")
        if not isinstance(num, int) or isinstance(num, bool) or num <= 0:
            raise GhFetchError("invalid pull request number from gh api")
        deduped_map[num] = raw
    deduped = list(deduped_map.values())

    queue_truncated = len(deduped) > max_prs
    selected = deduped[:max_prs]
    pulls: List[Dict[str, Any]] = []

    for raw in selected:
        number = raw["number"]

        head_obj = raw.get("head") if isinstance(raw.get("head"), dict) else {}
        base_obj = raw.get("base") if isinstance(raw.get("base"), dict) else {}

        head_sha = head_obj.get("sha")
        head_moved_during_read = False
        # Fetch optional detail for mergeable status if missing on list response.
        mergeable = raw.get("mergeable")
        if mergeable is None:
            try:
                detail = _gh_get_json(
                    "/repos/%s/pulls/%d" % (repo, number),
                    gh_bin=gh_bin,
                    paginate=False,
                    timeout=timeout,
                    runner=exec_runner,
                )
                if isinstance(detail, dict):
                    mergeable = detail.get("mergeable")
                    detail_head = (
                        detail["head"].get("sha")
                        if isinstance(detail.get("head"), dict)
                        else None
                    )
                    if (
                        isinstance(head_sha, str)
                        and isinstance(detail_head, str)
                        and head_sha.lower() != detail_head.lower()
                    ):
                        # Head moved mid-read; fail closed and mark movement explicitly so checkpoints cannot mask it.
                        head_sha = None
                        head_moved_during_read = True
            except GhFetchError:
                mergeable = None

        def _fetch_sublist(subpath: str) -> Optional[List[Dict[str, Any]]]:
            try:
                return _flatten_slurp(
                    _gh_get_json(
                        "/repos/%s/%s" % (repo, subpath),
                        gh_bin=gh_bin,
                        paginate=True,
                        timeout=timeout,
                        runner=exec_runner,
                    )
                )
            except GhFetchError:
                return None

        raw_comments = _fetch_sublist("issues/%d/comments?per_page=100" % number)
        raw_reviews = _fetch_sublist("pulls/%d/reviews?per_page=100" % number)
        raw_review_comments = _fetch_sublist("pulls/%d/comments?per_page=100" % number)

        comments = (
            None
            if raw_comments is None
            else [
                {
                    "id": c.get("id"),
                    "url": c.get("html_url"),
                    "author_association": c.get("author_association"),
                    "body": _rest_body(c),
                }
                for c in raw_comments
            ]
        )
        # Use local equality keys only. Do not copy account names or IDs into the export.
        reviewers: Dict[int, int] = {}

        def reviewer_key(review: Dict[str, Any]) -> Optional[int]:
            user = review.get("user")
            uid = user.get("id") if isinstance(user, dict) else None
            if type(uid) is not int or uid <= 0:
                return None
            return reviewers.setdefault(uid, len(reviewers) + 1)

        reviews = (
            None
            if raw_reviews is None
            else [
                {
                    "id": r.get("id"),
                    "url": r.get("html_url"),
                    "state": r.get("state"),
                    "reviewer_key": reviewer_key(r),
                    "submitted_at": r.get("submitted_at"),
                    "commit_id": r.get("commit_id"),
                    "author_association": r.get("author_association"),
                    "body": _rest_body(r),
                }
                for r in raw_reviews
            ]
        )
        review_comments = (
            None
            if raw_review_comments is None
            else [
                {
                    "id": rc.get("id"),
                    "url": rc.get("html_url"),
                    "commit_id": rc.get("commit_id"),
                    "original_commit_id": rc.get("original_commit_id"),
                    "author_association": rc.get("author_association"),
                    "body": _rest_body(rc),
                }
                for rc in raw_review_comments
            ]
        )

        # Normalize GitHub REST state ("open" -> "OPEN").
        raw_state = raw.get("state")
        state = raw_state.upper() if isinstance(raw_state, str) else None

        pulls.append(
            {
                "number": number,
                "state": state,
                "url": raw.get("html_url"),
                "head_sha": head_sha,
                "head_moved_during_read": head_moved_during_read,
                "base_ref": base_obj.get("ref"),
                "mergeable": mergeable,
                "review_decision": raw.get("review_decision") or raw.get("reviewDecision"),
                "author_association": raw.get("author_association"),
                "body": _rest_body(raw),
                "comments": comments,
                "reviews": reviews,
                "review_comments": review_comments,
            }
        )

    return {
        "authorized": True,
        "access_boundary": access_boundary,
        "repository": repo,
        "captured_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "queue_truncated": queue_truncated,
        "pulls": pulls,
    }
