"""Pure quota engine: burn estimates, pace ratios and pool weights (spec section 6).

Everything here is a deterministic function of observations, refusals, assignments, reset plans,
configuration and ``now``. Nothing reads the clock, the network or the Store.
Percentages are on the 0-100 scale; burn rates are percentage points per hour.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from statistics import median
from typing import Any, Iterable

from corral.quota.aging import Aging
from corral.quota.config import Pool, QuotaConfig
from corral.quota.resets import BankedReset
from corral.quota.schema import CONFIDENCES, QuotaError, iso, number, timestamp, weekly_share

SHORT_WINDOW_MAX_MINUTES = 360
IDLE_PCT = 0.5  # at or below this % used, a window without a reset time is idle
MONTH_MINUTES = 30 * 1440
_EPS = 1e-9


@dataclass(frozen=True)
class EngineParams:
    """Tunables from ``quota.yaml`` ``engine:``. Defaults follow the spec."""

    lambda_: float = 0.2
    gamma_base: float = 0.5
    gamma_max: float = 1.0
    gamma_ramp_fraction: float = 0.25
    gamma_fade: float = 0.25
    eta: float = 0.5
    m_soft_clip: float = 10.0
    a_min: float = 0.05
    borrow_delta_floor: float = 0.2
    share_half_life_active_hours: float = 24.0
    share_idle_gap_hours: float = 1.0
    blend_hours: float = 3.0
    plateau_pct: float = 99.5
    min_fit_minutes: float = 30.0
    prior_epochs: int = 3
    damping_memory_minutes: float = 60.0
    damping_tick_minutes: float = 15.0
    bank_nudge_hours: float = 24.0
    bank_redeem_pct: float = 90.0

    _KEYS = {
        "lambda": "lambda_", "gamma_base": "gamma_base", "gamma_max": "gamma_max",
        "gamma_ramp_fraction": "gamma_ramp_fraction", "gamma_fade": "gamma_fade", "eta": "eta",
        "m_soft_clip": "m_soft_clip", "a_min": "a_min",
        "borrow_delta_floor": "borrow_delta_floor",
        "share_half_life_active_hours": "share_half_life_active_hours",
        "share_idle_gap_hours": "share_idle_gap_hours", "blend_hours": "blend_hours",
        "plateau_pct": "plateau_pct", "min_fit_minutes": "min_fit_minutes",
        "prior_epochs": "prior_epochs", "damping_memory_minutes": "damping_memory_minutes",
        "damping_tick_minutes": "damping_tick_minutes",
        "bank_nudge_hours": "bank_nudge_hours", "bank_redeem_pct": "bank_redeem_pct",
    }

    @classmethod
    def from_engine(cls, engine: object) -> "EngineParams":
        raw = engine if isinstance(engine, dict) else {}
        values: dict[str, Any] = {}
        for key, attr in cls._KEYS.items():
            if key in raw:
                values[attr] = int(number(raw[key])) if attr == "prior_epochs" else number(raw[key])
        params = cls(**values)
        checks = (
            0 <= params.lambda_ <= 1, 0 <= params.gamma_base <= params.gamma_max <= 4,
            0 < params.gamma_ramp_fraction <= 1, 0 < params.gamma_fade <= 4,
            0 < params.eta <= 1, params.m_soft_clip > 1, 0 <= params.a_min <= 1,
            0 <= params.borrow_delta_floor <= 4, params.share_half_life_active_hours > 0,
            params.share_idle_gap_hours > 0, params.blend_hours > 0,
            0 < params.plateau_pct <= 100, params.min_fit_minutes > 0, params.prior_epochs >= 0,
            0 <= params.damping_tick_minutes <= params.damping_memory_minutes,
            params.bank_nudge_hours >= 0, 0 <= params.bank_redeem_pct <= 100,
        )
        if not all(checks):
            raise QuotaError("invalid quota engine parameter")
        return params


def soft_clip(m: float, bound: float) -> float:
    """Order-preserving clip of a positive ratio into (1/bound, bound)."""
    if math.isnan(m):
        return 1.0
    if m <= 0:
        return 1.0 / bound
    if math.isinf(m):
        return bound
    limit = math.log(bound)
    return math.exp(limit * math.tanh(math.log(m) / limit))


# --------------------------------------------------------------------------- burn


@dataclass(frozen=True)
class Burn:
    rate: float | None          # pct points per hour, None when unknown
    source: str                 # epoch | blend | prior | window-average | none
    spread: float               # relative uncertainty, 0..1
    samples: int = 0


def _epoch_key(resets_at: str | None) -> str | None:
    if resets_at is None:
        return None
    moment = timestamp(resets_at)
    # Providers jitter resets_at by sub-second amounts within one window.
    return iso((moment + timedelta(seconds=30)).replace(second=0, microsecond=0))


def _hours(delta: timedelta) -> float:
    return delta.total_seconds() / 3600


def _capped(observation: dict, plateau: float) -> bool:
    return any(item["pct_used"] >= plateau for item in observation["constraints"])


Run = list[tuple[datetime, float]]


def _runs(history: list[dict], constraint_id: str, plateau: float) -> list[tuple[str | None, Run]]:
    """Contiguous uncapped sample runs for one constraint, oldest first.

    A run breaks at an epoch change, at a capped observation (the constraint or one it
    depends on was exhausted, so the interval says nothing about demand), and, when the
    provider gives no reset time, at a drop in usage (an unannounced reset).
    """
    by_time = {}
    for observation in history:
        for item in observation["constraints"]:
            if item["id"] == constraint_id:
                at = timestamp(observation["observed_at"])
                # Pools sharing a constraint report the same reading: one sample per instant.
                by_time[at] = (at, float(item["pct_used"]), _epoch_key(item.get("resets_at")),
                               _capped(observation, plateau))
                break
    rows = sorted(by_time.values(), key=lambda row: row[0])
    runs: list[tuple[str | None, Run]] = []
    current: Run = []
    epoch: str | None = None
    for at, pct, key, capped in rows:
        reset_drop = key is None and current and pct < current[-1][1] - 0.05
        if capped or key != epoch or reset_drop:
            if current:
                runs.append((epoch, current))
            current = []
            epoch = key
            if capped:
                continue
        current.append((at, pct))
    if current:
        runs.append((epoch, current))
    return runs


def _theil_sen(runs: list[Run]) -> tuple[float, float]:
    """Median pairwise slope (pct/h) within runs, and a relative spread from the slope MAD."""
    slopes = []
    for run in runs:
        points = run[-64:]
        for i in range(len(points)):
            for j in range(i + 1, len(points)):
                dt = _hours(points[j][0] - points[i][0])
                if dt > _EPS:
                    slopes.append((points[j][1] - points[i][1]) / dt)
    if not slopes:
        return 0.0, 1.0
    slope = median(slopes)
    if len(slopes) < 3:
        return max(slope, 0.0), 0.5
    mad = median(abs(value - slope) for value in slopes)
    spread = 1.0 if slope <= _EPS else min(1.0, mad / slope)
    return max(slope, 0.0), spread


def _span(runs: list[Run]) -> float:
    return sum(_hours(run[-1][0] - run[0][0]) for run in runs if len(run) >= 2)


def estimate_burn(history: list[dict], constraint_id: str, latest: dict, at: datetime,
                  window_minutes: int | None, params: EngineParams) -> Burn:
    """Burn of one constraint: current-epoch fit, blended with a prior (spec 6.2).

    ``latest`` is the constraint reading taken at ``at`` (its observation time)."""
    runs = _runs(history, constraint_id, params.plateau_pct)
    current = _epoch_key(latest.get("resets_at"))
    if current is None:
        live = [run for key, run in runs[-1:] if key is None]
    else:
        live = [run for key, run in runs if key == current]
    samples = sum(len(run) for run in live)
    span = _span(live)
    fit = _theil_sen(live) if span * 60 >= params.min_fit_minutes else None

    prior = None
    completed: dict[str, list[Run]] = {}
    for key, run in runs:
        if key is not None and key != current:
            completed.setdefault(key, []).append(run)
    rates = []
    for key in sorted(completed, reverse=True):
        epoch_runs = [run for run in completed[key] if len(run) >= 2]
        duration = _span(epoch_runs)
        if duration * 60 >= params.min_fit_minutes:
            rise = sum(run[-1][1] - run[0][1] for run in epoch_runs)
            rates.append(max(0.0, rise / duration))
        if len(rates) >= params.prior_epochs:
            break
    if rates:
        prior = median(rates)
    elif latest.get("resets_at") and window_minutes:
        start = timestamp(latest["resets_at"]) - timedelta(minutes=window_minutes)
        elapsed = _hours(at - start)
        if elapsed * 60 >= params.min_fit_minutes and latest["pct_used"] < params.plateau_pct:
            prior = max(0.0, latest["pct_used"] / elapsed)

    if fit is not None:
        rate, spread = fit
        if prior is None:
            return Burn(rate, "epoch", spread, samples)
        weight = min(1.0, span / params.blend_hours)
        source = "epoch" if weight >= 1 else "blend"
        return Burn(weight * rate + (1 - weight) * prior, source,
                    weight * spread + (1 - weight) * 0.5, samples)
    if prior is not None:
        return Burn(prior, "prior" if rates else "window-average", 0.5, samples)
    return Burn(None, "none", 1.0, samples)


# --------------------------------------------------------------------------- state


@dataclass(frozen=True)
class ConstraintState:
    id: str
    short: bool
    pct_used: float
    resets_at: datetime | None
    window_minutes: int | None
    burn: Burn
    blocked_until: datetime | None
    rolled_over: bool = False
    confidence: str = "live"
    horizon_at: datetime | None = None
    horizon_source: str = "scheduled"
    hours_to_horizon: float | None = None
    pace_ratio: float | None = None     # raw m = R / (b*T + q)
    projected_left_pct: float | None = None
    exhausts_at: datetime | None = None
    used_percent_of_weekly: float = 0.0
    planned_give_back_pct: float = 0.0
    give_back_until: datetime | None = None

    @property
    def remaining(self) -> float:
        return max(0.0, 100.0 - self.pct_used)

    @property
    def planning_remaining(self) -> float:
        return self.remaining + self.planned_give_back_pct

    @property
    def label(self) -> str:
        return self.id.rsplit(":", 1)[-1]

    def to_json(self) -> dict:
        return {
            "id": self.id, "pct_used": round(self.pct_used, 3),
            "resets_at": iso(self.resets_at) if self.resets_at else None,
            "horizon_at": iso(self.horizon_at) if self.horizon_at else None,
            "horizon_source": self.horizon_source,
            "burn_pct_per_h": None if self.burn.rate is None else round(self.burn.rate, 4),
            "burn_source": self.burn.source,
            "need_pct_per_h": (round(self.planning_remaining / self.hours_to_horizon, 4)
                               if self.hours_to_horizon else None),
            "pace_ratio": None if self.pace_ratio is None else (
                round(self.pace_ratio, 4) if math.isfinite(self.pace_ratio) else "inf"),
            "projected_left_at_reset_pct": (None if self.projected_left_pct is None
                                            else round(self.projected_left_pct, 2)),
            "exhausts_at": iso(self.exhausts_at) if self.exhausts_at else None,
            "blocked_until": iso(self.blocked_until) if self.blocked_until else None,
            "confidence": self.confidence, "rolled_over": self.rolled_over,
            **({"planned_give_back_pct": round(self.planned_give_back_pct, 3)}
               if self.planned_give_back_pct else {}),
        }

    def plan_until(self, at: datetime | None, source: str, now: datetime, queued: float) -> ConstraintState:
        hours = _hours(at - now) if at is not None else None
        rate = self.burn.rate
        remaining = self.planning_remaining
        projected = None if rate is None or hours is None else remaining - rate * hours - queued
        exhausts = None
        if projected is not None and projected < 0 and rate and rate > _EPS:
            exhausts = now + timedelta(hours=max(0.0, remaining - queued) / rate)
        return replace(self, horizon_at=at, horizon_source=source, hours_to_horizon=hours,
                       pace_ratio=_ratio(remaining, rate, hours, queued),
                       projected_left_pct=projected, exhausts_at=exhausts)


@dataclass(frozen=True)
class PoolState:
    pool: Pool
    confidence: str
    constraints: tuple[ConstraintState, ...]
    m_long: float                       # soft-clipped
    a_5h: float
    binding: ConstraintState | None
    blocked_until: datetime | None
    delta: float
    warnings: tuple[str, ...] = ()
    bank_nudges: tuple[str, ...] = ()

    @property
    def known(self) -> bool:
        return self.confidence != "unknown"

    def to_json(self) -> dict:
        return {
            "pool": self.pool.id, "confidence": self.confidence,
            "pace_ratio": round(self.m_long, 4), "a_5h": round(self.a_5h, 4),
            "binding": self.binding.id if self.binding else None,
            "blocked_until": iso(self.blocked_until) if self.blocked_until else None,
            "constraints": [item.to_json() for item in self.constraints],
            "warnings": list(self.warnings),
        }


def _window(config: QuotaConfig, item: dict) -> int | None:
    return item.get("window_minutes") or config.constraints.get(item["id"])


def _ratio(remaining: float, burn: float | None, hours: float | None, queued: float) -> float | None:
    if remaining <= _EPS:
        return 0.0                      # known zero headroom, even without a burn or reset time
    if hours is None:
        return None
    if burn is None:
        return None
    use = burn * hours + queued
    return math.inf if use <= _EPS else remaining / use


def _at(observation: dict) -> datetime:
    return timestamp(observation["observed_at"])


def _item(observation: dict, constraint_id: str) -> dict:
    return next(item for item in observation["constraints"] if item["id"] == constraint_id)


def _exhaustion_block(rows: list[dict], constraint_id: str, now: datetime) -> datetime | None:
    """A provider-confirmed exhaustion holds until that window's reset.

    Only a newer explicit ``provider_exhausted: false`` for that same window (or a later one)
    clears it earlier. Readings without the flag, or clearances of an earlier window, do not.
    """
    blocked = None
    for observation in rows:
        item = _item(observation, constraint_id)
        flag = item.get("provider_exhausted")
        resets = timestamp(item["resets_at"]) if item.get("resets_at") else None
        if flag is True and resets is not None:
            # A lagging report of an earlier window cannot shorten an active block.
            blocked = resets if blocked is None else max(blocked, resets)
        elif flag is False and blocked is not None and resets is not None \
                and resets >= blocked - timedelta(minutes=1):
            # Only a clearance for the same (or a later) window lifts the block; a lagging
            # report about an earlier window says nothing about the current one.
            blocked = None
    return blocked if blocked is not None and blocked > now else None


def _refusal_block(refusals: Iterable[dict], now: datetime) -> datetime | None:
    active = [timestamp(r["until"]) for r in refusals if timestamp(r["until"]) > now]
    return max(active) if active else None


def constraint_state(config: QuotaConfig, rows: list[dict], constraint_id: str, now: datetime,
                     params: EngineParams, aging: Aging, refusals: Iterable[dict],
                     queued: float = 0.0) -> ConstraintState:
    """State of one constraint from every observation that reports it (oldest first)."""
    latest_obs = rows[-1]
    item = _item(latest_obs, constraint_id)
    labelled = aging.snapshot(latest_obs, now)
    confidence = labelled["effective_confidence"]
    age_hours = labelled["age_seconds"] / 3600
    window = _window(config, item)
    short = window is not None and window <= SHORT_WINDOW_MAX_MINUTES
    burn = estimate_burn(rows, constraint_id, item, _at(latest_obs), window, params)
    pct = float(item["pct_used"])
    resets_at = timestamp(item["resets_at"]) if item.get("resets_at") else None
    rolled = False
    if resets_at is not None and resets_at <= now:
        if window is None:
            # The window ended and its length is unknown: wait for a fresh reading.
            resets_at, confidence = None, "unknown"
        else:
            # Start a fresh epoch from the prior; never extrapolate through a reset.
            length = timedelta(minutes=window)
            while resets_at <= now:
                resets_at += length
            pct, rolled = 0.0, True
            confidence = max(confidence, "estimated", key=CONFIDENCES.index)
            burn = Burn(burn.rate, "prior" if burn.rate is not None else "none",
                        max(burn.spread, 0.5), burn.samples)
    elif confidence in ("estimated", "stale") and burn.rate is not None:
        pct = min(100.0, pct + burn.rate * age_hours)

    blocks = [moment for moment in (
        _refusal_block((r for r in refusals if r["constraint"] == constraint_id), now),
        _exhaustion_block(rows, constraint_id, now),
    ) if moment is not None]
    horizon, source = resets_at, "scheduled"
    if resets_at is None and window is not None and confidence != "unknown" and pct <= IDLE_PCT:
        # An idle rolling window (it starts on first use, so the provider reports no reset):
        # treat it as a fresh window starting now, with no burn yet, so unused quota counts as
        # unused instead of "on pace".
        horizon, source = now + timedelta(minutes=window), "idle-window"
        if burn.rate is None:
            burn = Burn(0.0, "idle", 0.5, burn.samples)
    state = ConstraintState(constraint_id, short, pct, resets_at, window, burn,
                            max(blocks) if blocks else None, rolled, confidence)
    if not rolled and confidence != "unknown" and "used_percent_of_weekly" in item:
        try:
            state = replace(state, used_percent_of_weekly=weekly_share(item["used_percent_of_weekly"]))
        except QuotaError:
            pass  # An invalid optional share from stored data cannot hide the reading or its block.
    return state.plan_until(horizon, source, now, queued)


def active_expectation(config: QuotaConfig, expectation: dict | None, constraint_ids: Iterable[str],
                       by_constraint: dict[str, list[dict]], now: datetime) -> datetime | None:
    """Ignore an expectation after its time or newer evidence of a long-window reset."""
    if not expectation or (at := timestamp(expectation["at"])) <= now:
        return None
    recorded = timestamp(expectation["recorded_at"])
    for cid in constraint_ids:
        newer = None
        for row in reversed(by_constraint.get(cid, ())):
            observed = _at(row)
            if observed > now:
                continue
            item = _item(row, cid)
            epoch = _epoch_key(item.get("resets_at"))
            if newer is not None and observed < newer[0]:
                _, new_epoch, new_pct, window = newer
                # A later epoch is evidence even if the pool has already burned through
                # more quota. A usage drop also works for providers without reset stamps.
                if window is not None and window > SHORT_WINDOW_MAX_MINUTES:
                    if epoch and new_epoch and new_epoch > epoch:
                        return None
                    if new_pct < item["pct_used"] - 0.05:
                        return None
            if observed <= recorded:
                break
            if newer is None or observed < newer[0]:
                newer = (observed, epoch, item["pct_used"], _window(config, item))
    return at


def _bank_nudges(expiry: datetime | None, binding: ConstraintState | None, now: datetime,
                 params: EngineParams) -> tuple[str, ...]:
    if expiry is None:
        return ()
    nudges = []
    hours = _hours(expiry - now)
    if hours <= params.bank_nudge_hours:
        guidance = (f"use the remaining {binding.remaining:g}%, then redeem it" if binding
                    else "check remaining quota before redeeming it")
        nudges.append(f"banked reset expires in {hours:.1f}h: {guidance}")
    if binding and binding.pct_used >= params.bank_redeem_pct:
        nudges.append(f"{binding.pct_used:g}% used and a banked reset is available: redeem it now")
    return tuple(nudges)


def _scoped_nudges(credits: list[BankedReset], states: list[ConstraintState], refusals: list[dict],
                   now: datetime, params: EngineParams) -> tuple[str, ...]:
    blocked = {item.id for item in states if item.blocked_until}
    blocked.update(row["constraint"] for row in refusals if timestamp(row["until"]) > now)
    nudges = []
    for credit in credits:
        name = "Scoped"
        donor = None
        if credit.gives_back:
            donor = credit.gives_back[1]
            label = donor.rsplit(":", 1)[-1].removeprefix("weekly-").removesuffix("-weekly")
            name = (label[:1].upper() + label[1:]) or name
        labels = " and ".join(
            f"the {name} allowance" if cid == donor else cid.rsplit(":", 1)[-1]
            for cid in credit.refills
        )
        scope = f"{name} reset"
        hours = _hours(credit.expires_at - now)
        if hours <= params.bank_nudge_hours:
            nudges.append(f"{scope} expires in {hours:.1f}h — refills {labels}")
        if blocked.intersection(credit.refills) or any(
            item.id in credit.refills and item.confidence != "unknown"
            and item.pct_used >= params.bank_redeem_pct for item in states
        ):
            nudges.append(f"{scope} available — refills {labels} "
                          f"(expires {credit.expires_at.date().isoformat()}); redeem it now")
    return tuple(nudges)


def _plan_constraint(state: ConstraintState, scoped: list[BankedReset], full_expiry: datetime | None,
                     expected: datetime | None, states: dict[str, ConstraintState],
                     now: datetime, queued: float) -> ConstraintState:
    # If dates tie, prefer the provider window's horizon, then an expected reset, then a banked one.
    at, source = state.horizon_at, state.horizon_source
    for when, kind in ((expected, "expected"), (full_expiry, "banked")):
        if when is not None and (at is None or when < at):
            at, source = when, kind

    # Each scoped reading describes a single amount of usage. Extra credits cannot
    # return it twice. A weekly epoch known to have ended cannot have a refund yet.
    shares = {}
    for credit in scoped:  # sorted earliest first
        if state.id in credit.refills and (at is None or credit.expires_at < at):
            at, source = credit.expires_at, "banked"
        if (not credit.gives_back or state.resets_at is None or credit.expires_at >= state.resets_at
                or state.rolled_over or state.confidence == "unknown"):
            continue
        target, donor = credit.gives_back
        if target == state.id and donor in states and states[donor].used_percent_of_weekly > 0:
            shares.setdefault(donor, (states[donor].used_percent_of_weekly, credit.expires_at))
    if shares:
        amount = min(state.pct_used, sum(share for share, _ in shares.values()))
        if amount > 0:
            state = replace(state, planned_give_back_pct=amount,
                            give_back_until=min(until for _, until in shares.values()))
    return state.plan_until(at, source, now, queued) if at != state.horizon_at or shares else state


def pool_state(config: QuotaConfig, pool: Pool, own: list[dict], by_constraint: dict[str, list[dict]],
               refusals: list[dict], now: datetime, params: EngineParams, aging: Aging,
               queued: dict[str, float] | None = None,
               cache: dict[str, ConstraintState] | None = None, *,
               banked: list[BankedReset] | None = None, expectation: dict | None = None) -> PoolState:
    """State of one pool. Shared constraints use every pool's readings of that constraint;
    ``cache`` computes each constraint once however many pools share it."""
    own = sorted(_valid_rows(own), key=_at)
    warnings = []
    if own and own[-1]["diagnostic"] is not None:
        warnings.append(f"last collection reported {own[-1]['diagnostic']}")
    reported = own[-1].get("reset_credits", {}).get("expires_at", []) if own else []
    full_expiries = [timestamp(at) for at in reported]
    scoped = []
    configured = set(pool.constraints)
    for credit in banked or ():
        if not credit.refills:
            full_expiries.append(credit.expires_at)
        elif credit.expires_at > now and set(credit.refills + (credit.gives_back or ())) <= configured:
            scoped.append(credit)
    scoped.sort(key=lambda credit: credit.key)
    expiry = min((at for at in full_expiries if at > now), default=None)
    expected = active_expectation(config, expectation, pool.constraints, by_constraint, now)
    cache = {} if cache is None else cache
    readings = {}
    for cid in pool.constraints:
        if not by_constraint.get(cid):
            continue
        if cid not in cache:
            cache[cid] = constraint_state(config, by_constraint[cid], cid, now, params, aging,
                                          refusals, (queued or {}).get(cid, 0.0))
        readings[cid] = cache[cid]
    states = [_plan_constraint(state, scoped, expiry, expected, readings, now,
                               (queued or {}).get(state.id, 0.0)) for state in readings.values()]
    if states:
        confidence = min((s.confidence for s in states), key=CONFIDENCES.index)
    elif own:
        confidence = aging.snapshot(own[-1], now)["effective_confidence"]
    else:
        confidence = "unknown"
    for item in states:
        if item.confidence in ("estimated", "stale"):
            warnings.append(f"{item.label} reading is {item.confidence}"
                            + (" (window reset since)" if item.rolled_over else ""))
        elif item.confidence == "unknown":
            warnings.append(f"{item.label}: no recent reading")
    if confidence == "unknown":
        warnings.append("no recent reading")
    blocked = _refusal_block(refusals, now)  # a refusal blocks even before any reading
    for item in states:
        if item.blocked_until and (blocked is None or item.blocked_until > blocked):
            blocked = item.blocked_until

    known = [s for s in states if s.confidence != "unknown"]
    longs = [s for s in known if not s.short and s.pace_ratio is not None]
    if not known:
        m_long, a_5h, binding = 1.0, 1.0, None
    else:
        binding = min(longs, key=lambda s: s.pace_ratio) if longs else None
        m_long = soft_clip(binding.pace_ratio, params.m_soft_clip) if binding else 1.0
        a_5h = 1.0
        for item in known:
            if not item.short:
                continue
            if item.remaining <= _EPS:
                factor = params.a_min
            elif item.pace_ratio is None:
                factor = 1.0
            else:
                factor = max(_EPS, min(1.0, item.pace_ratio))
            a_5h = min(a_5h, factor)
        if binding is None and any(not s.short for s in known):
            warnings.append("burn rate not yet known")
    delta = params.borrow_delta_floor
    if binding is not None:
        delta = max(delta, binding.burn.spread)
    nudge_window = binding or min(known, key=lambda item: item.remaining, default=None)
    nudges = _bank_nudges(expiry, nudge_window, now, params) + _scoped_nudges(scoped, states, refusals, now, params)
    return PoolState(pool, confidence, tuple(states), m_long, a_5h, binding, blocked, delta,
                     tuple(warnings) + nudges, nudges)


def _row_ok(row: dict, constraint_id: str | None = None) -> bool:
    """A stored row whose timestamps can still be evaluated (bounded since M2): its
    ``observed_at`` and, when given, that one constraint's reset time."""
    try:
        _at(row)
        if constraint_id is not None:
            item = _item(row, constraint_id)
            if item.get("resets_at") is not None:
                timestamp(item["resets_at"])
    except (QuotaError, ValueError, OverflowError, KeyError, TypeError, StopIteration):
        return False
    return True


