"""Display rules of examples/quota-display/relay.py, as stated in its README."""

from __future__ import annotations

import importlib.util
import json
import threading
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer

import pytest

from .conftest import REPO_ROOT

_SPEC = importlib.util.spec_from_file_location("quota_display_relay", REPO_ROOT / "examples" / "quota-display" / "relay.py")
relay = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(relay)

NOW = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)


def iso(delta: timedelta | None) -> str | None:
    return None if delta is None else (NOW + delta).isoformat().replace("+00:00", "Z")


def constraint(cid, used, resets=timedelta(days=2), exhausts=None, projected=None, blocked=None):
    return {"id": cid, "pct_used": used, "resets_at": iso(resets), "exhausts_at": iso(exhausts),
            "projected_left_at_reset_pct": projected, "blocked_until": iso(blocked)}


def window_pool(name, *constraints, binding=None, **extra):
    return {"pool": name, "kind": "subscription", "effective_confidence": "live", "age_seconds": 60,
            "derived": {"binding": binding or constraints[0]["id"], "constraints": list(constraints)}, **extra}


def balance_pool(name, amount, **extra):
    return {"pool": name, "kind": "metered", "effective_confidence": "live",
            "balance": {"amount": amount, "currency": "USD", "mtd_spend": None}, **extra}


def rows(*pools, order=(), labels=None):
    return relay.build_rows({"pools": list(pools)}, NOW, list(order), labels or {})


def one(pool):
    (row,) = rows(pool)
    return row


def test_big_number_is_percent_used_of_binding_window():
    row = one(window_pool("a", constraint("a:5h", 90), constraint("a:weekly", 76.4), binding="a:weekly"))
    assert (row["kind"], row["win"], row["big"], row["pct"]) == ("w", "weekly", "76", 76)


def test_binding_falls_back_to_most_used_constraint():
    row = one(window_pool("a", constraint("a:5h", 10), constraint("a:weekly", 60), binding="a:missing"))
    assert row["win"] == "weekly" and row["pct"] == 60


def test_reset_countdown_and_idle_window():
    assert one(window_pool("a", constraint("a:weekly", 5, resets=timedelta(days=2, hours=11))))["reset"] == "2d 11h"
    assert one(window_pool("a", constraint("a:5h", 0, resets=None)))["reset"] == "not started"


def test_pace_rule_order():
    blocked = constraint("a:weekly", 100, blocked=timedelta(hours=2))
    assert (one(window_pool("a", blocked))["color"], one(window_pool("a", blocked))["pace"]) == ("red", "blocked 2h")
    full = one(window_pool("a", constraint("a:weekly", 100, exhausts=timedelta(0))))
    assert (full["color"], full["pace"]) == ("red", "full until reset")
    soon = one(window_pool("a", constraint("a:weekly", 76, exhausts=timedelta(hours=17), projected=-40)))
    assert (soon["color"], soon["pace"], soon["pc"]) == ("red", "100% in 17h", "red")
    later = one(window_pool("a", constraint("a:weekly", 50, resets=timedelta(days=5), exhausts=timedelta(days=3))))
    assert (later["color"], later["pace"]) == ("amber", "100% in 3d")
    fine = one(window_pool("a", constraint("a:weekly", 53, projected=33.3)))
    assert (fine["color"], fine["pace"], fine["pc"]) == ("green", "~67% at reset", "grey")
    tight = one(window_pool("a", constraint("a:weekly", 84, projected=11.5)))
    assert (tight["color"], tight["pace"]) == ("amber", "~88% at reset")
    plain = one(window_pool("a", constraint("a:weekly", 20)))
    assert (plain["color"], plain["pace"]) == ("green", "")


def test_exhaustion_after_reset_is_not_a_warning():
    row = one(window_pool("a", constraint("a:weekly", 40, resets=timedelta(days=1), exhausts=timedelta(days=2), projected=30)))
    assert row["color"] == "green" and row["pace"] == "~70% at reset"


def test_five_hour_bar_only_for_active_non_binding_window():
    active = window_pool("a", constraint("a:weekly", 70), constraint("a:5h", 83.2, resets=timedelta(hours=3)))
    assert one(active)["p5"] == 83
    idle = window_pool("a", constraint("a:weekly", 70), constraint("a:5h", 0, resets=None))
    assert one(idle)["p5"] == -1
    binding = window_pool("a", constraint("a:5h", 70, resets=timedelta(hours=3)))
    assert one(binding)["p5"] == -1


def test_balance_colours():
    assert one(balance_pool("d", 43.38)) == {"kind": "b", "name": "D", "big": "$43.38", "color": "green",
                                                    "pace": "", "pc": "grey", "flag": ""}
    assert one(balance_pool("d", 2))["color"] == "amber"
    empty = one(balance_pool("d", 0))
    assert (empty["color"], empty["pace"]) == ("red", "empty")


def test_flags():
    assert one(window_pool("a", constraint("a:weekly", 1), diagnostic="timeout"))["flag"] == "timeout"
    assert one(window_pool("a", constraint("a:weekly", 1), effective_confidence="estimated"))["flag"] == "est."
    assert one(window_pool("a", constraint("a:weekly", 1), effective_confidence="cached"))["flag"] == ""
    assert one(window_pool("a", constraint("a:weekly", 1), effective_confidence="stale"))["flag"] == "stale"
    assert one(window_pool("a", constraint("a:weekly", 1), age_seconds=5 * 3600))["flag"] == "5h old"


