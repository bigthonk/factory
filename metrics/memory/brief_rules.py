"""Frozen v1 briefing rules. Only the offline auditor sees these sets."""
import re

from dispatcher.conflicts.paths import overlap, pattern


def title_hits(title, references):
    """Any case-insensitive whole keyword matches. Underscores separate words."""
    words = set(re.findall(r"[^\W_]+", title.casefold()))
    return {key for key, ref in references.items()
            if words.intersection(word.casefold() for word in ref["keywords"])}


def path_hits(writes, references, baseline):
    """Prefer declared ownership over title clues when both sides have paths."""
    claims = [pattern(path) for path in writes]
    hits = set()
    for key, ref in references.items():
        if not claims or not ref["paths"]:
            if key in baseline:
                hits.add(key)
        elif any(overlap(claim, pattern(path, literal=True)) is not None
                 for claim in claims for path in ref["paths"]):
            hits.add(key)
    return hits


def compare(task, references, baseline):
    """Return (selected, blocked) for each arm. Labels are never inputs."""
    eligible = set(task["eligible"])
    title = (title_hits(task["title"], references) if baseline == "keywords"
             else set(task["title_hits"]))
    paths = path_hits(task["writes"], references, title)
    return {arm: (hits & eligible, hits - eligible)
            for arm, hits in (("title", title), ("path", paths))}
