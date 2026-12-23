"""Display row formatting and HTTP display route (APP-10, APP-11, APP-13, APP-14)."""

from __future__ import annotations

import json
import secrets
from datetime import datetime, timedelta, timezone
from http.client import HTTPConnection
from threading import Thread

from corral.execution.store import Store
from corral.quota import display as quota_display
from corral.quota.config import load_quota_config
from corral.quota.schema import QuotaError, iso as quota_iso
from corral.quota.server import create_server
from corral.quota.store import QuotaStore
from corral.quota.wire import PREFIX

NOW = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)


def iso(delta: timedelta | None) -> str | None:
    return None if delta is None else (NOW + delta).isoformat().replace("+00:00", "Z")


def constraint(
    cid, used, resets=timedelta(days=2), exhausts=None, projected=None, blocked=None
):
    return {
        "id": cid,
        "pct_used": used,
        "resets_at": iso(resets),
        "exhausts_at": iso(exhausts),
        "projected_left_at_reset_pct": projected,
        "blocked_until": iso(blocked),
    }


def window_pool(name, *constraints, binding=None, **extra):
    return {
        "pool": name,
        "kind": "subscription",
        "effective_confidence": "live",
        "age_seconds": 60,
        "derived": {
            "binding": binding or constraints[0]["id"],
            "constraints": list(constraints),
        },
        **extra,
    }


def balance_pool(name, amount, **extra):
    return {
        "pool": name,
        "kind": "metered",
        "effective_confidence": "live",
        "balance": {"amount": amount, "currency": "USD", "mtd_spend": None},
        **extra,
    }


def rows(*pools, order=(), labels=None):
    return quota_display.build_rows(
        {"pools": list(pools)}, NOW, list(order), labels or {}
    )


def one(pool):
    (row,) = rows(pool)
    return row


def test_app11_big_number_is_percent_used_of_binding_window():
    """APP-11: moved row logic keeps big number and pct on the binding window."""
    row = one(
        window_pool(
            "a",
            constraint("a:5h", 90),
            constraint("a:weekly", 76.4),
            binding="a:weekly",
        )
    )
    assert (row["kind"], row["win"], row["big"], row["pct"]) == (
        "w",
        "weekly",
        "76",
        76,
    )


def test_app11_binding_falls_back_to_most_used_constraint():
    """APP-11: missing derived binding falls back to most-used constraint."""
    row = one(
        window_pool(
            "a", constraint("a:5h", 10), constraint("a:weekly", 60), binding="a:missing"
        )
    )
    assert row["win"] == "weekly" and row["pct"] == 60


def test_app11_reset_countdown_and_idle_window():
    """APP-11: reset countdown formats duration or 'not started'."""
    assert (
        one(
            window_pool(
                "a", constraint("a:weekly", 5, resets=timedelta(days=2, hours=11))
            )
        )["reset"]
        == "2d 11h"
    )
    assert (
        one(window_pool("a", constraint("a:5h", 0, resets=None)))["reset"]
        == "not started"
    )


def test_app11_pace_rule_order():
    """APP-11: pace rule priority and colours match relay.py."""
    blocked = constraint("a:weekly", 100, blocked=timedelta(hours=2))
    assert (
        one(window_pool("a", blocked))["color"],
        one(window_pool("a", blocked))["pace"],
    ) == ("red", "blocked 2h")
    full = one(window_pool("a", constraint("a:weekly", 100, exhausts=timedelta(0))))
    assert (full["color"], full["pace"]) == ("red", "full until reset")
    soon = one(
        window_pool(
            "a", constraint("a:weekly", 76, exhausts=timedelta(hours=17), projected=-40)
        )
    )
    assert (soon["color"], soon["pace"], soon["pc"]) == ("red", "100% in 17h", "red")
    later = one(
        window_pool(
            "a",
            constraint(
                "a:weekly", 50, resets=timedelta(days=5), exhausts=timedelta(days=3)
            ),
        )
    )
    assert (later["color"], later["pace"]) == ("amber", "100% in 3d")
    fine = one(window_pool("a", constraint("a:weekly", 53, projected=33.3)))
    assert (fine["color"], fine["pace"], fine["pc"]) == (
        "green",
        "~67% at reset",
        "grey",
    )
    tight = one(window_pool("a", constraint("a:weekly", 84, projected=11.5)))
    assert (tight["color"], tight["pace"]) == ("amber", "~88% at reset")
    plain = one(window_pool("a", constraint("a:weekly", 20)))
    assert (plain["color"], plain["pace"]) == ("green", "")


