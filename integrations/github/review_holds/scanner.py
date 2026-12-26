"""Offline scanner for explicit review holds across a pull request queue.

Treats PR bodies, review summaries, and comments as untrusted prose evidence only.
Never infers clearance from clean checks, mergeability, or absence of comments,
never mutates GitHub state, and redacts quoted prose by default.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple
from urllib.parse import urlsplit

from integrations.github import outcomes as github_outcomes
from integrations.github import reader as github_reader

SCHEMA_VERSION = 1

_REPO_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")
_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
_GITHUB_URL_PREFIX = "https://github.com/"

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

_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)
_HEADING_RE = re.compile(r"^(#{1,6})[ \t]+(.+?)[ \t#]*$")
_TABLE_SEP_CELL_RE = re.compile(r"^:?-{3,}:?$")

_REVIEW_HEADING_RE = re.compile(
    r"\b(?:(?:codex|claude|gemini|independent|peer|automated|final[- ]round)\s+review"
    r"|review\s+(?:status|holds?|summary|findings|rounds?)"
    r"|open\b.*\bfindings?"
    r"|unresolved\b.*\bfindings?"
    r"|adjudication"
    r"|merge\s+hold)\b",
    re.I,
)

# Explicit hold signals in untrusted prose.
_NOT_READY_RE = re.compile(
    r"(?<!no )(?<!not )\b(?:"
    r"not\s+ready\s+to\s+merge"
    r"|do\s+not\s+merge"
    r"|don['’]t\s+merge"
    r"|cannot\s+merge"
    r"|must\s+not\s+merge"
    r"|stopped\s+here\s+without\s+merging"
    r"|blocked\s+from\s+merging"
    r"|merge\s+hold"
    r"|review\s+hold"
    r"|explicit\s+hold"
    r"|hold\s+merge"
    r")\b",
    re.I,
)
_NEGATED_HOLD_RE = re.compile(
    r"\b(?:no|zero|without|not\s+on)\s+(?:merge\s+hold|review\s+hold|explicit\s+hold|holds?)\b",
    re.I,
)

_REVIEW_LIMIT_RE = re.compile(
    r"\b(?:"
    r"review\s+(?:cap|limit)\s+(?:has\s+been\s+|was\s+)?reached"
    r"|reached\s+the\s+(?:\d+-round\s+)?(?:review\s+)?(?:cap|limit)"
    r"|(?:fifth|final|\d+(?:st|nd|rd|th))\s+and\s+last(?:\s+allowed)?\s+review\s+round"
    r"|last\s+allowed(?:\s+review)?\s+round"
    r"|5-round\s+(?:escalation\s+policy|limit|cap)"
    r"|maximum\s+review\s+rounds?\s+reached"
    r"|hit\s+the\s+review\s+(?:cap|limit)"
    r")\b",
    re.I,
)

_ADJUDICATION_RE = re.compile(
    r"\b(?:"
    r"await(?:s|ing)?\s+(?:(?:one|an|single-pass|independent)\s+){0,3}adjudication"
    r"|(?:for|needs?|requires?)\s+(?:(?:one|an|single-pass|independent)\s+){1,3}adjudication"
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
    r"\b(?:"
    r"returned\s+\*{0,2}clean\*{0,2}"
    r"|was\s+\*{0,2}clean\*{0,2}"
    r"|final\s+(?:review|round)\s+(?:was\s+|returned\s+)?\*{0,2}clean\*{0,2}"
    r"|round\s+\d+\s+(?:was\s+|returned\s+)?\*{0,2}clean\*{0,2}"
    r")\b",
    re.I,
)

_PROSE_UNRESOLVED_STRONG_PATTERNS = (
    re.compile(
        r"\bleft\s+" + _NUM_TOKEN + r"\s+(?:blocking|blockers?|should[- ]fix(?:es|\s+findings?)?)\b",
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
        r"\b(?:with\s+)?" + _NUM_TOKEN + r"\s+(?:blockers?|should[- ]fix(?:es|\s+findings?)?)"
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
    r"^\s*(?:>\s*)?(?:\*{1,2}|\[)?(?P<sev>blocker|should[- ]fix)(?:\*{1,2}|\])?\s*[:\-—]",
    re.I | re.M,
)

_NEGATED_UNRESOLVED_RE = re.compile(
    r"\b(?:"
    r"(?:no|zero|0|without)\s+(?:open\s+|unresolved\s+)?(?:blockers?|should[- ]fix(?:es|\s+findings?)?|findings?)"
    r"|nothing\s+is\s+unresolved"
    r"|not\s+a\s+blocker"
    r"|none\s+of\s+the\s+findings\s+(?:are|remain)\s+open"
    r"|all\s+(?:earlier\s+|prior\s+)?findings\s+(?:were|are|have\s+been)\s+(?:fixed|resolved|addressed|closed)"
    r")\b",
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

# Cited head SHA extraction in hold contexts (excludes base-branch mentions like "main at <sha>").
_BASE_SHA_CONTEXT_RE = re.compile(
    r"`?(?:main|master|default\s+branch|base(?:\s+branch)?|origin/[A-Za-z0-9._-]+|trial\s+merge\s+with\s+\S+)`?\s+"
    r"(?:at|on|is|was|commit|rev(?:ision)?)\s+`?([0-9a-fA-F]{7,40})`?\b",
    re.I,
)
_HOLD_SHA_PATTERNS = (
    re.compile(
        r"\b(?:open|unresolved|remaining|held|hold|adjudication|findings?|review|round\s+\d+)"
        r"[^.\n]{0,80}?\bat\s+(?:commit\s+|revision\s+|head\s+|sha\s+)?`?([0-9a-fA-F]{7,40})`?\b",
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
    r"\b(?:open|unresolved|pending|await(?:s|ing)?\s+adjudication|upheld|reopened|not\s+fixed|unfixed|blocked|hold|held|review\s+cap|limit\s+reached|see\s+below)\b",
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
            raise SchemaError("duplicate JSON key %r" % key)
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
        raw = Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        raise SchemaError("unable to read JSON input file") from exc
    return load_json_strict(raw)


def _is_clean_label(value: Any) -> bool:
    return (
        isinstance(value, str)
        and bool(value)
        and value == value.strip()
        and "\x00" not in value
        and "\n" not in value
        and "\r" not in value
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


def _safe_github_url(url: Any) -> Optional[str]:
    if not isinstance(url, str):
        return None
    cleaned = url.strip()
    if not cleaned or any(ch in cleaned for ch in ("\r", "\n", "\x00", " ")):
        return None
    parts = urlsplit(cleaned)
    if parts.scheme != "https" or parts.netloc.lower() != "github.com":
        return None
    if not parts.path or parts.path == "/":
        return None
    return cleaned


def _slugify_heading(title: str) -> str:
    """Produce a GitHub-compatible Markdown heading anchor slug."""
    plain = re.sub(r"[`*_~]", "", title).strip().lower()
    plain = re.sub(r"[^a-z0-9 _-]", "", plain)
    return plain.replace(" ", "-")


def _strip_fenced_and_comments(text: str) -> str:
    """Replace HTML comments and fenced code blocks with blank lines."""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    normalized = _HTML_COMMENT_RE.sub(lambda m: "\n" * m.group(0).count("\n"), normalized)
    out: List[str] = []
    in_fence = False
    fence_char = ""
    fence_len = 0
    for line in normalized.split("\n"):
        if not in_fence:
            match = re.match(r"^[ \t>]*(?:(?:[-*+]|[0-9]{1,9}[.)])[ \t]+)?(`{3,}|~{3,})", line)
            if match:
                fence = match.group(1)
                # Ensure backtick info string does not contain backticks (inline code, not fence).
                rest = line[match.end():]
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
    return "\n".join(out)


def _split_sections(cleaned_text: str) -> List[Dict[str, Any]]:
    sections: List[Dict[str, Any]] = [
        {"title": "", "slug": "body", "level": 0, "lines": [], "is_review": False}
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


def _parse_int_cell(cell: str) -> Optional[int]:
    plain = _clean_md_inline(cell).lower()
    if not plain or plain in ("-", "—", "–", "?", "n/a", "na", "unknown", "none", "tbd"):
        return None
    match = re.match(r"^(\d+)(?:\b|$)", plain)
    if match:
        return int(match.group(1))
    return None


def _parse_number_word(token: str) -> Optional[int]:
    low = token.lower().strip()
    if low.isdigit():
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
            # Guard against 7+ letter pure-alpha English words when unbackticked in parens.
            if sha.isalpha() and len(sha) < 40 and ("`" + sha + "`") not in text.lower():
                continue
            if not any(_shas_match(sha, existing) for existing in found):
                found.append(sha)
            else:
                # Keep the longer representation when prefix-matching.
                for i, existing in enumerate(found):
                    if _shas_match(sha, existing) and len(sha) > len(existing):
                        found[i] = sha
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


def _scrub_excerpt(text: str, *, include_quotes: bool) -> Tuple[Optional[str], bool]:
    if not include_quotes:
        return None, True
    collapsed = " ".join(text.replace("\x00", "").split())
    for pat in _SECRET_PATTERNS:
        collapsed = pat.sub("[REDACTED_SECRET]", collapsed)
    if len(collapsed) > 160:
        collapsed = collapsed[:157].rstrip() + "..."
    return collapsed, False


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


def _analyze_round_table(
    table: Dict[str, Any],
    section_has_later_clean: bool,
) -> Optional[Dict[str, Any]]:
    headers = [_clean_md_inline(h).lower() for h in table["headers"]]
    round_idx = next((i for i, h in enumerate(headers) if "round" in h or "attempt" in h), None)
    blocker_idx = next((i for i, h in enumerate(headers) if "blocker" in h), None)
    should_idx = next(
        (i for i, h in enumerate(headers) if "should" in h and "fix" in h),
        None,
    )
    nit_idx = next((i for i, h in enumerate(headers) if "nit" in h), None)
    if round_idx is None or (blocker_idx is None and should_idx is None):
        return None
    notes_idx = next(
        (
            i
            for i, h in enumerate(headers)
            if any(w in h for w in ("fix", "status", "outcome", "note", "summary", "result", "disposition"))
            and i not in (round_idx, blocker_idx, should_idx, nit_idx)
        ),
        None,
    )
    if not table["rows"]:
        return None

    parsed_rows: List[Dict[str, Any]] = []
    for pos, row in enumerate(table["rows"]):
        rnum = _parse_int_cell(row[round_idx])
        parsed_rows.append(
            {
                "order": pos,
                "round": rnum if rnum is not None else pos + 1,
                "blocker": _parse_int_cell(row[blocker_idx]) if blocker_idx is not None else None,
                "should_fix": _parse_int_cell(row[should_idx]) if should_idx is not None else None,
                "nit": _parse_int_cell(row[nit_idx]) if nit_idx is not None else None,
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
        # Final row has nonzero blockers/should-fix. If its notes describe fixes AND a later
        # clean round is explicitly reported in prose, treat it as historical fixed.
        if notes_clean_or_fixed and section_has_later_clean:
            historical_fixed = True
        elif not notes_clean_or_fixed:
            is_hold = True
            hold_kinds.add("unresolved_findings")
        else:
            # Notes claim fixed without a clean follow-up round — not an explicit open hold,
            # but note historical fixed rounds (never inferred as clearance!).
            historical_fixed = True
    elif notes_clean_or_fixed:
        # 0 blockers, 0 should-fix, clean final round.
        pass

    return {
        "is_hold": is_hold,
        "hold_kinds": hold_kinds,
        "missing_verdict": has_missing_verdict,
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
        if "blocker" in sev_plain:
            sev = "blocker"
        elif "should" in sev_plain and "fix" in sev_plain:
            sev = "should_fix"
        elif "nit" in sev_plain:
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
    finding_idx = next(
        (i for i, h in enumerate(headers) if any(w in h for w in ("finding", "id", "item"))),
        None,
    )
    severity_idx = next(
        (i for i, h in enumerate(headers) if "severity" in h or "level" in h),
        None,
    )
    status_idx = next(
        (
            i
            for i, h in enumerate(headers)
            if any(w in h for w in ("status", "resolution", "disposition", "state"))
        ),
        None,
    )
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

    if _NOT_READY_RE.search(paragraph) and not _NEGATED_HOLD_RE.search(paragraph):
        kinds.add("explicit_not_ready")

    if _REVIEW_LIMIT_RE.search(paragraph):
        kinds.add("review_limit_reached")

    if _ADJUDICATION_RE.search(paragraph):
        kinds.add("awaiting_adjudication")

    if is_review_context and _MISSING_VERDICT_RE.search(paragraph):
        # Do not mistake an earlier interrupted attempt followed by a clean round for a current hold.
        is_earlier_only = (
            bool(_EARLIER_ATTEMPT_RE.search(paragraph))
            and has_later_clean_round
            and "review_limit_reached" not in kinds
            and "awaiting_adjudication" not in kinds
            and "explicit_not_ready" not in kinds
        )
        if not is_earlier_only:
            kinds.add("missing_verdict")

    unresolved_patterns = (
        _PROSE_UNRESOLVED_REVIEW_PATTERNS if is_review_context else _PROSE_UNRESOLVED_STRONG_PATTERNS
    )

    # Check unresolved-finding prose per sentence so a negated sentence doesn't mask an open one.
    sentences = re.split(r"(?<=[.!?])\s+|\n+", paragraph)
    prose_unresolved = False
    for sentence in sentences:
        if not sentence.strip():
            continue
        if _NEGATED_UNRESOLVED_RE.search(sentence):
            continue
        if any(pat.search(sentence) for pat in unresolved_patterns):
            prose_unresolved = True
            sent_counts = _extract_prose_counts(sentence)
            for key in counts:
                if sent_counts[key] is not None:
                    counts[key] = sent_counts[key] if counts[key] is None else max(counts[key], sent_counts[key])
            for sha in _extract_cited_heads_from_text(sentence):
                if not any(_shas_match(sha, existing) for existing in cited_heads):
                    cited_heads.append(sha)
        elif allow_inline_tags and _INLINE_SEVERITY_TAG_RE.search(sentence):
            if not _RESOLVED_STATUS_RE.search(sentence[:30]):
                prose_unresolved = True
                m = _INLINE_SEVERITY_TAG_RE.search(sentence)
                if m:
                    sev_key = "blocker" if "blocker" in m.group("sev").lower() else "should_fix"
                    counts[sev_key] = (counts[sev_key] or 0) + 1
                for sha in _extract_cited_heads_from_text(sentence):
                    if not any(_shas_match(sha, existing) for existing in cited_heads):
                        cited_heads.append(sha)

    if prose_unresolved:
        kinds.add("unresolved_findings")

    if kinds:
        # Extract counts from hold-bearing sentences (excluding purely historical fixed sentences).
        for sentence in sentences:
            if not sentence.strip() or _NEGATED_UNRESOLVED_RE.search(sentence):
                continue
            if re.search(r"\b(?:all\s+\d+\s+findings\s+in\s+rounds?|rounds?\s+1\s*(?:to|[-–])\s*[1-4])\b", sentence, re.I):
                continue
            if (
                _NOT_READY_RE.search(sentence)
                or _REVIEW_LIMIT_RE.search(sentence)
                or _ADJUDICATION_RE.search(sentence)
                or any(pat.search(sentence) for pat in unresolved_patterns)
            ):
                sent_counts = _extract_prose_counts(sentence)
                for key in counts:
                    if sent_counts[key] is not None and counts[key] is None:
                        counts[key] = sent_counts[key]
                for sha in _extract_cited_heads_from_text(sentence):
                    if not any(_shas_match(sha, existing) for existing in cited_heads):
                        cited_heads.append(sha)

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


def _analyze_pr_body(
    pr_number: int,
    body: str,
    pr_url: Optional[str],
    include_quotes: bool,
) -> Tuple[Optional[Dict[str, Any]], bool]:
    cleaned = _strip_fenced_and_comments(body)
    sections = _split_sections(cleaned)

    hold_kinds: Set[str] = set()
    count_candidates: List[Dict[str, Optional[int]]] = []
    open_finding_ids: List[str] = []
    cited_heads: List[str] = []
    evidence_links: List[Dict[str, Any]] = []
    historical_fixed = False
    missing_verdict = False

    def add_sha(sha: str) -> None:
        for i, existing in enumerate(cited_heads):
            if _shas_match(sha, existing):
                if len(sha) > len(existing):
                    cited_heads[i] = sha
                return
        cited_heads.append(sha)

    for sec in sections:
        sec_text = "\n".join(sec["lines"])
        tables, paragraphs = _extract_tables_and_paragraphs(sec["lines"])
        section_has_clean = bool(_CLEAN_ROUND_RE.search(sec_text))
        sec_triggered = False
        sec_excerpt = ""

        # Check heading itself for open-findings / adjudication SHA and signal.
        if sec["title"] and re.search(r"\bopen\b.*\bfindings?\b", sec["title"], re.I):
            for sha in _extract_cited_heads_from_text(sec["title"]):
                add_sha(sha)

        for idx, para in enumerate(paragraphs):
            later_clean = any(_CLEAN_ROUND_RE.search(p) for p in paragraphs[idx + 1 :])
            p_kinds, p_counts, p_shas = _paragraph_hold_signals(
                para,
                allow_inline_tags=False,
                is_review_context=sec["is_review"] or sec["level"] == 0,
                has_later_clean_round=later_clean,
            )
            if p_kinds:
                hold_kinds.update(p_kinds)
                if "missing_verdict" in p_kinds:
                    missing_verdict = True
                if any(v is not None for v in p_counts.values()):
                    count_candidates.append(p_counts)
                for sha in p_shas:
                    add_sha(sha)
                if not sec_triggered:
                    sec_triggered = True
                    sec_excerpt = para

        for table in tables:
            if not sec["is_review"]:
                continue
            round_res = _analyze_round_table(table, section_has_later_clean=section_has_clean)
            if round_res is not None:
                if round_res["historical_fixed"]:
                    historical_fixed = True
                if round_res["is_hold"]:
                    hold_kinds.update(round_res["hold_kinds"])
                    if round_res["missing_verdict"]:
                        missing_verdict = True
                    if any(v is not None for v in round_res["counts"].values()):
                        count_candidates.append(round_res["counts"])
                    for sha in round_res["cited_heads"]:
                        add_sha(sha)
                    if not sec_triggered:
                        sec_triggered = True
                        sec_excerpt = round_res["excerpt"]
                continue

            findings_res = _analyze_findings_table(table, is_review_section=sec["is_review"])
            if findings_res is not None:
                if findings_res["historical_fixed"]:
                    historical_fixed = True
                if findings_res["has_blocking_open"] or (findings_res["has_any_open"] and hold_kinds):
                    if findings_res["has_blocking_open"]:
                        hold_kinds.add("unresolved_findings")
                    count_candidates.append(findings_res["counts"])
                    for fid in findings_res["open_ids"]:
                        if fid not in open_finding_ids:
                            open_finding_ids.append(fid)
                    if not sec_triggered:
                        sec_triggered = True
                        sec_excerpt = findings_res["excerpt"]
                    for sha in _extract_cited_heads_from_text(sec["title"]):
                        add_sha(sha)

        if sec_triggered:
            slug = sec["slug"]
            locator = "pr#%d:body#%s" % (pr_number, slug)
            url = (
                "%s#%s" % (pr_url, slug)
                if pr_url is not None and slug != "body"
                else pr_url
            )
            evidence_links.append(
                _make_evidence_link(
                    source="pr_body",
                    locator=locator,
                    url=url,
                    section=None if slug == "body" else slug,
                    excerpt_text=sec_excerpt,
                    include_quotes=include_quotes,
                )
            )

    if not hold_kinds:
        return None, historical_fixed

    counts, count_conflict = _merge_counts(count_candidates)
    if missing_verdict and not count_candidates:
        counts = {"blocker": None, "should_fix": None, "nit": None}

    hold = {
        "source": "pr_body",
        "trust_level": "untrusted_prose_evidence",
        "hold_kinds": sorted(hold_kinds),
        "cited_heads": cited_heads,
        "unresolved_counts": counts,
        "count_conflict": count_conflict,
        "open_finding_ids": open_finding_ids,
        "missing_verdict": missing_verdict,
        "evidence_links": evidence_links,
    }
    return hold, historical_fixed


def _analyze_comment_or_review(
    *,
    pr_number: int,
    source: str,
    item: Dict[str, Any],
    pr_url: Optional[str],
    include_quotes: bool,
) -> Optional[Dict[str, Any]]:
    item_id = item.get("id")
    if item_id is not None and not (isinstance(item_id, (int, str)) and not isinstance(item_id, bool)):
        raise SchemaError("%s id must be an integer, string, or null" % source)
    raw_body = item.get("body")
    if raw_body is not None and not isinstance(raw_body, str):
        raise SchemaError("%s body must be a string or null" % source)
    body = raw_body or ""

    review_state: Optional[str] = None
    if source == "review":
        raw_state = item.get("state")
        if raw_state is not None:
            if not isinstance(raw_state, str):
                raise SchemaError("review state must be a string or null")
            review_state = raw_state.strip().upper()

    meta_sha = _validate_sha(
        item.get("cited_head")
        or item.get("commit_oid")
        or item.get("commit_id")
        or item.get("original_commit_id")
        or ((item.get("commit") or {}).get("oid") if isinstance(item.get("commit"), dict) else None),
        "%s commit SHA" % source,
    )

    cleaned = _strip_fenced_and_comments(body)
    tables, paragraphs = _extract_tables_and_paragraphs(cleaned.split("\n"))
    section_has_clean = bool(_CLEAN_ROUND_RE.search(cleaned))

    hold_kinds: Set[str] = set()
    count_candidates: List[Dict[str, Optional[int]]] = []
    open_finding_ids: List[str] = []
    cited_heads: List[str] = []
    missing_verdict = False
    excerpt = ""

    if review_state == "CHANGES_REQUESTED":
        hold_kinds.add("changes_requested_review")
        excerpt = body.strip() or "CHANGES_REQUESTED review"

    for idx, para in enumerate(paragraphs):
        later_clean = any(_CLEAN_ROUND_RE.search(p) for p in paragraphs[idx + 1 :])
        p_kinds, p_counts, p_shas = _paragraph_hold_signals(
            para,
            allow_inline_tags=(source in ("review", "review_comment", "issue_comment")),
            is_review_context=True,
            has_later_clean_round=later_clean,
        )
        if p_kinds:
            hold_kinds.update(p_kinds)
            if "missing_verdict" in p_kinds:
                missing_verdict = True
            if any(v is not None for v in p_counts.values()):
                count_candidates.append(p_counts)
            for sha in p_shas:
                if not any(_shas_match(sha, existing) for existing in cited_heads):
                    cited_heads.append(sha)
            if not excerpt:
                excerpt = para

    for table in tables:
        round_res = _analyze_round_table(table, section_has_later_clean=section_has_clean)
        if round_res is not None and round_res["is_hold"]:
            hold_kinds.update(round_res["hold_kinds"])
            if round_res["missing_verdict"]:
                missing_verdict = True
            if any(v is not None for v in round_res["counts"].values()):
                count_candidates.append(round_res["counts"])
            for sha in round_res["cited_heads"]:
                if not any(_shas_match(sha, existing) for existing in cited_heads):
                    cited_heads.append(sha)
            if not excerpt:
                excerpt = round_res["excerpt"]
            continue
        findings_res = _analyze_findings_table(table, is_review_section=True)
        if findings_res is not None and (
            findings_res["has_blocking_open"] or (findings_res["has_any_open"] and hold_kinds)
        ):
            if findings_res["has_blocking_open"]:
                hold_kinds.add("unresolved_findings")
            count_candidates.append(findings_res["counts"])
            for fid in findings_res["open_ids"]:
                if fid not in open_finding_ids:
                    open_finding_ids.append(fid)
            if not excerpt:
                excerpt = findings_res["excerpt"]

    if not hold_kinds:
        return None

    # Use explicit prose-cited head when present; fall back to review/comment commit metadata.
    if not cited_heads and meta_sha is not None:
        cited_heads.append(meta_sha)

    counts, count_conflict = _merge_counts(count_candidates)
    if not count_candidates:
        counts = {"blocker": None, "should_fix": None, "nit": None}

    item_url = _safe_github_url(item.get("url") or item.get("html_url")) or pr_url
    id_part = str(item_id) if item_id is not None else "unnumbered"
    locator = "pr#%d:%s:%s" % (pr_number, source, id_part)
    evidence_links = [
        _make_evidence_link(
            source=source,
            locator=locator,
            url=item_url,
            section=None,
            excerpt_text=excerpt,
            include_quotes=include_quotes,
        )
    ]

    return {
        "source": source,
        "trust_level": (
            "github_review_state_and_untrusted_prose"
            if review_state == "CHANGES_REQUESTED"
            else "untrusted_prose_evidence"
        ),
        "hold_kinds": sorted(hold_kinds),
        "cited_heads": cited_heads,
        "unresolved_counts": counts,
        "count_conflict": count_conflict,
        "open_finding_ids": open_finding_ids,
        "missing_verdict": missing_verdict,
        "evidence_links": evidence_links,
    }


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
    flag = item.get("authorized")
    if flag is not None:
        if not isinstance(flag, bool):
            raise SchemaError("source 'authorized' field must be a boolean")
        return "authorized" if flag else "unauthorized"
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
) -> Tuple[Dict[int, Dict[str, Any]], Optional[str]]:
    """Consume either outcomes.reconstruct() output or a reader.Checkpoint snapshot."""
    if outcomes_data is None:
        return {}, None
    if not isinstance(outcomes_data, dict):
        raise SchemaError("outcomes input must be a JSON object")
    if "snapshot" in outcomes_data and "version" in outcomes_data:
        ckpt_repo = outcomes_data.get("repository")
        if ckpt_repo != repository:
            raise AccessBoundaryError("checkpoint repository does not match export repository")
        snapshot = outcomes_data.get("snapshot")
        if snapshot is None:
            return {}, "incomplete_checkpoint"
        try:
            reconstructed = github_outcomes.reconstruct(snapshot)
        except Exception as exc:
            raise SchemaError("unable to reconstruct outcomes from checkpoint snapshot") from exc
        raw_pulls = reconstructed.get("pulls", {})
    elif "pulls" in outcomes_data and isinstance(outcomes_data["pulls"], dict):
        raw_pulls = outcomes_data["pulls"]
    else:
        raise SchemaError("outcomes input must contain a 'pulls' object or checkpoint 'snapshot'")

    mapped: Dict[int, Dict[str, Any]] = {}
    for key, row in raw_pulls.items():
        if isinstance(key, int) and not isinstance(key, bool):
            num = key
        elif isinstance(key, str) and key.isdigit():
            num = int(key)
        else:
            raise SchemaError("outcomes pull keys must be pull request numbers")
        if not isinstance(row, dict):
            raise SchemaError("outcomes pull entry must be an object")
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
            if not any(_shas_match(sha, existing) for existing in cited_heads):
                cited_heads.append(sha)
        evidence_links.extend(hold["evidence_links"])

    for key in ("blocker", "should_fix", "nit"):
        known = [h["unresolved_counts"][key] for h in holds if h["unresolved_counts"][key] is not None]
        unknown_present = any(h["unresolved_counts"][key] is None for h in holds)
        if not known:
            totals[key] = None
            if unknown_present:
                counts_incomplete = True
        else:
            # Avoid double-counting identical finding IDs repeated across multiple holds.
            prefix = "B" if key == "blocker" else "S" if key == "should_fix" else "N"
            per_hold_ids = [
                {fid for fid in h["open_finding_ids"] if fid.startswith(prefix)}
                for h in holds
                if h["unresolved_counts"][key] is not None
            ]
            if len(known) > 1 and all(ids for ids in per_hold_ids):
                unique_ids = set().union(*per_hold_ids)
                # Preserve any un-ID'd remainder beyond explicit IDs in each hold.
                extra = sum(
                    max(0, c - len(ids)) for c, ids in zip(known, per_hold_ids)
                )
                totals[key] = len(unique_ids) + extra
            else:
                totals[key] = sum(known)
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

    # 1. Enforce authorization and access boundary FIRST before any PR diagnostics.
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
    if isinstance(raw_pulls, list):
        for entry in raw_pulls:
            if isinstance(entry, dict) and entry.get("access_boundary") is not None:
                pr_boundary = entry.get("access_boundary")
                if not _is_clean_label(pr_boundary) or pr_boundary != boundary:
                    raise AccessBoundaryError("pull request access_boundary does not match export boundary")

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

    outcomes_pulls, outcomes_status = _normalize_outcomes(outcomes_data, repository)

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
        if pr.get("authorized") is not None and not isinstance(pr.get("authorized"), bool):
            raise SchemaError("pull request authorized field must be a boolean")

        raw_state = pr.get("state")
        missing_sources: List[str] = []
        if raw_state is None:
            state = "UNKNOWN"
            missing_sources.append("state")
        elif isinstance(raw_state, str) and raw_state.strip().upper() in ("OPEN", "CLOSED", "MERGED"):
            state = raw_state.strip().upper()
        else:
            raise SchemaError("pull request %d has invalid state" % number)

        if state in ("CLOSED", "MERGED") and not include_closed:
            skipped_non_open.append({"number": number, "state": state})
            continue

        export_head = _extract_head_sha(pr)
        outcomes_pr = outcomes_pulls.get(number)
        outcomes_head: Optional[str] = None
        if isinstance(outcomes_pr, dict) and isinstance(outcomes_pr.get("checks"), dict):
            outcomes_head = _validate_sha(outcomes_pr["checks"].get("revision"), "outcomes checks.revision")

        revision_conflict = False
        head_source = "export"
        if export_head is not None and outcomes_head is not None:
            if not _shas_match(export_head, outcomes_head):
                revision_conflict = True
            current_head = export_head
        elif export_head is not None:
            current_head = export_head
        elif outcomes_head is not None:
            current_head = outcomes_head
            head_source = "outcomes_snapshot"
        else:
            current_head = None
            head_source = "missing"
            missing_sources.append("head_sha")

        base_ref = _extract_base_ref(pr)
        mergeable = _normalize_mergeable(pr.get("mergeable"))
        raw_rd = pr.get("review_decision") if "review_decision" in pr else pr.get("reviewDecision")
        if raw_rd is not None and not isinstance(raw_rd, str):
            raise SchemaError("review_decision must be a string or null")
        review_decision = raw_rd.strip().upper() if isinstance(raw_rd, str) and raw_rd.strip() else None
        checks_verdict = _extract_checks_verdict(pr, outcomes_pr)
        pr_url = _safe_github_url(pr.get("url") or pr.get("html_url"))

        unauthorized_sources_excluded = 0
        unverified_auth_sources = 0
        raw_holds: List[Dict[str, Any]] = []
        historical_fixed_observed = False
        refs = {"closes": [], "replaces": [], "mentions": []}

        # PR Body
        if "body" not in pr or pr["body"] is None:
            missing_sources.append("body")
        elif not isinstance(pr["body"], str):
            raise SchemaError("pull request %d body must be a string or null" % number)
        else:
            body_auth_item = {
                "authorized": pr.get("body_authorized"),
                "author_association": pr.get("author_association") or pr.get("authorAssociation"),
            }
            body_auth = _source_auth_status(body_auth_item, assoc_set)
            if body_auth == "authorized":
                refs = github_reader.references(pr["body"], repository)
                body_hold, hist = _analyze_pr_body(number, pr["body"], pr_url, include_quotes)
                historical_fixed_observed = historical_fixed_observed or hist
                if body_hold is not None:
                    raw_holds.append(body_hold)
            elif body_auth == "unauthorized":
                unauthorized_sources_excluded += 1
            else:
                unverified_auth_sources += 1
                missing_sources.append("body_authorization")

        # Comments, Reviews, Inline Review Comments
        for field_name, source_kind in (
            ("comments", "issue_comment"),
            ("reviews", "review"),
            ("review_comments", "review_comment"),
        ):
            if field_name not in pr or pr[field_name] is None:
                missing_sources.append(field_name)
                continue
            entries = pr[field_name]
            if not isinstance(entries, list):
                raise SchemaError("pull request %d %s must be a list or null" % (number, field_name))
            for item in entries:
                if not isinstance(item, dict):
                    raise SchemaError("pull request %d %s entry must be an object" % (number, field_name))
                auth_state = _source_auth_status(item, assoc_set)
                if auth_state == "unauthorized":
                    unauthorized_sources_excluded += 1
                    continue
                if auth_state == "unverified":
                    unverified_auth_sources += 1
                    if "%s_authorization" % field_name not in missing_sources:
                        missing_sources.append("%s_authorization" % field_name)
                    continue
                found_hold = _analyze_comment_or_review(
                    pr_number=number,
                    source=source_kind,
                    item=item,
                    pr_url=pr_url,
                    include_quotes=include_quotes,
                )
                if found_hold is not None:
                    raw_holds.append(found_hold)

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
            "missing_verdict": agg["missing_verdict"] if has_explicit_hold is True else (None if has_explicit_hold is None else False),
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

    return {
        "schema_version": SCHEMA_VERSION,
        "status": "incomplete" if (queue_truncated or outcomes_status == "incomplete_checkpoint") else "ok",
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
