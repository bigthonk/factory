"""CLI for offline Git revision binding verification and synthetic demo."""

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from .git_snapshot import capture_target
from .inputs import hash_generated_inputs
from .verify import verify_binding
from .workflow import demonstrate_route_gap


def _parse_input_specs(specs):
    paths_by_name = {}
    applies_to = {}
    for spec in specs or []:
        if "=" not in spec:
            raise ValueError(f"expected NAME=RELPATH[:SCOPE], got {spec!r}")
        name, rest = spec.split("=", 1)
        if ":" in rest:
            relpath, scope = rest.rsplit(":", 1)
        else:
            relpath, scope = rest, "all"
        if name in paths_by_name:
            raise ValueError(f"duplicate generated input name {name!r}")
        paths_by_name[name] = relpath
        applies_to[name] = scope
    return paths_by_name, applies_to


def _load_generated_inputs(args):
    if not args.input:
        return {}
    if not args.inputs_root:
        raise ValueError("--inputs-root is required when --input is supplied")
    paths_by_name, applies_to = _parse_input_specs(args.input)
    return hash_generated_inputs(args.inputs_root, paths_by_name, applies_to=applies_to)


def _unique_json_pairs(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"duplicate JSON key: {key!r}")
        obj[key] = value
    return obj


def _format_brief(report):
    refresh = report["refresh_required"]
    reusable = ", ".join(
        f"{item['name']}{'(reused)' if item['reused_across_revision_change'] else ''}"
        for item in refresh["reusable_deterministic_evidence"]
    ) or "none"
    refresh_checks = ", ".join(
        item["name"] for item in refresh["deterministic_evidence_to_refresh"]
    ) or "none"
    stale_reviews = ", ".join(
        f"{item['id']}({item['status']})" for item in refresh["stale_or_dismissed_reviews"]
    ) or "none"
    return (
        f"overall={report['overall_status']}; review={report['review_status']}; "
        f"deterministic={report['deterministic_status']}; next={report['recommendation']}; "
        f"reusable_checks={reusable}; refresh_checks={refresh_checks}; "
        f"stale_or_dismissed_reviews={stale_reviews}"
    )


def _cmd_capture(args):
    gen_inputs = _load_generated_inputs(args)
    target = capture_target(
        args.repo,
        args.base,
        args.head,
        access_boundary=args.boundary,
        generated_inputs=gen_inputs,
    )
    print(json.dumps(target, indent=2))
    return {"ok": 0, "conflict": 1, "missing_data": 2}[target["git_status"]]


def _cmd_verify(args):
    # Current generated inputs, access boundary, and author identities MUST come independently
    # from CLI flags, never from the historical artifacts JSON file being verified.
    gen_inputs = _load_generated_inputs(args)
    with Path(args.artifacts).open(encoding="utf-8") as stream:
        payload = json.load(stream, object_pairs_hook=_unique_json_pairs)
    if not isinstance(payload, dict):
        raise ValueError("artifacts file must contain a JSON object")
    if "authors" in payload:
        raise ValueError("supply trusted author identities via --author rather than artifacts.json")
    dismissals = payload["dismissals"] if "dismissals" in payload else []
    if not isinstance(dismissals, list):
        raise ValueError("dismissals must be a list")
    cli_dismissals = [
        {"review_id": rid, "access_boundary": args.boundary, "reason": "dismissed via CLI"}
        for rid in (args.dismissal or [])
    ]
    report = verify_binding(
        args.repo,
        args.base,
        args.head,
        reviews=payload["reviews"] if "reviews" in payload else [],
        deterministic_evidence=(
            payload["deterministic_evidence"] if "deterministic_evidence" in payload else []
        ),
        dismissals=list(dismissals) + cli_dismissals,
        generated_inputs=gen_inputs,
        access_boundary=args.boundary,
        authors=args.author if args.author else None,
    )
    if args.brief:
        print(_format_brief(report))
    else:
        print(json.dumps(report, indent=2))
    if report["overall_status"] == "current":
        return 0
    if report["overall_status"] == "missing_data":
        return 2
    return 1


def _run_demo_git(repo, env, *args):
    out = subprocess.check_output(
        ["git", "-c", "core.hooksPath=" + os.devnull, *args],
        cwd=repo,
        env=env,
        stderr=subprocess.PIPE,
    )
    return out.decode("utf-8").strip()


