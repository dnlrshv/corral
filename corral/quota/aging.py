"""Read-time confidence labels. No extrapolation or change to the stored sample."""

from dataclasses import dataclass
from datetime import datetime

from corral.quota.schema import CONFIDENCES, QuotaError, number, timestamp


@dataclass(frozen=True)
class Aging:
    cached: float = 5 * 60
    estimated: float = 30 * 60
    stale: float = 120 * 60
    unknown: float = 48 * 3600

    @classmethod
    def from_engine(cls, engine: object) -> "Aging":
        raw = engine if isinstance(engine, dict) else {}

        def seconds(key: str, multiplier: int, default: float) -> float:
            return number(raw[key]) * multiplier if key in raw else default

        defaults = cls()
        estimated = seconds("stale_after_minutes", 60, defaults.estimated)
        unknown = seconds("unknown_after_hours", 3600, defaults.unknown)
        aging = cls(
            seconds("cached_after_minutes", 60, min(defaults.cached, estimated)),
            estimated,
            seconds("stale_label_after_minutes", 60, max(
                estimated, min(defaults.stale, (estimated + unknown) / 2)
            )),
            unknown,
        )
        if not 0 <= aging.cached <= aging.estimated <= aging.stale <= aging.unknown < float("inf"):
            raise QuotaError("quota aging thresholds must be non-negative and ordered")
        return aging

    def snapshot(self, observation: dict, now: datetime) -> dict:
        age = max(0.0, (now - timestamp(observation["observed_at"])).total_seconds())
        confidence = max(
            CONFIDENCES.index(observation["confidence"]),
            sum(age >= threshold for threshold in (
                self.cached, self.estimated, self.stale, self.unknown
            )),
        )
        return {**observation, "age_seconds": age, "effective_confidence": CONFIDENCES[confidence]}
