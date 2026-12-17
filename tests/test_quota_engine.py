"""Quota engine: numeric fixtures from docs/specs/quota-routing.md section 11, plus burn estimation."""

from __future__ import annotations

import json
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from corral.cli import main as corral_main
from corral.execution.store import Store
from corral.quota.advice import advise, render_text
from corral.quota.aging import Aging, snapshot
from corral.quota.config import load_quota_config
from corral.quota.engine import (
    EngineParams, Request, all_states, allocate, estimate_burn, routed_shares,
    soft_clip,
)
from corral.quota.schema import iso
from corral.quota.store import QuotaStore

NOW = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)
CLIP = 10.0


def m_(value: float) -> float:
    return soft_clip(value, CLIP)


def write_config(tmp_path: Path, pools: dict, *, accounts: dict | None = None,
                 extra: str = "") -> object:
    lines = ["schema_version: 1", "default_context: personal", "accounts:"]
    accounts = accounts or {pool["account"]: ["personal", "org"] for pool in pools.values()}
    for account, homes in accounts.items():
        lines.append(f"  {account}: {{home_contexts: [{', '.join(homes)}]}}")
    lines.append("pools:")
    for pid, pool in pools.items():
        lines.append(f"  {pid}:")
        lines.append(f"    account: {pool['account']}")
        lines.append(f"    kind: {pool.get('kind', 'subscription')}")
        lines.append(f"    constraints: [{', '.join(pool.get('constraints', []))}]")
        if "prior_weight" in pool:
            lines.append(f"    prior_weight: {pool['prior_weight']}")
        lines.append("    collector: {type: manual}")
    lines.append("constraints: {x:monthly: {window_minutes: 43200}}")
    lines.append("engine: {blend_hours: 0.5}")
    path = tmp_path / "quota.yaml"
    path.write_text("\n".join(lines) + "\n" + extra)
    return load_quota_config(path)


def obs(pool: str, at: datetime, readings: list[tuple], *, confidence: str = "live",
        exhausted: bool | None = None, diagnostic: str | None = None) -> dict:
    constraints = []
    for cid, pct, resets_at, window in readings:
        item = {"id": cid, "pct_used": pct, "resets_at": iso(resets_at), "window_minutes": window}
        if exhausted is not None:
            item["provider_exhausted"] = exhausted
        constraints.append(item)
    return {"schema_version": 1, "observed_at": iso(at), "collector": "manual", "pool": pool,
            "kind": "subscription", "confidence": confidence, "diagnostic": diagnostic,
            "constraints": constraints, "balance": None}


def linear(pool: str, cid: str, pct_now: float, burn: float, hours_to_reset: float,
           window: int, *, samples: int = 4, step_h: float = 1.0) -> list[dict]:
    """Samples ending at NOW with an exact burn (pct/h) in the current epoch."""
    resets = NOW + timedelta(hours=hours_to_reset)
    return [obs(pool, NOW - timedelta(hours=step_h * k),
                [(cid, pct_now - burn * step_h * k, resets, window)])
            for k in reversed(range(samples))]


def states_for(config, histories, refusals=None, now=NOW):
    params = EngineParams.from_engine(config.engine)
    return all_states(config, histories, refusals or {}, now, params, Aging.from_engine(config.engine)), params


def shares_from(**sizes: float) -> list[dict]:
    return [{"pool": pool, "size": size, "at": iso(NOW - timedelta(minutes=1))}
            for pool, size in sizes.items()]


def test_banked_plans_are_pool_local_and_do_not_change_provider_blocks(tmp_path):
    config = write_config(tmp_path, {
        "p": {"account": "a", "constraints": ["a:weekly", "a:5h"]},
        "alias": {"account": "a", "constraints": ["a:weekly"]},
    })
    store = QuotaStore(Store(tmp_path / "state.sqlite"))
    reset = NOW + timedelta(hours=60)
    earlier = NOW + timedelta(hours=3)
    short = NOW + timedelta(hours=4)
    latest = {
        **obs("p", NOW, [("a:weekly", 80, reset, 10080), ("a:5h", 10, short, 300)]),
        "reset_credits": {"available": 2, "expires_at": [
            iso(NOW - timedelta(hours=1)), iso(NOW + timedelta(hours=8)),
        ]},
    }
    for row in linear("p", "a:weekly", 80, 1, 60, 10080)[:-1] + [latest]:
        store.append_observation(row)
    store.append_observation(dict(latest, pool="alias", reset_credits={"available": 0, "expires_at": []}))
    store.bank_reset("p", earlier, 2, NOW)
    store.bank_reset("p", NOW + timedelta(hours=72), 1, NOW)
    store.expect_reset("p", NOW + timedelta(hours=6), NOW)

    def by_pool():
        return {row["pool"]: row["derived"] for row in snapshot(config, store, NOW)["pools"]}

    pools = by_pool()
    long, five = pools["p"]["constraints"]
    for item, scheduled in [(long, reset), (five, short)]:
        assert (item["horizon_at"], item["horizon_source"]) == (iso(earlier), "banked")
        assert item["resets_at"] == iso(scheduled)
    assert long["pace_ratio"] == pytest.approx(20 / 3, abs=0.0001)
    assert long["need_pct_per_h"] == pytest.approx(20 / 3, abs=0.0001)
    assert long["projected_left_at_reset_pct"] == 17
    assert long["exhausts_at"] is None
    alias, = pools["alias"]["constraints"]
    assert (alias["horizon_at"], alias["horizon_source"]) == (iso(reset), "scheduled")
    assert alias["exhausts_at"] == iso(NOW + timedelta(hours=20))

    store.clear_reset("p", banked=True)
    store.clear_reset("p", banked=False)
    long, five = by_pool()["p"]["constraints"]
    assert (long["horizon_at"], long["horizon_source"]) == (iso(NOW + timedelta(hours=8)), "banked")
    assert (five["horizon_at"], five["horizon_source"]) == (iso(short), "scheduled")
    store.append_refusal({"schema_version": 1, "pool": "p", "constraint": "a:weekly",
                          "observed_at": iso(NOW), "until": iso(reset)})
    blocked = {row["pool"]: row for row in advise(store, config, NOW)["blocked"]}
    assert blocked["p"]["until"] == blocked["alias"]["until"] == iso(reset)
    assert "banked reset expiry" in blocked["p"]["why"]


def test_late_bank_does_not_shorten_horizon_or_reuse_prior_report(tmp_path):
    config = write_config(tmp_path, {"p": {"account": "a", "constraints": ["a:weekly"]}})
    store = QuotaStore(Store(tmp_path / "state.sqlite"))
    reset = NOW + timedelta(hours=30)
    row = obs("p", NOW - timedelta(minutes=1), [("a:weekly", 40, reset, 10080)])
    store.append_observation(dict(row, reset_credits={
        "available": 1, "expires_at": [iso(NOW + timedelta(hours=1))],
    }))
    store.append_observation(dict(row, observed_at=iso(NOW)))
    store.bank_reset("p", NOW + timedelta(hours=31), 1, NOW)
    item, = snapshot(config, store, NOW)["pools"][0]["derived"]["constraints"]
    assert (item["horizon_at"], item["horizon_source"]) == (iso(reset), "scheduled")


def test_scoped_and_full_banks_choose_a_horizon_per_constraint(tmp_path):
    weekly, five, fable = "a:weekly", "a:5h", "a:fable-weekly"
    config = write_config(tmp_path, {
        "p": {"account": "a", "constraints": [weekly, five, fable]},
        "alias": {"account": "a", "constraints": [weekly, five, fable]},
    })
    store = QuotaStore(Store(tmp_path / "state.sqlite"))
    reset, short = NOW + timedelta(hours=60), NOW + timedelta(hours=4)
    scoped, full = NOW + timedelta(hours=3), NOW + timedelta(hours=8)
    store.append_observation(obs("p", NOW, [(weekly, 50, reset, 10080), (five, 40, short, 300),
                                            (fable, 20, reset, 10080)]))
    store.append_observation(obs("alias", NOW, [], confidence="unknown"))
    store.bank_reset("p", scoped, 1, NOW, refills=(five, fable))

    def horizons(pool):
        rows = {row["pool"]: row for row in snapshot(config, store, NOW)["pools"]}
        return {item["id"]: (item["horizon_at"], item["horizon_source"])
                for item in rows[pool]["derived"]["constraints"]}

    assert horizons("p") == {weekly: (iso(reset), "scheduled"), five: (iso(scoped), "banked"),
                             fable: (iso(scoped), "banked")}
    assert horizons("alias") == {weekly: (iso(reset), "scheduled"), five: (iso(short), "scheduled"),
                                 fable: (iso(reset), "scheduled")}
    store.bank_reset("p", full, 1, NOW)
    assert horizons("p") == {weekly: (iso(full), "banked"), five: (iso(scoped), "banked"),
                             fable: (iso(scoped), "banked")}
    store.expect_reset("p", scoped, NOW)
    assert all(at == iso(scoped) and source == "expected" for at, source in horizons("p").values())


def test_scoped_bank_preserves_idle_horizon_of_unrelated_window(tmp_path):
    weekly, five = "a:weekly", "a:5h"
    config = write_config(tmp_path, {"p": {"account": "a", "constraints": [weekly, five]}})
    store = QuotaStore(Store(tmp_path / "state.sqlite"))
    expiry = NOW + timedelta(hours=3)
    row = obs("p", NOW, [(weekly, 0, NOW, 10080), (five, 0, NOW, 300)])
    for item in row["constraints"]:
        item["resets_at"] = None
    store.append_observation(row)
    store.bank_reset("p", expiry, 1, NOW, refills=(five,))
    long, short = snapshot(config, store, NOW)["pools"][0]["derived"]["constraints"]
    assert (long["horizon_source"], long["horizon_at"]) == ("idle-window", iso(NOW + timedelta(days=7)))
    assert (short["horizon_source"], short["horizon_at"]) == ("banked", iso(expiry))


