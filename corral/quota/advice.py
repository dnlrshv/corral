"""Advice briefs from the engine (spec 7.3): JSON for programs, text for agent context."""

from __future__ import annotations

import math
from datetime import datetime, timedelta
from typing import Any

from corral.quota.aging import Aging
from corral.quota.config import QuotaConfig
from corral.quota.engine import (
    Allocation, EngineParams, PoolState, Request, all_states, allocate, resolve_context,
    routed_shares,
)
from corral.quota.schema import SCHEMA_VERSION, iso, timestamp

# Readings per pool: ~104 days at a 5-minute cadence (three earlier monthly windows).
HISTORY_LIMIT = 30_000
ADVICE_SCHEMA = 1


def _span(hours: float) -> str:
    if hours < 1:
        return f"{max(1, round(hours * 60))}m"
    if hours < 48:
        return f"{hours:.1f}h"
    return f"{hours / 24:.1f}d"


def why(state: PoolState, borrowing: bool, now: datetime) -> str:
    if state.blocked_until:
        return f"blocked until {iso(state.blocked_until)} (provider refusal)"
    if not state.known:
        return "no recent reading; treated as on pace"
    parts = []
    binding = state.binding
    if binding is not None and binding.hours_to_reset is not None:
        text = f"{binding.label} resets in {_span(binding.hours_to_reset)} with " \
               f"{binding.remaining:.0f}% left"
        left = binding.projected_left_pct
        if binding.burn.rate is None:
            text += "; burn not yet known"
        elif binding.exhausts_at is not None:
            early = binding.hours_to_reset - (binding.exhausts_at - now).total_seconds() / 3600
            text += f"; on pace to run out ~{_span(max(early, 0))} before reset"
        elif left is not None and left > 5:
            text += f"; on pace to leave ~{left:.0f}%"
        else:
            text += "; on pace"
        parts.append(text)
    elif state.pool.kind == "metered":
        parts.append("metered: used only for overflow or when pinned")
    for item in state.constraints:
        if item.short and item.hours_to_reset is not None and state.a_5h < 0.5:
            parts.append(f"{item.label} window nearly used (resets in {_span(item.hours_to_reset)})")
            break
    text = "; ".join(parts) or "no constraint data"
    return ("borrowed from another context: " + text) if borrowing else text


def _expires(config: QuotaConfig, states: dict[str, PoolState], allocation: Allocation,
             now: datetime, aging: Aging) -> datetime:
    deadline = now + timedelta(seconds=aging.estimated)
    for pid in allocation.eligible:
        state = states[pid]
        candidates = [item.resets_at for item in state.constraints if item.resets_at]
        if state.blocked_until:
            candidates.append(state.blocked_until)
        for moment in candidates:
            if now < moment < deadline:
                deadline = moment
    return deadline


def histories(store: Any, config: QuotaConfig) -> tuple[dict, dict, list]:
    """Observation history, refusals and assignments for configured pools."""
    if hasattr(store, "history"):
        obs = {pid: store.history(pid, limit=HISTORY_LIMIT) for pid in config.pools}
        refusals = {pid: store.refusals(pid) for pid in config.pools}
        assignments = store.assignments() if hasattr(store, "assignments") else []
        return obs, refusals, assignments
    # Degraded input: only the latest observation per pool (no burn history).
    rows = store.values() if isinstance(store, dict) else (store or [])
    obs: dict[str, list] = {}
    for row in rows:
        obs.setdefault(row["pool"], []).append(row)
    return obs, {}, []


