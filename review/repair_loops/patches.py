"""Read git diffs taken from one base and measure how far apart two of them are."""
from collections import Counter
from difflib import SequenceMatcher
import re

MAX_LINES = 3          # changed lines that may differ between near-identical patches
MIN_SIMILARITY = 0.8   # share of tokens that must agree
MAX_ALIGNED = 2000     # longest stretch to align; anything longer is reported as unknown

HUNK = re.compile(r"@@ -(\d+)(?:,(\d+))? \+\d+(?:,(\d+))? @@")
ATTRIBUTES = ("old mode ", "new mode ", "new file mode ", "deleted file mode ",
              "rename from ", "rename to ", "copy from ", "copy to ")
IGNORED = ("index ", "--- ", "+++ ", "similarity index ", "dissimilarity index ")
# Header lines that never come last. After an index line only an empty file has no hunk.
UNFINISHED = ("old mode ", "new file mode ", "deleted file mode ", "rename from ", "copy from ", *IGNORED)
INDEX = re.compile(r"index ([0-9a-f]{4,})\.\.([0-9a-f]{4,})( \d+)?$")
EMPTY = ("0" * 64, "e69de29bb2d1d6434b8b29ae775ad8c2e48c5391",  # no file, and an empty file in SHA-1
         "473a0f4c3be8a93681a267e3b1e9a7dcda1185436fe141f7749120a303721813")  # and in SHA-256


class Patch:
    """Changed lines as (path, line in the base, sign, text). Two patches must share a base."""

    def __init__(self):
        self.lines, self.paths = [], set()
        self.opaque = False  # a binary change whose content the diff does not show


def path_of(header):
    """The path in 'a/X b/X', or the whole header when the two sides differ."""
    if not re.fullmatch(r'"?a/.+ "?b/.+', header):
        raise ValueError("expected 'a/' and 'b/' paths in the patch")
    middle = len(header) // 2
    old, new = header[:middle], header[middle + 1:]
    old, new = re.sub(r'^("?)a/', r"\1", old), re.sub(r'^("?)b/', r"\1", new)
    return old if old == new else header


def without_content(line):
    """Whether an index line, possibly with short hashes, names only missing or empty files."""
    match = INDEX.match(line)
    return bool(match) and all(any(full.startswith(name) for full in EMPTY) for name in match.groups()[:2])


def parse(text):
    if text and not text.endswith("\n"):
        raise ValueError("patch does not end with a newline, so it may have been cut off")
    patch = Patch()
    path, position, old_left, new_left, binary, unfinished = None, 0, 0, 0, False, False
    changes = 0  # lines recorded before the current file

    def finish():
        if path is not None and (unfinished or not binary and len(patch.lines) == changes):
            raise ValueError("patch names a file without its changes")

    # splitlines() would also split at form feeds inside a line.
    for line in text[:-1].split("\n"):
        sign, content = line[:1], line[1:].rstrip()
        if path is not None and sign == "\\":
            patch.lines.append((path, position, sign, ""))  # no newline at the end of the file
        elif old_left or new_left:
            if sign in ("+", "-"):
                patch.lines.append((path, position, sign, content))
            elif sign not in ("", " "):
                raise ValueError("patch has a malformed hunk")
            old_left -= sign != "+"
            new_left -= sign != "-"
            position += sign != "+"
            if old_left < 0 or new_left < 0:
                raise ValueError("patch has a malformed hunk")
        elif line.startswith("diff --git "):
            finish()
            changes = len(patch.lines)
            path, binary, unfinished = path_of(line[len("diff --git "):]), False, True
            patch.paths.add(path)
        elif path is None:
            if line.strip():
                raise ValueError("expected a patch from 'git diff'")
        elif HUNK.match(line):
            start, old, new = HUNK.match(line).groups()
            unfinished = False
            old_left, new_left = int(old or 1), int(new or 1)
            position = int(start) + (old_left == 0)  # an empty range names the line before it
        elif line.startswith(ATTRIBUTES):
            patch.lines.append((path, 0, "=", line))
            unfinished = line.startswith(UNFINISHED)
        elif line.startswith(("Binary files ", "GIT binary patch")):
            patch.opaque = binary = True
            unfinished = False
        elif line.strip() and not binary:
            if not line.startswith(IGNORED):
                raise ValueError("unexpected line in patch")
            unfinished = not without_content(line)
    if old_left or new_left:
        raise ValueError("patch ends inside a hunk")
    finish()
    return patch


def tokens(lines):
    """Words and symbols, plus one token for each line's place so that moved lines differ."""
    return [token for path, position, sign, text in lines
            for token in [(path, position, sign), *re.findall(r"\w+|[^\w\s]", text)]]


def align(old, new):
    """The parts of two sequences left over after aligning them, or None if that is too large."""
    start = 0
    while start < min(len(old), len(new)) and old[start] == new[start]:
        start += 1
    end = 0
    while end < min(len(old), len(new)) - start and old[-1 - end] == new[-1 - end]:
        end += 1
    old, new = old[start:len(old) - end], new[start:len(new) - end]
    if max(len(old), len(new)) > MAX_ALIGNED:
        return None
    blocks = [b for b in SequenceMatcher(None, old, new, autojunk=False).get_opcodes() if b[0] != "equal"]
    return ([item for _, i, j, _, _ in blocks for item in old[i:j]],
            [item for _, _, _, i, j in blocks for item in new[i:j]])


def without(lines, extra):
    extra, kept, dropped = Counter(extra), [], []
    for line in lines:
        (dropped if extra[line] > 0 else kept).append(line)
        extra[line] -= 1
    return kept, dropped


def compare(old, new):
    """Return (near-identical, evidence). None instead of a boolean means it cannot be told."""
    if old.paths != new.paths:
        return False, None
    if old.opaque or new.opaque:
        return None, None
    if new.lines < old.lines:  # aligning breaks ties by order, and the answer must not depend on it
        old, new = new, old
    counts = Counter(old.lines), Counter(new.lines)
    extra = counts[0] - counts[1], counts[1] - counts[0]
    if max(sum(extra[0].values()), sum(extra[1].values())) > MAX_LINES:
        return False, None  # already too far apart in any order
    (kept, removed), (kept_too, added) = without(old.lines, extra[0]), without(new.lines, extra[1])
    lines = (removed, added) if kept == kept_too else align(old.lines, new.lines)
    words = lines and align(tokens(lines[0]), tokens(lines[1]))
    if words is None:
        return None, None
    differing = max(map(len, lines))
    total = len(tokens(old.lines)) + len(tokens(new.lines))
    similarity = 1 - sum(map(len, words)) / total if total else 1.0
    near = differing <= MAX_LINES and similarity >= MIN_SIMILARITY
    return near, {"similarity": round(similarity, 3), "differing_lines": differing}
