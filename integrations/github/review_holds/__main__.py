"""CLI for surfacing explicit review holds across a GitHub PR queue.

Usage:
    python3 -m integrations.github.review_holds scan <export.json | -> [options]
    python3 -m integrations.github.review_holds replay [--json]
    python3 -m integrations.github.review_holds gh --repo OWNER/REPO --access-boundary BOUNDARY [options]
"""

from __future__ import annotations

import argparse
import json
import os
import stat
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from .gh_reader import (
    DEFAULT_ALLOWED_ASSOCIATIONS,
    DEFAULT_MAX_PRS,
    DEFAULT_TIMEOUT_SECONDS,
    GhFetchError,
    fetch_live_queue,
)
from .replay import run_replay
from .scanner import (
    AccessBoundaryError,
    SchemaError,
    format_text_report,
    load_json_file,
    load_json_strict,
    scan_export,
)


def _regular_stdin_stat() -> Optional[os.stat_result]:
    try:
        st = os.fstat(sys.stdin.fileno())
    except (OSError, ValueError, AttributeError):
        return None
    return st if stat.S_ISREG(st.st_mode) else None


def _write_output_safely(
    path: Path,
    content: str,
    input_paths: Sequence[Path],
    stdin_stat: Optional[os.stat_result] = None,
) -> None:
    """Atomically write output while refusing symlinks, special files, and input overwrites."""
    if os.path.islink(path):
        raise SchemaError("refusing to write output to a symbolic link")
    parent = path.parent
    if not parent.exists() or not parent.is_dir():
        raise SchemaError("output parent directory does not exist")
    if path.exists():
        st = os.lstat(path)
        if not stat.S_ISREG(st.st_mode):
            raise SchemaError("refusing to write output to a non-regular file")
        if stdin_stat is not None and os.path.samestat(st, stdin_stat):
            raise SchemaError("refusing to overwrite standard input file")
        for inp in input_paths:
            try:
                if inp.exists() and os.path.samefile(path, inp):
                    raise SchemaError("refusing to overwrite an input file")
            except OSError:
                pass

    fd, tmp_name = tempfile.mkstemp(prefix=".review-holds-tmp-", dir=str(parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise


def _parse_associations(raw: Optional[str]) -> Optional[List[str]]:
    if raw is None:
        return None
    parts = [part.strip().upper() for part in raw.split(",") if part.strip()]
    if not parts:
        raise SchemaError("--allowed-associations must name at least one GitHub author association")
    return parts


def _emit_report(
    report: Dict[str, Any],
    *,
    fmt: str,
    out_path: Optional[Path],
    input_paths: Sequence[Path],
    stdin_stat: Optional[os.stat_result] = None,
) -> None:
    rendered = (
        json.dumps(report, indent=2, sort_keys=False) + "\n"
        if fmt == "json"
        else format_text_report(report) + "\n"
    )
    if out_path is not None:
        _write_output_safely(out_path, rendered, input_paths, stdin_stat=stdin_stat)
    else:
        sys.stdout.write(rendered)


def _load_optional_outcomes(
    outcomes_path: Optional[Path],
    checkpoint_path: Optional[Path],
) -> Optional[Dict[str, Any]]:
    if outcomes_path is not None and checkpoint_path is not None:
        raise SchemaError("specify at most one of --outcomes or --checkpoint")
    if outcomes_path is not None:
        return load_json_file(outcomes_path)
    if checkpoint_path is not None:
        return load_json_file(checkpoint_path)
    return None


def _add_common_scan_flags(parser: argparse.ArgumentParser, default_assoc: Optional[str] = None) -> None:
    parser.add_argument(
        "--access-boundary",
        dest="expected_boundary",
        help="require the export to match this exact access boundary (fails closed on mismatch)",
    )
    parser.add_argument(
        "--allowed-associations",
        default=default_assoc,
        help="comma-separated GitHub author associations permitted to supply prose evidence (e.g. OWNER,MEMBER,COLLABORATOR)",
    )
    parser.add_argument(
        "--include-quotes",
        action="store_true",
        help="opt in to short sanitized prose excerpts in evidence links (redacted by default)",
    )
    parser.add_argument(
        "--include-closed",
        action="store_true",
        help="include CLOSED and MERGED pull requests instead of scanning only OPEN PRs",
    )
    parser.add_argument(
        "--outcomes",
        type=Path,
        help="optional outcomes report with repository and access boundary provenance",
    )
    parser.add_argument(
        "--checkpoint",
        type=Path,
        help="optional checkpoint JSON from integrations/github/reader.py to cross-check head revisions and checks",
    )
    parser.add_argument(
        "--format",
        choices=("json", "text"),
        default="json",
        help="output format (default: json)",
    )
    parser.add_argument(
        "--out",
        type=Path,
        help="optional regular file destination written atomically (refuses symlinks and input overwrites)",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python3 -m integrations.github.review_holds",
        description="Surface explicit review holds across a live GitHub PR queue.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_scan = sub.add_parser("scan", help="scan a local authorized JSON export (or '-' for stdin)")
    p_scan.add_argument("source", help="path to authorized PR queue export JSON, or '-' for stdin")
    _add_common_scan_flags(p_scan)

    p_gh = sub.add_parser(
        "gh",
        help="optional read-only live query via `gh api --method GET` (never mutates GitHub)",
    )
    p_gh.add_argument("--repo", required=True, help="target GitHub repository in owner/name form")
    p_gh.add_argument(
        "--access-boundary",
        required=True,
        help="access boundary label attached to the read-only export",
    )
    p_gh.add_argument(
        "--allowed-associations",
        default=",".join(DEFAULT_ALLOWED_ASSOCIATIONS),
        help="comma-separated GitHub author associations permitted (default: OWNER,MEMBER,COLLABORATOR)",
    )
    p_gh.add_argument(
        "--max-prs",
        type=int,
        default=DEFAULT_MAX_PRS,
        help="maximum open PRs to inspect before flagging queue truncation (default: %d)" % DEFAULT_MAX_PRS,
    )
    p_gh.add_argument(
        "--timeout",
        type=int,
        default=DEFAULT_TIMEOUT_SECONDS,
        help="per-request timeout in seconds for read-only gh calls (default: %d)" % DEFAULT_TIMEOUT_SECONDS,
    )
    p_gh.add_argument(
        "--include-quotes",
        action="store_true",
        help="opt in to short sanitized prose excerpts in evidence links (redacted by default)",
    )
    p_gh.add_argument(
        "--outcomes",
        type=Path,
        help="optional outcomes report with repository and access boundary provenance",
    )
    p_gh.add_argument(
        "--checkpoint",
        type=Path,
        help="optional checkpoint JSON from integrations/github/reader.py",
    )
    p_gh.add_argument("--format", choices=("json", "text"), default="json")
    p_gh.add_argument("--out", type=Path)

    p_replay = sub.add_parser(
        "replay",
        help="run the offline synthetic verification replay and compare against hand labels",
    )
    p_replay.add_argument("--json", action="store_true", dest="as_json", help="print full JSON verification report")

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        if args.command == "replay":
            ok, result = run_replay()
            if args.as_json:
                sys.stdout.write(json.dumps(result, indent=2) + "\n")
            else:
                sys.stdout.write(result["summary_text"] + "\n")
            return 0 if ok else 1

        if args.command == "scan":
            input_paths: List[Path] = []
            stdin_stat: Optional[os.stat_result] = None
            if args.source == "-":
                stdin_stat = _regular_stdin_stat()
                payload = load_json_strict(sys.stdin.read())
            else:
                src_path = Path(args.source)
                input_paths.append(src_path)
                payload = load_json_file(src_path)
            if args.outcomes is not None:
                input_paths.append(args.outcomes)
            if args.checkpoint is not None:
                input_paths.append(args.checkpoint)
            outcomes_data = _load_optional_outcomes(args.outcomes, args.checkpoint)
            report = scan_export(
                payload,
                expected_boundary=args.expected_boundary,
                allowed_associations=_parse_associations(args.allowed_associations),
                include_quotes=args.include_quotes,
                include_closed=args.include_closed,
                outcomes_data=outcomes_data,
            )
            _emit_report(
                report,
                fmt=args.format,
                out_path=args.out,
                input_paths=input_paths,
                stdin_stat=stdin_stat,
            )
            return 0 if report["status"] == "ok" else 1

        if args.command == "gh":
            input_paths = []
            if args.outcomes is not None:
                input_paths.append(args.outcomes)
            if args.checkpoint is not None:
                input_paths.append(args.checkpoint)
            outcomes_data = _load_optional_outcomes(args.outcomes, args.checkpoint)
            payload = fetch_live_queue(
                args.repo,
                access_boundary=args.access_boundary,
                max_prs=args.max_prs,
                timeout=args.timeout,
            )
            report = scan_export(
                payload,
                expected_boundary=args.access_boundary,
                allowed_associations=_parse_associations(args.allowed_associations),
                include_quotes=args.include_quotes,
                include_closed=False,
                outcomes_data=outcomes_data,
            )
            _emit_report(report, fmt=args.format, out_path=args.out, input_paths=input_paths)
            return 0 if report["status"] == "ok" else 1

    except AccessBoundaryError as exc:
        print("access boundary error: %s" % exc, file=sys.stderr)
        return 2
    except SchemaError as exc:
        print("invalid input: %s" % exc, file=sys.stderr)
        return 2
    except GhFetchError as exc:
        print("gh read error: %s" % exc, file=sys.stderr)
        return 3
    except (OSError, UnicodeError):
        print("unable to read input or write report", file=sys.stderr)
        return 2

    return 2


if __name__ == "__main__":
    sys.exit(main())
