"""Frozen bounded replay over validated v1 candidates. No labels or I/O."""
from metrics.memory.brief_rules import compare

DEFAULT_BYTES = 256
DEFAULT_ITEMS = 2


def _pack(hits, refs, byte_limit, item_limit, consensus=()):
    ordered = sorted(hits, key=lambda key: (key not in consensus, refs[key]["bytes"], key))
    selected = set()
    for key in ordered:
        if len(selected) == item_limit:
            break
        size = refs[key]["bytes"]
        if size <= byte_limit:
            selected.add(key)
            byte_limit -= size
    return selected


def _select(task, refs, baseline, byte_limit, item_limit):
    """Require a validated, complete task. Unknown matched costs prevent comparison."""
    matches = compare(task, refs, baseline)
    title, title_blocked = matches["title"]
    path, path_blocked = matches["path"]
    union = title | path
    if any(refs[key]["bytes"] is None for key in union):
        return None

    return {
        "title": (_pack(title, refs, byte_limit, item_limit), title_blocked, len(title)),
        "path": (_pack(path, refs, byte_limit, item_limit), path_blocked, len(path)),
        "hybrid": (_pack(union, refs, byte_limit, item_limit, title & path),
                   title_blocked | path_blocked, len(union)),
    }