def test_app11_exhaustion_after_reset_is_not_a_warning():
    """APP-11: exhaustion after reset is not treated as a warning."""
    row = one(
        window_pool(
            "a",
            constraint(
                "a:weekly",
                40,
                resets=timedelta(days=1),
                exhausts=timedelta(days=2),
                projected=30,
            ),
        )
    )
    assert row["color"] == "green" and row["pace"] == "~70% at reset"


def test_app11_five_hour_bar_only_for_active_non_binding_window():
    """APP-11: p5 shows active non-binding 5h usage only."""
    active = window_pool(
        "a",
        constraint("a:weekly", 70),
        constraint("a:5h", 83.2, resets=timedelta(hours=3)),
    )
    assert one(active)["p5"] == 83
    idle = window_pool(
        "a", constraint("a:weekly", 70), constraint("a:5h", 0, resets=None)
    )
    assert one(idle)["p5"] == -1
    binding = window_pool("a", constraint("a:5h", 70, resets=timedelta(hours=3)))
    assert one(binding)["p5"] == -1


def test_app11_balance_colours():
    """APP-11: metered balance formatting and colour thresholds are preserved."""
    assert one(balance_pool("d", 43.38)) == {
        "pool": "d",
        "kind": "b",
        "name": "D",
        "big": "$43.38",
        "color": "green",
        "pace": "",
        "pc": "grey",
        "flag": "",
        "usable": True,
    }
    assert one(balance_pool("d", 2))["color"] == "amber"
    empty = one(balance_pool("d", 0))
    assert (empty["color"], empty["pace"]) == ("red", "empty")


def test_app11_flags():
    """APP-11: short flag truncation and old-reading formatting are unchanged."""
    assert (
        one(window_pool("a", constraint("a:weekly", 1), diagnostic="timeout"))["flag"]
        == "timeout"
    )
    assert (
        one(
            window_pool(
                "a", constraint("a:weekly", 1), effective_confidence="estimated"
            )
        )["flag"]
        == "est."
    )
    assert (
        one(window_pool("a", constraint("a:weekly", 1), effective_confidence="cached"))[
            "flag"
        ]
        == ""
    )
    assert (
        one(window_pool("a", constraint("a:weekly", 1), effective_confidence="stale"))[
            "flag"
        ]
        == "stale"
    )
    assert (
        one(window_pool("a", constraint("a:weekly", 1), age_seconds=5 * 3600))["flag"]
        == "5h old"
    )


def test_app11_order_labels_and_hidden_pools():
    """APP-11: order, wildcard, hidden pools, and label overrides match relay.py."""
    pools = [
        balance_pool("z", 1),
        window_pool("b", constraint("b:weekly", 1)),
        window_pool("a", constraint("a:weekly", 1)),
    ]
    assert [r["name"] for r in rows(*pools)] == ["A", "B", "Z"]
    assert [r["name"] for r in rows(*pools, order=["z", "a"], labels={"z": "Zed"})] == [
        "Zed",
        "A",
    ]
    assert [r["name"] for r in rows(*pools, order=["z", "*"])] == ["Z", "A", "B"]


def test_app11_duration_format():
    """APP-11: duration formatting is preserved in corral.quota.display."""
    assert [
        quota_display.duration(s)
        for s in (
            59,
            45 * 60,
            5 * 3600 + 600,
            17 * 3600 + 240,
            2 * 86400 + 11 * 3600,
            3 * 86400,
        )
    ] == [
        "0m",
        "45m",
        "5h 10m",
        "17h",
        "2d 11h",
        "3d",
    ]


def test_app13_rows_carry_pool_diagnostic_and_exhausts_at():
    """APP-13: rows include pool, untruncated diagnostic when set, and exhausts_at when set."""
    clean = one(window_pool("pool-alpha", constraint("acct:weekly", 20)))
    assert clean["pool"] == "pool-alpha"
    assert "diagnostic" not in clean
    assert "exhausts_at" not in clean

    exhausts = iso(timedelta(hours=17))
    failing = one(
        window_pool(
            "pool-beta",
            constraint("acct:weekly", 76, exhausts=timedelta(hours=17), projected=-40),
            diagnostic="very_long_diagnostic_code_here",
            age_seconds=5 * 3600,
        )
    )
    assert failing["pool"] == "pool-beta"
    assert failing["diagnostic"] == "very_long_diagnostic_code_here"
    assert failing["flag"] == "5h old"
    assert failing["exhausts_at"] == exhausts


