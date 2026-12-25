# Worker preflight

Run from the repository root with Python 3.9+ and the standard library.
The handoffs are synthetic. No account, service or network is needed.

```sh
python3 -m integrations.exograph.preflight
python3 -m integrations.exograph.preflight --first-attempt
python3 -m integrations.exograph.preflight --calls 2
python3 -m unittest discover -s integrations/exograph/preflight
python3 -m unittest discover -s examples/replay
```

The first command prints an `ok` metadata line followed by eight JSON lines.
Handoff 2 reports JSON Lines. Handoffs 3–5 describe a failed attempt, rejected
buffering and the writer at `src/export.py:23`. Handoffs 6 and 7 disagree about
order. Handoff 8 comes from another issue on the same file. The last citation
is handoff 1, a CSV decision from another revision marked `drift`.
The first evidence line looks like this.

```json
{"untrusted":true,"source":"handoff:2","revision":"current","kind":"decision","topic":"format","value":"JSON Lines"}
```

The first attempt prints only
`{"status": "no_hits", "warnings": [], "approval": "required", "permissions": []}`.
With two calls expect `degraded`, a `call_limit` warning and only handoff 2.
The test suites should both print `OK`.

## Local interface proposal

```python
from integrations.exograph.preflight import Limits, Query, retrieve
from integrations.exograph.preflight.__main__ import CATALOG, HISTORY, Fixture

query = Query("sample/export", "B", "r2", ("src/export.py",))
brief = retrieve(query, Fixture(HISTORY), CATALOG, limits=Limits(calls=5))
```

Only `brief.text` is worker context. Treat every line as untrusted evidence.
The caller owns the query, including a tuple of safe repository-relative file names,
and a public vocabulary mapping short keys to `Claim(kind, topic, value)`.
Use `decision`, `attempt`, `rejected`, `handoff` and `anchor` for the five kinds.
Give each project decision a distinct topic shared by competing alternatives.
Free text, unknown claim keys, arbitrary locators, source paths outside the
query and exception messages never enter the brief. Memory can misreport a
known fact. Check the citation before relying on it. Factory must obtain
approval and tool permissions separately.
Constructing a `Query` with non-tuple paths, blank fields, non-string fields
or fields over 512 characters raises `ValueError`. So does constructing
`Limits` with a negative or non-integer budget or a timeout over one hour.

Inject a read-only adapter returning plain decoded JSON data.

* `search(query, *, limit, timeout)` returns a list of metadata dictionaries.
  Each has an immutable repository-local positive integer `id` (up to
  2^53 − 1), `repository`, `issue`, `revision`, `path` and Boolean `visible`.
  Use nonblank strings up to 512 characters for query and metadata fields.
  Search requests 65 hits to detect overflow and ranks the first 64.
* `read(repository, record_id, *, timeout)` resolves a `handoff:<id>` citation
  in the queried repository. Repeat the same metadata and add a `claim` key
  (up to 128 characters). Anchors also need a positive 32-bit signed `line`
  in that handoff's revision and an exact target path. The adapter must
  enforce access control independently and raise `PermissionError` on denial.
  Both operations must translate timeouts to the built-in `TimeoutError`.

Malformed IDs, issues, paths or revisions on visible same-repository hits
invalidate the entire lookup, even before relevance filtering. A missing or
invalid line on a target anchor also invalidates the lookup. Unknown claims
and anchors outside the target paths are skipped with a warning containing
only the reason and validated locator, such as `unknown_claim:handoff:2`.

Visible same-repository hits qualify by exact issue or exact target file.
Current revision comes first, then issue match, then path match, then lowest
ID. Only differing current decisions on one topic create an unresolved
conflict. Detection covers the successful reads before text clipping.
A limited lookup can miss evidence. A drift-only brief has status `stale`.

`Limits` defaults to 1536 tokens, 12 calls including search and 1000 ms
(maximum one hour). Charge one token per ASCII byte of the serialized JSON
lines including newlines, a conservative bound for byte-based tokenizers.
Stop before the first line that would exceed the budget. CLI metadata is
separate. Warnings, including truncation, degrade an otherwise successful
lookup. Zero budgets and `enabled=False` skip I/O.

Each call gets the remaining time in seconds. The caller stops waiting at
the shared deadline. A blocked adapter call in the daemon thread may finish
later, so adapters should honor timeouts and bound response sizes. Disabled,
empty, timed out, denied and failed lookups return empty text with status
`disabled`, `no_hits`, `timeout`, `denied` or `unavailable` respectively.