def _valid_rows(rows: list[dict]) -> list[dict]:
    return [row for row in rows if _row_ok(row)]


def _unknown(pool: Pool, warning: str, params: EngineParams,
             blocked: datetime | None = None) -> PoolState:
    return PoolState(pool, "unknown", (), 1.0, 1.0, None, blocked, params.borrow_delta_floor,
                     (warning,))


# --------------------------------------------------------------------------- shares


def routed_shares(assignments: list[dict], pools: Iterable[str], params: EngineParams,
                  context: str | None = None) -> dict[str, float]:
    """Decayed share of routed work per pool, on an active-hours clock (spec 6.3 step 3).

    With ``context``, only work recorded for that context (or with no context) counts.

    Gaps between assignments longer than ``share_idle_gap_hours`` count only up to that
    gap, so a night or a workday away does not erase the controller's memory.
    """
    wanted = set(pools)
    rows = sorted((timestamp(a["at"]), a["pool"], float(a["size"])) for a in assignments
                  if a["pool"] in wanted and a.get("status") != "cancelled"
                  and (context is None or a.get("context") in (None, context)))
    if not rows:
        return {pool: 0.0 for pool in wanted}
    gap = timedelta(hours=params.share_idle_gap_hours)
    active_at = []
    clock = 0.0
    for index, (at, _, _) in enumerate(rows):
        if index:
            clock += _hours(min(at - rows[index - 1][0], gap))
        active_at.append(clock)
    totals = {pool: 0.0 for pool in wanted}
    for (at, pool, size), active in zip(rows, active_at):
        totals[pool] += size * 0.5 ** ((clock - active) / params.share_half_life_active_hours)
    whole = sum(totals.values())
    return {pool: (value / whole if whole > 0 else 0.0) for pool, value in totals.items()}


