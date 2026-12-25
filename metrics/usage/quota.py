"""Check synthetic quota snapshots against a supplied clock. No external actions."""
import json
import sys
from datetime import timedelta, timezone
from decimal import Decimal

if __package__:  # imported from the repository root as metrics.usage.quota
    from .usage import (CLIENTS, FIXTURES, FUNDING, amount, command_line, instant, mapping,
                        read_rows, show, text)
else:
    from usage import (CLIENTS, FIXTURES, FUNDING, amount, command_line, instant, mapping,
                       read_rows, show, text)

SCHEMA = "quota/0-draft"
PROVIDERS = {client["provider"] for client in CLIENTS.values()}
FIELDS = ("pool", "funding", "units", "source", "observed_at", "remaining", "resets_at")
OPTIONAL = {"resets_at"}


def assess(row, now, max_age=timedelta(minutes=15)):
    """Return the allowlisted snapshot with a status at `now`.

    Malformed values and a missing provider raise ValueError. A snapshot that is
    incomplete, stale or past its reset time is unknown. Only a fresh, fully
    described observation can be available or exhausted, and `usable` is null for
    everything else. A `now` without a time zone is taken as UTC.
    """
    if now.tzinfo is not None:
        now = now.astimezone(timezone.utc).replace(tzinfo=None)
    if max_age <= timedelta(0):
        raise ValueError("max_age must be positive")
    provider = text(mapping(row, "snapshot"), "provider")
    if provider not in PROVIDERS:
        raise ValueError("provider is not supported")
    if row.get("funding") is not None and row["funding"] not in FUNDING:
        raise ValueError("funding must be allowance, credits, api or null")
    observed, resets = instant(row, "observed_at", False), instant(row, "resets_at", False)
    remaining = amount(row, "remaining", False)
    snapshot = dict(schema=SCHEMA, provider=provider, pool=text(row, "pool", False),
                    funding=row.get("funding"), units=text(row, "units", False),
                    source=text(row, "source", False), observed_at=row.get("observed_at"),
                    remaining=None if remaining is None else show(remaining),
                    resets_at=row.get("resets_at"))
    if snapshot["units"] == "percent" and remaining is not None and remaining > 100:
        raise ValueError("remaining percent exceeds 100")
    reasons = [f"missing {name}" for name in FIELDS
               if snapshot[name] is None and name not in OPTIONAL]
    if observed and observed > now:
        reasons.append("observed in the future")
    if observed and now - observed > max_age:
        reasons.append("stale")
    if resets and resets <= now:
        # The clock says the window ended. Only a new observation shows a refill.
        reasons.append("reset time passed")
    status = "unknown" if reasons else "available" if remaining > Decimal(0) else "exhausted"
    return dict(snapshot, status=status, usable=None if reasons else snapshot["remaining"],
                reasons=reasons)


def main():
    parser = command_line(__doc__)
    parser.add_argument("snapshots", nargs="?", default=FIXTURES / "quota.jsonl")
    parser.add_argument("--now", default="2026-02-03T12:00:00Z", help="simulated UTC time")
    parser.add_argument("--max-age-minutes", type=int, default=15)
    args = parser.parse_args()
    try:
        now = instant({"now": args.now}, "now")
        if not 0 < args.max_age_minutes <= 60 * 24 * 366:
            raise ValueError("max-age-minutes must be positive and at most a year")
        rows = [assess(row, now, timedelta(minutes=args.max_age_minutes))
                for row in read_rows(args.snapshots)]
    except OSError:
        sys.exit("error: cannot read an input file")
    except ValueError as error:
        sys.exit(f"error: {error}")
    print(json.dumps(rows, indent=2))


if __name__ == "__main__":
    main()
