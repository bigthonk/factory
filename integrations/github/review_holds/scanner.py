"""Offline scanner for explicit review holds across a pull request queue.

Treats PR bodies, review summaries, and comments as untrusted prose evidence only.
Never infers clearance from clean checks, mergeability, or absence of comments,
never mutates GitHub state, and redacts quoted prose by default.
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple
from urllib.parse import urlsplit

from integrations.github import outcomes as github_outcomes
from integrations.github import reader as github_reader

SCHEMA_VERSION = 1

_REPO_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")
_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")

# Fixed allowlist of generic heading slugs permitted in redacted evidence links/locators.
_SAFE_REDACTED_SLUGS = frozenset(
    {
        "body",
        "codex-review",
        "claude-review",
        "gemini-review",
        "grok-review",
        "independent-review",
        "review",
        "reviews",
        "review-status",
        "review-holds",
        "acceptance",
        "acceptance-criteria",
        "summary",
        "verification",
    }
)

_SAFE_COMMENT_FRAGMENT_RE = re.compile(
    r"^(?:issuecomment-[0-9]{1,20}|pullrequestreview-[0-9]{1,20}|discussion_r[0-9]{1,20}|r[0-9]{1,20})$"
)

_WORD_NUMBERS: Dict[str, int] = {
    "zero": 0,
    "no": 0,
    "none": 0,
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
    "eleven": 11,
    "twelve": 12,
    "thirteen": 13,
    "fourteen": 14,
    "fifteen": 15,
    "sixteen": 16,
    "seventeen": 17,
    "eighteen": 18,
    "nineteen": 19,
    "twenty": 20,
}

_NUM_TOKEN = r"(?:[0-9]{1,4}|" + "|".join(_WORD_NUMBERS.keys()) + r")"
_POS_NUM_TOKEN = r"(?:[1-9][0-9]{0,3}|" + "|".join(k for k, v in _WORD_NUMBERS.items() if v > 0) + r")"

_HEADING_RE = re.compile(r"^(#{1,6})[ \t]+(.+?)[ \t#]*$")
_TABLE_SEP_CELL_RE = re.compile(r"^:?-{3,}:?$")

_REVIEW_HEADING_RE = re.compile(
    r"(?:^\s*reviews?\s*$"
    r"|\b(?:(?:codex|claude|gemini|grok|independent|peer|automated|final[- ]round)\s+review"
    r"|review\s+(?:status|holds?|summary|findings|rounds?)"
    r"|open\b.*\bfindings?"
    r"|unresolved\b.*\bfindings?"
    r"|adjudication"
    r"|merge\s+hold)\b)",
    re.I,
)

# Explicit hold signals in untrusted prose.
_NOT_READY_RE = re.compile(
    r"(?<!no )(?<!not )\b(?:"
    r"not\s+ready\s+to\s+merge"
    r"|do\s+not\s+merge"
    r"|don['’]t\s+merge"
    r"|must\s+not\s+merge"
    r"|stopped\s+here\s+without\s+merging"
    r"|hold\s+merge"
    r"|(?:merge|review|explicit)\s+hold\s+(?:remains|in\s+effect|is\s+active)"
    r")\b",
    re.I,
)
_HOLD_LABEL_RE = re.compile(
    r"^[ \t>*(]*?(?:merge|review|explicit)\s+hold\b\**[ \t]*(?:[:.—-]|$)", re.I | re.M
)
_CHANGES_REQUESTED_RE = re.compile(
    r"^[ \t>]*[*`_]*(?:(?:final[ \t]+)?verdict[*`_]*[ \t]*:[ \t]*[*`_]*)?"
    r"changes[ _]+requested[*`_.!]*[ \t]*$", re.I | re.M,
)
_NEGATED_HOLD_RE = re.compile(
    r"\b(?:no|zero|without|not(?:\s+on)?)\s+(?:an?\s+)?(?:merge\s+hold|review\s+hold|explicit\s+hold|holds?)\b",
    re.I,
)

_REVIEW_LIMIT_RE = re.compile(
    r"\b(?:"
    r"review\s+(?:cap|limit)\s+(?:has\s+been\s+|was\s+)?reached"
    r"|reached\s+the\s+(?:\d+-round\s+(?:review\s+)?|review\s+)(?:cap|limit)"
    r"|(?:fifth|final|\d+(?:st|nd|rd|th))\s+and\s+last(?:\s+allowed)?\s+review\s+round"
    r"|last\s+allowed\s+review\s+round"
    r"|round\s+\d+\s+was\s+the\s+last\s+allowed\s+round"
    r"|maximum\s+review\s+rounds?\s+reached"
    r"|hit\s+the\s+review\s+(?:cap|limit)"
    r")\b",
    re.I,
)

_ADJUDICATION_RE = re.compile(
    r"\b(?:"
    r"await(?:s|ing)?\s+(?:(?:one|an|single-pass|independent)\s+){0,3}adjudication"
    r"|(?:needs?|requires?)\s+(?:(?:one|an|single-pass|independent)\s+){1,3}adjudication"
    r"|independent\s+decision\s+(?:is\s+)?required"
    r"|escalat(?:ed|ing)\s+for\s+(?:(?:single-pass|independent)\s+){0,2}adjudication"
    r"|pending\s+(?:(?:single-pass|independent)\s+){0,2}adjudication"
    r")\b",
    re.I,
)

_MISSING_VERDICT_RE = re.compile(
    r"\b(?:"
    r"(?:ended|stopped|exited|failed|timed\s+out|interrupted)\s+before\s+(?:returning\s+)?a\s+verdict"
    r"|without\s+(?:returning\s+)?a\s+verdict"
    r"|missing\s+(?:final[- ]round\s+|fifth[- ]round\s+|review\s+)?verdict"
    r"|no\s+verdict\s+(?:was\s+)?(?:returned|recorded|produced)"
    r"|review\s+attempt\s+ended\s+before"
    r")\b",
    re.I,
)

_EARLIER_ATTEMPT_RE = re.compile(
    r"\b(?:first|second|third|fourth|1st|2nd|3rd|4th|earlier|prior|previous|round\s+[1-4])\b",
    re.I,
)

_CLEAN_ROUND_RE = re.compile(
    r"^[ \t>]*[*`_]*(?:verdict:[ \t]*)?clean[*`_.!]*[ \t]*$|\b(?:"
    r"returned\s+\*{0,2}clean\*{0,2}"
    r"|was\s+\*{0,2}clean\*{0,2}"
    r"|final\s+(?:review|round)\s+(?:was\s+|returned\s+)?\*{0,2}clean\*{0,2}"
    r"|round\s+\d+\s+(?:was\s+|returned\s+)?\*{0,2}clean\*{0,2}"
    r")\b",
    re.I | re.M,
)

_PROSE_UNRESOLVED_STRONG_PATTERNS = (
    re.compile(
        r"\b" + _POS_NUM_TOKEN + r"\s+(?:open|unresolved)\s+(?:blockers?|should[- ]fix(?:es|\s+findings?)?)\b",
        re.I,
    ),
    re.compile(
        r"\bleft\s+" + _POS_NUM_TOKEN + r"\s+(?:blocking|blockers?|should[- ]fix(?:es|\s+findings?)?)\b",
        re.I,
    ),
    re.compile(
        r"\bfindings?\b[^.\n]{0,60}\b(?:are|remain|still|left)\s+(?:open|unresolved)\b",
        re.I,
    ),
    re.compile(
        r"\b(?:blockers?|should[- ]fix(?:es|\s+findings?)?)\s+(?:remain|are|left)\s+(?:open|unresolved)\b",
        re.I,
    ),
    re.compile(
        r"\b(?:with\s+)?" + _POS_NUM_TOKEN + r"\s+(?:blockers?|should[- ]fix(?:es|\s+findings?)?)"
        r"[^.\n]{0,80}\b(?:open|unresolved)\b",
        re.I,
    ),
    re.compile(
        r"\bopen\s+round\s+\d+\s+findings?\b",
        re.I,
    ),
)

_PROSE_UNRESOLVED_REVIEW_PATTERNS = _PROSE_UNRESOLVED_STRONG_PATTERNS + (
    re.compile(
        r"\b(?:open|unresolved)\s+(?:blockers?|should[- ]fix(?:es|\s+findings?)?)\b",
        re.I,
    ),
)

_INLINE_SEVERITY_TAG_RE = re.compile(
    r"^\s*(?:>\s*)?(?:[-*+]\s+)?(?:\*{1,2}|\[)?(?P<sev>blocker|should[- ]fix)(?:\*{1,2}|\])?\s*(?:[:—]|-(?=\s))\**",
    re.I | re.M,
)
_INLINE_RESOLUTION_RE = re.compile(
    r"^(?:now\s+|already\s+)?(?:fixed|resolved|closed|dismissed|addressed|done)"
    r"(?:\s+(?:in|by|at|on)\s+\S+)?[.!]?$", re.I,
)

# Whole-sentence negation (only suppresses sentence when no nonzero blocking count is present).
_WHOLE_SENTENCE_NEGATION_RE = re.compile(
    r"\b(?:"
    r"nothing\s+is\s+unresolved"
    r"|none\s+of\s+the\s+findings\s+(?:are|remain)\s+open"
    r"|all\s+(?:earlier\s+|prior\s+)?findings\s+(?:were|are|have\s+been)\s+(?:fixed|resolved|addressed|closed)"
    r"|(?:no|zero|0|without)\s+(?:open\s+|unresolved\s+)?findings"
    r")\b",
    re.I,
)

# Per-severity negation masked out before positive unresolved matching so "0 blockers and 2 should-fix" works.
_ZERO_SEV_PHRASE_RE = re.compile(
    r"(?:\b(?:0|zero|no|without)\s+(?:open\s+|unresolved\s+)?"
    r"(?:blockers?|should[- ]fix(?:\s+findings?|es)?|nits?(?:\s+findings?)?)"
    r"(?:\s+or\s+(?:open\s+|unresolved\s+)?(?:blockers?|should[- ]fix(?:\s+findings?|es)?|nits?(?:\s+findings?)?))*"
    r"|\bnot\s+a\s+(?:blocker|should[- ]fix)\b)",
    re.I,
)

_COUNT_BLOCKER_RE = re.compile(
    r"\b(?P<num>" + _NUM_TOKEN + r")\s+(?:unresolved\s+|open\s+)?blockers?\b",
    re.I,
)
_COUNT_SHOULD_FIX_RE = re.compile(
    r"\b(?P<num>" + _NUM_TOKEN + r")\s+(?:unresolved\s+|open\s+)?should[- ]fix(?:\s+findings?|es)?\b",
    re.I,
)
_COUNT_NIT_RE = re.compile(
    r"\b(?P<num>" + _NUM_TOKEN + r")\s+(?:unresolved\s+|open\s+)?nits?(?:\s+findings?)?\b",
    re.I,
)

# Cited head SHA extraction in hold contexts (excludes base-branch mentions like "`main` at <sha>").
_BASE_SHA_CONTEXT_RE = re.compile(
    r"`?(?:main|master|default\s+branch|base(?:\s+branch)?|origin/[A-Za-z0-9._-]+|trial\s+merge\s+with\s+\S+)`?\s+"
    r"(?:at|on|is|was|commit|rev(?:ision)?)\s+`?([0-9a-fA-F]{7,40})`?\b",
    re.I,
)
_HOLD_SHA_PATTERNS = (
    re.compile(
        r"\b(?:merge|open|unresolved|remaining|held|hold|adjudication|findings?|review|attempt|verdict|round\s+\d+)"
        r"[^.\n]{0,80}?\b(?:at|on|for)\s+(?:commit\s+|revision\s+|head\s+|sha\s+)?`?([0-9a-fA-F]{7,40})`?\b",
        re.I,
    ),
    re.compile(
        r"\b(?:cited\s+head|head\s+(?:sha|commit|revision)?|commit|revision|sha)\s*[:=]?\s*`([0-9a-fA-F]{7,40})`",
        re.I,
    ),
    re.compile(
        r"\b(?:cited\s+head|head\s+sha|commit|revision|sha)\s+(?:is\s+)?([0-9a-fA-F]{7,40})\b",
        re.I,
    ),
    re.compile(r"\(`([0-9a-fA-F]{7,40})`\)"),
    re.compile(r"\(([0-9a-fA-F]{7,40})\)"),
)

_FINDING_ID_RE = re.compile(r"\b([BSN][1-9][0-9]{0,2})\b")
_RESOLVED_STATUS_RE = re.compile(
    r"\b(?:fixed|resolved|closed|dismissed|addressed|verified\s+fixed|done|clean)\b",
    re.I,
)
_UNRESOLVED_STATUS_RE = re.compile(
    r"\b(?:"
    r"not\s+(?:fixed|resolved|closed|addressed|done|clean|verified)"
    r"|open|unresolved|unaddressed|unfixed|still\s+open|pending"
    r"|await(?:s|ing)?\s+adjudication|upheld|reopened|blocked|hold|held"
    r"|review\s+cap|limit\s+reached|see\s+below"
    r")\b",
    re.I,
)
_TABLE_MISSING_VERDICT_RE = re.compile(
    r"\b(?:missing\s+verdict|no\s+verdict|interrupted|timed\s+out|ended\s+before|unknown)\b",
    re.I,
)

# Defense-in-depth secret scrubbing when --include-quotes is explicitly enabled.
_SECRET_PATTERNS = (
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{10,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{10,}\b"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._\-+/=]{8,}\b", re.I),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
)


class AccessBoundaryError(Exception):
    """Raised when authorization or access-boundary checks fail closed."""


class SchemaError(Exception):
    """Raised when export or metadata JSON violates the expected structure."""


def _unique_pairs(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
    result: Dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise SchemaError("duplicate JSON key")
        result[key] = value
    return result


def _reject_non_finite(token: str) -> Any:
    raise SchemaError("non-finite JSON constant %r is not allowed" % token)


def load_json_strict(text: str) -> Any:
    """Parse JSON while rejecting duplicate keys and NaN/Infinity."""
    try:
        return json.loads(
            text,
            object_pairs_hook=_unique_pairs,
            parse_constant=_reject_non_finite,
        )
    except SchemaError:
        raise
    except (ValueError, RecursionError) as exc:
        raise SchemaError("invalid JSON input") from exc


def load_json_file(path: Path) -> Any:
    """Read and strictly parse a UTF-8 JSON file."""
    try:
        if not Path(path).is_file():
            raise SchemaError("expected a regular JSON input file")
        raw = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise SchemaError("unable to read JSON input file") from exc
    return load_json_strict(raw)


def _is_clean_label(value: Any) -> bool:
    return (
        isinstance(value, str)
        and bool(value)
        and value == value.strip()
        and value.isprintable()
    )


def _validate_repository(value: Any) -> str:
    if not _is_clean_label(value) or not _REPO_RE.fullmatch(value):
        raise SchemaError("repository must be a valid 'owner/name' identifier")
    owner, name = value.split("/", 1)
    if owner in (".", "..") or name in (".", "..") or ".." in value:
        raise SchemaError("repository identifier contains invalid path segments")
    return value


def _validate_sha(value: Any, field: str) -> Optional[str]:
    if value is None:
        return None
    if not isinstance(value, str) or not _SHA_RE.fullmatch(value.strip()):
        raise SchemaError("%s must be a 7-40 character hex commit SHA or null" % field)
    return value.strip().lower()


def _shas_match(sha_a: str, sha_b: str) -> bool:
    a, b = sha_a.lower(), sha_b.lower()
    if len(a) < 7 or len(b) < 7:
        return False
    return a.startswith(b) or b.startswith(a)


def _safe_github_url(
    url: Any,
    *,
    repository: str,
    pr_number: int,
    allow_comment_fragment: bool = True,
) -> Optional[str]:
    """Validate that a URL points strictly to this repository and PR on github.com."""
    if not isinstance(url, str):
        return None
    cleaned = url.strip()
    if not cleaned or not cleaned.isprintable() or " " in cleaned:
        return None
    try:
        parts = urlsplit(cleaned)
    except ValueError:
        return None
    if parts.scheme != "https" or parts.netloc.lower() != "github.com":
        return None
    if parts.query:
        return None
    expected_paths = (
        "/%s/pull/%d" % (repository.lower(), pr_number),
        "/%s/issues/%d" % (repository.lower(), pr_number),
    )
    if parts.path.lower().rstrip("/") not in expected_paths:
        return None
    if parts.fragment:
        if not allow_comment_fragment or not _SAFE_COMMENT_FRAGMENT_RE.fullmatch(parts.fragment):
            return None
    return cleaned


def _slugify_heading(title: str) -> str:
    """Produce a GitHub-compatible Markdown heading anchor slug."""
    plain = re.sub(r"[`*_~]", "", title).strip().lower()
    plain = re.sub(r"[^a-z0-9 _-]", "", plain)
    return plain.replace(" ", "-")


def _strip_fenced_and_comments(text: str) -> Tuple[str, Optional[str]]:
    """Shield code and comments in document order, preserving line boundaries."""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    out: List[str] = []
    in_comment = False
    in_fence = False
    fence_char = ""
    fence_len = 0
    for line in normalized.split("\n"):
        if not in_fence:
            if not in_comment and line.startswith(("    ", "\t")) and (not out or not out[-1].strip()):
                out.append("")
                continue
            if in_comment or "<!--" in line:
                visible = []
                offset = 0
                while True:
                    if in_comment:
                        end = line.find("-->", offset)
                        if end < 0:
                            break
                        offset = end + 3
                        in_comment = False
                    start = line.find("<!--", offset)
                    if start < 0:
                        visible.append(line[offset:])
                        break
                    visible.append(line[offset:start])
                    offset = start + 4
                    in_comment = True
                line = "".join(visible)
            match = re.match(r"^[ \t>]*(?:(?:[-*+]|[0-9]{1,9}[.)])[ \t]+)?(`{3,}|~{3,})", line)
            if match:
                fence = match.group(1)
                rest = line[match.end() :]
                if fence[0] == "`" and "`" in rest:
                    out.append(line)
                    continue
                in_fence = True
                fence_char = fence[0]
                fence_len = len(fence)
                out.append("")
                continue
            out.append(line)
        else:
            close_pat = r"^[ \t>]*" + re.escape(fence_char) + r"{" + str(fence_len) + r",}[ \t]*$"
            if re.match(close_pat, line):
                in_fence = False
                fence_char = ""
                fence_len = 0
            out.append("")
    gap = "unclosed_fence" if in_fence else ("unclosed_html_comment" if in_comment else None)
    return "\n".join(out), gap


def _split_sections(cleaned_text: str) -> List[Dict[str, Any]]:
    sections: List[Dict[str, Any]] = [
        {"index": 0, "title": "", "slug": "body", "level": 0, "lines": [], "is_review": False}
    ]
    slug_counts: Dict[str, int] = {}
    review_stack: List[Tuple[int, bool]] = []
    for line in cleaned_text.split("\n"):
        match = _HEADING_RE.match(line)
        if match:
            level = len(match.group(1))
            title = match.group(2).strip()
            base_slug = _slugify_heading(title) or "section"
            seen = slug_counts.get(base_slug, 0)
            slug_counts[base_slug] = seen + 1
            slug = base_slug if seen == 0 else "%s-%d" % (base_slug, seen)
            while review_stack and review_stack[-1][0] >= level:
                review_stack.pop()
            parent_is_review = any(flag for _, flag in review_stack)
            own_is_review = bool(_REVIEW_HEADING_RE.search(title))
            is_review = own_is_review or parent_is_review
            review_stack.append((level, is_review))
            sections.append(
                {
                    "index": len(sections),
                    "title": title,
                    "slug": slug,
                    "level": level,
                    "lines": [],
                    "is_review": is_review,
                }
            )
        else:
            sections[-1]["lines"].append(line)
    return sections


def _split_table_row(line: str) -> Optional[List[str]]:
    stripped = line.strip()
    if "|" not in stripped:
        return None
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|") and not stripped.endswith(r"\|"):
        stripped = stripped[:-1]
    cells: List[str] = []
    current: List[str] = []
    escaped = False
    for ch in stripped:
        if escaped:
            current.append(ch)
            escaped = False
        elif ch == "\\":
            escaped = True
        elif ch == "|":
            cells.append("".join(current).strip())
            current = []
        else:
            current.append(ch)
    if escaped:
        current.append("\\")
    cells.append("".join(current).strip())
    return cells


def _is_separator_row(cells: List[str]) -> bool:
    return bool(cells) and all(_TABLE_SEP_CELL_RE.fullmatch(c.strip()) for c in cells)


def _extract_tables_and_paragraphs(lines: List[str]) -> Tuple[List[Dict[str, Any]], List[str]]:
    tables: List[Dict[str, Any]] = []
    paragraphs: List[str] = []
    para_buf: List[str] = []

    def flush_para() -> None:
        if para_buf:
            text = "\n".join(para_buf).strip()
            if text:
                paragraphs.append(text)
            para_buf.clear()

    idx = 0
    total = len(lines)
    while idx < total:
        if idx + 1 < total:
            header = _split_table_row(lines[idx])
            sep = _split_table_row(lines[idx + 1])
            if (
                header is not None
                and sep is not None
                and len(header) >= 2
                and len(sep) == len(header)
                and _is_separator_row(sep)
            ):
                flush_para()
                rows: List[List[str]] = []
                idx += 2
                while idx < total:
                    row_line = lines[idx]
                    if not row_line.strip() or "|" not in row_line:
                        break
                    row = _split_table_row(row_line)
                    if row is None:
                        break
                    if len(row) < len(header):
                        row.extend([""] * (len(header) - len(row)))
                    rows.append(row[: len(header)])
                    idx += 1
                tables.append({"headers": header, "rows": rows})
                continue
        if not lines[idx].strip():
            flush_para()
        else:
            para_buf.append(lines[idx])
        idx += 1
    flush_para()
    return tables, paragraphs


def _clean_md_inline(text: str) -> str:
    return re.sub(r"[`*_~]", "", text).strip()


def _parse_int_cell(cell: str) -> Tuple[Optional[int], bool]:
    """Parse a bounded non-negative integer table cell.

    Returns (value_or_none, malformed_numeric). Oversized digit runs (>9 digits)
    return (None, True) without invoking int() so untrusted prose cannot DoS scans.
    """
    plain = _clean_md_inline(cell).lower()
    if not plain or plain in ("-", "—", "–", "?", "n/a", "na", "unknown", "none", "tbd"):
        return None, False
    long_digits = re.match(r"^[0-9]{10,}(?:\b|$)", plain)
    if long_digits:
        return None, True
    match = re.match(r"^([0-9]{1,9})(?:\b|$)", plain)
    if match:
        return int(match.group(1)), False
    return None, False


def _parse_number_word(token: str) -> Optional[int]:
    low = token.lower().strip()
    if low.isdigit():
        if len(low) > 9:
            return None
        return int(low)
    return _WORD_NUMBERS.get(low)


def _extract_cited_heads_from_text(text: str) -> List[str]:
    """Extract cited commit SHAs from hold-bearing text, excluding base-branch SHAs."""
    excluded: Set[str] = set()
    for m in _BASE_SHA_CONTEXT_RE.finditer(text):
        excluded.add(m.group(1).lower())
    found: List[str] = []
    for pat in _HOLD_SHA_PATTERNS:
        for m in pat.finditer(text):
            sha = m.group(1).lower()
            if sha in excluded:
                continue
            matched = False
            for i, existing in enumerate(found):
                if _shas_match(sha, existing):
                    if len(sha) > len(existing):
                        found[i] = sha
                    matched = True
                    break
            if not matched:
                found.append(sha)
    return found


def _extract_prose_counts(text: str) -> Dict[str, Optional[int]]:
    counts: Dict[str, Optional[int]] = {"blocker": None, "should_fix": None, "nit": None}
    for key, pat in (
        ("blocker", _COUNT_BLOCKER_RE),
        ("should_fix", _COUNT_SHOULD_FIX_RE),
        ("nit", _COUNT_NIT_RE),
    ):
        for m in pat.finditer(text):
            val = _parse_number_word(m.group("num"))
            if val is not None:
                counts[key] = val if counts[key] is None else max(counts[key], val)
    return counts


def _scrub_text_for_quote(text: str) -> str:
    collapsed = " ".join(text.replace("\x00", "").split())
    for pat in _SECRET_PATTERNS:
        collapsed = pat.sub("[REDACTED_SECRET]", collapsed)
    return collapsed


def _scrub_excerpt(text: str, *, include_quotes: bool) -> Tuple[Optional[str], bool]:
    if not include_quotes:
        return None, True
    collapsed = _scrub_text_for_quote(text)
    if len(collapsed) > 160:
        collapsed = collapsed[:157].rstrip() + "..."
    return collapsed, False


def _section_evidence_fields(
    pr_number: int,
    sec: Dict[str, Any],
    pr_url: Optional[str],
    include_quotes: bool,
) -> Tuple[str, Optional[str], Optional[str]]:
    """Compute redaction-safe (locator, url, section) for a PR body section."""
    slug = sec["slug"]
    if slug in _SAFE_REDACTED_SLUGS:
        locator = "pr#%d:body#%s" % (pr_number, slug)
        url = "%s#%s" % (pr_url, slug) if (pr_url is not None and slug != "body") else pr_url
        section = None if slug == "body" else slug
        return locator, url, section

    if not include_quotes:
        opaque = "section-%d" % sec["index"]
        return "pr#%d:body#%s" % (pr_number, opaque), pr_url, opaque

    safe_title = _scrub_text_for_quote(sec["title"])
    safe_slug = _slugify_heading(safe_title) or ("section-%d" % sec["index"])
    return "pr#%d:body#%s" % (pr_number, safe_slug), pr_url, safe_slug


def _make_evidence_link(
    *,
    source: str,
    locator: str,
    url: Optional[str],
    section: Optional[str],
    excerpt_text: str,
    include_quotes: bool,
) -> Dict[str, Any]:
    excerpt, redacted = _scrub_excerpt(excerpt_text, include_quotes=include_quotes)
    return {
        "source": source,
        "locator": locator,
        "url": url,
        "section": section,
        "quoted_excerpt": excerpt,
        "redacted": redacted,
    }


def _column(headers: List[str], pattern: str) -> Optional[int]:
    return next((i for i, header in enumerate(headers) if re.search(pattern, header)), None)


def _analyze_round_table(
    table: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    headers = [_clean_md_inline(h).lower() for h in table["headers"]]
    round_idx = _column(headers, r"\b(?:rounds?|attempts?)\b")
    blocker_idx = _column(headers, r"\bblockers?\b")
    should_idx = _column(headers, r"\bshould[- ]?fix(?:es)?\b")
    nit_idx = _column(headers, r"\bnits?\b")
    if round_idx is None or (blocker_idx is None and should_idx is None):
        return None
    notes_idx = _column(headers, r"\b(?:status|outcome|notes?|summary|result|disposition)\b")
    if notes_idx is None:
        notes_idx = _column(headers, r"^(?:main |key )?fix(?:es)?$")
    if not table["rows"]:
        return None

    parsed_rows: List[Dict[str, Any]] = []
    malformed_numeric = False
    for pos, row in enumerate(table["rows"]):
        rnum, r_bad = _parse_int_cell(row[round_idx])
        b_val, b_bad = _parse_int_cell(row[blocker_idx]) if blocker_idx is not None else (None, False)
        s_val, s_bad = _parse_int_cell(row[should_idx]) if should_idx is not None else (None, False)
        n_val, n_bad = _parse_int_cell(row[nit_idx]) if nit_idx is not None else (None, False)
        if r_bad or b_bad or s_bad or n_bad:
            malformed_numeric = True
        parsed_rows.append(
            {
                "order": pos,
                "round": rnum if rnum is not None else pos + 1,
                "blocker": b_val,
                "should_fix": s_val,
                "nit": n_val,
                "malformed_numeric": b_bad or s_bad or n_bad,
                "notes": row[notes_idx] if notes_idx is not None else "",
                "raw": " | ".join(row),
            }
        )

    parsed_rows.sort(key=lambda r: (r["round"], r["order"]))

    historical_fixed = False
    for row in parsed_rows[:-1]:
        if (row["blocker"] or 0) > 0 or (row["should_fix"] or 0) > 0:
            historical_fixed = True

    final = parsed_rows[-1]
    notes_plain = _clean_md_inline(final["notes"]).lower()
    has_missing_verdict = bool(_TABLE_MISSING_VERDICT_RE.search(notes_plain)) or (
        final["blocker"] is None
        and final["should_fix"] is None
        and not final["malformed_numeric"]
        and "clean" not in notes_plain
    )
    notes_explicit_open = bool(_UNRESOLVED_STATUS_RE.search(notes_plain)) or (
        notes_plain.startswith("none")
        and ((final["blocker"] or 0) > 0 or (final["should_fix"] or 0) > 0)
    )
    notes_clean_or_fixed = bool(
        re.search(r"\b(?:clean|passed|no\s+findings|all\s+fixed|fixed|resolved)\b", notes_plain)
    ) and not notes_explicit_open

    nonzero_final = (final["blocker"] or 0) > 0 or (final["should_fix"] or 0) > 0

    is_hold = False
    hold_kinds: Set[str] = set()
    if has_missing_verdict:
        is_hold = True
        hold_kinds.add("missing_verdict")
    if notes_explicit_open:
        is_hold = True
        if nonzero_final:
            hold_kinds.add("unresolved_findings")
        if re.search(r"\b(?:cap|limit)\b", notes_plain):
            hold_kinds.add("review_limit_reached")
        if "adjudication" in notes_plain:
            hold_kinds.add("awaiting_adjudication")
    elif nonzero_final:
        if not notes_clean_or_fixed:
            is_hold = True
            hold_kinds.add("unresolved_findings")
        else:
            historical_fixed = True

    return {
        "is_hold": is_hold,
        "hold_kinds": hold_kinds,
        "missing_verdict": has_missing_verdict,
        "malformed_numeric": malformed_numeric,
        "counts": {
            "blocker": final["blocker"],
            "should_fix": final["should_fix"],
            "nit": final["nit"],
        }
        if is_hold
        else {"blocker": None, "should_fix": None, "nit": None},
        "cited_heads": _extract_cited_heads_from_text(final["notes"]) if is_hold else [],
        "historical_fixed": historical_fixed,
        "excerpt": final["raw"],
    }


def _classify_finding_row(
    finding_cell: str,
    severity_cell: Optional[str],
    status_cell: Optional[str],
) -> Tuple[Optional[str], Optional[str], bool]:
    """Return (severity, finding_id, is_resolved) for a findings-table row."""
    if status_cell is not None:
        status_plain = _clean_md_inline(status_cell).lower()
        if (
            _RESOLVED_STATUS_RE.search(status_plain)
            and not _UNRESOLVED_STATUS_RE.search(status_plain)
        ):
            return None, None, True

    finding_plain = _clean_md_inline(finding_cell)
    id_match = _FINDING_ID_RE.search(finding_plain[:20])
    finding_id = id_match.group(1) if id_match else None

    sev: Optional[str] = None
    if severity_cell is not None:
        sev_plain = _clean_md_inline(severity_cell).lower()
        if re.search(r"\bblockers?\b", sev_plain):
            sev = "blocker"
        elif re.search(r"\bshould[- ]?fix(?:es)?\b", sev_plain):
            sev = "should_fix"
        elif re.search(r"\bnits?\b", sev_plain):
            sev = "nit"
    if sev is None:
        prefix = finding_plain[:40].lower()
        if re.search(r"\bblocker\b", prefix):
            sev = "blocker"
        elif re.search(r"\bshould[- ]fix\b", prefix):
            sev = "should_fix"
        elif re.search(r"\bnit\b", prefix):
            sev = "nit"
        elif finding_id is not None:
            lead = finding_id[0]
            sev = "blocker" if lead == "B" else "should_fix" if lead == "S" else "nit"
    return sev, finding_id, False


def _analyze_findings_table(
    table: Dict[str, Any],
    is_review_section: bool,
) -> Optional[Dict[str, Any]]:
    headers = [_clean_md_inline(h).lower() for h in table["headers"]]
    finding_idx = _column(headers, r"\b(?:findings?|id|items?|issues?|bugs?|defects?)\b|^#$")
    severity_idx = _column(headers, r"\b(?:severity|level)\b")
    status_idx = _column(headers, r"\b(?:status|resolution|disposition|state)\b")
    if finding_idx is None or not is_review_section:
        return None
    if not table["rows"]:
        return None

    counts = {"blocker": 0, "should_fix": 0, "nit": 0}
    open_ids: List[str] = []
    resolved_count = 0
    matched_rows = 0

    for row in table["rows"]:
        sev, fid, is_resolved = _classify_finding_row(
            row[finding_idx],
            row[severity_idx] if severity_idx is not None else None,
            row[status_idx] if status_idx is not None else None,
        )
        if is_resolved:
            resolved_count += 1
            matched_rows += 1
            continue
        if sev is not None:
            matched_rows += 1
            counts[sev] += 1
            if fid and fid not in open_ids:
                open_ids.append(fid)

    if matched_rows == 0:
        return None

    open_total = counts["blocker"] + counts["should_fix"] + counts["nit"]
    return {
        "counts": counts if open_total > 0 else {"blocker": None, "should_fix": None, "nit": None},
        "open_ids": open_ids,
        "has_blocking_open": (counts["blocker"] + counts["should_fix"]) > 0,
        "has_any_open": open_total > 0,
        "historical_fixed": resolved_count > 0 and open_total == 0,
        "excerpt": " | ".join(table["rows"][0]),
    }


def _add_unique_sha(target: List[str], sha: str) -> None:
    for i, existing in enumerate(target):
        if _shas_match(sha, existing):
            if len(sha) > len(existing):
                target[i] = sha
            return
    target.append(sha)


def _paragraph_hold_signals(
    paragraph: str,
    *,
    allow_inline_tags: bool,
    is_review_context: bool,
    has_later_clean_round: bool,
) -> Tuple[Set[str], Dict[str, Optional[int]], List[str]]:
    kinds: Set[str] = set()
    counts: Dict[str, Optional[int]] = {"blocker": None, "should_fix": None, "nit": None}
    cited_heads: List[str] = []

    unnegated = _NEGATED_HOLD_RE.sub(" ", paragraph)
    if _NOT_READY_RE.search(unnegated) or _HOLD_LABEL_RE.search(unnegated):
        kinds.add("explicit_not_ready")
    if _CHANGES_REQUESTED_RE.search(paragraph):
        kinds.add("changes_requested_verdict")

    if _REVIEW_LIMIT_RE.search(paragraph):
        kinds.add("review_limit_reached")

    if _ADJUDICATION_RE.search(paragraph):
        kinds.add("awaiting_adjudication")

    missing = _MISSING_VERDICT_RE.search(paragraph)
    if missing and (
        is_review_context
        or re.search(r"\b(?:review|attempt|round\s+\d+)\b", paragraph, re.I)
        or re.fullmatch(r"[>*\s]*missing (?:final )?verdict[.*!\s]*", paragraph, re.I)
    ):
        is_earlier_only = (
            bool(_EARLIER_ATTEMPT_RE.search(paragraph))
            and (has_later_clean_round or bool(_CLEAN_ROUND_RE.search(paragraph, missing.end())))
            and "review_limit_reached" not in kinds
            and "awaiting_adjudication" not in kinds
            and "explicit_not_ready" not in kinds
        )
        if not is_earlier_only:
            kinds.add("missing_verdict")

    unresolved_patterns = (
        _PROSE_UNRESOLVED_REVIEW_PATTERNS if is_review_context else _PROSE_UNRESOLVED_STRONG_PATTERNS
    )

    sentences = re.split(r"(?<=[.!?])\s+|\n+", paragraph)
    prose_unresolved = False
    for sentence in sentences:
        if not sentence.strip():
            continue
        sent_counts = _extract_prose_counts(sentence)
        has_pos_blocking = (sent_counts["blocker"] or 0) > 0 or (sent_counts["should_fix"] or 0) > 0
        if _WHOLE_SENTENCE_NEGATION_RE.search(sentence) and not has_pos_blocking:
            continue
        # Mask individual zero/negated severities so mixed phrases like "0 blockers and 2 should-fix" match.
        masked = _ZERO_SEV_PHRASE_RE.sub(" ", sentence)
        if any(pat.search(masked) for pat in unresolved_patterns):
            prose_unresolved = True
            for key in counts:
                if sent_counts[key] is not None:
                    counts[key] = sent_counts[key] if counts[key] is None else max(counts[key], sent_counts[key])
            for sha in _extract_cited_heads_from_text(sentence):
                _add_unique_sha(cited_heads, sha)
        elif allow_inline_tags:
            tag = _INLINE_SEVERITY_TAG_RE.search(masked)
            if tag and not _INLINE_RESOLUTION_RE.fullmatch(_clean_md_inline(masked[tag.end():])):
                prose_unresolved = True
                sev_key = "blocker" if "blocker" in tag.group("sev").lower() else "should_fix"
                counts[sev_key] = (counts[sev_key] or 0) + 1
                for sha in _extract_cited_heads_from_text(sentence):
                    _add_unique_sha(cited_heads, sha)

    if prose_unresolved:
        kinds.add("unresolved_findings")

    if kinds:
        for sentence in sentences:
            if not sentence.strip():
                continue
            sent_counts = _extract_prose_counts(sentence)
            has_pos_blocking = (sent_counts["blocker"] or 0) > 0 or (sent_counts["should_fix"] or 0) > 0
            if _WHOLE_SENTENCE_NEGATION_RE.search(sentence) and not has_pos_blocking:
                continue
            if re.search(
                r"\b(?:all\s+\d+\s+findings\s+(?:in|across)\s+rounds?|rounds?\s+1\s*(?:to|[-–])\s*[1-4])\b",
                sentence,
                re.I,
            ):
                continue
            masked = _ZERO_SEV_PHRASE_RE.sub(" ", sentence)
            qualifies = (
                bool(_NOT_READY_RE.search(sentence))
                or bool(_HOLD_LABEL_RE.search(sentence))
                or bool(_REVIEW_LIMIT_RE.search(sentence))
                or bool(_ADJUDICATION_RE.search(sentence))
                or ("missing_verdict" in kinds and bool(_MISSING_VERDICT_RE.search(sentence)))
                or any(pat.search(masked) for pat in unresolved_patterns)
            )
            if qualifies:
                for key in counts:
                    if sent_counts[key] is not None and counts[key] is None:
                        counts[key] = sent_counts[key]
                for sha in _extract_cited_heads_from_text(sentence):
                    _add_unique_sha(cited_heads, sha)

    return kinds, counts, cited_heads


def _merge_counts(
    candidates: List[Dict[str, Optional[int]]],
) -> Tuple[Dict[str, Optional[int]], bool]:
    merged: Dict[str, Optional[int]] = {"blocker": None, "should_fix": None, "nit": None}
    conflict = False
    for key in ("blocker", "should_fix", "nit"):
        vals = [c[key] for c in candidates if c.get(key) is not None]
        if not vals:
            continue
        if len(set(vals)) > 1:
            conflict = True
        merged[key] = max(vals)
    return merged, conflict


def _combine_findings_tables(
    tables: List[Dict[str, Any]],
) -> Tuple[Dict[str, Optional[int]], List[str]]:
    """Combine independent open findings tables without undercounting distinct IDs."""
    seen_ids: List[str] = []
    seen_by_sev: Dict[str, Set[str]] = {"blocker": set(), "should_fix": set(), "nit": set()}
    unidentified: Dict[str, int] = {"blocker": 0, "should_fix": 0, "nit": 0}
    has_any = False

    for tbl in tables:
        counts = tbl["counts"]
        ids = tbl["open_ids"]
        for fid in ids:
            if fid not in seen_ids:
                seen_ids.append(fid)
        for key, prefix in (("blocker", "B"), ("should_fix", "S"), ("nit", "N")):
            c = counts.get(key)
            if c is None:
                continue
            has_any = True
            tbl_ids = {fid for fid in ids if fid.startswith(prefix)}
            seen_by_sev[key].update(tbl_ids)
            unidentified[key] += max(0, c - len(tbl_ids))

    if not has_any:
        return {"blocker": None, "should_fix": None, "nit": None}, seen_ids

    combined = {
        key: len(seen_by_sev[key]) + unidentified[key]
        for key in ("blocker", "should_fix", "nit")
    }
    return combined, seen_ids


def _build_body_hold_from_observations(
    observations: List[Dict[str, Any]],
    cited_heads: List[str],
) -> Dict[str, Any]:
    hold_kinds: Set[str] = set()
    missing_verdict = False
    findings_tables: List[Dict[str, Any]] = []
    other_counts: List[Dict[str, Optional[int]]] = []
    evidence_links: List[Dict[str, Any]] = []
    seen_locators: Set[str] = set()

    for obs in observations:
        hold_kinds.update(obs["hold_kinds"])
        if obs["missing_verdict"]:
            missing_verdict = True
        if obs["obs_kind"] == "findings_table":
            findings_tables.append(obs)
        elif any(v is not None for v in obs["counts"].values()):
            other_counts.append(obs["counts"])
        link = obs["evidence_link"]
        if link["locator"] not in seen_locators:
            seen_locators.add(link["locator"])
            evidence_links.append(link)

    count_candidates: List[Dict[str, Optional[int]]] = []
    open_finding_ids: List[str] = []
    if findings_tables:
        ft_counts, open_finding_ids = _combine_findings_tables(findings_tables)
        if any(v is not None for v in ft_counts.values()):
            count_candidates.append(ft_counts)
    count_candidates.extend(other_counts)

    counts, count_conflict = _merge_counts(count_candidates)
    if missing_verdict and not count_candidates:
        counts = {"blocker": None, "should_fix": None, "nit": None}

    return {
        "source": "pr_body",
        "trust_level": "untrusted_prose_evidence",
        "hold_kinds": sorted(hold_kinds),
        "cited_heads": list(cited_heads),
        "unresolved_counts": counts,
        "count_conflict": count_conflict,
        "open_finding_ids": open_finding_ids,
        "missing_verdict": missing_verdict,
        "evidence_links": evidence_links,
    }


def _analyze_markdown(
    pr_number: int,
    body: str,
    pr_url: Optional[str],
    include_quotes: bool,
    missing_sources: List[str],
    *,
    current_head: Optional[str] = None,
    comment_locator: Optional[str] = None,
    changes_requested: bool = False,
) -> Tuple[List[Dict[str, Any]], bool, bool]:
    """Return (holds, historical_fixed_observed, malformed_numeric_observed)."""
    cleaned, gap = _strip_fenced_and_comments(body)
    if gap:
        missing_sources.append(gap)
    sections = _split_sections(cleaned)

    observations: List[Dict[str, Any]] = []
    historical_fixed = False
    malformed_numeric = False

    for sec in sections:
        is_comment = comment_locator is not None
        is_review = sec["is_review"] or is_comment
        tables, paragraphs = _extract_tables_and_paragraphs(sec["lines"])
        if comment_locator is None:
            locator, sec_url, sec_name = _section_evidence_fields(pr_number, sec, pr_url, include_quotes)
        else:
            locator, sec_url, sec_name = comment_locator, pr_url, None

        def make_link(excerpt_text: str) -> Dict[str, Any]:
            return _make_evidence_link(
                source="pr_body",
                locator=locator,
                url=sec_url,
                section=sec_name,
                excerpt_text=excerpt_text,
                include_quotes=include_quotes,
            )

        heading_shas: List[str] = []
        if sec["title"]:
            h_kinds, h_counts, h_shas = _paragraph_hold_signals(
                sec["title"],
                allow_inline_tags=is_review,
                is_review_context=is_review,
                has_later_clean_round=False,
            )
            if is_review or h_kinds:
                for sha in _extract_cited_heads_from_text(sec["title"]):
                    _add_unique_sha(heading_shas, sha)
            for sha in h_shas:
                _add_unique_sha(heading_shas, sha)
            if h_kinds:
                observations.append(
                    {
                        "obs_kind": "prose",
                        "hold_kinds": h_kinds,
                        "counts": h_counts,
                        "open_ids": [],
                        "cited_heads": list(heading_shas),
                        "missing_verdict": "missing_verdict" in h_kinds,
                        "evidence_link": make_link(sec["title"]),
                    }
                )

        section_has_hold = bool(
            observations and observations[-1]["evidence_link"]["locator"] == locator
        )

        # Keep each revision's counts with its own sentence. A single-citation
        # paragraph may still span multiple lines of a common review summary.
        parts: List[str] = []
        for para in paragraphs:
            if len(_extract_cited_heads_from_text(para)) > 1:
                parts.extend(re.split(r"(?<=[.!?])\s+|\n+", para))
            else:
                parts.append(para)
        last_clean = max((i for i, p in enumerate(parts) if _CLEAN_ROUND_RE.search(p)), default=-1)
        for idx, para in enumerate(parts):
            p_kinds, p_counts, p_shas = _paragraph_hold_signals(
                para,
                allow_inline_tags=is_review or sec["level"] == 0,
                is_review_context=is_review,
                has_later_clean_round=idx < last_clean,
            )
            if p_kinds:
                section_has_hold = True
                obs_shas = list(p_shas)
                if not obs_shas and heading_shas:
                    obs_shas = list(heading_shas)
                observations.append(
                    {
                        "obs_kind": "prose",
                        "hold_kinds": p_kinds,
                        "counts": p_counts,
                        "open_ids": [],
                        "cited_heads": obs_shas,
                        "missing_verdict": "missing_verdict" in p_kinds,
                        "evidence_link": make_link(para),
                    }
                )

        table_heads = list(heading_shas)
        if tables and is_review and not table_heads:
            for para in paragraphs:
                if re.fullmatch(r"(?:review|round\s+[0-9]+|findings?)\s+(?:at|on|for)\s+\S+[:.]?", para, re.I):
                    for sha in _extract_cited_heads_from_text(para):
                        _add_unique_sha(table_heads, sha)
        for table in tables:
            if not is_review:
                continue
            round_res = _analyze_round_table(table)
            if round_res is not None:
                if round_res["historical_fixed"]:
                    historical_fixed = True
                if round_res["malformed_numeric"]:
                    malformed_numeric = True
                if round_res["is_hold"]:
                    section_has_hold = True
                    obs_shas = list(round_res["cited_heads"])
                    if not obs_shas and table_heads:
                        obs_shas = list(table_heads)
                    observations.append(
                        {
                            "obs_kind": "round_table",
                            "hold_kinds": set(round_res["hold_kinds"]),
                            "counts": round_res["counts"],
                            "open_ids": [],
                            "cited_heads": obs_shas,
                            "missing_verdict": round_res["missing_verdict"],
                            "evidence_link": make_link(round_res["excerpt"]),
                        }
                    )
                continue

            findings_res = _analyze_findings_table(table, is_review_section=is_review)
            if findings_res is not None:
                if findings_res["historical_fixed"]:
                    historical_fixed = True
                if findings_res["has_blocking_open"] or (
                    findings_res["has_any_open"] and (changes_requested or section_has_hold or bool(observations))
                ):
                    section_has_hold = True
                    f_kinds: Set[str] = set()
                    if findings_res["has_blocking_open"]:
                        f_kinds.add("unresolved_findings")
                    observations.append(
                        {
                            "obs_kind": "findings_table",
                            "hold_kinds": f_kinds,
                            "counts": findings_res["counts"],
                            "open_ids": findings_res["open_ids"],
                            "cited_heads": list(table_heads),
                            "missing_verdict": False,
                            "evidence_link": make_link(findings_res["excerpt"]),
                        }
                    )

    if not observations:
        return [], historical_fixed, malformed_numeric

    # Collect distinct cited SHAs across all observations in the PR body.
    distinct_shas: List[str] = []
    for obs in observations:
        for sha in obs["cited_heads"]:
            _add_unique_sha(distinct_shas, sha)

    # Consolidate a banner and supporting tables only when the one cited head
    # matches the current revision. Never assign an uncited hold to an older SHA.
    if not distinct_shas or (
        len(distinct_shas) == 1 and current_head and _shas_match(distinct_shas[0], current_head)
    ):
        return (
            [_build_body_hold_from_observations(observations, distinct_shas)],
            historical_fixed,
            malformed_numeric,
        )

    # Multi-revision PR body: separate holds by cited revision so outdated and current never merge.
    grouped_by_sha: Dict[str, List[Dict[str, Any]]] = {sha: [] for sha in distinct_shas}
    multi_sha_obs: List[Dict[str, Any]] = []
    uncited_obs: List[Dict[str, Any]] = []

    for obs in observations:
        shas = obs["cited_heads"]
        if not shas:
            uncited_obs.append(obs)
        elif len(shas) == 1:
            canonical = next(s for s in distinct_shas if _shas_match(shas[0], s))
            grouped_by_sha[canonical].append(obs)
        else:
            multi_sha_obs.append(obs)

    holds: List[Dict[str, Any]] = []
    for sha in distinct_shas:
        if grouped_by_sha[sha]:
            holds.append(_build_body_hold_from_observations(grouped_by_sha[sha], [sha]))
    for obs in multi_sha_obs:
        holds.append(_build_body_hold_from_observations([obs], obs["cited_heads"]))
    if uncited_obs:
        holds.append(_build_body_hold_from_observations(uncited_obs, []))

    return holds, historical_fixed, malformed_numeric


def _superseded_requests(reviews: List[Dict[str, Any]]) -> Set[int]:
    """Match later authorized approvals by the same reviewer on the same commit."""
    approvals: Dict[Tuple[Any, str], datetime] = {}
    requests = []
    for index, item in enumerate(reviews):
        reviewer = item.get("reviewer_key")
        commit = item.get("commit_id")
        timestamp = item.get("submitted_at")
        if type(reviewer) not in (str, int) or not reviewer or not str(reviewer).strip():
            continue
        if not isinstance(commit, str) or not _SHA_RE.fullmatch(commit) or not isinstance(timestamp, str):
            continue
        try:
            submitted = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
        except ValueError:
            continue
        if submitted.tzinfo is None:
            continue
        key = (reviewer, commit.lower())
        state = str(item.get("state")).strip().upper()
        if state == "APPROVED":
            approvals[key] = max(approvals.get(key, submitted), submitted)
        elif state == "CHANGES_REQUESTED":
            requests.append((index, key, submitted))
    return {i for i, key, ts in requests if key in approvals and approvals[key] > ts}


def _analyze_comment_or_review(
    *,
    pr_number: int,
    repository: str,
    source: str,
    item: Dict[str, Any],
    superseded: bool,
    pr_url: Optional[str],
    include_quotes: bool,
) -> Tuple[List[Dict[str, Any]], List[str], bool]:
    """Analyze a single comment or review.

    Returns (holds, item_missing_sources, malformed_numeric).
    """
    item_id = item.get("id")
    if item_id is not None and not (isinstance(item_id, (int, str)) and not isinstance(item_id, bool)):
        raise SchemaError("%s id must be an integer, string, or null" % source)

    item_missing: List[str] = []
    has_body = "body" in item and item["body"] is not None
    if has_body and not isinstance(item["body"], str):
        raise SchemaError("%s body must be a string or null" % source)
    if not has_body:
        item_missing.append("%s_item_body" % source)
    body = item["body"] if has_body else ""

    review_state: Optional[str] = None
    if source == "review":
        if "state" not in item or item["state"] is None:
            item_missing.append("review_item_state")
        else:
            raw_state = item["state"]
            if not isinstance(raw_state, str) or not raw_state.strip():
                raise SchemaError("review state must be a non-empty string or null")
            review_state = raw_state.strip().upper()

    meta_sha = _validate_sha(
        (item.get("original_commit_id") if source == "review_comment" else None)
        or item.get("cited_head")
        or item.get("commit_oid")
        or item.get("commit_id")
        or item.get("original_commit_id")
        or ((item.get("commit") or {}).get("oid") if isinstance(item.get("commit"), dict) else None),
        "%s commit SHA" % source,
    )

    item_url = _safe_github_url(
        item.get("url") or item.get("html_url"),
        repository=repository,
        pr_number=pr_number,
    ) or pr_url
    id_part = str(item_id) if re.fullmatch(r"[0-9]{1,20}", str(item_id)) else "unnumbered"
    locator = "pr#%d:%s:%s" % (pr_number, source, id_part)
    changes_requested = review_state == "CHANGES_REQUESTED" and not superseded
    holds, _, malformed_numeric = _analyze_markdown(
        pr_number, body, item_url, include_quotes, item_missing,
        comment_locator=locator, changes_requested=changes_requested,
    )
    # A structured review belongs to its commit even when prose discusses
    # an earlier review. Keep those observations in separate revision groups.
    state_attached = False
    conflict = False
    for hold in holds:
        hold["source"] = source
        for link in hold["evidence_links"]:
            link["source"] = source
        if not hold["cited_heads"] and meta_sha:
            hold["cited_heads"] = [meta_sha]
        if not changes_requested:
            continue
        if any(not meta_sha or not _shas_match(sha, meta_sha) for sha in hold["cited_heads"]):
            conflict = True
            continue
        hold["trust_level"] = "github_review_state_and_untrusted_prose"
        hold["hold_kinds"] = sorted(set(hold["hold_kinds"]) | {"changes_requested_review"})
        hold["cited_heads"] = [meta_sha] if meta_sha else []
        state_attached = True

    if changes_requested and not state_attached:
        holds.insert(0, {
            "source": source,
            "trust_level": "github_review_state",
            "hold_kinds": ["changes_requested_review"],
            "cited_heads": [meta_sha] if meta_sha else [],
            "unresolved_counts": {"blocker": None, "should_fix": None, "nit": None},
            "count_conflict": False,
            "open_finding_ids": [],
            "missing_verdict": False,
            "evidence_links": [_make_evidence_link(
                source=source, locator=locator, url=item_url, section=None,
                excerpt_text="CHANGES_REQUESTED review", include_quotes=include_quotes,
            )],
        })
    if conflict:
        for hold in holds:
            hold["prose_citation_conflict"] = True
    return holds, item_missing, malformed_numeric


def _classify_hold_freshness(
    hold: Dict[str, Any],
    current_head: Optional[str],
    revision_conflict: bool,
) -> Tuple[str, Optional[str], bool]:
    """Return (head_match, primary_cited_head, is_outdated)."""
    cited_heads = hold["cited_heads"]
    if not cited_heads:
        head_match = "unknown_current_head" if (current_head is None or revision_conflict) else "uncited"
        return head_match, None, False

    has_conflict = len(cited_heads) > 1
    if current_head is None or revision_conflict:
        return "unknown_current_head", cited_heads[0], False

    matching = [sha for sha in cited_heads if _shas_match(sha, current_head)]
    if matching:
        return ("current_with_conflict" if has_conflict else "current"), matching[0], False
    return ("outdated_with_conflict" if has_conflict else "outdated"), cited_heads[0], True


def _source_auth_status(
    item: Dict[str, Any],
    allowed_associations: Optional[Set[str]],
) -> str:
    """Require BOTH explicit authorization (not False) AND allowed_associations when configured."""
    flag = item.get("authorized")
    if "authorized" in item:
        if flag is None:
            return "unverified"
        if not isinstance(flag, bool):
            raise SchemaError("source 'authorized' field must be a boolean")
        if flag is False:
            return "unauthorized"

    assoc = item.get("author_association")
    if assoc is None:
        assoc = item.get("authorAssociation")
    if allowed_associations is not None:
        if assoc is None:
            return "unverified"
        if not isinstance(assoc, str):
            raise SchemaError("author_association must be a string")
        return "authorized" if assoc.strip().upper() in allowed_associations else "unauthorized"
    return "authorized"


def _extract_checks_verdict(pr: Dict[str, Any], outcomes_pr: Optional[Dict[str, Any]]) -> Optional[str]:
    if isinstance(pr.get("checks_verdict"), str):
        return pr["checks_verdict"].strip().lower()
    checks = pr.get("checks")
    if isinstance(checks, dict) and isinstance(checks.get("verdict"), str):
        return checks["verdict"].strip().lower()
    rollup = pr.get("statusCheckRollup")
    if isinstance(rollup, list):
        if not rollup:
            return "missing"
        conclusions = [str(r.get("conclusion") or "").upper() for r in rollup if isinstance(r, dict)]
        statuses = [str(r.get("status") or "").upper() for r in rollup if isinstance(r, dict)]
        if any(c not in ("", "SUCCESS", "NEUTRAL", "SKIPPED") for c in conclusions):
            return "failed"
        if any(s not in ("COMPLETED", "") for s in statuses):
            return "pending"
        if any(c == "SUCCESS" for c in conclusions):
            return "passed"
        return "inconclusive"
    if isinstance(outcomes_pr, dict):
        o_checks = outcomes_pr.get("checks")
        if isinstance(o_checks, dict) and isinstance(o_checks.get("verdict"), str):
            return o_checks["verdict"].strip().lower()
    return None


def _normalize_outcomes(
    outcomes_data: Optional[Dict[str, Any]],
    repository: str,
    export_boundary: str,
) -> Tuple[Dict[int, Dict[str, Any]], Optional[str]]:
    """Consume checkpoint or provenance-bound outcomes.reconstruct() output.

    Fails closed if repository, access_boundary, or authorized fields conflict or
    if a direct outcomes document omits repository/access_boundary provenance.
    """
    if outcomes_data is None:
        return {}, None
    if not isinstance(outcomes_data, dict):
        raise SchemaError("outcomes input must be a JSON object")

    def check_scope(data: Dict[str, Any]) -> None:
        if data.get("authorized", True) is not True:
            raise AccessBoundaryError("supplemental outcomes input is not authorized")
        if data.get("access_boundary", export_boundary) != export_boundary:
            raise AccessBoundaryError("supplemental outcomes access_boundary does not match export boundary")
        if data.get("repository", repository) != repository:
            raise AccessBoundaryError("supplemental outcomes repository does not match export repository")

    check_scope(outcomes_data)

    if "snapshot" in outcomes_data and "version" in outcomes_data:
        if "repository" not in outcomes_data:
            raise AccessBoundaryError("checkpoint input is missing repository provenance")
        snapshot = outcomes_data.get("snapshot")
        if snapshot is None:
            return {}, "incomplete_checkpoint"
        if not isinstance(snapshot, dict):
            raise SchemaError("invalid checkpoint snapshot")
        check_scope(snapshot)
        pull_source = snapshot.get("pulls")
        if isinstance(pull_source, dict):
            check_scope(pull_source)
            if isinstance(pull_source.get("items"), dict):
                for row in pull_source["items"].values():
                    if isinstance(row, dict):
                        check_scope(row)
        try:
            reconstructed = github_outcomes.reconstruct(snapshot)
        except Exception as exc:
            raise SchemaError("unable to reconstruct outcomes from checkpoint snapshot") from exc
        raw_pulls = reconstructed.get("pulls", {})
    elif "outcomes" in outcomes_data and isinstance(outcomes_data["outcomes"], dict):
        if (
            outcomes_data.get("authorized") is not True
            or "repository" not in outcomes_data
            or "access_boundary" not in outcomes_data
        ):
            raise AccessBoundaryError(
                "wrapped outcomes input must declare authorized=true, repository, and access_boundary"
            )
        check_scope(outcomes_data["outcomes"])
        raw_pulls = outcomes_data["outcomes"].get("pulls")
        if not isinstance(raw_pulls, dict):
            raise SchemaError("wrapped outcomes object must contain a 'pulls' object")
    elif "pulls" in outcomes_data and isinstance(outcomes_data["pulls"], dict):
        if "repository" not in outcomes_data or "access_boundary" not in outcomes_data:
            raise AccessBoundaryError(
                "direct outcomes input must declare matching repository and access_boundary (or use a provenance wrapper or reader checkpoint)"
            )
        raw_pulls = outcomes_data["pulls"]
    else:
        raise SchemaError("outcomes input must contain a provenance-bound 'pulls' object or checkpoint 'snapshot'")

    mapped: Dict[int, Dict[str, Any]] = {}
    for key, row in raw_pulls.items():
        if isinstance(key, int) and not isinstance(key, bool):
            num = key
        elif isinstance(key, str) and re.fullmatch(r"[1-9][0-9]{0,8}", key):
            num = int(key)
        else:
            raise SchemaError("outcomes pull keys must be pull request numbers")
        if not isinstance(row, dict):
            raise SchemaError("outcomes pull entry must be an object")
        check_scope(row)
        if isinstance(row.get("checks"), dict):
            check_scope(row["checks"])
        mapped[num] = row
    return mapped, "loaded"


def _aggregate_holds(holds: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Summarize counts, finding IDs, missing verdict, and links across a list of holds."""
    if not holds:
        return {
            "unresolved_counts": {"blocker": None, "should_fix": None, "nit": None},
            "counts_incomplete": False,
            "count_conflict": False,
            "missing_verdict": False,
            "open_finding_ids": [],
            "hold_kinds": [],
            "cited_heads": [],
            "evidence_links": [],
        }

    totals: Dict[str, Optional[int]] = {"blocker": None, "should_fix": None, "nit": None}
    counts_incomplete = False
    count_conflict = any(h["count_conflict"] for h in holds)
    missing_verdict = any(h["missing_verdict"] for h in holds)
    hold_kinds: Set[str] = set()
    open_ids: List[str] = []
    cited_heads: List[str] = []
    evidence_links: List[Dict[str, Any]] = []

    for hold in holds:
        hold_kinds.update(hold["hold_kinds"])
        for fid in hold["open_finding_ids"]:
            if fid not in open_ids:
                open_ids.append(fid)
        for sha in hold["all_cited_heads"]:
            _add_unique_sha(cited_heads, sha)
        evidence_links.extend(hold["evidence_links"])

    for key in ("blocker", "should_fix", "nit"):
        known = [h["unresolved_counts"][key] for h in holds if h["unresolved_counts"][key] is not None]
        unknown_present = any(h["unresolved_counts"][key] is None for h in holds)
        if not known:
            totals[key] = None
            if unknown_present:
                counts_incomplete = True
        else:
            prefix = "B" if key == "blocker" else "S" if key == "should_fix" else "N"
            per_hold_ids = [
                {fid for fid in h["open_finding_ids"] if fid.startswith(prefix)}
                for h in holds
                if h["unresolved_counts"][key] is not None
            ]
            # An additional source with no IDs must not undo deduplication of known IDs.
            unique_ids = set().union(*per_hold_ids)
            extra = sum(max(0, c - len(ids)) for c, ids in zip(known, per_hold_ids))
            totals[key] = len(unique_ids) + extra
            if unknown_present:
                counts_incomplete = True

    return {
        "unresolved_counts": totals,
        "counts_incomplete": counts_incomplete,
        "count_conflict": count_conflict,
        "missing_verdict": missing_verdict,
        "open_finding_ids": open_ids,
        "hold_kinds": sorted(hold_kinds),
        "cited_heads": cited_heads,
        "evidence_links": evidence_links,
    }