# --------------------------------------------------------------------------- allocation


@dataclass
class Request:
    role: str | None = None
    context: str | None = None
    repo: str | None = None
    pin: str | None = None


@dataclass
class Allocation:
    context: str | None
    raw: dict[str, float]
    targets: dict[str, float]
    borrowing: set[str] = field(default_factory=set)
    eligible: list[str] = field(default_factory=list)
    blocked: dict[str, datetime] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    reasons: dict[str, str] = field(default_factory=dict)
    gamma_eff: float = 0.0
    mode: str = "separated"


def effective_mode(config: QuotaConfig, request: Request) -> str:
    """Pooled or separated (13.1); a repository exception beats the global mode."""
    return config.mode_by_repository.get((request.repo or "").casefold(), config.mode)


def resolve_context(config: QuotaConfig, request: Request) -> str | None:
    if request.context:
        return request.context
    if request.repo and request.repo in config.contexts:
        return config.contexts[request.repo]
    return config.default_context


def preference(config: QuotaConfig, role: str | None, pool: str) -> float:
    prefs = config.role_preferences if isinstance(config.role_preferences, dict) else {}
    table = prefs.get(role) if role else None
    if not isinstance(table, dict) or pool not in table:
        return 1.0
    value = number(table[pool])
    if value < 0:
        raise QuotaError("role preference must be non-negative")
    return value