@pytest.mark.parametrize(("share", "expiry_hours", "used", "bonus"), [
    (12.5, 3, 80, 12.5), (None, 3, 80, 0), (0, 3, 80, 0), (40, 3, 20, 20),
    (12.5, 60, 80, 0), (12.5, 61, 80, 0),
])
def test_scoped_give_back_adds_only_planned_weekly_capacity(tmp_path, share, expiry_hours, used, bonus):
    weekly, fable = "a:weekly", "a:fable-weekly"
    config = write_config(tmp_path, {
        "p": {"account": "a", "constraints": [weekly, fable]},
        "alias": {"account": "a", "constraints": [weekly, fable]},
    })
    store = QuotaStore(Store(tmp_path / "state.sqlite"))
    expiry, reset = NOW + timedelta(hours=expiry_hours), NOW + timedelta(hours=60)
    rows = linear("p", weekly, used, 1, 60, 10080)
    scoped = obs("p", NOW, [(fable, 25, reset, 10080)])["constraints"][0]
    if share is not None:
        scoped["used_percent_of_weekly"] = share
    rows[-1]["constraints"].append(scoped)
    for row in rows:
        store.append_observation(row)
    store.append_observation(obs("alias", NOW, [], confidence="unknown"))
    store.bank_reset("p", expiry, 2, NOW, refills=(fable,), gives_back=(weekly, fable))
    # A second grant backed by the same reading must not return the same usage twice.
    store.bank_reset("p", expiry + timedelta(minutes=1), 1, NOW, refills=(fable,), gives_back=(weekly, fable))

    def weekly_state(pool, at):
        rows = {row["pool"]: row["derived"]["constraints"] for row in snapshot(config, store, at)["pools"]}
        return next(item for item in rows[pool] if item["id"] == weekly)

    item = weekly_state("p", NOW)
    assert (item["horizon_at"], item["horizon_source"]) == (iso(reset), "scheduled")
    assert item["pct_used"] == used
    assert item.get("planned_give_back_pct", 0) == bonus
    assert item["pace_ratio"] == pytest.approx((100 - used + bonus) / 60, abs=0.0001)
    assert item["projected_left_at_reset_pct"] == 100 - used + bonus - 60
    assert "planned_give_back_pct" not in weekly_state("alias", NOW)
    assert "planned_give_back_pct" not in weekly_state("p", expiry + timedelta(minutes=1))
    if bonus:
        assert "forecast includes" in next(r["why"] for r in advise(store, config, NOW)["ranking"]
                                            if r["pool"] == "p")


@pytest.mark.parametrize(("weekly_used", "five_used", "fable_used", "block", "redeem"), [
    (100, 10, 20, None, False), (100, 10, 20, "a:weekly", False),
    (20, 90, 20, None, True), (20, 10, 90, None, True),
    (20, 10, 20, "a:5h", True), (20, 10, None, "a:fable-weekly", True),
])
def test_scoped_nudges_use_only_refilled_constraints(tmp_path, weekly_used, five_used, fable_used, block, redeem):
    weekly, five, fable = "a:weekly", "a:5h", "a:fable-weekly"
    config = write_config(tmp_path, {"p": {"account": "a", "constraints": [weekly, five, fable]}})
    store = QuotaStore(Store(tmp_path / "state.sqlite"))
    reset, short = NOW + timedelta(hours=60), NOW + timedelta(hours=4)
    readings = [(weekly, weekly_used, reset, 10080), (five, five_used, short, 300)]
    if fable_used is not None:
        readings.append((fable, fable_used, reset, 10080))
    row = obs("p", NOW, readings)
    if block == five:
        row["constraints"][1]["provider_exhausted"] = True
    elif block:
        store.append_refusal({"schema_version": 1, "pool": "p", "constraint": block,
                              "observed_at": iso(NOW), "until": iso(reset)})
    store.append_observation(row)
    store.bank_reset("p", NOW + timedelta(hours=3), 1, NOW, refills=(five, fable), gives_back=(weekly, fable))
    result = advise(store, config, NOW)
    if block:
        assert result["blocked"][0]["until"] == iso(short if block == five else reset)
    for message in (" ".join(result["warnings"]), (result["blocked"] or result["ranking"])[0]["why"]):
        assert "Fable reset expires in 3.0h — refills 5h and the Fable allowance" in message
        assert ("Fable reset available" in message) == redeem
        assert ("redeem it now" in message) == redeem


def test_expected_reset_shortens_horizon_and_moves_work_to_underused_pool(tmp_path):
    config = write_config(tmp_path, {
        p: {"account": p, "constraints": [f"{p}:weekly"]} for p in ("a", "b")
    })
    store = QuotaStore(Store(tmp_path / "state.sqlite"))
    for pool in config.pools:
        for row in linear(pool, f"{pool}:weekly", 40, 1, 80, 10080):
            store.append_observation(row)
    baseline = advise(store, config, NOW)
    assert baseline["targets"] == {"a": 0.5, "b": 0.5}
    expected = NOW + timedelta(hours=20)
    store.expect_reset("a", expected, NOW)
    result = advise(store, config, NOW, hold=baseline)
    assert result["held"] is False
    # m_a = 60 / 20 = 3, m_b = 60 / 80 = 0.75. Equal base shares and no abundance bias.
    assert result["targets"]["a"] == pytest.approx(m_(3) / (m_(3) + m_(0.75)), abs=1e-6)
    assert "expected reset" in result["ranking"][0]["why"]
    item, = snapshot(config, store, NOW)["pools"][0]["derived"]["constraints"]
    assert (item["horizon_at"], item["horizon_source"]) == (iso(expected), "expected")
    assert item["projected_left_at_reset_pct"] == 40
    assert item["exhausts_at"] is None


@pytest.mark.parametrize("evidence", ["expired", "new epoch", "usage drop", "no reset stamp"])
def test_expected_reset_is_ignored_after_time_or_observed_reset(tmp_path, evidence):
    config = write_config(tmp_path, {"p": {"account": "a", "constraints": ["a:weekly"]}})
    store = QuotaStore(Store(tmp_path / "state.sqlite"))
    cid = "a:weekly"
    reset = NOW + timedelta(hours=40)
    old = obs("p", NOW, [(cid, 40, reset, 10080)])
    if evidence == "no reset stamp":
        old["constraints"][0]["resets_at"] = None
    store.append_observation(old)
    expected = NOW + timedelta(hours=2)
    store.expect_reset("p", expected, NOW)
    assert snapshot(config, store, NOW)["pools"][0]["derived"]["constraints"][0]["horizon_source"] == "expected"
    now = expected if evidence == "expired" else NOW + timedelta(minutes=5)
    if evidence != "expired":
        if evidence == "new epoch":
            reset += timedelta(hours=168)
        row = obs("p", now, [(cid, 42 if evidence == "new epoch" else 2, reset, 10080)])
        if evidence == "no reset stamp":
            row["constraints"][0]["resets_at"] = None
        store.append_observation(row)
        store.append_observation(obs("p", now + timedelta(minutes=1), [(cid, 43, reset, 10080)]))
        now += timedelta(minutes=1)
    item, = snapshot(config, store, now)["pools"][0]["derived"]["constraints"]
    assert (item["horizon_at"], item["horizon_source"]) == (iso(reset), "scheduled")


@pytest.mark.parametrize(("window", "config_window", "source"), [
    (300, None, "expected"),
    (360, None, "expected"),
    (361, None, "scheduled"),
    (None, None, "expected"),
    (None, 10080, "scheduled"),
])
def test_only_a_known_long_window_can_fulfill_an_expectation(tmp_path, window, config_window, source):
    cid = "x:monthly" if config_window else "a:other"
    config = write_config(tmp_path, {"p": {"account": "a", "constraints": ["a:weekly", cid]}})
    if config_window:
        path = tmp_path / "quota.yaml"
        path.write_text(path.read_text().replace("43200", str(config_window)))
        config = load_quota_config(path)
    store = QuotaStore(Store(tmp_path / "state.sqlite"))
    weekly_reset = NOW + timedelta(days=3)
    rollover = NOW + timedelta(minutes=1)
    expected = NOW + timedelta(hours=2)
    store.append_observation(obs("p", NOW, [
        ("a:weekly", 40, weekly_reset, 10080), (cid, 90, rollover, window),
    ]))
    store.expect_reset("p", expected, NOW)
    store.append_observation(obs("p", rollover, [
        ("a:weekly", 41, weekly_reset, 10080),
        (cid, 1, rollover + timedelta(minutes=window or config_window or 300), window),
    ]))
    constraints = snapshot(config, store, rollover)["pools"][0]["derived"]["constraints"]
    weekly = next(item for item in constraints if item["id"] == "a:weekly")
    assert weekly["horizon_source"] == source
    assert weekly["horizon_at"] == iso(expected if source == "expected" else weekly_reset)