def advise(store: Any, config: QuotaConfig, now: datetime, *, role: str | None = None,
           context: str | None = None, repo: str | None = None, pin: str | None = None,
           previous: dict[str, float] | None = None, hold: dict | None = None) -> dict:
    """Ranked advice for one request. ``store`` is a QuotaStore or latest observations.

    ``previous`` is the last published target, for damping. ``hold`` is the last published
    advice record (``targets``, ``blocked``, ``expires_at``): within one damping tick it is
    republished unchanged, with its original deadline, unless it expired or the eligible or
    blocked pools changed."""
    params = EngineParams.from_engine(config.engine)
    aging = Aging.from_engine(config.engine)
    obs, refusals, assignments = histories(store, config)
    cooldowns = ({pid: store.cooldowns(pid) for pid in config.pools}
                 if hasattr(store, "cooldowns") else {})
    states = all_states(config, obs, refusals, now, params, aging, cooldowns)
    request = Request(role=role, context=context, repo=repo, pin=pin)
    shares = routed_shares(assignments, config.pools, params, resolve_context(config, request))
    allocation = allocate(config, states, now, params, request, shares, previous)
    expires = _expires(config, states, allocation, now, aging)
    def positive(targets: dict) -> set:
        return {pid for pid, value in targets.items() if value > 0}

    # Hold only while nothing material changed: same eligible, blocked and positive pools
    # (a pool whose fresh target fell to zero, or rose from it, invalidates the hold).
    held = bool(hold) and now < timestamp(hold["expires_at"]) \
        and set(hold["targets"]) == set(allocation.targets) \
        and positive(hold["targets"]) == positive(allocation.targets) \
        and sorted(hold.get("blocked", [])) == sorted(allocation.blocked)
    if held:
        allocation.targets = dict(hold["targets"])
        expires = min(expires, timestamp(hold["expires_at"]))
    ranking = []
    for pid, share in sorted(allocation.targets.items(), key=lambda kv: (-kv[1], kv[0])):
        state = states[pid]
        ranking.append({
            "pool": pid, "share": round(share, 4), "kind": state.pool.kind,
            "borrowing": pid in allocation.borrowing,
            "pace_ratio": round(state.m_long, 3), "a_5h": round(state.a_5h, 3),
            "confidence": state.confidence, "why": why(state, pid in allocation.borrowing, now),
            "launchable": state.pool.launch is not None,
        })
    blocked = [{"pool": pid, "until": iso(until), "why": why(states[pid], False, now)}
               for pid, until in sorted(allocation.blocked.items())]
    result = {
        "schema_version": ADVICE_SCHEMA, "as_of": iso(now),
        "expires_at": iso(expires),
        "role": role, "context": allocation.context, "pin": pin, "mode": allocation.mode,
        "ranking": ranking, "blocked": blocked,
        "warnings": sorted(set(allocation.warnings)),
        "targets": {pid: round(v, 6) for pid, v in allocation.targets.items()},
        "held": held,
    }
    if pin and ranking:
        result["opportunity_cost"] = _pin_cost(config, states, now, params, request, shares)
    elif pin:
        free = allocate(config, states, now, params, Request(role, context, repo), shares)
        result["alternatives"] = [pid for pid, _ in sorted(free.targets.items(),
                                                           key=lambda kv: (-kv[1], kv[0]))]
    return result


def _pin_cost(config, states, now, params, request: Request, shares) -> str | None:
    free = allocate(config, states, now, params, Request(request.role, request.context,
                                                          request.repo), shares)
    if not free.targets:
        return None
    best = max(free.targets.items(), key=lambda kv: kv[1])[0]
    if best == request.pin:
        return None
    return f"unpinned advice would prefer {best}: {why(states[best], best in free.borrowing, now)}"


def render_text(advice: dict) -> str:
    def clock(value: str) -> str:
        return value[11:16]

    scope = "/".join(part for part in (advice["role"], advice["context"]) if part) or "any work"
    lines = [f"Quota advice ({advice['mode']} mode, {clock(advice['as_of'])} UTC, valid until "
             f"{clock(advice['expires_at'])} UTC) for {scope}:"]
    for index, row in enumerate(advice["ranking"], 1):
        share = row["share"]
        amount = "last resort" if share < 0.05 else f"~{math.floor(share * 100 + 0.5)}% of work"
        lines.append(f"{index}. {row['pool']}: {amount}. {row['why']}.")
    for row in advice["blocked"]:
        lines.append(f"- {row['pool']}: {row['why']}.")
    if not advice["ranking"] and not advice["blocked"]:
        lines.append("No quota pools are configured for this request.")
    if not advice["blocked"]:
        lines.append("Nothing blocked.")
    for warning in advice["warnings"]:
        lines.append(f"Note: {warning}.")
    if advice.get("alternatives"):
        reason = "blocked" if advice["blocked"] else "ineligible"
        lines.append(f"Pinned pool is {reason}; alternatives: {', '.join(advice['alternatives'])}.")
    if advice.get("opportunity_cost"):
        lines.append(f"Pinned: {advice['opportunity_cost']}.")
    lines.append("Refresh with `corral quota advise` after the valid-until time; never reuse old advice.")
    return "\n".join(lines)


def derived(store: Any, config: QuotaConfig, now: datetime) -> dict[str, dict]:
    """Engine-derived state per pool for ``corral quota snapshot``."""
    params = EngineParams.from_engine(config.engine)
    aging = Aging.from_engine(config.engine)
    obs, refusals, _ = histories(store, config)
    states = all_states(config, obs, refusals, now, params, aging)
    return {pid: state.to_json() for pid, state in states.items()}


__all__ = ["advise", "render_text", "derived", "SCHEMA_VERSION"]
