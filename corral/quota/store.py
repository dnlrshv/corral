"""Quota history and local planning state in the execution Store."""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from sqlite3 import Connection

from corral.execution.store import Store, canonical, digest
from corral.quota.resets import BankedReset, read_bank
from corral.quota.schema import QuotaError, iso, number, safe_alias, timestamp
from corral.quota.schema import validate_observation, validate_refusal

OBSERVATION = "quota.observation.v1"
REFUSAL = "quota.refusal.v1"
POLL_STATE = "quota.poll-state.v1"
ASSIGNMENT = "quota.assignment.v1"
COOLDOWN = "quota.cooldown.v1"
ADVICE = "quota.advice.v1"
BANK = "quota.bank.v1"
EXPECTED_RESET = "quota.expected-reset.v1"
RUN = "quota.run.v1"
MAX_ASSIGNMENTS = 5000
KEEP_RECORDS = timedelta(days=60)      # run and assignment records
OUTCOMES = ("accepted", "rejected", "partial")
_POOL_RANGE = "kind=? AND key>? AND key<?"


class NonMonotonicObservation(QuotaError):
    """A different observation would violate the append order for this pool."""


def _bounds(kind: str, pool: str) -> tuple[str, str, str]:
    pool = safe_alias(pool)
    # IDs cannot contain these two adjacent characters.
    return kind, pool + "!", pool + '"'


def _key(row: dict) -> str:
    return row["pool"] + "!" + timestamp(row["observed_at"]).isoformat(timespec="microseconds")


def pick_pool(targets: dict[str, float], shares: dict[str, float]) -> str | None:
    return min((pid for pid in targets if targets[pid] > 0),
               key=lambda pid: (shares.get(pid, 0.0) - targets[pid], -targets[pid], pid),
               default=None)


def open_store(path: Path, *, read_only: bool = False) -> Store:
    """The local Store; a state file created here is private to the user."""
    if not read_only:
        path.parent.mkdir(parents=True, exist_ok=True)
        os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))
    return Store(path, read_only=read_only)