@pytest.mark.parametrize(("hours", "used", "expiring", "redeem"), [
    (24, 89, True, False), (24.1, 90, False, True), (8, 90, True, True),
    (0, 95, False, False),
])
def test_bank_nudges_appear_in_why_and_warnings(tmp_path, hours, used, expiring, redeem):
    config = write_config(tmp_path, {"p": {"account": "a", "constraints": ["a:weekly"]}})
    rows = linear("p", "a:weekly", used, 0.2, 48, 10080)
    rows[-1]["reset_credits"] = {"available": 1, "expires_at": [iso(NOW + timedelta(hours=hours))]}
    result = advise(rows, config, NOW)
    for text in (" ".join(result["warnings"]), result["ranking"][0]["why"]):
        assert (f"banked reset expires in {hours:.1f}h: use the remaining {100 - used}%" in text) == expiring
        assert (f"{used}% used and a banked reset is available: redeem it now" in text) == redeem


# ----------------------------------------------------------------- spec section 11


def test_fixture_1_stale_instruction(tmp_path):
    config = write_config(tmp_path, {
        "codex": {"account": "a", "constraints": ["a:weekly"]},
        "qwen": {"account": "b", "constraints": ["b:monthly"]},
    }, extra="")
    histories = {
        "codex": linear("codex", "a:weekly", 5.0, 0.20, 144, 10080),
        "qwen": linear("qwen", "b:monthly", 45.0, 0.15, 576, 43200),
    }
    states, params = states_for(config, histories)
    assert states["codex"].m_long == pytest.approx(m_(95 / (0.2 * 144)), rel=1e-6)
    assert states["qwen"].m_long == pytest.approx(m_(55 / (0.15 * 576)), rel=1e-6)
    shares = routed_shares(shares_from(codex=3, qwen=7), config.pools, params)
    result = allocate(config, states, NOW, params, Request(role="review"), shares)
    assert result.raw["codex"] == pytest.approx(0.667, abs=0.002)
    assert result.raw["qwen"] == pytest.approx(0.333, abs=0.002)


def test_fixture_2_under_used_soon_resetting_pool(tmp_path):
    config = write_config(tmp_path, {
        "gemini": {"account": "g", "constraints": ["g:weekly"]},
        "codex": {"account": "c", "constraints": ["c:weekly"]},
        "claude": {"account": "a", "constraints": ["a:weekly"]},
    })
    histories = {
        "gemini": linear("gemini", "g:weekly", 50.0, 50 / 72 / 1.653, 72, 10080),
        "codex": linear("codex", "c:weekly", 40.0, 0.5, 120, 10080),
        "claude": linear("claude", "a:weekly", 20.0, 0.6, 168, 10080),
    }
    states, params = states_for(config, histories)
    result = allocate(config, states, NOW, params, Request())
    assert result.gamma_eff == 0  # one pool is over pace, so no reset bias
    assert result.raw["gemini"] == pytest.approx(0.478, abs=0.003)
    assert result.raw["codex"] == pytest.approx(0.291, abs=0.003)
    assert result.raw["claude"] == pytest.approx(0.231, abs=0.003)


def test_fixture_3_on_pace_split_is_a_fixed_point(tmp_path):
    config = write_config(tmp_path, {
        "a": {"account": "a", "constraints": ["a:weekly"]},
        "b": {"account": "b", "constraints": ["b:weekly"]},
    })
    histories = {  # R = b*T exactly: 50 left, 0.5/h, 100h
        "a": linear("a", "a:weekly", 50.0, 0.5, 100, 10080),
        "b": linear("b", "b:weekly", 50.0, 0.5, 100, 10080),
    }
    states, params = states_for(config, histories)
    shares = routed_shares(shares_from(a=9, b=1), config.pools, params)
    result = allocate(config, states, NOW, params, Request(), shares)
    assert result.raw == pytest.approx({"a": 0.9, "b": 0.1}, abs=1e-6)


def test_fixture_4_unused_pool_is_not_starved(tmp_path):
    config = write_config(tmp_path, {
        "weekly": {"account": "w", "constraints": ["w:weekly"]},
        "monthly": {"account": "m", "constraints": ["m:monthly"]},
    })
    histories = {
        "weekly": linear("weekly", "w:weekly", 60.0, 0.4, 100, 10080),
        "monthly": linear("monthly", "m:monthly", 10.0, 0.0, 400, 43200),
    }
    states, params = states_for(config, histories)
    shares = routed_shares(shares_from(weekly=10), config.pools, params)
    assert shares["monthly"] == 0
    result = allocate(config, states, NOW, params, Request(), shares)
    assert states["monthly"].m_long == pytest.approx(CLIP)
    assert result.raw["monthly"] > 0.2


def test_fixture_5_five_hour_ceiling(tmp_path):
    config = write_config(tmp_path, {"p": {"account": "p", "constraints": ["p:5h", "p:weekly"]}})
    weekly_reset = NOW + timedelta(hours=100)
    five_reset = NOW + timedelta(hours=1)
    history = [  # weekly: 50 left at 0.25/h over 100h -> m = 2; 5h: 2 left at 4/h with 1h left
        obs("p", NOW - timedelta(hours=k * 0.5), [
            ("p:5h", 98.0 - 2.0 * k, five_reset, 300),
            ("p:weekly", 50.0 - 0.125 * k, weekly_reset, 10080),
        ]) for k in reversed(range(4))
    ]
    states, _ = states_for(config, {"p": history})
    assert states["p"].a_5h == pytest.approx(0.5, abs=1e-6)
    assert states["p"].m_long == pytest.approx(m_(2.0), rel=1e-6)
    # After the 5h reset the factor returns to 1 and the weekly pace is unchanged.
    later = NOW + timedelta(hours=1, minutes=5)
    fresh = history + [obs("p", later, [
        ("p:5h", 0.0, later + timedelta(hours=5), 300),
        ("p:weekly", 50.0 + 0.25 * 65 / 60, weekly_reset, 10080),
    ])]
    states_after, _ = states_for(config, {"p": fresh}, now=later)
    assert states_after["p"].a_5h == 1.0
    assert states_after["p"].m_long == pytest.approx(states["p"].m_long, rel=0.02)


def test_fixture_6_borrowing_takes_most_of_an_expiring_secondary(tmp_path):
    config = write_config(tmp_path, {
        "personal": {"account": "pers", "constraints": ["pers:weekly"]},
        "org": {"account": "org", "constraints": ["org:weekly"]},
    }, accounts={"pers": ["personal"], "org": ["org"]})
    histories = {
        "personal": linear("personal", "pers:weekly", 50.0, 0.5, 100, 10080),  # on pace
        "org": linear("org", "org:weekly", 10.0, 0.5, 10, 10080),               # m = 18
    }
    states, params = states_for(config, histories)
    shares = routed_shares(shares_from(personal=9, org=1), config.pools, params)
    result = allocate(config, states, NOW, params, Request(context="personal"), shares)
    assert "org" in result.borrowing
    expected = 0.9 * (m_(18) - 1 - 0.2)
    assert result.raw["org"] == pytest.approx(expected / (expected + 0.9), abs=1e-3)
    assert result.raw["org"] > 0.8
    # The same account at home pace contributes nothing to borrowers.
    histories["org"] = linear("org", "org:weekly", 10.0, 0.6, 144, 10080)  # m ~ 1.04
    states, params = states_for(config, histories)
    result = allocate(config, states, NOW, params, Request(context="personal"), shares)
    assert result.raw.get("org", 0) == 0


def test_fixture_7_metered_overflow_without_double_counting(tmp_path):
    config = write_config(tmp_path, {
        "sub": {"account": "s", "constraints": ["s:weekly"]},
        "api": {"account": "m", "kind": "metered", "constraints": []},
    })
    on_pace = {"sub": linear("sub", "s:weekly", 50.0, 0.5, 100, 10080)}
    states, params = states_for(config, on_pace)
    shares = routed_shares(shares_from(sub=6, api=4), config.pools, params)
    result = allocate(config, states, NOW, params, Request(), shares)
    assert result.raw == pytest.approx({"sub": 0.6, "api": 0.4}, abs=1e-6)
    over = {"sub": linear("sub", "s:weekly", 50.0, 0.625, 100, 10080)}  # m = 0.8
    states, params = states_for(config, over)
    shares = routed_shares(shares_from(sub=10), config.pools, params)
    result = allocate(config, states, NOW, params, Request(), shares)
    assert result.raw["api"] > 0 and sum(result.raw.values()) == pytest.approx(1)
    under = {"sub": linear("sub", "s:weekly", 50.0, 0.25, 100, 10080)}  # m = 2
    states, params = states_for(config, under)
    result = allocate(config, states, NOW, params, Request(), shares)
    assert result.raw["api"] == 0


def test_fixture_8_refusal_blocks_and_stale_full_reading_does_not(tmp_path):
    config = write_config(tmp_path, {
        "a": {"account": "a", "constraints": ["a:weekly"]},
        "b": {"account": "b", "constraints": ["b:weekly"]},
    })
    histories = {
        "a": linear("a", "a:weekly", 50.0, 0.5, 100, 10080),
        "b": [obs("b", NOW - timedelta(hours=3), [("b:weekly", 100.0, NOW + timedelta(days=2), 10080)])],
    }
    refusals = {"a": [{"pool": "a", "constraint": "a:weekly", "observed_at": iso(NOW),
                       "until": iso(NOW + timedelta(hours=5)), "schema_version": 1}]}
    states, params = states_for(config, histories, refusals)
    result = allocate(config, states, NOW, params, Request())
    assert set(result.blocked) == {"a"}
    assert result.targets == {"b": 1.0}  # stale 100% is not a refusal
    expired = {"a": [{**refusals["a"][0], "until": iso(NOW - timedelta(minutes=1))}]}
    states, params = states_for(config, histories, expired)
    assert not allocate(config, states, NOW, params, Request()).blocked