def run_synthetic_demo():
    """Run an offline synthetic demonstration in a disposable Git repo and home."""
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder).resolve()
        repo = root / "repo"
        repo.mkdir()
        inputs_dir = root / "generated"
        inputs_dir.mkdir()
        (inputs_dir / "review_packet.txt").write_text("packet-v1\n", encoding="utf-8")
        (inputs_dir / "schema_lock.json").write_text('{"schema":1}\n', encoding="utf-8")

        def live_inputs():
            return hash_generated_inputs(
                inputs_dir,
                {"review_packet": "review_packet.txt", "schema_lock": "schema_lock.json"},
                applies_to={"review_packet": "review", "schema_lock": "all"},
            )

        env = {
            "PATH": os.defpath,
            "HOME": str(root),
            "TMPDIR": str(root),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
        }
        _run_demo_git(repo, env, "init", "-b", "main", "--template=")
        _run_demo_git(repo, env, "config", "user.name", "Synthetic")
        _run_demo_git(repo, env, "config", "user.email", "synthetic@example.invalid")
        (repo / "app.py").write_text("def value():\n    return 1\n", encoding="utf-8")
        _run_demo_git(repo, env, "add", ".")
        _run_demo_git(repo, env, "commit", "-m", "Base")

        _run_demo_git(repo, env, "checkout", "-b", "feature")
        (repo / "app.py").write_text("def value():\n    return 2\n", encoding="utf-8")
        _run_demo_git(repo, env, "add", ".")
        _run_demo_git(repo, env, "commit", "-m", "Feature v1")
        head_v1 = _run_demo_git(repo, env, "rev-parse", "HEAD")

        boundary = "synthetic/demo"
        inputs_v1 = live_inputs()
        t1 = capture_target(repo, "main", "feature", access_boundary=boundary, generated_inputs=inputs_v1)

        rev_v1 = {
            "id": "rev-1",
            "reviewer": "reviewer-a",
            "verdict": "approved",
            "access_boundary": boundary,
            "base": t1["base"],
            "head": t1["head"],
            "candidate_tree": t1["candidate_tree"],
            "generated_inputs": {k: v["sha256"] for k, v in inputs_v1.items()},
        }
        unit_check = {
            "id": "chk-unit-1",
            "name": "unit-tests",
            "deterministic": True,
            "binding_scope": "candidate_tree",
            "outcome": "passed",
            "access_boundary": boundary,
            "base": t1["base"],
            "head": t1["head"],
            "candidate_tree": t1["candidate_tree"],
            "generated_inputs": {"schema_lock": inputs_v1["schema_lock"]["sha256"]},
        }
        dco_check = {
            "id": "chk-dco-1",
            "name": "dco-signoff",
            "deterministic": True,
            "binding_scope": "revision",
            "outcome": "passed",
            "access_boundary": boundary,
            "base": t1["base"],
            "head": t1["head"],
            "candidate_tree": t1["candidate_tree"],
            "generated_inputs": {"schema_lock": inputs_v1["schema_lock"]["sha256"]},
        }

        scenarios = {}
        # 1. Exact current binding.
        scenarios["current"] = verify_binding(
            repo, "main", "feature",
            reviews=[rev_v1], deterministic_evidence=[unit_check, dco_check],
            generated_inputs=live_inputs(), access_boundary=boundary, authors=["worker-a"],
        )

        # 2. Dismissed review on exact current revision.
        scenarios["dismissed_review"] = verify_binding(
            repo, "main", "feature",
            reviews=[rev_v1], deterministic_evidence=[unit_check, dco_check],
            dismissals=[{
                "review_id": "rev-1",
                "access_boundary": boundary,
                "by": "maintainer",
                "reason": "stale context",
            }],
            generated_inputs=live_inputs(), access_boundary=boundary, authors=["worker-a"],
        )

        # 3. Changed generated input (review packet only -> review stale, unit-tests still valid).
        (inputs_dir / "review_packet.txt").write_text("packet-v2\n", encoding="utf-8")
        scenarios["changed_generated_input"] = verify_binding(
            repo, "main", "feature",
            reviews=[rev_v1], deterministic_evidence=[unit_check, dco_check],
            generated_inputs=live_inputs(), access_boundary=boundary, authors=["worker-a"],
        )
        # Restore fixture on disk so subsequent scenarios observe fresh live inputs.
        (inputs_dir / "review_packet.txt").write_text("packet-v1\n", encoding="utf-8")

        # 4. Repeated tree (amend commit message only: new head SHA, identical candidate_tree).
        _run_demo_git(repo, env, "commit", "--amend", "-m", "Feature v1 (amended message)")
        scenarios["repeated_tree"] = verify_binding(
            repo, "main", "feature",
            reviews=[rev_v1], deterministic_evidence=[unit_check, dco_check],
            generated_inputs=live_inputs(), access_boundary=boundary, authors=["worker-a"],
        )

        # 5. Force push with changed patch + route.py comparison.
        _run_demo_git(repo, env, "reset", "--hard", head_v1)
        (repo / "app.py").write_text("def value():\n    return 3\n", encoding="utf-8")
        _run_demo_git(repo, env, "add", "app.py")
        _run_demo_git(repo, env, "commit", "--amend", "-m", "Feature v2 force-pushed")
        scenarios["force_push_route_gap"] = demonstrate_route_gap(
            repo, "main", head_v1, "feature", access_boundary=boundary
        )

        # 6. Rebase onto moved main.
        _run_demo_git(repo, env, "checkout", "main")
        (repo / "base_only.txt").write_text("moved base\n", encoding="utf-8")
        _run_demo_git(repo, env, "add", ".")
        _run_demo_git(repo, env, "commit", "-m", "Advance main")
        _run_demo_git(repo, env, "checkout", "feature")
        _run_demo_git(repo, env, "rebase", "main")
        scenarios["rebased_onto_moved_base"] = verify_binding(
            repo, "main", "feature",
            reviews=[rev_v1], deterministic_evidence=[unit_check, dco_check],
            generated_inputs=live_inputs(), access_boundary=boundary, authors=["worker-a"],
        )

        return scenarios


