"""Local banked reset plans, separate from provider observations."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from corral.quota.schema import MAX_ITEMS, QuotaError, fields, iso, reset_count, safe_alias, timestamp


@dataclass(frozen=True)
class BankedReset:
    expires_at: datetime
    count: int
    refills: tuple[str, ...] = ()  # Empty means a full reset.
    gives_back: tuple[str, str] | None = None  # Target weekly constraint, source scoped constraint.

    def __post_init__(self) -> None:
        timestamp(iso(self.expires_at))
        if not reset_count(self.count):
            raise QuotaError("banking requires a positive count")
        refills = tuple(sorted(map(safe_alias, self.refills)))
        if len(refills) > MAX_ITEMS or len(refills) != len(set(refills)):
            raise QuotaError("invalid reset refill constraints")
        object.__setattr__(self, "refills", refills)
        if self.gives_back is not None:
            target, source = map(safe_alias, self.gives_back)
            if source not in refills or target in refills:
                raise QuotaError("--gives-back must point from a refilled constraint to a non-refilled one")
            object.__setattr__(self, "gives_back", (target, source))

    @property
    def key(self) -> tuple:
        return self.expires_at, self.refills, self.gives_back or ()

    def to_json(self) -> dict:
        return {
            "expires_at": iso(self.expires_at), "count": self.count,
            **({"refills": list(self.refills)} if self.refills else {}),
            **({"gives_back": list(self.gives_back)} if self.gives_back else {}),
        }


def read_bank(value: list[dict] | dict[str, int]) -> list[BankedReset]:
    if isinstance(value, dict):  # Before scoped resets, each timestamp mapped to a count.
        return [BankedReset(timestamp(at), count) for at, count in value.items()]
    resets = []
    for raw in value:
        row = fields(raw, {"expires_at", "count"}, {"refills", "gives_back"})
        resets.append(BankedReset(timestamp(row["expires_at"]), row["count"],
                                  row.get("refills", ()), row.get("gives_back")))
    return resets
