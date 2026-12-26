"""Intersect two path claims without listing a checkout or expanding a glob."""
import re
from collections import deque

# At either level, None consumes zero or more symbols (* or **).
ANY = object()  # one character (?)
WILDCARD = (None,)  # one arbitrary component


def pattern(path, *, literal=False):
    """Compile a declared scope or a literal PR filename into components."""
    parts = [p for p in path.split("/") if p not in ("", ".")]
    if (not path.strip() or path.startswith("/") or ".." in parts
            or (parts and re.match("[A-Za-z]:", parts[0]))
            or "\\" in path or "\0" in path):
        raise ValueError("expected a repository-relative path")
    if literal:
        if not parts or path.endswith(("/", "/.")):
            raise ValueError("expected a PR filename")
        return tuple(tuple(p) for p in parts)
    if path != path.strip() or set(path) & set("[]{}"):
        raise ValueError("unsupported scope syntax")
    result = []
    for part in parts:
        if part == "**":
            result.append(None)
        elif "**" in part:
            raise ValueError("** must occupy a whole component")
        else:
            result.append(tuple({"*": None, "?": ANY}.get(c, c) for c in part))
    if not set(path) & set("*?") or path.endswith(("/", "/.")):
        result.append(None)  # plain scope or explicit directory includes descendants
    return tuple(result)


def _intersect(left, right, match, *, component=False):
    """Walk pairs of positions. Skip a star, or advance both on a common symbol.

    Keep one witness per state. For a filename component also remember whether
    the prefix is still empty, '.' or '..' so '*' can grow into a valid name.
    """
    pending = deque([(0, 0, ())])
    seen = set()
    while pending:
        i, j, prefix = pending.popleft()
        invalid = component and prefix in ((), (".",), (".", "."))
        state = (i, j, prefix if invalid else None)
        if state in seen:
            continue
        seen.add(state)
        if i == len(left) and j == len(right) and not invalid:
            return prefix
        if i < len(left) and left[i] is None:
            pending.append((i + 1, j, prefix))
        if j < len(right) and right[j] is None:
            pending.append((i, j + 1, prefix))
        if i < len(left) and j < len(right):
            a, b = left[i], right[j]
            symbol = match(a, b)
            if symbol is not None:
                pending.append((i + (a is not None), j + (b is not None), prefix + (symbol,)))
    return None


def _character(a, b):
    if a in (None, ANY):
        return "x" if b in (None, ANY) else b
    if b in (None, ANY) or a == b:
        return a
    return None


def _component(a, b):
    chars = _intersect(a or WILDCARD, b or WILDCARD, _character, component=True)
    return None if chars is None else "".join(chars)


def overlap(left, right):
    """Return a concrete common path (possibly hypothetical), or None."""
    parts = _intersect(left, right, _component)
    return None if parts is None else "/".join(parts) or "."
