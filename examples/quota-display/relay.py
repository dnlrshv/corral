#!/usr/bin/env python3
"""Read-only LAN relay that proxies corral's display route for a small screen.

The relay polls the aggregator's ``GET /v1/quota/display`` with the read
token and serves a compact ``GET /display.json`` for a small screen on the
local network. The screen never holds the aggregator's read token. Screen-only
settings (rotation, brightness, display token, optional pool/label overrides)
live here.

Standard library only. Configuration comes from environment variables; see
README.md beside this file.
"""

from __future__ import annotations

import hmac
import json
import os
import sys
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from urllib.request import ProxyHandler, Request, build_opener

SCHEMA_VERSION = 2
MAX_UPSTREAM_BYTES = 1024 * 1024
UPSTREAM_TIMEOUT_S = 5.0
CACHE_S = 20.0


def _ts(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else None


def parse_map(text: str) -> dict[str, str]:
    result = {}
    for item in text.split(","):
        key, sep, value = item.partition("=")
        if sep and key.strip():
            result[key.strip()] = value.strip()
    return result


def parse_rotation(value: str) -> int:
    """'auto' (or anything unparsable) -> -1, so the screen follows its accelerometer; else 0-3."""
    try:
        return int(value) % 4
    except ValueError:
        return -1


def _minutes(text: str) -> int:
    hours, _, minutes = text.strip().partition(":")
    return int(hours) * 60 + (int(minutes) if minutes else 0)


def brightness_for(minute_of_day: int, day: int, night: int, night_hours: str) -> int:
    """Night brightness inside NIGHT_HOURS ("23-7" or "00:00-07:30", may wrap midnight)."""
    start, sep, end = night_hours.partition("-")
    try:
        first, last = _minutes(start), _minutes(end)
    except ValueError:
        return day
    if not sep or first == last:
        return day
    inside = first <= minute_of_day < last if first < last else (minute_of_day >= first or minute_of_day < last)
    return night if inside else day


def screens_awake() -> bool | None:
    """True if any display of this Mac is awake, False if all sleep, None if unknown."""
    if sys.platform != "darwin":
        return None
    try:
        import ctypes
        import ctypes.util

        cg = ctypes.CDLL(ctypes.util.find_library("CoreGraphics"))
        cg.CGGetOnlineDisplayList.argtypes = [
            ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32), ctypes.POINTER(ctypes.c_uint32),
        ]
        cg.CGDisplayIsAsleep.argtypes = [ctypes.c_uint32]
        cg.CGDisplayIsAsleep.restype = ctypes.c_bool
        ids, count = (ctypes.c_uint32 * 16)(), ctypes.c_uint32()
        if cg.CGGetOnlineDisplayList(16, ids, ctypes.byref(count)) != 0:
            return None
        return any(not cg.CGDisplayIsAsleep(ids[i]) for i in range(count.value))
    except (OSError, AttributeError):
        return None


def _upstream_url(env: dict[str, str]) -> str:
    if "CORRAL_QUOTA_DISPLAY_URL" in env:
        url = env["CORRAL_QUOTA_DISPLAY_URL"]
    else:
        parts = urlsplit(env["CORRAL_QUOTA_SNAPSHOT_URL"])
        path = parts.path
        if path.endswith("/snapshot"):
            path = path[: -len("/snapshot")] + "/display"
        url = urlunsplit((parts.scheme, parts.netloc, path, parts.query, parts.fragment))
    parts = urlsplit(url)
    params = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != "all"]
    params.append(("all", "1"))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(params), parts.fragment))


def _snapshot_url(env: dict[str, str], display_url: str) -> str | None:
    if "CORRAL_QUOTA_SNAPSHOT_URL" in env:
        return env["CORRAL_QUOTA_SNAPSHOT_URL"]
    parts = urlsplit(display_url)
    if parts.path.endswith("/display"):
        return urlunsplit((parts.scheme, parts.netloc, parts.path[: -len("/display")] + "/snapshot", "", ""))
    return None


def _override_rows(rows: list, order: list[str], labels: dict[str, str]) -> list[dict]:
    result = [dict(row) for row in rows if isinstance(row, dict)]
    if order:
        rank = {name: index for index, name in enumerate(order)}
        if "*" not in rank:
            result = [row for row in result if row.get("pool") in rank]
        result.sort(key=lambda row: (
            rank.get(row.get("pool"), len(rank)),
            row.get("pool") if isinstance(row.get("pool"), str) else str(row.get("name", "")),
        ))
    if labels:
        for row in result:
            pool = row.get("pool")
            if isinstance(pool, str) and pool in labels:
                row["name"] = labels[pool]
    return result


