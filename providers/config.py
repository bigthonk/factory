"""Load trusted operator configuration. Unknown or unsafe settings are errors."""
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Tuple

from contract import ACCESS, FALLBACK_CAUSES, PERMISSIONS, PROVIDERS, is_count, strict_json

NAME = re.compile(r"[a-z0-9][a-z0-9._-]*")


@dataclass(frozen=True)
class Route:
    name: str
    provider: str
    model: str
    access: str
    permission: str
    reserve_cents: int = 0


@dataclass(frozen=True)
class Policy:
    primary: str
    alternatives: Tuple[str, ...]
    fallback_on: Tuple[str, ...]


@dataclass(frozen=True)
class Config:
    routes: Dict[str, Route]
    policies: Dict[str, Policy]
    allow_metered_api: bool = False


def _fields(row, where, required, optional=()):
    if not isinstance(row, dict):
        raise ValueError(where + " must be an object")
    missing, extra = set(required) - set(row), set(row) - set(required) - set(optional)
    if missing or extra:
        raise ValueError("%s: missing %s, unknown %s" % (where, sorted(missing), sorted(extra)))


def _choice(value, allowed, where):
    if not isinstance(value, str) or value not in allowed:
        raise ValueError("%s must be one of %s" % (where, sorted(allowed)))
    return value


def _name(value, where):
    if not isinstance(value, str) or not NAME.fullmatch(value):
        raise ValueError(where + " must be a lowercase name")
    return value


def _choices(values, allowed, where):
    if not isinstance(values, list):
        raise ValueError(where + " must be a list")
    result = tuple(_choice(value, allowed, where) for value in values)
    if len(set(result)) != len(result):
        raise ValueError(where + " must not repeat")
    return result


def parse_config(row):
    _fields(row, "config", ("version", "routes", "policies"), ("allow_metered_api", "allow_paid_overages"))
    if type(row["version"]) is not int or row["version"] != 1:
        raise ValueError("unsupported config version")
    metered = row.get("allow_metered_api", False)
    if type(metered) is not bool:
        raise ValueError("allow_metered_api must be true or false")
    if row.get("allow_paid_overages", False) is not False:
        raise ValueError("paid overages are not supported; allow_paid_overages must be false")

    if not isinstance(row["routes"], dict) or not isinstance(row["policies"], dict):
        raise ValueError("routes and policies must be objects")
    routes = {}
    for name, item in row["routes"].items():
        where = "route " + _name(name, "route name")
        _fields(item, where, ("provider", "model", "access", "permission"), ("reserve_cents",))
        access = _choice(item["access"], ACCESS, where + " access")
        reserve = item.get("reserve_cents", 0)
        if not is_count(reserve) or (reserve > 0) != (access == "metered_api"):
            raise ValueError(where + ": reserve_cents must be positive on metered_api routes only")
        routes[name] = Route(
            name,
            _choice(item["provider"], PROVIDERS, where + " provider"),
            _name(item["model"], where + " model"),
            access,
            _choice(item["permission"], PERMISSIONS, where + " permission"),
            reserve,
        )
    policies = {}
    for name, item in row["policies"].items():
        where = "policy " + _name(name, "policy name")
        _fields(item, where, ("primary",), ("alternatives", "fallback_on"))
        primary = _choice(item["primary"], routes, where + " primary")
        alternatives = _choices(item.get("alternatives", []), routes, where + " alternatives")
        if primary in alternatives:
            raise ValueError(where + ": primary repeated in alternatives")
        policies[name] = Policy(
            primary,
            alternatives,
            _choices(item.get("fallback_on", []), FALLBACK_CAUSES, where + " fallback_on"),
        )
    return Config(routes, policies, metered)


def load_config(path):
    return parse_config(strict_json(Path(path).read_text(encoding="utf-8")))
