"""CLI for joining CI wait, repeated review, timeline, and verified delivery outputs."""

import argparse
from pathlib import Path

from .inputs import ConstraintError, build_from_inputs, load_json, load_jsonl
from .join import aggregate, join_outputs
from .render import to_json, to_markdown

FIXTURES = Path(__file__).with_name("fixtures")


def build_parser():
    parser = argparse.ArgumentParser(
        prog="python3 -m metrics.delivery_constraints",
        description=__doc__,
    )
    parser.add_argument(
        "--manifest",
        type=Path,
        default=FIXTURES / "cohort.json",
        help="cohort join manifest JSON (default: synthetic fixture)",
    )
    parser.add_argument(
        "--inputs-dir",
        type=Path,
        help="directory containing native upstream inputs (defaults to manifest directory when no precomputed outputs are passed)",
    )
    parser.add_argument("--check-pressure-output", type=Path, help="precomputed check_pressure JSON output")
    parser.add_argument("--review-yield-output", type=Path, help="precomputed review_yield JSON output")
    parser.add_argument("--timeline-output", type=Path, help="precomputed timeline JSON output")
    parser.add_argument("--verified-output", type=Path, help="precomputed verified JSON output")
    parser.add_argument("--intervals", type=Path, help="optional JSONL of pre-extracted timed intervals (precomputed mode only)")
    parser.add_argument("--as-of", help="override cohort observation cutoff (UTC ISO-8601)")
    parser.add_argument("--format", choices=("markdown", "json"), default="markdown")
    parser.add_argument(
        "--aggregate",
        action="store_true",
        help="emit counts, rates, bounds, and reconciliation only with identifiers stripped",
    )
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    precomputed = any(
        getattr(args, name) is not None
        for name in (
            "check_pressure_output",
            "review_yield_output",
            "timeline_output",
            "verified_output",
        )
    )
    if precomputed and args.inputs_dir is not None:
        parser.error("use either --inputs-dir or precomputed --*-output flags, not both")
    if args.intervals is not None and not precomputed:
        parser.error("--intervals can only be used with precomputed --*-output flags")

    try:
        manifest_data = load_json(args.manifest)
        if precomputed:
            result = join_outputs(
                manifest_data,
                check_pressure=load_json(args.check_pressure_output) if args.check_pressure_output else None,
                review_yield=load_json(args.review_yield_output) if args.review_yield_output else None,
                timeline_report=load_json(args.timeline_output) if args.timeline_output else None,
                verified_report=load_json(args.verified_output) if args.verified_output else None,
                intervals=load_jsonl(args.intervals) if args.intervals else None,
                as_of=args.as_of,
            )
        else:
            base = args.inputs_dir or args.manifest.parent
            cp_jobs_p = base / "check_pressure_jobs.json"
            cp_checks_p = base / "check_pressure_checks.json"
            ry_p = base / "review_yield_events.jsonl"
            tl_ev_p = base / "timeline_events.jsonl"
            tl_sp_p = base / "timeline_spans.jsonl"
            ver_out_p = base / "verified_outcomes.jsonl"
            ver_log_p = base / "verified_log.jsonl"
            result = build_from_inputs(
                manifest_data,
                cp_jobs=load_json(cp_jobs_p) if cp_jobs_p.exists() else None,
                cp_checks=load_json(cp_checks_p) if cp_checks_p.exists() else None,
                ry_events=load_jsonl(ry_p) if ry_p.exists() else None,
                tl_events=load_jsonl(tl_ev_p) if tl_ev_p.exists() else None,
                tl_spans=load_jsonl(tl_sp_p) if tl_sp_p.exists() else (),
                ver_outcomes=load_jsonl(ver_out_p) if ver_out_p.exists() else None,
                ver_log=load_jsonl(ver_log_p) if ver_log_p.exists() else None,
                as_of=args.as_of,
            )
        payload = aggregate(result) if args.aggregate else result
        output = {"json": to_json, "markdown": to_markdown}[args.format](payload)
    except AssertionError:
        parser.error("metric reconciliation failed")
    except ConstraintError as error:
        parser.error(str(error))
    except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError):
        parser.error("invalid metric input: check field types and required keys in the supplied reports")
    print(output, end="")


if __name__ == "__main__":
    main()
