"""Reserve the worst case before a run, and release it only on a matching bill.

An offline prototype. It decides and records. It never starts a client or pays.
"""
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import astuple, dataclass
from time import gmtime, strftime
from typing import Mapping, Optional

from providers.budget.policy import ALLOWANCE, CASH, MOST_TOTAL, PAID, count, label, parse_policy, seconds
from providers.contract import ACCESS, is_count

# Reserved, started and uncertain attempts hold their full maximum.
# Settled, cancelled and expired attempts count only what was charged.
OPEN = ("reserved", "started", "uncertain")

SCHEMA = """
CREATE TABLE IF NOT EXISTS ledger (one INTEGER PRIMARY KEY CHECK (one = 1), now INTEGER, policy TEXT);
INSERT OR IGNORE INTO ledger VALUES (1, NULL, NULL);
CREATE TABLE IF NOT EXISTS sources ( -- the unit is null until a policy names the source
    name TEXT PRIMARY KEY, kind TEXT NOT NULL, unit TEXT);
INSERT OR IGNORE INTO sources VALUES ('cash', 'cash', 'cents');
CREATE TABLE IF NOT EXISTS attempts (
    key TEXT PRIMARY KEY, run TEXT NOT NULL, route TEXT NOT NULL, access TEXT NOT NULL,
    funding TEXT NOT NULL REFERENCES sources, maximum INTEGER NOT NULL, lasts INTEGER NOT NULL,
    request TEXT, request_cents INTEGER,
    state TEXT NOT NULL, deadline INTEGER NOT NULL, closed INTEGER,
    finished INTEGER NOT NULL DEFAULT 0, -- 1 once the client stopped, 2 if it reported unexpected billing
    flag TEXT, version INTEGER NOT NULL DEFAULT 0); -- counts evidence, so a review names what it saw
CREATE TABLE IF NOT EXISTS requests (request TEXT PRIMARY KEY, cents INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS charges ( -- every different bill, also when they reuse an id
    id TEXT NOT NULL, key TEXT NOT NULL REFERENCES attempts,
    funding TEXT NOT NULL REFERENCES sources,
    amount TEXT NOT NULL, -- hexadecimal, because a bill may not fit a database integer
    disputed INTEGER NOT NULL, -- 1 if the id was already used for another bill
    PRIMARY KEY (id, key, funding, amount));
CREATE TABLE IF NOT EXISTS stated ( -- the largest claims that are not charges
    key TEXT NOT NULL REFERENCES attempts, funding TEXT NOT NULL REFERENCES sources,
    client INTEGER NOT NULL DEFAULT 0, billing INTEGER NOT NULL DEFAULT 0,
    unreviewed INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (key, funding));
"""


@dataclass(frozen=True)
class Proposal:
    """One attempt. The billing mode and the most it may use are always explicit."""

    key: str  # names this attempt; a retry needs a new one
    run: str  # attempts and fallbacks that share a per-run limit
    route: str
    access: str
    funding: str  # "cash" or the name of one grant
    maximum: int  # cents, or units of the allowance
    lasts: int  # seconds the attempt may take
    request: Optional[str] = None  # attempts that share the limit below, if any
    request_cents: Optional[int] = None

    def __post_init__(self):
        for name in ("key", "run", "route", "funding"):
            label(getattr(self, name), name)
        if self.access not in ACCESS:
            raise ValueError("unknown access")
        count(self.maximum, "maximum", 1)
        count(self.lasts, "lasts", 1)
        if (self.request is None) != (self.request_cents is None):
            raise ValueError("request and request_cents go together")
        if self.request is not None:
            label(self.request, "request")
            count(self.request_cents, "request_cents")


@dataclass(frozen=True)
class Decision:
    ok: bool
    reason: str

    def __bool__(self):
        return self.ok


def _month_start(now):
    return seconds(strftime("%Y-%m-01T00:00:00Z", gmtime(now)))


