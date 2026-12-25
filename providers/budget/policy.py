"""Read the trusted budget policy. Unknown or unsafe settings are errors."""
import re
from calendar import timegm
from dataclasses import dataclass
from datetime import datetime
from typing import Dict, Tuple

from providers.contract import ACCESS, is_count, strict_json

LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]*")
CASH, CREDIT, ALLOWANCE = "cash", "credit", "allowance"
PAID = (CASH, CREDIT)
MOST = 10**12  # the largest amount in a policy or proposal
MOST_TOTAL = MOST * 10**6  # the largest statement or stored report, still inside a database integer


def label(value, where):
    if not isinstance(value, str) or not LABEL.fullmatch(value) or len(value) > 200:
        raise ValueError(where + " must be a short label without spaces")
    return value


def count(value, where, minimum=0, most=MOST):
    if not is_count(value, minimum) or value > most:
        raise ValueError("%s must be a whole number from %d to %d" % (where, minimum, most))
    return value


def seconds(value, where="time"):
    """Turn 2026-01-31T23:59:00Z into whole seconds. Only UTC is accepted."""
    try:
        parsed = datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError):
        raise ValueError(where + " must look like 2026-01-31T23:59:00Z") from None
    return timegm(parsed.timetuple())


@dataclass(frozen=True)
class Limit:
    per_run: int = 0
    monthly: int = 0


@dataclass(frozen=True)
class Grant:
    """A finite amount the operator has confirmed. It never refills itself."""

    kind: str  # credit (cents) or allowance (the subscription's own unit)
    unit: str
    amount: int
    expires: int
    routes: Tuple[str, ...]


@dataclass(frozen=True)
class Route:
    access: str
    funding: Dict[str, int]  # authorized funding name -> most one attempt may use


@dataclass(frozen=True)
class Policy:
    allow_paid_routes: bool
    limits: Dict[str, Limit]
    grants: Dict[str, Grant]
    routes: Dict[str, Route]

    def kind(self, funding):
        return CASH if funding == CASH else self.grants[funding].kind


def _fields(row, where, required, optional=()):
    if not isinstance(row, dict):
        raise ValueError(where + " must be an object")
    missing, extra = set(required) - set(row), set(row) - set(required) - set(optional)
    if missing or extra:
        raise ValueError("%s: missing %s, unknown %s" % (where, sorted(missing), sorted(extra)))
    return row


def _named(row, where):
    if not isinstance(row, dict):
        raise ValueError(where + " must be an object")
    return {label(name, where + " name"): item for name, item in row.items()}


def parse_policy(text):
    row = _fields(strict_json(text), "policy", ("version", "routes"),
                  ("allow_paid_routes", "limits", "grants"))
    if type(row["version"]) is not int or row["version"] != 1:
        raise ValueError("unsupported policy version")
    paid = row.get("allow_paid_routes", False)
    if type(paid) is not bool:
        raise ValueError("allow_paid_routes must be true or false")

    limits = {}
    given = _fields(row.get("limits", {}), "limits", (), PAID)
    for kind in PAID:
        item = _fields(given.get(kind, {}), kind + " limit", (), ("per_run_cents", "monthly_cents"))
        limits[kind] = Limit(*(count(item.get(name, 0), kind + " " + name)
                               for name in ("per_run_cents", "monthly_cents")))

    grants = {}
    for name, item in _named(row.get("grants", {}), "grant").items():
        where = "grant " + name
        if name == CASH:
            raise ValueError("a grant cannot be called cash")
        _fields(item, where, ("kind", "amount", "expires", "routes"), ("unit",))
        if item["kind"] not in (CREDIT, ALLOWANCE):
            raise ValueError(where + ": kind must be credit or allowance")
        unit = label(item.get("unit", "cents"), where + " unit")
        if (unit == "cents") != (item["kind"] == CREDIT):
            raise ValueError(where + ": credit is counted in cents and an allowance in its own unit")
        if not isinstance(item["routes"], list):
            raise ValueError(where + ": routes must be a list")
        grants[name] = Grant(item["kind"], unit, count(item["amount"], where + " amount"),
                             seconds(item["expires"], where + " expires"),
                             tuple(label(route, where + " route") for route in item["routes"]))

    routes = {}
    for name, item in _named(row["routes"], "route").items():
        where = "route " + name
        _fields(item, where, ("access", "funding"))
        if item["access"] not in ACCESS:
            raise ValueError("%s: access must be one of %s" % (where, sorted(ACCESS)))
        funding = _named(item["funding"], where + " funding")
        for source, most in funding.items():
            count(most, "%s maximum for %s" % (where, source), 1)
            if source != CASH and source not in grants:
                raise ValueError("%s: unknown funding %s" % (where, source))
            kind = CASH if source == CASH else grants[source].kind
            # Paying on a subscription route would be an overage, which #10 rejects too.
            if (kind == ALLOWANCE) != (item["access"] == "subscription"):
                raise ValueError("%s: %s cannot fund %s access" % (where, source, item["access"]))
        routes[name] = Route(item["access"], funding)
    return Policy(paid, limits, grants, routes)
