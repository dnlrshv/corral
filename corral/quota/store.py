"""Append-only quota observations and refusals in the execution Store."""

from __future__ import annotations

import json
from datetime import datetime, timedelta

from corral.execution.store import Store, canonical, digest
from corral.quota.schema import QuotaError, iso, safe_alias, timestamp
from corral.quota.schema import validate_observation, validate_refusal

OBSERVATION = "quota.observation.v1"
REFUSAL = "quota.refusal.v1"
POLL_STATE = "quota.poll-state.v1"
_POOL_RANGE = "kind=? AND key>? AND key<?"


def _bounds(kind: str, pool: str) -> tuple[str, str, str]:
    pool = safe_alias(pool)
    # IDs cannot contain these two adjacent characters.
    return kind, pool + "!", pool + '"'


def _key(row: dict) -> str:
    return row["pool"] + "!" + timestamp(row["observed_at"]).isoformat(timespec="microseconds")


class QuotaStore:
    def __init__(self, store: Store):
        self.store = store

    def append_observation(self, value: dict, *, skip_cached: bool = False) -> bool:
        """Reject non-increasing times atomically, or skip a reused cached reading."""
        row = validate_observation(value)
        key = _key(row)
        with self.store.transaction() as db:
            previous = db.execute(
                f"SELECT key FROM records WHERE {_POOL_RANGE} ORDER BY key DESC LIMIT 1",
                _bounds(OBSERVATION, row["pool"]),
            ).fetchone()
            if previous is not None and key <= previous[0]:
                if skip_cached and row["confidence"] in {"cached", "unknown"}:
                    return False
                raise QuotaError("observed_at must increase per pool")
            return self.store.put_once(OBSERVATION, key, row, db=db)

    def append_refusal(self, value: dict) -> bool:
        row = validate_refusal(value)
        return self.store.put_once(REFUSAL, _key(row) + "!" + row["constraint"], row)

    def history(self, pool: str, *, limit: int | None = None) -> list[dict]:
        """Observations newest first. Limit applies within the pool."""
        if limit is not None and (type(limit) is not int or limit < 0):
            raise QuotaError("history limit must be a non-negative integer")
        return self._history(OBSERVATION, pool, limit)

    def refusals(self, pool: str) -> list[dict]:
        """Refusal records newest first, including expired evidence."""
        return self._history(REFUSAL, pool, None)

    def _history(self, kind: str, pool: str, limit: int | None) -> list[dict]:
        with self.store.transaction() as db:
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

    def claim_poll(self, source: tuple, now: datetime, interval: timedelta) -> tuple[bool, dict | None]:
        """Reserve a poll interval across CLI processes, even if the request fails.

        The source is non-secret configuration, hashed to avoid storing local paths
        or credential variable names. A crash leaves a reservation until the next
        interval. No SQLite write lock is held during provider I/O.
        """
        key = digest(source)
        with self.store.transaction() as db:
            old = db.execute("SELECT value FROM records WHERE kind=? AND key=?",
                             (POLL_STATE, key)).fetchone()
            state = json.loads(old[0]) if old else None
            if state is not None and now < timestamp(state["next_at"]):
                return False, state["sample"]
            self._save_poll(db, key, now, interval, None)
            return True, None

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