class QuotaStore:
    def __init__(self, store: Store):
        self.store = store

    def append_observation(self, value: dict, *, skip_cached: bool = False,
                           allow_duplicate: bool = False) -> bool:
        """Reject non-increasing times atomically, with opt-in cache and replay handling."""
        row = validate_observation(value)
        key = _key(row)
        with self.store.transaction() as db:
            previous = db.execute(
                f"SELECT key FROM records WHERE {_POOL_RANGE} ORDER BY key DESC LIMIT 1",
                _bounds(OBSERVATION, row["pool"]),
            ).fetchone()
            if previous is not None and key <= previous[0]:
                if allow_duplicate:
                    existing = db.execute(
                        "SELECT value FROM records WHERE kind=? AND key=?", (OBSERVATION, key),
                    ).fetchone()
                    if existing is not None and existing[0] == canonical(row):
                        return False
                if skip_cached and row["confidence"] in {"cached", "unknown"}:
                    return False
                raise NonMonotonicObservation("observed_at must increase per pool")
            return self.store.put_once(OBSERVATION, key, row, db=db)

    def append_refusal(self, value: dict) -> bool:
        row = validate_refusal(value)
        return self.store.put_once(REFUSAL, _key(row) + "!" + row["constraint"], row)

    def bank_reset(self, pool: str, expires_at: datetime, count: int, now: datetime, *,
                   refills: tuple[str, ...] = (), gives_back: tuple[str, str] | None = None) -> None:
        pool = safe_alias(pool)
        credit = BankedReset(timestamp(iso(expires_at)), count, refills, gives_back)
        if credit.expires_at <= now:
            raise QuotaError("banking requires a future expiry")
        with self.store.transaction() as db:
            old = db.execute("SELECT value FROM records WHERE kind=? AND key=?", (BANK, pool)).fetchone()
            credits = {r.key: r for r in read_bank(json.loads(old[0])) if r.expires_at > now} if old else {}
            if credit.key in credits:
                credit = replace(credit, count=credits[credit.key].count + count)
            credits[credit.key] = credit
            data = [credits[key].to_json() for key in sorted(credits)]
            db.execute("INSERT OR REPLACE INTO records VALUES(?,?,?)", (BANK, pool, canonical(data)))

    def expect_reset(self, pool: str, at: datetime, now: datetime) -> None:
        pool = safe_alias(pool)
        if at <= now:
            raise QuotaError("expected reset must be in the future")
        row = {"at": iso(timestamp(iso(at))), "recorded_at": iso(timestamp(iso(now)))}
        with self.store.transaction() as db:
            db.execute("INSERT OR REPLACE INTO records VALUES(?,?,?)",
                       (EXPECTED_RESET, pool, canonical(row)))

    def clear_reset(self, pool: str, *, banked: bool) -> None:
        kind = BANK if banked else EXPECTED_RESET
        with self.store.transaction() as db:
            db.execute("DELETE FROM records WHERE kind=? AND key=?", (kind, safe_alias(pool)))

    def banked_resets(self) -> dict[str, list[BankedReset]]:
        return {pool: read_bank(value) for pool, value in self.store.records(BANK).items()}

    def expected_resets(self) -> dict[str, dict]:
        return self.store.records(EXPECTED_RESET)

    def history(self, pool: str, *, limit: int | None = None) -> list[dict]:
        """Observations newest first. Limit applies within the pool."""
        if limit is not None and (type(limit) is not int or limit < 0):
            raise QuotaError("history limit must be a non-negative integer")
        return self._history(OBSERVATION, pool, limit)

    def refusals(self, pool: str) -> list[dict]:
        """Refusal records newest first, including expired evidence."""
        return self._history(REFUSAL, pool, None)

    def _history(self, kind: str, pool: str, limit: int | None, *, db=None) -> list[dict]:
        if db is None:
            with self.store.transaction() as db:
                return self._history(kind, pool, limit, db=db)
        rows = db.execute(
            f"SELECT value FROM records WHERE {_POOL_RANGE} ORDER BY key DESC LIMIT ?",
            (*_bounds(kind, pool), -1 if limit is None else limit),
        ).fetchall()
        return [json.loads(row[0]) for row in rows]

    def latest_per_pool(self) -> dict[str, dict]:
        with self.store.transaction() as db:
            rows = db.execute(
                """SELECT value FROM records WHERE kind=? AND key IN (
                     SELECT MAX(key) FROM records WHERE kind=?
                     GROUP BY substr(key, 1, instr(key, '!') - 1)
                   ) ORDER BY key""",
                (OBSERVATION, OBSERVATION),
            ).fetchall()
        return {row["pool"]: row for (raw,) in rows if (row := json.loads(raw))}

    @staticmethod
    def assignment_size(size: float) -> float:
        size = number(size)
        if not 0 < size <= 1_000_000:
            raise QuotaError("assignment size must be within (0, 1e6]")
        return size

    def append_assignment(self, pool: str, size: float, at: datetime, *,
                          role: str | None = None, context: str | None = None) -> None:
        """Record routed work (estimated job size) for the controller's base shares."""
        size = self.assignment_size(size)
        row = {"pool": safe_alias(pool), "size": size, "at": iso(at),
               "role": safe_alias(role) if role else None,
               "context": safe_alias(context) if context else None}
        self.store.put_once(ASSIGNMENT, iso(at) + "!" + uuid.uuid4().hex, row)

    def append_cooldown(self, pool: str, until: datetime, at: datetime, *, db=None) -> None:
        """A pool-local block after a classified refusal (13.3); never a shared constraint."""
        row = {"pool": safe_alias(pool), "observed_at": iso(at), "until": iso(until)}
        self.store.put_once(COOLDOWN, safe_alias(pool) + "!" + iso(at) + "!" + uuid.uuid4().hex, row, db=db)

    def cooldowns(self, pool: str, *, db=None) -> list[dict]:
        return self._history(COOLDOWN, pool, None, db=db)

    def reserve(self, targets: dict[str, float] | Callable[[list[dict], Connection], dict[str, float]],
                *, job_id: str, attempt: int, size: float,
                role: str | None, context: str | None, at: datetime, params,
                write: bool = True, run: Callable[[str], dict] | None = None) -> str | None:
        """Atomically pick the pool with the largest target deficit and reserve it (13.3).

        Runs in one IMMEDIATE transaction, so concurrent callers on this host see each other's
        reservations. With ``write=False`` it only computes the pick (``--dry-run``).
        ``run`` builds the attempt record of the picked pool, stored with the reservation."""
        from corral.quota.engine import routed_shares

        size = self.assignment_size(size)
        with self.store.transaction() as db:
            if callable(targets):
                targets = targets(self._assignments(db), db)
            scoped = [json.loads(raw) for (raw,) in db.execute(
                """SELECT value FROM records WHERE kind=?
                   AND json_extract(value,'$.job_id') IS NOT NULL
                   AND json_extract(value,'$.role') IS ? AND json_extract(value,'$.context') IS ?
                   AND json_extract(value,'$.status') != 'cancelled'
                   ORDER BY key DESC LIMIT ?""",
                (ASSIGNMENT, role, context, MAX_ASSIGNMENTS))]
            shares = routed_shares(scoped, targets, params)
            pool = pick_pool(targets, shares)
            if write and pool is not None:
                row = {"pool": pool, "size": size, "at": iso(at), "role": role,
                       "context": context, "job_id": job_id, "attempt": attempt, "status": "running"}
                db.execute("INSERT INTO records VALUES(?,?,?)",
                           (ASSIGNMENT, f"{iso(at)}!{job_id}!{attempt}", canonical(row)))
                if run is not None:
                    db.execute("INSERT INTO records VALUES(?,?,?)",
                               (RUN, f"{iso(at)}!{job_id}!{attempt}", canonical(run(pool))))
                db.execute("DELETE FROM records WHERE kind IN (?,?) AND key<?",
                           (RUN, ASSIGNMENT, iso(at - KEEP_RECORDS)))
        return pool

    def set_reservation_status(self, job_id: str, attempt: int, status: str,
                               *, cooldown: tuple[datetime, datetime] | None = None,
                               run: dict | None = None) -> None:
        """Finish a reservation and, with ``run``, the end fields of its attempt record."""
        with self.store.transaction() as db:
            for row in self._update_attempt(db, ASSIGNMENT, job_id, attempt, {"status": status}):
                if cooldown is not None:
                    self.append_cooldown(row["pool"], *cooldown, db=db)
            if run is not None:
                self._update_attempt(db, RUN, job_id, attempt, run)

    @staticmethod
    def _update_attempt(db, kind: str, job_id: str, attempt: int, changes: dict) -> list[dict]:
        updated = []
        suffix = f"!{job_id}!{attempt}"       # keys are "<time>!<job>!<attempt>", so no JSON is read here
        for key, raw in db.execute(
                """SELECT key, value FROM records WHERE kind=? AND key IN (
                     SELECT key FROM records WHERE kind=? AND substr(key, ?)=?)""",
                (kind, kind, -len(suffix), suffix)).fetchall():
            row = json.loads(raw) | changes
            db.execute("UPDATE records SET value=? WHERE kind=? AND key=?", (canonical(row), kind, key))
            updated.append(row)
        return updated

    def append_outcome(self, job_id: str, attempt: int, outcome: str, at: datetime) -> None:
        """Record the caller's verdict on one attempt. Earlier verdicts stay; the last one counts."""
        if outcome not in OUTCOMES:
            raise QuotaError("unknown outcome")
        with self.store.transaction() as db:
            rows = self._update_attempt(db, RUN, job_id, attempt, {})
            if not rows:
                raise QuotaError("no recorded run with this job and attempt")
            outcomes = rows[0]["outcomes"] + [{"at": iso(at), "outcome": outcome}]
            self._update_attempt(db, RUN, job_id, attempt, {"outcomes": outcomes})

    def runs(self) -> list[dict]:
        """Attempt records, oldest first."""
        return list(self.store.records(RUN).values())

    def assignments(self) -> list[dict]:
        """The newest assignments, oldest first."""
        with self.store.transaction() as db:
            return self._assignments(db)

    @staticmethod
    def _assignments(db) -> list[dict]:
        rows = db.execute("SELECT value FROM records WHERE kind=? ORDER BY key DESC LIMIT ?",
                          (ASSIGNMENT, MAX_ASSIGNMENTS)).fetchall()
        return [json.loads(row[0]) for row in reversed(rows)]

    def save_advice(self, scope: str, as_of: datetime, targets: dict[str, float], *,
                    expires_at: str, blocked: list[str], planning_horizons: dict | None = None) -> None:
        """Remember the last published advice per request scope, for damping and holding."""
        state = {"as_of": iso(as_of), "expires_at": iso(timestamp(expires_at)),
                 "targets": {safe_alias(k): float(v) for k, v in targets.items()},
                 "blocked": sorted(safe_alias(pool) for pool in blocked)}
        if planning_horizons:
            state["planning_horizons"] = planning_horizons
        with self.store.transaction() as db:
            row = db.execute("SELECT value FROM records WHERE kind=? AND key=?",
                             (ADVICE, scope)).fetchone()
            # Never let a slower, older call overwrite a newer publication.
            if row and timestamp(json.loads(row[0])["as_of"]) > as_of:
                return
            db.execute("INSERT OR REPLACE INTO records VALUES(?,?,?)",
                       (ADVICE, scope, canonical(state)))

    def shorten_advice(self, scope: str, as_of: str, expires_at: str) -> None:
        """Move the stored deadline earlier, only if ``as_of`` is still the stored publication."""
        with self.store.transaction() as db:
            row = db.execute("SELECT value FROM records WHERE kind=? AND key=?",
                             (ADVICE, scope)).fetchone()
            if not row:
                return
            state = json.loads(row[0])
            if state["as_of"] != as_of or timestamp(expires_at) >= timestamp(state["expires_at"]):
                return
            state["expires_at"] = iso(timestamp(expires_at))
            db.execute("UPDATE records SET value=? WHERE kind=? AND key=?",
                       (canonical(state), ADVICE, scope))

    def last_advice(self, scope: str) -> dict | None:
        with self.store.transaction() as db:
            row = db.execute("SELECT value FROM records WHERE kind=? AND key=?",
                             (ADVICE, scope)).fetchone()
        return json.loads(row[0]) if row else None

    def latest_per_collector_pool(self) -> list[dict]:
        with self.store.transaction() as db:
            rows = db.execute(
                """SELECT value FROM records WHERE kind=? AND key IN (
                     SELECT MAX(key) FROM records WHERE kind=?
                     GROUP BY substr(key, 1, instr(key, '!') - 1), json_extract(value, '$.collector')
                   ) ORDER BY key""",
                (OBSERVATION, OBSERVATION),
            ).fetchall()
        return [json.loads(raw) for (raw,) in rows]

    def claim_poll(
        self, source: tuple, now: datetime, interval: timedelta, *, force: bool = False
    ) -> tuple[bool, dict | None]:
        """Reserve a poll interval across CLI processes, even if the request fails.

        The source is non-secret configuration, hashed to avoid storing local paths
        or credential variable names. A crash leaves a reservation until the next
        interval. No SQLite write lock is held during provider I/O. With ``force=True``,
        finished cooldowns are bypassed atomically, while active in-flight claims
        (``sample is None``) remain guarded until their crash-recovery bound.
        """
        key = digest(source)
        with self.store.transaction() as db:
            old = db.execute("SELECT value FROM records WHERE kind=? AND key=?",
                             (POLL_STATE, key)).fetchone()
            state = json.loads(old[0]) if old else None
            if state is not None and now < timestamp(state["next_at"]):
                if not force or state.get("sample") is None:
                    return False, None if force else state["sample"]
            self._save_poll(db, key, now, interval, None)
            return True, None

    def record_poll(self, source: tuple, now: datetime, diagnostic: str | None) -> None:
        """Record the latest live poll outcome for a non-cached collector."""
        key = digest(source)
        sample = {"observed_at": iso(now), "diagnostic": diagnostic, "data": None}
        with self.store.transaction() as db:
            old = db.execute("SELECT value FROM records WHERE kind=? AND key=?",
                             (POLL_STATE, key)).fetchone()
            if old is not None:
                prev = json.loads(old[0]).get("sample")
                if prev is not None and timestamp(prev["observed_at"]) > now:
                    return
            self._save_poll(db, key, now, timedelta(0), sample)

    def poll_sample(self, source: tuple) -> dict | None:
        key = digest(source)
        with self.store.transaction() as db:
            row = db.execute("SELECT value FROM records WHERE kind=? AND key=?",
                             (POLL_STATE, key)).fetchone()
        if not row:
            return None
        return json.loads(row[0]).get("sample")

    def clear_poll(self, source: tuple) -> None:
        key = digest(source)
        with self.store.transaction() as db:
            db.execute("DELETE FROM records WHERE kind=? AND key=?", (POLL_STATE, key))

    def finish_poll(self, source: tuple, now: datetime, interval: timedelta, sample: dict) -> None:
        key = digest(source)
        with self.store.transaction() as db:
            row = db.execute("SELECT value FROM records WHERE kind=? AND key=?",
                             (POLL_STATE, key)).fetchone()
            if row and json.loads(row[0])["started_at"] == iso(now):
                self._save_poll(db, key, now, interval, sample)

    @staticmethod
    def _save_poll(db, key: str, now: datetime, interval: timedelta, sample: dict | None) -> None:
        state = {"started_at": iso(now), "next_at": iso(now + interval), "sample": sample}
        db.execute("INSERT OR REPLACE INTO records VALUES(?,?,?)", (POLL_STATE, key, canonical(state)))
