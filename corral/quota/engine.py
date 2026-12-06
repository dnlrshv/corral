"""Pure quota engine: burn estimates, pace ratios and pool weights (spec section 6).

Everything here is a deterministic function of observations, refusals, assignments,
configuration and ``now``. Nothing reads the clock, the network or the Store.
Percentages are on the 0-100 scale; burn rates are percentage points per hour.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from statistics import median
from typing import Any, Iterable

from corral.quota.aging import Aging
from corral.quota.config import Pool, QuotaConfig
from corral.quota.schema import QuotaError, iso, number, timestamp

SHORT_WINDOW_MAX_MINUTES = 360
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


def _series(history: list[dict], constraint_id: str) -> list[tuple[datetime, float, str | None, bool]]:
    """(time, pct, epoch, pool_capped) oldest first for one constraint."""
    rows = []
    for observation in history:
        for item in observation["constraints"]:
            if item["id"] == constraint_id:
                rows.append((timestamp(observation["observed_at"]), float(item["pct_used"]),
                             _epoch_key(item.get("resets_at")), observation))
                break
    rows.sort(key=lambda row: row[0])
    return rows


def _theil_sen(points: list[tuple[datetime, float]]) -> tuple[float, float]:
    """Median pairwise slope (pct/h) and a relative spread from the slope MAD."""
    points = points[-64:]
    slopes = []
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


def estimate_burn(history: list[dict], constraint_id: str, latest: dict, at: datetime,
                  window_minutes: int | None, params: EngineParams) -> Burn:
    """Burn of one constraint: current-epoch fit, blended with a prior (spec 6.2).

    ``latest`` is the constraint reading taken at ``at`` (its observation time)."""
    series = _series(history, constraint_id)
    current = _epoch_key(latest.get("resets_at"))
    usable = [(t, pct) for t, pct, epoch, obs in series
              if epoch == current and not _capped(obs, params.plateau_pct)]
    fit = None
    span = 0.0
    if len(usable) >= 2:
        span = _hours(usable[-1][0] - usable[0][0])
        if span * 60 >= params.min_fit_minutes:
            fit = _theil_sen(usable)

    prior = None
    epochs: dict[str, list[tuple[datetime, float]]] = {}
    for t, pct, epoch, obs in series:
        if epoch is not None and epoch != current and not _capped(obs, params.plateau_pct):
            epochs.setdefault(epoch, []).append((t, pct))
    rates = []
    for epoch in sorted(epochs, reverse=True):
        points = epochs[epoch]
        if len(points) >= 2:
            duration = _hours(points[-1][0] - points[0][0])
            if duration * 60 >= params.min_fit_minutes:
                rates.append(max(0.0, (points[-1][1] - points[0][1]) / duration))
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
            return Burn(rate, "epoch", spread, len(usable))
        weight = min(1.0, span / params.blend_hours)
        source = "epoch" if weight >= 1 else "blend"
        return Burn(weight * rate + (1 - weight) * prior, source,
                    weight * spread + (1 - weight) * 0.5, len(usable))
    if prior is not None:
        return Burn(prior, "prior" if rates else "window-average", 0.5, len(usable))
    return Burn(None, "none", 1.0, len(usable))


# --------------------------------------------------------------------------- state


@dataclass(frozen=True)
class ConstraintState:
    id: str
    short: bool
    pct_used: float
    resets_at: datetime | None
    window_minutes: int | None
    hours_to_reset: float | None
    burn: Burn
    pace_ratio: float | None            # raw m = R / (b*T + q)
    projected_left_pct: float | None
    exhausts_at: datetime | None
    blocked_until: datetime | None
    rolled_over: bool = False

    @property
    def remaining(self) -> float:
        return max(0.0, 100.0 - self.pct_used)

    @property
    def label(self) -> str:
        return self.id.rsplit(":", 1)[-1]

    def to_json(self) -> dict:
        return {
            "id": self.id, "pct_used": round(self.pct_used, 3),
            "resets_at": iso(self.resets_at) if self.resets_at else None,
            "burn_pct_per_h": None if self.burn.rate is None else round(self.burn.rate, 4),
            "burn_source": self.burn.source,
            "need_pct_per_h": (round(self.remaining / self.hours_to_reset, 4)
                               if self.hours_to_reset else None),
            "pace_ratio": None if self.pace_ratio is None else (
                round(self.pace_ratio, 4) if math.isfinite(self.pace_ratio) else "inf"),
            "projected_left_at_reset_pct": (None if self.projected_left_pct is None
                                            else round(self.projected_left_pct, 2)),
            "exhausts_at": iso(self.exhausts_at) if self.exhausts_at else None,
            "blocked_until": iso(self.blocked_until) if self.blocked_until else None,
        }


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
    if burn is None or hours is None:
        return None
    use = burn * hours + queued
    if use <= _EPS:
        return math.inf if remaining > 0 else 1.0
    return remaining / use


def constraint_state(config: QuotaConfig, history: list[dict], latest_obs: dict, item: dict,
                     now: datetime, params: EngineParams, *, age_hours: float, extrapolate: bool,
                     refusals: Iterable[dict], queued: float = 0.0) -> ConstraintState:
    window = _window(config, item)
    short = window is not None and window <= SHORT_WINDOW_MAX_MINUTES
    burn = estimate_burn(history, item["id"], item, timestamp(latest_obs["observed_at"]),
                         window, params)
    pct = float(item["pct_used"])
    resets_at = timestamp(item["resets_at"]) if item.get("resets_at") else None
    rolled = False
    if resets_at is not None and resets_at <= now:
        # The window reset after the reading: start a fresh epoch, never extrapolate through.
        length = timedelta(minutes=window or MONTH_MINUTES)
        while resets_at <= now:
            resets_at += length
        pct, rolled = 0.0, True
        burn = Burn(burn.rate, "prior" if burn.rate is not None else "none", max(burn.spread, 0.5))
    elif extrapolate and burn.rate is not None:
        pct = min(100.0, pct + burn.rate * age_hours)

    hours = _hours(resets_at - now) if resets_at is not None else None
    remaining = max(0.0, 100.0 - pct)
    m = _ratio(remaining, burn.rate, hours, queued)
    projected = None if burn.rate is None or hours is None else remaining - burn.rate * hours - queued
    exhausts = None
    if projected is not None and projected < 0 and burn.rate and burn.rate > _EPS:
        exhausts = now + timedelta(hours=max(0.0, remaining - queued) / burn.rate)

    blocked = None
    for refusal in refusals:
        until = timestamp(refusal["until"])
        if refusal["constraint"] == item["id"] and until > now and (blocked is None or until > blocked):
            blocked = until
    if (item.get("provider_exhausted") is True and not rolled and resets_at is not None
            and latest_obs["confidence"] in ("live", "cached") and age_hours * 60 < 30):
        blocked = max(blocked, resets_at) if blocked else resets_at
    return ConstraintState(item["id"], short, pct, resets_at, window, hours, burn, m, projected,
                           exhausts, blocked, rolled)


def pool_state(config: QuotaConfig, pool: Pool, history: list[dict], refusals: list[dict],
               now: datetime, params: EngineParams, aging: Aging,
               queued: dict[str, float] | None = None) -> PoolState:
    """State of one pool from its newest-first or oldest-first observation history."""
    if not history:
        return PoolState(pool, "unknown", (), 1.0, 1.0, None, _refusal_block(refusals, now),
                         params.borrow_delta_floor, ("no observation",))
    ordered = sorted(history, key=lambda row: row["observed_at"])
    latest = ordered[-1]
    warnings = []
    if latest["diagnostic"] is not None:
        warnings.append(f"last collection reported {latest['diagnostic']}")
    # A failed collection carries no constraints: use the newest observation that has some,
    # aged by its own timestamp so an old reading degrades normally.
    with_data = [row for row in ordered if row["constraints"]]
    states: list[ConstraintState] = []
    confidence = "unknown"
    if with_data:
        source = with_data[-1]
        labelled = aging.snapshot(source, now)
        confidence = labelled["effective_confidence"]
        age_hours = labelled["age_seconds"] / 3600
        if confidence in ("estimated", "stale"):
            warnings.append(f"reading is {age_hours:.1f}h old ({confidence})")
        for item in source["constraints"]:
            states.append(constraint_state(
                config, with_data, source, item, now, params, age_hours=age_hours,
                extrapolate=confidence in ("estimated", "stale"),
                refusals=refusals, queued=(queued or {}).get(item["id"], 0.0),
            ))
    if confidence == "unknown":
        warnings.append("no recent reading")
    blocked = _refusal_block(refusals, now)
    for item in states:
        if item.blocked_until and (blocked is None or item.blocked_until > blocked):
            blocked = item.blocked_until

    longs = [s for s in states if not s.short and s.pace_ratio is not None]
    shorts = [s for s in states if s.short]
    if confidence == "unknown" or not states:
        m_long, a_5h, binding = 1.0, 1.0, None
    else:
        binding = min(longs, key=lambda s: s.pace_ratio) if longs else None
        m_long = soft_clip(binding.pace_ratio, params.m_soft_clip) if binding else 1.0
        a_5h = 1.0
        for item in shorts:
            if item.remaining <= _EPS:
                factor = params.a_min
            elif item.pace_ratio is None:
                factor = 1.0
            else:
                factor = max(params.a_min, min(1.0, item.pace_ratio))
            a_5h = min(a_5h, factor)
        if not longs and any(s.pace_ratio is None for s in states if not s.short):
            warnings.append("burn rate not yet known")
    delta = params.borrow_delta_floor
    if binding is not None:
        delta = max(delta, binding.burn.spread)
    return PoolState(pool, confidence, tuple(states), m_long, a_5h, binding, blocked, delta,
                     tuple(warnings))


def _refusal_block(refusals: list[dict], now: datetime) -> datetime | None:
    active = [timestamp(r["until"]) for r in refusals if timestamp(r["until"]) > now]
    return max(active) if active else None


# --------------------------------------------------------------------------- shares


def routed_shares(assignments: list[dict], pools: Iterable[str], params: EngineParams) -> dict[str, float]:
    """Decayed share of routed work per pool, on an active-hours clock (spec 6.3 step 3).

    Gaps between assignments longer than ``share_idle_gap_hours`` count only up to that
    gap, so a night or a workday away does not erase the controller's memory.
    """
    wanted = set(pools)
    rows = sorted((timestamp(a["at"]), a["pool"], float(a["size"])) for a in assignments
                  if a["pool"] in wanted)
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
             previous: dict[str, float] | None = None) -> Allocation:
    """Target shares for one request (spec 6.3-6.5). Shares always sum to 1."""
    context = resolve_context(config, request)
    allocation = Allocation(context, {}, {})
    pools = [config.pools[pid] for pid in config.pools if pid in states]
    eligible = [p for p in pools if preference(config, request.role, p.id) > 0]
    if request.pin:
        if request.pin not in config.pools:
            raise QuotaError("pinned pool is not configured")
        eligible = [config.pools[request.pin]]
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
    known = [p for p in subscriptions if states[p.id].known and states[p.id].binding is not None]
    bias = {p.id: 1.0 for p in available}
    if known:
        min_m = min(states[p.id].m_long for p in known)
        fade = min(1.0, max(0.0, (min_m - 1.0) / params.gamma_fade))
        soonest = min(known, key=lambda p: states[p.id].binding.hours_to_reset)
        binding = states[soonest.id].binding
        t_min = max(binding.hours_to_reset, _EPS)
        w_min = (binding.window_minutes or MONTH_MINUTES) / 60
        u = min(1.0, max(0.0, 1.0 - t_min / (params.gamma_ramp_fraction * w_min)))
        gamma = fade * (params.gamma_base + (params.gamma_max - params.gamma_base) * u)
        allocation.gamma_eff = gamma
        if gamma > 0:
            for p in known:
                t_a = max(states[p.id].binding.hours_to_reset, _EPS)
                bias[p.id] = (t_min / t_a) ** gamma

    weights: dict[str, float] = {}
    for p in home_subs + (borrow_subs if fallback_borrow else []):
        state = states[p.id]
        weights[p.id] = (base[p.id] * state.m_long * state.a_5h * bias[p.id]
                         * preference(config, request.role, p.id))
    if not fallback_borrow and borrow_subs:
        s_ref = sum(base[p.id] for p in home_subs) / len(home_subs)
        for p in borrow_subs:
            state = states[p.id]
            surplus = max(0.0, state.m_long - 1.0 - state.delta) if state.known else 0.0
            weights[p.id] = (s_ref * surplus * state.a_5h * bias[p.id]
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
        for p in metered:
            seed = actual.get(p.id, 0.0)
            if not sub_ids:
                weights[p.id] = max(seed, priors[p.id]) * price[p.id]
                continue
            overflow = max(0.0, 1.0 - m_bar) * s_sub * price[p.id]
            factor = params.m_soft_clip if m_bar <= _EPS else min(params.m_soft_clip, 1.0 / m_bar)
            weights[p.id] = max(seed, overflow) * factor * price[p.id] * \
                preference(config, request.role, p.id)

    total = sum(weights.values())
    if total <= _EPS:
        allocation.warnings.append("no eligible pool has spare capacity; spreading by prior")
        weights = {p.id: priors[p.id] for p in available if p.kind != "metered"} or \
            {p.id: priors[p.id] for p in available}
        total = sum(weights.values())
    raw = {pid: value / total for pid, value in weights.items()}
    allocation.raw = raw
    allocation.targets = damp(raw, previous, params.eta)
    return allocation


def damp(raw: dict[str, float], previous: dict[str, float] | None, eta: float) -> dict[str, float]:
    """Move at most ``eta`` of the way from the previous published target (spec 6.3 step 6)."""
    if not previous:
        return dict(raw)
    moved = {pid: previous.get(pid, value) + eta * (value - previous.get(pid, value))
             for pid, value in raw.items()}
    total = sum(moved.values())
    return {pid: value / total for pid, value in moved.items()} if total > _EPS else dict(raw)


def all_states(config: QuotaConfig, histories: dict[str, list[dict]],
               refusals: dict[str, list[dict]], now: datetime, params: EngineParams,
               aging: Aging) -> dict[str, PoolState]:
    return {pid: pool_state(config, pool, histories.get(pid, []), refusals.get(pid, []),
                            now, params, aging)
            for pid, pool in config.pools.items()}