def _priors(pools: list[Pool]) -> dict[str, float]:
    weights = {pool.id: (pool.prior_weight or 1.0) for pool in pools}
    total = sum(weights.values())
    return {key: value / total for key, value in weights.items()} if total else {}


def allocate(config: QuotaConfig, states: dict[str, PoolState], now: datetime,
             params: EngineParams, request: Request, shares: dict[str, float] | None = None,
             previous: dict[str, float] | None = None,
             candidates: set[str] | None = None) -> Allocation:
    """Target shares for one request (spec 6.3-6.5, 13). Shares always sum to 1.

    ``candidates`` restricts the pools before allocation (``corral quota run`` passes the
    launchable, authorized ones), so targets are computed over runnable pools only."""
    context = resolve_context(config, request)
    mode = effective_mode(config, request)
    allocation = Allocation(context, {}, {}, mode=mode)
    pools = [config.pools[pid] for pid in config.pools if pid in states
             and (candidates is None or pid in candidates)]
    eligible = [p for p in pools if preference(config, request.role, p.id) > 0
                and p.repositories.permits(request.repo)]
    if request.pin:
        if request.pin not in config.pools:
            raise QuotaError("pinned pool is not configured")
        eligible = [p for p in pools if p.id == request.pin and p.repositories.permits(request.repo)]
        if not eligible:
            allocation.warnings.append("pinned pool is not eligible for this repository")
    allocation.eligible = [p.id for p in eligible]
    for pool in eligible:
        state = states[pool.id]
        if state.blocked_until:
            allocation.blocked[pool.id] = state.blocked_until
        for warning in state.warnings:
            allocation.warnings.append(f"{pool.id}: {warning}")
    available = [p for p in eligible if p.id not in allocation.blocked]
    if not available:
        if eligible:
            allocation.warnings.append("every eligible pool is blocked by a provider refusal")
        return allocation
    if request.pin:
        allocation.raw = allocation.targets = {request.pin: 1.0}
        return allocation

    priors = _priors(available)
    actual = shares or {}
    base = {p.id: max(actual.get(p.id, 0.0), params.lambda_ * priors[p.id]) for p in available}

    def home(pool: Pool) -> bool:
        if mode == "pooled":
            return True                      # pooled: every account is home (13.1)
        homes = config.accounts.get(pool.account, ())
        return context is None or not homes or context in homes

    subscriptions = [p for p in available if p.kind != "metered"]
    metered = [p for p in available if p.kind == "metered"]
    home_subs = [p for p in subscriptions if home(p)]
    borrow_subs = [p for p in subscriptions if not home(p)]
    fallback_borrow = not home_subs and bool(borrow_subs)
    if fallback_borrow:
        allocation.warnings.append("borrowed_without_surplus: no home pool is available")

    # Reset-proximity bias over known, available subscription pools (spec 6.3 step 4).
    known = [p for p in subscriptions if states[p.id].known and states[p.id].binding is not None
             and states[p.id].binding.hours_to_horizon is not None]
    bias = {p.id: 1.0 for p in available}
    if known:
        # Unknown pools count as on pace (m' = 1), which keeps the abundance bias off.
        min_m = min(states[p.id].m_long for p in subscriptions)
        fade = min(1.0, max(0.0, (min_m - 1.0) / params.gamma_fade))
        soonest = min(known, key=lambda p: states[p.id].binding.hours_to_horizon)
        binding = states[soonest.id].binding
        t_min = max(binding.hours_to_horizon, _EPS)
        w_min = (binding.window_minutes or MONTH_MINUTES) / 60
        u = min(1.0, max(0.0, 1.0 - t_min / (params.gamma_ramp_fraction * w_min)))
        gamma = fade * (params.gamma_base + (params.gamma_max - params.gamma_base) * u)
        allocation.gamma_eff = gamma
        if gamma > 0:
            for p in known:
                t_a = max(states[p.id].binding.hours_to_horizon, _EPS)
                bias[p.id] = (t_min / t_a) ** gamma

    weights: dict[str, float] = {}
    for p in home_subs + (borrow_subs if fallback_borrow else []):
        state = states[p.id]
        weights[p.id] = (base[p.id] * state.m_long * state.a_5h * bias[p.id]
                         * preference(config, request.role, p.id))
    if not fallback_borrow and borrow_subs:
        s_ref = sum(base[p.id] for p in home_subs) / len(home_subs)
        # Pools that share a donor's binding constraint share one surplus: the group gets it
        # once (at its best availability) and splits it by each pool's availability.
        groups: dict[tuple[str, str], list[Pool]] = {}
        for p in borrow_subs:
            binding = states[p.id].binding
            key = ("constraint", binding.id) if binding is not None else ("pool", p.id)
            groups.setdefault(key, []).append(p)
        for members in groups.values():
            total_a = sum(states[p.id].a_5h for p in members)
            best_a = max(states[p.id].a_5h for p in members)
            for p in members:
                state = states[p.id]
                surplus = max(0.0, state.m_long - 1.0 - state.delta) if state.known else 0.0
                part = state.a_5h / total_a if total_a > _EPS else 1.0 / len(members)
                # No reset bias here: the surplus already reflects how soon the donor resets.
                weights[p.id] = (s_ref * surplus * best_a * part
                                 * preference(config, request.role, p.id))
                allocation.borrowing.add(p.id)
    if metered:
        sub_ids = [p.id for p in subscriptions]
        s_sub = sum(base[pid] for pid in sub_ids)
        if sub_ids and s_sub > 0:
            m_bar = sum(base[pid] * states[pid].m_long * states[pid].a_5h for pid in sub_ids) / s_sub
        else:
            m_bar = 0.0
        price = _priors(metered)
        paid_now = sum(actual.get(p.id, 0.0) for p in metered)
        if not sub_ids:
            for p in metered:
                weights[p.id] = max(actual.get(p.id, 0.0), priors[p.id]) * price[p.id]
        else:
            # One aggregate paid share: the larger of today's paid split and the unsustained
            # overflow, scaled by how far subscriptions are from pace, then split by today's
            # paid split (or by price rank when nothing is paid yet).
            overflow = max(0.0, 1.0 - m_bar) * s_sub
            factor = params.m_soft_clip if m_bar <= _EPS else min(params.m_soft_clip, 1.0 / m_bar)
            paid = max(paid_now, overflow) * factor
            for p in metered:
                split = actual.get(p.id, 0.0) / paid_now if paid_now > _EPS else price[p.id]
                weights[p.id] = paid * split * preference(config, request.role, p.id)

    total = sum(weights.values())
    if total <= _EPS:
        allocation.warnings.append("no eligible pool has spare capacity; spreading by prior")
        weights = {p.id: priors[p.id] for p in available if p.kind != "metered"} or \
            {p.id: priors[p.id] for p in available}
        total = sum(weights.values())
    raw = {pid: value / total for pid, value in weights.items()}
    allocation.raw = raw
    # Damp from the actual routed split when there is one (spec 6.3 step 6), otherwise from
    # the last published target (advice-only use has no routing records).
    routed = {pid: actual.get(pid, 0.0) for pid in raw}
    baseline = routed if sum(routed.values()) > _EPS else previous
    allocation.targets = damp(raw, baseline, params.eta)
    return allocation