def test_provider_exhausted_live_blocks_until_reset(tmp_path):
    config = write_config(tmp_path, {"a": {"account": "a", "constraints": ["a:weekly"]}})
    reset = NOW + timedelta(days=1)
    history = [obs("a", NOW - timedelta(minutes=2), [("a:weekly", 100.0, reset, 10080)], exhausted=True)]
    states, _ = states_for(config, {"a": history})
    assert states["a"].blocked_until == reset


def test_fixture_10_pin_reports_opportunity_cost(tmp_path):
    config = write_config(tmp_path, {
        "sub": {"account": "s", "constraints": ["s:weekly"]},
        "api": {"account": "m", "kind": "metered", "constraints": []},
    })

    class Fake:
        def history(self, pool, limit=None):
            return linear("sub", "s:weekly", 10.0, 0.1, 50, 10080) if pool == "sub" else []

        def refusals(self, pool):
            return []

        def assignments(self):
            return []

    result = advise(Fake(), config, NOW, pin="api")
    assert result["targets"] == {"api": 1.0}
    assert "sub" in result["opportunity_cost"]


def test_fixture_11_borrow_fallback_never_blocks(tmp_path):
    config = write_config(tmp_path, {
        "personal": {"account": "pers", "constraints": ["pers:weekly"]},
        "org": {"account": "org", "constraints": ["org:weekly"]},
    }, accounts={"pers": ["personal"], "org": ["org"]},
        extra="role_preferences: {ui: {personal: 0}}\n")
    histories = {
        "personal": linear("personal", "pers:weekly", 50.0, 0.5, 100, 10080),
        "org": linear("org", "org:weekly", 50.0, 0.5, 100, 10080),
    }
    states, params = states_for(config, histories)
    result = allocate(config, states, NOW, params, Request(role="ui", context="personal"))
    assert result.targets == {"org": 1.0}
    assert any("borrowed_without_surplus" in w for w in result.warnings)


# ----------------------------------------------------------------- bias, clip, damping


@pytest.mark.parametrize("t_soon", [72.0, 12.0])
def test_reset_bias_ramps_towards_gamma_max_near_reset(tmp_path, t_soon):
    config = write_config(tmp_path, {
        "soon": {"account": "s", "constraints": ["s:weekly"]},
        "late": {"account": "l", "constraints": ["l:weekly"]},
    })
    ratio = 1 / 0.7  # both on pace to leave 30% of their remaining quota
    histories = {
        "soon": linear("soon", "s:weekly", 40.0, 60 / (t_soon * ratio), t_soon, 10080),
        "late": linear("late", "l:weekly", 40.0, 60 / (168 * ratio), 168, 10080),
    }
    states, params = states_for(config, histories)
    result = allocate(config, states, NOW, params, Request())
    u = max(0.0, 1 - t_soon / (0.25 * 168))
    gamma = 0.5 + 0.5 * u
    assert result.gamma_eff == pytest.approx(gamma, rel=1e-6)
    bias = (t_soon / 168) ** gamma
    assert result.raw["soon"] == pytest.approx(1 / (1 + bias), abs=1e-3)


def test_bias_fades_in_continuously(tmp_path):
    config = write_config(tmp_path, {
        "soon": {"account": "s", "constraints": ["s:weekly"]},
        "late": {"account": "l", "constraints": ["l:weekly"]},
    })
    results = []
    for m in (1.0, 1.01, 1.02):
        histories = {
            "soon": linear("soon", "s:weekly", 40.0, 60 / (10 * 1.5), 10, 10080),
            "late": linear("late", "l:weekly", 40.0, 60 / (40 * m), 40, 10080),
        }
        states, params = states_for(config, histories)
        results.append(allocate(config, states, NOW, params, Request()).raw["soon"])
    assert abs(results[1] - results[0]) < 0.05 and abs(results[2] - results[1]) < 0.05


def test_soft_clip_keeps_order_and_bounds():
    assert m_(0.01) < m_(0.09) < m_(1.0) < m_(50) < CLIP
    assert m_(1.0) == pytest.approx(1.0)
    assert m_(0) == pytest.approx(0.1) and m_(math.inf) == CLIP


def test_damping_moves_halfway(tmp_path):
    from corral.quota.engine import damp

    assert damp({"a": 0.8, "b": 0.2}, {"a": 0.5, "b": 0.5}, 0.5) == pytest.approx({"a": 0.65, "b": 0.35})
    assert damp({"a": 1.0, "b": 0.0}, {"a": 0.5, "b": 0.5}, 0.5) == {"a": 1.0, "b": 0.0}  # no revival
    assert damp({"a": 1.0}, None, 0.5) == {"a": 1.0}


# ----------------------------------------------------------------- burn estimation


def test_burn_ignores_previous_epoch_and_uses_it_as_prior():
    old_reset, new_reset = NOW - timedelta(hours=2), NOW + timedelta(hours=166)
    history = [obs("p", NOW - timedelta(hours=10 - k), [("p:weekly", 80 + 2 * k, old_reset, 10080)])
               for k in range(6)]
    latest = obs("p", NOW, [("p:weekly", 3.0, new_reset, 10080)])
    history.append(latest)
    params = EngineParams(blend_hours=3)
    burn = estimate_burn(history, "p:weekly", latest["constraints"][0], NOW, 10080, params)
    assert burn.source == "prior" and burn.rate == pytest.approx(2.0)


def test_burn_excludes_capped_plateau():
    reset = NOW + timedelta(hours=50)
    rows = [obs("p", NOW - timedelta(hours=4 - k), [("p:weekly", pct, reset, 10080)])
            for k, pct in enumerate([90, 95, 100, 100, 100])]
    burn = estimate_burn(rows, "p:weekly", rows[-1]["constraints"][0], NOW, 10080, EngineParams())
    assert burn.rate == pytest.approx(5.0)


def test_burn_window_average_when_no_history():
    reset = NOW + timedelta(hours=68)  # 100h into a 168h week
    row = obs("p", NOW, [("p:weekly", 50.0, reset, 10080)])
    burn = estimate_burn([row], "p:weekly", row["constraints"][0], NOW, 10080, EngineParams())
    assert burn.source == "window-average" and burn.rate == pytest.approx(0.5)


def test_reading_past_its_reset_rolls_over(tmp_path):
    config = write_config(tmp_path, {"p": {"account": "p", "constraints": ["p:5h"]}})
    reading = obs("p", NOW - timedelta(hours=2), [("p:5h", 95.0, NOW - timedelta(hours=1), 300)])
    states, _ = states_for(config, {"p": [reading]})
    constraint = states["p"].constraints[0]
    assert constraint.rolled_over and constraint.pct_used == 0.0
    assert constraint.resets_at == NOW + timedelta(hours=4)


def test_stale_reading_is_extrapolated(tmp_path):
    config = write_config(tmp_path, {"p": {"account": "p", "constraints": ["p:weekly"]}})
    history = linear("p", "p:weekly", 40.0, 1.0, 100, 10080)
    later = NOW + timedelta(hours=1)
    states, _ = states_for(config, {"p": history}, now=later)
    assert states["p"].confidence == "estimated"
    assert states["p"].constraints[0].pct_used == pytest.approx(41.0)


def test_failed_collection_keeps_last_reading_with_warning(tmp_path):
    config = write_config(tmp_path, {"p": {"account": "p", "constraints": ["p:weekly"]}})
    history = linear("p", "p:weekly", 40.0, 1.0, 100, 10080)
    failed = obs("p", NOW + timedelta(minutes=1), [], confidence="unknown", diagnostic="timeout")
    states, _ = states_for(config, {"p": history + [failed]}, now=NOW + timedelta(minutes=2))
    assert states["p"].confidence == "live" and states["p"].binding is not None
    assert any("timeout" in w for w in states["p"].warnings)


def test_unknown_pool_stays_eligible(tmp_path):
    config = write_config(tmp_path, {
        "a": {"account": "a", "constraints": ["a:weekly"]},
        "b": {"account": "b", "constraints": ["b:weekly"]},
    })
    states, params = states_for(config, {"a": linear("a", "a:weekly", 50.0, 0.5, 100, 10080)})
    assert states["b"].confidence == "unknown" and states["b"].m_long == 1.0
    result = allocate(config, states, NOW, params, Request())
    assert result.raw["b"] > 0


def test_routed_shares_use_an_active_clock():
    params = EngineParams(share_half_life_active_hours=24, share_idle_gap_hours=1)
    rows = [{"pool": "a", "size": 1, "at": iso(NOW - timedelta(hours=21))},
            {"pool": "b", "size": 1, "at": iso(NOW)}]
    shares = routed_shares(rows, ["a", "b"], params)
    # 21 idle hours count as 1 active hour: a decays by 0.5 ** (1/24) only.
    assert shares["a"] == pytest.approx(0.5 ** (1 / 24) / (1 + 0.5 ** (1 / 24)))


def test_role_preference_validation(tmp_path):
    from corral.quota.schema import QuotaError

    with pytest.raises(QuotaError):
        write_config(tmp_path, {"a": {"account": "a", "constraints": ["a:weekly"]}},
                     extra="role_preferences: {ui: {missing: 1}}\n")


# ----------------------------------------------------------------- text and CLI


