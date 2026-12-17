"""LAN relay proxy tests for examples/quota-display/relay.py (APP-11)."""

from __future__ import annotations

import importlib.util
import json
import threading
import urllib.error
import urllib.request
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from .conftest import REPO_ROOT

_SPEC = importlib.util.spec_from_file_location("quota_display_relay", REPO_ROOT / "examples" / "quota-display" / "relay.py")
relay = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(relay)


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
    r = relay.Relay({
        "CORRAL_QUOTA_DISPLAY_URL": "http://x", "QUOTA_DISPLAY_FOLLOW_SCREENS": "1",
        "QUOTA_DISPLAY_NIGHT_HOURS": "00:00-07:30", "QUOTA_DISPLAY_NIGHT_BRIGHTNESS": "0",
    })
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


def test_app11_relay_proxies_display_route_and_applies_env_overrides():
    """APP-11: relay proxies /v1/quota/display while QUOTA_DISPLAY_POOLS and QUOTA_DISPLAY_LABELS still override."""
    seen_paths = []
    upstream_payload = {
        "v": 2,
        "as_of": "2026-12-11T12:00:00Z",
        "rows": [
            {"pool": "a", "kind": "w", "name": "A", "win": "weekly", "big": "20", "pct": 20, "color": "green",
             "reset": "2d", "pace": "", "pc": "grey", "p5": -1, "flag": ""},
            {"pool": "b", "kind": "w", "name": "B", "win": "weekly", "big": "50", "pct": 50, "color": "amber",
             "reset": "1d", "pace": "", "pc": "amber", "p5": -1, "flag": ""},
            {"pool": "z", "kind": "b", "name": "Z", "big": "$10.00", "color": "green",
             "pace": "", "pc": "grey", "flag": ""},
        ],
    }

    class Upstream(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_GET(self):
            seen_paths.append((self.path, self.headers.get("Authorization")))
            raw = json.dumps(upstream_payload).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    upstream = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    server = _serve({
        "CORRAL_QUOTA_SNAPSHOT_URL": f"http://127.0.0.1:{upstream.server_address[1]}/v1/quota/snapshot",
        "CORRAL_QUOTA_READ_TOKEN": "read-tok",
        "QUOTA_DISPLAY_POOLS": "z,a",
        "QUOTA_DISPLAY_LABELS": "z=Zed",
    })
    try:
        body = json.load(urllib.request.urlopen(f"http://127.0.0.1:{server.server_address[1]}/display.json", timeout=5))
        assert seen_paths == [("/v1/quota/display?all=1", "Bearer read-tok")]
        assert body["ok"] is True
        assert [(row["pool"], row["name"]) for row in body["rows"]] == [("z", "Zed"), ("a", "A")]
    finally:
        server.shutdown()
        upstream.shutdown()


def test_app11_relay_without_order_keeps_server_order():
    """APP-11: with no QUOTA_DISPLAY_POOLS the relay asks for the server's own order (no all=1)."""
    env = {"CORRAL_QUOTA_SNAPSHOT_URL": "http://agg.example:8787/v1/quota/snapshot"}
    assert relay._upstream_url(env, all_rows=False) == "http://agg.example:8787/v1/quota/display"
    assert relay._upstream_url(env, all_rows=True) == "http://agg.example:8787/v1/quota/display?all=1"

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