def damp(raw: dict[str, float], baseline: dict[str, float] | None, eta: float) -> dict[str, float]:
    """Move at most ``eta`` of the way from ``baseline`` (projected onto ``raw``'s pools)."""
    if not baseline:
        return dict(raw)
    start = {pid: baseline.get(pid, 0.0) for pid in raw}
    total = sum(start.values())
    if total <= _EPS:
        return dict(raw)
    start = {pid: value / total for pid, value in start.items()}
    # Damping smooths moves between pools with a target; it never revives a pool the
    # allocator set to zero (no surplus to borrow, or no weight at all).
    moved = {pid: (start[pid] + eta * (value - start[pid])) if value > 0 else 0.0
             for pid, value in raw.items()}
    total = sum(moved.values())
    return {pid: value / total for pid, value in moved.items()} if total > _EPS else dict(raw)


def constraint_histories(histories: dict[str, list[dict]], now: datetime) -> dict[str, list[dict]]:
    """Usable constraint readings in chronological order, including shared readings."""
    by_constraint: dict[str, dict[tuple, dict]] = {}
    for pid, rows in histories.items():
        for observation in rows:
            for item in observation["constraints"]:
                by_constraint.setdefault(item["id"], {})[(pid, observation["observed_at"])] = observation
    ordered: dict[str, list[dict]] = {}
    for cid, rows in by_constraint.items():
        # Skip rows that can no longer be evaluated (e.g. stored before timestamps were bounded).
        valid = [(_at(row), row) for row in rows.values() if _row_ok(row, cid)]

        def tie(pair: tuple) -> tuple:
            # Equal times: an active exhaustion sorts last (the conservative reading wins),
            # then the reading of the later window.
            item = _item(pair[1], cid)
            resets = timestamp(item["resets_at"]) if item.get("resets_at") else None
            active = item.get("provider_exhausted") is True and resets is not None and resets > now
            return pair[0], active, resets or pair[0]

        valid.sort(key=tie)
        ordered[cid] = [row for _, row in valid]
    return ordered


