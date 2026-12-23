"""Schema-v2 display rows for HTTP serving and LAN screen relays."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime

from corral.quota.aging import snapshot as quota_snapshot
from corral.quota.config import QuotaConfig
from corral.quota.store import QuotaStore

SCHEMA_VERSION = 2
OLD_READING_S = 3 * 3600
RUNS_OUT_SOON_S = 24 * 3600
LOW_PROJECTED_PCT = 15.0
LOW_BALANCE = 5.0
QUIET_CONFIDENCE = {"live", "cached"}


def _ts(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else None


def _num(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def duration(seconds: float) -> str:
    """Compact countdown: 45m, 5h 10m, 17h, 2d 12h."""
    seconds = max(0, int(seconds))
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes}m"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours}h {minutes:02d}m" if minutes and hours < 10 else f"{hours}h"
    days, hours = divmod(hours, 24)
    return f"{days}d {hours}h" if hours else f"{days}d"


def window_label(constraint_id: str) -> str:
    return constraint_id.rsplit(":", 1)[-1]


def default_label(pool: str) -> str:
    return pool.replace("-", " ").replace("_", " ").strip().capitalize()


def _money(balance: dict) -> str:
    amount = _num(balance.get("amount"))
    currency = balance.get("currency")
    text = f"{amount:,.2f}" if amount is not None else "?"
    return f"${text}" if currency == "USD" else f"{text} {currency or ''}".strip()


def _row_balance(pool: dict, label: str) -> dict:
    balance = pool.get("balance") if isinstance(pool.get("balance"), dict) else {}
    amount = _num(balance.get("amount"))
    color = (
        "grey"
        if amount is None
        else "red"
        if amount <= 0
        else "amber"
        if amount < LOW_BALANCE
        else "green"
    )
    empty = amount is not None and amount <= 0
    return {
        "kind": "b",
        "name": label,
        "big": _money(balance),
        "color": color,
        "pace": "empty" if empty else "",
        "pc": "red" if empty else "grey",
        "usable": not empty,
    }


def _binding(derived: dict) -> dict | None:
    constraints = [c for c in derived.get("constraints") or [] if isinstance(c, dict)]
    if not constraints:
        return None
    wanted = derived.get("binding")
    for constraint in constraints:
        if constraint.get("id") == wanted:
            return constraint
    return max(constraints, key=lambda c: _num(c.get("pct_used")) or 0.0)


def _row_window(pool: dict, label: str, now: datetime) -> dict:
    """One subscription box: % used of the binding window, reset countdown, pace."""
    derived = pool.get("derived") if isinstance(pool.get("derived"), dict) else {}
    row = {
        "kind": "w",
        "name": label,
        "win": "",
        "big": "?",
        "pct": -1,
        "color": "grey",
        "reset": "",
        "pace": "no reading",
        "pc": "grey",
        "p5": -1,
        "usable": True,
    }
    binding = _binding(derived)
    if binding is None:
        return row
    used = _num(binding.get("pct_used"))
    used = None if used is None else max(0.0, min(100.0, used))
    row["win"] = window_label(str(binding.get("id", "")))
    row["pct"] = -1 if used is None else round(used)
    row["big"] = "?" if used is None else f"{used:.0f}"
    resets = _ts(binding.get("resets_at"))
    row["reset"] = duration((resets - now).total_seconds()) if resets else "not started"

    blocked = _ts(binding.get("blocked_until")) or _ts(derived.get("blocked_until"))
    raw_exhausts = binding.get("exhausts_at")
    exhausts = _ts(raw_exhausts)
    if exhausts is not None:
        row["exhausts_at"] = raw_exhausts
    projected_left = _num(binding.get("projected_left_at_reset_pct"))
    is_blocked = blocked is not None and blocked > now
    is_full = used is not None and used >= 100
    row["usable"] = not (is_blocked or is_full)
    if is_blocked:
        row["color"], row["pace"] = (
            "red",
            f"blocked {duration((blocked - now).total_seconds())}",
        )
    elif is_full:
        row["color"], row["pace"] = "red", "full until reset"
    elif exhausts and (resets is None or exhausts < resets):
        until = (exhausts - now).total_seconds()
        row["color"] = "red" if until <= RUNS_OUT_SOON_S else "amber"
        row["pace"] = "100% now" if until <= 0 else f"100% in {duration(until)}"
    elif projected_left is not None:
        row["color"] = "green" if projected_left >= LOW_PROJECTED_PCT else "amber"
        row["pace"] = f"~{100 - max(projected_left, 0):.0f}% at reset"
    else:
        row["color"], row["pace"] = "green", ""
    row["pc"] = row["color"] if row["color"] != "green" else "grey"

    for constraint in derived.get("constraints") or []:
        if (
            isinstance(constraint, dict)
            and constraint is not binding
            and window_label(str(constraint.get("id", ""))) == "5h"
            and _ts(constraint.get("resets_at"))
        ):
            five = _num(constraint.get("pct_used"))
            if five is not None:
                row["p5"] = round(max(0.0, min(100.0, five)))
            break
    return row


def build_rows(
    snapshot: dict, now: datetime, order: Sequence[str], labels: Mapping[str, str]
) -> list[dict]:
    """Turn a schema-v1 snapshot into schema-v2 display rows."""
    pools = [
        p
        for p in snapshot.get("pools") or []
        if isinstance(p, dict) and isinstance(p.get("pool"), str)
    ]
    rank = {name: index for index, name in enumerate(order)}
    pools.sort(key=lambda p: (rank.get(p["pool"], len(rank)), p["pool"]))
    rows = []
    for pool in pools:
        name = pool["pool"]
        if order and name not in rank and "*" not in rank:
            continue
        label = labels.get(name) or default_label(name)
        row = (
            _row_balance(pool, label)
            if pool.get("kind") == "metered"
            else _row_window(pool, label, now)
        )
        row["pool"] = name
        confidence = pool.get("effective_confidence") or pool.get("confidence")
        flag = ""
        if pool.get("diagnostic"):
            diagnostic = str(pool["diagnostic"])
            flag = diagnostic
            row["diagnostic"] = diagnostic
        elif confidence == "estimated":
            flag = "est."
        elif confidence and confidence not in QUIET_CONFIDENCE:
            flag = str(confidence)
        age = _num(pool.get("age_seconds"))
        if age is not None and age > OLD_READING_S:
            flag = f"{duration(age)} old"
        row["flag"] = flag[:16]
        rows.append(row)
    return rows


def display(
    config: QuotaConfig, store: QuotaStore, now: datetime, *, all_pools: bool = False
) -> dict:
    """Return the schema-v2 display payload for HTTP serving."""
    snap = quota_snapshot(config, store, now)
    order = (
        list(config.pools)
        if all_pools or not config.display.order
        else list(config.display.order)
    )
    return {
        "v": SCHEMA_VERSION,
        "as_of": snap["as_of"],
        "rows": build_rows(snap, now, order, config.display.labels),
    }