class Relay:
    def __init__(self, env: dict[str, str]):
        self.url = _upstream_url(env)
        self.snapshot_url = _snapshot_url(env, self.url)
        self.read_token = env.get("CORRAL_QUOTA_READ_TOKEN", "")
        self.display_token = env.get("QUOTA_DISPLAY_TOKEN", "")
        self.order = [p.strip() for p in env.get("QUOTA_DISPLAY_POOLS", "").split(",") if p.strip()]
        self.labels = parse_map(env.get("QUOTA_DISPLAY_LABELS", ""))
        self.rotation = parse_rotation(env.get("QUOTA_DISPLAY_ROTATION", "auto"))
        self.day = int(env.get("QUOTA_DISPLAY_BRIGHTNESS", "200"))
        self.night = int(env.get("QUOTA_DISPLAY_NIGHT_BRIGHTNESS", "40"))
        self.night_hours = env.get("QUOTA_DISPLAY_NIGHT_HOURS", "23-7")
        self.follow_screens = env.get("QUOTA_DISPLAY_FOLLOW_SCREENS", "0") == "1"
        self.screens = screens_awake
        self.title = env.get("QUOTA_DISPLAY_TITLE", "AI quota")
        self._lock = threading.Lock()
        self._cached: tuple[float, dict] | None = None
        self._opener = build_opener(ProxyHandler({}))

    def _fetch_json(self, url: str) -> dict:
        headers = {"Authorization": f"Bearer {self.read_token}"} if self.read_token else {}
        with self._opener.open(Request(url, headers=headers), timeout=UPSTREAM_TIMEOUT_S) as response:
            body = response.read(MAX_UPSTREAM_BYTES + 1)
        if len(body) > MAX_UPSTREAM_BYTES:
            raise ValueError("display payload too large")
        payload = json.loads(body)
        if not isinstance(payload, dict):
            raise ValueError("unexpected display schema")
        return payload

    def upstream(self) -> dict:
        with self._lock:
            if self._cached and time.monotonic() - self._cached[0] < CACHE_S:
                return self._cached[1]
            try:
                payload = self._fetch_json(self.url)
            except HTTPError as exc:
                if exc.code != 404 or not self.snapshot_url:
                    raise
                try:
                    from corral.quota.display import build_rows
                except ImportError:
                    raise exc from None
                snap = self._fetch_json(self.snapshot_url)
                if not isinstance(snap.get("pools"), list):
                    raise ValueError("unexpected snapshot schema")
                payload = {
                    "v": SCHEMA_VERSION,
                    "as_of": snap.get("as_of"),
                    "rows": build_rows(snap, datetime.now(timezone.utc), (), {}),
                }
            if payload.get("v") != SCHEMA_VERSION or not isinstance(payload.get("rows"), list):
                raise ValueError("unexpected display schema")
            self._cached = (time.monotonic(), payload)
            return payload

    def display(self, now: datetime | None = None) -> dict:
        now = now or datetime.now(timezone.utc)
        local = now.astimezone()
        payload = {
            "v": SCHEMA_VERSION,
            "title": self.title,
            "updated": local.strftime("%H:%M"),
            "rotation": self.rotation,
            "brightness": self.brightness(local),
            "ok": True,
            "error": "",
            "rows": [],
        }
        try:
            upstream = self.upstream()
        except Exception as exc:  # noqa: BLE001 - the screen shows a short reason, never the URL or token
            payload.update(ok=False, error=type(exc).__name__[:32])
            return payload
        as_of = _ts(upstream.get("as_of"))
        if as_of:
            payload["updated"] = as_of.astimezone().strftime("%H:%M")
        payload["rows"] = _override_rows(upstream["rows"], self.order, self.labels)
        return payload

    def brightness(self, local: datetime) -> int:
        """Follow this host's screens when asked and known; otherwise the night schedule."""
        awake = self.screens() if self.follow_screens else None
        if awake is not None:
            value = self.day if awake else 0
        else:
            value = brightness_for(local.hour * 60 + local.minute, self.day, self.night, self.night_hours)
        return max(0, min(255, value))

    def authorized(self, header: str | None) -> bool:
        if not self.display_token:
            return True
        scheme, _, token = (header or "").partition(" ")
        return scheme == "Bearer" and hmac.compare_digest(token.encode(), self.display_token.encode())


def make_handler(relay: Relay):
    class Handler(BaseHTTPRequestHandler):
        server_version = "quota-display-relay"
        sys_version = ""

        def log_message(self, format, *args):  # quiet: no per-request logs
            pass

        def _send(self, status: int, value: dict) -> None:
            body = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            path = self.path.split("?", 1)[0]
            if path == "/healthz":
                self._send(200, {"ok": True})
            elif path == "/display.json":
                if not relay.authorized(self.headers.get("Authorization")):
                    self._send(401, {"error": "unauthorized"})
                else:
                    self._send(200, relay.display())
            else:
                self._send(404, {"error": "not_found"})

    return Handler


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    env = dict(os.environ)
    if "CORRAL_QUOTA_DISPLAY_URL" not in env and "CORRAL_QUOTA_SNAPSHOT_URL" not in env:
        print("CORRAL_QUOTA_DISPLAY_URL or CORRAL_QUOTA_SNAPSHOT_URL is required", file=sys.stderr)
        return 2
    relay = Relay(env)
    if argv[:1] == ["--print"]:
        print(json.dumps(relay.display(), ensure_ascii=False, indent=1))
        return 0
    bind = env.get("QUOTA_DISPLAY_BIND", "127.0.0.1")
    port = int(env.get("QUOTA_DISPLAY_PORT", "8788"))
    server = ThreadingHTTPServer((bind, port), make_handler(relay))
    print(f"quota display relay listening on {bind}:{port}", file=sys.stderr, flush=True)
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