def _cmd_demo(args):
    scenarios = run_synthetic_demo()
    if args.brief:
        for name, result in scenarios.items():
            if name == "force_push_route_gap":
                print(
                    f"{name}: unbound_route={result['unbound_route_recommendation']}; "
                    f"bound_route={result['bound_route_recommendation']}; "
                    f"{_format_brief(result['verification'])}"
                )
            else:
                print(f"{name}: {_format_brief(result)}")
    else:
        print(json.dumps(scenarios, indent=2))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="python3 -m review.revision_binding",
        description="Verify review and deterministic check artifacts against exact Git revisions.",
        allow_abbrev=False,
    )
    sub = parser.add_subparsers(dest="command", required=True)

    cap = sub.add_parser("capture", help="Capture exact base, head, candidate_tree, and inputs.")
    cap.add_argument("--repo", default=".", help="Path to local Git repository")
    cap.add_argument("--base", required=True, help="Unambiguous base revision, full ref, or commit OID")
    cap.add_argument("--head", required=True, help="Unambiguous head revision, full ref, or commit OID")
    cap.add_argument("--boundary", default=None, help="Independent target access boundary identifier")
    cap.add_argument("--inputs-root", default=None, help="Contained non-symlink root directory for generated inputs")
    cap.add_argument("--input", action="append", help="Generated input as NAME=RELPATH[:all|review|checks]")

    ver = sub.add_parser("verify", help="Verify artifacts JSON against exact current Git revision.")
    ver.add_argument("--repo", default=".", help="Path to local Git repository")
    ver.add_argument("--base", required=True, help="Unambiguous base revision, full ref, or commit OID")
    ver.add_argument("--head", required=True, help="Unambiguous head revision, full ref, or commit OID")
    ver.add_argument("--artifacts", required=True, help="JSON file with historical reviews, deterministic_evidence, dismissals")
    ver.add_argument("--boundary", default=None, help="Independent target access boundary identifier")
    ver.add_argument("--author", action="append", help="Independent author identity (required for current positive review; repeatable)")
    ver.add_argument("--dismissal", action="append", help="Independent dismissed review ID scoped to --boundary (repeatable)")
    ver.add_argument("--inputs-root", default=None, help="Contained non-symlink root directory for generated inputs")
    ver.add_argument("--input", action="append", help="Current generated input as NAME=RELPATH[:all|review|checks]")
    ver.add_argument("--brief", action="store_true", help="Print a concise one-line summary")

    dem = sub.add_parser("demo", help="Run an offline synthetic demonstration in a temporary Git repo.")
    dem.add_argument("--brief", action="store_true", help="Print concise one-line summaries per scenario")

    args = parser.parse_args(argv)
    try:
        if args.command == "capture":
            return _cmd_capture(args)
        if args.command == "verify":
            return _cmd_verify(args)
        if args.command == "demo":
            return _cmd_demo(args)
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 2


if __name__ == "__main__":
    sys.exit(main())
