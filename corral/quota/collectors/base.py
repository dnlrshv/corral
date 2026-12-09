"""Plugin contract and shared normalization."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Protocol

from corral.quota.config import Pool, QuotaConfig
from corral.quota.schema import SCHEMA_VERSION, Diagnostic, QuotaError, iso
from corral.quota.schema import validate_constraint, validate_observation
from corral.quota.store import QuotaStore


class Collector(Protocol):
    def probe(self) -> Diagnostic | None:
        """Local readiness only. None means ready."""
        ...

    def collect(self) -> list[dict]:
        """Return schema-v1 observations, never raw provider data."""
        ...


class CollectorError(Exception):
    def __init__(self, code: Diagnostic, retry_after: timedelta | None = None):
        super().__init__(code.value)
        self.code = code
        self.retry_after = retry_after


def observation(pool: Pool, at: datetime, *, confidence: str = "live",
                diagnostic: Diagnostic | None = None, constraints: list[dict] | None = None,
                balance: dict | None = None, collector: str | None = None,
                reset_credits: dict | None = None) -> dict:
    return validate_observation({
        "schema_version": SCHEMA_VERSION, "observed_at": iso(at),
        "collector": collector or pool.collector.name, "pool": pool.id, "kind": pool.kind,
        "confidence": confidence, "diagnostic": diagnostic.value if diagnostic else None,
        "constraints": constraints or [], "balance": balance,
        **({"reset_credits": reset_credits} if reset_credits is not None else {}),
    })


@dataclass(frozen=True)
class Window:
    selectors: tuple[str, ...]
    label: str
    reading: dict


def window(selectors: tuple[str, ...], label: str, pct: float, resets_at: str | None,
           minutes: int | None, provider_exhausted: object = None, *,
           used_percent_of_weekly: float | None = None) -> Window:
    reading = {"id": "window", "pct_used": pct, "resets_at": resets_at, "window_minutes": minutes}
    if type(provider_exhausted) is bool:
        reading["provider_exhausted"] = provider_exhausted
    if used_percent_of_weekly is not None:
        reading["used_percent_of_weekly"] = used_percent_of_weekly
    normalized = validate_constraint(reading)
    del normalized["id"]
    return Window(selectors, label, normalized)


class Provider(ABC):
    def __init__(self, pools: list[Pool], config: QuotaConfig, store: QuotaStore | None, now: datetime):
        self.pools = pools
        self.config = config
        self.store = store
        self.now = now
        self.options = pools[0].collector.options
        self.timeout = pools[0].collector.timeout

    def probe(self) -> Diagnostic | None:
        return None

    @abstractmethod
    def collect(self) -> list[dict]:
        ...

    def failure(self, code: Diagnostic, *, at: datetime | None = None) -> list[dict]:
        return [observation(pool, at or self.now, confidence="unknown", diagnostic=code)
                for pool in self.pools]


class WindowProvider(Provider):
    def map_windows(self, pool: Pool, windows: list[Window]) -> list[dict]:
        matches: dict[str, dict] = {}
        mapping = pool.collector.windows
        for item in windows:
            if mapping:
                ids = {mapping[key] for key in item.selectors if key in mapping}
            else:
                ids = {cid for cid in pool.constraints
                       if cid in item.selectors or cid.rsplit(":", 1)[-1] == item.label}
            if len(ids) > 1 or ids & matches.keys():
                raise QuotaError("ambiguous quota window mapping")
            for cid in ids:
                reading = dict(item.reading, id=cid)
                if reading["window_minutes"] is None:
                    reading["window_minutes"] = self.config.constraints[cid]
                matches[cid] = reading
        return [matches[cid] for cid in pool.constraints if cid in matches]

    def readings(self, windows: list[Window], *, at: datetime | None = None, cached: bool = False,
                 diagnostic: Diagnostic | None = None, reset_credits: dict | None = None) -> list[dict]:
        results = []
        for pool in self.pools:
            observed_at = at or self.now
            try:
                constraints = self.map_windows(pool, windows)
                if not constraints:
                    raise CollectorError(Diagnostic.NO_QUOTA_DATA)
                results.append(observation(
                    pool, observed_at, confidence="cached" if cached else "live",
                    constraints=constraints, diagnostic=diagnostic, reset_credits=reset_credits,
                ))
            except (QuotaError, CollectorError) as exc:
                code = exc.code if isinstance(exc, CollectorError) else Diagnostic.PARSE_ERROR
                results.append(observation(pool, observed_at, confidence="unknown", diagnostic=code))
        return results