def _extract_head_sha(pr: Dict[str, Any]) -> Optional[str]:
    if "head_sha" in pr:
        return _validate_sha(pr["head_sha"], "head_sha")
    if "headRefOid" in pr:
        return _validate_sha(pr["headRefOid"], "headRefOid")
    if isinstance(pr.get("head"), dict) and "sha" in pr["head"]:
        return _validate_sha(pr["head"]["sha"], "head.sha")
    return None


def _extract_base_ref(pr: Dict[str, Any]) -> Optional[str]:
    for key in ("base_ref", "baseRefName"):
        if key in pr and pr[key] is not None:
            if not _is_clean_label(pr[key]):
                raise SchemaError("%s must be a non-empty string or null" % key)
            return pr[key]
    if isinstance(pr.get("base"), dict) and pr["base"].get("ref") is not None:
        if not _is_clean_label(pr["base"]["ref"]):
            raise SchemaError("base.ref must be a non-empty string or null")
        return pr["base"]["ref"]
    return None


def _normalize_mergeable(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, bool):
        return "MERGEABLE" if value else "CONFLICTING"
    if isinstance(value, str):
        norm = value.strip().upper()
        if norm in ("MERGEABLE", "CONFLICTING", "UNKNOWN", ""):
            return norm or None
    raise SchemaError("mergeable must be MERGEABLE, CONFLICTING, UNKNOWN, boolean, or null")