def test_app14_window_row_is_unusable_when_blocked_or_full():
    """APP-14: a blocked window or 100% used means the pool cannot take work now."""
    full = one(window_pool("a", constraint("a:weekly", 100)))
    assert full["usable"] is False
    blocked = constraint("a:weekly", 40, blocked=timedelta(hours=2))
    assert one(window_pool("a", blocked))["usable"] is False
    pool = window_pool("a", constraint("a:weekly", 40))
    pool["derived"]["blocked_until"] = iso(timedelta(hours=2))
    assert one(pool)["usable"] is False


def test_app14_window_row_is_usable_until_it_is_blocked_or_full():
    """APP-14: an expired block, a red pace or a nearly full window can still take work."""
    past = constraint("a:weekly", 40, blocked=timedelta(hours=-1))
    assert one(window_pool("a", past))["usable"] is True
    soon = constraint("a:weekly", 99.6, exhausts=timedelta(minutes=5))
    row = one(window_pool("a", soon))
    assert (row["color"], row["pct"], row["usable"]) == ("red", 100, True)


def test_app14_no_reading_is_usable():
    """APP-14: a pool without a reading is not known to be exhausted."""
    empty = {"pool": "a", "kind": "subscription", "derived": {"constraints": []}}
    assert one(empty)["usable"] is True
    assert one(window_pool("a", constraint("a:weekly", None)))["usable"] is True
    assert one(balance_pool("d", None))["usable"] is True


def test_app14_metered_row_is_unusable_when_the_balance_is_empty():
    """APP-14: an empty balance cannot take work; a low one still can."""
    assert one(balance_pool("d", 0))["usable"] is False
    assert one(balance_pool("d", -1))["usable"] is False
    assert one(balance_pool("d", 0.5))["usable"] is True


def _make_server(tmp_path, monkeypatch, display_block=None):
    read_env = "CORRAL_TEST_DISPLAY_READ"
    token = secrets.token_hex(12)
    monkeypatch.setenv(read_env, token)
    doc = {
        "schema_version": 1,
        "accounts": {"acct-a": {"home_contexts": ["ctx-1"]}},
        "pools": {
            "pool-z": {
                "account": "acct-a",
                "kind": "metered",
                "collector": {"type": "manual"},
            },
            "pool-a": {
                "account": "acct-a",
                "kind": "subscription",
                "constraints": ["acct-a:5h", "acct-a:weekly"],
                "collector": {"type": "manual"},
            },
        },
        "aggregator": {"port": 0, "read_token_env": read_env},
    }
    if display_block is not None:
        doc["display"] = display_block
    cfg_path = tmp_path / "quota.yaml"
    cfg_path.write_text(json.dumps(doc))
    config = load_quota_config(cfg_path)
    store = QuotaStore(Store(tmp_path / "store.sqlite"))
    store.append_observation(
        {
            "schema_version": 1,
            "observed_at": quota_iso(NOW),
            "collector": "manual",
            "pool": "pool-z",
            "kind": "metered",
            "confidence": "live",
            "diagnostic": None,
            "constraints": [],
            "balance": {"amount": 12.5, "currency": "USD", "mtd_spend": None},
        }
    )
    store.append_observation(
        {
            "schema_version": 1,
            "observed_at": quota_iso(NOW - timedelta(hours=1)),
            "collector": "manual",
            "pool": "pool-a",
            "kind": "subscription",
            "confidence": "live",
            "diagnostic": None,
            "constraints": [
                {
                    "id": "acct-a:5h",
                    "pct_used": 20,
                    "resets_at": iso(timedelta(hours=4)),
                    "window_minutes": 300,
                },
                {
                    "id": "acct-a:weekly",
                    "pct_used": 40,
                    "resets_at": iso(timedelta(days=2)),
                    "window_minutes": 10080,
                },
            ],
            "balance": None,
        }
    )
    store.append_observation(
        {
            "schema_version": 1,
            "observed_at": quota_iso(NOW),
            "collector": "manual",
            "pool": "pool-a",
            "kind": "subscription",
            "confidence": "live",
            "diagnostic": None,
            "constraints": [
                {
                    "id": "acct-a:5h",
                    "pct_used": 25,
                    "resets_at": iso(timedelta(hours=3)),
                    "window_minutes": 300,
                },
                {
                    "id": "acct-a:weekly",
                    "pct_used": 45,
                    "resets_at": iso(timedelta(days=2)),
                    "window_minutes": 10080,
                },
            ],
            "balance": None,
        }
    )
    return config, store, token