def all_states(config: QuotaConfig, histories: dict[str, list[dict]],
               refusals: dict[str, list[dict]], now: datetime, params: EngineParams,
               aging: Aging, cooldowns: dict[str, list[dict]] | None = None, *,
               banked: dict[str, list[BankedReset]] | None = None,
               expected: dict[str, dict] | None = None) -> dict[str, PoolState]:
    """Shared readings and blocks apply to every pool using the constraint.
    Reset planning inputs and cooldowns apply only to their own pool."""
    ordered = constraint_histories(histories, now)
    shared_refusals = [row for rows in refusals.values() for row in rows]
    states = {}
    cache: dict[str, ConstraintState] = {}
    for pid, pool in config.pools.items():
        mine = [r for r in shared_refusals if r["constraint"] in pool.constraints or r["pool"] == pid]
        try:
            states[pid] = pool_state(config, pool, histories.get(pid, []), ordered, mine,
                                     now, params, aging, cache=cache, banked=(banked or {}).get(pid),
                                     expectation=(expected or {}).get(pid))
        except (QuotaError, ValueError, OverflowError, KeyError, TypeError):
            # Keep any active refusal even when the readings cannot be evaluated.
            states[pid] = _unknown(pool, "stored readings could not be evaluated", params,
                                   _safe_refusal_block(mine, now))
    return with_cooldowns(states, histories, cooldowns or {}, now)