def test_order_labels_and_hidden_pools():
    pools = [balance_pool("z", 1), window_pool("b", constraint("b:weekly", 1)), window_pool("a", constraint("a:weekly", 1))]
    assert [r["name"] for r in rows(*pools)] == ["A", "B", "Z"]
    assert [r["name"] for r in rows(*pools, order=["z", "a"], labels={"z": "Zed"})] == ["Zed", "A"]
    assert [r["name"] for r in rows(*pools, order=["z", "*"])] == ["Z", "A", "B"]


def test_duration_format():
    assert [relay.duration(s) for s in (59, 45 * 60, 5 * 3600 + 600, 17 * 3600 + 240, 2 * 86400 + 11 * 3600, 3 * 86400)] == [
        "0m", "45m", "5h 10m", "17h", "2d 11h", "3d"]


def test_night_brightness_wraps_midnight():
    assert relay.brightness_for(23 * 60, 200, 40, "23-7") == 40
    assert relay.brightness_for(3 * 60, 200, 40, "23-7") == 40
    assert relay.brightness_for(7 * 60, 200, 40, "23-7") == 200
    assert relay.brightness_for(12 * 60, 200, 40, "bad") == 200


def test_night_hours_with_minutes():
    assert relay.brightness_for(0, 200, 0, "00:00-07:30") == 0
    assert relay.brightness_for(7 * 60 + 29, 200, 0, "00:00-07:30") == 0
    assert relay.brightness_for(7 * 60 + 30, 200, 0, "00:00-07:30") == 200
    assert relay.brightness_for(23 * 60 + 59, 200, 0, "00:00-07:30") == 200


def test_brightness_follows_screens_then_falls_back_to_schedule():
    r = relay.Relay({"CORRAL_QUOTA_SNAPSHOT_URL": "http://x", "QUOTA_DISPLAY_FOLLOW_SCREENS": "1",
                     "QUOTA_DISPLAY_NIGHT_HOURS": "00:00-07:30", "QUOTA_DISPLAY_NIGHT_BRIGHTNESS": "0"})
    night, noon = datetime(2026, 12, 11, 3, 0), datetime(2026, 12, 11, 12, 0)
    r.screens = lambda: True
    assert r.brightness(night) == 200
    r.screens = lambda: False
    assert r.brightness(noon) == 0
    r.screens = lambda: None
    assert (r.brightness(night), r.brightness(noon)) == (0, 200)
    r.follow_screens = False
    r.screens = lambda: False
    assert r.brightness(noon) == 200


def _serve(env):
    server = ThreadingHTTPServer(("127.0.0.1", 0), relay.make_handler(relay.Relay(env)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def test_http_requires_display_token_and_reports_upstream_failure():
    server = _serve({"CORRAL_QUOTA_SNAPSHOT_URL": "http://127.0.0.1:9/v1/quota/snapshot", "QUOTA_DISPLAY_TOKEN": "t0k"})
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        try:
            urllib.request.urlopen(base + "/display.json", timeout=5)
            raise AssertionError("expected 401")
        except urllib.error.HTTPError as err:
            assert err.code == 401
        request = urllib.request.Request(base + "/display.json", headers={"Authorization": "Bearer t0k"})
        body = json.load(urllib.request.urlopen(request, timeout=10))
        assert body["v"] == 2 and body["ok"] is False and body["rows"] == [] and body["error"]
        assert "127.0.0.1:9" not in json.dumps(body)
        assert json.load(urllib.request.urlopen(base + "/healthz", timeout=5)) == {"ok": True}
    finally:
        server.shutdown()


def test_rotation_setting():
    assert [relay.parse_rotation(v) for v in ("auto", "", "0", "1", "3", "5")] == [-1, -1, 0, 1, 3, 1]


def test_dead_client_connections_are_closed(monkeypatch):
    """A screen whose Wi-Fi drops mid-request must not hold a relay connection forever.

    Half-open connections once used up the process's file descriptors (launchd allows
    256), after which the relay could no longer reach the aggregator.
    """
    import socket  # noqa: PLC0415

    monkeypatch.setattr(relay, "CLIENT_TIMEOUT_S", 0.3)
    server = _serve({"CORRAL_QUOTA_SNAPSHOT_URL": "http://127.0.0.1:1/v1/quota/snapshot"})
    silent = [socket.create_connection(server.server_address, timeout=5) for _ in range(3)]
    try:
        silent[1].sendall(b"GET /display.json HT")  # cut off mid-request
        for client in silent:
            assert client.recv(1) == b""  # closed by the relay, not by this test
    finally:
        for client in silent:
            client.close()
        server.shutdown()


def test_watchdog_exits_only_after_five_failures_in_a_row():
    """The relay gives up (so launchd restarts it) after 5 failures in a row, not before."""
    results = [False] * 4 + [True] + [False] * 5
    pending = iter(results)
    waits = []

    class Exited(Exception):
        pass

    def check():
        if not next(pending):
            raise OSError("down")

    def leave(code):
        raise Exited(code)

    with pytest.raises(Exited):
        relay.watchdog(check, sleep=waits.append, leave=leave)
    assert len(waits) == len(results)


def test_self_check_fails_when_upstream_or_the_relay_itself_is_stuck(monkeypatch):
    """The check covers what the screen sees: bad rows, and a relay that stops answering."""
    server = _serve({"CORRAL_QUOTA_SNAPSHOT_URL": "http://127.0.0.1:1/v1/quota/snapshot", "QUOTA_DISPLAY_TOKEN": "t0k"})
    port = server.server_address[1]
    try:
        with pytest.raises(RuntimeError):
            relay.self_check("0.0.0.0", port, "t0k")
    finally:
        server.shutdown()
    monkeypatch.setattr(relay, "CLIENT_TIMEOUT_S", 0.3)
    with pytest.raises(OSError):  # still listening, no longer answering
        relay.self_check("0.0.0.0", port, "t0k")