def test_app10_serve_display_route_auth_and_default_order(tmp_path, monkeypatch):
    """APP-10: GET /v1/quota/display requires read token and uses quota.yaml pool order by default."""
    config, store, token = _make_server(tmp_path, monkeypatch)
    with create_server(config, store, now=lambda: NOW) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            conn = HTTPConnection("127.0.0.1", server.server_port, timeout=3)
            conn.request("GET", PREFIX + "/display")
            assert conn.getresponse().status == 401
            conn.close()

            conn = HTTPConnection("127.0.0.1", server.server_port, timeout=3)
            conn.request(
                "GET", PREFIX + "/display", headers={"Authorization": f"Bearer {token}"}
            )
            resp = conn.getresponse()
            body = json.loads(resp.read().decode())
            conn.close()
            assert resp.status == 200
            assert body["v"] == 2
            assert body["as_of"] == quota_iso(NOW)
            assert [row["pool"] for row in body["rows"]] == ["pool-z", "pool-a"]
            assert [row["name"] for row in body["rows"]] == ["Pool z", "Pool a"]
        finally:
            server.shutdown()
            thread.join(timeout=5)


def test_app10_serve_display_route_uses_display_config(tmp_path, monkeypatch):
    """APP-10: display block in quota.yaml configures pool order and labels."""
    config, store, token = _make_server(
        tmp_path,
        monkeypatch,
        {
            "order": ["pool-a", "pool-z"],
            "labels": {"pool-a": "Alpha", "pool-z": "Credits"},
        },
    )
    with create_server(config, store, now=lambda: NOW) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            conn = HTTPConnection("127.0.0.1", server.server_port, timeout=3)
            conn.request(
                "GET", PREFIX + "/display", headers={"Authorization": f"Bearer {token}"}
            )
            body = json.loads(conn.getresponse().read().decode())
            conn.close()
            assert [row["pool"] for row in body["rows"]] == ["pool-a", "pool-z"]
            assert [row["name"] for row in body["rows"]] == ["Alpha", "Credits"]
        finally:
            server.shutdown()
            thread.join(timeout=5)


def test_app10_display_config_validation(tmp_path):
    """APP-10: display config rejects duplicate order entries, unknown fields, and credential-shaped labels."""
    import pytest

    base = {
        "schema_version": 1,
        "accounts": {"acct-a": {"home_contexts": ["ctx-1"]}},
        "pools": {
            "pool-a": {
                "account": "acct-a",
                "kind": "subscription",
                "collector": {"type": "manual"},
            }
        },
    }
    for bad_display in (
        {"order": ["pool-a", "pool-a"]},
        {"unknown": 1},
        {"labels": {"pool-a": "token=secret-value-here"}},
        {"labels": {"pool-a": "   "}},
    ):
        cfg = tmp_path / "quota.yaml"
        cfg.write_text(json.dumps({**base, "display": bad_display}))
        with pytest.raises(QuotaError):
            load_quota_config(cfg)


def test_app10_and_app11_display_all_query_bypasses_order_filter(tmp_path, monkeypatch):
    """APP-10, APP-11: GET /v1/quota/display?all=1 returns all pools ignoring display.order filter."""
    config, store, token = _make_server(
        tmp_path,
        monkeypatch,
        {"order": ["pool-a"], "labels": {"pool-a": "Alpha"}},
    )
    with create_server(config, store, now=lambda: NOW) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            conn = HTTPConnection("127.0.0.1", server.server_port, timeout=3)
            conn.request(
                "GET", PREFIX + "/display", headers={"Authorization": f"Bearer {token}"}
            )
            filtered = json.loads(conn.getresponse().read().decode())
            conn.close()
            assert [row["pool"] for row in filtered["rows"]] == ["pool-a"]

            conn = HTTPConnection("127.0.0.1", server.server_port, timeout=3)
            conn.request(
                "GET",
                PREFIX + "/display?all=1",
                headers={"Authorization": f"Bearer {token}"},
            )
            all_rows = json.loads(conn.getresponse().read().decode())
            conn.close()
            assert [row["pool"] for row in all_rows["rows"]] == ["pool-z", "pool-a"]

            conn = HTTPConnection("127.0.0.1", server.server_port, timeout=3)
            conn.request(
                "GET",
                PREFIX + "/display?bad=1",
                headers={"Authorization": f"Bearer {token}"},
            )
            assert conn.getresponse().status == 400
            conn.close()
        finally:
            server.shutdown()
            thread.join(timeout=5)