def with_cooldowns(states: dict[str, PoolState], histories: dict[str, list[dict]],
                   cooldowns: dict[str, list[dict]], now: datetime) -> dict[str, PoolState]:
    result = states.copy()
    for pid, local in cooldowns.items():
        if not local:
            continue
        # A newer live reading supersedes the local guess. Cached/error rows
        # and readings on other pools (even sharing a constraint) do not.
        fresh = [_at(row) for row in histories.get(pid, [])
                 if row.get("confidence") == "live" and _row_ok(row)
                 and (row.get("balance") is not None or any(
                     item.get("pct_used") is not None or item.get("provider_exhausted") is True
                     for item in row.get("constraints") or () if isinstance(item, dict)))]
        latest = max((moment for moment in fresh if moment <= now), default=None)
        cooldown = _safe_refusal_block(local, now, since=latest)
        if cooldown is not None:
            state = states[pid]
            until = max(cooldown, state.blocked_until) if state.blocked_until else cooldown
            result[pid] = replace(state, blocked_until=until,
                                  warnings=state.warnings + ("cooling down after a quota refusal",))
    return result


def _safe_refusal_block(refusals: list[dict], now: datetime, *,
                        since: datetime | None = None) -> datetime | None:
    active = []
    for refusal in refusals:
        try:
            if since is not None and timestamp(refusal["observed_at"]) < since:
                continue
            until = timestamp(refusal["until"])
        except (QuotaError, KeyError, TypeError):
            continue
        if until > now:
            active.append(until)
    return max(active) if active else None