class Ledger:
    """Clients opened on the same file share one clock, policy and set of holds."""

    def __init__(self, path):
        self.path = str(path)
        with self._transaction() as db:
            for statement in SCHEMA.split(";"):
                db.execute(statement)

    @contextmanager
    def _transaction(self):
        # Take the write lock before reading a balance, so that two clients
        # cannot both spend it.
        with closing(sqlite3.connect(self.path, timeout=30)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            yield db

    # Trusted operator inputs

    def configure(self, text):
        """Replace the policy for every client. Existing holds and charges stay."""
        policy = parse_policy(text)
        with self._transaction() as db:
            for name, grant in policy.grants.items():
                db.execute("INSERT OR IGNORE INTO sources VALUES (?, ?, ?)", (name, grant.kind, grant.unit))
                db.execute("UPDATE sources SET kind = ?, unit = ? WHERE name = ? AND unit IS NULL",
                           (grant.kind, grant.unit, name))
                known = db.execute("SELECT kind, unit FROM sources WHERE name = ?", (name,)).fetchone()
                if tuple(known) != (grant.kind, grant.unit):
                    raise ValueError("grant %s was already used for another kind or unit" % name)
            db.execute("UPDATE ledger SET policy = ?", (text,))

    def advance(self, time):
        """Move the shared clock. Holds past their deadline lapse or become uncertain."""
        now = seconds(time)
        with self._transaction() as db:
            before = db.execute("SELECT now FROM ledger").fetchone()["now"]
            if before is not None and now < before:
                raise ValueError("the clock cannot move backwards")
            db.execute("UPDATE ledger SET now = ?", (now,))
            # `start` refuses a lapsed hold, so nothing can have been spent on it.
            db.execute("UPDATE attempts SET state = 'expired', closed = ? "
                       "WHERE state = 'reserved' AND deadline <= ?", (now, now))
            db.execute("UPDATE attempts SET state = 'uncertain' "
                       "WHERE state = 'started' AND deadline <= ?", (now,))

    def review(self, key, version):
        """Record that a person looked at a flagged attempt, which lifts its block.

        `version` comes from `attempt(key)`. If evidence arrived since then, or
        there is no flag, this returns False and changes nothing. Afterwards a
        statement may be lower than the ones already seen.
        """
        with self._transaction() as db:
            row = self._attempt(db, key)
            if row["flag"] is None or row["version"] != version:
                return False
            db.execute("UPDATE stated SET unreviewed = 0 WHERE key = ?", (key,))
            db.execute("UPDATE attempts SET flag = NULL WHERE key = ?", (key,))
            return True

    # One attempt

    def reserve(self, proposal):
        """Hold the maximum, or say why not. Asking again never holds twice."""
        with self._transaction() as db:
            now, policy = self._context(db)
            if proposal.request is not None:
                # Even a refused proposal can lower the limit of its request. None can raise it.
                db.execute("INSERT OR IGNORE INTO requests VALUES (?, ?)",
                           (proposal.request, proposal.request_cents))
                db.execute("UPDATE requests SET cents = min(cents, ?) WHERE request = ?",
                           (proposal.request_cents, proposal.request))
            row = db.execute("SELECT * FROM attempts WHERE key = ?", (proposal.key,)).fetchone()
            if row:
                if self._proposal(row) != proposal:
                    return Decision(False, "key_names_another_attempt")
                return Decision(row["state"] == "reserved", "already_" + row["state"])
            reason = self._refusal(db, now, policy, proposal)
            if reason:
                return Decision(False, reason)
            db.execute(
                "INSERT INTO attempts (key, run, route, access, funding, maximum, lasts, "
                "request, request_cents, state, deadline) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'reserved', ?)",
                astuple(proposal) + (now + proposal.lasts,))
            return Decision(True, "reserved")

    def start(self, key):
        """Grant permission once, against the current policy, just before the client runs."""
        with self._transaction() as db:
            now, policy = self._context(db)
            row = self._attempt(db, key)
            if row["state"] != "reserved":
                return Decision(False, "already_" + row["state"])
            proposal = self._proposal(row)
            reason = self._refusal(db, now, policy, proposal)
            if reason:
                return Decision(False, reason)
            db.execute("UPDATE attempts SET state = 'started', deadline = ? WHERE key = ?",
                       (now + proposal.lasts, key))
            return Decision(True, "started")

    def cancel(self, key):
        """Release a hold that never started. A started attempt needs `settle`."""
        with self._transaction() as db:
            now, _ = self._context(db)
            state = self._attempt(db, key)["state"]
            if state == "reserved":
                db.execute("UPDATE attempts SET state = 'cancelled', closed = ? WHERE key = ?", (now, key))
            elif state not in ("cancelled", "expired"):
                raise ValueError("a started attempt can only be settled")

    def finish(self, key, reported_cents: Optional[int] = None, unexpected_billing=False):
        """Confirm that the client has stopped. Nothing can settle before this.

        After a crash, call it once the process is known to be gone. A cost the
        client reports can raise the hold but never lower it. News of a higher
        cost reopens a settled attempt. A repeated report changes nothing,
        unless it is too large to store and so to recognize.
        """
        if reported_cents is not None and not is_count(reported_cents):
            raise ValueError("a reported cost must be a whole number of cents")
        with self._evidence(key) as (db, row):
            if row["state"] not in ("started", "uncertain", "settled"):
                self._dispute(db, row, "ran_without_start")
            elif row["state"] == "started":
                db.execute("UPDATE attempts SET state = 'uncertain' WHERE key = ?", (key,))
            if reported_cents is not None:
                funding = row["funding"] if self._kind(db, row["funding"]) in PAID else CASH
                known = db.execute("SELECT client FROM stated WHERE key = ? AND funding = ?",
                                   (key, funding)).fetchone()
                # An absurd report is capped at what can be stored, not dropped. Compare it
                # before that. Above the cap even a repeat is news, as it may be higher.
                if reported_cents > (known["client"] if known else 0):
                    self._claim(db, key, funding, client=min(reported_cents, MOST_TOTAL))
                    if reported_cents > self._charged(db, key).get(funding, 0):  # else the bills already said so
                        if row["state"] == "settled":
                            self._dispute(db, row, "reported_after_settlement")
                        self._compare(db, row, {funding: reported_cents})
            if unexpected_billing and row["finished"] != 2:
                self._dispute(db, row, "unexpected_billing")
            db.execute("UPDATE attempts SET finished = max(finished, ?) WHERE key = ?",
                       (2 if unexpected_billing else 1, key))
            return self._attempt(db, key)["state"]

    # Trusted billing evidence. It is recorded whatever the policy or state says.

    def charge(self, charge_id, key, funding, amount):
        """Record one billed charge of any size. Repeats are ignored."""
        label(charge_id, "charge id")
        label(funding, "funding")
        if not is_count(amount, 1):
            raise ValueError("a charge must be a whole number of at least 1")
        bill = (key, funding, format(amount, "x"))
        with self._evidence(key) as (db, row):
            seen = {tuple(other)[:3]: other["disputed"] for other in db.execute(
                "SELECT key, funding, amount, disputed FROM charges WHERE id = ?", (charge_id,))}
            if seen.get(bill) == 0:
                return row["state"]
            self._register(db, funding)
            db.execute("INSERT OR IGNORE INTO charges VALUES (?, ?, ?, ?, ?)",
                       (charge_id,) + bill + (1 if seen else 0,))
            if seen:
                # Only one of them can be right. Hold enough for all.
                self._dispute(db, row, "charge_id_conflict")
                return self._attempt(db, key)["state"]
            if row["state"] not in ("started", "uncertain"):
                self._dispute(db, row, "charged_while_" + row["state"])
            self._compare(db, row, self._charged(db, key))
            return self._attempt(db, key)["state"]

    def settle(self, key, totals: Mapping[str, int]):
        """Close a finished attempt when a final statement equals its recorded charges.

        `totals` maps each funding source to its final amount. `{}` states that
        nothing was charged. Returns the state, which is `settled` only on
        success. Otherwise the full hold stays, raised to any higher claim. A
        flagged attempt cannot settle, and a statement lower than an earlier
        one adds a flag.
        """
        for funding, amount in totals.items():
            label(funding, "funding")
            count(amount, "total", most=MOST_TOTAL)
        totals = {funding: amount for funding, amount in totals.items() if amount}
        with self._evidence(key) as (db, row):
            now, _ = self._context(db)
            earlier = db.execute("SELECT funding, unreviewed FROM stated WHERE key = ?", (key,)).fetchall()
            for funding, amount in totals.items():
                self._claim(db, key, funding, billing=amount, unreviewed=amount)
            if any(amount > totals.get(funding, 0) for funding, amount in earlier):
                self._dispute(db, row, "statement_lowered")
                self._compare(db, row, totals)
            elif totals != self._charged(db, key):
                if row["state"] not in ("started", "uncertain"):
                    self._dispute(db, row, "statement_changed")
                self._compare(db, row, totals)  # charges were compared when they arrived
            elif row["state"] == "uncertain" and row["finished"] and row["flag"] is None:
                # It ran until its deadline at the latest, even if the clock lags behind.
                db.execute("UPDATE attempts SET state = 'settled', closed = max(?, deadline) WHERE key = ?",
                           (now, key))
            return self._attempt(db, key)["state"]

    # Reports

    def attempt(self, key):
        """State, hold and charges of one attempt, and the version that `review` asks for."""
        with self._transaction() as db:
            row = self._attempt(db, key)
            return {"state": row["state"], "flag": row["flag"], "version": row["version"],
                    "charged": self._charged(db, key), "committed": self._committed(db, row)}

    def summary(self):
        """What counts against each limit now, holds included."""
        with self._transaction() as db:
            now, policy = self._context(db)
            report = {"month": strftime("%Y-%m", gmtime(now)), "paid_routes": policy.allow_paid_routes}
            for kind in PAID:
                report[kind] = {"committed": self._total(db, kind=kind, since=_month_start(now)),
                                "monthly_limit": policy.limits[kind].monthly}
            report["grants"] = {
                name: {"kind": grant.kind, "unit": grant.unit, "committed": self._total(db, funding=name),
                       "amount": grant.amount, "expired": grant.expires <= now}
                for name, grant in policy.grants.items()}
            report["flagged"] = [row["key"] for row in db.execute(
                "SELECT key FROM attempts WHERE flag IS NOT NULL ORDER BY key")]
            return report

    # Inside a transaction

    def _context(self, db):
        row = db.execute("SELECT now, policy FROM ledger").fetchone()
        if row["now"] is None or row["policy"] is None:
            raise ValueError("configure a policy and advance the clock first")
        return row["now"], parse_policy(row["policy"])

    def _attempt(self, db, key):
        row = db.execute("SELECT * FROM attempts WHERE key = ?", (key,)).fetchone()
        if row is None:
            raise ValueError("unknown attempt")
        return row

    @contextmanager
    def _evidence(self, key):
        with self._transaction() as db:
            self._context(db)
            row = self._attempt(db, key)
            db.execute("UPDATE attempts SET version = version + 1 WHERE key = ?", (key,))
            yield db, row

    def _register(self, db, funding):
        """Count a source that no policy has named as cash until one does."""
        db.execute("INSERT OR IGNORE INTO sources VALUES (?, ?, NULL)", (funding, CASH))

    def _proposal(self, row):
        return Proposal(*(row[name] for name in Proposal.__dataclass_fields__))

    def _kind(self, db, funding):
        return db.execute("SELECT kind FROM sources WHERE name = ?", (funding,)).fetchone()["kind"]

    def _refusal(self, db, now, policy, wanted):
        """Why this proposal may not go ahead, or None. Never suggests other funding."""
        route = policy.routes.get(wanted.route)
        if route is None:
            return "route_not_authorized"
        if route.access != wanted.access:
            return "access_mismatch"
        if wanted.funding not in route.funding:
            return "funding_not_authorized"
        kind = policy.kind(wanted.funding)
        if kind in PAID and not policy.allow_paid_routes:
            return "paid_routes_disabled"
        if wanted.maximum > route.funding[wanted.funding]:
            return "over_attempt_limit"
        # An anomaly stops its own route, and all paid work until someone has looked.
        if db.execute("SELECT 1 FROM attempts WHERE flag IS NOT NULL AND (route = ? OR ?)",
                      (wanted.route, kind in PAID)).fetchone():
            return "needs_review"

        def over(limit, **which):
            return self._total(db, skip=wanted.key, **which) + wanted.maximum > limit

        if kind != CASH:
            grant = policy.grants[wanted.funding]
            if wanted.route not in grant.routes:
                return "grant_not_eligible"
            if grant.expires <= now:
                return "grant_expired"
            if grant.expires < now + wanted.lasts:
                return "grant_expires_too_soon"
            if over(grant.amount, funding=wanted.funding):
                return "grant_exhausted"
        if kind != ALLOWANCE:
            if wanted.request is not None:
                limit = db.execute("SELECT cents FROM requests WHERE request = ?",
                                   (wanted.request,)).fetchone()["cents"]
                held = sum(self._total(db, skip=wanted.key, kind=paid, request=wanted.request) for paid in PAID)
                if held + wanted.maximum > limit:
                    return "over_request_limit"
            if over(policy.limits[kind].per_run, kind=kind, run=wanted.run):
                return "over_run_limit"
            if over(policy.limits[kind].monthly, kind=kind, since=_month_start(now)):
                return "over_monthly_limit"
        return None

    def _charged(self, db, key, disputed=False):
        """Recorded charges, with or without those that reuse an id."""
        amounts = {}
        for funding, amount in db.execute("SELECT funding, amount FROM charges WHERE key = ? AND disputed <= ? "
                                          "ORDER BY funding", (key, disputed)):
            amounts[funding] = amounts.get(funding, 0) + int(amount, 16)
        return amounts

    def _committed(self, db, row):
        """Charges once closed. Until then also disputed ones, and at least the maximum and any larger claim."""
        is_open = row["state"] in OPEN
        amounts = self._charged(db, row["key"], disputed=is_open)
        if is_open:
            claims = [tuple(claim) for claim in db.execute(
                "SELECT funding, max(client, billing) FROM stated WHERE key = ?", (row["key"],))]
            for funding, amount in claims + [(row["funding"], row["maximum"])]:
                amounts[funding] = max(amounts.get(funding, 0), amount)
        return amounts

    def _total(self, db, kind=None, funding=None, run=None, request=None, since=None, skip=None):
        """Committed amounts. With `since`, leave out attempts closed before it."""
        return sum(
            amount
            for row in db.execute("SELECT * FROM attempts").fetchall()
            if row["key"] != skip and run in (None, row["run"]) and request in (None, row["request"])
            and (since is None or row["closed"] is None or row["closed"] >= since)
            for name, amount in self._committed(db, row).items()
            if funding in (None, name) and kind in (None, self._kind(db, name)))

    def _claim(self, db, key, funding, client=0, billing=0, unreviewed=0):
        """Keep the largest claim of each sort."""
        self._register(db, funding)
        db.execute("INSERT OR IGNORE INTO stated (key, funding) VALUES (?, ?)", (key, funding))
        db.execute("UPDATE stated SET client = max(client, ?), billing = max(billing, ?), "
                   "unreviewed = max(unreviewed, ?) WHERE key = ? AND funding = ?",
                   (client, billing, unreviewed, key, funding))

    def _compare(self, db, row, totals):
        """Flag funding or amounts that nobody authorized."""
        for funding, amount in totals.items():
            if amount and funding != row["funding"]:
                self._flag(db, row["key"], "unexpected_funding")
            elif amount > row["maximum"]:
                self._flag(db, row["key"], "over_maximum")

    def _dispute(self, db, row, reason):
        """Flag an attempt, and restore its hold if that was released or never used."""
        self._flag(db, row["key"], reason)
        db.execute("UPDATE attempts SET state = 'uncertain', closed = NULL "
                   "WHERE key = ? AND state != 'started'", (row["key"],))

    def _flag(self, db, key, reason):
        db.execute("UPDATE attempts SET flag = ? WHERE key = ?", (reason, key))
