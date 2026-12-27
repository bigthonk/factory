"""Read-only CLI for worktree disk attribution and conservative reclaim estimates."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any, Dict, List, Optional, Sequence

from .scanner import inventory_worktrees


def _format_text(report: Dict[str, Any]) -> str:
    lines: List[str] = []
    lines.append("Worktree Inventory (strictly read-only; no automatic removal suggested)")
    le = report["lease_exports"]
    if not le["supplied"]:
        lines.append("Lease exports: missing (none supplied)")
    elif le["has_errors"]:
        lines.append(f"Lease exports: ERROR ({len(le['exports'])} supplied)")
    else:
        lines.append(f"Lease exports: loaded ({len(le['exports'])} supplied)")

    ps = report["process_scan"]
    lines.append(
        f"Process scan: {ps['status']} (scope={ps['scope']}, "
        f"inspected={ps['inspected_process_count']}, "
        f"other_uid_uninspected={ps['other_uid_uninspected_count']}, "
        f"kernel_threads_partial={ps['kernel_thread_partial_count']})"
    )
    lines.append("")

    for wt in report["worktrees"]:
        lines.append(f"Worktree: {wt['path']}")
        if wt["root_status"] != "ok":
            lines.append(f"  root: {wt['root_status']} ({wt['root_error']})")
        leases = wt["leases"]
        owners = ", ".join(wt["active_owners"]) if wt["active_owners"] else (
            "none" if leases["has_active_owner"] is False else "unknown"
        )
        lines.append(
            f"  leases: status={leases['status']} active_owners={owners} "
            f"stale_heartbeat={leases['stale_heartbeat']}"
        )
        proc = wt["process_references"]
        lines.append(
            f"  processes: status={proc['status']} referenced={proc['referenced']} "
            f"kinds={','.join(proc['reference_kinds']) or 'none'}"
        )
        git = wt["git"]
        if git is not None:
            up = git["unpushed"]
            landed = git["landed_in_base"]
            lines.append(
                f"  git: status={git['status']} kind={git['worktree_kind']} "
                f"branch={git['branch'] or ('DETACHED' if git['detached_head'] else 'unknown')} dirty={git['dirty']} "
                f"unpushed={up['status']}:{up['count']} "
                f"landed={landed['status']}:{landed['commits_ahead_of_base']}"
            )
        disk = wt["disk"]
        attr = disk["attribution"]
        lines.append(
            f"  disk (physical bytes): referenced={disk['physical_bytes_referenced']} "
            f"exclusive={disk['physical_bytes_exclusive']} shared={disk['physical_bytes_shared']} "
            f"[build_output={attr['build_output_bytes']}, "
            f"tracked_work={attr['tracked_work_bytes']}, "
            f"unknown={attr['unknown_bytes']}]"
        )
        rec = wt["reclaim_estimate"]
        reasons = ", ".join(rec["exclusion_reasons"] + rec["path_exclusion_reasons"]) or "none"
        lines.append(
            f"  reclaim estimate: status={rec['status']} "
            f"estimate_bytes={rec['reclaim_estimate_bytes']} "
            f"excluded_bytes={rec['excluded_bytes']} "
            f"exclusions=[{reasons}]"
        )
        lines.append("")

    r = report["reconciliation"]
    ra = r["attribution"]
    lines.append("Physical Byte Reconciliation (deduplicated by device+inode):")
    lines.append(
        f"  unique_physical_bytes={r['total_unique_physical_bytes']} "
        f"(exclusive={r['exclusive_physical_bytes']}, "
        f"shared_unique={r['shared_unique_physical_bytes']})"
    )
    lines.append(
        f"  sum_worktree_referenced={r['sum_worktree_referenced_physical_bytes']} "
        f"cross_worktree_duplicates={r['cross_worktree_duplicate_bytes']}"
    )
    lines.append(
        f"  attribution: build_output={ra['build_output_bytes']} "
        f"tracked_work={ra['tracked_work_bytes']} unknown={ra['unknown_bytes']}"
    )
    lines.append(
        f"  total_reclaim_estimate_bytes={r['total_reclaim_estimate_bytes']} "
        f"(excluded={r['total_excluded_physical_bytes']})"
    )
    lines.append(f"Note: {report['policy']['note']}")
    return "\n".join(
        "".join(ch if ch.isprintable() else ascii(ch)[1:-1] for ch in line)
        for line in lines
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python3 -m workers.worktree_inventory",
        description=(
            "Strictly read-only inventory over explicitly supplied worktrees and "
            "lease exports. Attributes disk usage and estimates reclaimable bytes "
            "without deleting, pruning, moving, or suggesting automatic removal."
        ),
    )
    parser.add_argument(
        "--worktree",
        dest="worktrees",
        action="append",
        required=True,
        help="Explicit worktree directory to inspect (repeatable).",
    )
    parser.add_argument(
        "--lease-export",
        dest="lease_exports",
        action="append",
        default=[],
        help="Explicit lease export file (.sqlite, .json, or .jsonl; repeatable).",
    )
    parser.add_argument(
        "--base-ref",
        default=None,
        help="Remote-tracking base ref used to verify landing (e.g. origin/main).",
    )
    parser.add_argument(
        "--format",
        choices=("text", "json"),
        default="text",
        help="Output format (default: text).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Shorthand for --format json.",
    )
    parser.add_argument(
        "--no-process-scan",
        action="store_true",
        help="Skip /proc process inspection (marks process references uncertain and excludes from reclaim).",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    report = inventory_worktrees(
        args.worktrees,
        lease_exports=args.lease_exports or None,
        base_ref=args.base_ref,
        inspect_processes=not args.no_process_scan,
    )
    output_format = "json" if args.json else args.format
    if output_format == "json":
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(_format_text(report))
    if report["lease_exports"]["has_errors"] or any(
        wt["root_status"] != "ok" or wt["disk"]["unreadable_entries"]
        for wt in report["worktrees"]
    ):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