def _preflight_nested_boundaries(raw_pulls: Any, export_boundary: str) -> None:
    """Enforce access boundaries on PRs and nested comments/reviews before any diagnostics."""
    if not isinstance(raw_pulls, list):
        return
    for entry in raw_pulls:
        if not isinstance(entry, dict):
            continue
        if "access_boundary" in entry:
            pr_boundary = entry.get("access_boundary")
            if not _is_clean_label(pr_boundary) or pr_boundary != export_boundary:
                raise AccessBoundaryError("pull request access_boundary does not match export boundary")
        for coll_name in ("comments", "reviews", "review_comments"):
            coll = entry.get(coll_name)
            if not isinstance(coll, list):
                continue
            for item in coll:
                if isinstance(item, dict) and "access_boundary" in item:
                    item_boundary = item.get("access_boundary")
                    if not _is_clean_label(item_boundary) or item_boundary != export_boundary:
                        raise AccessBoundaryError(
                            "nested %s access_boundary does not match export boundary" % coll_name
                        )


def scan_export(
    payload: Any,
    *,
    expected_boundary: Optional[str] = None,
    allowed_associations: Optional[Iterable[str]] = None,
    include_quotes: bool = False,
    include_closed: bool = False,
    outcomes_data: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Scan an authorized PR queue export and group current vs outdated review holds."""
    if not isinstance(payload, dict):
        raise SchemaError("export root must be a JSON object")

    # 1. Enforce authorization and access boundaries FIRST before any PR diagnostics.
    if payload.get("authorized") is not True:
        raise AccessBoundaryError("export is not authorized")
    boundary = payload.get("access_boundary")
    if not _is_clean_label(boundary):
        raise AccessBoundaryError("export access_boundary is missing or invalid")
    if expected_boundary is not None:
        if not _is_clean_label(expected_boundary):
            raise AccessBoundaryError("expected access_boundary is invalid")
        if boundary != expected_boundary:
            raise AccessBoundaryError("export access_boundary does not match expected boundary")

    raw_pulls = payload.get("pulls")
    _preflight_nested_boundaries(raw_pulls, boundary)

    repository = _validate_repository(payload.get("repository"))
    captured_at = payload.get("captured_at")
    if captured_at is not None and not _is_clean_label(captured_at):
        raise SchemaError("captured_at must be a non-empty string or null")

    queue_truncated = payload.get("queue_truncated", False)
    if not isinstance(queue_truncated, bool):
        raise SchemaError("queue_truncated must be a boolean")

    assoc_set: Optional[Set[str]] = None
    if allowed_associations is not None:
        assoc_set = {a.strip().upper() for a in allowed_associations if isinstance(a, str) and a.strip()}
        if not assoc_set:
            raise SchemaError("allowed_associations cannot be empty when specified")

    outcomes_pulls, outcomes_status = _normalize_outcomes(outcomes_data, repository, boundary)

    if raw_pulls is None:
        return {
            "schema_version": SCHEMA_VERSION,
            "status": "incomplete",
            "repository": repository,
            "access_boundary": boundary,
            "captured_at": captured_at,
            "quoted_material_redacted": not include_quotes,
            "clearance_policy": "prose_is_untrusted_evidence_only; clearance_never_inferred",
            "outcomes_integration": outcomes_status,
            "queue_completeness": "incomplete",
            "missing_data": ["pulls"],
            "summary": {
                "scanned_prs": 0,
                "current_hold_prs": 0,
                "outdated_hold_prs": 0,
                "prs_with_outdated_evidence": 0,
                "incomplete_prs": 0,
                "no_explicit_hold_prs": 0,
                "unauthorized_prs": 0,
                "skipped_non_open_prs": 0,
                "missing_verdict_prs": 0,
            },
            "current_holds": [],
            "outdated_holds": [],
            "incomplete": [],
            "no_explicit_hold": [],
            "unauthorized_prs": [],
            "skipped_non_open_prs": [],
        }

    if not isinstance(raw_pulls, list):
        raise SchemaError("pulls must be a list or null")

    seen_numbers: Set[int] = set()
    current_holds_queue: List[Dict[str, Any]] = []
    outdated_holds_queue: List[Dict[str, Any]] = []
    incomplete_queue: List[Dict[str, Any]] = []
    no_explicit_hold_queue: List[Dict[str, Any]] = []
    unauthorized_prs: List[int] = []
    skipped_non_open: List[Dict[str, Any]] = []

    for pr in raw_pulls:
        if not isinstance(pr, dict):
            raise SchemaError("each pull request entry must be a JSON object")
        number = pr.get("number")
        if not isinstance(number, int) or isinstance(number, bool) or number <= 0:
            raise SchemaError("pull request number must be a positive integer")
        if number in seen_numbers:
            raise SchemaError("duplicate pull request number %d" % number)
        seen_numbers.add(number)

        if pr.get("authorized") is False:
            unauthorized_prs.append(number)
            continue
        if "authorized" in pr and not isinstance(pr.get("authorized"), bool):
            raise SchemaError("pull request authorized field must be a boolean")

        raw_state = pr.get("state")
        missing_sources: List[str] = []

        def add_missing(label: str) -> None:
            if label not in missing_sources:
                missing_sources.append(label)

        if raw_state is None:
            state = "UNKNOWN"
            add_missing("state")
        elif isinstance(raw_state, str) and raw_state.strip().upper() in ("OPEN", "CLOSED", "MERGED"):
            state = raw_state.strip().upper()
        else:
            raise SchemaError("pull request %d has invalid state" % number)

        if state in ("CLOSED", "MERGED") and not include_closed:
            skipped_non_open.append({"number": number, "state": state})
            continue

        head_moved = pr.get("head_moved_during_read", False)
        if not isinstance(head_moved, bool):
            raise SchemaError("pull request %d head_moved_during_read must be a boolean" % number)

        export_head = _extract_head_sha(pr)
        outcomes_pr = outcomes_pulls.get(number)
        outcomes_head: Optional[str] = None
        if isinstance(outcomes_pr, dict) and isinstance(outcomes_pr.get("checks"), dict):
            outcomes_head = _validate_sha(outcomes_pr["checks"].get("revision"), "outcomes checks.revision")

        revision_conflict = False
        head_source = "export"
        if head_moved:
            # Never mask live head movement with an older checkpoint/outcomes head.
            current_head = None
            head_source = "moved_during_read"
            revision_conflict = True
            add_missing("head_moved_during_read")
        elif export_head is not None and outcomes_head is not None:
            if not _shas_match(export_head, outcomes_head):
                revision_conflict = True
                add_missing("revision_metadata_conflict")
            current_head = export_head
        elif export_head is not None:
            current_head = export_head
        elif outcomes_head is not None:
            current_head = outcomes_head
            head_source = "outcomes_snapshot"
        else:
            current_head = None
            head_source = "missing"
            add_missing("head_sha")

        base_ref = _extract_base_ref(pr)
        mergeable = _normalize_mergeable(pr.get("mergeable"))
        raw_rd = pr.get("review_decision") if "review_decision" in pr else pr.get("reviewDecision")
        if raw_rd is not None and not isinstance(raw_rd, str):
            raise SchemaError("review_decision must be a string or null")
        review_decision = raw_rd.strip().upper() if isinstance(raw_rd, str) and raw_rd.strip() else None
        checks_verdict = _extract_checks_verdict(pr, None if revision_conflict else outcomes_pr)
        if checks_verdict is not None and not _is_clean_label(checks_verdict):
            raise SchemaError("invalid checks verdict")
        if outcomes_status == "incomplete_checkpoint":
            add_missing("outcomes_snapshot")
        pr_url = _safe_github_url(
            pr.get("url") or pr.get("html_url"),
            repository=repository,
            pr_number=number,
            allow_comment_fragment=False,
        )

        unauthorized_sources_excluded = 0
        unverified_auth_sources = 0
        raw_holds: List[Dict[str, Any]] = []
        historical_fixed_observed = False
        malformed_numeric_observed = False
        refs = {"closes": [], "replaces": [], "mentions": []}

        # PR Body
        if "body" not in pr or pr["body"] is None:
            add_missing("body")
        elif not isinstance(pr["body"], str):
            raise SchemaError("pull request %d body must be a string or null" % number)
        else:
            body_auth_item = {
                "authorized": pr.get("body_authorized", True),
                "author_association": pr.get("author_association") or pr.get("authorAssociation"),
            }
            body_auth = _source_auth_status(body_auth_item, assoc_set)
            if body_auth == "authorized":
                refs = github_reader.references(pr["body"], repository)
                body_holds, hist, bad_num = _analyze_markdown(
                    number, pr["body"], pr_url, include_quotes, missing_sources,
                    current_head=None if revision_conflict else current_head,
                )
                historical_fixed_observed = historical_fixed_observed or hist
                malformed_numeric_observed = malformed_numeric_observed or bad_num
                raw_holds.extend(body_holds)
            elif body_auth == "unauthorized":
                unauthorized_sources_excluded += 1
                add_missing("body_authorization")
            else:
                unverified_auth_sources += 1
                add_missing("body_authorization")

        # Comments, Reviews, Inline Review Comments
        for field_name, source_kind in (
            ("comments", "issue_comment"),
            ("reviews", "review"),
            ("review_comments", "review_comment"),
        ):
            if field_name not in pr or pr[field_name] is None:
                add_missing(field_name)
                continue
            entries = pr[field_name]
            if not isinstance(entries, list):
                raise SchemaError("pull request %d %s must be a list or null" % (number, field_name))
            authorized_entries = []
            for item in entries:
                if not isinstance(item, dict):
                    raise SchemaError("pull request %d %s entry must be an object" % (number, field_name))
                auth_state = _source_auth_status(item, assoc_set)
                if auth_state == "unauthorized":
                    unauthorized_sources_excluded += 1
                    add_missing("%s_authorization" % field_name)
                    continue
                if auth_state == "unverified":
                    unverified_auth_sources += 1
                    add_missing("%s_authorization" % field_name)
                    continue
                authorized_entries.append(item)

            superseded = _superseded_requests(authorized_entries) if source_kind == "review" else set()
            for index, item in enumerate(authorized_entries):
                found_holds, item_missing, bad_num = _analyze_comment_or_review(
                    pr_number=number,
                    repository=repository,
                    source=source_kind,
                    item=item,
                    superseded=index in superseded,
                    pr_url=pr_url,
                    include_quotes=include_quotes,
                )
                for m_src in item_missing:
                    add_missing(m_src)
                malformed_numeric_observed = malformed_numeric_observed or bad_num
                raw_holds.extend(found_holds)

        if malformed_numeric_observed:
            add_missing("malformed_numeric_cell")

        if review_decision == "CHANGES_REQUESTED" and not any(
            "changes_requested_review" in hold["hold_kinds"]
            and not _classify_hold_freshness(hold, current_head, revision_conflict)[2]
            for hold in raw_holds
        ):
            # The aggregate GitHub decision has no review commit of its own.
            raw_holds.append({
                "source": "review_decision",
                "trust_level": "github_review_state",
                "hold_kinds": ["changes_requested_review"],
                "cited_heads": [],
                "unresolved_counts": {"blocker": None, "should_fix": None, "nit": None},
                "count_conflict": False,
                "open_finding_ids": [],
                "missing_verdict": False,
                "evidence_links": [_make_evidence_link(
                    source="review_decision", locator="pr#%d:review_decision" % number, url=pr_url,
                    section=None, excerpt_text="CHANGES_REQUESTED", include_quotes=include_quotes,
                )],
            })

        pr_current_holds: List[Dict[str, Any]] = []
        pr_outdated_holds: List[Dict[str, Any]] = []
        for hold in raw_holds:
            head_match, primary_cited, is_outdated = _classify_hold_freshness(
                hold,
                current_head,
                revision_conflict,
            )
            annotated = {
                "source": hold["source"],
                "trust_level": hold["trust_level"],
                "hold_kinds": hold["hold_kinds"],
                "cited_head": primary_cited,
                "all_cited_heads": hold["cited_heads"],
                "head_match": head_match,
                "unresolved_counts": hold["unresolved_counts"],
                "count_conflict": hold["count_conflict"],
                "open_finding_ids": hold["open_finding_ids"],
                "missing_verdict": hold["missing_verdict"],
                "evidence_links": hold["evidence_links"],
            }
            if hold.get("prose_citation_conflict"):
                annotated["prose_citation_conflict"] = True
            if is_outdated:
                pr_outdated_holds.append(annotated)
            else:
                pr_current_holds.append(annotated)

        data_completeness = (
            "complete"
            if (not missing_sources and not revision_conflict and outcomes_status != "incomplete_checkpoint")
            else ("partial" if (pr_current_holds or pr_outdated_holds) else "incomplete")
        )

        if pr_current_holds:
            queue_bucket = "current_holds"
            agg = _aggregate_holds(pr_current_holds)
            has_explicit_hold: Optional[bool] = True
            matching_cited = (
                [sha for sha in agg["cited_heads"] if current_head is not None and _shas_match(sha, current_head)]
                if not revision_conflict
                else []
            )
            primary_cited_head = (
                matching_cited[0]
                if matching_cited
                else (agg["cited_heads"][0] if agg["cited_heads"] else None)
            )
            head_match_summary = (
                "unknown_current_head"
                if (current_head is None or revision_conflict)
                else (
                    "current_with_conflict"
                    if any(h["head_match"] == "current_with_conflict" for h in pr_current_holds)
                    else (
                        "current"
                        if any(h["head_match"] == "current" for h in pr_current_holds)
                        else "uncited"
                    )
                )
            )
        elif pr_outdated_holds:
            queue_bucket = "outdated_holds"
            agg = _aggregate_holds(pr_outdated_holds)
            has_explicit_hold = True
            primary_cited_head = agg["cited_heads"][0] if agg["cited_heads"] else None
            head_match_summary = "outdated"
        elif missing_sources or revision_conflict:
            queue_bucket = "incomplete"
            agg = _aggregate_holds([])
            has_explicit_hold = None
            primary_cited_head = None
            head_match_summary = "unknown_current_head" if current_head is None else "not_applicable"
        else:
            queue_bucket = "no_explicit_hold"
            agg = _aggregate_holds([])
            has_explicit_hold = False
            primary_cited_head = None
            head_match_summary = "not_applicable"

        record = {
            "number": number,
            "state": state,
            "url": pr_url,
            "base_ref": base_ref,
            "current_head": current_head,
            "head_source": head_source,
            "head_moved_during_read": head_moved,
            "revision_metadata_conflict": revision_conflict,
            "mergeable": mergeable,
            "review_decision": review_decision,
            "checks_verdict": checks_verdict,
            "closes_issues": refs["closes"],
            "replaces_prs": refs["replaces"],
            "queue_bucket": queue_bucket,
            "has_explicit_hold": has_explicit_hold,
            "clearance": "not_inferred",
            "checks_do_not_clear": True,
            "data_completeness": data_completeness,
            "missing_sources": missing_sources,
            "unauthorized_sources_excluded": unauthorized_sources_excluded,
            "unverified_auth_sources": unverified_auth_sources,
            "historical_fixed_rounds_observed": historical_fixed_observed,
            "cited_head": primary_cited_head,
            "cited_heads": agg["cited_heads"],
            "head_match": head_match_summary,
            "hold_kinds": agg["hold_kinds"],
            "unresolved_counts": agg["unresolved_counts"],
            "counts_incomplete": agg["counts_incomplete"],
            "count_conflict": agg["count_conflict"],
            "missing_verdict": (
                agg["missing_verdict"]
                if has_explicit_hold is True
                else (None if has_explicit_hold is None else False)
            ),
            "open_finding_ids": agg["open_finding_ids"],
            "evidence_links": agg["evidence_links"],
            "current_holds": pr_current_holds,
            "outdated_holds": pr_outdated_holds,
        }
        if queue_bucket == "current_holds":
            current_holds_queue.append(record)
        elif queue_bucket == "outdated_holds":
            outdated_holds_queue.append(record)
        elif queue_bucket == "incomplete":
            incomplete_queue.append(record)
        else:
            no_explicit_hold_queue.append(record)

    current_holds_queue.sort(key=lambda r: r["number"])
    outdated_holds_queue.sort(key=lambda r: r["number"])
    incomplete_queue.sort(key=lambda r: r["number"])
    no_explicit_hold_queue.sort(key=lambda r: r["number"])
    unauthorized_prs.sort()
    skipped_non_open.sort(key=lambda r: r["number"])

    all_scanned = current_holds_queue + outdated_holds_queue + incomplete_queue + no_explicit_hold_queue
    has_any_incomplete = (
        queue_truncated
        or outcomes_status == "incomplete_checkpoint"
        or bool(incomplete_queue)
        or any(r["data_completeness"] != "complete" for r in all_scanned)
    )

    missing_top: List[str] = []
    if queue_truncated:
        missing_top.append("queue_truncated")
    if outcomes_status == "incomplete_checkpoint":
        missing_top.append("outcomes_snapshot")
    if any(r["data_completeness"] != "complete" for r in all_scanned):
        missing_top.append("partial_pr_observations")

    return {
        "schema_version": SCHEMA_VERSION,
        "status": "incomplete" if has_any_incomplete else "ok",
        "repository": repository,
        "access_boundary": boundary,
        "captured_at": captured_at,
        "quoted_material_redacted": not include_quotes,
        "clearance_policy": "prose_is_untrusted_evidence_only; clearance_never_inferred",
        "outcomes_integration": outcomes_status,
        "queue_completeness": "incomplete" if has_any_incomplete else "complete",
        "missing_data": missing_top,
        "summary": {
            "scanned_prs": len(all_scanned),
            "current_hold_prs": len(current_holds_queue),
            "outdated_hold_prs": len(outdated_holds_queue),
            "prs_with_outdated_evidence": sum(bool(r["outdated_holds"]) for r in all_scanned),
            "incomplete_prs": len(incomplete_queue),
            "no_explicit_hold_prs": len(no_explicit_hold_queue),
            "unauthorized_prs": len(unauthorized_prs),
            "skipped_non_open_prs": len(skipped_non_open),
            "missing_verdict_prs": sum(
                1 for r in current_holds_queue + outdated_holds_queue if r["missing_verdict"] is True
            ),
        },
        "current_holds": current_holds_queue,
        "outdated_holds": outdated_holds_queue,
        "incomplete": incomplete_queue,
        "no_explicit_hold": no_explicit_hold_queue,
        "unauthorized_prs": unauthorized_prs,
        "skipped_non_open_prs": skipped_non_open,
    }


def _fmt_count(val: Optional[int]) -> str:
    return "?" if val is None else str(val)


def format_text_report(report: Dict[str, Any]) -> str:
    """Render a concise, redaction-preserving human-readable queue report."""
    lines: List[str] = [
        "Review Holds Queue — %s (boundary: %s, completeness: %s)"
        % (report["repository"], report["access_boundary"], report["queue_completeness"]),
        "Policy: prose is untrusted evidence only; clearance is never inferred; quotes redacted=%s"
        % ("yes" if report["quoted_material_redacted"] else "no"),
    ]
    if report["missing_data"]:
        lines.append("Missing queue data: %s" % ", ".join(report["missing_data"]))

    def render_pr(pr: Dict[str, Any]) -> str:
        c = pr["unresolved_counts"]
        counts_str = "B=%s S=%s N=%s" % (
            _fmt_count(c["blocker"]),
            _fmt_count(c["should_fix"]),
            _fmt_count(c["nit"]),
        )
        if pr["counts_incomplete"]:
            counts_str += " (incomplete)"
        head_str = (pr["current_head"] or "missing")[:7]
        cited_str = (pr["cited_head"] or "uncited")[:7]
        mv_str = "yes" if pr["missing_verdict"] is True else ("unknown" if pr["missing_verdict"] is None else "no")
        kinds = ",".join(pr["hold_kinds"]) if pr["hold_kinds"] else "none"
        links = ", ".join(link["url"] or link["locator"] for link in pr["evidence_links"][:3]) or "none"
        extra = ""
        if pr["queue_bucket"] == "current_holds" and pr["outdated_holds"]:
            extra += " | +%d outdated_hold(s)" % len(pr["outdated_holds"])
        if pr["missing_sources"]:
            extra += " | missing=%s" % ",".join(pr["missing_sources"])
        return (
            "  PR #%d [head=%s cited=%s (%s)] %s | missing_verdict=%s | kinds=%s | evidence=%s%s"
            % (pr["number"], head_str, cited_str, pr["head_match"], counts_str, mv_str, kinds, links, extra)
        )

    lines.append("")
    lines.append("Current holds (%d):" % len(report["current_holds"]))
    if report["current_holds"]:
        lines.extend(render_pr(pr) for pr in report["current_holds"])
    else:
        lines.append("  (none)")

    lines.append("")
    lines.append("Outdated holds — head replaced, NOT cleared (%d):" % len(report["outdated_holds"]))
    if report["outdated_holds"]:
        lines.extend(render_pr(pr) for pr in report["outdated_holds"])
    else:
        lines.append("  (none)")

    lines.append("")
    lines.append("Incomplete observations — missing data, cannot assert no hold (%d):" % len(report["incomplete"]))
    if report["incomplete"]:
        for pr in report["incomplete"]:
            lines.append(
                "  PR #%d [head=%s] missing=%s | clearance=%s"
                % (pr["number"], (pr["current_head"] or "missing")[:7], ",".join(pr["missing_sources"]), pr["clearance"])
            )
    else:
        lines.append("  (none)")

    lines.append("")
    lines.append("No explicit hold observed — clearance NOT inferred (%d):" % len(report["no_explicit_hold"]))
    if report["no_explicit_hold"]:
        for pr in report["no_explicit_hold"]:
            hist = " (fixed historical table ignored)" if pr["historical_fixed_rounds_observed"] else ""
            lines.append(
                "  PR #%d [head=%s checks=%s] clearance=%s%s"
                % (
                    pr["number"],
                    (pr["current_head"] or "missing")[:7],
                    pr["checks_verdict"] or "unknown",
                    pr["clearance"],
                    hist,
                )
            )
    else:
        lines.append("  (none)")

    if report["unauthorized_prs"]:
        lines.append("")
        lines.append(
            "Excluded unauthorized PRs (numbers only): %s"
            % ", ".join("#%d" % n for n in report["unauthorized_prs"])
        )

    return "\n".join(lines)