def test_render_text_mentions_ranking_and_refresh(tmp_path):
    config = write_config(tmp_path, {
        "codex": {"account": "a", "constraints": ["a:weekly"]},
        "qwen": {"account": "b", "constraints": ["b:monthly"]},
    })
    histories = {"codex": linear("codex", "a:weekly", 5.0, 0.2, 144, 10080),
                 "qwen": linear("qwen", "b:monthly", 45.0, 0.15, 576, 43200)}

    class Fake:
        def history(self, pool, limit=None):
            return histories[pool]

        def refusals(self, pool):
            return []

        def assignments(self):
            return []

    text = render_text(advise(Fake(), config, NOW, role="review"))
    assert text.splitlines()[1].startswith("1. codex:")
    assert "on pace to leave" in text and "never reuse old advice" in text


def test_cli_advise_assign_and_damping(tmp_path, capsys):
    (tmp_path / "corral.yaml").write_text("quota_file: quota.yaml\n")
    write_config(tmp_path, {
        "a": {"account": "a", "constraints": ["a:weekly"]},
        "b": {"account": "b", "constraints": ["b:weekly"]},
    })
    base = ["quota", "--config", str(tmp_path / "corral.yaml"), "--state", str(tmp_path / "state")]
    reset = (NOW + timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert corral_main([*base, "record", "a", "a:weekly", "10", "--resets-at", reset]) == 0
    assert corral_main([*base, "record", "b", "b:weekly", "90", "--resets-at", reset]) == 0
    assert corral_main([*base, "assign", "a", "--size", "2"]) == 0
    capsys.readouterr()
    assert corral_main([*base, "advise", "--format", "json"]) == 0
    first = json.loads(capsys.readouterr().out)
    assert first["ranking"][0]["pool"] == "a"
    assert corral_main([*base, "advise"]) == 0
    assert "Quota advice" in capsys.readouterr().out
    assert corral_main([*base, "snapshot", "--json"]) == 0
    snapshot = json.loads(capsys.readouterr().out)
    assert all("derived" in pool for pool in snapshot["pools"])
    assert corral_main([*base, "advise", "--pin", "missing"]) == 1


def test_window_average_uses_the_reading_time(tmp_path):
    config = write_config(tmp_path, {"p": {"account": "p", "constraints": ["p:weekly"]}})
    reading_at = NOW - timedelta(hours=3)
    # 50% used, 100h into the week at reading time -> 0.5 %/h, regardless of how old it is.
    row = obs("p", reading_at, [("p:weekly", 50.0, reading_at + timedelta(hours=68), 10080)])
    states, _ = states_for(config, {"p": [row]})
    assert states["p"].constraints[0].burn.rate == pytest.approx(0.5)


def test_blocked_pin_lists_alternatives(tmp_path):
    config = write_config(tmp_path, {
        "a": {"account": "a", "constraints": ["a:weekly"]},
        "b": {"account": "b", "constraints": ["b:weekly"]},
    })

    class Fake:
        def history(self, pool, limit=None):
            return linear(pool, f"{pool}:weekly", 50.0, 0.5, 100, 10080)

        def refusals(self, pool):
            return [{"pool": "a", "constraint": "a:weekly", "observed_at": iso(NOW),
                     "until": iso(NOW + timedelta(hours=2)), "schema_version": 1}] if pool == "a" else []

        def assignments(self):
            return []

    result = advise(Fake(), config, NOW, pin="a")
    assert result["ranking"] == [] and result["blocked"][0]["pool"] == "a"
    assert result["alternatives"] == ["b"]
    assert "alternatives: b" in render_text(result)


# ----------------------------------------------------------------- review regressions


def test_provider_exhaustion_holds_until_reset_and_only_explicit_clear_lifts_it(tmp_path):
    config = write_config(tmp_path, {"a": {"account": "a", "constraints": ["a:weekly"]}})
    reset = NOW + timedelta(hours=24)
    exhausted = obs("a", NOW - timedelta(hours=3), [("a:weekly", 100.0, reset, 10080)], exhausted=True)
    states, _ = states_for(config, {"a": [exhausted]})
    assert states["a"].blocked_until == reset            # 3h old evidence still blocks
    later = obs("a", NOW - timedelta(hours=1), [("a:weekly", 99.0, reset, 10080)])
    states, _ = states_for(config, {"a": [exhausted, later]})
    assert states["a"].blocked_until == reset            # a reading without the flag does not clear
    cleared = obs("a", NOW - timedelta(minutes=5), [("a:weekly", 99.0, reset, 10080)], exhausted=False)
    states, _ = states_for(config, {"a": [exhausted, later, cleared]})
    assert states["a"].blocked_until is None


def test_shared_constraint_state_applies_to_every_pool(tmp_path):
    config = write_config(tmp_path, {
        "a": {"account": "acct", "constraints": ["acct:weekly"]},
        "b": {"account": "acct", "constraints": ["acct:weekly"]},
        "c": {"account": "other", "constraints": ["other:weekly"]},
    })
    reset = NOW + timedelta(hours=30)
    histories = {
        "a": [obs("a", NOW - timedelta(minutes=2), [("acct:weekly", 100.0, reset, 10080)], exhausted=True)],
        "b": [obs("b", NOW - timedelta(hours=2), [("acct:weekly", 40.0, reset, 10080)])],
        "c": linear("c", "other:weekly", 50.0, 0.5, 100, 10080),
    }
    states, params = states_for(config, histories)
    assert states["b"].blocked_until == reset
    result = allocate(config, states, NOW, params, Request())
    assert set(result.blocked) == {"a", "b"} and result.targets == {"c": 1.0}


def test_history_is_ordered_by_instant_not_string(tmp_path):
    config = write_config(tmp_path, {"a": {"account": "a", "constraints": ["a:weekly"]}})
    reset = NOW + timedelta(days=3)
    older = obs("a", NOW, [("a:weekly", 10.0, reset, 10080)])
    newer = obs("a", NOW + timedelta(milliseconds=500), [("a:weekly", 90.0, reset, 10080)])
    states, _ = states_for(config, {"a": [newer, older]}, now=NOW + timedelta(seconds=1))
    assert states["a"].constraints[0].pct_used == pytest.approx(90.0)


def test_capped_hours_are_excluded_from_the_fit():
    reset = NOW + timedelta(days=3)
    rows = []
    for hour in range(11):  # 10% -> 20% over 10h, but hours 1-8 were capped by the 5h window
        weekly = 10 + 5 * min(hour, 1) + (5 if hour >= 10 else 0) if hour not in (9,) else 15.0
        five = 100.0 if 1 <= hour <= 8 else 50.0
        rows.append(obs("p", NOW - timedelta(hours=10 - hour), [
            ("p:weekly", weekly, reset, 10080), ("p:5h", five, NOW + timedelta(hours=3), 300)]))
    burn = estimate_burn(rows, "p:weekly", rows[-1]["constraints"][0], NOW, 10080,
                         EngineParams(blend_hours=0.1))
    assert burn.rate == pytest.approx(5.0)


def test_unknown_window_reset_waits_for_a_fresh_reading(tmp_path):
    config = write_config(tmp_path, {"p": {"account": "p", "constraints": ["p:custom"]}})
    reading = {**obs("p", NOW - timedelta(hours=2), [("p:custom", 30.0, NOW - timedelta(hours=1), 60)])}
    reading["constraints"][0]["window_minutes"] = None
    states, _ = states_for(config, {"p": [reading]})
    assert states["p"].constraints[0].confidence == "unknown"
    assert states["p"].m_long == 1.0


def test_zero_headroom_without_burn_is_not_neutral(tmp_path):
    config = write_config(tmp_path, {"p": {"account": "p", "constraints": ["p:weekly"]}})
    row = obs("p", NOW, [("p:weekly", 100.0, NOW + timedelta(hours=10), 10080)])
    states, _ = states_for(config, {"p": [row]})
    assert states["p"].m_long == pytest.approx(0.1)
    assert states["p"].blocked_until is None              # low weight, not a block


def test_a_min_only_for_zero_headroom(tmp_path):
    config = write_config(tmp_path, {"p": {"account": "p", "constraints": ["p:5h", "p:weekly"]}})
    five_reset, week_reset = NOW + timedelta(hours=3), NOW + timedelta(days=3)
    rows = [obs("p", NOW - timedelta(minutes=30 * k), [
        ("p:5h", 99.4 - 5 * k, five_reset, 300), ("p:weekly", 50.0 - 0.1 * k, week_reset, 10080)])
        for k in reversed(range(4))]
    states, _ = states_for(config, {"p": rows})
    # 0.6 left at 10 %/h with 3h to go -> 0.02, below a_min but still positive headroom.
    assert states["p"].a_5h == pytest.approx(0.6 / (10 * 3), rel=1e-3)


def test_unknown_pool_keeps_the_abundance_bias_off(tmp_path):
    config = write_config(tmp_path, {
        "soon": {"account": "s", "constraints": ["s:weekly"]},
        "late": {"account": "l", "constraints": ["l:weekly"]},
        "dark": {"account": "d", "constraints": ["d:weekly"]},
    })
    histories = {
        "soon": linear("soon", "s:weekly", 40.0, 60 / (10 * 2), 10, 10080),
        "late": linear("late", "l:weekly", 40.0, 60 / (100 * 2), 100, 10080),
    }
    states, params = states_for(config, histories)
    assert allocate(config, states, NOW, params, Request()).gamma_eff == 0


def test_borrowing_surplus_is_not_reduced_by_reset_bias(tmp_path):
    config = write_config(tmp_path, {
        "home": {"account": "h", "constraints": ["h:weekly"]},
        "donor": {"account": "d", "constraints": ["d:weekly"]},
    }, accounts={"h": ["personal"], "d": ["org"]})
    histories = {  # home m = 1.3 resetting in 1h; donor m = 18 resetting in 10h
        "home": linear("home", "h:weekly", 87.0, 13 / 1.3, 1, 10080, step_h=0.25),
        "donor": linear("donor", "d:weekly", 10.0, 0.5, 10, 10080),
    }
    states, params = states_for(config, histories)
    result = allocate(config, states, NOW, params, Request(context="personal"))
    assert "donor" in result.borrowing
    assert result.raw["donor"] > 0.75                  # was ~0.32 when bias also hit the donor


def test_sustainable_paid_split_is_preserved(tmp_path):
    config = write_config(tmp_path, {
        "sub": {"account": "s", "constraints": ["s:weekly"]},
        "api1": {"account": "m1", "kind": "metered", "constraints": []},
        "api2": {"account": "m2", "kind": "metered", "constraints": []},
    })
    states, params = states_for(config, {"sub": linear("sub", "s:weekly", 50.0, 0.5, 100, 10080)})
    shares = routed_shares(shares_from(sub=6, api1=2, api2=2), config.pools, params)
    result = allocate(config, states, NOW, params, Request(), shares)
    assert result.raw == pytest.approx({"sub": 0.6, "api1": 0.2, "api2": 0.2}, abs=1e-6)


def test_damping_starts_from_actual_routed_shares(tmp_path):
    config = write_config(tmp_path, {
        "a": {"account": "a", "constraints": ["a:weekly"]},
        "b": {"account": "b", "constraints": ["b:weekly"]},
    })
    # raw target 60/40 against an actual 90/10 split
    m_a = 0.6 / 0.9 / (0.4 / 0.1)
    histories = {
        "a": linear("a", "a:weekly", 50.0, 0.5 / m_a, 100, 10080),
        "b": linear("b", "b:weekly", 50.0, 0.5, 100, 10080),
    }
    states, params = states_for(config, histories)
    shares = routed_shares(shares_from(a=9, b=1), config.pools, params)
    result = allocate(config, states, NOW, params, Request(), shares, previous={"a": 0.6, "b": 0.4})
    assert result.raw["a"] < 0.75                      # raw moves well away from 90/10
    # Half way from the actual 90/10 split, not from the previous 60/40 recommendation.
    assert result.targets["a"] == pytest.approx(0.9 + 0.5 * (result.raw["a"] - 0.9), abs=1e-9)


def test_invalid_stored_data_only_affects_its_pool(tmp_path):
    config = write_config(tmp_path, {
        "a": {"account": "a", "constraints": ["a:weekly"]},
        "b": {"account": "b", "constraints": ["b:weekly"]},
    })
    broken = obs("a", NOW, [("a:weekly", 50.0, NOW + timedelta(days=1), 10080)])
    del broken["constraints"][0]["pct_used"]
    states, params = states_for(config, {"a": [broken], "b": linear("b", "b:weekly", 50.0, 0.5, 100, 10080)})
    assert states["a"].confidence == "unknown" and states["b"].confidence == "live"


def test_far_future_timestamps_are_rejected():
    from corral.quota.schema import QuotaError, timestamp

    with pytest.raises(QuotaError):
        timestamp("9999-12-31T23:59:50Z")


def test_cli_hold_keeps_its_deadline_and_expires(tmp_path, capsys, monkeypatch):
    from corral.quota import cli as quota_cli

    (tmp_path / "corral.yaml").write_text("quota_file: quota.yaml\n")
    write_config(tmp_path, {
        "a": {"account": "a", "constraints": ["a:5h"]},
        "b": {"account": "b", "constraints": ["b:weekly"]},
    })
    base = ["quota", "--config", str(tmp_path / "corral.yaml"), "--state", str(tmp_path / "s")]
    clock = {"now": NOW}
    monkeypatch.setattr(quota_cli, "utc_now", lambda: clock["now"])
    five_reset = (NOW + timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    week_reset = (NOW + timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert corral_main([*base, "record", "a", "a:5h", "100", "--resets-at", five_reset]) == 0
    assert corral_main([*base, "record", "b", "b:weekly", "50", "--resets-at", week_reset]) == 0
    capsys.readouterr()
    assert corral_main([*base, "advise", "--format", "json"]) == 0
    first = json.loads(capsys.readouterr().out)
    assert first["expires_at"].startswith(five_reset[:16])       # ends at the 5h reset
    clock["now"] = NOW + timedelta(minutes=2)                   # within the tick, past the deadline
    assert corral_main([*base, "advise", "--format", "json"]) == 0
    second = json.loads(capsys.readouterr().out)
    assert second["targets"] != first["targets"]                # recomputed, not re-issued
    assert second["expires_at"] > first["expires_at"]


# ----------------------------------------------------------------- review round 2


def test_unflagged_reading_from_a_sharing_pool_does_not_clear_exhaustion(tmp_path):
    config = write_config(tmp_path, {
        "a": {"account": "acct", "constraints": ["acct:weekly"]},
        "b": {"account": "acct", "constraints": ["acct:weekly"]},
    })
    reset = NOW + timedelta(days=3)
    histories = {
        "a": [obs("a", NOW - timedelta(minutes=2), [("acct:weekly", 100.0, reset, 10080)], exhausted=True)],
        "b": [obs("b", NOW - timedelta(minutes=1),
                  [("acct:weekly", 99.0, reset + timedelta(minutes=2), 10080)])],
    }
    states, _ = states_for(config, histories)
    assert states["a"].blocked_until == reset and states["b"].blocked_until == reset


def test_an_alias_of_the_same_donor_adds_no_borrowing_capacity(tmp_path):
    def borrowed(pools):
        config = write_config(tmp_path, pools, accounts={"h": ["personal"], "d": ["org"]})
        histories = {"home": linear("home", "h:weekly", 50.0, 0.5, 100, 10080)}
        for pid in pools:
            if pid != "home":
                histories[pid] = linear(pid, "d:weekly", 10.0, 0.5, 10, 10080)
        states, params = states_for(config, histories)
        result = allocate(config, states, NOW, params, Request(context="personal"))
        return sum(v for pid, v in result.raw.items() if pid != "home")

    one = borrowed({"home": {"account": "h", "constraints": ["h:weekly"]},
                    "donor": {"account": "d", "constraints": ["d:weekly"]}})
    two = borrowed({"home": {"account": "h", "constraints": ["h:weekly"]},
                    "donor": {"account": "d", "constraints": ["d:weekly"]},
                    "donor2": {"account": "d", "constraints": ["d:weekly"]}})
    assert two == pytest.approx(one, abs=1e-9)


def test_small_drop_without_reset_time_splits_the_fit():
    rows = [obs("p", NOW - timedelta(hours=3 - k), [("p:weekly", pct, NOW, 10080)])
            for k, pct in enumerate([40.0, 42.0, 41.7, 43.7])]   # a 0.3-point drop: a reset
    for row in rows:
        row["constraints"][0]["resets_at"] = None
    burn = estimate_burn(rows, "p:weekly", rows[-1]["constraints"][0], NOW, 10080,
                         EngineParams(min_fit_minutes=30, blend_hours=0.1))
    assert burn.rate == pytest.approx(2.0)


def test_full_usage_without_reset_time_is_not_neutral(tmp_path):
    config = write_config(tmp_path, {"p": {"account": "p", "constraints": ["p:weekly"]}})
    row = obs("p", NOW, [("p:weekly", 100.0, NOW + timedelta(days=1), 10080)])
    row["constraints"][0]["resets_at"] = None
    states, _ = states_for(config, {"p": [row]})
    assert states["p"].m_long == pytest.approx(0.1)

    class Fake:
        def history(self, pool, limit=None):
            return [row]

        def refusals(self, pool):
            return []

        def assignments(self):
            return []

    assert advise(Fake(), config, NOW)["targets"] == {"p": 1.0}   # no crash without a reset time


def test_paid_overflow_uses_one_aggregate_share(tmp_path):
    config = write_config(tmp_path, {
        "sub": {"account": "s", "constraints": ["s:weekly"]},
        "api1": {"account": "m1", "kind": "metered", "constraints": []},
        "api2": {"account": "m2", "kind": "metered", "constraints": []},
    })
    states, params = states_for(config, {"sub": linear("sub", "s:weekly", 50.0, 0.625, 100, 10080)})
    shares = routed_shares(shares_from(sub=8, api1=2), config.pools, params)
    result = allocate(config, states, NOW, params, Request(), shares)
    m = m_(0.8)
    paid = max(0.2, (1 - m) * 0.8) / m
    assert result.raw["api2"] == 0                     # today's paid split is kept
    assert result.raw["api1"] == pytest.approx(paid / (paid + 0.8 * m), abs=1e-6)


def test_snapshot_skips_a_legacy_out_of_range_row(tmp_path):
    from corral.execution.store import Store
    from corral.quota.aging import snapshot
    from corral.quota.store import OBSERVATION, QuotaStore

    config = write_config(tmp_path, {"a": {"account": "a", "constraints": ["a:weekly"]},
                                     "b": {"account": "b", "constraints": ["b:weekly"]}})
    store = QuotaStore(Store(tmp_path / "s.sqlite"))
    store.append_observation(obs("b", NOW, [("b:weekly", 10.0, NOW + timedelta(days=1), 10080)]))
    legacy = obs("a", NOW, [("a:weekly", 10.0, NOW + timedelta(days=1), 10080)])
    legacy["observed_at"] = "9999-12-31T23:59:50Z"
    store.store.put_once(OBSERVATION, "a!9999-12-31T23:59:50.000000+00:00", legacy)
    result = snapshot(config, store, NOW)
    assert [row["pool"] for row in result["pools"]] == ["b"] and result["invalid_pools"] == ["a"]
    assert advise(store, config, NOW)["ranking"]           # advice still works


def test_cli_hold_remembers_a_shortened_deadline(tmp_path, capsys, monkeypatch):
    from corral.quota import cli as quota_cli

    (tmp_path / "corral.yaml").write_text("quota_file: quota.yaml\n")
    write_config(tmp_path, {
        "a": {"account": "a", "constraints": ["a:weekly"]},
        "b": {"account": "b", "constraints": ["b:5h"]},
    })
    base = ["quota", "--config", str(tmp_path / "corral.yaml"), "--state", str(tmp_path / "s")]
    clock = {"now": NOW}
    monkeypatch.setattr(quota_cli, "utc_now", lambda: clock["now"])
    week = (NOW + timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert corral_main([*base, "record", "a", "a:weekly", "50", "--resets-at", week]) == 0
    capsys.readouterr()
    assert corral_main([*base, "advise", "--format", "json"]) == 0          # 12:00, valid to 12:30
    first = json.loads(capsys.readouterr().out)
    clock["now"] = NOW + timedelta(minutes=1)                               # a 5h reset at 12:02 appears
    soon = (NOW + timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert corral_main([*base, "record", "b", "b:5h", "100", "--resets-at", soon]) == 0
    capsys.readouterr()
    assert corral_main([*base, "advise", "--format", "json"]) == 0
    second = json.loads(capsys.readouterr().out)
    clock["now"] = NOW + timedelta(minutes=3)
    assert corral_main([*base, "advise", "--format", "json"]) == 0
    third = json.loads(capsys.readouterr().out)
    assert first["held"] is False and first["expires_at"].startswith("2026-12-06T12:30")
    assert second["held"] is True and second["targets"] == first["targets"]
    assert second["expires_at"].startswith(soon[:16])        # deadline shortened to 12:02
    assert third["held"] is False                            # recomputed after 12:02, not re-issued



# ----------------------------------------------------------------- review round 3


def test_equal_time_clearance_does_not_beat_exhaustion(tmp_path):
    config = write_config(tmp_path, {
        "a": {"account": "acct", "constraints": ["acct:weekly"]},
        "b": {"account": "acct", "constraints": ["acct:weekly"]},
    })
    reset, at = NOW + timedelta(days=2), NOW - timedelta(minutes=1)
    histories = {"a": [obs("a", at, [("acct:weekly", 100.0, reset, 10080)], exhausted=True)],
                 "b": [obs("b", at, [("acct:weekly", 99.0, reset, 10080)], exhausted=False)]}
    states, _ = states_for(config, histories)
    assert states["a"].blocked_until == reset and states["b"].blocked_until == reset


def test_legacy_row_does_not_hide_a_refusal_or_valid_readings(tmp_path):
    config = write_config(tmp_path, {"a": {"account": "a", "constraints": ["a:weekly"]},
                                     "b": {"account": "b", "constraints": ["b:weekly"]}})
    legacy = obs("a", NOW, [("a:weekly", 10.0, NOW + timedelta(days=1), 10080)])
    legacy["observed_at"] = "9999-12-31T23:59:50Z"
    good = linear("a", "a:weekly", 50.0, 0.5, 100, 10080)
    refusal = {"pool": "a", "constraint": "a:weekly", "observed_at": iso(NOW),
               "until": iso(NOW + timedelta(hours=2)), "schema_version": 1}
    states, params = states_for(config, {"a": good + [legacy],
                                         "b": linear("b", "b:weekly", 50.0, 0.5, 100, 10080)},
                                {"a": [refusal]})
    assert states["a"].confidence == "live" and states["a"].blocked_until is not None
    assert "a" not in allocate(config, states, NOW, params, Request()).targets


def test_alias_with_a_full_five_hour_window_keeps_the_group_surplus(tmp_path):
    def borrowed(with_alias):
        pools = {"home": {"account": "h", "constraints": ["h:weekly"]},
                 "donor": {"account": "d", "constraints": ["d:weekly"]}}
        if with_alias:
            pools["alias"] = {"account": "d", "constraints": ["d:weekly", "d:5h"]}
        config = write_config(tmp_path, pools, accounts={"h": ["personal"], "d": ["org"]})
        histories = {"home": linear("home", "h:weekly", 50.0, 0.5, 100, 10080),
                     "donor": linear("donor", "d:weekly", 10.0, 0.5, 10, 10080)}
        if with_alias:
            histories["alias"] = [obs("alias", NOW, [("d:5h", 100.0, NOW + timedelta(hours=2), 300)])]
        states, params = states_for(config, histories)
        result = allocate(config, states, NOW, params, Request(context="personal"))
        return sum(v for pid, v in result.raw.items() if pid != "home")

    assert borrowed(True) == pytest.approx(borrowed(False), abs=0.01)


def test_many_aliases_with_long_histories_stay_fast(tmp_path):
    import time

    pools = {f"p{i}": {"account": "acct", "constraints": ["acct:weekly"]} for i in range(12)}
    config = write_config(tmp_path, pools)
    reset = NOW + timedelta(days=3)
    rows = [obs("p0", NOW - timedelta(minutes=15 * k), [("acct:weekly", 50.0 - 0.01 * k, reset, 10080)])
            for k in range(2000)]
    histories = {pid: [{**row, "pool": pid} for row in rows] for pid in pools}
    started = time.perf_counter()
    states_for(config, histories)
    assert time.perf_counter() - started < 5


def test_no_record_and_stale_holds_never_rewrite_a_newer_publication(tmp_path):
    from corral.execution.store import Store
    from corral.quota.store import QuotaStore

    store = QuotaStore(Store(tmp_path / "s.sqlite"))
    store.save_advice("s", NOW, {"a": 1.0}, expires_at=iso(NOW + timedelta(minutes=30)), blocked=[])
    store.save_advice("s", NOW + timedelta(minutes=3), {"a": 0.5, "b": 0.5},
                      expires_at=iso(NOW + timedelta(minutes=33)), blocked=[])
    store.save_advice("s", NOW + timedelta(minutes=1), {"a": 1.0},          # late, older call
                      expires_at=iso(NOW + timedelta(minutes=31)), blocked=[])
    store.shorten_advice("s", iso(NOW), iso(NOW + timedelta(minutes=2)))     # stale hold
    last = store.last_advice("s")
    assert last["targets"] == {"a": 0.5, "b": 0.5}
    assert last["expires_at"] == iso(NOW + timedelta(minutes=33))


# ----------------------------------------------------------------- review round 4


def test_legacy_reset_time_does_not_hide_a_valid_exhaustion(tmp_path):
    config = write_config(tmp_path, {"a": {"account": "a", "constraints": ["a:weekly"]},
                                     "b": {"account": "b", "constraints": ["b:weekly"]}})
    reset = NOW + timedelta(days=1)
    exhausted = obs("a", NOW - timedelta(minutes=5), [("a:weekly", 100.0, reset, 10080)], exhausted=True)
    legacy = obs("a", NOW - timedelta(minutes=1), [("a:weekly", 10.0, reset, 10080)])
    legacy["constraints"][0]["resets_at"] = "9999-12-31T23:59:50Z"
    states, params = states_for(config, {"a": [exhausted, legacy],
                                         "b": linear("b", "b:weekly", 50.0, 0.5, 100, 10080)})
    assert states["a"].blocked_until == reset
    assert "a" not in allocate(config, states, NOW, params, Request()).targets


def test_expired_exhaustion_does_not_replace_a_fresh_equal_time_reading(tmp_path):
    config = write_config(tmp_path, {"a": {"account": "acct", "constraints": ["acct:weekly"]},
                                     "b": {"account": "acct", "constraints": ["acct:weekly"]}})
    at = NOW - timedelta(minutes=1)
    histories = {
        "a": [obs("a", at, [("acct:weekly", 100.0, NOW, 10080)], exhausted=True)],
        "b": [obs("b", at, [("acct:weekly", 80.0, NOW + timedelta(days=2), 10080)])],
    }
    states, _ = states_for(config, histories)
    constraint = states["b"].constraints[0]
    assert constraint.pct_used == pytest.approx(80.0) and not constraint.rolled_over


def test_borrow_groups_cannot_collide_with_pool_names(tmp_path):
    def donor_share(extra):
        pools = {"home": {"account": "h", "constraints": ["h:weekly"]},
                 "donor": {"account": "d", "constraints": ["pool:ghost"]}, **extra}
        config = write_config(tmp_path, pools, accounts={"h": ["personal"], "d": ["org"], "g": ["org"]})
        histories = {"home": linear("home", "h:weekly", 50.0, 0.5, 100, 10080),
                     "donor": linear("donor", "pool:ghost", 10.0, 0.5, 10, 10080)}
        states, params = states_for(config, histories)
        return allocate(config, states, NOW, params, Request(context="personal")).raw["donor"]

    alone = donor_share({})
    assert donor_share({"ghost": {"account": "g", "constraints": ["g:weekly"]}}) == pytest.approx(alone)


def test_history_limit_covers_three_monthly_windows_at_five_minutes():
    from corral.quota.advice import HISTORY_LIMIT

    assert HISTORY_LIMIT * 5 >= 3 * 30 * 24 * 60 + 24 * 60


def test_shared_constraint_is_fit_once(tmp_path, monkeypatch):
    from corral.quota import engine

    pools = {f"p{i}": {"account": "acct", "constraints": ["acct:weekly"]} for i in range(12)}
    config = write_config(tmp_path, pools)
    rows = linear("p0", "acct:weekly", 50.0, 0.5, 100, 10080)
    calls = []
    original = engine.constraint_state
    monkeypatch.setattr(engine, "constraint_state", lambda *a, **k: calls.append(1) or original(*a, **k))
    states_for(config, {pid: [{**row, "pool": pid} for row in rows] for pid in pools})
    assert len(calls) == 1


def test_cli_no_record_never_persists(tmp_path, capsys, monkeypatch):
    from corral.execution.store import Store
    from corral.quota import cli as quota_cli
    from corral.quota.store import QuotaStore

    (tmp_path / "corral.yaml").write_text("quota_file: quota.yaml\n")
    write_config(tmp_path, {"a": {"account": "a", "constraints": ["a:weekly"]},
                            "b": {"account": "b", "constraints": ["b:5h"]}})
    base = ["quota", "--config", str(tmp_path / "corral.yaml"), "--state", str(tmp_path / "s")]
    clock = {"now": NOW}
    monkeypatch.setattr(quota_cli, "utc_now", lambda: clock["now"])
    week = (NOW + timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert corral_main([*base, "record", "a", "a:weekly", "50", "--resets-at", week]) == 0
    assert corral_main([*base, "advise", "--format", "json"]) == 0
    store = QuotaStore(Store(tmp_path / "s" / "controller.sqlite"))
    saved = store.last_advice("-|personal|separated")
    clock["now"] = NOW + timedelta(minutes=1)
    soon = (NOW + timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert corral_main([*base, "record", "b", "b:5h", "100", "--resets-at", soon]) == 0
    capsys.readouterr()
    assert corral_main([*base, "advise", "--format", "json", "--no-record"]) == 0
    assert json.loads(capsys.readouterr().out)["expires_at"].startswith(soon[:16])
    assert store.last_advice("-|personal|separated") == saved


# ----------------------------------------------------------------- review round 5


def test_bad_sibling_reset_does_not_drop_a_valid_block(tmp_path):
    config = write_config(tmp_path, {"a": {"account": "acct", "constraints": ["acct:weekly", "acct:5h"]},
                                     "b": {"account": "acct", "constraints": ["acct:weekly"]}})
    reset = NOW + timedelta(hours=5)
    row = obs("a", NOW - timedelta(minutes=5), [("acct:weekly", 100.0, reset, 10080),
                                                ("acct:5h", 10.0, reset, 300)], exhausted=True)
    row["constraints"][1]["resets_at"] = "9999-12-31T23:59:50Z"
    row["constraints"][1].pop("provider_exhausted")
    states, _ = states_for(config, {"a": [row]})
    assert states["b"].blocked_until == reset


def test_lagging_expired_report_cannot_clear_an_active_block(tmp_path):
    config = write_config(tmp_path, {"a": {"account": "acct", "constraints": ["acct:weekly"]},
                                     "b": {"account": "acct", "constraints": ["acct:weekly"]}})
    reset = NOW + timedelta(hours=5)
    histories = {
        "a": [obs("a", NOW - timedelta(minutes=10), [("acct:weekly", 100.0, reset, 10080)], exhausted=True)],
        "b": [obs("b", NOW - timedelta(minutes=5),
                  [("acct:weekly", 100.0, NOW - timedelta(minutes=8), 10080)], exhausted=True)],
    }
    states, _ = states_for(config, histories)
    assert states["a"].blocked_until == reset and states["b"].blocked_until == reset


def test_alias_copies_do_not_crowd_out_distinct_samples():
    reset = NOW + timedelta(days=3)
    rows = [obs("a", NOW - timedelta(minutes=5 * (63 - i)), [("p:weekly", 20.0 + min(i, 35), reset, 10080)])
            for i in range(64)]
    params = EngineParams(blend_hours=0.1)
    single = estimate_burn(rows, "p:weekly", rows[-1]["constraints"][0], NOW, 10080, params)
    doubled = rows + [{**row, "pool": "b"} for row in rows]
    both = estimate_burn(doubled, "p:weekly", rows[-1]["constraints"][0], NOW, 10080, params)
    assert both.rate == pytest.approx(single.rate) and single.rate > 0


def test_clearance_of_an_earlier_window_does_not_lift_the_block(tmp_path):
    config = write_config(tmp_path, {"a": {"account": "acct", "constraints": ["acct:5h"]},
                                     "b": {"account": "acct", "constraints": ["acct:5h"]},
                                     "c": {"account": "other", "constraints": ["other:weekly"]}})
    reset = NOW + timedelta(hours=3)
    histories = {
        "a": [obs("a", NOW - timedelta(minutes=10), [("acct:5h", 100.0, reset, 300)], exhausted=True)],
        "b": [obs("b", NOW - timedelta(minutes=5),            # lagging report of the previous window
                  [("acct:5h", 40.0, reset - timedelta(hours=5), 300)], exhausted=False)],
        "c": linear("c", "other:weekly", 50.0, 0.5, 100, 10080),
    }
    states, params = states_for(config, histories)
    assert states["a"].blocked_until == reset and states["b"].blocked_until == reset
    assert allocate(config, states, NOW, params, Request()).targets == {"c": 1.0}
    histories["b"] = [obs("b", NOW - timedelta(minutes=5), [("acct:5h", 99.0, reset, 300)], exhausted=False)]
    states, _ = states_for(config, histories)
    assert states["a"].blocked_until is None                  # same-window clearance still works


def test_damping_never_revives_a_zero_weight_pool(tmp_path):
    config = write_config(tmp_path, {
        "p1": {"account": "pers", "constraints": ["pers:weekly"]},
        "p2": {"account": "pers2", "constraints": ["pers2:weekly"]},
        "org": {"account": "org", "constraints": ["org:weekly"]},
    }, accounts={"pers": ["personal"], "pers2": ["personal"], "org": ["org"]})
    histories = {pid: linear(pid, f"{acct}:weekly", 50.0, 0.5, 100, 10080)
                 for pid, acct in (("p1", "pers"), ("p2", "pers2"), ("org", "org"))}
    states, params = states_for(config, histories)
    rows = [{"pool": "org", "size": 8, "at": iso(NOW), "context": "org"},
            {"pool": "p1", "size": 1, "at": iso(NOW), "context": "personal"},
            {"pool": "p2", "size": 1, "at": iso(NOW), "context": None}]
    # Org work recorded for the org context does not count towards personal shares...
    assert routed_shares(rows, config.pools, params, "personal")["org"] == 0
    # ...and even with org-heavy history, damping cannot revive the on-pace org pool.
    shares = routed_shares(rows, config.pools, params)
    result = allocate(config, states, NOW, params, Request(context="personal"), shares)
    assert result.raw.get("org", 0) == 0 and result.targets.get("org", 0) == 0


def test_hold_is_dropped_when_a_pool_target_falls_to_zero(tmp_path):
    config = write_config(tmp_path, {
        "home": {"account": "h", "constraints": ["h:weekly"]},
        "donor": {"account": "d", "constraints": ["d:weekly"]},
    }, accounts={"h": ["personal"], "d": ["org"]})

    class Fake:
        def __init__(self, donor_burn):
            self.donor_burn = donor_burn

        def history(self, pool, limit=None):
            if pool == "home":
                return linear("home", "h:weekly", 50.0, 0.5, 100, 10080)
            return linear("donor", "d:weekly", 50.0, self.donor_burn, 100, 10080)

        def refusals(self, pool):
            return []

        def assignments(self):
            return []

    first = advise(Fake(0.05), config, NOW, context="personal")       # donor has a big surplus
    assert first["targets"]["donor"] > 0.5
    hold = {"targets": first["targets"], "blocked": [], "expires_at": first["expires_at"]}
    later = advise(Fake(0.5), config, NOW + timedelta(minutes=5), context="personal", hold=hold)
    assert later["held"] is False and later["targets"].get("donor", 0) == 0


def test_idle_rolling_window_without_reset_counts_as_unused(tmp_path):
    config = write_config(tmp_path, {"idle": {"account": "i", "constraints": ["i:weekly"]},
                                     "busy": {"account": "b", "constraints": ["b:weekly"]}})
    idle = obs("idle", NOW, [("i:weekly", 0.0, NOW, 10080)])
    idle["constraints"][0]["resets_at"] = None      # agy: an unused window has no reset yet
    states, params = states_for(config, {"idle": [idle],
                                         "busy": linear("busy", "b:weekly", 50.0, 0.5, 100, 10080)})
    constraint = states["idle"].constraints[0]
    assert constraint.horizon_source == "idle-window"
    assert constraint.horizon_at == NOW + timedelta(minutes=10080)
    assert states["idle"].m_long == pytest.approx(10.0)
    result = allocate(config, states, NOW, params, Request())
    assert result.raw["idle"] > result.raw["busy"]
    used = obs("idle", NOW, [("i:weekly", 30.0, NOW, 10080)])
    used["constraints"][0]["resets_at"] = None      # used but no reset time: stays unknown pace
    states, _ = states_for(config, {"idle": [used]})
    assert states["idle"].constraints[0].horizon_source == "scheduled"
